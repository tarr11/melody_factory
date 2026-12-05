from pathlib import Path
import tempfile
import unittest
import json

from factory.config import FactoryConfig
from factory.dispatcher import Dispatcher
from factory.state import FactoryStore
from factory.score_gaps import resolve_gap, reconcile_gap_prerequisites, gap_context
from factory.steward import detect_steward_incidents, run_steward_sweep, parse_steward_json, StewardIncident


class ScoreGapLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.cfg = FactoryConfig(state_db_path=self.root / "state.db", repo_root=self.root,
                                 worktrees_root=self.root / "wts", score_gaps_dir=self.root / "gaps")
        self.store = FactoryStore(self.cfg.state_db_path)
        for item in ("app", "compiler", "original"):
            self.store.upsert_item(item, item, requires_spec=True)
            # Only the authority fields matter in these state-machine tests.
            self.store._conn.execute("UPDATE work_items SET spec_sha256 = ?, spec_approved_by = 'Doug' WHERE item = ?", (item + "-sha", item))
        self.store._conn.commit()
        self.store.set_item_edges("app", depends_on=["original"])
        self.store.update_item_state("original", status="landed")
        self.store.record_score_gap(app_item="app", compiler_item="GAP-app", construct="bytes",
                                    why="fixture", repro="minimal", head_sha="head")
        self.store.update_item_state("app", status="parked_score_gap", round_count=2)
        self.gap = self.store.latest_score_gap("app")

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def resolve(self, **kwargs):
        resolve_gap(self.store, "app", gap_id=self.gap["id"], spec_sha256="app-sha",
                    evidence="checked owner and executable receipt", **kwargs)

    def test_diagnose_wait_restart_land_resume_once(self):
        incidents = detect_steward_incidents(self.cfg, self.store)
        self.assertEqual([(i.item, i.kind) for i in incidents], [("app", "score_gap")])
        dispatcher = Dispatcher(self.cfg, self.store)
        result = run_steward_sweep(dispatcher, steward_fn=lambda inc, prompt: json.dumps({
            "action": "wait_for_prerequisites", "depends_on": ["compiler"],
            "diagnosis": "compiler is the approved owner", "evidence": "compiler-sha covers receipt"}))
        self.assertEqual(len(result), 1)
        self.assertEqual(self.store.get_item("app").depends_on, ("original", "compiler"))
        self.assertEqual(detect_steward_incidents(self.cfg, self.store), [])
        self.store.update_item_state("compiler", status="ready_to_land")
        self.assertEqual(reconcile_gap_prerequisites(self.store), [])
        self.store.close()
        self.store = FactoryStore(self.cfg.state_db_path)
        self.store.update_item_state("compiler", status="landed")
        self.assertEqual(reconcile_gap_prerequisites(self.store), ["app"])
        self.assertEqual(reconcile_gap_prerequisites(self.store), [])
        self.assertEqual(self.store.get_item("app").round_count, 2)
        self.assertEqual(self.store.get_item("app").status, "queued")

    def test_missing_cancelled_unapproved_and_cycles_fail_closed(self):
        for dep in ("missing", self.gap["compiler_item"], "app"):
            with self.subTest(dep=dep), self.assertRaises(ValueError):
                self.resolve(kind="wait", dependencies=(dep,))
        self.store.update_item_state("compiler", status="cancelled")
        with self.assertRaises(ValueError):
            self.resolve(kind="wait", dependencies=("compiler",))
        self.store.update_item_state("compiler", status="queued")
        self.store.set_item_edges("compiler", depends_on=["app"])
        with self.assertRaises(ValueError):
            self.resolve(kind="wait", dependencies=("compiler",))
        self.assertIsNone(self.store.score_gap_resolution(self.gap["id"]))
        self.assertEqual(self.store.get_item("app").depends_on, ("original",))

    def test_false_gap_requires_evidence_preserves_rounds(self):
        inc = StewardIncident("score_gap", "app", None, "bytes")
        for response in ({"action": "rerun"}, {"action": "reject_gap"}):
            with self.assertRaises(ValueError):
                parse_steward_json(json.dumps(response), incident=inc)
        self.resolve(kind="false_gap")
        self.assertEqual(self.store.get_item("app").status, "queued")
        self.assertEqual(self.store.get_item("app").round_count, 2)

    def test_stale_spec_or_new_receipt_cannot_resume(self):
        self.resolve(kind="wait", dependencies=("compiler",))
        self.store.update_item_state("compiler", status="landed")
        self.store._conn.execute("UPDATE work_items SET spec_sha256='new' WHERE item='app'")
        self.store._conn.commit()
        self.assertEqual(reconcile_gap_prerequisites(self.store), [])
        self.store.record_score_gap(app_item="app", compiler_item=self.gap["compiler_item"], construct="different",
                                    why="new", repro="minimal", head_sha="new-head")
        self.assertEqual(reconcile_gap_prerequisites(self.store), [])
        with self.assertRaises(ValueError):
            self.resolve(kind="false_gap")

    def test_needs_spec_is_visible_and_never_approves_placeholder(self):
        self.resolve(kind="needs_spec")
        self.assertEqual(self.store.get_item("app").status, "parked_score_gap")
        self.assertIsNone(self.store.get_item(self.gap["compiler_item"]).spec_approved_by)
        events = self.store._conn.execute("SELECT summary FROM inbox_events WHERE item='app'").fetchall()
        self.assertTrue(any("prerequisite scope" in e[0] for e in events))
        self.assertEqual(detect_steward_incidents(self.cfg, self.store), [])

    def test_approval_after_spec_request_reopens_once_and_keeps_history(self):
        self.resolve(kind="needs_spec")
        self.assertEqual(detect_steward_incidents(self.cfg, self.store), [])
        self.store._conn.execute("UPDATE work_items SET spec_sha256='new-scope', spec_approved_by='Doug' WHERE item=?", (self.gap["compiler_item"],))
        self.store._conn.commit()
        self.assertEqual(len(detect_steward_incidents(self.cfg, self.store)), 1)
        self.resolve(kind="wait", dependencies=(self.gap["compiler_item"],))
        self.assertEqual(detect_steward_incidents(self.cfg, self.store), [])
        self.assertEqual(self.store._conn.execute("SELECT count(*) FROM score_gap_resolutions").fetchone()[0], 2)

    def test_dependency_revision_or_cancellation_requires_rediagnosis(self):
        self.resolve(kind="wait", dependencies=("compiler",))
        self.store.update_item_state("compiler", status="cancelled")
        self.assertEqual(reconcile_gap_prerequisites(self.store), [])
        self.assertEqual(len(detect_steward_incidents(self.cfg, self.store)), 1)
        self.store.update_item_state("compiler", status="landed")
        self.store._conn.execute("UPDATE work_items SET spec_sha256='changed-scope' WHERE item='compiler'")
        self.store._conn.commit()
        self.assertEqual(reconcile_gap_prerequisites(self.store), [])
        self.assertEqual(len(detect_steward_incidents(self.cfg, self.store)), 1)
        self.resolve(kind="wait", dependencies=("compiler",))
        self.assertEqual(reconcile_gap_prerequisites(self.store), ["app"])

    def test_concurrent_context_change_is_rejected_without_clobber(self):
        snapshot = gap_context(self.store, "app", "needs_spec")
        other = FactoryStore(self.cfg.state_db_path)
        try:
            other.set_item_edges("app", depends_on=["original", "compiler"])
            with self.assertRaisesRegex(ValueError, "changed during diagnosis"):
                self.resolve(kind="false_gap", expected_context=snapshot)
            self.assertEqual(self.store.get_item("app").depends_on, ("original", "compiler"))
            self.assertIsNone(self.store.score_gap_resolution(self.gap["id"]))
            other.update_item_state("app", status="running")
            with self.assertRaisesRegex(ValueError, "stale gap"):
                self.resolve(kind="false_gap")
            self.assertEqual(self.store.get_item("app").status, "running")
        finally:
            other.close()

    def test_steward_rejects_gap_with_evidence_then_normal_gates_apply(self):
        dispatcher = Dispatcher(self.cfg, self.store)
        actions = run_steward_sweep(dispatcher, steward_fn=lambda inc, prompt: json.dumps({
            "action": "reject_gap", "diagnosis": "native host seeds bytes",
            "fix_scope": "Use the passing host fixture; preserve Score production code",
            "evidence": "/evidence/probe.log: compiled native check passed"}))
        self.assertEqual(actions[0]["action"], "reject_gap")
        self.assertEqual(self.store.get_item("app").status, "queued")
        self.assertEqual(self.store.get_item("app").round_count, 2)

    def test_cancelled_prerequisite_can_be_replaced_preserving_original_edges(self):
        self.resolve(kind="wait", dependencies=("compiler",))
        self.store.update_item_state("compiler", status="cancelled")
        self.store._conn.execute("UPDATE work_items SET spec_sha256='replacement', spec_approved_by='Doug' WHERE item=?", (self.gap["compiler_item"],))
        self.store._conn.commit()
        self.resolve(kind="wait", dependencies=(self.gap["compiler_item"],))
        self.assertEqual(self.store.get_item("app").depends_on, ("original", self.gap["compiler_item"]))
        self.store.update_item_state(self.gap["compiler_item"], status="landed")
        self.assertEqual(reconcile_gap_prerequisites(self.store), ["app"])

    def test_false_gap_removes_only_gap_added_edges(self):
        self.resolve(kind="wait", dependencies=("compiler", "original"))
        self.store.update_item_state("compiler", status="cancelled")
        self.resolve(kind="false_gap")
        self.assertEqual(self.store.get_item("app").depends_on, ("original",))
