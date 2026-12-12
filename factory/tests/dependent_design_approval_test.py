"""Prerequisite context must not approve a dependent item's design."""
from pathlib import Path
import tempfile
import unittest
from factory.bandit import PoolQuotaSnapshot
from factory.config import FactoryConfig, PoolConfig
from factory.dispatcher import Dispatcher
from factory.state import FactoryStore

class DependentDesignApprovalTests(unittest.TestCase):
    def test_rejected_dependent_keeps_design_stage_and_receives_reference(self):
        for status in ('ready_to_land', 'landed'):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                cfg = FactoryConfig(state_db_path=root/'state.sqlite3', worktrees_root=root/'wts', score_gaps_dir=root/'gaps', repo_root=root, pools={'codex': PoolConfig('codex')})
                store = FactoryStore(cfg.state_db_path)
                try:
                    store.upsert_item('lifecycle', 'Lifecycle', pipeline_stage='design', requires_spec=False)
                    store.attach_design('lifecycle', '# Approved lifecycle', approved_by='reviewer')
                    store.update_item_state('lifecycle', status=status, head_sha='a'*40)
                    store.upsert_item('contract', 'Full contract', pipeline_stage='design', requires_spec=False)
                    store.set_item_edges('contract', depends_on=['lifecycle'])
                    store.update_item_state('contract', status='queued', round_count=1, review_verdict='reject', diagnosis_note='Repair own contract')
                    disp = Dispatcher(cfg, store, read_proc_ticks=lambda pid: None)
                    quotas = {'codex': PoolQuotaSnapshot('codex', 90.0, 4.0)}
                    self.assertEqual([r.item for r in disp.select_dispatchable_items(quotas=quotas)], ['contract'])
                    row = store.get_item('contract')
                    self.assertEqual(row.pipeline_stage, 'design')
                    self.assertEqual(row.review_verdict, 'reject')
                    self.assertIsNone(row.design_text)
                    self.assertIsNone(row.design_approved_by)
                    run = disp.dispatch_one('contract', base_sha='a'*40, quotas=quotas, launcher=lambda *args: (123456, 123456))
                    self.assertIn('role: architect_design', run.worker_packet)
                    self.assertIn('PREREQUISITE DESIGN REFERENCE: lifecycle', run.worker_packet)
                    self.assertIn('# Approved lifecycle', run.worker_packet)
                    self.assertNotIn('BEGIN APPROVED DESIGN', run.worker_packet)
                    self.assertEqual(store.get_item('contract').pipeline_stage, 'design')
                finally:
                    store.close()

if __name__ == '__main__':
    unittest.main()
