"""Explain model results without inventing confidence or historical choices."""
from contextlib import closing
from pathlib import Path
import tempfile
import unittest

from factory.config import FactoryConfig
from factory.dispatcher import Dispatcher
from factory.state import FactoryStore
from factory.web_bandit import build_bandit_payload, learning_notes, render_bandit_story


class BanditUiTests(unittest.TestCase):
    def test_findings_require_varied_evidence_and_measured_cost(self):
        def row(model, successes, total, tasks, cost):
            return dict(melody_class='compiler_k3_core', model=model, effort='high',
                        passes=successes, evaluated=total, distinct_tasks=tasks, avg_cost_usd=cost)
        a = row('astra', 3, 11, 7, 1.5)
        b = row('fable', 2, 8, 6, 10.0)
        note = learning_notes([a, b])[0]
        self.assertIn('costs less in this sample', note['title'])
        self.assertIn('3/11 successful', note['body'])
        self.assertIn('do not establish equal quality', note['caveat'])
        # Many attempts on just one task cannot create a comparison finding.
        a['distinct_tasks'] = b['distinct_tasks'] = 1
        self.assertNotIn('costs less', learning_notes([a, b])[0]['title'])
        self.assertIn('Too little evidence', learning_notes([a, b])[0]['caveat'])
        a['distinct_tasks'] = b['distinct_tasks'] = 5
        a['avg_cost_usd'] = None
        self.assertNotIn('costs less', learning_notes([a, b])[0]['title'])
        self.assertEqual(learning_notes([row('sol', 0, 0, 1, .2)]), [])

    def test_route_reason_persists_and_old_attempts_stay_unknown(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = FactoryConfig.default_for_root(Path(tmp))
            with closing(FactoryStore(cfg.state_db_path)) as store:
                store.upsert_item('old', '<script>alert(1)</script>', requires_spec=False)
                store.record_run_start(run_id='old-run', item='old', worktree_slug='old', round_number=2,
                    arm_key='compiler_k3_core:astra:high:codex', pid=1, pgid=1, model='astra', pool='codex', now=1)
                store.upsert_item('new', 'Compiler repair', requires_spec=False)
                disp = Dispatcher(cfg, store)
                run = disp.dispatch_one('new', base_sha='a' * 40, quotas={}, launcher=lambda *_: (999, 999))
                self.assertEqual(store.get_run(run.run_id)['routing_mode'], run.routing.mode)
            with closing(FactoryStore(cfg.state_db_path)) as store:
                data = build_bandit_payload(cfg, store)
                self.assertEqual(data['recent'][0]['mode'], run.routing.mode)
                page = render_bandit_story(data)
                self.assertIn('Reason not recorded for this older attempt', page)
                self.assertIn('Middle work selected Neon', page)
                self.assertIn('Still waiting for a result', page)
                self.assertNotIn('<script>alert', page)
                self.assertIn('&lt;script&gt;', page)
                self.assertLess(page.index('What we’ve learned'), page.index('How models are chosen'))
                self.assertLess(page.index('How models are chosen'), page.index('Recent model choices'))
                # In-flight work counts as exposure, not as an evaluated result.
                self.assertTrue(any(r['distinct_tasks'] > 0 for r in data['coverage']))
                self.assertEqual(data['evidence'], [])

    def test_empty_and_interrupted_results_are_not_reported_as_failures(self):
        page = render_bandit_story({})
        self.assertIn('No evaluated results yet', page)
        self.assertIn('No worker attempts recorded yet', page)
        page = render_bandit_story({'recent': [dict(run_id='r', title='Task', model='sol', effort='high',
            round=2, status='failed', mode='explore', exit_code=42)]})
        self.assertIn('Exploration', page)
        self.assertIn('Missing Score capability — not scored', page)
        self.assertNotIn('Attempt failed', page)
