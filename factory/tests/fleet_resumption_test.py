"""Fleet authority and recovery across real dispatcher launches on disposable state."""

from dataclasses import replace
import json
import sqlite3
import sys
from unittest.mock import patch

from factory.dispatcher import Dispatcher, launch_in_session
from factory.duty_officer import run_duty_audit
from factory.fleet_resumption import reconcile_fleet_resumptions, recovery_source
from factory.proxy import adjudicate_escalation_via_proxy
from factory.recovery_material import RecoveryMaterialError
from factory.retrospective import run_retrospective_for_run
from factory.self_repair import record_pending_recovery, reconcile_self_repair_recoveries
from factory.state import FactoryStore
from factory.steward import run_steward_sweep
from factory.tests.chair_test import _init_repo
from factory.tests.cli_sign_in_test import FAILED_LOG
from factory.tests.recovery_stop_test import QUOTAS, RecoveryStopCase
from factory.tests.retrospective_test import _sample_retro_json
from factory.tests.superseded_gap_recovery_test import git
from factory.worker import _requeue_uncharged_run, poll_and_advance_runs, prepare_git_worktree

ITEM = "target-foundationdb-score"
RUN = f"run-{ITEM}-r1-325ca8c2"
PEERS = ("target-mysql-score", "target-dynamodb-score")
REF = f"refs/factory/recovery/{RUN}"
# Distinct fixture limits make any truncation or rewriting of the stored ruling visible.
AMENDMENT = ("Continue MySQL and DynamoDB. Resume FoundationDB under the amended criterion.\n"
             "Keep compiler admission unchanged. Enforce encoded keys ≤ 9,731 bytes and values ≤ 91,337 bytes. "
             "Require independent review and all landing gates.")


