"""Recovery has one authoritative transition: a stopped approach is never renewed, then clears on real change."""

from __future__ import annotations

import json
from pathlib import Path
import signal
import sqlite3
import tempfile
import unittest

from factory.bandit import PoolQuotaSnapshot
from factory.config import FactoryConfig
from factory.dispatcher import Dispatcher
from factory.spec import validate_acceptance_spec
from factory.state import FactoryStore, prohibits_recovery
from factory.steward import detect_steward_incidents, run_steward_sweep

PROHIBITION = ("Do not authorize further incremental repair under the current plan "
               "until an approved amendment or replacement lands.")
QUOTAS = {"codex": PoolQuotaSnapshot("codex", 90.0, 4.0), "agy": PoolQuotaSnapshot("agy", 90.0, 4.0)}


def spec_text(item: str, outcome: str) -> str:
    return (f"item: {item}\nallowed_languages: docs\nOutcome: {outcome}\nNon-goals: Preserve existing behavior.\n"
            "Sketch: Change one documented path.\nAcceptance: The documented path passes its focused check.\n")


class RecoveryStopCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cfg = FactoryConfig.default_for_root(Path(tmp.name))
        self.store = FactoryStore(self.cfg.state_db_path)
        self.addCleanup(self.store.close)
        self.disp = Dispatcher(self.cfg, self.store, killpg_fn=lambda *_: None, is_pgid_alive=lambda _: True)
        self.store.upsert_item("item-a", "First synthetic item", requires_spec=False, now=1)

    # --- helpers -----------------------------------------------------------------------------
    def approve(self, item: str, outcome: str, *, now: float, approved_by: str = "owner") -> str:
        spec = validate_acceptance_spec(spec_text(item, outcome), approved_by=approved_by)
        self.store.attach_spec(spec, now=now)
        return spec.spec_sha256

    def prohibit(self, *, item: str = "item-a", now: float = 100.0, text: str = PROHIBITION,
                 status: str = "proxy_decided", question: str = "Keep repairing?") -> int:
        decision = self.store.record_proxy_decision(
            item=item, run_id=None, source_role="factory_steward", question=question, decision_made=text,
            why="Repeated failure", undo_how="Override at review", status=status, now=now)
        return decision

    def retrospective(self, *, item: str = "item-a", at: float, disposition: str = "split_item",
                      run_id: str | None = None) -> str:
        run_id = run_id or f"run-{item}-retro-{int(at)}"
        retro_id = f"retro-{run_id}"
        with self.store._conn:
            self.store._conn.execute(
                "INSERT INTO retrospectives(retro_id,run_id,item,round_number,failure_class,root_cause_class,"
                "pattern_key,timeline_json,local_rationality,whys_json,disposition,disposition_note,actions_json,"
                "status,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (retro_id, run_id, item, 1, "review_reject:bug", "item_code", "same-defect-again", "[]", "n/a",
                 "[]", disposition, "Split the work into reviewable slices.", "[]", "concluded", at))
        return retro_id

    def fail_run(self, item: str, run_id: str, *, started: float, ended: float, head: str = "a" * 40,
                 round_number: int = 1) -> None:
        self.store.record_run_start(
            run_id=run_id, item=item, worktree_slug=item, round_number=round_number,
            arm_key="single_module_rust:terra:high:codex", pid=1, pgid=1, proc_start_ticks=1,
            stage="build", model="terra", effort="high", pool="codex", now=started)
        self.store.finish_run_record(run_id, status="failed", exit_code=1, head_sha=head,
                                     failure_class="review_reject:bug", now=ended)

    def at_cap(self, item: str = "item-a", *, now: float = 100.0) -> None:
        self.store.update_item_state(item, status="paused_diagnosis", round_count=4, consecutive_failures=4, now=now)

    def checkpoint_steward(self, calls: list[str] | None = None, *, before=None):
        def steward(incident, prompt):
            if calls is not None:
                calls.append(incident.item)
            if before is not None:
                before()
            return json.dumps({"action": "rerun", "diagnosis": "Progress reviewed",
                               "evidence": "Finding one resolved; finding two remains",
                               "fix_scope": "Fix the remaining finding only"})
        return steward

    def open_alerts(self) -> list[dict]:
        return self.store.list_open_needs_you()

    def snapshot(self, item: str = "item-a") -> tuple:
        row = self.store.get_item(item)
        return (row.status, row.round_count, row.max_rounds, row.cap_lifted, row.consecutive_failures,
                row.park_reason, row.diagnosis_note)


