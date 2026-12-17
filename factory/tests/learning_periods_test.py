"""Learning boundaries isolate evidence without deleting or cancelling work."""
from contextlib import closing
from pathlib import Path
import tempfile
import http.client
import threading
import json
import unittest

from factory.config import FactoryConfig
from factory.dispatcher import Dispatcher
from factory.state import FactoryStore
from factory.web import build_status_payload, render_telemetry_tab, create_web_server
from factory.web_bandit import build_bandit_payload


class LearningPeriodTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = FactoryConfig.default_for_root(Path(self.tmp.name))
        self.store = FactoryStore(self.cfg.state_db_path)
        self.store.upsert_item("task", "Compiler task", task_class="compiler_k3_core", requires_spec=False)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def run_record(self, name, at, cost=2):
        self.store.record_run_start(run_id=name, item="task", worktree_slug="task", round_number=1,
            arm_key="compiler_k3_core:astra:xhigh:codex", model="astra", effort="xhigh", pool="codex",
            pid=1, pgid=1, now=at)
        self.store.finish_run_record(name, status="succeeded", exit_code=0,
                                     est_cost_usd=cost, cost_reliable=True, now=at+10)

    def test_empty_period_resets_scores_costs_and_exposure_without_cache_fallback(self):
        self.run_record("old", 10, 99)
        disp = Dispatcher(self.cfg, self.store)
        key = "compiler_k3_core:astra:xhigh:codex"
        self.assertEqual(disp.router.posteriors[key].observations, 1)
        self.store.save_bandit_posterior(disp.router.posteriors[key])
        self.store.start_learning_period("New prompts", "Changed review methodology", now=100)
        fresh = Dispatcher(self.cfg, self.store)
        self.assertEqual(fresh.router.posteriors[key].observations, 0)
        self.assertFalse(fresh.router.posteriors[key].has_measured_cost)
        self.assertEqual(self.store.query_arm_trial_items(), {})
        # A retired historical model cannot become a new eligible arm on late completion.
        keys = set(fresh.router.posteriors)
        fresh.router.record_outcome("compiler_k3_core:retired:xhigh:codex",
                                    clean_land=True, learning_eligible=False)
        self.assertEqual(set(fresh.router.posteriors), keys)
        self.assertEqual(self.store.query_live_arm_stats(), [])
        self.assertEqual(self.store.query_live_arm_stats(1)[0]["passes"], 1)
        # Boundary is inclusive for the new period, exclusive for the old.
        self.run_record("new", 100, 2)
        self.assertEqual(self.store.query_live_arm_stats()[0]["avg_cost_usd"], 2)
        self.assertEqual(self.store.query_live_arm_stats(1)[0]["avg_cost_usd"], 99)
        self.store.start_learning_period("Third", "New worker prompts", now=200)
        self.assertEqual(self.store.query_live_arm_stats(), [])
        self.assertEqual(self.store.query_live_arm_stats(2)[0]["passes"], 1)
        self.assertEqual(len(self.store.list_runs()), 2)
        with closing(FactoryStore(self.cfg.state_db_path)) as reopened:
            self.assertEqual(reopened.learning_period()["name"], "Third")
            self.assertEqual(reopened.learning_period(2)["ended_at"], 200)
            self.assertEqual(reopened.list_learning_runs(1)[0]["run_id"], "old")
        with self.assertRaises(ValueError):
            self.store.start_learning_period("Bad", "Backdated", now=150)
        self.assertEqual(len(self.store.list_learning_periods()), 3)

    def test_late_run_and_all_linked_roles_stay_in_the_original_period(self):
        old = Dispatcher(self.cfg, self.store).dispatch_one("task", base_sha="a"*40, quotas={},
            launcher=lambda *_: (999, 999), now=10)
        self.store.start_learning_period("New", "Different methodology", now=100)
        current = Dispatcher(self.cfg, self.store)
        post = current.router.posteriors[old.routing.arm.arm_key]
        before = (post.alpha, post.beta, post.ewma_cost_usd)
        current.complete_run(old.run_id, exit_code=0, branch_ref="task", head_sha="b"*40,
                             est_cost_usd=100, now=110)
        self.assertEqual((post.alpha, post.beta, post.ewma_cost_usd), before)
        self.store.update_item_state("task", status="landed")
        self.store.record_review(run_id=old.run_id, item="task", reviewer_pool="claude",
            reviewer_model="opus", spec_sha256="s", diff_sha256="d", verdict="approve",
            rejection_reason="none", notes="Reviewed", duration_sec=3, est_cost_usd=2, now=120)
        self.store.record_role_arm_outcome(run_id=old.run_id, item="task", melody_class="design_review",
            pool="claude", model="opus", effort="high", succeeded=True, duration_sec=3, est_cost_usd=2, now=120)
        self.store.record_chair_ruling(run_id=old.run_id, item="task", stage="diff_review", spec_sha256="s",
            chair_pool="codex", chair_model="sol", final_verdict="approve", rejection_reason="none",
            upheld=[], out_of_bounds=[], escalate_question=None, escalate_recommendation=None,
            chair_summary="Approved", duration_sec=3, est_cost_usd=2, now=120)
        self.store.record_steward_action(run_id=old.run_id, item="task", incident_kind="failure",
            steward_pool="codex", steward_model="astra", steward_effort="xhigh", action="rerun",
            diagnosis="Fix", duration_sec=3, est_cost_usd=2, now=120)
        self.assertEqual(self.store.query_live_arm_stats(), [])
        self.assertEqual(self.store.query_arm_trial_items(), {})
        # A later recovery grades the old diagnosis only in its original period.
        self.run_record("recovery", 150)
        self.store.update_item_state("task", status="landed")
        active = self.store.query_live_arm_stats()
        self.assertEqual({r["melody_class"] for r in active}, {"compiler_k3_core"})
        historical = self.store.query_live_arm_stats(1)
        self.assertEqual({r["melody_class"] for r in historical},
            {"compiler_k3_core", "diff_review", "design_review", "review_chair", "diagnosis"})
        self.assertEqual(next(r["passes"] for r in historical if r["melody_class"] == "diagnosis"), 1)
        # Runless roles use their own recorded decision timestamp.
        self.store.record_role_arm_outcome(run_id="standalone-proxy", item="task", melody_class="product_proxy",
            pool="claude", model="opus", effort="high", succeeded=True, duration_sec=3, now=170)
        self.assertIn("product_proxy", {r["melody_class"] for r in self.store.query_live_arm_stats()})

    def test_history_view_does_not_change_active_routing(self):
        self.run_record("old", 10)
        self.store.start_learning_period("Current <period>", "Prompts changed", now=100)
        historical = build_status_payload(self.cfg, self.store, learning_period_id=1)
        current = build_status_payload(self.cfg, self.store)
        self.assertTrue(historical["telemetry"]["arm_roi"])
        self.assertFalse(current["telemetry"]["arm_roi"])
        page = render_telemetry_tab(historical)
        self.assertIn("Historical comparison only", page)
        self.assertIn("View the current learning period", page)
        self.assertIn("Current &lt;period&gt;", page)
        self.assertIn("No evaluated results yet", render_telemetry_tab(current))
        self.assertEqual(self.store.learning_period()["id"], 2)
        self.assertEqual(build_bandit_payload(self.cfg, self.store)["recent"], [])
        self.assertEqual(len(build_bandit_payload(self.cfg, self.store, period_id=1)["recent"]), 1)

    def test_period_selection_is_read_only_and_unknown_periods_are_rejected(self):
        self.run_record("old", 10)
        self.store.start_learning_period("Current", "New methods", now=100)
        server = create_web_server(self.cfg, host="127.0.0.1", port=0)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with closing(http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=10)) as conn:
                conn.request("GET", "/api/status?period=1")
                response = conn.getresponse()
                data = json.loads(response.read())
                self.assertEqual(response.status, 200)
                self.assertEqual(data["bandit"]["period"]["id"], 1)
                self.assertTrue(data["telemetry"]["arm_roi"])
                conn.request("GET", "/telemetry?period=2")
                response = conn.getresponse()
                self.assertEqual(response.status, 200)
                self.assertIn("No evaluated results yet", response.read().decode())
                for value in ("nope", "999"):
                    conn.request("GET", "/telemetry?period=" + value)
                    response = conn.getresponse()
                    response.read()
                    self.assertEqual(response.status, 400)
                self.assertEqual(self.store.learning_period()["id"], 2)
        finally:
            server.shutdown()
            server.server_close()
            thread.join()
