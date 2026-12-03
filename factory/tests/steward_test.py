"""Tests for autonomous Factory Steward (Duty Officer), depends_on DAG edges, and atomic_group batching."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from factory.bandit import PoolQuotaSnapshot
from factory.config import FactoryConfig, PoolConfig
from factory.dispatcher import Dispatcher
from factory.state import FactoryStore
from factory.steward import StewardIncident, detect_steward_incidents, parse_steward_json, run_steward_sweep
from factory.web_detail import build_item_detail_payload, render_item_detail_page


class FactoryStewardAndDagTests(unittest.TestCase):
    def test_zero_steward_invocations_on_healthy_state_and_forbidden_shell_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = FactoryConfig(
                state_db_path=root / "factory.sqlite3",
                worktrees_root=root / "wts",
                score_gaps_dir=root / "gaps",
                repo_root=root,
                pools={"codex": PoolConfig("codex")},
                reviewer_commands={"codex": ("/bin/echo", "{prompt_path}")},
            )
            store = FactoryStore(cfg.state_db_path)
            try:
                store.upsert_item("ok-1", "Healthy item", requires_spec=False)
                self.assertEqual(detect_steward_incidents(cfg, store, now=1000.0), [])
                inc = StewardIncident(kind="paused_diagnosis", item="ok-1", run_id=None, summary="failed 2x")
                with self.assertRaises(ValueError):
                    parse_steward_json('{"action":"rerun","diagnosis":"run pkill -9 claude"}', incident=inc)
            finally:
                store.close()

    def test_steward_stops_runaway_lane_by_session_id_requeues_and_renders_on_ui(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = FactoryConfig(
                state_db_path=root / "factory.sqlite3",
                worktrees_root=root / "wts",
                score_gaps_dir=root / "gaps",
                runs_dir=root / "runs",
                repo_root=root,
                pools={"codex": PoolConfig("codex"), "claude": PoolConfig("claude")},
            )
            store = FactoryStore(cfg.state_db_path)
            killed_pgids: list[tuple[int, int]] = []
            try:
                store.upsert_item("eng", "Engine v0", pipeline_stage="design", requires_spec=False)
                store.update_item_state("eng", status="running", round_count=2)
                store.record_run_start(
                    run_id="run-eng-wedged",
                    item="eng",
                    worktree_slug="eng",
                    round_number=2,
                    arm_key="architectural_design:fable:xhigh:claude",
                    pid=42424,
                    pgid=42424,
                    stage="design",
                    model="fable",
                    effort="xhigh",
                    pool="claude",
                    now=1000.0,
                )
                disp = Dispatcher(
                    cfg,
                    store,
                    is_pgid_alive=lambda pgid: pgid == 42424,
                    killpg_fn=lambda pgid, sig: killed_pgids.append((pgid, sig)),
                    read_proc_ticks=lambda _pid: None,
                )
                # At t=1000 + 30 min (1800s > 25m design limit), Steward wakes and stops run-eng-wedged!
                actions = run_steward_sweep(
                    disp,
                    steward_fn=lambda _inc, _prompt: json.dumps(
                        {
                            "action": "stop_and_requeue",
                            "diagnosis": "Worker wedged in internal subagent loop for 30m without committing.",
                            "fix_scope": "Re-dispatch with --disallowedTools Agent and apply the 3 Chair directives directly.",
                        }
                    ),
                    now=2800.0,
                )
                self.assertEqual(len(actions), 1)
                self.assertEqual(actions[0]["action"], "stop_and_requeue")
                self.assertEqual(len(killed_pgids), 1)
                self.assertEqual(killed_pgids[0][0], 42424)

                updated = store.get_item("eng")
                assert updated is not None
                self.assertEqual(updated.status, "queued")
                self.assertEqual(updated.round_count, 1)
                self.assertIn("internal subagent loop", updated.diagnosis_note or "")

                detail = build_item_detail_payload(cfg, store, "eng")
                assert detail is not None
                html_page = render_item_detail_page(detail, csrf_token="tok")
                self.assertIn("Factory Steward", html_page)
                self.assertIn("runaway_lane", html_page)
            finally:
                store.close()

    def test_depends_on_inherits_landed_design_and_atomic_group_lands_together(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = FactoryConfig(
                state_db_path=root / "factory.sqlite3",
                worktrees_root=root / "wts",
                score_gaps_dir=root / "gaps",
                repo_root=root,
                pools={"codex": PoolConfig("codex")},
            )
            store = FactoryStore(cfg.state_db_path)
            try:
                store.upsert_item("eng-v0", "Design", pipeline_stage="design", requires_spec=False)
                store.attach_design("eng-v0", "# Approved v0 Design\n", approved_by="Doug", reset_for_build=False)
                store.upsert_item("s1a", "Score slice", requires_spec=False)
                store.upsert_item("s1b", "Rust slice", requires_spec=False)
                store.set_item_edges("s1a", depends_on=["eng-v0"], atomic_group="probe-batch")
                store.set_item_edges("s1b", depends_on=["eng-v0"], atomic_group="probe-batch")

                disp = Dispatcher(cfg, store)
                quotas = {"codex": PoolQuotaSnapshot("codex", 90.0, 4.0)}

                # While eng-v0 is not yet landed, s1a & s1b wait in queued
                store.update_item_state("eng-v0", status="ready_to_land")
                elig = [r.item for r in disp.select_dispatchable_items(quotas=quotas)]
                self.assertEqual(elig, [])

                # Once eng-v0 lands, s1a & s1b become dispatchable AND automatically inherit design_text!
                store.update_item_state("eng-v0", status="landed")
                elig2 = disp.select_dispatchable_items(quotas=quotas)
                self.assertEqual({r.item for r in elig2}, {"s1a", "s1b"})
                self.assertIn("Approved v0 Design", store.get_item("s1a").design_text or "")

                # When only s1a is ready_to_land while s1b is still running, land_ready_batch holds s1a!
                store.update_item_state("s1a", status="ready_to_land", branch_ref="refs/heads/factory/s1a", head_sha="a" * 40)
                store.update_item_state("s1b", status="running")
                out_partial = disp.land_ready_batch(merge_and_gate_fn=lambda items: (0, "c" * 40, [], 10, 0))
                self.assertFalse(out_partial.landed)
                self.assertEqual(store.get_item("s1a").status, "ready_to_land")

                # Once s1b also reaches ready_to_land, land_ready_batch merges & lands BOTH together!
                store.update_item_state("s1b", status="ready_to_land", branch_ref="refs/heads/factory/s1b", head_sha="b" * 40)
                seen_batches: list[tuple[str, ...]] = []
                out_full = disp.land_ready_batch(
                    merge_and_gate_fn=lambda items: (seen_batches.append(tuple(i.item for i in items)) or 0, "d" * 40, [], 10, 5)
                )
                self.assertTrue(out_full.landed)
                self.assertEqual(seen_batches, [("s1a", "s1b")])
                self.assertEqual(store.get_item("s1a").status, "landed")
                self.assertEqual(store.get_item("s1b").status, "landed")
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
