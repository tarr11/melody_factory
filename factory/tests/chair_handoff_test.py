"""A diagnosis cannot reverse or truncate the applicable adjudicated repair."""
from dataclasses import replace
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from factory.chair import current_repair_directives
from factory.config import FactoryConfig, PoolConfig
from factory.dispatcher import Dispatcher
from factory.spec import validate_acceptance_spec
from factory.state import FactoryStore
from factory.steward import run_steward_sweep
from factory.tests.chair_test import _spec_text


class ChairHandoffTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.cfg = FactoryConfig(state_db_path=self.root / 'state.db',
            worktrees_root=self.root / 'wts', runs_dir=self.root / 'runs',
            score_gaps_dir=self.root / 'gaps', repo_root=self.root,
            pools={'codex': PoolConfig('codex')},
            worker_commands={'codex': ('worker', '{brief_path}')})
        self.store = FactoryStore(self.cfg.state_db_path)
        self.store.upsert_item('eng', 'Engine', pipeline_stage='design',
                               task_class='architectural_design', on_milestone=True)
        self.store.attach_spec(validate_acceptance_spec(_spec_text(), approved_by='Doug'))
        self.row = self.store.get_item('eng')
        self.upheld = [{'finding': 'The contract must keep `Step` fences permanently.',
            'directive': ('Preserve all existing identity, scope and authority checks. ' * 12
                + 'Delete prior-retired-Step reclamation and suppression. '
                  'Charge 115 bytes per retained fence; refuse on capacity.')}]
        self.chair()
        self.review()

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def chair(self, **changes):
        args = dict(run_id='run-eng-1', item='eng', stage='design_review',
            spec_sha256=self.row.spec_sha256, chair_pool='claude', chair_model='chair',
            final_verdict='reject', rejection_reason='bug', upheld=self.upheld,
            out_of_bounds=[], escalate_question=None, escalate_recommendation=None,
            chair_summary='A terse summary omitting the remedy.', duration_sec=1, now=10)
        args.update(changes)
        return self.store.record_chair_ruling(**args)

    def review(self, **changes):
        args = dict(run_id='run-eng-1', item='eng', stage='design_review',
            reviewer_pool='claude', reviewer_model='reviewer',
            spec_sha256=self.row.spec_sha256, diff_sha256='d' * 64,
            verdict='reject', rejection_reason='bug', notes='Flattened review summary.',
            duration_sec=1, now=11)
        args.update(changes)
        return self.store.record_review(**args)

    def block(self, text):
        start = text.index('## Binding Repair Directives')
        raw = text[start:].split('```json\n', 1)[1].split('\n```', 1)[0]
        return json.loads(raw)

    def test_exact_ruling_survives_contradictory_steward_into_real_dispatch_brief(self):
        self.store.update_item_state('eng', status='paused_diagnosis', round_count=1)
        dispatcher = Dispatcher(self.cfg, self.store, read_proc_ticks=lambda _: None)
        seen = []
        def contradictory(_incident, prompt):
            seen.append(prompt)
            self.assertEqual(self.block(prompt)['upheld'], self.upheld)
            return json.dumps({'action': 'rerun', 'diagnosis': 'Drop `Step` fences.',
                'fix_scope': 'Define prior-fence deletion and atomic suppression explicitly.'})
        actions = run_steward_sweep(dispatcher, steward_fn=contradictory, now=20)
        self.assertEqual(len(actions), 1)
        self.assertEqual(len(seen), 1)
        self.assertEqual(self.store.get_item('eng').status, 'queued')
        with patch('factory.dispatcher.prepare_git_worktree'), \
             patch('factory.dispatcher.prune_disallowed_paths_in_worktree'), \
             patch('factory.dispatcher.launch_in_session') as launch:
            launch.return_value.pid = 987654
            dispatched = dispatcher.dispatch_one('eng', base_sha='a' * 40, quotas={}, now=30)
        brief = (self.cfg.effective_runs_dir / dispatched.run_id / 'brief.md').read_text()
        self.assertEqual(self.block(brief)['upheld'], self.upheld)
        self.assertIn('cannot replace, reverse or suppress', brief)
        self.assertNotIn('strictly outrank reviewer notes', brief)
        self.assertNotIn('Factory Sanity Filter', brief)
        self.assertNotIn('Flattened review summary.', brief)
        self.assertIn('Define prior-fence deletion', brief)  # advice remains visible, subordinate
        self.assertLess(brief.index('## Binding Repair Directives'), brief.index('## Prior Diagnosis'))

    def test_no_stale_stage_spec_or_superseded_ruling_is_revived(self):
        self.assertEqual(self.block(current_repair_directives(self.store, self.row))['upheld'], self.upheld)
        self.assertEqual(current_repair_directives(self.store, replace(self.row, pipeline_stage='build')), '')
        self.assertEqual(current_repair_directives(self.store, replace(self.row, spec_sha256='new')), '')
        # A later approval or rejection without a chair cannot revive the old ruling.
        self.review(run_id='run-eng-2', verdict='approve', rejection_reason='none', now=12)
        self.assertEqual(current_repair_directives(self.store, self.row), '')
        self.review(run_id='run-eng-3', now=13)
        self.assertEqual(current_repair_directives(self.store, self.row), '')
        self.review(now=20)
        for mismatch in ({'stage': 'diff_review'}, {'spec_sha256': 'stale'},
                         {'final_verdict': 'approve', 'rejection_reason': 'none'},
                         {'now': 21}):
            with self.subTest(mismatch=mismatch):
                self.chair(**mismatch)
                self.assertEqual(current_repair_directives(self.store, self.row), '')
        self.chair()
        self.assertTrue(current_repair_directives(self.store, self.row))

    def test_spec_less_item_preserves_chair_directives_through_dispatch(self):
        import hashlib
        identity = hashlib.sha256(b"eng").hexdigest()
        with self.store._conn:
            self.store._conn.execute("UPDATE work_items SET spec_sha256=NULL, requires_spec=0 WHERE item='eng'")
        self.row = self.store.get_item('eng')
        self.chair(spec_sha256=identity)
        self.review(spec_sha256=identity)
        self.test_exact_ruling_survives_contradictory_steward_into_real_dispatch_brief()
