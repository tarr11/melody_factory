"""A past landing failure cannot authorize recovery of a replacement run."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from factory.config import FactoryConfig, PoolConfig
from factory.dispatcher import Dispatcher
from factory.state import FactoryStore
from factory.steward import detect_steward_incidents, run_steward_sweep
from factory.tests.chair_test import _init_repo
from factory.worker import poll_and_advance_runs


class StewardGateIdentityTests(unittest.TestCase):
    def _environment(self, root, *, racer=False):
        repo, base, head = _init_repo(root)
        cfg = FactoryConfig(state_db_path=root / "state.sqlite3", repo_root=repo,
            worktrees_root=root, runs_dir=root / "runs", score_gaps_dir=root / "gaps",
            pools={"codex": PoolConfig("codex")})
        store = FactoryStore(cfg.state_db_path)
        self.addCleanup(store.close)
        disp = Dispatcher(cfg, store, read_proc_ticks=lambda _: None,
            killpg_fn=lambda *_: self.fail("fixture must not signal a process"))
        for item in ("task", "sibling"):
            store.upsert_item(item, item, requires_spec=False, group_id="feature", now=1)
        store.set_item_hold_landing("task", True, now=1)
        self._start(store, "old", 10, base=base)
        if racer:
            self._start(store, "racer", 15, base=base, slug="racer")
        store.finish_run_record("old", status="succeeded", exit_code=0, head_sha=base, now=20)
        store.update_item_state("task", status="ready_to_land", head_sha=base, now=20)
        if racer:
            self.assertTrue(disp.stop_run_by_session_id("racer", requeue_item=False, now=21))
        disp._requeue_after_gate_failure(store.get_item("task"), 1, ts=30)
        return cfg, store, disp, base, head

    @staticmethod
    def _start(store, run_id, when, *, base, slug="repo", round_number=1):
        store.record_run_start(run_id=run_id, item="task", worktree_slug=slug,
            round_number=round_number, arm_key="single_module_rust:terra:high:codex",
            pid=999999, pgid=999999, proc_start_ticks=1, base_sha=base,
            stage="build", model="terra", effort="high", pool="codex", now=when)

    def test_gate_failure_remains_actionable_with_a_stopped_racing_sibling(self):
        for racer in (False, True):
            with self.subTest(racer=racer), tempfile.TemporaryDirectory() as tmp:
                cfg, store, disp, base, _ = self._environment(Path(tmp), racer=racer)
                incidents = detect_steward_incidents(cfg, store, now=31)
                self.assertEqual([i.kind for i in incidents], ["coupled_gate_failure"])
                self.assertEqual(incidents[0].run_id, "old")
                self.assertIn(base, incidents[0].summary)
                # The run ID identifies terminal evidence; it grants no stop authority.
                with patch.object(disp, "stop_run_by_session_id", side_effect=AssertionError("terminal evidence")):
                    actions = run_steward_sweep(disp, now=32, steward_fn=lambda *_: json.dumps({
                        "action": "stop_and_requeue", "diagnosis": "Retry the failed candidate"}))
                self.assertEqual(actions[0]["action"], "rerun")
                self.assertEqual(store.get_run("old")["failure_class"], "gate_rc:1")
                self.assertTrue(store.get_item("task").hold_landing)

    def test_quota_or_stop_requeue_does_not_revive_an_older_gate_failure(self):
        for recovery in ("quota", "stop"):
            with self.subTest(recovery=recovery), tempfile.TemporaryDirectory() as tmp:
                cfg, store, disp, base, head = self._environment(Path(tmp))
                self._start(store, "replacement", 40, base=base, round_number=2)
                if recovery == "quota":
                    run_dir = cfg.effective_runs_dir / "replacement"
                    run_dir.mkdir(parents=True)
                    (run_dir / "worker.log").write_text("HTTP 429 usage_limit_reached\n")
                    (run_dir / "exit.json").write_text(json.dumps({"exit_code": 1, "ended_at": 50}))
                    result = poll_and_advance_runs(disp, now=51)
                    self.assertTrue(result[0]["quota_429"])
                    self.assertEqual(store.get_run("replacement")["head_sha"], head)
                else:
                    self.assertTrue(disp.stop_run_by_session_id("replacement", now=50))
                self.assertEqual(store.get_item("task").status, "queued")
                self.assertEqual(store.get_item("task").last_failure_sig, "gate_rc:1")
                self.assertEqual(store.get_run("old")["failure_class"], "gate_rc:1")
                self.assertEqual(detect_steward_incidents(cfg, store, now=52), [])
                with patch("factory.steward.build_steward_prompt", side_effect=AssertionError("stale diagnosis")):
                    self.assertEqual(run_steward_sweep(disp, now=52, steward_fn=lambda *_: ""), [])
                self.assertTrue(store.get_item("task").hold_landing)

    def test_gate_failure_must_match_the_current_candidate(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg, store, _, _, head = self._environment(Path(tmp))
            store.update_item_state("task", status="queued", head_sha=head, now=31)
            self.assertEqual(detect_steward_incidents(cfg, store, now=32), [])

    def test_changed_run_evidence_during_diagnosis_cannot_group_items(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg, store, disp, _, _ = self._environment(Path(tmp))
            before = store.get_item("task")
            def diagnose(*_):
                store.finish_run_record("old", status="failed", exit_code=1,
                    failure_class="review_reject:bug", now=32)
                self.assertEqual(store.get_item("task"), before)
                return json.dumps({"action": "group_coupled_items", "diagnosis": "Old gate evidence",
                    "atomic_group": "incorrect", "coupled_items": ["task", "sibling"]})
            self.assertEqual(run_steward_sweep(disp, now=33, steward_fn=diagnose), [])
            self.assertEqual(store.get_item("task"), before)
            self.assertFalse(store.get_item("sibling").atomic_group)
            self.assertEqual(store.list_steward_actions(), [])