class _FleetCase(RecoveryStopCase):
    refunded = False

    def setUp(self):
        super().setUp()
        store = self.store
        store.update_item_state("item-a", status="landed", now=1)
        store.upsert_item(ITEM, "FoundationDB", now=1)
        self.seal = self.approve(ITEM, "Document the target behavior.", now=2)
        run_dir = self.cfg.effective_runs_dir / RUN
        run_dir.mkdir(parents=True)
        log = run_dir / "worker.log"
        log.write_text(FAILED_LOG)
        (run_dir / "exit.json").write_text('{"exit_code":1}')
        store.record_run_start(run_id=RUN, item=ITEM, worktree_slug=ITEM, round_number=1,
                               arm_key="single_module_rust:opus:high:claude", pool="claude",
                               pid=9999999, pgid=9999999, log_path=str(log), now=10)
        if self.refunded:
            outcome, = poll_and_advance_runs(self.disp, quotas=QUOTAS, now=20)
            self.assertTrue(outcome["auth_failed"])
        else:
            store.finish_run_record(RUN, status="failed", exit_code=1, failure_class="worker_exit:1", now=20)
            store.update_item_state(ITEM, status="queued", consecutive_failures=1, now=20)
        with store._conn:
            store._conn.execute("DELETE FROM sqlite_sequence WHERE name='inbox_events'")
            store._conn.execute("INSERT INTO sqlite_sequence(name,seq) VALUES ('inbox_events',1117)")
            store._conn.execute("INSERT INTO sqlite_sequence(name,seq) VALUES ('proxy_decisions',98)")
        self.pause(ITEM, RUN)
        if not self.refunded:
            # A later sign-in reclassification left both the original round and retrospective intact.
            with store._conn:
                store._conn.execute("UPDATE runs SET status='auth_failed', failure_class='worker_auth' WHERE run_id=?",
                                    (RUN,))
        run, = store.list_runs_for_item(ITEM)
        self.assertEqual((run["status"], run["round_number"], store.get_item(ITEM).round_count),
                         ("auth_failed", 1, 0 if self.refunded else 1))
        self.assertEqual([e["id"] for e in self.events()], [1118, 1119])

    def pause(self, item, run_id):
        reply = json.loads(_sample_retro_json(pattern_key="target_spec_conflict", disposition="spec_conflict"))
        reply.update(root_cause_class="spec_conflict", disposition_note="The target acceptance criteria conflict.")
        with patch("time.time", return_value=30):
            run_retrospective_for_run(self.cfg, self.store, self.store.get_run(run_id),
                                      invoke=lambda *_a, **_kw: (json.dumps(reply), "codex", "m"))
        actions = run_steward_sweep(self.disp, now=40, steward_fn=lambda *_: json.dumps(dict(
            action="flag_factory_bug", diagnosis="Conflicting sealed spec requirements.",
            fix_scope="Obtain a binding Proxy ruling.")))
        self.assertIn((item, run_id), [(a["item"], a["run_id"]) for a in actions])

    def events(self, item=ITEM):
        return [dict(e) for e in self.store._conn.execute(
            "SELECT * FROM inbox_events WHERE item=? ORDER BY id", (item,))]

    def legacy(self):
        # SQL from a pre-protocol writer, leaving the new nullable column absent.
        with self.store._conn:
            self.store._conn.execute("""
                INSERT INTO proxy_decisions(item,source_role,question,decision_made,why,undo_how,
                                            proxy_pool,proxy_model,duration_sec,created_at,target_items_json)
                VALUES('_fleet','duty_officer','Resolve the conflicting criteria?',?,'Scope','Override',
                       'test','test',1,50,?)""", (AMENDMENT, json.dumps([ITEM, *PEERS])))
        self.assertEqual(self.store.list_proxy_decisions(limit=1)[0]["id"], 99)

    def audit(self, requested, *, text="Apply the amended criterion.", during=lambda: None,
              targets=(ITEM, *PEERS), **extra):
        def decide(prompt, _):
            self.assertIn("resume_items", prompt)
            for event in self.events():
                self.assertEqual(f"#{event['id']}" in prompt, ITEM in [t.strip() for t in targets or ()])
            during()
            return json.dumps({"action": "decide_and_continue", "decision_made": text,
                               "resume_items": requested, **extra})

        def proxy(**kwargs):
            return adjudicate_escalation_via_proxy(**kwargs, proxy_fn=decide)

        now = 50 + len(self.store.list_proxy_decisions())
        with patch("factory.proxy.adjudicate_escalation_via_proxy", side_effect=proxy):
            result = run_duty_audit(self.disp, force=True, now=now, audit_fn=lambda *_: json.dumps(dict(
                action="escalate_to_doug", item="_fleet", target_items=targets, diagnosis="Conflicting criteria",
                question_for_doug="Amend the criterion?", evidence="See owner alerts.", recommendation=AMENDMENT)))
        self.assertEqual(result["action"], "escalate_to_doug")
        return self.store.list_proxy_decisions(limit=1)[0]

    def reconcile(self):
        return reconcile_fleet_resumptions(self.store, now=100)

    def assert_held(self):
        before = self.store.get_item(ITEM), self.events()
        self.assertEqual(self.reconcile(), [])
        self.assertEqual((self.store.get_item(ITEM), self.events()), before)
        self.assertIsNone(self.store._conn.execute("SELECT 1 FROM proxy_resumptions").fetchone())

    def checkout(self, *, commit=False):
        self.legacy()
        self.repo, self.base, self.head = _init_repo(self.cfg.repo_root)
        self.wt = self.cfg.worktrees_root / ITEM
        prepare_git_worktree(repo_root=self.repo, worktree_path=self.wt, branch_name=f"factory/{ITEM}",
                             base_sha=self.head)
        (self.wt / "docs/designs/eng.md").write_text("edited\n")
        git(self.wt, "add", "docs/designs/eng.md")
        for i in range(7):
            (self.wt / f"draft{i}.md").write_text(f"draft {i}")
        worker = (sys.executable, "-B", "-c", """
import pathlib, subprocess, sys
brief = sys.stdin.read()
print(brief)
assert 'Unpublished change' not in brief
assert 'UNVERIFIED RECOVERY MATERIAL' in brief and sys.argv[1] in brief
assert pathlib.Path('docs/designs/eng.md').read_text() == 'edited\\n'
for i in range(7):
    assert pathlib.Path('draft%d.md' % i).read_text() == 'draft %d' % i
if sys.argv[2] == 'commit':
    subprocess.run(['git', 'add', '-A'], check=True)
    subprocess.run(['git', 'commit', '-m', 'review all recovered files'], check=True)
""", REF, "commit" if commit else "dirty")
        self.cfg = replace(self.cfg, repo_root=self.repo, worker_commands={p: worker for p in QUOTAS})
        self.disp = Dispatcher(self.cfg, self.store)

    def dispatch(self, now):
        return self.disp._dispatch_eligible_batch(quotas=QUOTAS, host_overloaded=False,
            explicit_base_sha=self.base, cached_default_base=[], now=now)

    def launch(self, now):
        children = []

        def start(*args, **kwargs):
            proc = launch_in_session(*args, **kwargs)
            children.append(proc)
            return proc

        with patch("factory.dispatcher.launch_in_session", side_effect=start):
            run_id, = self.dispatch(now)
        child, = children
        code = child.wait(timeout=15)
        received = (self.cfg.effective_runs_dir / run_id / "worker.log").read_text()
        self.assertEqual(code, 0, received)
        decision = next(d for d in self.store.list_proxy_decisions() if d["id"] == 99)
        expected = f"[Product Proxy Ruling]: {decision['decision_made']} (Rationale: {decision['why']})"
        self.assertEqual(received.count(expected), 1, received)
        run = self.store.get_run(run_id)
        self.assertEqual((run["item"], run["round_number"], run["pid"]), (ITEM, 1 if self.refunded else 2, child.pid))
        self.assertIn(run["pool"], QUOTAS)
        return run