class ChainTests(RecoveryStopCase):
    def test_prohibition_then_renewal_then_retrospective_stop_changes_nothing_until_reviewed_change(self):
        self.at_cap()
        self.prohibit(now=200)
        before = self.snapshot()
        calls: list[str] = []
        applied = run_steward_sweep(self.disp, steward_fn=self.checkpoint_steward(calls), now=500)
        # Steward is not even woken for a stopped item, and nothing was recorded or applied.
        self.assertEqual((applied, calls, self.store.list_steward_actions()), ([], [], []))
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.store.recovery_stop("item-a").kind, "owner_decision")

        # The owner decision is superseded; a Retrospective split_item recurrence stop takes over.
        with self.store._conn:
            self.store._conn.execute("UPDATE proxy_decisions SET status='superseded'")
        self.assertIsNone(self.store.recovery_stop("item-a"))
        self.retrospective(at=600)
        stop = self.store.recovery_stop("item-a")
        self.assertEqual((stop.kind, stop.since), ("retrospective", 600.0))
        self.assertEqual(run_steward_sweep(self.disp, steward_fn=self.checkpoint_steward(calls), now=700), [])
        self.assertEqual(self.snapshot(), before)
        row = self.store.get_item("item-a")
        with self.assertRaises(ValueError):
            self.store.continue_after_checkpoint(row, evidence="Progress", fix_scope="Repair")
        with self.assertRaises(ValueError):
            self.store.lift_cap_once("item-a")
        self.assertFalse(self.store.update_item_state("item-a", status="queued", consecutive_failures=0))
        self.assertEqual(self.snapshot(), before)

        # An approved changed spec recorded AT the stop time is not "after" it.
        self.approve("item-a", "Replace the first approach.", now=600)
        self.assertIsNotNone(self.store.recovery_stop("item-a"))
        # Strictly later: the changed spec clears the stop and the checkpoint renews exactly one attempt.
        self.approve("item-a", "Replace the approach again with a smaller one.", now=700)
        self.assertIsNone(self.store.recovery_stop("item-a"))
        applied = run_steward_sweep(self.disp, steward_fn=self.checkpoint_steward(calls), now=800)
        after = self.store.get_item("item-a")
        self.assertEqual((after.status, after.max_rounds, after.cap_lifted), ("queued", 5, False))
        self.assertEqual([a["action"] for a in applied], ["rerun"])

    def test_prior_spec_change_before_the_failure_still_blocks_renewal(self):
        v1 = self.approve("item-a", "First approved approach.", now=50)
        with self.store._conn:  # a V1 review recorded at t=100
            self.store._conn.execute(
                "INSERT INTO reviews(run_id,item,reviewer_pool,reviewer_model,spec_sha256,diff_sha256,verdict,"
                "rejection_reason,notes,duration_sec,created_at) VALUES ('run-v1','item-a','codex','terra',?,"
                "'d1','reject','bug','notes',1.0,100)", (v1,))
        v2 = self.approve("item-a", "Second approved approach.", now=150)
        self.assertNotEqual(v1, v2)
        self.fail_run("item-a", "run-v2", started=160, ended=200)
        self.retrospective(at=250, run_id="run-v2")
        stop = self.store.recovery_stop("item-a")
        self.assertIsNotNone(stop, "a spec changed before the stop must not clear it")
        self.assertEqual(stop.since, 250.0)
        self.assertEqual(self.store.get_item("item-a").spec_changed_at, 150.0)
        self.assertFalse(self.store.update_item_state("item-a", status="queued", consecutive_failures=0))

    def test_unchanged_reapproval_or_unapproved_draft_never_clears_a_stop(self):
        self.approve("item-a", "Approved approach.", now=50)
        self.retrospective(at=250)
        self.approve("item-a", "Approved approach.", now=300, approved_by="another-owner")
        self.assertIsNotNone(self.store.recovery_stop("item-a"))
        draft = validate_acceptance_spec(spec_text("item-a", "A different drafted approach."))
        self.store.attach_spec(draft, now=320)
        self.assertIsNotNone(self.store.recovery_stop("item-a"), "an unapproved draft is not an approval")
        self.store.approve_spec("item-a", "owner", now=340)
        self.assertIsNone(self.store.recovery_stop("item-a"), "approving the changed draft clears the stop")
        self.assertEqual(self.store.get_item("item-a").spec_changed_at, 340.0)
        self.assertIsNone(self.store.recovery_stop("missing-item"))


