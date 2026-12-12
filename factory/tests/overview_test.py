"""The home page distinguishes work happening now from finished, held candidates."""
from pathlib import Path
import tempfile
import unittest
from factory.config import FactoryConfig
from factory.state import FactoryStore
from factory.web import build_status_payload, render_moving_tab, _layout

class OverviewTests(unittest.TestCase):
    def test_held_candidates_never_look_like_running_workers(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = FactoryConfig.default_for_root(Path(tmp))
            store = FactoryStore(cfg.state_db_path)
            try:
                store.upsert_item('contract', 'Internal contract title', human_summary='Stage 2 contract', requires_spec=False)
                store.update_item_state('contract', status='ready_to_land', head_sha='a'*40,
                    park_reason='Waiting for contract approval. Next: present the reviewed contract.')
                store.set_item_hold_landing('contract', True)
                store.upsert_item('dependent', 'Build the release engine', requires_spec=False)
                store.set_item_edges('dependent', depends_on=['contract'])
                with store._conn:
                    store._conn.execute("UPDATE work_items SET requires_landed_dependencies=1 WHERE item='dependent'")
                payload = build_status_payload(cfg, store)
                page = _layout('Factory status', 'moving', payload, render_moving_tab(payload)).decode()
                self.assertIn('No workers are running', page)
                self.assertIn('0 running', page)
                self.assertIn('1 finished but not merged', page)
                self.assertIn('Waiting for contract approval', page)
                self.assertIn('Next: present the reviewed contract', page)
                self.assertNotIn('Starting...', page)
                self.assertNotIn('Active &amp; Ready Lanes', page)
                self.assertNotIn('Attempt #', page)
                self.assertIn('<details', page)
                self.assertEqual(payload['inbox']['queued_or_paused'][0]['waiting_on'], ['contract'])
                self.assertEqual(sum(g['running'] for g in payload['inbox']['groups'].values()), 0)
            finally:
                store.close()

    def test_real_worker_and_unheld_candidate_are_distinct(self):
        payload = dict(budget={}, recent_landings=[], overview_items={}, inbox=dict(
            queued_or_paused=[], moving=[dict(item='live',title='Implement release engine',status='running',run_id='run1',log_age_sec=10),
                dict(item='done',title='Reviewed change',status='ready_to_land',run_id=None,hold_landing=False)]))
        page = render_moving_tab(payload)
        self.assertIn('1 item running', page)
        self.assertIn('Waiting to merge', page)
        self.assertNotIn('What is blocking progress', page)
        self.assertNotIn('Starting...', page)

    def test_missing_worker_or_hold_reason_is_not_invented(self):
        payload = dict(budget={}, recent_landings=[], overview_items={}, inbox=dict(
            queued_or_paused=[], moving=[dict(item='lost',title='Lost worker',status='running',run_id=None),
                dict(item='held',title='<unsafe>',status='ready_to_land',run_id=None,hold_landing=True)]))
        page = render_moving_tab(payload)
        self.assertIn('No worker is attached', page)
        self.assertIn('reason has not been recorded', page)
        self.assertIn('&lt;unsafe&gt;', page)
        self.assertNotIn('Starting...', page)
