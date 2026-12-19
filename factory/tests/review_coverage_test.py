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
from factory.dispatcher import Dispatcher
from factory.reviewer import _review_parts, parse_reviewer_json, review_completed_run
from factory.split_review import _part_files, _part_receipt, _patch_parts, validate_split_approval
from factory.state import FactoryStore
from factory.tests.chair_test import _init_repo
from factory.worker import poll_and_advance_runs

# The receipt is a key of the required verdict schema, not trailing prose.
RECEIPT_RE = re.compile(r'exact schema:\n\{.*"reviewed_part": "([0-9a-f]{64})"\}')
# The whole-patch token follows the diff; a part prompt never carries one.
PATCH_RE = re.compile(r"--- END GIT DIFF ---\nCoverage token for this exact pinned patch: ([0-9a-f]{64})\n")
OMIT = object()


def attest_patch(prompt, reply):
    """What a CLI reviewer that read the whole patch returns when its prompt asks for coverage."""
    match = PATCH_RE.search(prompt)
    return {**reply, "reviewed_patch": match[1]} if match else reply


def _long_candidate(root):
    repo, _, base = _init_repo(root)
    (repo / 'long.txt').write_text(''.join(f'line {i}\n' for i in range(300)))
    subprocess.run(['git', '-C', str(repo), 'add', '.'], check=True)
    subprocess.run(['git', '-C', str(repo), 'commit', '-qm', 'long file'], check=True)
    head = subprocess.check_output(['git', '-C', str(repo), 'rev-parse', 'HEAD'], text=True).strip()
    raw = subprocess.check_output(['git', '-C', str(repo), 'diff', '--no-renames', base, head], text=True)
    return repo, base, head, raw


def _part_reviewer(calls, attest):
    """Approve everything; `attest(receipt, attempt)` picks part 2's receipt field."""
    def review(prompt, _, body):
        match = RECEIPT_RE.search(prompt)
        reply = dict(verdict='approve', rejection_reason='none', notes='checked')
        if not match:
            return json.dumps(reply)
        calls.append((match[1], body))
        receipts = list(dict.fromkeys(r for r, _ in calls))
        value = match[1]
        if len(receipts) > 1 and match[1] == receipts[1]:
            value = attest(match[1], sum(r == match[1] for r, _ in calls))
        if value is not OMIT:
            reply['reviewed_part'] = value
        return json.dumps(reply)
    return review


# A CLI reviewer driven by a plan of per-call behaviors: attest, silent, empty, wrong, reject_attest, reject_silent.
_CLI_STUB = (
    "import json, re, sys\n"
    "from pathlib import Path\n"
    "plan, log = json.loads(Path(sys.argv[1]).read_text()), Path(sys.argv[2])\n"
    "prompt = sys.stdin.read()\n"
    f"part, patch = re.search({RECEIPT_RE.pattern!r}, prompt), re.search({PATCH_RE.pattern!r}, prompt)\n"
    "index = re.search(r'Raw patch part (\\d+),', prompt)\n"
    "label = f'part{index[1]}' if index else 'overview'\n"
    "with log.open('a') as calls: print(label, file=calls)\n"
    "mode = plan.get(label, 'attest')\n"
    "reply = dict(verdict='approve', rejection_reason='none', notes='Read the changes')\n"
    "if mode.startswith('reject'): reply.update(verdict='reject', rejection_reason='bug', notes='Counter is off by one')\n"
    "key, token = ('reviewed_part', part[1]) if part else ('reviewed_patch', patch[1] if patch else '')\n"
    "if mode.endswith('attest'): reply[key] = token\n"
    "elif mode.endswith('empty'): reply[key] = ''\n"
    "elif mode.endswith('wrong'): reply[key] = '0' * 64\n"
    "if 'Advisory size warning' in prompt: reply['split_recommendation'] = 'Callers move with the definition.'\n"
    "print(json.dumps(reply))\n"
)
PART_CHARS = 1000


