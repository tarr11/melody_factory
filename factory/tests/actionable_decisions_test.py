"""Decision notifications describe current blockers, not unresolved historical records."""
from pathlib import Path
import tempfile
import unittest
from factory.state import FactoryStore
from factory.web import render_needs_you_card

class ActionableDecisionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = FactoryStore(Path(self.tmp.name)/'state.db')
        self.addCleanup(self.store.close)

    def event(self, item, question, **kwargs):
        return self.store.add_inbox_event(category='needs_you',item=item,summary=question,
            detail=kwargs.pop('detail',''),push_notify=True,**kwargs)

    def test_deferred_finished_running_and_fleet_alerts_are_not_decisions(self):
        for item, status in [('future','parked'),('done','landed'),('reviewed','ready_to_land'),('busy','running')]:
            self.store.upsert_item(item,item,requires_spec=False)
            self.store.update_item_state(item,status=status,park_reason='Old question')
            self.event(item,'Old question')
        self.event('_fleet','Internal factory bug')
        self.assertEqual(self.store.list_open_needs_you(),[])
        self.assertEqual(self.store.export_mobile_snapshot()['needs_you'],[])
        self.assertIn('No decisions are blocking active work',render_needs_you_card(self.store))
        self.assertEqual(len(self.store.list_inbox_events(unresolved_only=True)),5)

    def test_question_must_still_be_the_blocker(self):
        self.store.upsert_item('task','Task',requires_spec=False)
        old=self.event('task','Old question')
        current=self.event('task','Current question')
        self.store.update_item_state('task',status='parked_for_doug',park_reason='Current question')
        self.assertEqual([e['id'] for e in self.store.list_open_needs_you()],[current])
        self.store.update_item_state('task',status='ready_to_land')
        self.assertEqual(self.store.list_open_needs_you(),[])
        self.assertIn(old,[e['id'] for e in self.store.list_inbox_events(unresolved_only=True)])

    def test_spec_question_waits_for_prerequisites_and_matches_current_spec(self):
        self.store.upsert_item('dependency','Dependency',requires_spec=False)
        self.store.upsert_item('task','Task',requires_spec=True)
        self.store.set_item_edges('task',depends_on=['dependency'])
        with self.store._conn:
            self.store._conn.execute("UPDATE work_items SET spec_text='current spec' WHERE item='task'")
        self.event('task','Approve Acceptance Spec for task',detail='obsolete spec')
        current=self.event('task','Approve Acceptance Spec for task',detail='current spec')
        self.assertEqual(self.store.list_open_needs_you(),[])
        self.store.update_item_state('dependency',status='landed')
        self.assertEqual([e['id'] for e in self.store.list_open_needs_you()],[current])
        with self.store._conn:
            self.store._conn.execute("UPDATE work_items SET spec_approved_by='Doug' WHERE item='task'")
        self.assertEqual(self.store.list_open_needs_you(),[])

    def test_superseded_proxy_question_is_not_revived_by_same_words(self):
        self.store.upsert_item('task','Task',requires_spec=False)
        self.store.update_item_state('task',status='parked_for_doug',park_reason='Choose scope')
        ids=[]
        for _ in range(2):
            decision=self.store.record_proxy_decision(item='task',run_id=None,source_role='factory_steward',
                question='Scope?',decision_made='Choose scope',why='reserved',undo_how='none',
                status='parked_for_doug',reserved_reason='product_scope_change')
            ids.append(self.event('task','Choose scope',proxy_decision_id=decision))
        self.assertEqual([e['id'] for e in self.store.list_open_needs_you()],[ids[-1]])

    def test_limit_is_applied_after_discarding_old_alerts(self):
        for index in range(5):
            self.event('_fleet',f'Old alert {index}')
        self.store.upsert_item('task','Task',requires_spec=False)
        self.store.update_item_state('task',status='parked_for_doug',park_reason='Choose scope')
        current=self.event('task','Choose scope')
        self.assertEqual([e['id'] for e in self.store.list_open_needs_you(limit=1)],[current])

    def test_legacy_design_handoff_notice_still_surfaces_actual_spec_blocker(self):
        self.store.upsert_item('task','Task',requires_spec=True)
        with self.store._conn:
            self.store._conn.execute("UPDATE work_items SET spec_text='pending spec',design_text='reviewed design',design_approved_by='reviewers' WHERE item='task'")
        current=self.event('task','Approve Design for task',detail='reviewed design')
        self.assertEqual([e['id'] for e in self.store.list_open_needs_you()],[current])

    def test_actual_milestone_park_remains_visible_but_obsolete_reason_does_not(self):
        self.store.upsert_item('task','Task',requires_spec=False,on_milestone=True)
        self.store.update_item_state('task',status='parked',park_reason='Attempt limit reached')
        current=self.event('task','Milestone/blocker item parked: task',detail='Reason: Attempt limit reached\nRecorded intervention')
        self.assertEqual([e['id'] for e in self.store.list_open_needs_you()],[current])
        self.store.update_item_state('task',status='parked',park_reason='Deferred until later')
        self.assertEqual(self.store.list_open_needs_you(),[])
