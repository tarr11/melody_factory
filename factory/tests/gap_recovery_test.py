"""Whole recovery path using real role subprocesses, workers and a local Git remote."""
from dataclasses import replace
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

from factory.bandit import PoolQuotaSnapshot
from factory.config import FactoryConfig, PoolConfig
from factory.dispatcher import Dispatcher
from factory.gap_recovery import advance_gap_recovery
from factory.gap_recovery_state import discover
from factory.score_gaps import resolve_gap
from factory.spec import validate_acceptance_spec
from factory.state import FactoryStore
from factory.worker import build_real_merge_and_gate_fn
from factory.tests.factory_live_test import _init_git_repo_with_origin, _python_spec_text


class GapRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.repo, self.origin, self.base = _init_git_repo_with_origin(self.root)
        self.cfg = FactoryConfig(
            state_db_path=self.root/"state"/"factory.sqlite3", repo_root=self.repo,
            worktrees_root=self.root/"wts", score_gaps_dir=self.root/"gaps",
            runs_dir=self.root/"runs", pools={"codex": PoolConfig("codex"), "agy": PoolConfig("agy")})
        self.store = FactoryStore(self.cfg.state_db_path)
        self.store.upsert_item("app", "Greeting", on_milestone=True)
        self.store.attach_spec(validate_acceptance_spec(_python_spec_text("app"), approved_by="Doug"))
        self.disp = Dispatcher(self.cfg, self.store)
        self.quotas = {p: PoolQuotaSnapshot(p, 90, 4) for p in ("codex", "agy")}
        run = self.disp.dispatch_one("app", base_sha=self.base, quotas=self.quotas,
                                    launcher=lambda *_: (900001, 900001))
        self.cfg.score_gaps_dir.mkdir(parents=True)
        receipt = self.cfg.score_gaps_dir/"app.json"
        receipt.write_text(json.dumps(dict(construct="greeting helper missing", why="app needs greeting",
                                           repro="greeting('Doug')", head_sha=self.base)))
        self.disp.complete_run(run.run_id, exit_code=42, score_gap_receipt_path=receipt)
        self.gap = self.store.latest_score_gap("app")
        self.repair = self.gap["compiler_item"]
        resolve_gap(self.store, "app", gap_id=self.gap["id"],
            spec_sha256=self.store.get_item("app").spec_sha256, kind="needs_spec",
            evidence="Verified approved greeting outcome requires one helper")

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def response(self, stage, prompt, row):
        authority = self.store.get_item("app")
        if stage == "draft":
            return json.dumps(dict(spec=_python_spec_text(row["repair_item"]),
                authority_item="app", authority_sha256=authority.spec_sha256,
                authority_clause=next(line for line in authority.spec_text.splitlines() if line.startswith("Expose deterministic")),
                evidence="Current source lacks greeting; test exact input and returned result")), "codex"
        common = dict(spec_sha256=row["spec_sha"], authority_sha256=row["authority_sha"])
        if stage == "proxy":
            return json.dumps(dict(common, action="decide_and_continue", decision_made="Within approved greeting scope",
                why="Implements the already approved helper", undo_how="Revert implementation", reserved_reason=None)), "agy"
        return json.dumps(dict(common, verdict="approve", reason="Exact outcome and scope verified")), "agy"

    def advance(self, **kwargs):
        return advance_gap_recovery(self.disp, quotas=self.quotas, role_fn=self.response, **kwargs)

    def recovery(self):
        return dict(self.store._conn.execute("SELECT * FROM gap_recoveries WHERE gap_id=?", (self.gap["id"],)).fetchone())

    def test_no_runner_never_authorizes(self):
        self.assertEqual(advance_gap_recovery(self.disp), "retry")
        self.assertIsNone(self.store.get_item(self.repair).spec_approved_by)
        self.assertEqual(self.recovery()["status"], "draft")

    def test_exact_spec_and_both_approvals_required_across_restart(self):
        for expected in ("draft", "proxy", "review"):
            self.assertEqual(self.advance(), expected)
            self.assertIsNone(self.store.get_item(self.repair).spec_approved_by)
        self.store.close()
        self.store = FactoryStore(self.cfg.state_db_path)
        self.disp = Dispatcher(self.cfg, self.store)
        self.assertEqual(self.advance(), "materialize")
        repair = self.store.get_item(self.repair)
        self.assertIn("factory-proxy:", repair.spec_approved_by)
        self.assertNotIn("Doug", repair.spec_approved_by)
        self.assertEqual(self.store.get_item("app").depends_on, (self.repair,))
        self.assertIsNone(self.advance())
        self.assertEqual(len(self.store._conn.execute("SELECT * FROM gap_recoveries").fetchall()), 1)

    def test_rejection_redrafts_and_invalidates_proxy(self):
        self.advance()
        self.advance()
        def reject(stage, prompt, row):
            raw, pool = self.response(stage, prompt, row)
            data = json.loads(raw)
            data.update(verdict="reject", reason="Acceptance skipped the real output")
            return json.dumps(data), pool
        advance_gap_recovery(self.disp, role_fn=reject)
        self.assertEqual(self.recovery()["status"], "draft")
        self.assertIsNone(self.recovery()["proxy_receipt"])
        self.assertIsNone(self.store.get_item(self.repair).spec_approved_by)
        self.advance()
        self.assertEqual(self.recovery()["status"], "proxy")

    def recording(self, prompts, reason=None):
        def role(stage, prompt, row):
            prompts[stage] = prompt
            raw, pool = self.response(stage, prompt, row)
            if stage == "review" and reason:
                data = json.loads(raw)
                data.update(verdict="reject", reason=reason)
                raw = json.dumps(data)
            return raw, pool
        return lambda **kw: advance_gap_recovery(self.disp, quotas=self.quotas, role_fn=role, **kw)

    def test_only_current_parked_gap_question_is_actionable(self):
        self.advance()
        def reserve(stage, prompt, row):
            data = json.loads(self.response(stage, prompt, row)[0])
            data.update(action="park_for_doug", reserved_reason="product_scope_change", decision_made="Ask Doug")
            return json.dumps(data), "agy"
        advance_gap_recovery(self.disp, quotas=self.quotas, role_fn=reserve)
        self.assertEqual(len(self.store.list_open_needs_you()), 1)
        with self.store._conn:
            self.store._conn.execute("UPDATE gap_recoveries SET revision=revision+1 WHERE gap_id=?", (self.gap['id'],))
        self.assertEqual(self.store.list_open_needs_you(), [])
        with self.store._conn:
            self.store._conn.execute("UPDATE gap_recoveries SET revision=revision-1 WHERE gap_id=?", (self.gap['id'],))
        self.assertEqual(len(self.store.list_open_needs_you()), 1)
        resolution = self.store.score_gap_resolution(self.gap['id'])
        with self.store._conn:
            self.store._conn.execute("UPDATE gap_recoveries SET resolution_id=resolution_id+100 WHERE gap_id=?", (self.gap['id'],))
        self.assertEqual(self.store.list_open_needs_you(), [])
        with self.store._conn:
            self.store._conn.execute("UPDATE gap_recoveries SET resolution_id=? WHERE gap_id=?", (resolution['id'],self.gap['id']))
        self.assertEqual(len(self.store.list_open_needs_you()), 1)
        self.store.record_score_gap(app_item="app", compiler_item="GAP-app", construct="new gap",
            why="different path", repro="other repro", head_sha=self.base)
        self.assertEqual(self.store.list_open_needs_you(), [])

    def test_doug_direction_reaches_every_role_after_rejection_overwrites_feedback(self):
        self.advance()
        def reserve(stage, prompt, row):
            data = json.loads(self.response(stage, prompt, row)[0])
            data.update(action="park_for_doug", reserved_reason="product_scope_change", decision_made="Ask Doug")
            return json.dumps(data), "agy"
        advance_gap_recovery(self.disp, quotas=self.quotas, role_fn=reserve)
        decision = self.store.list_proxy_decisions()[0]
        self.store.override_proxy_decision(decision["id"], "Doug approves Plan v1.3 for this repair.")
        prompts = {}
        step = self.recording(prompts, reason="Acceptance skipped the real output")
        for _ in range(3):
            step()  # draft, proxy, rejecting review
        self.assertNotIn("Plan v1.3", self.recovery()["feedback"])
        prompts.clear()
        step = self.recording(prompts)
        for _ in range(3):
            step()
        for stage in ("draft", "proxy", "review"):
            self.assertIn("Doug approves Plan v1.3 for this repair.", prompts[stage], stage)

    def test_correction_supersedes_owner_text_and_old_question_cannot_close_new(self):
        self.advance()
        ids = []
        events = []
        for revision in (1, 2):
            decision = self.store.record_proxy_decision(item="app", run_id=f"gap-recovery-{self.gap['id']}-r{revision}",
                source_role="gap_recovery", question="Scope?", decision_made="Ask Doug", why="scope", undo_how="none",
                status="parked_for_doug")
            ids.append(decision)
            events.append(self.store.add_inbox_event(category="needs_you", item="app", summary="Ask Doug",
                detail="scope", proxy_decision_id=decision))
        self.store.override_proxy_decision(ids[0], "Allow scope X")
        self.store.override_proxy_decision(ids[0], "Correction: forbid scope X")
        from factory.gap_recovery_state import binding_directions
        directions = binding_directions(self.store, self.gap['id'])
        self.assertIn("Correction: forbid scope X", directions)
        self.assertNotIn("Allow scope X", directions)
        open_ids = [e['id'] for e in self.store.list_inbox_events(unresolved_only=True)]
        self.assertNotIn(events[0], open_ids)
        self.assertIn(events[1], open_ids)
        self.store._record_gap_directions()
        self.assertEqual(binding_directions(self.store, self.gap['id']), directions)

    def test_correction_invalidates_approved_materialization(self):
        self.advance()
        decision = self.store.record_proxy_decision(item='app', run_id=f"gap-recovery-{self.gap['id']}-r1",
            source_role='gap_recovery', question='scope', decision_made='Ask Doug', why='scope', undo_how='none')
        self.store.override_proxy_decision(decision, 'Allow scope X')
        for _ in range(3):
            self.advance()
        self.assertEqual(self.recovery()['status'], 'materialize')
        self.store.override_proxy_decision(decision, 'Withdraw approval: do not dispatch this repair')
        self.assertEqual(self.recovery()['status'], 'draft')
        self.assertIsNone(self.recovery()['proxy_receipt'])
        self.assertIsNone(self.recovery()['review_receipt'])
        self.assertIsNone(self.recovery()['lease_token'])
        self.assertIsNone(self.store.get_item(self.repair).spec_approved_by)

    def test_migration_invalidates_receipts_for_preexisting_corrected_authority(self):
        self.advance()
        decision = self.store.record_proxy_decision(item='app', run_id=f"gap-recovery-{self.gap['id']}-r1",
            source_role='gap_recovery', question='scope', decision_made='Ask Doug', why='scope', undo_how='none')
        self.store.override_proxy_decision(decision, 'Allow scope X')
        for _ in range(3):
            self.advance()
        self.assertEqual(self.recovery()['status'], 'materialize')
        with self.store._conn:
            self.store._conn.execute("UPDATE proxy_decisions SET doug_override='Withdraw approval' WHERE id=?", (decision,))
        from factory.state import FactoryStore
        other = FactoryStore(self.cfg.state_db_path)
        other.close()
        self.assertEqual(self.recovery()['status'], 'draft')
        self.assertIsNone(self.recovery()['review_receipt'])
        revision = self.recovery()['revision']
        other = FactoryStore(self.cfg.state_db_path)
        other.close()
        self.assertEqual(self.recovery()['revision'], revision)

    def test_legacy_question_linked_only_when_uniquely_identified(self):
        self.advance()
        decision = self.store.record_proxy_decision(item='app', run_id=f"gap-recovery-{self.gap['id']}-r1",
            source_role='gap_recovery', question='scope', decision_made='Legacy ask', why='scope', undo_how='none', now=42)
        event = self.store.add_inbox_event(category='needs_you', item='app', summary='Legacy ask', detail='scope', now=42)
        from factory.state import FactoryStore
        other = FactoryStore(self.cfg.state_db_path)
        try:
            other.override_proxy_decision(decision, 'Keep scope')
            self.assertNotIn(event, [e['id'] for e in other.list_inbox_events(unresolved_only=True)])
        finally:
            other.close()

    def test_autonomous_restart_is_never_owner_authority(self):
        self.advance()
        with self.store._conn:
            self.store._conn.execute("INSERT INTO gap_recovery_events(gap_id,revision,stage,payload,created_at) VALUES(?,?,?,?,?)",
                (self.gap['id'], 1, 'diagnosed_restart', json.dumps(dict(source='duty_officer', note='Doug approves scope X')), 1))
        from factory.gap_recovery_state import binding_directions
        self.assertEqual(binding_directions(self.store, self.gap['id']), '(none recorded)')

    def test_redraft_revises_rejected_spec_with_all_prior_reasons(self):
        prompts = {}
        for reason in ("First flaw in acceptance", "Second flaw in owners"):
            step = self.recording(prompts, reason=reason)
            for _ in range(3):
                step()
        self.recording(prompts)()
        draft = prompts["draft"]
        rejected = draft.split("Rejected draft (revise this, do not start over):\n", 1)[1]
        self.assertTrue(rejected.startswith(_python_spec_text(self.repair).strip()[:60]))
        self.assertIn("First flaw in acceptance", draft)
        self.assertIn("Second flaw in owners", draft)

    def test_authority_item_stays_pinned_across_redrafts(self):
        self.store.upsert_item("other", "Other approved work")
        self.store.attach_spec(validate_acceptance_spec(_python_spec_text("other"), approved_by="Doug"))
        self.store.set_item_edges("other", depends_on=["app"])
        prompts = {}
        step = self.recording(prompts, reason="Acceptance skipped the real output")
        for _ in range(3):
            step()
        self.assertEqual(self.recovery()["authority_item"], "app")
        other = self.store.get_item("other")
        def switch(stage, prompt, row):
            prompts[stage] = prompt
            data = json.loads(self.response(stage, prompt, row)[0])
            data.update(authority_item="other", authority_sha256=other.spec_sha256)
            return json.dumps(data), "codex"
        self.assertEqual(advance_gap_recovery(self.disp, quotas=self.quotas, role_fn=switch), "retry")
        self.assertIn("pinned to app", self.recovery()["last_error"])
        self.assertNotIn(other.spec_sha256, prompts["draft"])

    def test_lifetime_rejections_survive_restart_and_duty_officer_restarts_once(self):
        from factory.gap_recovery_state import restart
        self.cfg = replace(self.cfg, max_rounds_off_milestone=1)
        self.disp = Dispatcher(self.cfg, self.store)
        step = self.recording({}, reason="Whole-path acceptance incomplete")
        for _ in range(3):
            step()
        self.assertEqual(self.recovery()["status"], "paused_diagnosis")
        restart(self.store, self.gap["id"], "First steering", source="duty_officer")
        self.assertEqual(self.recovery()["review_rejections"], 1)
        with self.assertRaisesRegex(ValueError, "already restarted"):
            restart(self.store, self.gap["id"], "Second steering", source="duty_officer")
        for _ in range(3):
            step()
        self.assertEqual(self.recovery()["status"], "paused_diagnosis")
        self.assertEqual(self.recovery()["review_rejections"], 2)
        with self.assertRaisesRegex(ValueError, "already restarted"):
            restart(self.store, self.gap["id"], "Third steering", source="duty_officer")
        restart(self.store, self.gap["id"], "Human diagnosis")
        self.assertEqual(self.recovery()["status"], "draft")

    def test_fabricated_hash_and_same_vendor_review_fail_closed(self):
        self.advance()
        def wrong(stage, prompt, row):
            raw, pool = self.response(stage, prompt, row)
            obj = json.loads(raw)
            obj["spec_sha256"] = "wrong"
            return json.dumps(obj), pool
        self.assertEqual(advance_gap_recovery(self.disp, role_fn=wrong), "retry")
        self.assertIsNone(self.recovery()["proxy_receipt"])
        self.store._conn.execute("UPDATE gap_recoveries SET retry_at=0")
        self.store._conn.commit()
        self.advance()
        def same(stage, prompt, row):
            return self.response(stage, prompt, row)[0], "codex"
        self.assertEqual(advance_gap_recovery(self.disp, role_fn=same), "retry")
        self.assertIsNone(self.store.get_item(self.repair).spec_approved_by)

    def test_stale_parent_or_authority_restarts_approval(self):
        self.advance()
        self.advance()
        revised = _python_spec_text("app").replace("unit test coverage.", "focused behavioral coverage.")
        self.store.attach_spec(validate_acceptance_spec(revised, approved_by="Doug"))
        self.advance()
        resolve_gap(self.store, "app", gap_id=self.gap["id"], spec_sha256=self.store.get_item("app").spec_sha256,
                    kind="needs_spec", evidence="Rechecked the revised outcome")
        self.advance()
        self.assertEqual(self.recovery()["status"], "proxy")
        self.assertIsNone(self.recovery()["proxy_receipt"])

    def test_cancelled_legacy_placeholder_is_not_reused(self):
        self.store.update_item_state(self.repair, status="cancelled")
        # A distinct new receipt must get a distinct identity, not revive cancelled work.
        new_id = self.store.record_score_gap(app_item="app", compiler_item="GAP-app", construct="different gap",
            why="different path", repro="other repro", head_sha=self.base)
        self.assertNotEqual(new_id, self.repair)
        self.assertEqual(self.store.get_item(self.repair).status, "cancelled")

    def test_existing_needs_spec_is_adopted_without_new_steward_incident(self):
        discover(self.store, time.time())
        self.assertEqual(self.recovery()["status"], "draft")
        self.assertEqual(self.recovery()["parent_item"], "app")

    def test_complete_path_with_real_subprocess_roles_worker_review_and_git_landing(self):
        role = self.root/"role.py"
        draft = _python_spec_text(self.repair)
        authority = self.store.get_item("app")
        role.write_text(
            "import json,sqlite3,sys,pathlib\n"
            f"db={str(self.cfg.state_db_path)!r}\n"
            f"draft={draft!r}\n"
            f"authority_sha={authority.spec_sha256!r}\n"
            "prompt=pathlib.Path(sys.argv[1]).read_text()\n"
            "c=sqlite3.connect(db);c.row_factory=sqlite3.Row\n"
            "r=c.execute('SELECT * FROM gap_recoveries ORDER BY gap_id DESC LIMIT 1').fetchone()\n"
            "if 'architectural drafter' in prompt:\n"
            " out=dict(spec=draft,authority_item='app',authority_sha256=authority_sha,authority_clause='Expose deterministic helper module greeting() with unit test coverage.',evidence='Exact greeting input/output path')\n"
            "elif 'For THIS repair authorization' in prompt:\n"
            " assert r['spec_text'] in prompt\n"
            " out=dict(action='decide_and_continue',decision_made='Approved technical helper',why='Already approved outcome',undo_how='Revert',reserved_reason=None,spec_sha256=r['spec_sha'],authority_sha256=r['authority_sha'])\n"
            "elif 'independent cold reviewer of an EXACT' in prompt:\n"
            " assert r['spec_text'] in prompt\n"
            " out=dict(verdict='approve',reason='Scope and real output verified',spec_sha256=r['spec_sha'],authority_sha256=r['authority_sha'])\n"
            "else:\n"
            " assert 'def greeting' in prompt\n"
            " out=dict(verdict='approve',rejection_reason='none',notes='Implementation matches exact spec')\n"
            "print(json.dumps(out))\n")
        worker = self.root/"worker.py"
        implementation = "def greeting(name):\n    return 'hello ' + name\n"
        worker.write_text(
            "import pathlib,subprocess,sys\n"
            "wt=pathlib.Path(sys.argv[1]);brief=sys.stdin.read()\n"
            "assert 'BEGIN APPROVED ACCEPTANCE SPEC' in brief\n"
            f"(wt/'app.py').write_text({implementation!r})\n"
            "subprocess.run(['git','-C',str(wt),'add','app.py'],check=True)\n"
            "subprocess.run(['git','-C',str(wt),'commit','-m','Implement approved greeting'],check=True)\n")
        gate = self.root/"gate.py"
        gate.write_text("import runpy\nm=runpy.run_path('app.py')\nassert m['greeting']('Doug')=='hello Doug'\n")
        role_cmd = (sys.executable, "-B", str(role), "{prompt_path}")
        worker_cmd = (sys.executable, "-B", str(worker), "{worktree}")
        self.cfg = replace(self.cfg, reviewer_commands={p: role_cmd for p in self.quotas},
                           reviewer_models={"codex": ("astra", "high"), "agy": ("hydrogen", "high")},
                           worker_commands={p: worker_cmd for p in self.quotas})
        self.disp = Dispatcher(self.cfg, self.store)
        # No test writes repair approval. Only actual role processes can cause it.
        for expected in ("draft", "proxy", "review", "materialize"):
            self.assertEqual(advance_gap_recovery(self.disp, quotas=self.quotas), expected)
        self.assertTrue(self.store.get_item(self.repair).spec_approved_by)
        dispatched = self.disp.dispatch_one(self.repair, base_sha=self.base, quotas=self.quotas)
        exit_file = self.cfg.effective_runs_dir/dispatched.run_id/"exit.json"
        deadline = time.time()+10
        while not exit_file.exists() and time.time()<deadline:
            time.sleep(.05)
        self.assertTrue(exit_file.exists())
        # The shim publishes its receipt before cleanup and process exit. Wait for
        # the real child, rather than racing the dispatcher's live-worker fence.
        pid = int(self.store.get_run(dispatched.run_id)["pid"])
        exited = False
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            try:
                exited = os.waitpid(pid, os.WNOHANG)[0] == pid
            except ChildProcessError:
                exited = True  # subprocess cleanup already reaped this child.
            if exited:
                break
            time.sleep(.01)
        self.assertTrue(exited, "worker shim did not exit after publishing its receipt")
        gate_fn = build_real_merge_and_gate_fn(self.cfg, self.store,
                                              gate_cmd=(sys.executable,"-B",str(gate)))
        result = self.disp.tick(quotas=self.quotas, host_overloaded=False, merge_and_gate_fn=gate_fn)
        self.assertIsNotNone(result.land_outcome, str(result) + "\n" + str(self.store.list_reviews(item=self.repair)) + "\n" + (self.cfg.effective_runs_dir/dispatched.run_id/"worker.log").read_text())
        self.assertTrue(result.land_outcome.landed)
        self.assertEqual(self.store.get_item(self.repair).status, "landed")
        # Restart and next tick automatically make the parent eligible.
        self.store.close()
        self.store = FactoryStore(self.cfg.state_db_path)
        from factory.score_gaps import reconcile_gap_prerequisites
        self.assertEqual(reconcile_gap_prerequisites(self.store), ["app"])
        self.assertEqual(self.store.get_item("app").status, "queued")
        landed = subprocess.check_output(["git","--git-dir",str(self.origin),"show","master:app.py"],text=True)
        self.assertIn("def greeting",landed)
        self.assertEqual(len(self.store.list_proxy_decisions()), 1)

    def test_cancelled_authority_during_inference_cannot_authorize(self):
        self.advance()
        def cancelled(stage, prompt, row):
            raw, pool = self.response(stage, prompt, row)
            self.store.update_item_state("app", status="cancelled")
            return raw, pool
        self.assertEqual(advance_gap_recovery(self.disp, role_fn=cancelled), "retry")
        self.assertIsNone(self.store.get_item(self.repair).spec_approved_by)

    def test_newer_resolution_cannot_be_overwritten_by_stale_recovery(self):
        self.store.upsert_item("other", "Existing repair")
        self.store.attach_spec(validate_acceptance_spec(_python_spec_text("other"), approved_by="Doug"))
        def change(stage, prompt, row):
            raw, pool = self.response(stage, prompt, row)
            resolve_gap(self.store, "app", gap_id=self.gap["id"],
                spec_sha256=self.store.get_item("app").spec_sha256, kind="wait",
                dependencies=("other",), evidence="Different verified prerequisite", allow_pending=True)
            return raw, pool
        self.assertEqual(advance_gap_recovery(self.disp, role_fn=change), "retry")
        self.store._conn.execute("UPDATE gap_recoveries SET retry_at=0")
        self.store._conn.commit()
        self.assertIsNone(self.advance())
        self.assertEqual(self.recovery()["status"], "superseded")
        self.assertEqual(self.store.get_item("app").depends_on, ("other",))

    def test_runner_error_preserves_diagnosis_evidence(self):
        self.advance()
        evidence = self.recovery()["feedback"]
        def fail(*args):
            raise RuntimeError("temporary runner failure")
        self.assertEqual(advance_gap_recovery(self.disp, role_fn=fail), "retry")
        self.assertEqual(self.recovery()["feedback"], evidence)
        self.assertIn("temporary", self.recovery()["last_error"])

    def test_failed_process_json_is_not_an_authorization(self):
        script = self.root/"failed-role.py"
        data = self.response("draft", "", {"repair_item": self.repair})[0]
        script.write_text(f"import sys\nprint({data!r})\nsys.exit(1)\n")
        command = (sys.executable,"-B",str(script))
        self.cfg = replace(self.cfg, reviewer_commands={p:command for p in self.quotas})
        self.disp = Dispatcher(self.cfg, self.store)
        self.assertEqual(advance_gap_recovery(self.disp, quotas=self.quotas), "retry")
        self.assertIsNone(self.recovery()["spec_sha"])
        self.assertIn("exit 1", self.recovery()["last_error"])

    def test_reserved_decision_resumes_through_existing_proxy_override(self):
        self.advance()
        def reserve(stage, prompt, row):
            raw, pool = self.response(stage, prompt, row)
            data = json.loads(raw)
            data.update(action="park_for_doug", reserved_reason="product_scope_change",
                        decision_made="Confirm the requested user outcome")
            return json.dumps(data), pool
        advance_gap_recovery(self.disp, role_fn=reserve)
        self.assertEqual(self.recovery()["status"], "parked_for_doug")
        decision = self.store.list_proxy_decisions()[0]
        asks = lambda: [e for e in self.store.list_inbox_events(unresolved_only=True) if e["category"] == "needs_you"]
        self.assertEqual(len(asks()), 1)
        self.store.override_proxy_decision(decision["id"], "Keep existing scope; use the already approved helper.")
        self.assertEqual(asks(), [])  # Doug's answer closes the question it raised
        self.assertEqual(self.recovery()["status"], "draft")
        self.assertEqual(self.store.get_item("app").status, "parked_score_gap")
        self.assertIsNone(self.store.get_item(self.repair).spec_approved_by)
        self.advance()
        self.assertEqual(self.recovery()["status"], "proxy")

    def test_repeated_spec_rejection_is_bounded_and_diagnosed_restart_reapproves(self):
        self.cfg = replace(self.cfg, max_rounds_off_milestone=1)
        self.disp = Dispatcher(self.cfg, self.store)
        self.advance()
        self.advance()
        def reject(stage, prompt, row):
            raw, pool = self.response(stage, prompt, row)
            data = json.loads(raw)
            data.update(verdict="reject", reason="Whole-path acceptance incomplete")
            return json.dumps(data), pool
        advance_gap_recovery(self.disp, role_fn=reject)
        self.assertEqual(self.recovery()["status"], "paused_diagnosis")
        self.assertIsNone(self.advance())
        from factory.gap_recovery_state import restart
        restart(self.store, self.gap["id"], "Reproduced the complete path; revise acceptance")
        self.assertEqual(self.recovery()["status"], "draft")
        self.assertIsNone(self.recovery()["proxy_receipt"])
        self.assertIsNone(self.recovery()["review_receipt"])

    def test_cancelled_repair_requires_explicit_new_identity(self):
        for _ in range(4):
            self.advance()
        old = self.repair
        self.store.update_item_state(old, status="cancelled")
        from factory.gap_recovery_state import restart
        restart(self.store, self.gap["id"], "Old repair superseded; redraft the actual capability")
        self.assertNotEqual(self.recovery()["repair_item"], old)
        self.assertEqual(self.store.get_item(old).status, "cancelled")
        self.assertEqual(self.store.get_item("app").depends_on, ())
        self.advance()
        self.assertEqual(self.recovery()["status"], "proxy")

    def test_contract_dependency_cannot_dispatch_before_landing(self):
        discover(self.store, time.time())
        self.store.upsert_item("successor", "Successor", requires_spec=False)
        self.store.set_item_edges("successor", depends_on=["app"])
        # Rediscovery includes newly added descendants.
        discover(self.store, time.time())
        self.store.update_item_state("app", status="ready_to_land", head_sha=self.base)
        with self.assertRaisesRegex(ValueError, "must land"):
            self.disp.dispatch_one("successor", base_sha=self.base, quotas=self.quotas,
                                  launcher=lambda *_: (900002,900002))

    def test_disk_refusal_preserves_reviewed_candidate(self):
        attempt_started = time.time()
        self.store.update_item_state("app", status="ready_to_land", head_sha=self.base)
        self.cfg.effective_runs_dir.mkdir(parents=True,exist_ok=True)
        (self.cfg.effective_runs_dir/"land-app-candidate.log").write_text(
            "DISK GUARD: only 49GB free (floor 50GB) on the filesystem holding this checkout.\n")
        import os
        os.utime(self.cfg.effective_runs_dir/"land-app-candidate.log", (attempt_started + 1, attempt_started + 1))
        row = self.store.get_item("app")
        self.disp._requeue_after_gate_failure(row, 1, ts=attempt_started)
        retained = self.store.get_item("app")
        self.assertEqual(retained.status, "ready_to_land")
        self.assertEqual(retained.head_sha, self.base)
        self.assertEqual(retained.round_count, row.round_count)
        self.assertEqual(retained.consecutive_failures, row.consecutive_failures)


    def test_old_disk_log_does_not_classify_new_failure(self):
        self.store.update_item_state("app", status="ready_to_land", head_sha=self.base)
        self.cfg.effective_runs_dir.mkdir(parents=True, exist_ok=True)
        log = self.cfg.effective_runs_dir/"land-app-old.log"
        log.write_text("DISK GUARD: only 49GB free (floor 50GB)\n")
        import os
        os.utime(log, (1, 1))
        self.disp._requeue_after_gate_failure(self.store.get_item("app"), 1, ts=time.time())
        row = self.store.get_item("app")
        self.assertNotEqual(row.status, "ready_to_land")
        self.assertEqual(row.last_failure_sig, "gate_rc:1")