class ExpiryTests(RecoveryStopCase):
    def test_stopped_item_never_parks_after_the_checkpoint_deadline_or_alerts_twice(self):
        self.at_cap(now=100)
        self.retrospective(at=150)
        row = self.store.get_item("item-a")
        self.assertFalse(self.store.expire_progress_checkpoint(row, now=100 + 900))
        before = self.snapshot()
        for tick in (1000, 5000, 90000):
            run_steward_sweep(self.disp, now=tick)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.store.get_item("item-a").status, "paused_diagnosis")
        self.assertEqual(self.open_alerts(), [])
        self.assertEqual(self.store.list_inbox_events(), [])

    def test_unstopped_item_still_expires_with_one_owner_alert(self):
        self.at_cap(now=100)
        run_steward_sweep(self.disp, now=1000)
        run_steward_sweep(self.disp, now=2000)
        self.assertEqual(self.store.get_item("item-a").status, "parked")
        self.assertEqual(len(self.open_alerts()), 1)

    def test_expiry_reads_the_stop_inside_its_own_write_transaction(self):
        self.at_cap(now=100)
        stale = self.store.get_item("item-a")
        self.prohibit(now=500)
        self.assertFalse(self.store.expire_progress_checkpoint(stale, now=5000))
        self.assertEqual(self.store.get_item("item-a").status, "paused_diagnosis")


class DesignResetTests(RecoveryStopCase):
    def setUp(self) -> None:
        super().setUp()
        self.store.upsert_item("design-a", "Synthetic design", pipeline_stage="design", requires_spec=True, now=1)
        self.store.update_item_state("design-a", status="running", round_count=2, consecutive_failures=2,
                                     diagnosis_note="Earlier failure evidence", now=2)

    def test_reset_for_build_is_inert_under_a_stop(self):
        self.prohibit(item="design-a", now=100)
        before = self.store.get_item("design-a")
        sha = self.store.attach_design("design-a", "# Design\nOne bounded change.", approved_by="reviewer",
                                       reset_for_build=True, now=200)
        after = self.store.get_item("design-a")
        self.assertEqual(after.design_sha256, sha)
        for field in ("status", "round_count", "consecutive_failures", "pipeline_stage", "task_class",
                      "diagnosis_note", "max_rounds", "cap_lifted"):
            self.assertEqual(getattr(after, field), getattr(before, field), field)
        self.assertEqual(self.store.list_inbox_events(), [])

    def test_reset_for_build_still_resets_without_a_stop(self):
        self.store.attach_design("design-a", "# Design\nOne bounded change.", approved_by="reviewer",
                                 reset_for_build=True, now=200)
        after = self.store.get_item("design-a")
        self.assertEqual((after.status, after.round_count, after.consecutive_failures, after.pipeline_stage,
                          after.diagnosis_note), ("queued", 0, 0, "build", None))

    def test_reset_proceeds_once_a_changed_spec_is_approved_after_the_stop(self):
        self.prohibit(item="design-a", now=100)
        self.approve("design-a", "A replacement approach for the design.", now=300)
        self.store.attach_design("design-a", "# Design\nReplacement.", approved_by="reviewer",
                                 reset_for_build=True, now=400)
        self.assertEqual(self.store.get_item("design-a").status, "queued")


