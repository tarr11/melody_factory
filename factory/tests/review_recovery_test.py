"""Review infrastructure failures retain completed candidates without new workers."""
from contextlib import nullcontext
import json
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

from factory.bandit import PoolQuotaSnapshot
from factory.config import FactoryConfig, PoolConfig
from factory.dispatcher import Dispatcher
from factory.reviewer import _invoke_one_cli_reviewer
from factory.spec import validate_acceptance_spec
from factory.state import FactoryStore
from factory.tests.chair_test import _init_repo, _spec_text
from factory.tests.review_coverage_test import attest_patch
from factory.usage import UsageMetrics
from factory.worker import poll_and_advance_runs


class ReviewRecoveryTests(unittest.TestCase):
    def test_partial_review_retains_candidate_and_drift_fails_closed(self):
        for drift in (False, True, "dirty", "sibling_ready", "stage_advanced", "owner_pause", "winner_during_review"):
            with self.subTest(drift=drift), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                repo, base, head = _init_repo(root)
                cfg = FactoryConfig(state_db_path=root/'state.sqlite3', repo_root=repo,
                    worktrees_root=root, score_gaps_dir=root/'gaps', runs_dir=root/'runs',
                    pools={'codex': PoolConfig('codex'), 'claude': PoolConfig('claude')},
                    reviewer_commands={'codex': ('codex',), 'claude': ('claude',)})
                store = FactoryStore(cfg.state_db_path)
                try:
                    store.upsert_item('eng', 'Engine', pipeline_stage='design')
                    store.attach_spec(validate_acceptance_spec(_spec_text(), approved_by='Doug'))
                    store.set_item_hold_landing('eng', True)
                    started = time.time() - 2
                    store.record_run_start(run_id='run-eng', item='eng', worktree_slug='repo',
                        round_number=1, arm_key='architectural_design:astra:high:codex',
                        pid=999999, pgid=999999, proc_start_ticks=1, stage='design',
                        pool='codex', base_sha=base, quota_before_pct=90, now=started)
                    store.acquire_worktree_lock(worktree_slug='repo', item='eng', run_id='run-eng',
                        pid=999999, pgid=999999, proc_start_ticks=1)
                    run_dir = cfg.effective_runs_dir/'run-eng'
                    run_dir.mkdir(parents=True)
                    (run_dir/'exit.json').write_text(json.dumps({'exit_code': 0, 'ended_at': started + 1}))
                    disp = Dispatcher(cfg, store, read_proc_ticks=lambda _: None)
                    dual = [('claude', 'opus', 'opus', 'high', ('claude',)),
                            ('codex', 'terra', 'terra', 'high', ('codex',))]
                    def invoke(*, selected, prompt_path, **_):
                        if selected[0] == 'codex':
                            raise subprocess.TimeoutExpired('reviewer', 900)
                        return selected[0], selected[1], selected[3], json.dumps(attest_patch(prompt_path.read_text(),
                            {'verdict': 'approve', 'rejection_reason': 'none', 'notes': 'checked'}))
                    with patch('factory.reviewer.select_dual_red_team_reviewers', return_value=dual), \
                            patch('factory.reviewer._invoke_one_cli_reviewer', side_effect=invoke), \
                            patch('factory.worker.unwrap_cli_output_and_usage', return_value=('', UsageMetrics(10, 20, 30, 40, 0.5))):
                        outcome = poll_and_advance_runs(disp, quotas={'codex': PoolQuotaSnapshot('codex', 80, 4)})
                    self.assertEqual(outcome[0]['state'], 'reviewing')
                    self.assertEqual(store.get_run('run-eng')['head_sha'], head)
                    self.assertEqual(store.get_run('run-eng')['status'], 'running')
                    self.assertEqual(store.get_item('eng').round_count, 1)
                    self.assertTrue(store.get_item('eng').hold_landing)
                    self.assertIsNone(store.get_item('eng').review_verdict)
                    reviews = store._conn.execute('SELECT * FROM reviews').fetchall()
                    self.assertEqual(len(reviews), 1)
                    self.assertEqual(reviews[0]['reviewer_pool'], 'claude')
                    self.assertEqual(store._conn.execute('SELECT COUNT(*) FROM worktree_locks').fetchone()[0], 1)
                    if drift is True:
                        (repo/'unrelated.txt').write_text('unexpected mutation\n')
                        subprocess.run(['git', '-C', str(repo), 'add', '.'], check=True)
                        subprocess.run(['git', '-C', str(repo), 'commit', '-m', 'unexpected mutation'], check=True, capture_output=True)
                    if drift == 'dirty':
                        (repo/'unexpected.txt').write_text('uncommitted reviewer mutation\n')
                    if drift == "sibling_ready":
                        store.update_item_state('eng', status='ready_to_land', head_sha='b' * 40)
                    if drift == "stage_advanced":
                        store.attach_design('eng', '# Other winning design', approved_by='reviewer', reset_for_build=True)
                    if drift == "owner_pause":
                        store.update_item_state('eng', status='paused_diagnosis', diagnosis_note='Owner pause')
                    def winner_during_review(**_):
                        store.update_item_state('eng', status='ready_to_land', head_sha='b' * 40)
                        raise subprocess.TimeoutExpired('reviewer', 900)
                    late_winner = (patch('factory.worker.review_completed_run', side_effect=winner_during_review)
                        if drift == 'winner_during_review' else nullcontext())
                    def approve(*, selected, prompt_path, **_):
                        return selected[0], selected[1], selected[3], json.dumps(attest_patch(prompt_path.read_text(),
                            {'verdict': 'approve', 'rejection_reason': 'none', 'notes': 'checked'}))
                    with patch('factory.reviewer.select_dual_red_team_reviewers', return_value=dual), \
                            patch('factory.reviewer._invoke_one_cli_reviewer', side_effect=approve) as reviewer, \
                            patch('factory.worker.unwrap_cli_output_and_usage', side_effect=AssertionError('worker usage reparsed')), late_winner:
                        poll_and_advance_runs(disp, quotas={'codex': PoolQuotaSnapshot('codex', 50, 4)})
                    self.assertEqual(reviewer.call_count, 0 if drift else 2)
                    expected = ('queued' if drift == 'stage_advanced' else
                        'paused_diagnosis' if drift in (True, 'dirty', 'owner_pause') else 'ready_to_land')
                    self.assertEqual(store.get_item('eng').status, expected)
                    if drift in ('sibling_ready', 'winner_during_review'):
                        self.assertEqual(store.get_item('eng').head_sha, 'b' * 40)
                        self.assertEqual(store.get_run('run-eng')['status'], 'stopped')
                    self.assertEqual(store.get_run('run-eng')['head_sha'], head)
                    self.assertEqual(store.get_run('run-eng')['quota_delta_pct'], 10)
                    self.assertEqual(store.get_run('run-eng')['input_tokens'], 10)
                    self.assertEqual(store.get_run('run-eng')['cached_tokens'], 20)
                    self.assertEqual(store.get_run('run-eng')['cache_write_tokens'], 30)
                    self.assertEqual(store.get_run('run-eng')['output_tokens'], 40)
                    self.assertEqual(store.get_run('run-eng')['est_cost_usd'], 0.5)
                    self.assertTrue(store.get_item('eng').hold_landing)
                    self.assertEqual(len([p for p in store.list_phase_spans(run_id='run-eng')
                        if p['phase'] == 'worker_exec']), 1)
                finally:
                    store.close()

    def test_retry_cannot_consume_a_previous_attempt_result(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root/'review_result_codex.txt').write_text('{"verdict":"approve"}')
            prompt = root/'review_prompt.md'
            prompt.write_text('Review this candidate')
            failed = subprocess.CompletedProcess(['reviewer'], 1, stdout=b'', stderr=b'failed')
            with patch('factory.reviewer.subprocess.run', return_value=failed):
                with self.assertRaisesRegex(RuntimeError, 'failed rc=1'):
                    _invoke_one_cli_reviewer(selected=('codex', 'terra', 'terra', 'high', ('reviewer',)),
                        run_dir=root, prompt_path=prompt, worktree_path=root, git_common=str(root),
                        run_id='run', item_id='eng')
