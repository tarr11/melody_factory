"""A failed Steward call leaves the same paused worker run due for diagnosis."""

from dataclasses import replace
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from factory.bandit import ModelCardSpec, PoolQuotaSnapshot
from factory.config import FactoryConfig, PoolConfig
from factory.dispatcher import Dispatcher
from factory.reviewer import select_cross_vendor_reviewer
from factory.state import FactoryStore
from factory.steward import (
    PAUSED_DIAGNOSIS_TIMEOUT_SECONDS,
    detect_steward_incidents,
    run_steward_sweep,
    select_steward_arm,
)
from factory.tests.recovery_stop_test import PROHIBITION


class StewardRetryTests(unittest.TestCase):
    item = "stage2-workflow-continuation-S1"
    run_id = "run-stage2-workflow-continuation-s1-r1-5bea7367"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        commands = {p: ("fixture", "{model}", "{result_path}") for p in ("first", "other")}
        self.cfg = FactoryConfig(root / "state.db", root / "wts", root / "gaps", repo_root=root,
            pools={p: PoolConfig(p) for p in commands}, reviewer_commands=commands,
            model_cards=(
                ModelCardSpec("first", "primary", ("high",), 3),
                ModelCardSpec("other", "alias", ("high",), 3),
                ModelCardSpec("other", "fallback", ("high",), 3),
                ModelCardSpec("first", "weak", ("high",), 2),
            ), model_cli_ids={"other:alias": "primary"})
        self.quotas = {p: PoolQuotaSnapshot(p, 90, 4) for p in commands}
        self.store = FactoryStore(self.cfg.state_db_path)
        self.addCleanup(lambda: self.store.close())
        self.store.upsert_item(self.item, "Workflow continuation", requires_spec=False, now=1)
        self.pause(self.run_id, 10)
        self.calls = []
        self.replies = []
        cli = patch("factory.reviewer.subprocess.run", side_effect=self.launch)
        cli.start()
        self.addCleanup(cli.stop)

    def pause(self, run_id, now):
        self.store.record_run_start(run_id=run_id, item=self.item, worktree_slug="slice",
            round_number=1, arm_key="build:worker:high:other", pid=1, pgid=1,
            model="worker", effort="high", pool="other", now=now)
        self.store.finish_run_record(run_id, status="failed", exit_code=1,
            failure_class="review_reject:bug", now=now + 1)
        self.store.update_item_state(self.item, status="paused_diagnosis", round_count=1,
            consecutive_failures=1, last_failure_sig="review_reject:bug", now=now + 2)

    def launch(self, argv, **kwargs):
        command, model, result = argv
        self.assertEqual(command, "fixture")
        self.calls.append((model, Path(result), kwargs["timeout"]))
        reply = self.replies.pop(0)
        if reply == "timeout":
            Path(result).write_text('{"action":"rerun","diagnosis":"partial"}')
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
        return subprocess.CompletedProcess(argv, 0, reply.encode(), b"")

    def sweep(self, now):
        return run_steward_sweep(Dispatcher(self.cfg, self.store), quotas=self.quotas, now=now)

    def due(self, now):
        return [i.run_id for i in detect_steward_incidents(self.cfg, self.store, now=now)]

    def record(self, action, *, item=None, run_id=None, now=100):
        self.store.record_steward_action(item=item or self.item, run_id=run_id or self.run_id,
            incident_kind="paused_diagnosis", steward_pool="first", steward_model="primary",
            steward_effort="high", action=action, diagnosis="Legacy action", now=now)

    def test_steward_timeouts_persist_across_pauses_and_only_a_steward_success_resets_them(self):
        self.cfg = replace(self.cfg, arms=tuple(a for a in self.cfg.arms if a.model != "alias"))
        decision = '{"action":"park","diagnosis":"Wait for the prerequisite"}'
        self.replies = ["timeout", "timeout", decision, decision]
        for run, now in (("a", 10), ("b", 20)):
            self.store.record_role_arm_outcome(run_id=run, item=run, melody_class="diff_review",
                pool="first", model="primary", effort="high", succeeded=False, duration_sec=900,
                detail="error:TimeoutExpired", now=now)
        self.sweep(100)
        self.pause("second", 150)
        self.sweep(230)
        self.assertEqual([c[0] for c in self.calls], ["primary", "primary"])
        self.store.close()
        self.store = FactoryStore(self.cfg.state_db_path)
        self.store.record_role_arm_outcome(run_id="retro", item=self.item, melody_class="diagnosis",
            pool="first", model="primary", effort="high", succeeded=True, duration_sec=1,
            detail="retrospective_facilitator", now=240)
        self.store.record_steward_action(item="_fleet", run_id=None, incident_kind="duty_audit",
            steward_pool="first", steward_model="primary", steward_effort="high",
            action="healthy", diagnosis="No action", now=245)
        self.pause("third", 250)
        self.sweep(360)
        self.assertEqual(self.calls[-1][0], "fallback")
        self.assertEqual(select_cross_vendor_reviewer(self.cfg, "other", quotas=self.quotas,
            review_stage="diagnosis", now=370)[:2], ("first", "primary"))
        self.pause("fourth", 400)
        self.quotas["other"] = PoolQuotaSnapshot("other", 0, 4)
        self.sweep(490)
        self.assertEqual([c[0] for c in self.calls], ["primary", "primary", "fallback", "primary"])
        self.quotas["other"] = PoolQuotaSnapshot("other", 90, 4)
        self.assertEqual(select_steward_arm(self.cfg, quotas=self.quotas,
            exclude_pools={"other"}, now=500)[:2], ("first", "primary"))
        self.assertEqual(len(self.store.list_runs()), 4)

    def test_timeout_then_one_fresh_diagnosis_after_cooldown(self):
        self.store.record_review(run_id=self.run_id, item=self.item, reviewer_pool="other",
            reviewer_model="reviewer", spec_sha256="a" * 64, diff_sha256="b" * 64, verdict="reject",
            rejection_reason="bug", notes="Publication after lease expiry", duration_sec=1, now=15)
        reviews = self.store.list_reviews()
        before = self.store.get_item(self.item)
        self.replies = ["timeout", '{"action":"rerun","diagnosis":"Repair lease expiry"}']
        self.assertEqual(self.sweep(100), [])
        self.assertEqual(self.store.get_item(self.item), before)
        error, = self.store.list_steward_actions()
        self.assertEqual(error["action"], "steward_error")
        self.assertIn("TimeoutExpired", error["diagnosis"])
        self.assertFalse(self.store.get_flag("steward_activity"))
        self.assertEqual(self.sweep(219), [])
        self.assertEqual(self.due(220), [self.run_id])
        outcome, = self.sweep(220)
        self.assertEqual(outcome["action"], "rerun")
        self.assertEqual([call[0] for call in self.calls], ["primary", "fallback"])
        self.assertEqual(PAUSED_DIAGNOSIS_TIMEOUT_SECONDS, 900)
        self.assertTrue(all(0 < call[2] <= PAUSED_DIAGNOSIS_TIMEOUT_SECONDS for call in self.calls))
        after = self.store.get_item(self.item)
        self.assertEqual((after.status, after.round_count, after.max_rounds), ("queued", 1, before.max_rounds))
        self.assertIn("Repair lease expiry", after.diagnosis_note)
        self.assertEqual(self.store.list_reviews(), reviews)
        self.assertEqual(after.review_verdict, "reject")
        self.assertEqual(self.store.list_steward_actions()[0]["steward_model"], "fallback")
        self.store.update_item_state(self.item, status="paused_diagnosis", now=400)
        self.assertEqual(self.due(500), [])

    def test_existing_timeout_uses_an_eligible_alternative_even_after_fleet_churn(self):
        self.record("steward_error")
        for n in range(41):
            self.record("rerun", item="unrelated", run_id=f"other-{n}", now=101)
        self.assertEqual(self.due(219), [])
        self.assertEqual(self.due(220), [self.run_id])
        self.quotas["other"] = PoolQuotaSnapshot("other", 0, 4)
        self.assertEqual(self.sweep(220), [])
        self.assertFalse(self.calls)
        self.quotas["other"] = PoolQuotaSnapshot("other", 90, 4)
        self.replies = ['{"action":"rerun","diagnosis":"Repair the leak"}']
        self.assertEqual(self.sweep(350)[0]["action"], "rerun")
        self.assertEqual([call[0] for call in self.calls], ["fallback"])

    def test_exhaustion_is_reported_once_and_bound_to_the_paused_run(self):
        before = self.store.get_item(self.item)
        self.replies = ["timeout", "invalid diagnosis"]
        self.sweep(100)
        self.sweep(220)
        self.assertEqual([call[0] for call in self.calls], ["primary", "fallback"])
        self.assertEqual(self.store.get_item(self.item), before)
        self.assertEqual([a["action"] for a in self.store.list_steward_actions()],
                         ["steward_exhausted", "steward_error"])
        self.store.close()
        self.store = FactoryStore(self.cfg.state_db_path)
        for n in range(41):
            self.record("rerun", item="unrelated", run_id=f"other-{n}", now=250)
        self.assertEqual(self.due(5000), [])
        self.assertEqual(self.sweep(5000), [])
        alert, = self.store.list_inbox_events(unresolved_only=True)
        self.assertEqual((alert["item"], alert["category"]), (self.item, "factory_plumbing"))
        self.assertIn("exhausted", alert["summary"].lower())
        for part in (self.run_id, "primary", "fallback", "ValueError"):
            self.assertIn(part, alert["detail"])
        self.pause("next-run", 5010)
        self.assertEqual(self.due(5100), ["next-run"])

    def test_no_alternative_reports_exhaustion_without_using_an_alias_or_weaker_model(self):
        self.cfg = replace(self.cfg, arms=tuple(a for a in self.cfg.arms if a.model != "fallback"))
        self.record("steward_error")
        self.sweep(220)
        self.sweep(500)
        self.assertFalse(self.calls)
        alert, = self.store.list_inbox_events()
        self.assertIn("No alternative", alert["detail"])
        self.assertEqual(self.store.get_item(self.item).status, "paused_diagnosis")

    def test_same_pool_alternative_has_a_separate_result_path_and_no_third_attempt(self):
        self.cfg = replace(self.cfg, arms=(), model_cards=tuple(
            ModelCardSpec("first", model, ("high",), 3) for model in ("primary", "second", "third")))
        self.replies = ["timeout", "timeout"]
        for now in (100, 220, 340):
            self.sweep(now)
        self.assertEqual([call[0] for call in self.calls], ["primary", "second"])
        self.assertNotEqual(self.calls[0][1], self.calls[1][1])
        self.assertEqual(len(self.store.list_inbox_events()), 1)

    def test_retry_cannot_authorize_an_unevidenced_round_at_the_cap(self):
        self.store.update_item_state(self.item, status="paused_diagnosis", round_count=4, now=50)
        self.record("steward_error")
        self.replies = ['{"action":"rerun","diagnosis":"Try again"}']
        self.sweep(220)
        self.assertEqual([call[0] for call in self.calls], ["fallback"])
        row = self.store.get_item(self.item)
        self.assertEqual((row.status, row.round_count, row.max_rounds), ("parked", 4, 4))

    def test_recovery_stop_prevents_a_retry(self):
        self.record("steward_error")
        self.store.record_proxy_decision(item=self.item, run_id=self.run_id, source_role="factory_steward",
            question="Keep repairing?", decision_made=PROHIBITION, why="Repeated failure",
            undo_how="Override at review", status="proxy_decided", now=110)
        self.assertEqual(self.due(220), [])
        self.assertEqual(self.sweep(220), [])
        self.assertFalse(self.calls)

    def test_weekly_exhausted_alternative_falls_back_once_to_sole_quota_eligible_model(self):
        self.record("steward_error")
        self.quotas["other"] = PoolQuotaSnapshot(
            "other", remaining_pct=0.0, hours_until_reset=4.0,
            weekly_remaining_pct=0.0, weekly_hours_until_reset=46.7,
        )
        self.replies = ['{"action":"rerun","diagnosis":"Retry on sole weekly-eligible model"}']
        outcome, = self.sweep(220)
        self.assertEqual(outcome["action"], "rerun")
        self.assertEqual([call[0] for call in self.calls], ["primary"])
        self.assertEqual(self.store.get_item(self.item).status, "queued")

    def test_weekly_exhausted_fallback_failure_still_exhausts_without_third_attempt(self):
        self.record("steward_error")
        self.quotas["other"] = PoolQuotaSnapshot(
            "other", remaining_pct=0.0, hours_until_reset=4.0,
            weekly_remaining_pct=0.0, weekly_hours_until_reset=46.7,
        )
        self.replies = ["timeout"]
        self.assertEqual(self.sweep(220), [])
        self.assertEqual([call[0] for call in self.calls], ["primary"])
        self.assertEqual(
            [a["action"] for a in self.store.list_steward_actions()],
            ["steward_exhausted", "steward_error"],
        )
        self.assertEqual(self.due(500), [])
        self.assertEqual(self.sweep(500), [])
        self.assertEqual(len(self.calls), 1)