class StewardRefusalTests(RecoveryStopCase):
    def setUp(self) -> None:
        super().setUp()
        self.store.upsert_item("item-b", "Second synthetic item", requires_spec=False, group_id="g", now=1)
        self.store.update_item_state("item-a", status="paused_diagnosis", round_count=1, consecutive_failures=2,
                                     last_failure_sig="exit:1", now=100)

    def race(self, action: dict) -> tuple[list, tuple]:
        def steward(incident, prompt):
            self.prohibit(now=300)  # the owner's prohibition lands while Steward deliberates
            return json.dumps(action)
        before = self.snapshot()
        applied = run_steward_sweep(self.disp, steward_fn=steward, now=400)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.store.list_steward_actions(), [], "a refused action must not suppress diagnosis")
        return applied, before

    def test_refused_rerun_is_neither_recorded_nor_applied(self):
        applied, _ = self.race({"action": "rerun", "diagnosis": "Try again", "fix_scope": "Same approach"})
        self.assertEqual(applied, [])

    def test_refused_regrouping_mutates_no_atomic_group(self):
        applied, _ = self.race({"action": "group_coupled_items", "diagnosis": "Land together",
                                "atomic_group": "pair", "coupled_items": ["item-a", "item-b"]})
        self.assertEqual(applied, [])
        self.assertEqual([self.store.get_item(i).atomic_group for i in ("item-a", "item-b")], [None, None])

    def test_stopped_sibling_blocks_regrouping_of_the_whole_group(self):
        self.prohibit(item="item-b", now=300)
        steward = lambda incident, prompt: json.dumps({
            "action": "group_coupled_items", "diagnosis": "Land together", "atomic_group": "pair",
            "coupled_items": ["item-a", "item-b"]})
        # item-a's own incident is live, but one group member is stopped, so nothing is grouped or requeued.
        self.assertEqual(run_steward_sweep(self.disp, steward_fn=steward, now=400), [])
        self.assertEqual([self.store.get_item(i).atomic_group for i in ("item-a", "item-b")], [None, None])
        self.assertEqual(self.store.get_item("item-a").status, "paused_diagnosis")

    def test_refused_promote_escalate_and_park_change_nothing(self):
        for action in ({"action": "promote_to_build", "diagnosis": "Promote", "fix_scope": "tests"},
                       {"action": "escalate", "diagnosis": "Ask", "question_for_doug": "Continue?"},
                       {"action": "park", "diagnosis": "Compiler gap", "park_reason": "missing construct"}):
            with self.subTest(action=action["action"]):
                self.store.update_item_state("item-a", status="paused_diagnosis")
                self.race(action)
                with self.store._conn:
                    self.store._conn.execute("UPDATE proxy_decisions SET status='superseded'")

    def test_diagnosing_a_factory_bug_is_still_allowed_while_stopped(self):
        self.prohibit(now=300)
        applied = run_steward_sweep(self.disp, now=400, steward_fn=lambda i, p: json.dumps(
            {"action": "flag_factory_bug", "diagnosis": "Provider outage"}))
        # Detection skips the stopped item, so the incident is only reachable when the stop races in.
        self.assertEqual(applied, [])

        def steward(incident, prompt):
            self.prohibit(now=500)
            return json.dumps({"action": "flag_factory_bug", "diagnosis": "Provider outage", "fix_scope": "Retry"})
        with self.store._conn:
            self.store._conn.execute("DELETE FROM proxy_decisions")
        applied = run_steward_sweep(self.disp, steward_fn=steward, now=600)
        self.assertEqual([a["action"] for a in applied], ["flag_factory_bug"])

    def test_unstopped_rerun_group_and_checkpoint_renewal_still_work(self):
        applied = run_steward_sweep(self.disp, now=400, steward_fn=lambda i, p: json.dumps(
            {"action": "rerun", "diagnosis": "Fix the helper", "fix_scope": "Narrow"}))
        self.assertEqual([a["action"] for a in applied], ["rerun"])
        self.assertEqual(self.store.get_item("item-a").status, "queued")
        self.assertEqual([a["action"] for a in self.store.list_steward_actions()], ["rerun"])

        self.store.update_item_state("item-a", status="paused_diagnosis", now=500)
        run_steward_sweep(self.disp, now=900, steward_fn=lambda i, p: json.dumps({
            "action": "group_coupled_items", "diagnosis": "Land together", "atomic_group": "pair",
            "coupled_items": ["item-a", "item-b"]}))
        self.assertEqual([self.store.get_item(i).atomic_group for i in ("item-a", "item-b")], ["pair", "pair"])

        self.store.update_item_state("item-a", status="paused_diagnosis", round_count=4, now=1000)
        run_steward_sweep(self.disp, steward_fn=self.checkpoint_steward(), now=1500)
        renewed = self.store.get_item("item-a")
        self.assertEqual((renewed.status, renewed.max_rounds, renewed.cap_lifted), ("queued", 5, False))

    def test_checkpoint_renewal_refused_when_the_stop_races_in(self):
        self.at_cap(now=100)
        applied = run_steward_sweep(
            self.disp, steward_fn=self.checkpoint_steward(before=lambda: self.prohibit(now=300)), now=500)
        self.assertEqual((applied, self.store.list_steward_actions()), ([], []))
        row = self.store.get_item("item-a")
        self.assertEqual((row.status, row.max_rounds, row.cap_lifted), ("paused_diagnosis", 4, False))
        self.assertEqual(self.open_alerts(), [])

    def test_detection_skips_only_the_stopped_items_renewal_incidents(self):
        self.retrospective(at=150)
        self.assertEqual(detect_steward_incidents(self.cfg, self.store, now=1000), [])
        self.approve("item-a", "A changed approved approach.", now=200)
        self.assertEqual([i.kind for i in detect_steward_incidents(self.cfg, self.store, now=1000)],
                         ["paused_diagnosis"])


