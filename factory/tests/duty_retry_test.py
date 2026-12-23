"""Bounded retries stay inside the existing Duty owner and promotion claim."""
import json
from contextlib import contextmanager
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from factory import duty_owner
from factory.config import FactoryConfig
from factory.dispatcher import Dispatcher
from factory.duty_officer import run_duty_audit, should_run_duty_audit
from factory.push import notify_needs_you
from factory.state import FactoryStore


class DutyRetryTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.cfg = FactoryConfig(state_db_path=root / "factory.db", repo_root=root,
                                 worktrees_root=root / "wts", score_gaps_dir=root / "gaps")
        self.store = FactoryStore(self.cfg.state_db_path)
        self.addCleanup(self.store.close)
        self.disp = Dispatcher(self.cfg, self.store)
        self.audit_calls = 0
        self.calls = []
        self.report = dict(action="flag_factory_bug", item="_fleet", diagnosis="Recovery stalls",
                           fix_scope="Fix factory/recovery.py", evidence="Timeout log")
        self.store.upsert_push_subscription(endpoint="https://fcm.googleapis.com/fcm/send/test",
                                           p256dh="test", auth="test", max_subscriptions=4)

    def audit(self, *args):
        self.audit_calls += 1
        return json.dumps(self.report)

    def run_repair(self, callback):
        return run_duty_audit(self.disp, force=True, audit_fn=self.audit, self_repair_fn=callback, now=1000)

    def record(self, store, brief, status):
        self.calls.append(brief)
        n = len(self.calls)
        store._conn.execute(
            "INSERT INTO self_repairs(repair_id,retro_id,item,attempt,status,review_notes,created_at) VALUES(?,?,?,?,?,?,?)",
            (f"repair-{n}", brief["retro_id"], brief["item"], n, status, "Handle real timeout transcripts", 1000))
        store._conn.commit()
        return dict(status=status, commit_sha="a" * 40, review_notes="Handle real timeout transcripts")

    def test_rejected_repair_retries_with_feedback_under_same_owner_and_claim(self):
        owners = []
        held = []
        @contextmanager
        def claim(*args, **kwargs):
            held.append(True)
            try:
                yield True, None
            finally:
                held.pop()
        def repair(cfg, store, brief):
            self.assertEqual(held, [True])
            owners.append(store.get_flag("duty_audit_token"))
            self.assertEqual(should_run_duty_audit(cfg, store, now=5000), (False, "in_flight_guard"))
            if self.calls:
                self.assertIn("Handle real timeout transcripts", brief["disposition_note"])
                return self.record(store, brief, "landed")
            return self.record(store, brief, "rejected_review")
        with patch("factory.split_review.factory_promotion_claim", claim):
            result = self.run_repair(repair)
        self.assertEqual(self.audit_calls, 1)
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(owners[0], owners[1])
        self.assertEqual(self.calls[0]["retro_id"], self.calls[1]["retro_id"])
        self.assertEqual(result["self_repair"]["status"], "landed")
        self.assertEqual(self.store.list_open_needs_you(), [])

    def test_two_failures_deliver_one_push_and_no_third_attempt(self):
        self.run_repair(lambda cfg, store, brief: self.record(store, brief, "failed_tests"))
        self.assertEqual(len(self.calls), 2)
        sent = []
        def sender(sub, message):
            sent.append(message)
            return 201
        self.assertEqual(notify_needs_you(self.cfg, self.store, sender=sender), 1)
        self.assertEqual(notify_needs_you(self.cfg, self.store, sender=sender), 0)
        self.run_repair(lambda *args: self.fail("Attempt budget reset"))
        self.assertEqual(len(sent), 1)
        self.assertEqual(len(self.store.list_open_needs_you(notify_only=True)), 1)

    def test_existing_first_failure_has_only_one_remaining_attempt_and_its_findings(self):
        from factory.duty_officer import _duty_bug_key
        key = _duty_bug_key(self.report["diagnosis"], self.report["fix_scope"])
        self.record(self.store, dict(retro_id=key, item="_fleet"), "rejected_review")
        def repair(cfg, store, brief):
            self.assertIn("Handle real timeout transcripts", brief["disposition_note"])
            return self.record(store, brief, "failed_tests")
        self.run_repair(repair)
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(len(self.store.list_open_needs_you(notify_only=True)), 1)

    def test_promotion_lock_deferral_does_not_spend_an_attempt(self):
        @contextmanager
        def busy(*args, **kwargs):
            yield False, None
        with patch("factory.split_review.factory_promotion_claim", busy):
            result = self.run_repair(lambda *args: self.fail("Ran without promotion ownership"))
        self.assertEqual(result["action"], "factory_self_repair_deferred")
        self.assertEqual(self.store.list_open_needs_you(), [])

    def test_claim_or_worker_exception_notifies_and_releases_owner(self):
        with patch("factory.split_review.factory_promotion_claim", side_effect=OSError("lock unavailable")):
            with self.assertRaises(OSError):
                self.run_repair(lambda *args: self.fail("worker ran"))
        self.assertEqual(self.store.get_flag("duty_activity"), "")
        self.assertEqual(len(self.store.list_open_needs_you(notify_only=True)), 1)

    def test_target_change_between_attempts_stops_and_notifies(self):
        self.store.upsert_item("target", "Target", requires_spec=False)
        self.report["item"] = "target"
        def repair(cfg, store, brief):
            result = self.record(store, brief, "rejected_review")
            store._conn.execute("UPDATE work_items SET round_count=round_count+1 WHERE item='target'")
            store._conn.commit()
            return result
        with self.assertRaisesRegex(RuntimeError, "target spec or round changed"):
            self.run_repair(repair)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(len(self.store.list_open_needs_you(notify_only=True)), 1)

    def test_missing_receipts_cannot_create_an_unbounded_loop(self):
        calls = []
        def repair(*args):
            calls.append(1)
            return {"status": "failed"}
        self.run_repair(repair)
        self.assertEqual(len(calls), 2)
        self.assertEqual(len(self.store.list_open_needs_you(notify_only=True)), 1)

    def test_newly_created_target_does_not_inherit_missing_target_authority(self):
        self.report["item"] = "missing"
        def repair(cfg, store, brief):
            result = self.record(store, brief, "rejected_review")
            store.upsert_item("missing", "New target", requires_spec=False)
            return result
        with self.assertRaisesRegex(RuntimeError, "target spec or round changed"):
            self.run_repair(repair)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(len(self.store.list_open_needs_you(notify_only=True)), 1)

    def test_normalized_deliberate_sleep_stops_remaining_attempt(self):
        def repair(cfg, store, brief):
            result = self.record(store, brief, "rejected_review")
            store.set_flag("sleep_mode", " draining ")
            return result
        with self.assertRaisesRegex(RuntimeError, "deliberate sleep"):
            self.run_repair(repair)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(len(self.store.list_open_needs_you(notify_only=True)), 1)

    def test_incident_key_and_authority_use_the_same_target_snapshot(self):
        self.store.upsert_item("target", "Target", requires_spec=False)
        self.report["item"] = "target"
        original = self.store.latest_review_for_item
        def advance(item):
            self.store._conn.execute("UPDATE work_items SET round_count=round_count+1 WHERE item=?", (item,))
            self.store._conn.commit()
            return original(item)
        with patch.object(self.store, "latest_review_for_item", side_effect=advance):
            with self.assertRaisesRegex(RuntimeError, "target spec or round changed"):
                self.run_repair(lambda *args: self.fail("Worker launched under changed authority"))
        self.assertEqual(len(self.store.list_open_needs_you(notify_only=True)), 1)

    def test_configuration_change_between_attempts_stops_before_reusing_merge_permission(self):
        from dataclasses import replace
        import hashlib
        from factory.config import StaleConfigurationError
        source = self.cfg.state_db_path.parent / "factory.toml"
        source.write_text("self_repair_auto_merge = true")
        self.cfg = replace(self.cfg, self_repair_auto_merge=True, _source_path=source,
                           _source_sha256=hashlib.sha256(source.read_bytes()).hexdigest())
        self.disp = Dispatcher(self.cfg, self.store)
        def repair(cfg, store, brief):
            result = self.record(store, brief, "rejected_review")
            source.write_text("self_repair_auto_merge = false")
            return result
        with self.assertRaises(StaleConfigurationError):
            self.run_repair(repair)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(len(self.store.list_open_needs_you(notify_only=True)), 1)

    def test_exception_alert_is_deduplicated_and_cleared_after_success(self):
        with patch("factory.split_review.factory_promotion_claim", side_effect=OSError("lock unavailable")):
            for _ in range(2):
                with self.assertRaises(OSError):
                    self.run_repair(lambda *args: self.fail("worker ran"))
        self.assertEqual(len(self.store.list_open_needs_you(notify_only=True)), 1)
        self.run_repair(lambda cfg, store, brief: self.record(store, brief, "landed"))
        self.assertEqual(self.store.list_open_needs_you(notify_only=True), [])
        self.assertEqual(notify_needs_you(self.cfg, self.store, sender=lambda *args: self.fail("stale push")), 0)

    def assert_terminal_notice_replaces_exception(self, status):
        with patch("factory.split_review.factory_promotion_claim", side_effect=OSError("lock unavailable")):
            with self.assertRaises(OSError):
                self.run_repair(lambda *args: self.fail("worker ran"))
        self.run_repair(lambda cfg, store, brief: self.record(store, brief, status))
        notices = self.store.list_open_needs_you(notify_only=True)
        self.assertEqual(len(notices), 1)
        self.assertNotIn("cannot continue", notices[0]["summary"])
        self.assertEqual(notify_needs_you(self.cfg, self.store, sender=lambda *_: 201), 1)
        self.assertEqual(notify_needs_you(self.cfg, self.store, sender=lambda *_: 201), 0)

    def test_staging_supersedes_old_exception_alert(self):
        self.assert_terminal_notice_replaces_exception("staged")

    def test_exhaustion_supersedes_old_exception_alert(self):
        self.assert_terminal_notice_replaces_exception("failed_tests")

    def test_second_default_execution_refreshes_quota_instead_of_reusing_audit_snapshot(self):
        from dataclasses import replace
        self.cfg = replace(self.cfg, reviewer_commands={"codex": ("unused",)})
        self.disp = Dispatcher(self.cfg, self.store)
        initial = {"original": "quota snapshot"}
        seen = []
        def execute(cfg, store, brief, **kwargs):
            seen.append(kwargs)
            return self.record(store, brief, "rejected_review" if len(seen) == 1 else "landed")
        with patch("factory.duty_officer.select_frontier_duty_arm", return_value=("codex", "astra", "high", "", ())), \
             patch("factory.duty_officer._invoke_one_cli_reviewer", return_value=("codex", "astra", "high", json.dumps(self.report))), \
             patch("factory.self_repair.execute_factory_self_repair", side_effect=execute):
            run_duty_audit(self.disp, force=True, quotas=initial, now=1000)
        self.assertEqual(len(seen), 2)
        self.assertIs(seen[0]["quotas"], initial)
        # None selects the existing live-quota collection in both worker and reviewer.
        self.assertIsNone(seen[1]["quotas"])
        self.assertGreater(seen[1]["now"], seen[0]["now"])

    def test_failed_terminal_notice_insert_does_not_erase_existing_alert(self):
        with patch("factory.split_review.factory_promotion_claim", side_effect=OSError("lock unavailable")):
            with self.assertRaises(OSError):
                self.run_repair(lambda *args: self.fail("worker ran"))
        old = self.store.list_open_needs_you(notify_only=True)[0]
        add = self.store.add_inbox_event
        def fail_terminal(**kwargs):
            if kwargs["category"] == "needs_you":
                raise RuntimeError("terminal insert failed")
            return add(**kwargs)
        with patch.object(self.store, "add_inbox_event", side_effect=fail_terminal):
            with self.assertRaisesRegex(RuntimeError, "terminal insert failed"):
                self.run_repair(lambda cfg, store, brief: self.record(store, brief, "failed_tests"))
        notices = self.store.list_open_needs_you(notify_only=True)
        self.assertEqual([e["id"] for e in notices], [old["id"]])
        self.assertEqual(notify_needs_you(self.cfg, self.store, sender=lambda *_: 201), 1)

    def test_superseded_exception_resolution_does_not_claim_promotion(self):
        with patch("factory.split_review.factory_promotion_claim", side_effect=OSError("lock unavailable")):
            with self.assertRaises(OSError):
                self.run_repair(lambda *args: self.fail("worker ran"))
        old = self.store.list_open_needs_you(notify_only=True)[0]
        self.run_repair(lambda cfg, store, brief: self.record(store, brief, "staged"))
        resolution = self.store._conn.execute("SELECT resolution FROM inbox_events WHERE id=?", (old["id"],)).fetchone()[0]
        self.assertEqual(resolution, "Superseded by staged repair awaiting promotion")

    def supersede_with_newer_audit(self):
        owner = duty_owner.record(self.store)
        owner["proc_start_ticks"] += 1
        self.store.set_flag("duty_activity", json.dumps(owner))
        run_duty_audit(self.disp, force=True, audit_fn=lambda *_: json.dumps({
            "action": "healthy", "diagnosis": "Newer audit", "evidence": "new evidence"}), now=2000)

    def assert_superseded_terminal_is_reported(self, terminal):
        def repair(cfg, store, brief):
            if terminal == "failed_tests" and not self.calls:
                return self.record(store, brief, "rejected_review")
            result = self.record(store, brief, terminal)
            self.supersede_with_newer_audit()
            return result
        self.run_repair(repair)
        self.assertEqual(len(self.store.list_open_needs_you(notify_only=True)), 1)
        self.assertEqual(json.loads(self.store.get_flag("last_duty_audit_json"))["diagnosis"], "Newer audit")
        self.assertEqual(notify_needs_you(self.cfg, self.store, sender=lambda *_: 201), 1)
        self.assertEqual(notify_needs_you(self.cfg, self.store, sender=lambda *_: 201), 0)

    def test_superseded_staged_result_still_reports_terminal_outcome(self):
        self.assert_superseded_terminal_is_reported("staged")

    def test_superseded_exhausted_result_still_reports_terminal_outcome(self):
        self.assert_superseded_terminal_is_reported("failed_tests")

    def test_superseded_owner_cannot_launch_remaining_attempt(self):
        def repair(cfg, store, brief):
            result = self.record(store, brief, "rejected_review")
            self.supersede_with_newer_audit()
            return result
        with self.assertRaisesRegex(RuntimeError, "owner was superseded"):
            self.run_repair(repair)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(json.loads(self.store.get_flag("last_duty_audit_json"))["diagnosis"], "Newer audit")