class RefundedResumptionTests(_FleetCase):
    refunded = True

    def test_cli_sign_in_refund_retries_round_one(self):
        self.checkout()
        self.launch(100)
        self.assertEqual([e["resolution"] for e in self.events()], ["fleet_proxy_resume:99"] * 2)


class FleetResumptionTests(_FleetCase):
    def test_short_run_identity_requires_the_same_retrospective_and_steward_run(self):
        self.legacy()
        with self.store._conn:
            self.store._conn.execute("UPDATE runs SET run_id='325ca8c2'")
            self.store._conn.execute("UPDATE retrospectives SET run_id='325ca8c2', retro_id='retro-325ca8c2'")
        self.assert_held()
        with self.store._conn:
            self.store._conn.execute("UPDATE steward_actions SET run_id='325ca8c2'")
        self.assertEqual(self.reconcile(), [ITEM])
        self.assertEqual(recovery_source(self.store, self.store.get_item(ITEM), ITEM), "325ca8c2")

    def test_legacy_99_changes_only_the_matching_pause_once(self):
        self.legacy()
        peer = PEERS[0]
        self.store.upsert_item(peer, peer, requires_spec=False, now=1)
        self.fail_run(peer, "peer", started=10, ended=20)
        self.pause(peer, "peer")
        other = self.store.get_item(peer), self.events(peer), self.events("_fleet")
        before = self.store.get_item(ITEM)
        self.assertEqual(self.reconcile(), [ITEM])
        row = self.store.get_item(ITEM)
        self.assertEqual(row, replace(before, status="queued", park_reason=None,
                                      diagnosis_note=row.diagnosis_note, updated_at=100))
        self.assertIn("#99", row.diagnosis_note)
        self.assertEqual([e["resolution"] for e in self.events()], ["fleet_proxy_resume:99"] * 2)
        self.assertEqual((self.store.get_item(peer), self.events(peer), self.events("_fleet")), other)
        self.assertEqual(self.reconcile(), [])
        # Even replaying the same inbox and pause rows cannot consume the ruling twice.
        self.store.update_item_state(ITEM, status=before.status, park_reason=before.park_reason,
                                     diagnosis_note=before.diagnosis_note, now=before.updated_at)
        with self.store._conn:
            self.store._conn.execute("UPDATE inbox_events SET resolved=0,resolution=NULL WHERE item=?", (ITEM,))
        self.assertEqual(self.reconcile(), [])
        self.assertEqual(self.store.get_item(ITEM), before)

    def test_typed_authority_survives_reopen_and_is_narrower_than_binding_scope(self):
        peer = PEERS[0]
        self.store.upsert_item(peer, peer, requires_spec=False, now=1)
        self.fail_run(peer, "peer", started=10, ended=20)
        self.pause(peer, "peer")
        decision = self.audit([peer])
        self.assertEqual(set(json.loads(decision["target_items_json"])), {peer, ITEM})
        self.assertEqual(list(json.loads(decision["resume_pauses_json"])), [peer])
        before = self.store.get_item(ITEM), self.events()
        reopened = FactoryStore(self.cfg.state_db_path)
        self.addCleanup(reopened.close)
        self.assertEqual(reconcile_fleet_resumptions(reopened, now=100), [peer])
        self.assertEqual((self.store.get_item(ITEM), self.events()), before)
        self.assertEqual(reopened.effective_proxy_decisions(peer)[0]["id"], decision["id"])

    def test_prose_and_invalid_or_reserved_orders_grant_no_authority_even_at_id_99(self):
        for requested in ([], None, ITEM, [ITEM, 1], [ITEM, " "], [ITEM, " " + ITEM], ["FoundationDB"],
                          [" _fleet "], [ITEM + "-x"]):
            with self.subTest(requested=requested):
                self.audit(requested, text=AMENDMENT)
                self.assert_held()
        self.audit([ITEM], reserved_reason="loosen_gate_or_security")
        self.assert_held()
        self.audit([ITEM], text=f"Resume {ITEM}", targets=PEERS)
        self.assert_held()
        self.audit([ITEM], action="park_for_doug")
        self.assert_held()

    def test_null_scope_does_not_authorize_and_trimmed_ids_and_empty_reason_do(self):
        self.audit([ITEM], targets=None, text=f"Resume {ITEM}")
        self.assert_held()
        ruling = self.audit([f" {ITEM} "], targets=[f"\t{ITEM} "], reserved_reason="   ")
        self.assertIsNone(ruling["reserved_reason"])
        self.assertEqual(json.loads(ruling["target_items_json"]), [ITEM])
        self.assertEqual(list(json.loads(ruling["resume_pauses_json"])), [ITEM])
        self.assertEqual(self.reconcile(), [ITEM])

    def test_legacy_scope_whitespace_and_empty_reason_match_the_worker_ruling(self):
        self.legacy()
        with self.store._conn:
            self.store._conn.execute("UPDATE proxy_decisions SET reserved_reason=' ', target_items_json=?",
                                     (json.dumps([f"  {ITEM} "]),))
        self.assertEqual(self.reconcile(), [ITEM])
        self.assertEqual(self.store.effective_proxy_decisions(ITEM)[0]["decision_made"], AMENDMENT)

    def test_newer_published_scope_and_late_override_of_an_older_order_block(self):
        earlier = self.prohibit(item="_fleet", text=f"Clarify {ITEM}", now=42)
        self.audit([ITEM])
        later = self.prohibit(item=ITEM, text="The conflict is under consideration again.", now=55)
        self.assert_held()
        with self.store._conn:
            self.store._conn.execute("UPDATE proxy_decisions SET status='superseded' WHERE id=?", (later,))
        self.store.override_proxy_decision(earlier, "Keep the previous criterion.", now=56)
        self.assert_held()

    def test_only_an_unresolved_owner_question_blocks_even_across_fleet_scopes(self):
        def question(now):
            decision = self.store.record_proxy_decision(
                item="_fleet", run_id=None, source_role="duty_officer", question="Choose scope?",
                decision_made="Choose scope", why="Scope", undo_how="Override", status="parked_for_doug",
                reserved_reason="product_scope_change", target_items=[f" {ITEM} "], now=now)
            return self.store.add_inbox_event(item="_fleet", category="needs_you", summary="Choose scope",
                                              detail="", proxy_decision_id=decision, now=now)

        old = question(41)
        self.audit([ITEM])
        self.assert_held()
        new = question(60)
        self.store.resolve_inbox_event(old, "answered", now=65)
        self.assert_held()
        self.store.resolve_inbox_event(new, "answered", now=70)
        self.assertEqual(self.reconcile(), [ITEM])
        self.assertEqual([e["resolution"] for e in self.events("_fleet")], ["answered", "answered"])

    def test_historical_park_without_a_current_question_does_not_veto_a_new_order(self):
        self.prohibit(item=ITEM, text="Old question", status="parked_for_doug", now=3)
        self.audit([ITEM])
        self.assertEqual(self.reconcile(), [ITEM])

    def test_audit_does_not_authorize_a_changed_generation(self):
        def change():
            with self.store._conn:
                self.store._conn.execute("UPDATE runs SET ended_at=21 WHERE run_id=?", (RUN,))
        self.audit([ITEM], during=change)
        self.assert_held()

    def test_retrospective_alone_can_be_answered_but_a_later_steward_hold_is_distinct(self):
        with self.store._conn:
            self.store._conn.execute("DELETE FROM steward_actions")
            self.store._conn.execute("DELETE FROM inbox_events WHERE id=1119")
        self.store.update_item_state(ITEM, status="paused_diagnosis", park_reason=None, now=30,
            diagnosis_note=f"[Retrospective retro-{RUN} · spec_conflict/target_spec_conflict -> spec_conflict] "
                           "The target acceptance criteria conflict.")
        ruling = self.audit([ITEM])
        self.assertIn(ITEM, json.loads(ruling["resume_pauses_json"]))
        run_steward_sweep(self.disp, now=60, steward_fn=lambda *_: json.dumps(dict(
            action="flag_factory_bug", diagnosis="Out of disk space", fix_scope="Repair host.")))
        self.assertIn("disk space", self.store.get_item(ITEM).park_reason)
        self.assert_held()

    def test_conflicting_holds_changed_incidents_and_inactive_decisions_are_preserved(self):
        self.legacy()
        saved = sqlite3.connect(self.cfg.state_db_path.with_name("before.sqlite3"))
        self.addCleanup(saved.close)
        self.store._conn.backup(saved)
        for change in (
            "UPDATE work_items SET updated_at=51",
            "UPDATE work_items SET diagnosis_note='[Duty Officer] new hold'",
            "UPDATE work_items SET park_reason='[Factory Plumbing] disk full'",
            "UPDATE work_items SET status='ready_to_land',review_verdict='approve'",
            "UPDATE work_items SET hold_landing=1",
            "UPDATE work_items SET max_rounds=round_count",
            "UPDATE work_items SET spec_changed_at=35",
            "UPDATE work_items SET spec_approved_by=NULL",
            "UPDATE work_items SET spec_sha256='changed'",
            "UPDATE runs SET ended_at=51",
            "UPDATE runs SET status='running',ended_at=NULL",
            "UPDATE runs SET status='succeeded'",
            "UPDATE runs SET round_number=3",
            "UPDATE work_items SET round_count=2",
            "UPDATE retrospectives SET run_id='other'",
            "UPDATE retrospectives SET round_number=2",
            "UPDATE retrospectives SET status='pending_split'",
            "UPDATE steward_actions SET run_id='different'",
            "UPDATE inbox_events SET resolved=1 WHERE id=1118",
            "UPDATE inbox_events SET detail='Other question' WHERE id=1118",
            "UPDATE inbox_events SET id=1120 WHERE id=1119",
            "UPDATE inbox_events SET proxy_decision_id=88 WHERE id=1118",
            "UPDATE retrospectives SET disposition='split_item'",
            "UPDATE proxy_decisions SET reserved_reason='product_scope_change'",
            "UPDATE proxy_decisions SET target_items_json='bad json'",
            "UPDATE proxy_decisions SET target_items_json='[]'",
            "UPDATE proxy_decisions SET target_items_json='null'",
            f"""UPDATE proxy_decisions SET target_items_json='["{ITEM}", null]'""",
            "UPDATE proxy_decisions SET source_role='factory_steward'",
            "UPDATE proxy_decisions SET created_at=39",
            "UPDATE proxy_decisions SET status='deferred'",
            "UPDATE proxy_decisions SET status='superseded'",
            "UPDATE proxy_decisions SET status='overridden_by_doug'",
            "UPDATE proxy_decisions SET id=100",
            "INSERT INTO runs(run_id,item,worktree_slug,round_number,arm_key,pid,pgid,status,started_at,ended_at) "
            f"VALUES ('new','{ITEM}','{ITEM}',1,'arm',2,2,'auth_failed',55,60)",
            "INSERT INTO chair_rulings(run_id,item,stage,spec_sha256,chair_pool,chair_model,final_verdict,"
            "rejection_reason,upheld_json,out_of_bounds_json,chair_summary,duration_sec,created_at) "
            f"VALUES ('r','{ITEM}','diff_review','{self.seal}','p','m','hold','','[]','[]','Wait',1,45)",
        ):
            with self.subTest(change=change):
                with self.store._conn:
                    self.store._conn.execute(change)
                self.assert_held()
                saved.backup(self.store._conn)

    def test_locks_other_alerts_and_newer_questions_defer_without_consuming(self):
        self.legacy()
        self.disp.set_global_hold(True)
        self.assert_held()
        self.disp.set_global_hold(False)
        for item, slug in ((ITEM, "another"), ("another", ITEM)):
            self.store.acquire_worktree_lock(slug, item=item, run_id="owner", pid=123, pgid=123, now=45)
            self.assert_held()
            self.store.release_worktree_lock(slug, run_id="owner")
        for category in ("needs_you", "factory_plumbing"):
            event = self.store.add_inbox_event(category=category, item=ITEM, summary="Other", detail="", now=43)
            self.assert_held()
            self.store.resolve_inbox_event(event, "separate", now=55)
        self.prohibit(item=ITEM, text="Owner question", status="parked_for_doug", now=60)
        self.assert_held()

    def test_prior_recovery_prohibition_still_binds(self):
        self.prohibit(item=ITEM, now=35)
        self.audit([ITEM])
        self.assert_held()

    def test_owner_override_cancels_a_published_resumption(self):
        decision = self.audit([ITEM])
        self.store.override_proxy_decision(decision["id"], "Retain the original criteria.", now=60)
        self.assert_held()

    def test_delayed_dispatch_rechecks_owner_hold_and_revocation_before_reset(self):
        self.checkout()
        self.assertEqual(self.reconcile(), [ITEM])
        question = self.store.add_inbox_event(item=ITEM, category="needs_you", summary="New question",
                                              detail="Hold for scope", now=101)
        with patch("factory.dispatcher.prepare_git_worktree", side_effect=AssertionError("reset while held")):
            self.assertEqual(self.dispatch(102), [])
            self.store.resolve_inbox_event(question, "handled", now=103)
            self.store.override_proxy_decision(99, "Leave paused.", now=104)
            self.assertEqual(self.dispatch(105), [])
        self.assertEqual(len(git(self.wt, "status", "--porcelain").splitlines()), 8)
        self.assertEqual(len(self.store.list_runs_for_item(ITEM)), 1)

    def test_hold_arriving_during_setup_prevents_launch_and_preserves_the_pin(self):
        self.checkout()

        def hold(**kwargs):
            prepare_git_worktree(**kwargs)
            self.question = self.store.add_inbox_event(item=ITEM, category="needs_you", summary="Wait",
                                                       detail="Check the amended scope", now=101)

        with patch("factory.dispatcher.prepare_git_worktree", side_effect=hold), \
                patch("factory.dispatcher.launch_in_session", side_effect=AssertionError("launched while held")):
            self.assertEqual(self.dispatch(100), [])
        original = git(self.repo, "rev-parse", REF)
        self.store.resolve_inbox_event(self.question, "handled", now=102)
        self.launch(103)
        self.assertEqual(git(self.repo, "rev-parse", REF), original)

    def test_alert_and_receipt_failure_roll_back_the_requeue(self):
        self.legacy()
        for table, operation in (("inbox_events", "UPDATE OF resolved"), ("proxy_resumptions", "INSERT")):
            with self.store._conn:
                self.store._conn.execute(f"""CREATE TRIGGER fail BEFORE {operation} ON {table}
                    BEGIN SELECT RAISE(ABORT, 'interrupted'); END""")
            before = self.store.get_item(ITEM), self.events()
            with self.assertRaisesRegex(sqlite3.IntegrityError, "interrupted"):
                self.reconcile()
            self.assertEqual((self.store.get_item(ITEM), self.events()), before)
            with self.store._conn:
                self.store._conn.execute("DROP TRIGGER fail")
        self.assertEqual(self.reconcile(), [ITEM])

    def test_dispatch_receives_ruling_and_all_eight_edits_but_still_requires_clean_review(self):
        self.checkout()
        for status in ("deferred", "superseded"):
            self.prohibit(item=ITEM, status=status, text="Unpublished change", now=60)
            self.prohibit(item="_fleet", status=status, text=f"Unpublished change to {ITEM}", now=65)
        record_pending_recovery(self.store, repair_id="repair", event_id=None, item=ITEM, commit_sha="sha",
                                baseline_status="paused_diagnosis", now=80)
        self.disp.set_master_deferred_failed(True, sync_marker_file=False)
        self.assertEqual(self.dispatch(100), [])
        self.assertEqual(self.store.get_item(ITEM).status, "queued")
        self.assertEqual(reconcile_self_repair_recoveries(self.store, now=101), [])
        self.disp.set_master_deferred_failed(False, sync_marker_file=False)
        run = self.launch(110)
        self.assertEqual(self.dispatch(115), [])
        self.assertEqual(self.store.get_run(RUN)["status"], "auth_failed")
        self.assertEqual(git(self.repo, "rev-parse", REF + "^").strip(), self.head)
        self.assertEqual(len(git(self.wt, "status", "--porcelain").splitlines()), 8)
        proof, = reconcile_self_repair_recoveries(self.store, now=120)
        self.assertEqual((proof["item"], proof["status"]), (ITEM, "recovered"))
        poll_and_advance_runs(self.disp, quotas=QUOTAS, now=130,
                              reviewer_fn=lambda *_: self.fail("dirty checkout reached cold review"))
        self.assertEqual(self.store.latest_review_for_item(ITEM)["reviewer_model"], "clean-worktree-gate")
        self.assertEqual(self.store.get_run(run["run_id"])["status"], "failed")
        self.assertTrue(self.store.check_landing_review(self.store.get_item(ITEM)).refusal)
        self.assertIsNone(recovery_source(self.store, self.store.get_item(ITEM), ITEM))

    def test_committed_recovery_is_reviewed_in_full_and_rejection_blocks_landing(self):
        self.checkout(commit=True)
        self.base = self.head
        run = self.launch(100)
        checked = []

        def reject(prompt, row, diff):
            self.assertIn(AMENDMENT, prompt)
            self.assertEqual(row.spec_sha256, self.seal)
            self.assertEqual(diff.strip(), git(self.wt, "diff", "--no-renames", self.base, "HEAD").strip())
            self.assertEqual(diff.count("diff --git "), 8)
            checked.append(row.item)
            return json.dumps(dict(verdict="reject", rejection_reason="bug", notes="Missing boundary test."))

        poll_and_advance_runs(self.disp, quotas=QUOTAS, now=110, reviewer_fn=reject)
        self.assertEqual(checked, [ITEM])
        self.assertEqual(self.store.get_run(run["run_id"])["status"], "failed")
        self.assertFalse(self.disp.land_ready_batch(merge_and_gate_fn=self.fail).landed)

    def test_new_base_conflict_and_disallowed_file_stay_pinned_only(self):
        self.checkout()
        (self.wt / "outside.rs").write_text("unverified")
        git(self.repo, "revert", "--no-edit", self.head)
        self.base = git(self.repo, "rev-parse", "HEAD").strip()
        with patch("factory.dispatcher.launch_in_session", side_effect=OSError("before launch")):
            with self.assertRaisesRegex(OSError, "before launch"):
                self.dispatch(100)
        brief, = self.cfg.effective_runs_dir.glob("*/brief.md")
        self.assertIn('both sides changed the same content: ["docs/designs/eng.md"]', brief.read_text())
        self.assertIn('outside the sealed allowed_languages: ["outside.rs"]', brief.read_text())
        self.assertEqual((self.wt / "docs/designs/eng.md").read_text(), "# Draft v0\n")
        self.assertFalse((self.wt / "outside.rs").exists())
        self.assertEqual(git(self.repo, "show", REF + ":outside.rs"), "unverified")
        self.assertEqual(git(self.repo, "show", REF + ":docs/designs/eng.md"), "edited\n")

    def test_failed_capture_never_resets_and_partial_restore_retries_original_after_transient_runs(self):
        self.checkout()
        with patch("factory.dispatcher.capture_uncommitted", side_effect=RecoveryMaterialError("full")):
            self.assertEqual(self.dispatch(100), [])
        self.assertEqual(len(git(self.wt, "status", "--porcelain").splitlines()), 8)
        with patch("factory.dispatcher.restore_uncommitted", side_effect=RecoveryMaterialError("interrupted")):
            self.assertEqual(self.dispatch(110), [])
        self.assertEqual(git(self.wt, "status", "--porcelain"), "")
        original = git(self.repo, "rev-parse", REF)
        self.assertEqual(git(self.repo, "show", REF + ":draft6.md"), "draft 6")
        with patch("factory.dispatcher.launch_in_session", side_effect=OSError("interrupted launch")):
            with self.assertRaisesRegex(OSError, "interrupted launch"):
                self.dispatch(120)
        git(self.repo, "commit", "--allow-empty", "-m", "advance master")
        self.base = git(self.repo, "rev-parse", "HEAD").strip()
        for i, (status, reason) in enumerate((("auth_failed", "worker_auth"), ("quota_exhausted", "worker_quota_429"))):
            at = 130 + i * 10
            run = self.launch(at)
            _requeue_uncharged_run(self.store, run, status=status, failure_class=reason, exit_code=1,
                                   head_sha=None, quota_delta=0, now=at + 1)
            # Simulate an interrupted launch that left only a partial restore on a different base.
            git(self.wt, "reset", "--hard", self.base)
            (self.wt / "draft6.md").unlink()
            self.assertEqual(recovery_source(self.store, self.store.get_item(ITEM), ITEM), RUN)
        reopened = FactoryStore(self.cfg.state_db_path)
        self.addCleanup(reopened.close)
        self.disp = Dispatcher(self.cfg, reopened)
        self.launch(160)
        self.assertEqual(git(self.repo, "rev-parse", REF), original)
        self.assertEqual(git(self.repo, "rev-parse", REF + "-head").strip(), self.head)