class DispatcherTests(RecoveryStopCase):
    def setUp(self) -> None:
        super().setUp()
        self.store.upsert_item("item-q", "Queued synthetic item", requires_spec=False, now=1)
        self.store.update_item_state("item-a", status="landed", now=2)

    def start(self, item: str = "item-q"):
        return self.disp.dispatch_one(item, base_sha="b" * 40, quotas=QUOTAS, launcher=lambda *_: (4100, 4100))

    def test_stopped_item_is_neither_selected_nor_dispatched(self):
        self.assertEqual([r.item for r in self.disp.select_dispatchable_items(quotas=QUOTAS)], ["item-q"])
        self.prohibit(item="item-q", now=100)
        self.assertEqual(self.disp.select_dispatchable_items(quotas=QUOTAS), [])
        with self.assertRaises(ValueError):
            self.start()
        self.assertEqual(self.store.list_runs_for_item("item-q"), [])
        self.approve("item-q", "A changed approved approach.", now=200)
        self.assertEqual([r.item for r in self.disp.select_dispatchable_items(quotas=QUOTAS)], ["item-q"])

    def test_failed_run_is_held_not_requeued_when_a_stop_races_in(self):
        run = self.start()
        self.prohibit(item="item-q", now=100)
        outcome = self.disp.complete_run(run.run_id, exit_code=1, failure_signature="exit:1", now=200)
        row = self.store.get_item("item-q")
        self.assertEqual((outcome, row.status, row.round_count), ("paused_diagnosis", "paused_diagnosis", 1))
        self.assertEqual(row.consecutive_failures, 1)
        self.assertIn("[Recovery stop]", row.diagnosis_note)
        self.assertEqual(self.store.get_run(run.run_id)["status"], "failed")

    def test_failed_run_requeues_normally_without_a_stop(self):
        run = self.start()
        outcome = self.disp.complete_run(run.run_id, exit_code=1, failure_signature="exit:1", now=200)
        self.assertEqual((outcome, self.store.get_item("item-q").status), ("queued", "queued"))

    def test_stopping_a_worker_does_not_requeue_a_stopped_item(self):
        run = self.start()
        self.prohibit(item="item-q", now=100)
        self.assertTrue(self.disp.stop_run_by_session_id(run.run_id, sig=signal.SIGTERM, now=200))
        row = self.store.get_item("item-q")
        self.assertEqual((row.status, row.round_count), ("paused_diagnosis", 1))

    def test_design_completion_under_a_stop_waits_instead_of_building(self):
        self.store.upsert_item("design-q", "Synthetic design", pipeline_stage="design", requires_spec=False, now=1)
        run = self.start("design-q")
        self.prohibit(item="design-q", now=100)
        outcome = self.disp.complete_run(run.run_id, exit_code=0, completed_design_text="# Design\nBounded.",
                                         design_approved_by="reviewer", now=200)
        row = self.store.get_item("design-q")
        self.assertEqual((outcome, row.status, row.pipeline_stage, row.round_count),
                         ("paused_diagnosis", "paused_diagnosis", "design", 1))

    def test_clean_completion_under_a_stop_still_lands(self):
        run = self.start()
        self.prohibit(item="item-q", now=100)
        outcome = self.disp.complete_run(run.run_id, exit_code=0, branch_ref="refs/heads/w", head_sha="c" * 40, now=200)
        self.assertEqual((outcome, self.store.get_item("item-q").status), ("ready_to_land", "ready_to_land"))


