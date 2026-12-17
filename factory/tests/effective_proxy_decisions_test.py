"""Scope and publication regressions for effective owner and Proxy decisions."""

from contextlib import closing
from dataclasses import replace
import json
import sqlite3
import subprocess
from types import SimpleNamespace
from unittest.mock import patch

from factory.dispatcher import Dispatcher
from factory.duty_officer import DutyDecision, _apply_audited_escalation
from factory.flat_split import _pins, install_slices
from factory.proxy import ProxyDecision
from factory.retrospective_split import execute_split_item
from factory.reviewed_handoffs import digest
from factory.reviewer import review_completed_run
from factory.state import FactoryStore, SCHEMA_SQL
from factory.steward import StewardIncident, build_steward_prompt
from factory.tests.chair_test import _init_repo
from factory.tests.recovery_stop_test import PROHIBITION, QUOTAS, RecoveryStopCase, spec_text


class EffectiveProxyDecisionsTests(RecoveryStopCase):
    def make_repo(self):
        repo, base, head = _init_repo(self.cfg.repo_root)
        subprocess.run(["git", "-C", str(repo), "update-ref", "refs/remotes/origin/master", base], check=True)
        self.cfg = replace(self.cfg, repo_root=repo, worker_commands={pool: ("test-worker",) for pool in QUOTAS})
        self.disp = Dispatcher(self.cfg, self.store)
        return base, head

    def make_parent(self, parent="plan-parent"):
        self.store.upsert_item(parent, "Synthetic plan", now=1)
        self.approve(parent, "Document the original plan.", now=2)

    def split(self, parent, *children, at):
        parts = [{"item": item, "title": item, "task_class": "standard", "depends_on": [],
                  "spec_text": spec_text(item, "Document this part of the plan.")} for item in children]
        with patch("factory.retrospective_split.time.time", return_value=at):
            return execute_split_item(self.store, parent, parts, retro_id=f"retro-{parent}")

    def decision(self, *, item="_fleet", text=PROHIBITION, question="What should change?", **kwargs):
        return self.store.record_proxy_decision(
            item=item, run_id=None, source_role="duty_officer", question=question, decision_made=text,
            why="Synthetic rationale", undo_how="Override the ruling", now=100, **kwargs,
        )

    def ids(self, item, **kwargs):
        return [row["id"] for row in self.store.effective_proxy_decisions(item, **kwargs)]

    def eligible(self):
        return {row.item for row in self.disp.select_dispatchable_items(quotas=QUOTAS)}

    def test_same_rulings_flow_through_dispatch_review_chair_and_steward(self):
        base, head = self.make_repo()
        self.make_parent()
        self.store.upsert_item("other-item", "Unrelated synthetic item", requires_spec=False, now=1)
        bound = self.decision(target_items=["plan-parent"])
        unrelated_text = "Do not authorize further incremental repair of other-item."
        unrelated = self.decision(text=unrelated_text)
        deferred = self.decision(target_items=["plan-parent"], status="deferred", text="Deferred ruling.")
        superseded = self.decision(item="plan-parent", status="superseded", text="Superseded ruling.")
        child, _ = self.split("plan-parent", "plan-child-1", "plan-child-2", at=200)
        self.assertEqual(self.ids(child, limit=1), [bound])
        self.assertEqual(self.ids(child, include_inactive=True), [superseded, deferred, bound])
        self.assertEqual(self.store.list_proxy_decisions(item=child), [])
        self.assertIsNone(self.store.recovery_stop(child))
        self.assertEqual(self.store.recovery_stop("other-item").source, f"proxy_decision:{unrelated}")
        self.assertIn(child, self.eligible())

        with patch("factory.dispatcher.launch_in_session", return_value=SimpleNamespace(pid=4100)):
            run = self.disp.dispatch_one(child, base_sha=base, quotas=QUOTAS, now=210)
        worker = (self.cfg.effective_runs_dir / run.run_id / "brief.md").read_text(encoding="utf-8")
        row = self.store.get_item(child)
        prompts = {}

        def review(prompt, *_):
            prompts["reviewer"] = prompt
            return json.dumps(dict(verdict="reject", rejection_reason="bug", notes="Missing documented outcome"))

        def chair(prompt, _):
            prompts["chair"] = prompt
            return json.dumps(dict(upheld=[{"finding": "Missing documented outcome", "directive": "Describe it"}],
                                   out_of_bounds=[], rejection_reason="bug", summary="Document the outcome"))

        review_completed_run(config=self.cfg, store=self.store, run_id=run.run_id, item=row, base_sha=base,
                             head_sha=head, worktree_path=self.cfg.repo_root, worker_pool="codex",
                             reviewer_fn=review, chair_fn=chair)
        steward = build_steward_prompt(
            config=self.cfg, store=self.store, row=row, worktree_path=self.cfg.repo_root,
            incident=StewardIncident("paused_diagnosis", child, run.run_id, "Synthetic diagnosis"),
        )
        self.assertEqual(set(prompts), {"reviewer", "chair"})
        for role, prompt in {**prompts, "worker": worker, "steward": steward}.items():
            with self.subTest(role=role):
                self.assertIn(f"[Product Proxy Ruling]: {PROHIBITION}", prompt)
                for excluded in (unrelated_text, "Deferred ruling.", "Superseded ruling."):
                    self.assertNotIn(excluded, prompt)

    def test_legacy_mentions_follow_nested_splits_and_respect_item_boundaries(self):
        self.make_parent()
        middle, _ = self.split("plan-parent", "plan-middle", "plan-outer-peer", at=10)
        child, _ = self.split(middle, "plan-child-1", "plan-child-2", at=20)
        legacy = self.decision(question="What about PLAN-PARENT?")
        direct = self.decision(item=child, text="Preserve the child contract.")
        parent = self.decision(item=middle, text="Preserve the intermediate contract.")
        self.decision(question="What about plan-parent-extra or plan-parent.v2?")
        self.decision(target_items=["other-item"], question="What about plan-parent?")
        self.assertEqual(self.ids(child), [parent, direct, legacy])
        self.assertEqual(self.store.recovery_stop(child).source, f"proxy_decision:{legacy}")
        self.assertNotIn(child, self.eligible())
        self.approve("plan-parent", "Approved changed ancestor approach.", now=100)
        self.assertIsNotNone(self.store.recovery_stop(child))
        self.approve("plan-parent", "New approved ancestor approach.", now=200)
        self.assertIsNone(self.store.recovery_stop(child))
        self.assertIn(child, self.eligible())

    def test_all_matched_scopes_must_clear_unless_the_child_clears(self):
        self.make_parent()
        middle, _ = self.split("plan-parent", "plan-middle", "plan-outer-peer", at=10)
        child, _ = self.split(middle, "plan-child-1", "plan-child-2", at=20)
        bound = self.decision(target_items=["plan-parent", middle])
        self.assertEqual(self.ids(child), [bound])
        self.approve("plan-parent", "Approved changed first scope.", now=200)
        self.assertEqual(self.store.recovery_stop(child).source, f"proxy_decision:{bound}")
        self.approve(child, "Approved changed child approach.", now=201)
        self.assertIsNone(self.store.recovery_stop(child))
        self.assertIsNotNone(self.store.recovery_stop("plan-child-2"))
        self.approve(middle, "Approved changed second scope.", now=202)
        self.assertIsNone(self.store.recovery_stop("plan-child-2"))

    def test_post_stop_replacement_slices_clear_direct_parent_stop(self):
        self.make_parent()
        bound = self.decision(item="plan-parent")
        self.assertIsNotNone(self.store.recovery_stop("plan-parent"))
        child, _ = self.split("plan-parent", "plan-child-1", "plan-child-2", at=200)
        self.assertEqual(self.ids(child), [bound])
        self.assertIsNone(self.store.recovery_stop(child))
        self.assertIn(child, self.eligible())

    def test_post_stop_flat_replacement_clears_target_stop(self):
        base, rejected = self.make_repo()
        self.make_parent("plan-outer")
        target, _ = self.split("plan-outer", "plan-parent", "plan-outer-peer", at=10)
        self.store.record_run_start(run_id="rejected", item=target, worktree_slug=target, round_number=1,
                                    arm_key="standard:terra:high:codex", pid=4100, pgid=4100, base_sha=base, now=20)
        self.store.finish_run_record("rejected", status="failed", exit_code=1, head_sha=rejected, now=30)
        self.store.update_item_state(target, status="paused_diagnosis", now=30)
        seal = self.store.get_item(target).spec_sha256
        review = self.store.record_review(
            run_id="rejected", item=target, reviewer_pool="agy", reviewer_model="reviewer",
            spec_sha256=seal, diff_sha256="d" * 64, verdict="reject", rejection_reason="bug",
            notes="Missing outcome.", duration_sec=1, review_base_sha=base, review_head_sha=rejected, now=35,
        )
        ruling = self.store.record_chair_ruling(
            run_id="rejected", item=target, stage="diff_review", spec_sha256=seal, chair_pool="codex",
            chair_model="chair", final_verdict="reject", rejection_reason="bug",
            upheld=[{"finding": "Missing outcome.", "directive": "Document the outcome."}],
            out_of_bounds=[], escalate_question=None, escalate_recommendation=None,
            chair_summary="Outcome missing.", duration_sec=1, now=40,
        )
        bound = self.decision(item=target)
        self.assertIsNotNone(self.store.recovery_stop(target))
        event = self.store.add_inbox_event(category="factory_plumbing", item=target,
                                           summary="Flat replacement", detail="Install a reviewed flat plan.", now=110)
        patches = [
            dict(item=item, title=item, spec_text=spec_text(item, "Document the replacement."),
                 findings=[1],
                 scope=dict(changed_paths=["guide.md"], owners=["Guide"], callers=[], tests=["Check the guide"],
                            estimated_diff_chars=500))
            for item in ("plan-child-1", "plan-child-2")
        ]
        payload = dict(pins=_pins(self.store, target, event, review, ruling), base=base, patches=patches,
                       final_tests=[dict(package="sample", harness="lib", name="documented_outcome")])
        approval = dict(verdict="approve", notes="Both parts cover the outcome.", receipt=digest(payload))
        with patch("factory.retrospective_split.time.time", return_value=200):
            child, _ = execute_split_item(self.store, target, install_slices(patches), retro_id="retro-flat",
                                          source_event=event, rejected_head=rejected, _flat_receipt=(payload, approval))
        self.assertEqual(self.ids(child), [bound])
        self.assertIsNone(self.store.recovery_stop(child))
        self.assertIn(child, self.eligible())

    def publish(self, item, *, text=PROHIBITION, question="Continue?", diagnosis="", evidence="",
                action="decide_and_continue"):
        record = self.decision(item=item or "_fleet", text=text, question=question, status="deferred")
        duty = DutyDecision(action="escalate_to_doug", item=item, diagnosis=diagnosis,
                            evidence=evidence, question_for_doug=question)
        proxy = ProxyDecision(action=action, decision_made=text, why="Reason", undo_how="Override", record_id=record)
        applied, _ = _apply_audited_escalation(
            self.disp, duty, proxy, {row.item: row for row in self.store.list_items()}, {}, now=100,
        )
        self.assertTrue(applied)
        return record, self.store.list_proxy_decisions(limit=1)[0]

    def test_duty_binds_fleet_escalations_using_escalation_and_proxy_text(self):
        self.make_parent()
        child, _ = self.split("plan-parent", "plan-child-1", "plan-child-2", at=10)
        self.store.upsert_item("second-item", "Second synthetic target", requires_spec=False, now=1)
        self.store.upsert_item("third-item", "Third synthetic target", requires_spec=False, now=1)
        bound, row = self.publish("_fleet", diagnosis="Review plan-parent.", evidence="See second-item.")
        self.assertEqual(json.loads(row["target_items_json"]), ["plan-parent", "second-item"])
        self.assertEqual(self.ids(child), [bound])
        self.assertEqual(self.store.recovery_stop(child).source, f"proxy_decision:{bound}")
        text_only, row = self.publish("", text=f"{PROHIBITION} Applies to third-item.")
        self.assertEqual(json.loads(row["target_items_json"]), ["third-item"])
        self.assertEqual(self.ids("third-item"), [text_only])
        self.assertEqual(self.store.recovery_stop("third-item").source, f"proxy_decision:{text_only}")
        self.assertEqual(self.ids("item-a"), [])
        self.assertIsNone(self.store.recovery_stop("item-a"))

    def test_targetless_publication_preserves_fleet_text_and_override_fallback(self):
        self.store.upsert_item("_fleet", "Synthetic fleet marker", requires_spec=False, now=1)
        parked, row = self.publish("_fleet", text="Escalate the _fleet question.", action="park_for_doug")
        self.assertEqual(row["status"], "parked_for_doug")
        self.assertIsNone(row["target_items_json"])
        self.assertEqual(self.ids("item-a"), [])
        self.store.override_proxy_decision(parked, f"{PROHIBITION} Applies to item-a.", now=200)
        self.assertEqual(self.ids("item-a"), [parked])
        self.assertEqual(self.store.recovery_stop("item-a").source, f"proxy_decision:{parked}")
        bound_later, row = self.publish("", text=f"{PROHIBITION} Applies to future-item.")
        self.assertIsNone(row["target_items_json"])
        self.assertEqual(self.ids("item-a"), [parked])
        self.store.upsert_item("future-item", "New synthetic item", requires_spec=False, now=201)
        self.assertEqual(self.ids("future-item"), [bound_later])
        self.assertEqual(self.store.recovery_stop("future-item").source, f"proxy_decision:{bound_later}")

    def test_item_escalation_publishes_its_binding(self):
        record, row = self.publish("item-a", text="Bounded correction.")
        self.assertEqual(json.loads(row["target_items_json"]), ["item-a"])
        self.assertEqual(self.ids("item-a"), [record])

    def test_legacy_table_migrates_with_existing_rows_and_empty_bindings(self):
        db_path = self.cfg.state_db_path.with_name("legacy.sqlite3")
        with closing(sqlite3.connect(db_path)) as conn:
            conn.executescript(SCHEMA_SQL.replace("    target_items_json TEXT,\n", "", 1))
            with conn:
                conn.execute(
                    """INSERT INTO proxy_decisions(item,source_role,question,decision_made,why,undo_how,
                                                   proxy_pool,proxy_model,duration_sec,created_at)
                       VALUES('_fleet','duty_officer','About legacy-item?',?,'test','override','test','test',1,100)""",
                    (PROHIBITION,),
                )
        with closing(FactoryStore(db_path)) as migrated:
            migrated.upsert_item("legacy-item", "Migrated synthetic item", requires_spec=False, now=1)
            self.assertIsNone(migrated.list_proxy_decisions(item="_fleet")[0]["target_items_json"])
            for binding in (None, "", "[]"):
                with self.subTest(binding=binding), migrated._conn:
                    migrated._conn.execute("UPDATE proxy_decisions SET target_items_json=?", (binding,))
                    self.assertEqual([row["id"] for row in migrated.effective_proxy_decisions("legacy-item")], [1])
                    self.assertEqual(migrated.recovery_stop("legacy-item").source, "proxy_decision:1")
        with closing(FactoryStore(db_path)) as reopened:
            self.assertEqual(len(reopened.list_proxy_decisions()), 1)