class PatchAttestationTests(unittest.TestCase):
    """A single-session approval counts only when the reviewer attests the exact pinned patch."""

    def _session(self, **flags):
        import sys
        from factory.config import PoolConfig
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        repo, base, head, raw = _long_candidate(root)
        (root / "reviewer.py").write_text(_CLI_STUB)
        self.plan, self.log = root / "plan.json", root / "calls.log"
        self.plan.write_text("{}")
        cfg = FactoryConfig(root / 'state.db', root / 'wts', root / 'gaps', repo_root=repo,
                            pools={"agy": PoolConfig("agy", max_slots=1)},
                            reviewer_commands={"agy": (sys.executable, str(root / "reviewer.py"), str(self.plan), str(self.log))})
        store = FactoryStore(cfg.state_db_path)
        self.addCleanup(store.close)
        store.upsert_item('s1', 'S1', requires_spec=False)
        store.record_run_start(run_id='run', item='s1', worktree_slug='repo', stage='build', round_number=1,
                               arm_key='standard:astra:high:codex', pid=10, pgid=10, base_sha=base)
        self.args = dict(config=cfg, store=store, run_id='run', base_sha=base, head_sha=head,
                         worktree_path=repo, worker_pool='codex')
        self.store, self.raw = store, raw
        self.parts = len(list(_review_parts(raw, PART_CHARS)))
        self.assertGreater(self.parts, 2)

    def _review(self, plan, **kwargs):
        self.plan.write_text(json.dumps(plan))
        self.log.write_text("")
        with patch('factory.reviewer.REVIEW_PART_CHARS', PART_CHARS):
            outcome = review_completed_run(item=self.store.get_item('s1'), **self.args, **kwargs)
        return outcome, self.log.read_text().split()

    def test_complete_single_session_coverage_needs_no_parts_even_when_the_size_warning_fires(self):
        for flag in (None, 1000):
            with self.subTest(size_warning=flag):
                self._session()
                with patch('factory.reviewer.LARGE_REVIEW_FLAG_CHARS', flag or 200_000):
                    outcome, calls = self._review({})
                self.assertTrue(outcome.approved, outcome.notes)
                self.assertEqual(calls, ['overview'])
                self.assertNotIn('raw patch parts', outcome.notes)
                self.assertEqual(bool([e for e in self.store.list_inbox_events()
                                       if e['summary'].startswith('Large review diff')]), bool(flag))

    def test_silent_sampling_below_the_truncation_ceiling_is_reviewed_in_receipted_parts(self):
        for overview in ('silent', 'empty', 'wrong'):
            with self.subTest(overview=overview):
                self._session()
                outcome, calls = self._review({'overview': overview})
                self.assertTrue(outcome.approved, outcome.notes)
                self.assertEqual(calls, ['overview', *(f'part{i}' for i in range(1, self.parts + 1))])
                self.assertIn(f'approved all {self.parts} raw patch parts', outcome.notes)

    def test_partial_read_without_the_phrase_spot_check_blocks_approval_but_not_the_candidate(self):
        self._session()
        outcome, calls = self._review({'overview': 'empty', 'part2': 'empty'})
        self.assertFalse(outcome.approved)
        self.assertEqual(outcome.plumbing_failure, 'review_receipt_missing')
        self.assertNotIn('spot', outcome.notes.lower())
        self.assertEqual(calls, ['overview', *(f'part{i}' for i in range(1, self.parts + 1))])
        self.assertIsNone(self.store.get_item('s1').review_verdict)
        self.assertIsNone(self.store.latest_review_for_item('s1'))

    def test_missing_part_review_resumes_without_rereading_completed_work(self):
        self._session()
        outcome, calls = self._review({'overview': 'silent', 'part2': 'empty'})
        self.assertEqual(outcome.plumbing_failure, 'review_receipt_missing')
        outcome, calls = self._review({'overview': 'silent'})
        self.assertTrue(outcome.approved, outcome.notes)
        self.assertEqual(calls, ['part2'])
        self.assertIn(f'approved all {self.parts} raw patch parts', outcome.notes)

    def test_chair_cannot_overrule_an_unattested_rejection_into_an_approval(self):
        ruling = json.dumps(dict(out_of_bounds=[dict(
            topic='counter', finding='Counter is off by one', why_out_of_bounds='Later item')]))
        for overview, parts_read in (('reject_silent', True), ('reject_attest', False)):
            with self.subTest(overview=overview):
                self._session()
                chair_calls = []
                outcome, calls = self._review(
                    {'overview': overview}, chair_fn=lambda prompt, _: chair_calls.append(prompt) or ruling)
                self.assertEqual(calls, ['overview', *(f'part{i}' for i in range(1, self.parts + 1) if parts_read)])
                self.assertTrue(outcome.approved, outcome.notes)
                self.assertEqual(len(chair_calls), 1)
                self.assertEqual('raw patch parts' in outcome.notes, parts_read)