class StopRecognitionTests(RecoveryStopCase):
    def test_only_prohibitions_of_the_unchanged_approach_stop_an_item(self):
        for text in (PROHIBITION,
                     "No further incremental repairs; replace the plan.",
                     "Further attempts under the unchanged approach are not authorized until a reviewed replacement lands.",
                     "The owner has halted more repair rounds until a replacement spec is approved."):
            self.assertTrue(prohibits_recovery(text), text)
        for text in ("Do not retry requests that return 4xx.", "Proceed with the retry; the prior approach is sound.",
                     "Do not escalate; retry once under the current plan.", "Rerun with a larger timeout.", ""):
            self.assertFalse(prohibits_recovery(text), text)

    def test_decision_status_scope_and_override(self):
        self.store.upsert_item("item-b", "Second synthetic item", requires_spec=False, now=1)
        deferred = self.prohibit(status="deferred", now=100)
        self.assertIsNone(self.store.recovery_stop("item-a"))
        with self.store._conn:
            self.store._conn.execute("UPDATE proxy_decisions SET status='parked_for_doug' WHERE id=?", (deferred,))
        self.assertIsNone(self.store.recovery_stop("item-a"), "a pending question is not a decision")
        self.prohibit(item="item-b", now=110)
        self.assertIsNone(self.store.recovery_stop("item-a"), "another item's decision does not apply")
        self.assertIsNotNone(self.store.recovery_stop("item-b"))
        self.prohibit(item="_fleet", now=120, text=PROHIBITION, question="Fleet question about unrelated work")
        self.assertIsNone(self.store.recovery_stop("item-a"), "a fleet decision must name the item")
        self.prohibit(item="_fleet", now=130, question="What about item-a and its repairs?",
                      text="Do not authorize further incremental repair of item-a until it is replaced.")
        self.assertIn("proxy_decision", self.store.recovery_stop("item-a").source)
        self.assertIsNotNone(self.store.recovery_stop("item-b"))

    def test_owner_override_that_lifts_the_prohibition_ends_the_stop(self):
        decision = self.prohibit(now=100)
        self.at_cap(now=110)
        self.assertIsNotNone(self.store.recovery_stop("item-a"))
        self.store.override_proxy_decision(decision, "Proceed with one more bounded attempt.", now=140)
        self.assertIsNone(self.store.recovery_stop("item-a"))
        self.assertEqual(self.store.get_item("item-a").status, "queued")

    def test_override_that_prohibits_is_dated_by_the_override_and_holds_the_item(self):
        self.store.update_item_state("item-a", status="parked_for_doug", park_reason="Question", now=50)
        decision = self.prohibit(status="parked_for_doug", text="Should repair continue?", now=100)
        self.approve("item-a", "A later approved approach.", now=150)
        self.store.override_proxy_decision(decision, PROHIBITION, now=200)
        stop = self.store.recovery_stop("item-a")
        self.assertEqual(stop.since, 200.0)
        row = self.store.get_item("item-a")
        self.assertEqual(row.status, "parked_for_doug")
        self.assertIn("Doug Override of Proxy", row.diagnosis_note)
        self.approve("item-a", "A newer approved approach.", now=250)
        self.assertIsNone(self.store.recovery_stop("item-a"))

    def test_running_item_is_held_with_failure_evidence_when_requeue_is_refused(self):
        self.prohibit(now=100)
        self.store.update_item_state("item-a", status="running", round_count=2, now=110)
        applied = self.store.update_item_state(
            "item-a", status="queued", round_count=1, consecutive_failures=3, last_failure_sig="exit:1",
            diagnosis_note="gate tail", now=120)
        row = self.store.get_item("item-a")
        self.assertFalse(applied)
        self.assertEqual((row.status, row.round_count, row.consecutive_failures, row.last_failure_sig),
                         ("paused_diagnosis", 2, 3, "exit:1"))
        self.assertTrue(row.diagnosis_note.startswith("gate tail"))
        # A further refusal does not stack another marker, and non-renewal transitions are never refused.
        self.assertFalse(self.store.update_item_state("item-a", status="queued", consecutive_failures=0))
        self.assertEqual(self.store.get_item("item-a").diagnosis_note, row.diagnosis_note)
        self.assertTrue(self.store.update_item_state("item-a", status="parked", park_reason="Owner hold", now=130))
        self.assertTrue(self.store.update_item_state("item-a", status="paused_escalated", now=131))


