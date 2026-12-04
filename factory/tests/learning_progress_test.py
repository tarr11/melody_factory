"""Task-level progress stays comparable without altering learning."""
import tempfile
import unittest
from pathlib import Path

from factory.config import FactoryConfig
from factory.state import FactoryStore
from factory.web_bandit import build_bandit_payload
from factory.web_progress import build_progress, render_progress


class LearningProgressTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = FactoryConfig.default_for_root(Path(self.tmp.name))
        self.store = FactoryStore(self.cfg.state_db_path)
        self.store.start_learning_period("New <method>", "Changed & checked", now=100)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def attempt(self, item, at, *, cost=2, stage="build", cls="compiler_k3_core", success=True):
        if self.store.get_item(item) is None:
            self.store.upsert_item(item, item, task_class=cls, requires_spec=False)
        run_id = f"{item}-{at}"
        self.store.record_run_start(run_id=run_id, item=item, worktree_slug=item,
            round_number=len(self.store.list_runs_for_item(item))+1, stage=stage, task_class=cls,
            arm_key=f"{cls}:astra:high:codex", model="astra", effort="high", pool="codex",
            pid=1, pgid=1, now=at)
        self.store.finish_run_record(run_id, status="succeeded" if success else "failed",
            exit_code=0 if success else 1, est_cost_usd=cost, now=at+1)

    def land(self, item, at, receipt=True):
        self.store.update_item_state(item, status="landed", now=at)
        if receipt:
            self.store.record_landing(candidate_sha="a", landed_sha="b", items=[item],
                gate_exit_code=0, duration_sec=1, now=at)

    def progress(self):
        return build_progress(self.store.list_learning_periods(), self.store.learning_progress_records())

    def test_task_denominators_retries_cost_timing_and_period_boundaries(self):
        self.attempt("retry", 10, cost=3, success=False)
        self.attempt("retry", 20, cost=4)
        self.land("retry", 3610)
        self.attempt("parked", 30, cost=5, success=False)
        self.store.update_item_state("parked", status="parked")
        self.attempt("new", 100, cost=6)
        self.land("new", 7300)
        old, new = self.progress()[0]["periods"]
        self.assertEqual((old["tasks"], old["completed"], old["unfinished"]), (2, 1, 1))
        self.assertEqual(old["completion_rate"], .5)
        self.assertEqual(old["cost_per_completion"], 12)
        self.assertEqual(old["median_hours"], 1)
        self.assertEqual(old["first_pass_rate"], 0)
        self.assertEqual((new["tasks"], new["first_pass_rate"], new["median_hours"]), (1, 1, 2))
        self.assertLess(old["completion_interval"][0], .5)
        self.assertGreater(old["completion_interval"][1], .5)
        # Late completion remains in the original period, without polluting routing.
        self.assertEqual(self.store.query_live_arm_stats()[0]["passes"], 1)

    def test_mixed_periods_missing_data_and_task_class_are_explicit(self):
        self.attempt("mixed", 10)
        self.attempt("mixed", 100)
        self.land("mixed", 120)
        self.attempt("missing", 110, cost=0, cls="mechanical_sync")
        self.land("missing", 130, receipt=False)
        self.attempt("design-only", 140, stage="design")
        groups = self.progress()
        old, new = groups[0]["periods"]
        self.assertEqual((old["mixed"], old["tasks"]), (1, 0))
        self.assertIsNone(old["completion_rate"])
        self.assertEqual(new["tasks"], 1)
        self.assertEqual(new["missing_cost"], 1)
        self.assertIsNone(new["cost_per_completion"])
        self.assertIsNone(new["median_hours"])
        self.assertEqual(new["timed_completions"], 0)
        self.store._conn.execute("UPDATE work_items SET task_class='compiler_k3_core' WHERE item='missing'")
        self.store._conn.commit()
        mechanical = next(g for g in self.progress() if g["task_class"] == "mechanical_sync")
        self.assertEqual(mechanical["periods"][1]["tasks"], 1)

    def test_history_view_same_progress_escaped_html_and_reopened_receipts(self):
        self.attempt("reopened", 10)
        self.land("reopened", 20)
        self.attempt("reopened", 30, success=False)
        self.store.update_item_state("reopened", status="parked")
        self.assertEqual(self.progress()[0]["periods"][0]["completed"], 0)
        self.land("reopened", 40, receipt=False)
        # A previous landing cannot fabricate timing for later work.
        self.assertIsNone(self.progress()[0]["periods"][0]["median_hours"])
        current = build_bandit_payload(self.cfg, self.store)
        history = build_bandit_payload(self.cfg, self.store, period_id=1)
        self.assertEqual(current["progress"], history["progress"])
        page = render_progress(current["progress"], {})
        self.assertIn("Are we improving?", page)
        self.assertIn("New &lt;method&gt;", page)
        self.assertNotIn("New <method>", page)
        self.assertIn("Unavailable", page)
        self.assertNotIn("95% range", page)
        self.assertNotIn("progress-track", page)
        self.assertIn("Too early to tell whether the new approach is better.", page)
        self.assertIn("See supporting evidence", page)
        self.assertIn("unfinished or parked", page)
        self.assertIn("/telemetry?period=2", page)


if __name__ == "__main__":
    unittest.main()
