"""#537/#549: only complete independent coverage authorizes the exact landing patch."""
from dataclasses import replace
import json
from pathlib import Path
import re
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from factory.config import FactoryConfig
from factory.reviewer import review_completed_run
from factory.state import FactoryStore
from factory.tests.chair_test import _init_repo


class ReviewCoverageTests(unittest.TestCase):
    def test_omitted_deleted_body_requires_every_bound_part(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, _, _ = _init_repo(root)
            def git(*args):
                return subprocess.check_output(['git', '-C', str(repo), *args], text=True)

            dead = repo / 'removed.py'
            dead.write_text(''.join(f'value_{i} = {i}\n' for i in range(200)))
            git('add', '.')
            git('commit', '-m', 'base')
            base = git('rev-parse', 'HEAD').strip()
            dead.unlink()
            git('commit', '-am', 'remove')
            head = git('rev-parse', 'HEAD').strip()
            raw = git('diff', '--no-renames', base, head)
            cfg = FactoryConfig.default_for_root(root / 'state', repo_root=repo)
            store = FactoryStore(cfg.state_db_path)
            self.addCleanup(store.close)
            store.upsert_item('s1', 'S1', requires_spec=False)
            item = replace(store.get_item('s1'), head_sha=head)
            with patch('factory.reviewer.MAX_REVIEW_DIFF_CHARS', 800):
                for mode in ('spot-check', 'missing', 'stale', 'finding', 'complete'):
                    store.record_run_start(run_id=mode, item='s1', worktree_slug='repo', stage='build',
                        round_number=1, arm_key='standard:astra:high:codex', pid=10, pgid=10, base_sha=base)
                    bodies = []
                    previous = None
                    def review(prompt, _, body):
                        nonlocal previous
                        match = re.search(r'^"reviewed_part": "(\w+)"', prompt, re.M)
                        if not match:
                            self.assertIn('whole file deleted', prompt)
                            return '{"verdict":"approve","notes":"spot-checked omitted files"}'
                        bodies.append(body)
                        self.assertIn(body.rstrip('\n'), prompt)
                        token = match[1]
                        if mode == 'missing':
                            return '{"verdict":"approve","notes":"spot-checked the rest"}'
                        if mode == 'spot-check':
                            return json.dumps(dict(verdict='approve', notes='Only spot-checked', reviewed_part=token))
                        if mode == 'finding' and '-value_199 = 199' in body:
                            return json.dumps(dict(verdict='reject', notes='Required tail was deleted'))
                        if mode == 'stale' and previous:
                            token = previous
                        previous = token
                        return json.dumps(dict(verdict='approve', notes='checked all lines', reviewed_part=token))
                    outcome = review_completed_run(config=cfg, store=store, run_id=mode, item=item,
                        base_sha=base, head_sha=head, worktree_path=repo, worker_pool='codex', reviewer_fn=review)
                    self.assertEqual(outcome.approved, mode == 'complete')
                    store.finish_run_record(mode, status='succeeded', exit_code=0, head_sha=head)
                    receipt = store.landing_review(item)
                    if mode == 'complete':
                        self.assertEqual(''.join(bodies), raw)
                        self.assertGreater(len(bodies), 1)
                        self.assertTrue(all(len(b) <= 800 for b in bodies))
                        self.assertEqual((receipt['review_base_sha'], receipt['review_head_sha']), (base, head))
                        self.assertIsNone(store.landing_review(replace(item, head_sha=base)))
                        store._conn.execute('UPDATE runs SET base_sha=? WHERE run_id=?', (head, mode))
                        self.assertIsNone(store.landing_review(item))
                    else:
                        self.assertIsNone(receipt)
                        if mode == 'finding':
                            self.assertIn('Required tail', outcome.notes)

    def test_truncation_inside_one_added_line_after_chair_approval(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, _, base = _init_repo(root)
            (repo / 'long.txt').write_text('x' * 2000 + '  FINAL\n')
            subprocess.run(['git', '-C', str(repo), 'add', '.'], check=True)
            subprocess.run(['git', '-C', str(repo), 'commit', '-qm', 'long line'], check=True)
            head = subprocess.check_output(['git', '-C', str(repo), 'rev-parse', 'HEAD'], text=True).strip()
            cfg = FactoryConfig.default_for_root(root / 'state', repo_root=repo)
            store = FactoryStore(cfg.state_db_path)
            self.addCleanup(store.close)
            store.upsert_item('s1', 'S1', requires_spec=False)
            parts = []

            def reviewer(prompt, _, body):
                match = re.search(r'^"reviewed_part": "(\w+)"', prompt, re.M)
                if not match:
                    self.assertIn('diff truncated', prompt)
                    return '{"verdict":"reject","rejection_reason":"bug","notes":"overview issue"}'
                parts.append(body)
                if 'FINAL' in body:
                    return '{"verdict":"approve","notes":"only sampled"}'
                return json.dumps(dict(verdict='approve', reviewed_part=match[1], notes='checked'))

            def chair(*_):
                return json.dumps(dict(upheld=[], out_of_bounds=[dict(topic='issue', finding='overview issue',
                    why_out_of_bounds='separate work')], summary='approve overview'))

            with patch('factory.reviewer.MAX_REVIEW_DIFF_CHARS', 800):
                outcome = review_completed_run(config=cfg, store=store, run_id='run', item=store.get_item('s1'),
                    base_sha=base, head_sha=head, worktree_path=repo, worker_pool='codex',
                    reviewer_fn=reviewer, chair_fn=chair)
            self.assertFalse(outcome.approved)
            self.assertGreater(len(parts), 2)
            self.assertIn('  FINAL', parts[-1])
            self.assertEqual(''.join(parts), subprocess.check_output(
                ['git', '-C', str(repo), 'diff', '--no-renames', base, head], text=True))

    def test_exact_r100_rename_does_not_trigger_raw_chunk_review(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, _, _ = _init_repo(root)
            def git(*args):
                return subprocess.check_output(['git', '-C', str(repo), *args], text=True)

            moved = repo / 'src_old.py'
            moved.write_text(''.join(f'line_{i} = {i}\n' for i in range(150)))
            (repo / 'wire.py').write_text('x = 1\n')
            git('add', '.')
            git('commit', '-m', 'base')
            base = git('rev-parse', 'HEAD').strip()

            git('mv', 'src_old.py', 'src_new.py')
            (repo / 'wire.py').write_text('x = 2\n')
            git('commit', '-am', 'move verbatim and edit wire')
            head = git('rev-parse', 'HEAD').strip()

            cfg = FactoryConfig.default_for_root(root / 'state', repo_root=repo)
            store = FactoryStore(cfg.state_db_path)
            self.addCleanup(store.close)
            store.upsert_item('r100', 'R100 move', requires_spec=False)
            store.record_run_start(
                run_id='r100-run', item='r100', worktree_slug='repo', stage='build',
                round_number=1, arm_key='standard:astra:high:codex', pid=10, pgid=10, base_sha=base,
            )
            item = replace(store.get_item('r100'), head_sha=head)
            calls = []

            def review(prompt, _, _body):
                calls.append(prompt)
                return json.dumps(dict(verdict='approve', notes='Verified R100 move and wire edit.'))

            with patch('factory.reviewer.MAX_REVIEW_DIFF_CHARS', 1500):
                outcome = review_completed_run(
                    config=cfg, store=store, run_id='r100-run', item=item,
                    base_sha=base, head_sha=head, worktree_path=repo, worker_pool='codex', reviewer_fn=review,
                )

            self.assertTrue(outcome.approved, outcome.notes)
            self.assertEqual(len(calls), 1)
            self.assertIn('R100', calls[0])
            self.assertIn('+x = 2', calls[0])
            store.finish_run_record('r100-run', status='succeeded', exit_code=0, head_sha=head)
            receipt = store.landing_review(item)
            self.assertIsNotNone(receipt)
            self.assertEqual((receipt['review_base_sha'], receipt['review_head_sha']), (base, head))
