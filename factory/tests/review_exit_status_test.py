"""Failed reviewer processes cannot complete a candidate, even with valid JSON."""

import json
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from factory.config import FactoryConfig, PoolConfig
from factory.dispatcher import Dispatcher
from factory.spec import validate_acceptance_spec
from factory.state import FactoryStore
from factory.tests.chair_test import _init_repo, _spec_text
from factory.worker import poll_and_advance_runs
from factory.tests.review_coverage_test import PATCH_RE


class ReviewExitStatusTests(unittest.TestCase):
    def test_failed_cold_dual_and_chair_outputs_keep_candidate_pending(self):
        for role in ("cold", "dual", "chair"):
            for output in ("stdout", "file"):
                with self.subTest(role=role, output=output), tempfile.TemporaryDirectory() as tmp:
                    self._check_failure_and_retry(Path(tmp), role, output)

    def _check_failure_and_retry(self, root, role, output):
        repo, base, head = _init_repo(root)
        script = root / "reviewer.py"
        script.write_text(
            "from pathlib import Path\nimport json, re, sys\n"
            "reply = json.loads(Path(sys.argv[2]).read_text())\n"
            f"token = re.search({PATCH_RE.pattern!r}, sys.stdin.read())\n"
            "if token and 'verdict' in reply: reply['reviewed_patch'] = token[1]\n"
            "reply = json.dumps(reply)\n"
            "if sys.argv[1] == 'stdout': print(reply)\n"
            "else: Path(sys.argv[4]).write_text(reply)\n"
            "sys.exit(int(Path(sys.argv[3]).read_text()))\n"
        )
        approve = dict(verdict="approve", rejection_reason="none", notes="Checked candidate")
        reject = dict(verdict="reject", rejection_reason="bug", notes="Driver detail missing")
        chair = dict(upheld=[], out_of_bounds=[dict(topic="driver-detail",
            finding="Driver detail missing", why_out_of_bounds="Later implementation stage")],
            escalate=None, rejection_reason="none", summary="All findings out of scope")

        def command(name, reply, exit_code):
            reply_path = root / f"{name}.json"
            reply_path.write_text(json.dumps(reply))
            code_path = root / f"{name}.exit"
            code_path.write_text(str(exit_code))
            return (sys.executable, str(script), output, str(reply_path), str(code_path), "{result_path}")

        cold_cmd = command("cold", reject if role == "chair" else approve, int(role == "cold"))
        dual_cmd = command("dual", approve, 1)
        chair_cmd = command("chair", chair, 1)
        commands = {"claude": cold_cmd}
        if role == "dual":
            commands["codex"] = dual_cmd
        cfg = FactoryConfig(state_db_path=root / "state.sqlite3", repo_root=repo,
            worktrees_root=root, score_gaps_dir=root / "gaps", runs_dir=root / "runs",
            pools={p: PoolConfig(p) for p in ("codex", "claude")}, reviewer_commands=commands)
        store = FactoryStore(cfg.state_db_path)
        try:
            stage = "design" if role == "dual" else "build"
            store.upsert_item("eng", "Engine", pipeline_stage=stage)
            store.attach_spec(validate_acceptance_spec(_spec_text(), approved_by="Doug"))
            store.set_item_hold_landing("eng", True)
            started = time.time() - 2
            store.record_run_start(run_id="run-eng", item="eng", worktree_slug="repo",
                round_number=1, arm_key="architectural_design:astra:high:codex",
                pid=999999, pgid=999999, proc_start_ticks=1, stage=stage,
                pool="codex", base_sha=base, now=started)
            store.acquire_worktree_lock(worktree_slug="repo", item="eng", run_id="run-eng",
                pid=999999, pgid=999999, proc_start_ticks=1)
            run_dir = cfg.effective_runs_dir / "run-eng"
            run_dir.mkdir(parents=True)
            (run_dir / "exit.json").write_text(json.dumps(dict(exit_code=0, ended_at=started + 1)))
            disp = Dispatcher(cfg, store, read_proc_ticks=lambda _: None)
            cold_sel = ("claude", "opus", "opus", "high", cold_cmd)
            dual_sel = ("codex", "terra", "terra", "high", dual_cmd)
            chair_sel = ("claude", "opus", "opus", "high", chair_cmd)
            with patch("factory.reviewer.select_cross_vendor_reviewer", return_value=cold_sel), \
                    patch("factory.reviewer.select_dual_red_team_reviewers", return_value=[cold_sel, dual_sel]), \
                    patch("factory.reviewer.select_chair_reviewer", return_value=chair_sel):
                outcome = poll_and_advance_runs(disp)
                self.assertEqual(outcome[0]["state"], "reviewing")
                self.assertIn("exit 1", outcome[0]["reviewer_error"])
                self.assertIsNone(store.get_item("eng").review_verdict)
                self.assertEqual(store.get_run("run-eng")["status"], "running")
                self.assertEqual(store.get_run("run-eng")["head_sha"], head)
                self.assertEqual(store.get_item("eng").round_count, 1)
                self.assertEqual(store._conn.execute("SELECT COUNT(*) FROM worktree_locks").fetchone()[0], 1)
                self.assertEqual(store.list_chair_rulings(run_id="run-eng"), [])
                self.assertEqual(store._conn.execute("SELECT COUNT(*) FROM reviews").fetchone()[0],
                    1 if role == "dual" else 0)
                (root / f"{role}.exit").write_text("0")
                poll_and_advance_runs(disp)
            self.assertEqual(store.get_item("eng").status, "ready_to_land")
            self.assertEqual(store.get_item("eng").review_verdict, "approve")
            self.assertTrue(store.get_item("eng").hold_landing)
            self.assertEqual(store.get_item("eng").round_count, 1)
            self.assertEqual(store.get_run("run-eng")["head_sha"], head)
            self.assertEqual(store._conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0], 1)
            self.assertEqual(store._conn.execute("SELECT COUNT(*) FROM worktree_locks").fetchone()[0], 0)
        finally:
            store.close()
