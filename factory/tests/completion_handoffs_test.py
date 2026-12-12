import tempfile
import unittest
from pathlib import Path
from factory.state import FactoryStore
from factory.spec import validate_acceptance_spec
from factory.completion_handoffs import register_design, reconcile, continue_with, close_design_only


class CompletionHandoffTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / 'factory.sqlite3'
        self.store = FactoryStore(self.path)
        self.store.upsert_item('design', 'A design', task_class='architectural_design', pipeline_stage='design')
        self.spec('design')
        self.store.attach_design('design', '# Reviewed design', approved_by='independent-review', reset_for_build=True)
        self.store.update_item_state('design', status='landed', head_sha='a'*40, now=100)
    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()
    def spec(self, item):
        self.store.attach_spec(validate_acceptance_spec(f'item: {item}\nallowed_languages: docs\nOutcome: Reviewed next step\nNon-goals: Construction\nSketch: docs/design.md\nAcceptance: independently reviewed proposal', approved_by='Doug'))
    def link(self):
        row = self.store.get_item('design')
        continue_with(self.store, 'design', 'plan', spec_sha=row.spec_sha256,
                      head_sha=row.head_sha, next_spec_sha=self.store.get_item('plan').spec_sha256, evidence='Doug: continue with implementation planning')
    def test_reclassified_design_question_survives_restart_without_duplicates(self):
        register_design(self.store, 'design')
        self.assertEqual(len(self.store.list_open_needs_you()), 1)
        self.store.close(); self.store = FactoryStore(self.path)
        reconcile(self.store)
        self.assertEqual(len(self.store.list_open_needs_you()), 1)
        self.assertEqual(self.store._conn.execute('SELECT count(*) FROM completion_handoffs').fetchone()[0],1)
    def test_only_explicit_authorized_successor_discharges_and_cancellation_reopens(self):
        register_design(self.store, 'design')
        self.store.upsert_item('plan','Implementation plan')
        self.spec('plan'); self.store.set_item_edges('plan', depends_on=['design'])
        reconcile(self.store)
        self.assertEqual(len(self.store.list_open_needs_you()),1)
        self.link()
        self.assertEqual(self.store.list_open_needs_you(),[])
        self.store.update_item_state('plan',status='cancelled')
        reconcile(self.store)
        self.assertEqual(len(self.store.list_open_needs_you()),1)
    def test_successor_spec_drift_reopens_and_completion_requires_current_evidence(self):
        register_design(self.store, 'design')
        self.store.upsert_item('plan','Implementation plan');self.spec('plan')
        self.store.set_item_edges('plan',depends_on=['design']);self.link()
        self.store._conn.execute("UPDATE work_items SET spec_sha256='changed' WHERE item='plan'");self.store._conn.commit()
        reconcile(self.store)
        self.assertEqual(len(self.store.list_open_needs_you()),1)
        row=self.store.get_item('design')
        with self.assertRaises(ValueError):
            close_design_only(self.store,'design',spec_sha=row.spec_sha256,head_sha='stale',evidence='done')
        with self.assertRaises(ValueError):
            close_design_only(self.store,'design',spec_sha=row.spec_sha256,head_sha=row.head_sha,evidence='')
        close_design_only(self.store,'design',spec_sha=row.spec_sha256,head_sha=row.head_sha,evidence='Doug explicitly requested design-only deliverable')
        reconcile(self.store);self.assertEqual(self.store.list_open_needs_you(),[])
    def test_restart_recovers_landing_before_registration(self):
        self.store.set_flag('completion_handoff_cutover','90')
        reconcile(self.store,now=110)
        self.assertEqual(len(self.store.list_open_needs_you()),1)

    def test_resolved_without_disposition_reopens_exact_question(self):
        register_design(self.store,'design')
        event=self.store.list_open_needs_you()[0]
        self.store.resolve_inbox_event(event['id'],'dismissed without disposition')
        reconcile(self.store)
        self.assertEqual(len(self.store.list_open_needs_you()),1)
        self.assertNotEqual(self.store.list_open_needs_you()[0]['id'],event['id'])
    def test_stale_successor_authorization_refused(self):
        register_design(self.store,'design')
        self.store.upsert_item('plan','Implementation plan');self.spec('plan')
        self.store.set_item_edges('plan',depends_on=['design'])
        row=self.store.get_item('design')
        with self.assertRaises(ValueError):
            continue_with(self.store,'design','plan',spec_sha=row.spec_sha256,head_sha=row.head_sha,
                          next_spec_sha='stale',evidence='old approval')
        self.assertEqual(len(self.store.list_open_needs_you()),1)
