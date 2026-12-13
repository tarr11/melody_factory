import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from unittest.mock import patch
from factory.config import FactoryConfig
from factory.state import FactoryStore
from factory import development_plans as plans
from factory.development_plan_view import render_plan

class DevelopmentPlansTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory();self.addCleanup(tmp.cleanup);self.root=Path(tmp.name)
        self.cfg=FactoryConfig(state_db_path=self.root/'factory.db',worktrees_root=self.root/'wts',
            score_gaps_dir=self.root/'gaps',runs_dir=self.root/'runs',repo_root=self.root)
        self.store=FactoryStore(self.cfg.state_db_path);self.addCleanup(self.store.close)
        self.store.upsert_item('item','Build feature',requires_spec=False)
        self.wt=self.cfg.worktrees_root/'item';self.wt.mkdir(parents=True)
        subprocess.run(['git','init',str(self.wt)],check=True,capture_output=True)
        subprocess.run(['git','-C',str(self.wt),'-c','user.name=Test','-c','user.email=test@example.com','commit','--allow-empty','-m','base'],check=True,capture_output=True)
        self.store.record_run_start(run_id='run-1',item='item',worktree_slug='item',round_number=1,
            arm_key='single_module_rust:sol:high:codex',pid=123,pgid=123)
        self.store.update_item_state('item',status='running',round_count=1)
        self.run_dir=self.cfg.effective_runs_dir/'run-1';self.run_dir.mkdir(parents=True)
        (self.run_dir/'brief.md').write_text('original brief')
        self.plan={'approach':'Use existing owner; estimate excludes review.', 'steps':[
            {'id':'s1','title':'Implement root','deliverable':'existing module change','acceptance':'focused test', 'depends_on':[], 'estimate_minutes':20},
            {'id':'s2','title':'Check compatibility','deliverable':'existing clients unchanged','acceptance':'compatibility checks','depends_on':['s1'],'estimate_minutes':10}]}

    def invoke(self, cfg, store, stage, prompt, run, author=None):
        if stage=='draft':return json.dumps(self.plan),'codex'
        record=plans.get_plan(store,'run-1')
        return json.dumps({'verdict':'approve','notes':'Bounded plan matches scope and owners',
            'plan_sha':record['plan_sha'],'spec_sha':record['spec_sha'],'inspected_head':record['inspected_head']}),'claude'

    def prepare(self, **kwargs):
        return plans.prepare(self.cfg,self.store,'run-1',invoke=self.invoke,**kwargs)

    def report(self):
        return json.loads((self.run_dir/'development-progress.json').read_text())

    def publish(self,value):
        (self.run_dir/'development-progress.json').write_text(json.dumps(value))
        plans.ingest_progress(self.store,self.cfg,'run-1')

    def test_review_does_not_grant_code_or_scope_approval(self):
        before=self.store.get_item('item');record=self.prepare()
        self.assertEqual(record['state'],'approved')
        self.assertEqual(before,self.store.get_item('item'))
        self.assertEqual(self.store.list_reviews(item='item'),[])
        self.assertIn('REVIEWED DEVELOPMENT PLAN',(self.run_dir/'brief.md').read_text())
        ctx=plans.review_context(self.store,self.cfg,'run-1')
        self.assertIn('PROGRESS BOOKKEEPING NOTE (non-blocking)',ctx)

    def test_progress_requires_identity_evidence_dependency_order_and_sequence(self):
        record=self.prepare();p=self.report()
        p['sequence']=1;p['steps'][1]['status']='working';self.publish(p)
        self.assertIn('dependencies',plans.get_plan(self.store,'run-1')['error'])
        p['steps'][1]['status']='waiting';p['steps'][0].update(status='done',remaining_minutes=0,evidence='test artifact: pass')
        self.publish(p);self.assertEqual(plans.get_plan(self.store,'run-1')['error'],'')
        p['steps'][1]['status']='working';self.publish(p)
        self.assertIn('sequence',plans.get_plan(self.store,'run-1')['error'])
        p['sequence']=2;p['steps'][1].update(status='done',remaining_minutes=0,evidence='compatibility passed')
        self.publish(p);self.assertIn('WORKER-REPORTED',plans.review_context(self.store,self.cfg,'run-1'))
        p['plan_sha']='wrong';p['sequence']=3;self.publish(p)
        self.assertIn('different run',plans.get_plan(self.store,'run-1')['error'])

    def test_changed_spec_during_review_never_admits_implementation(self):
        def invoke(*args):
            result=self.invoke(*args)
            if args[2]=='review':
                with self.store._conn:self.store._conn.execute("UPDATE work_items SET spec_sha256='changed' WHERE item='item'")
            return result
        with self.assertRaises(ValueError):plans.prepare(self.cfg,self.store,'run-1',invoke=invoke)
        self.assertEqual(plans.get_plan(self.store,'run-1')['state'],'failed')
        self.assertEqual((self.run_dir/'brief.md').read_text(),'original brief')

    def test_unbound_review_refuses(self):
        def invoke(*args):
            if args[2]=='draft':return self.invoke(*args)
            return json.dumps({'verdict':'approve','notes':'ok','plan_sha':'other','spec_sha':'other'}),'claude'
        with self.assertRaises(ValueError):plans.prepare(self.cfg,self.store,'run-1',invoke=invoke)
        self.assertEqual(plans.get_plan(self.store,'run-1')['state'],'failed')

    def test_material_revision_cannot_pass_code_gate(self):
        self.prepare();p=self.report();p['sequence']=1;p['replan_reason']='Need a different existing owner'
        self.publish(p)
        self.assertEqual(plans.get_plan(self.store,'run-1')['state'],'replan')
        with self.assertRaises(ValueError):plans.review_context(self.store,self.cfg,'run-1')

    def test_retrospective_does_not_change_existing_attempt_gate(self):
        self.prepare(retrospective=True)
        with self.store._conn:self.store._conn.execute("UPDATE development_plans SET state='rejected' WHERE run_id='run-1'")
        self.assertIn('retrospectively',plans.review_context(self.store,self.cfg,'run-1'))
        self.assertEqual((self.run_dir/'brief.md').read_text(),'original brief')

    def test_plan_refuses_cycles_and_unbounded_estimates(self):
        self.plan['steps'][0]['depends_on']=['s2']
        with self.assertRaises(ValueError):plans.validate_plan(self.plan)
        self.plan['steps'][0]['depends_on']=[];self.plan['steps'][0]['estimate_minutes']=float('nan')
        with self.assertRaises(ValueError):plans.validate_plan(self.plan)

    def test_plan_page_escapes_and_marks_reported_progress(self):
        self.plan['steps'][0]['title']='<script>unsafe</script>';record=self.prepare(retrospective=True)
        rendered=render_plan(record,now=record['updated_at'])
        self.assertNotIn('<script>',rendered);self.assertIn('&lt;script&gt;',rendered)
        self.assertIn('not a prerequisite',rendered);self.assertIn('Awaiting a progress report',rendered)

    def test_preflight_failure_writes_exit_receipt_without_running_command(self):
        marker=self.root/'ran';receipt=self.root/'exit.json'
        shim=Path(plans.__file__).with_name('runner_shim.py')
        result=subprocess.run([sys.executable,str(shim),'--exit-file',str(receipt),
            '--development-plan-config',str(self.root/'missing.toml'),'--run-id','no-run',
            '--',sys.executable,'-c',f'from pathlib import Path;Path({str(marker)!r}).touch()'],capture_output=True)
        self.assertNotEqual(result.returncode,0);self.assertFalse(marker.exists())
        self.assertEqual(json.loads(receipt.read_text())['exit_code'],1)

    def test_malformed_reports_cannot_crash_ingestion(self):
        self.prepare()
        for bad in ([], {}, 123):
            p=self.report();p['sequence']=1;p['steps'][0]['status']=bad
            self.publish(p)
            self.assertIn('Unknown step or status',plans.get_plan(self.store,'run-1')['error'])
        p=self.report();p['sequence']=1;p['steps'][0]['status']='waiting';p['steps'][0]['remaining_minutes']=10**500
        self.publish(p);self.assertIn('finite estimate',plans.get_plan(self.store,'run-1')['error'])
        self.plan['steps'][0]['id']=' s1 '
        with self.assertRaises(ValueError):plans.validate_plan(self.plan)

    def test_template_is_not_a_progress_report(self):
        self.prepare();plans.ingest_progress(self.store,self.cfg,'run-1')
        self.assertIsNone(plans.get_plan(self.store,'run-1')['progress_at'])

    def test_invalid_final_report_warns_without_blocking_code_review(self):
        self.prepare();p=self.report();p['sequence']=1
        for step in p['steps']:step.update(status='done',remaining_minutes=0,evidence='test artifact passed')
        self.publish(p);self.assertNotIn('PROGRESS BOOKKEEPING NOTE',plans.review_context(self.store,self.cfg,'run-1'))
        p['sequence']=2;p['steps'][0]['evidence']='';self.publish(p)
        ctx=plans.review_context(self.store,self.cfg,'run-1')
        self.assertIn('PROGRESS BOOKKEEPING NOTE (non-blocking)',ctx)
        self.assertIn('Done requires evidence',ctx)

    def test_retrospective_observer_is_attributed(self):
        self.prepare(retrospective=True)
        def observe(*args):
            p=self.report();p['sequence']=1;p['steps'][0].update(status='working',evidence='Existing source inspected; tests still unverified')
            return json.dumps(p),'codex'
        with self.store._conn:self.store._conn.execute("UPDATE development_plans SET observer_started=100 WHERE run_id='run-1'")
        plans.observe(self.cfg,self.store,'run-1',invoke=observe)
        record=plans.get_plan(self.store,'run-1')
        plans.ingest_progress(self.store,self.cfg,'run-1')
        record=plans.get_plan(self.store,'run-1')
        self.assertEqual(record['error'],'')
        self.assertEqual(record['progress_source'],'observer')
        self.assertIn('Read-only observer',render_plan(record,now=record['progress_at']))

    def test_overlapping_observer_cannot_publish_after_claim_replaced(self):
        self.prepare(retrospective=True)
        with self.store._conn:self.store._conn.execute("UPDATE development_plans SET observer_started=100 WHERE run_id='run-1'")
        def observe(*args):
            with self.store._conn:self.store._conn.execute("UPDATE development_plans SET observer_started=200 WHERE run_id='run-1'")
            p=self.report();p['sequence']=1;return json.dumps(p),'codex'
        plans.observe(self.cfg,self.store,'run-1',invoke=observe)
        self.assertIsNone(plans.get_plan(self.store,'run-1')['progress_json'])

    def test_observer_launch_failure_is_contained_and_lease_prevents_overlap(self):
        self.prepare(retrospective=True)
        cfg=replace(self.cfg,_source_path=self.root/'config.toml')
        with patch('factory.development_plans.subprocess.Popen',side_effect=OSError('unavailable')) as launch:
            plans.launch_observers(cfg,self.store)
            plans.launch_observers(cfg,self.store)
            self.assertEqual(launch.call_count,1)
        self.assertIn('Could not start',plans.get_plan(self.store,'run-1')['error'])

    def test_rejected_plan_is_revised_with_feedback_and_archived(self):
        calls=[]
        def invoke(*args):
            calls.append(args[2]);result,pool=self.invoke(*args)
            if calls==['draft','review']:
                reply=json.loads(result);reply.update(verdict='reject',notes='Existing implementation is present; plan remaining checks only')
                return json.dumps(reply),pool
            if calls==['draft','review','draft']:
                self.assertIn('plan remaining checks only',args[3])
            return result,pool
        record=plans.prepare(self.cfg,self.store,'run-1',invoke=invoke)
        self.assertEqual(record['state'],'approved')
        self.assertEqual(calls,['draft','review','draft','review'])
        self.assertEqual(self.store._conn.execute('SELECT COUNT(*) FROM development_plan_revisions').fetchone()[0],1)

    def test_new_attempt_uses_latest_plan_not_old_rejected_revision(self):
        self.prepare()
        old=plans.get_plan(self.store,'run-1');old['review_notes']='SUPERSEDED REJECTION'
        with self.store._conn:
            self.store._conn.execute('INSERT INTO development_plan_revisions(item,run_id,record_json,created_at) VALUES(?,?,?,?)',
                ('item','run-1',json.dumps(old),1))
        self.store.finish_run_record('run-1',status='failed',exit_code=1)
        self.store.record_run_start(run_id='run-2',item='item',worktree_slug='item',round_number=2,
            arm_key='single_module_rust:sol:high:codex',pid=124,pgid=124)
        self.store.update_item_state('item',status='running',round_count=2)
        folder=self.cfg.effective_runs_dir/'run-2';folder.mkdir();(folder/'brief.md').write_text('brief')
        def invoke(cfg,store,stage,prompt,run,author=None):
            if stage=='draft':
                self.assertNotIn('SUPERSEDED REJECTION',prompt)
                self.assertIn('Bounded plan matches scope',prompt)
                return json.dumps(self.plan),'codex'
            record=plans.get_plan(store,'run-2')
            return json.dumps({'verdict':'approve','notes':'Current plan', 'plan_sha':record['plan_sha'],
                'spec_sha':record['spec_sha'],'inspected_head':record['inspected_head']}),'claude'
        plans.prepare(self.cfg,self.store,'run-2',invoke=invoke)

    def test_planner_and_reviewer_receive_pinned_successor_and_diagnosis(self):
        from factory.spec import validate_acceptance_spec
        self.store.upsert_item('execute','Execute generated starts')
        self.store.attach_spec(validate_acceptance_spec('item: execute\nallowed_languages: rust\nOutcome: Execute generated starts\nNon-goals: lowering\nSketch: start_observe()\nAcceptance: generated roots execute',approved_by='Doug'))
        self.store.set_item_edges('execute',depends_on=['item'])
        self.store.update_item_state('item',status='running',diagnosis_note='Verified: current item lowers and seals only; execution belongs to execute.')
        seen=[]
        def invoke(cfg,store,stage,prompt,run,author=None):
            seen.append(prompt)
            self.assertIn('Execute generated starts',prompt)
            self.assertIn('current item lowers and seals only',prompt)
            return self.invoke(cfg,store,stage,prompt,run,author)
        record=plans.prepare(self.cfg,self.store,'run-1',invoke=invoke)
        self.assertEqual(len(seen),2)
        self.assertTrue(plans.current(self.store,record))
        with self.store._conn:
            self.store._conn.execute("UPDATE work_items SET spec_sha256='changed' WHERE item='execute'")
        self.assertFalse(plans.current(self.store,record))

    def test_legacy_plan_context_remains_current_after_scope_context_rollout(self):
        record=self.prepare()
        old=json.loads(record['context_json'])
        old.pop('engineering_diagnosis');old.pop('adjacent_specs')
        record.update(context_json=plans.canonical(old),context_sha=plans.digest(old))
        self.assertTrue(plans.current(self.store,record))

    def test_second_plan_rejection_proceeds_with_advisory_warnings(self):
        calls=[]
        def invoke(*args):
            calls.append(args[2]);result,pool=self.invoke(*args)
            if args[2]=='review':
                reply=json.loads(result);reply.update(verdict='reject',notes='Still worried about edge case X')
                return json.dumps(reply),pool
            return result,pool
        record=plans.prepare(self.cfg,self.store,'run-1',invoke=invoke)
        self.assertEqual(record['state'],'approved')
        self.assertEqual(calls,['draft','review','draft','review'])
        self.assertIn('Advisory plan-review warnings',record['review_notes'])
        self.assertIn('Still worried about edge case X',record['review_notes'])
        brief=(self.run_dir/'brief.md').read_text()
        self.assertIn('--- PLAN REVIEW WARNINGS (ADVISORY) ---',brief)
        self.assertIn('Still worried about edge case X',brief)

    def test_plan_view_shows_step_counts_not_minute_estimates(self):
        record=self.prepare()
        rendered=render_plan(record,now=record['updated_at'])
        self.assertIn('0 of 2 steps done',rendered)
        self.assertNotIn('min remaining',rendered)
        self.assertNotIn('Estimated work remaining',rendered)

    def test_item_detail_renders_milestone_dependency_tree(self):
        from factory.web_detail import build_item_detail_payload, render_item_detail_page
        self.store.upsert_item('prereq','Prerequisite task',requires_spec=False)
        self.store.update_item_state('prereq',status='landed')
        self.store.upsert_item('mid','Middle task',requires_spec=False)
        self.store.upsert_item('A-goal','Final milestone',requires_spec=False)
        self.store.upsert_item('parked-later','Parked future item',requires_spec=False)
        self.store.update_item_state('parked-later',status='parked')
        self.store.set_item_edges('item',depends_on=['prereq'])
        self.store.set_item_edges('mid',depends_on=['item'])
        self.store.set_item_edges('A-goal',depends_on=['item','mid'])
        self.store.set_item_edges('parked-later',depends_on=['A-goal'])
        detail=build_item_detail_payload(self.cfg,self.store,'item')
        self.assertEqual(detail['downstream_remaining'],2)
        self.assertEqual(detail['terminal_milestones'],['A-goal'])
        self.assertEqual([n['item'] for n in detail['downstream_tree']],['mid','A-goal'])
        page=render_item_detail_page(detail,'tok')
        self.assertIn('Milestone &amp; dependency path',page)
        self.assertIn('Blocking <strong>2 remaining item(s)</strong>',page)
        self.assertIn('prereq',page)
        self.assertLess(page.index('mid'),page.index('A-goal'))
        self.assertNotIn('parked-later',page)

    def test_item_detail_surfaces_live_worktree_activity_when_log_buffered(self):
        from factory.web_detail import build_item_detail_payload, render_item_detail_page
        (self.wt/'driver.rs').write_text('fn main() {}\n')
        detail=build_item_detail_payload(self.cfg,self.store,'item')
        self.assertIsNotNone(detail['live_activity'])
        self.assertIn('Edited driver.rs',detail['live_activity']['label'])
        page=render_item_detail_page(detail,'tok')
        self.assertIn('Edited driver.rs',page)

    def test_obj_extracts_json_with_leading_prose(self):
        parsed=plans.obj('Writing the revised plan JSON now.\n\n{"approach":"ok","steps":[]}')
        self.assertEqual(parsed,{'approach':'ok','steps':[]})
        fenced=plans.obj('Here it is:\n```json\n{"verdict":"approve"}\n```')
        self.assertEqual(fenced,{'verdict':'approve'})

    def test_reuses_approved_plan_after_quota_exhausted_without_reinvoking(self):
        first=self.prepare()
        self.store.finish_run_record('run-1',status='quota_exhausted',exit_code=1,failure_class='worker_quota_429')
        self.store.record_run_start(run_id='run-2',item='item',worktree_slug='item',round_number=1,
            arm_key='single_module_rust:opus:high:claude',pid=125,pgid=125)
        self.store.update_item_state('item',status='running',round_count=1)
        folder=self.cfg.effective_runs_dir/'run-2';folder.mkdir();(folder/'brief.md').write_text('brief')
        def fail_if_called(*args,**kwargs):
            raise AssertionError('Should have reused approved plan without calling planner/reviewer')
        reused=plans.prepare(self.cfg,self.store,'run-2',invoke=fail_if_called)
        self.assertEqual(reused['state'],'approved')
        self.assertEqual(reused['plan_sha'],first['plan_sha'])
        self.assertIn('REVIEWED DEVELOPMENT PLAN',(folder/'brief.md').read_text())

    def test_worker_authored_plan_has_zero_preflight_delay_and_renders_progress(self):
        rec=plans.init_worker_authored_plan(self.cfg,self.store,'run-1')
        self.assertEqual(rec['state'],'approved')
        self.assertEqual(rec['reviewer_pool'],'worker_self')
        self.assertIn('PROGRESS CHECKLIST',(self.run_dir/'brief.md').read_text())
        self.assertEqual(plans.review_context(self.store,self.cfg,'run-1'),'')
        (self.run_dir/'development-progress.json').write_text(json.dumps({
            'approach':'Edit live chords in place',
            'steps':[
                {'id':'s1','title':'Wire carrier','status':'done','evidence':'tests pass'},
                {'id':'s2','title':'Run validation','status':'working','evidence':''},
            ],
        }))
        plans.ingest_progress(self.store,self.cfg,'run-1')
        updated=plans.get_plan(self.store,'run-1')
        rendered=render_plan(updated,now=updated['updated_at'])
        self.assertIn('1 of 2 steps done',rendered)
        self.assertIn('Wire carrier',rendered)
        self.assertIn('WORKER-AUTHORED PLAN',plans.review_context(self.store,self.cfg,'run-1'))
