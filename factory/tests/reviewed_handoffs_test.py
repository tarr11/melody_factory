"""Owner approval is durable; normal dispatch/landing retain execution ownership."""
import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from factory.config import FactoryConfig
from factory.dispatcher import Dispatcher
from factory.reviewed_handoffs import register, decide, digest, reconcile, admission_allowed
from factory.score_gaps import resolve_gap, reconcile_gap_prerequisites, resolution_current
from factory.spec import validate_acceptance_spec
from factory.state import FactoryStore
from factory.tests.factory_test import sample_spec_text
from factory.web import render_handoff, render_needs_you_card


class ReviewedHandoffTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Path(self.tmp.name)/'state.db'
        self.store = FactoryStore(self.db)
        self.addCleanup(lambda: self.store.close())
        self.cfg = FactoryConfig.default_for_root(Path(self.tmp.name))
        self.dispatcher = Dispatcher(self.cfg, self.store)
        for item in ('source','life','contract','repair','continuation','parent','role','timer'):
            self.store.upsert_item(item,item,hold_landing=item in {'life','contract','repair'})
            self.store.attach_spec(validate_acceptance_spec(sample_spec_text(item),approved_by='Doug'))
            with self.store._conn:
                self.store._conn.execute('UPDATE work_items SET requires_landed_dependencies=1 WHERE item=?',(item,))
        self.store.set_item_edges('contract',depends_on=['life'])
        self.store.set_item_edges('repair',depends_on=['contract'])
        self.store.set_item_edges('continuation',depends_on=['repair'])
        self.store.set_item_edges('parent',depends_on=['role','timer'])
        for item in ('source','life','contract'):
            self.review(item)
        self.land('source')
        self.store.record_score_gap(app_item='parent',compiler_item='repair',construct='missing',why='needed',repro='test',head_sha='old')
        self.store.update_item_state('parent',status='parked_score_gap')
        gap=self.store.latest_score_gap('parent')
        resolve_gap(self.store,'parent',gap_id=gap['id'],spec_sha256=self.store.get_item('parent').spec_sha256,
                    kind='wait',dependencies=('repair','role','timer'),evidence='All three must land')
        receipt=self.store.score_gap_resolution(gap['id'])
        self.payload={'version':1,'id':'reviewed-contracts','question':'Approve this reviewed contract?',
                      'choices':['New durable format and exact scope amendments'], 'document':'Reviewed proposal',
                      'source':self.pin('source'),'candidates':[self.pin('life'),self.pin('contract')],
                      'amendments':[self.amendment(i) for i in ('repair','continuation','parent')],
                      'gap':{'item':'parent','gap_id':gap['id'],'resolution_id':receipt['id'],
                             'context_json':receipt['context_json'],'dependencies':['repair','role','timer']}}
        self.review_evidence={'payload_sha256':digest(self.payload),'verdict':'approve','reviewer':'independent-reviewer',
                             'exact_specs_reviewed':True,'notes':'Compared complete new specs with reviewed source.'}

    def review(self,item):
        row=self.store.get_item(item)
        count=self.store._conn.execute('SELECT COUNT(*) FROM runs WHERE item=?',(item,)).fetchone()[0]
        run=f'{item}-{row.spec_sha256}-{count}'
        self.store.record_run_start(run_id=run,item=item,worktree_slug=item,round_number=1,
            arm_key='test',pid=0,pgid=0,base_sha='base')
        with self.store._conn:
            self.store._conn.execute("UPDATE runs SET status='succeeded',head_sha=?,ended_at=1 WHERE run_id=?",(run,run))
        self.store.record_review(run_id=run,item=item,reviewer_pool='independent',reviewer_model='test',
            spec_sha256=row.spec_sha256,diff_sha256='diff',verdict='approve',rejection_reason='none',notes='review',
            review_base_sha='base',review_head_sha=run,duration_sec=1)
        self.store.update_item_state(item,status='ready_to_land',head_sha=run)

    def land(self,item):
        row=self.store.get_item(item)
        with self.store._conn:
            self.store._conn.execute('''INSERT INTO landings(candidate_sha,landed_sha,items_json,gate_exit_code,duration_sec,step_timings_json,created_at)
                VALUES(?,?,?,0,0,'{}',1)''',(row.head_sha,row.head_sha,json.dumps([item])))
        self.store.update_item_state(item,status='landed')

    def pin(self,item):
        row=self.store.get_item(item)
        r=self.store._conn.execute('SELECT * FROM reviews WHERE item=? ORDER BY id DESC LIMIT 1',(item,)).fetchone()
        return {'item':item,'head_sha':row.head_sha,'spec_sha256':row.spec_sha256,'depends_on':list(row.depends_on),
                'review_id':r['id'],'run_id':r['run_id']}

    def amendment(self,item):
        row=self.store.get_item(item)
        return {'item':item,'old_text':row.spec_text,'new_text':row.spec_text.replace('instant LiveView','reviewed LiveView'),
                'status':row.status,'hold_landing':row.hold_landing,'depends_on':list(row.depends_on)}

    def register(self):
        return register(self.store,self.payload,self.review_evidence)

    def approve(self):
        self.register()
        return decide(self.store,self.payload['id'],digest(self.payload),'approve','Approve these exact choices')

    def state(self):
        return dict(self.store._conn.execute('SELECT * FROM reviewed_handoffs WHERE id=?',(self.payload['id'],)).fetchone())

    def ready_to_apply(self):
        self.approve()
        reconcile(self.store)
        self.land('life')
        reconcile(self.store)
        reconcile(self.store)
        self.land('contract')
        reconcile(self.store)

    def test_registration_visible_no_approval_or_dispatch_and_idempotent(self):
        old=self.store.get_item('repair').spec_text
        self.register(); self.register()
        self.assertEqual(len(self.store.list_open_needs_you()),1)
        self.assertIn('/handoff/reviewed-contracts',render_needs_you_card(self.store))
        self.assertIn('exact changes',render_handoff(self.store,self.payload['id']))
        reconcile(self.store)
        self.assertEqual(self.store.get_item('repair').spec_text,old)
        self.store.set_item_hold_landing('life',False)
        self.assertEqual(self.dispatcher._select_ready_to_land_batch(),[])
        self.assertFalse(admission_allowed(self.store,'repair',landing=False))

    def test_explicit_decision_hash_and_duplicate(self):
        self.register()
        with self.assertRaises(ValueError):decide(self.store,self.payload['id'],'wrong','approve','yes')
        self.approve(); self.approve()
        self.assertEqual(self.store.list_open_needs_you(),[])
        with self.assertRaises(ValueError):decide(self.store,self.payload['id'],digest(self.payload),'reject','no')

    def test_serial_landings_restart_then_amendment_review_and_gap_resume(self):
        self.approve()
        for identity in ('life','contract'):
            reconcile(self.store)
            self.assertEqual([r.item for r in self.dispatcher._select_ready_to_land_batch()],[identity])
            self.store.close();self.store=FactoryStore(self.db);self.dispatcher=Dispatcher(self.cfg,self.store)
            reconcile(self.store)
            self.assertEqual([r.item for r in self.dispatcher._select_ready_to_land_batch()],[identity])
            self.land(identity);reconcile(self.store)
        reconcile(self.store)
        self.assertEqual(self.state()['applied'],1)
        self.assertIsNone(self.store.get_item('repair').review_verdict)
        self.assertTrue(admission_allowed(self.store,'repair',landing=False))
        self.assertTrue(self.store.get_item('repair').hold_landing)
        current=self.store.score_gap_resolution(self.payload['gap']['gap_id'])
        self.assertNotEqual(current['id'],self.payload['gap']['resolution_id'])
        self.assertEqual(json.loads(current['depends_on_json']),['repair','role','timer'])
        self.assertTrue(resolution_current(self.store,'parent',current))
        self.review('repair'); reconcile(self.store)
        self.assertFalse(self.store.get_item('repair').hold_landing)
        self.assertEqual(self.state()['state'],'done')
        for item in ('repair','role'):
            self.land(item)
        self.assertEqual(reconcile_gap_prerequisites(self.store),[])
        self.land('timer')
        self.assertEqual(reconcile_gap_prerequisites(self.store),['parent'])
        self.assertEqual(reconcile_gap_prerequisites(self.store),[])
        archives=self.store._conn.execute("SELECT evidence_json FROM handoff_transitions WHERE action='amendments_applied'").fetchall()
        self.assertEqual(len(archives),1)
        self.assertEqual(json.loads(archives[0][0])[0]['old']['spec_text'],self.payload['amendments'][0]['old_text'])

    def test_atomic_rollback_if_receipt_refresh_fails(self):
        self.ready_to_apply()
        with patch('factory.score_gaps.resolve_gap_tx',side_effect=RuntimeError('crash')):
            with self.assertRaises(RuntimeError):reconcile(self.store)
        self.assertEqual(self.state()['applied'],0)
        for amendment in self.payload['amendments']:
            self.assertEqual(self.store.get_item(amendment['item']).spec_text,amendment['old_text'])
        reconcile(self.store)
        self.assertEqual(self.state()['applied'],1)
        reconcile(self.store)
        self.assertEqual(self.store._conn.execute("SELECT COUNT(*) FROM handoff_transitions WHERE action='amendments_applied'").fetchone()[0],1)

    def test_stale_spec_or_active_run_refuses_approval(self):
        self.register()
        with self.store._conn:self.store._conn.execute("UPDATE work_items SET spec_sha256='changed' WHERE item='repair'")
        with self.assertRaises(ValueError):self.approve()
        self.assertTrue(self.store.get_item('life').hold_landing)

    def test_active_run_blocks_amendment_without_partial_changes(self):
        self.ready_to_apply()
        self.store.record_run_start(run_id='unexpected',item='repair',worktree_slug='repair',round_number=1,arm_key='test',pid=0,pgid=0)
        reconcile(self.store)
        self.assertEqual(self.state()['state'],'blocked')
        self.assertEqual(self.store.get_item('repair').spec_text,self.payload['amendments'][0]['old_text'])

    def test_stale_source_or_amendment_after_release_blocks_async_landing(self):
        self.approve();reconcile(self.store)
        with self.store._conn:self.store._conn.execute("UPDATE work_items SET spec_sha256='changed' WHERE item='source'")
        self.assertEqual(self.dispatcher._select_ready_to_land_batch(),[])
        with self.store._conn:
            self.store._conn.execute('UPDATE work_items SET spec_sha256=? WHERE item=?',(self.payload['source']['spec_sha256'],'source'))
            self.store._conn.execute("UPDATE work_items SET depends_on_json='[]' WHERE item='repair'")
        self.assertEqual(self.dispatcher._select_ready_to_land_batch(),[])

    def test_old_review_cannot_release_amended_hold(self):
        self.ready_to_apply();reconcile(self.store)
        old=self.payload['amendments'][0]
        self.store.update_item_state('repair',status='ready_to_land',head_sha='old',review_verdict='approve')
        self.store.record_review(run_id='old',item='repair',reviewer_pool='independent',reviewer_model='test',
            spec_sha256=validate_acceptance_spec(old['old_text']).spec_sha256,diff_sha256='diff',verdict='approve',
            rejection_reason='none',notes='old',duration_sec=1)
        reconcile(self.store)
        self.assertTrue(self.store.get_item('repair').hold_landing)
        self.assertEqual(self.state()['state'],'approved')

    def test_rejected_proposal_can_be_superseded_with_reviewed_revision(self):
        self.register();decide(self.store,self.payload['id'],digest(self.payload),'reject','Change defaults')
        replacement=copy.deepcopy(self.payload);replacement['id']='revised';replacement['supersedes']=self.payload['id']
        evidence=self.review_evidence|{'payload_sha256':digest(replacement)}
        register(self.store,replacement,evidence)
        self.assertEqual(self.state()['state'],'superseded')
        self.assertFalse(admission_allowed(self.store,'repair',landing=False))
        self.assertEqual(len(self.store.list_open_needs_you()),1)

    def test_landing_failure_retains_normal_repair_dispatch(self):
        self.approve();reconcile(self.store)
        self.store.update_item_state('life',status='queued')
        reconcile(self.store)
        self.assertEqual(self.state()['state'],'approved')
        self.assertTrue(admission_allowed(self.store,'life',landing=False))
        self.assertFalse(admission_allowed(self.store,'contract',landing=False))

    def test_partial_serial_landing_repair_supersedes_without_relanding_prefix(self):
        self.approve();reconcile(self.store);self.land('life');reconcile(self.store);reconcile(self.store)
        self.store.update_item_state('contract',status='queued')
        reconcile(self.store)
        self.assertTrue(admission_allowed(self.store,'contract',landing=False))
        self.review('contract')
        reconcile(self.store)
        self.assertEqual(self.state()['state'],'blocked')
        replacement=copy.deepcopy(self.payload)
        replacement.update(id='repaired',supersedes=self.payload['id'],landed_prefix=1)
        replacement['candidates'][1]=self.pin('contract')
        register(self.store,replacement,self.review_evidence|{'payload_sha256':digest(replacement)})
        decide(self.store,'repaired',digest(replacement),'approve','Approve revised remaining candidate')
        reconcile(self.store)
        self.assertEqual([r.item for r in self.dispatcher._select_ready_to_land_batch()],['contract'])
        self.assertEqual(self.store.get_item('life').status,'landed')
        self.land('contract');reconcile(self.store);reconcile(self.store)
        self.assertIsNone(self.store.get_item('repair').review_verdict)

    def test_real_ticks_land_serially_and_dispatch_repair_after_one_decision(self):
        from contextlib import ExitStack
        from types import SimpleNamespace
        from factory.bandit import PoolQuotaSnapshot
        for item in ('role','timer'):
            self.store.update_item_state(item,status='parked')
        self.approve()
        merged=[];launched=[]
        def gate(rows):
            merged.append([r.item for r in rows])
            self.store.record_landing(candidate_sha=rows[0].head_sha,landed_sha=rows[0].head_sha,
                items=[r.item for r in rows],gate_exit_code=0,duration_sec=0)
            return (0,rows[0].head_sha,[],0,0)
        def launch(item,**kwargs):
            launched.append(item)
            self.store.update_item_state(item,status='running')
            return SimpleNamespace(run_id='launched-'+item)
        with ExitStack() as stack:
            stack.enter_context(patch('factory.dispatcher.poll_and_advance_runs',return_value=[]))
            stack.enter_context(patch('factory.steward.run_steward_sweep',return_value=[]))
            stack.enter_context(patch('factory.gap_recovery.advance_gap_recovery',return_value=[]))
            stack.enter_context(patch('factory.push.spawn_delivery'))
            stack.enter_context(patch.object(self.dispatcher,'dispatch_one',side_effect=launch))
            for _ in range(5):
                self.dispatcher.tick(quotas={'codex':PoolQuotaSnapshot('codex',100,1)},base_sha='base',
                                     host_overloaded=False,merge_and_gate_fn=gate)
        self.assertEqual(merged,[['life'],['contract']])
        self.assertEqual(launched,['repair'])
        self.assertEqual(self.store.get_item('parent').status,'parked_score_gap')

    def test_full_landed_prefix_can_recover_before_amendment_application(self):
        self.ready_to_apply()
        self.store.record_run_start(run_id='unexpected',item='repair',worktree_slug='repair',round_number=1,arm_key='test',pid=0,pgid=0)
        reconcile(self.store)
        self.assertEqual(self.state()['state'],'blocked')
        with self.store._conn:
            self.store._conn.execute("UPDATE runs SET status='stopped' WHERE run_id='unexpected'")
        self.store.update_item_state('repair',status='queued')
        replacement=copy.deepcopy(self.payload)
        replacement.update(id='fully-landed',supersedes=self.payload['id'],landed_prefix=2)
        register(self.store,replacement,self.review_evidence|{'payload_sha256':digest(replacement)})
        decide(self.store,'fully-landed',digest(replacement),'approve','Approve corrected remaining handoff')
        reconcile(self.store)
        row=self.store._conn.execute("SELECT applied FROM reviewed_handoffs WHERE id='fully-landed'").fetchone()
        self.assertEqual(row['applied'],1)
        self.assertEqual(self.dispatcher._select_ready_to_land_batch(),[])
