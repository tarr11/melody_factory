"""Review Chair receives the same complete revision and diff context as cold review."""
from dataclasses import replace
import json
from pathlib import Path
import tempfile
import unittest

from factory.chair import build_chair_prompt
from factory.config import FactoryConfig
from factory.reviewer import build_cold_review_prompt, review_completed_run
from factory.spec import validate_acceptance_spec
from factory.state import FactoryStore
from factory.tests.chair_test import _init_repo, _spec_text


class ReviewDiffContextTests(unittest.TestCase):
    def test_full_manifest_tail_and_explicit_partial_sections_for_both_roles(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = FactoryStore(Path(tmp)/'state.sqlite3')
            try:
                store.upsert_item('contract', 'Contract', requires_spec=False)
                item = replace(store.get_item('contract'), design_text='Accepted design\n' + 'x' * 25_000 + '\nREQUIRED_DESIGN_TAIL')
                paths = tuple(f'src/file{i}.rs' for i in range(35))
                for size in (50_000, 410_000):
                    diff = f'diff --git a/{paths[0]} b/{paths[0]}\n@@ -1 +1 @@\n+' + 'x' * size + '\n'
                    for path in paths[1:]:
                        diff += f'diff --git a/{path} b/{path}\n@@ -1 +1 @@\n+FINAL_TAIL\n'
                    for stage in ('design_review', 'diff_review'):
                        common = dict(item=item, review_stage=stage, claude_md_text='',
                            diff_stat='35 files changed', unified_diff=diff, worktree_path=Path('/repo with spaces'),
                            changed_paths=paths, base_sha='a' * 40, head_sha='b' * 40)
                        prompts = [build_cold_review_prompt(**common), build_chair_prompt(**common,
                            memory_index_text='', settled_out_of_bounds=[], reviewer_rejections=[])]
                        for prompt in prompts:
                            with self.subTest(size=size, stage=stage, chair='Review Chair' in prompt):
                                for path in paths:
                                    self.assertIn(f'- {path}\n', prompt)
                                if stage == 'diff_review':
                                    self.assertIn('REQUIRED_DESIGN_TAIL', prompt)
                                self.assertIn('Review base: ' + 'a' * 40, prompt)
                                self.assertIn('Review candidate: ' + 'b' * 40, prompt)
                                if size < 400_000:
                                    self.assertIn('+FINAL_TAIL', prompt)
                                    self.assertNotIn('[diff truncated', prompt)
                                else:
                                    self.assertNotIn('+FINAL_TAIL', prompt)
                                    self.assertIn('[diff truncated at 400000 chars]', prompt)
                                    self.assertIn('- partial: src/file0.rs', prompt)
                                    for path in paths[1:]:
                                        self.assertIn(f'- omitted: {path}', prompt)
                                    self.assertIn("git -C '/repo with spaces' diff --no-renames", prompt)
                                    self.assertIn('Do not approve with unread changes', prompt)
            finally:
                store.close()

    def test_review_owner_passes_exact_revisions_and_paths_to_chair(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, base, head = _init_repo(root)
            cfg = FactoryConfig(state_db_path=root/'state.sqlite3', repo_root=repo,
                worktrees_root=root/'wts', score_gaps_dir=root/'gaps')
            store = FactoryStore(cfg.state_db_path)
            try:
                store.upsert_item('eng', 'Engine', pipeline_stage='design')
                store.attach_spec(validate_acceptance_spec(_spec_text(), approved_by='Doug'))
                def chair(prompt, _):
                    self.assertIn('Review base: ' + base, prompt)
                    self.assertIn('Review candidate: ' + head, prompt)
                    self.assertIn('- docs/designs/eng.md\n', prompt)
                    return json.dumps({'upheld': [{'finding': 'Missing contract', 'directive': 'Complete it'}],
                        'out_of_bounds': [], 'escalate': None, 'rejection_reason': 'bug', 'summary': 'Contract incomplete'})
                result = review_completed_run(config=cfg, store=store, run_id='run', item=store.get_item('eng'),
                    base_sha=base, head_sha=head, worktree_path=repo, worker_pool='codex',
                    review_stage='design_review', reviewer_fn=lambda *_: json.dumps(
                        {'verdict': 'reject', 'rejection_reason': 'bug', 'notes': 'Missing contract'}), chair_fn=chair)
                self.assertFalse(result.approved)
            finally:
                store.close()
