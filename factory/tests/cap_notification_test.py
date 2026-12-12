import tempfile
from pathlib import Path
import unittest
from unittest.mock import patch
from factory.state import FactoryStore

class CapNotificationTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.store=FactoryStore(Path(self.tmp.name)/'state.db');self.addCleanup(self.store.close)
        self.store.upsert_item('design','Requested design',requires_spec=False,max_rounds=4)
        self.store.upsert_item('other','Other active work',requires_spec=False)
        self.store.update_item_state('other',status='running')

    def stop(self):
        self.store.update_item_state('design',status='parked',round_count=4,park_reason='reached 4-round cap (review_reject:bug)')

    def test_non_milestone_stop_notifies_even_when_other_work_runs(self):
        self.stop()
        events=self.store.list_open_needs_you()
        self.assertEqual(len(events),1)
        self.assertEqual(events[0]['item'],'design')
        self.assertTrue(events[0]['push_notify'])
        self.assertIn('approval is needed to continue',events[0]['summary'])
        self.store.notify_round_cap('design');self.stop()
        self.assertEqual(len(self.store.list_open_needs_you()),1)

    def test_notification_and_stop_are_one_transaction(self):
        with patch.object(self.store,'_add_inbox_event_tx',side_effect=RuntimeError('write failed')):
            with self.assertRaises(RuntimeError):self.stop()
        self.assertEqual(self.store.get_item('design').status,'queued')
        self.assertEqual(self.store.list_inbox_events(),[])

    def test_resume_or_material_change_hides_old_notice(self):
        self.stop()
        self.store.lift_cap_once('design',extra_rounds=1)
        self.assertEqual(self.store.list_open_needs_you(),[])
        self.store.update_item_state('design',status='parked',round_count=5,park_reason='reached 5-round cap (review_reject:bug)')
        events=self.store.list_open_needs_you()
        self.assertEqual(len(events),1)
        self.assertIn('after 5 attempts',events[0]['summary'])
        with self.store._conn:self.store._conn.execute("UPDATE work_items SET spec_sha256='new' WHERE item='design'")
        self.assertEqual(self.store.list_open_needs_you(),[])

    def test_deliberate_deferred_work_does_not_alert(self):
        self.store.update_item_state('design',status='parked',park_reason='Deferred project')
        self.assertIsNone(self.store.notify_round_cap('design'))
        self.assertEqual(self.store.list_open_needs_you(),[])

    def test_existing_park_can_be_notified_without_altering_work(self):
        with self.store._conn:
            self.store._conn.execute("UPDATE work_items SET status='parked',round_count=4,park_reason='reached 4-round cap (review_reject:bug)' WHERE item='design'")
        before=self.store.get_item('design')
        self.assertIsNotNone(self.store.notify_round_cap('design'))
        self.assertEqual(self.store.get_item('design'),before)
        self.assertEqual(len(self.store.list_open_needs_you()),1)