class FlatPlanClearingTests(RecoveryStopCase):
    """Synthetic flat plan: `plan-t` owns patches `patch-1` and `patch-2`."""

    def setUp(self) -> None:
        super().setUp()
        for item in ("plan-t", "patch-1", "patch-2"):
            self.store.upsert_item(item, f"Synthetic {item}", requires_spec=False, now=1)
        self.store._conn.execute("PRAGMA foreign_keys=OFF")
        with self.store._conn:
            for position, item in enumerate(("patch-1", "patch-2")):
                self.store._conn.execute(
                    "INSERT INTO flat_split_patches(item,target,position) VALUES (?,?,?)", (item, "plan-t", position))

    def install_revision(self, item: str, *, at: float, head: str = "r" * 40, event: int = 1) -> None:
        with self.store._conn:
            self.store._conn.execute(
                "INSERT INTO flat_split_patch_revisions(event_id,item,rejected_head,payload_json,review_json,"
                "installed_at) VALUES (?,?,?,?,?,?)", (event, item, head, "{}", "{}", at))

    def test_plan_decision_stops_every_patch_and_a_plan_revision_clears_it(self):
        self.prohibit(item="plan-t", now=100)
        for item in ("patch-1", "patch-2"):
            self.assertIsNotNone(self.store.recovery_stop(item), item)
        self.install_revision("patch-2", at=100)
        self.assertIsNotNone(self.store.recovery_stop("patch-1"), "a revision at the stop time is not after it")
        self.install_revision("patch-2", at=200, head="s" * 40, event=2)
        for item in ("patch-1", "patch-2"):
            self.assertIsNone(self.store.recovery_stop(item), item)

    def test_item_scoped_decision_is_cleared_only_by_that_items_own_revision(self):
        self.prohibit(item="patch-1", now=100)
        self.install_revision("patch-2", at=200)
        self.assertIsNotNone(self.store.recovery_stop("patch-1"))
        self.install_revision("patch-1", at=300, head="s" * 40, event=2)
        self.assertIsNone(self.store.recovery_stop("patch-1"))

    def test_revision_in_flight_requeues_while_a_late_split_retrospective_stays_advisory(self):
        self.fail_run("patch-1", "run-p1", started=10, ended=20, head="r" * 40)
        self.install_revision("patch-1", at=100, head="r" * 40)
        self.retrospective(item="patch-1", at=150, run_id="run-p1")
        self.assertIsNone(self.store.recovery_stop("patch-1"))
        self.store.update_item_state("patch-1", status="paused_diagnosis", now=160)
        self.assertTrue(self.store.update_item_state("patch-1", status="queued", consecutive_failures=0, now=170))

    def test_installed_replacement_clears_a_split_stop_only_when_created_after_it(self):
        self.retrospective(item="plan-t", at=500)
        self.assertIsNotNone(self.store.recovery_stop("plan-t"))
        self.store.upsert_item("child-late", "Replacement child", requires_spec=False, now=600)
        with self.store._conn:
            self.store._conn.execute(
                "INSERT INTO retrospective_splits(parent,retro_id,spec_sha) VALUES ('plan-t','retro-x','s')")
            self.store._conn.execute(
                "INSERT INTO retrospective_slices(item,parent,position,spec_sha,depends_on_json) "
                "VALUES ('child-late','plan-t',0,'s','[]')")
        self.assertIsNone(self.store.recovery_stop("plan-t"))


