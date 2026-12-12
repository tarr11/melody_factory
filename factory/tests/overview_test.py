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

    def test_decision_opens_item_with_details_instead_of_feed(self):
        from factory.web_detail import build_item_detail_payload, render_item_detail_page
        with tempfile.TemporaryDirectory() as tmp:
            cfg = FactoryConfig.default_for_root(Path(tmp))
            store = FactoryStore(cfg.state_db_path)
            try:
                store.upsert_item('choice', 'Choose behavior', requires_spec=False)
                store.update_item_state('choice', status='parked_for_doug', park_reason='Choose behavior')
                store.add_inbox_event(category='needs_you', item='choice', summary='Choose behavior',
                    detail='Use **option A** or option B. <script>bad()</script>', push_notify=True)
                overview = render_moving_tab(build_status_payload(cfg, store))
                self.assertIn("href='/item/choice'>Read the decision", overview)
                detail = render_item_detail_page(build_item_detail_payload(cfg, store, 'choice'), csrf_token='tok')
                self.assertIn('<strong>option A</strong>', detail)
                self.assertNotIn('<script>bad()</script>', detail)
                self.assertNotIn('href="/feed">Read the decision', detail)
            finally:
                store.close()

    def test_fleet_decision_stays_on_overview(self):
        from factory import push
        event = dict(id=1, item='_fleet', summary='Factory has no running work')
        payload = dict(budget={}, recent_landings=[], overview_items={}, inbox=dict(
            queued_or_paused=[], moving=[], needs_you=[event]))
        self.assertEqual(push.needs_you_message(event)['url'], '/')
        page = render_moving_tab(payload)
        self.assertNotIn('/item/_fleet', page)
        self.assertIn("href='/'>Read the decision", page)

    def test_active_investigation_is_visible_but_pending_request_is_not_running(self):
        payload = dict(snapshot_at=200, budget={}, recent_landings=[], overview_items={}, inbox=dict(
            queued_or_paused=[], moving=[], idle_health=dict(state='investigating', summary='Diagnosis requested'),
            investigation=dict(item='stage2', title='Stage 2 blocker', started_at=100)))
        page = render_moving_tab(payload)
        self.assertIn('Investigating a blocker', page)
        self.assertIn("href='/item/stage2'", page)
        self.assertIn('Duty Officer is checking', page)
        self.assertNotIn('No workers are running', page)
        self.assertNotIn('Factory needs attention', page)
        payload['inbox']['investigation'] = None
        page = render_moving_tab(payload)
        self.assertIn('Diagnosis requested', page)
        self.assertNotIn('Duty Officer is checking', page)