class ReviewCoverageTests(unittest.TestCase):
    def test_actual_size_boundaries_and_lossless_overview_overflow(self):
        for files, chars in ((24, 199_999), (25, 199_999), (24, 200_000), (1, 400_000), (1, 400_001)):
            with self.subTest(files=files, chars=chars), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                repo, _, base = _init_repo(root)

                def git(*args):
                    return subprocess.check_output(["git", "-C", str(repo), *args], text=True)

                for i in range(files):
                    (repo / f"module_{i}.txt").write_text(f"module {i}\n")
                git("add", ".")
                padding = chars - len(git("diff", "--cached", "--no-renames", base))
                (repo / "module_0.txt").write_text("x" * padding + "module 0\n")
                git("commit", "-am", "candidate")
                head = git("rev-parse", "HEAD").strip()
                raw = git("diff", "--no-renames", base, head)
                self.assertEqual(len(raw), chars)
                cfg = FactoryConfig.default_for_root(root / "state", repo_root=repo)
                store = FactoryStore(cfg.state_db_path)
                self.addCleanup(store.close)
                store.upsert_item("sample", "Sample", requires_spec=False)
                parts = []
                warned = files >= 25 or chars >= 200_000

                def review(prompt, _, body):
                    reply = dict(verdict="approve", notes="Checked all changes")
                    receipt = RECEIPT_RE.search(prompt)
                    if receipt:
                        parts.append(body)
                        reply["reviewed_part"] = receipt[1]
                    else:
                        self.assertEqual("Advisory size warning" in prompt, warned)
                        self.assertEqual("diff truncated at 400000" in prompt, chars > 400_000)
                        if warned:
                            with self.assertRaisesRegex(ValueError, "split_recommendation"):
                                parse_reviewer_json(json.dumps(reply), require_split_rationale=True)
                            reply["split_recommendation"] = "Update callers with the interface."
                    return json.dumps(reply)

                outcome = review_completed_run(config=cfg, store=store, run_id="review", item=store.get_item("sample"),
                    base_sha=base, head_sha=head, worktree_path=repo, worker_pool="codex", reviewer_fn=review)
                self.assertTrue(outcome.approved, outcome.notes)
                events = [e for e in store.list_inbox_events() if e["summary"].startswith("Large review diff")]
                self.assertEqual(bool(events), warned)
                if chars > 400_000:
                    self.assertEqual("".join(parts), raw)
                    self.assertEqual(max(map(len, parts)), 64_000)
                else:
                    self.assertEqual(parts, [])

    def test_split_approval_checks_manifest_across_chunk_boundary(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, _, base = _init_repo(root)
            for name, content in (("a.txt", "a\n" * 30_000), ("b.txt", "b\n")):
                (repo / name).write_text(content)
            subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-qm", "candidate"], check=True)
            head, tree = subprocess.check_output(
                ["git", "-C", str(repo), "rev-parse", "HEAD", "HEAD^{tree}"], text=True).splitlines()
            cfg = replace(FactoryConfig.default_for_root(root / "state", repo_root=repo),
                          reviewer_commands={"local": ("unused",)})
            store = FactoryStore(cfg.state_db_path)
            self.addCleanup(store.close)
            store.record_landing_receipt(candidate_sha=head, tree_sha=tree, base_sha=base, items=["sample"])
            diff_sha, chunks = _patch_parts(repo, base, head)
            files = _part_files(repo, base, head, chunks)
            self.assertEqual(files, [["a.txt"], ["a.txt", "b.txt"]])
            parts = [dict(offset=offset, receipt=_part_receipt("spec", head, diff_sha, offset, body),
                          verdict="approve", rejection_reason="none", notes="Checked", reviewer="local:model:high")
                     for offset, _, body in chunks]
            review = dict(base_sha=base, diff_sha256=diff_sha, parts=parts, part_files=files,
                          gated_ranges=[dict(item="sample", base=base, landing=head, batch_items=["sample"])])
            for change, error in ((dict(parts=parts[:1]), "every patch part"),
                                  (dict(part_files=[["a.txt"], ["a.txt"]]), "changed file coverage")):
                with self.assertRaisesRegex(ValueError, error):
                    validate_split_approval(store, cfg, "parent", "spec", [("sample", head)], {**review, **change})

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
                        match = RECEIPT_RE.search(prompt)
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
                match = RECEIPT_RE.search(prompt)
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
            # The receipt-less final part is re-asked exactly once, then refused.
            self.assertEqual(parts[-1], parts[-2])
            self.assertEqual(outcome.plumbing_failure, 'review_receipt_missing')
            self.assertEqual(''.join(parts[:-1]), subprocess.check_output(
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

    def _review_long(self, root, attest):
        repo, base, head, raw = _long_candidate(root)
        cfg = FactoryConfig.default_for_root(root / 'state', repo_root=repo)
        store = FactoryStore(cfg.state_db_path)
        self.addCleanup(store.close)
        store.upsert_item('s1', 'S1', requires_spec=False)
        store.record_run_start(run_id='run', item='s1', worktree_slug='repo', stage='build',
            round_number=1, arm_key='standard:astra:high:codex', pid=10, pgid=10, base_sha=base)
        calls = []
        with patch('factory.reviewer.MAX_REVIEW_DIFF_CHARS', 800):
            outcome = review_completed_run(config=cfg, store=store, run_id='run', item=store.get_item('s1'),
                base_sha=base, head_sha=head, worktree_path=repo, worker_pool='codex',
                reviewer_fn=_part_reviewer(calls, attest))
        return outcome, store, calls, raw

    def test_single_slot_cli_reviews_all_omitted_parts_serially(self):
        import sys
        from factory.config import PoolConfig
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, base, head, raw = _long_candidate(root)
            stub = root / "reviewer.py"
            stub.write_text(
                "import json, re, sys\n"
                f"receipt = re.search({RECEIPT_RE.pattern!r}, sys.stdin.read())\n"
                "print(json.dumps(dict(verdict='approve', notes='checked', "
                "reviewed_part=receipt[1] if receipt else '')))\n"
            )
            cfg = FactoryConfig(root / 'state.db', root / 'wts', root / 'gaps', repo_root=repo,
                                pools={"agy": PoolConfig("agy", max_slots=1)},
                                reviewer_commands={"agy": (sys.executable, str(stub))})
            store = FactoryStore(cfg.state_db_path)
            self.addCleanup(store.close)
            store.upsert_item('s1', 'S1', requires_spec=False)
            store.record_run_start(run_id="test", item="s1", worktree_slug="repo", round_number=1,
                                   arm_key="standard:astra:high:codex", pool="codex", pid=10, pgid=10, base_sha=base)
            with patch('factory.reviewer.MAX_REVIEW_DIFF_CHARS', 800):
                outcome = review_completed_run(config=cfg, store=store, run_id="test", item=store.get_item("s1"),
                    base_sha=base, head_sha=head, worktree_path=repo, worker_pool="codex")
            self.assertTrue(outcome.approved, outcome.notes)
            self.assertGreaterEqual(len(store.list_reviews(item='s1')), 5)
            self.assertIn("raw patch parts", outcome.notes)

    def test_omitted_receipt_is_reasked_once_and_every_part_is_reviewed(self):
        for first in (OMIT, 'wrong'):
            with self.subTest(first=first), tempfile.TemporaryDirectory() as tmp:
                outcome, store, calls, raw = self._review_long(
                    Path(tmp), lambda receipt, attempt: first if attempt == 1 else receipt)
                self.assertTrue(outcome.approved, outcome.notes)
                self.assertIsNone(outcome.plumbing_failure)
                parts = dict(calls)
                self.assertGreater(len(parts), 2)
                self.assertEqual(len(calls), len(parts) + 1)
                self.assertEqual(''.join(parts.values()), raw)
                self.assertIn(f'approved all {len(parts)} raw patch parts', outcome.notes)
                rows = [r for r in store.list_reviews(item='s1') if r['diff_sha256'] in parts]
                self.assertEqual([r['verdict'] for r in rows], ['approve'] * len(parts))

    def test_empty_receipt_is_a_partial_read_and_not_charged_to_the_candidate(self):
        for empty in ('', None):
            with self.subTest(empty=empty), tempfile.TemporaryDirectory() as tmp:
                outcome, store, calls, raw = self._review_long(Path(tmp), lambda *_: empty)
                self.assertFalse(outcome.approved)
                self.assertEqual(outcome.plumbing_failure, 'review_receipt_missing')
                self.assertTrue(outcome.notes.startswith('[review_receipt_missing] '))
                parts = dict(calls)
                self.assertEqual((len(calls), ''.join(parts.values())), (len(parts), raw))
                self.assertIsNone(store.get_item('s1').review_verdict)
                self.assertIsNone(store.latest_review_for_item('s1'))

    def test_receipt_missing_after_reask_is_not_charged_to_the_candidate(self):
        with tempfile.TemporaryDirectory() as tmp:
            outcome, store, calls, raw = self._review_long(Path(tmp), lambda *_: OMIT)
            self.assertFalse(outcome.approved)
            self.assertEqual(outcome.rejection_reason, 'unverified_claim')
            self.assertEqual(outcome.plumbing_failure, 'review_receipt_missing')
            parts = dict(calls)
            self.assertEqual((len(calls), ''.join(parts.values())), (len(parts) + 1, raw))
            self.assertIsNone(store.get_item('s1').review_verdict)
            self.assertIsNone(store.latest_review_for_item('s1'))

    def test_worker_keeps_the_round_and_bounds_receipt_retries(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, base, head, _ = _long_candidate(root)
            cfg = FactoryConfig.default_for_root(root / 'state', repo_root=repo)
            cfg = replace(cfg, worktrees_root=root, runs_dir=root / 'runs')
            store = FactoryStore(cfg.state_db_path)
            self.addCleanup(store.close)
            store.upsert_item('s1', 'S1', requires_spec=False)
            store.record_run_start(run_id='run', item='s1', worktree_slug='repo', stage='build',
                round_number=1, arm_key='standard:astra:high:codex', pid=999999, pgid=999999,
                proc_start_ticks=1, pool='codex', base_sha=base)
            store.acquire_worktree_lock(worktree_slug='repo', item='s1', run_id='run',
                pid=999999, pgid=999999, proc_start_ticks=1)
            run_dir = cfg.effective_runs_dir / 'run'
            run_dir.mkdir(parents=True)
            (run_dir / 'exit.json').write_text(json.dumps(dict(exit_code=0)))
            disp = Dispatcher(cfg, store, read_proc_ticks=lambda _: None)
            reviewer = _part_reviewer([], lambda *_: OMIT)
            with patch('factory.reviewer.MAX_REVIEW_DIFF_CHARS', 800):
                for state, status in (('reviewing', 'running'), ('paused_diagnosis', 'reviewer_error')):
                    outcome = poll_and_advance_runs(disp, reviewer_fn=reviewer)
                    self.assertEqual(outcome[0]['state'], state)
                    run = store.get_run('run')
                    self.assertEqual((run['status'], run['head_sha']), (status, head))
                    self.assertEqual(store.get_item('s1').round_count, 1)
                    self.assertIsNone(store.get_item('s1').review_verdict)
            self.assertEqual(run['failure_class'], 'review_receipt_missing')
            self.assertEqual(store.get_item('s1').status, 'paused_diagnosis')
            self.assertEqual(store._conn.execute('SELECT COUNT(*) FROM runs').fetchone()[0], 1)
            self.assertEqual(store._conn.execute('SELECT COUNT(*) FROM worktree_locks').fetchone()[0], 0)
