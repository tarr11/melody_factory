"""Regression tests for Tier-2 Factory audit fixes."""
from __future__ import annotations

import json
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

from factory.bandit import PoolQuotaSnapshot
from factory.retrospective_split import dispatch_base
from factory.spec import validate_acceptance_spec
from factory.split_review import _pool_has_quota, _slice_excluded_pools
from factory.split_review_cargo import WORKSPACE_CHECK, required_cargo_checks
from factory.state import FactoryStore


class Tier2AuditFixesTest(unittest.TestCase):
    def test_pool_has_quota_handles_none_weekly_and_cancelling(self) -> None:
        self.assertTrue(_pool_has_quota({"codex": {"remaining_pct": 50.0, "reserve_pct": 5.0, "weekly_remaining_pct": None}}, "codex"))
        self.assertFalse(_pool_has_quota({"codex": {"remaining_pct": 50.0, "reserve_pct": 5.0, "weekly_remaining_pct": 50.0, "cancelling": True}}, "codex"))
        snap = PoolQuotaSnapshot(pool_id="agy", remaining_pct=80.0, hours_until_reset=5.0, cancelling=False, weekly_remaining_pct=60.0, reserve_pct=5.0)
        self.assertTrue(_pool_has_quota({"agy": snap}, "agy"))

    def test_slice_excluded_pools_accepts_design_stage_landed_slice(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = FactoryStore(Path(td) / "factory.sqlite3")
            ts = time.time()
            store.upsert_item("docs-slice", "Docs slice", now=ts)
            store.record_run_start(
                run_id="run-docs-1",
                item="docs-slice",
                worktree_slug="docs-slice",
                round_number=1,
                stage="design",
                task_class="mechanical_sync",
                routing_mode="thompson",
                arm_key="codex:astra:high",
                pid=12345,
                pgid=12345,
                proc_start_ticks=1,
                model="astra",
                effort="high",
                pool="codex",
                base_sha="abc",
                log_path="/tmp/x.log",
                now=ts,
            )
            store.finish_run_record("run-docs-1", status="succeeded", exit_code=0, head_sha="def", now=ts)
            excluded = _slice_excluded_pools(store, {"item": "docs-slice"})
            self.assertIn("codex", excluded)
            store.close()

    def test_required_cargo_checks_matches_both_flag_orders(self) -> None:
        self.assertEqual(required_cargo_checks("P", "Run cargo check --workspace --tests"), (WORKSPACE_CHECK,))
        self.assertEqual(required_cargo_checks("P", "Run cargo check --tests --workspace"), (WORKSPACE_CHECK,))
        self.assertEqual(required_cargo_checks("P", "No check requested"), ())

    def test_approve_spec_unblocks_paused_spec_feedback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = FactoryStore(Path(td) / "factory.sqlite3")
            ts = time.time()
            spec_text = (
                "item: SPEC-FEEDBACK-1\n"
                "allowed_languages: rust\n"
                "Outcome:\nTest unblocking paused_spec_feedback.\n"
                "Sketch:\ncargo test\n"
                "Non-goals:\nNone.\n"
            )
            store.upsert_item("SPEC-FEEDBACK-1", "Feedback item", now=ts)
            spec = validate_acceptance_spec(spec_text)
            store.attach_spec(spec, now=ts)
            store.update_item_state("SPEC-FEEDBACK-1", status="paused_spec_feedback", park_reason="needs tweak", now=ts)
            store.approve_spec("SPEC-FEEDBACK-1", "Doug", now=ts)
            row = store.get_item("SPEC-FEEDBACK-1")
            assert row is not None
            self.assertEqual(row.status, "queued")
            self.assertIsNone(row.park_reason)
            store.close()

    def test_dispatch_base_advances_to_master_after_rebase_conflict(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repo"
            repo.mkdir()
            subprocess.run(["git", "init", "-b", "master"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "t@t.com"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.name", "t"], cwd=repo, check=True)
            (repo / "a.txt").write_text("v1\n")
            subprocess.run(["git", "add", "a.txt"], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-m", "c1"], cwd=repo, check=True, capture_output=True)
            c1 = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
            (repo / "a.txt").write_text("v2\n")
            subprocess.run(["git", "add", "a.txt"], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-m", "c2"], cwd=repo, check=True, capture_output=True)
            c2 = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
            subprocess.run(["git", "update-ref", "refs/remotes/origin/master", c2], cwd=repo, check=True)

            store = FactoryStore(root / "factory.sqlite3")
            ts = time.time()
            store.upsert_item("P", "Parent", now=ts)
            store.upsert_item("P-S1", "Slice 1", now=ts)
            store.upsert_item("P-S2", "Slice 2", now=ts)
            store.update_item_state("P-S1", status="landed", head_sha=c1, now=ts)
            store._conn.execute("UPDATE work_items SET spec_sha256='sha1' WHERE item='P-S1'")
            store._conn.execute(
                "INSERT INTO retrospective_splits(parent, retro_id, spec_sha) VALUES ('P', 'r1', 'shaP')"
            )
            store._conn.execute(
                "INSERT INTO retrospective_slices(item, parent, position, spec_sha, depends_on_json) "
                "VALUES ('P-S1', 'P', 0, 'sha1', '[]'), ('P-S2', 'P', 1, 'sha2', '[\"P-S1\"]')"
            )
            store.record_landing(
                candidate_sha=c1, landed_sha=c1, items=["P-S1"], gate_exit_code=0,
                duration_sec=1.0, step_timings={}, score_loc_delta=0, rust_loc_delta=0, now=ts,
            )
            store._conn.commit()

            pin = store._conn.execute("SELECT * FROM retrospective_slices WHERE item='P-S2'").fetchone()
            # Before any rebase conflict: stays on predecessor c1
            self.assertEqual(dispatch_base(store, repo, pin), c1)

            # After a rc=74 rebase conflict landing on P-S2: advances to origin/master (c2)
            store.record_landing(
                candidate_sha=None, landed_sha=None, items=["P-S2"], gate_exit_code=74,
                duration_sec=1.0, step_timings={}, score_loc_delta=0, rust_loc_delta=0, now=ts + 1,
            )
            self.assertEqual(dispatch_base(store, repo, pin), c2)
            store.close()


if __name__ == "__main__":
    unittest.main()