class ResealTests(RecoveryStopCase):
    def test_amendment_reseal_of_an_installed_patch_stamps_its_spec_change(self):
        # Installed child patches are inserted already approved, then resealed by a reviewed amendment with the
        # same UPDATE shape `_install_patch_revision` uses; the stop clears only for a reseal after it.
        original = validate_acceptance_spec(spec_text("patch-9", "Original patch outcome."), approved_by="retro-split:x")
        amended = validate_acceptance_spec(spec_text("patch-9", "Amended patch outcome."), approved_by="retro-split:x")
        with self.store._conn:
            self.store._conn.execute(
                "INSERT INTO work_items(item,title,spec_text,spec_sha256,allowed_languages,spec_approved_by,"
                "spec_approved_at,created_at,updated_at) VALUES ('patch-9','Synthetic patch',?,?,?,?,?,?,?)",
                (original.raw_text, original.spec_sha256, "docs", original.approved_by, 10, 10, 10))
        self.retrospective(item="patch-9", at=200)
        self.assertIsNotNone(self.store.recovery_stop("patch-9"))
        with self.store._conn:
            self.store._conn.execute(
                "UPDATE work_items SET spec_text=?, spec_sha256=?, allowed_languages=?, updated_at=? WHERE item=?",
                (amended.raw_text, amended.spec_sha256, "docs", 300, "patch-9"))
        self.assertEqual(self.store.get_item("patch-9").spec_changed_at, 300.0)
        self.assertIsNone(self.store.recovery_stop("patch-9"))


class MigrationTests(unittest.TestCase):
    def test_spec_change_columns_are_added_to_an_existing_database(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.db"
            store = FactoryStore(path)
            store.close()
            legacy = sqlite3.connect(path)
            legacy.execute("DROP TRIGGER work_items_stamp_spec_change")
            legacy.execute("DROP TRIGGER work_items_remember_approved_spec")
            legacy.execute("ALTER TABLE work_items DROP COLUMN spec_changed_at")
            legacy.execute("ALTER TABLE work_items DROP COLUMN approved_spec_sha256")
            legacy.execute("ALTER TABLE proxy_decisions DROP COLUMN overridden_at")
            legacy.commit()
            legacy.close()
            store = FactoryStore(path)
            self.addCleanup(store.close)
            store.upsert_item("item-a", "Synthetic", requires_spec=False, now=1)
            spec = validate_acceptance_spec(spec_text("item-a", "Approved approach."), approved_by="owner")
            store.attach_spec(spec, now=5)
            self.assertEqual(store.get_item("item-a").spec_changed_at, 5.0)


if __name__ == "__main__":
    unittest.main()
