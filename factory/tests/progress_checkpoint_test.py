import json
import tempfile
import unittest
from pathlib import Path
from factory.config import FactoryConfig, PoolConfig
from factory.state import FactoryStore
from factory.dispatcher import Dispatcher
from factory.steward import run_steward_sweep

class ProgressCheckpointTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        root=Path(tmp.name)
        self.cfg=FactoryConfig(state_db_path=root/'state.db',worktrees_root=root/'wts',
            score_gaps_dir=root/'gaps',repo_root=root,pools={'codex':PoolConfig('codex')})
        self.store=FactoryStore(self.cfg.state_db_path);self.addCleanup(self.store.close)
        self.store.upsert_item('design','Design',pipeline_stage='design',requires_spec=False)
        self.store.update_item_state('design',status='paused_diagnosis',round_count=4,
                                     consecutive_failures=4,now=100)
        self.disp=Dispatcher(self.cfg,self.store)

    def sweep(self, **extra):
        return run_steward_sweep(self.disp,steward_fn=lambda i,p:json.dumps(dict(
            action='rerun',diagnosis='Progress reviewed',fix_scope='Fix remaining receipt retention',**extra)),now=500)

    def test_checkpoint_grants_one_attempt_and_keeps_authority(self):
        before=self.store.get_item('design')
        self.sweep(evidence='Review r3 field finding resolved; r4 still needs receipt recovery')
        after=self.store.get_item('design')
        self.assertEqual((after.status,after.round_count,after.max_rounds),('queued',4,5))
        self.assertEqual(after.spec_sha256,before.spec_sha256)
        self.assertEqual(after.spec_approved_by,before.spec_approved_by)
        self.assertFalse(after.cap_lifted)
        self.assertIn('r3',after.diagnosis_note)
        self.assertEqual(self.store.list_open_needs_you(),[])

    def test_missing_evidence_stops_and_notifies(self):
        self.sweep()
        self.assertEqual(self.store.get_item('design').status,'parked')
        self.assertEqual(len(self.store.list_open_needs_you()),1)

    def test_stale_assessment_cannot_requeue_or_extend(self):
        before=self.store.get_item('design')
        self.store.update_item_state('design',status='parked',park_reason='Owner hold')
        with self.assertRaises(ValueError):
            self.store.continue_after_checkpoint(before,evidence='Evidence',fix_scope='Repair')
        self.assertEqual(self.store.get_item('design').max_rounds,4)
        self.assertEqual(self.store.get_item('design').status,'parked')

    def test_repeated_checkpoint_does_not_reset_rounds(self):
        self.sweep(evidence='Prior finding fixed; remaining receipt issue scoped')
        self.store.update_item_state('design',status='paused_diagnosis',round_count=18)
        row=self.store.get_item('design')
        self.store.continue_after_checkpoint(row,evidence='New root cause identified',fix_scope='Changed repair')
        self.assertEqual(self.store.get_item('design').round_count,18)
        self.assertEqual(self.store.get_item('design').max_rounds,19)

    def test_no_plan_or_alternative_action_cannot_bypass_checkpoint(self):
        for index, action in enumerate(('rerun','stop_and_requeue','promote_to_build','group_coupled_items','escalate')):
            with self.subTest(action=action):
                self.store.update_item_state('design',status='paused_diagnosis',park_reason=None)
                run_steward_sweep(self.disp,steward_fn=lambda i,p:json.dumps({
                    'action':action,'evidence':'Review r3 improved','diagnosis':'Needs repair'}),now=10000 * (index + 1))
                self.assertEqual(self.store.get_item('design').status,'parked')
                self.assertEqual(self.store.get_item('design').max_rounds,4)

    def test_unavailable_assessment_has_deadline_even_with_other_work(self):
        self.store.upsert_item('other','Other work',requires_spec=False)
        self.store.update_item_state('other',status='running')
        run_steward_sweep(self.disp,now=999)
        self.assertEqual(self.store.get_item('design').status,'paused_diagnosis')
        run_steward_sweep(self.disp,now=1000)
        self.assertEqual(self.store.get_item('design').status,'parked')
        self.assertEqual(len(self.store.list_open_needs_you()),1)

    def test_expiry_rejects_stale_snapshot(self):
        row=self.store.get_item('design')
        self.store.update_item_state('design',status='queued')
        self.assertFalse(self.store.expire_progress_checkpoint(row,now=1000))
        self.assertEqual(self.store.get_item('design').status,'queued')

    def test_factory_bug_checkpoint_cannot_disappear(self):
        run_steward_sweep(self.disp,steward_fn=lambda i,p:json.dumps({
            'action':'flag_factory_bug','diagnosis':'Provider unavailable'}),now=500)
        self.assertEqual(self.store.get_item('design').status,'paused_diagnosis')
        run_steward_sweep(self.disp,now=1400)
        self.assertEqual(self.store.get_item('design').status,'parked')
        self.assertEqual(len(self.store.list_open_needs_you()),1)
