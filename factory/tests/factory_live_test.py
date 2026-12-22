"""End-to-end tests for SQLite telemetry, anti-workaround gates, real git worker loop, and web UI."""

from __future__ import annotations

import http.client
from contextlib import closing
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from urllib.parse import urlencode

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from factory.bandit import PoolQuotaSnapshot
from factory.config import FactoryConfig, PoolConfig, load_config
from factory.dispatcher import Dispatcher
from factory.reviewer import (
    _is_python_macro_diagnostic_entry,
    is_test_or_doc_path,
    review_completed_run,
    review_diff_sha256,
    scan_diff_for_production_stubs,
)
from factory.spec import SpecValidationError, classify_repo_path_languages, validate_acceptance_spec
from factory.state import FactoryStore
from factory.web import create_web_server, validate_bind_host
from factory.worker import (
    _ensure_delivery_plan_citation, build_real_merge_and_gate_fn, poll_and_advance_runs, review_stem_for_item,
)
from factory.tests.review_coverage_test import PATCH_RE


def _python_spec_text(item: str = "factory-job-01") -> str:
    return "\n".join(
        [
            f"item: {item}",
            "allowed_languages: python, docs",
            "## Outcome",
            "Expose deterministic helper module greeting() with unit test coverage.",
            "Record every run phase and cold review verdict in factory SQLite.",
            "## Non-goals",
            "- No Rust crate changes.",
            "- No Score package changes.",
            "- No external dependencies.",
            "## Sketch",
            "```python",
            "def greeting(name: str) -> str:",
            "    return f'hello {name}'",
            "```",
            "# Verified via python3 -m unittest",
        ]
    )


def _fake_rust_analyzer(root: Path, response: object, *, raw: str | None = None, code: int = 0) -> tuple[str, ...]:
    """Script speaking the `rust_stub_analyzer_cmd` stdin/stdout JSON contract (no Rust toolchain); logs each request."""
    script = root / "analyzer.py"
    script.write_text(
        "import json, sys\n"
        f"open({str(root / 'calls.jsonl')!r}, 'a').write(json.dumps(json.load(sys.stdin)) + '\\n')\n"
        f"sys.stdout.write({json.dumps(response) if raw is None else raw!r})\n"
        f"sys.exit({code})\n"
    )
    return (sys.executable, str(script))


def _rs_diff(path: str, source: str, added: set[int], first: int = 1) -> str:
    """Whole-file hunk (header names a fn, never `#[cfg(test)]`); `added` holds the 1-based `+` lines, the rest is context."""
    lines = source[:-1].split("\n") if source.endswith("\n") else source.split("\n")
    body = "".join(("+" if n in added else " ") + text + "\n" for n, text in enumerate(lines, 1))
    return f"diff --git a/{path} b/{path}\n+++ b/{path}\n@@ -1,0 +{first},{len(lines)} @@ fn helper()\n{body}"


def _init_git_repo_with_origin(root: Path) -> tuple[Path, Path, str]:
    origin = root / "origin.git"
    repo = root / "repo"
    subprocess.run(["git", "init", "--bare", "-b", "master", str(origin)], check=True, capture_output=True)
    subprocess.run(["git", "init", "-b", "master", str(repo)], check=True, capture_output=True)
    for key, val in (("user.name", "Factory Test"), ("user.email", "factory@example.test")):
        subprocess.run(["git", "-C", str(repo), "config", key, val], check=True, capture_output=True)
    (repo / "CLAUDE.md").write_text("# Test repo invariants\n", encoding="utf-8")
    (repo / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "CLAUDE.md", "app.py"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "initial"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", str(origin)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "push", "-u", "origin", "master"], check=True, capture_output=True)
    sha = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    return repo, origin, sha


def _git(path, *args):
    return subprocess.check_output(["git", "-C", str(path), *args], text=True, stderr=subprocess.PIPE).strip()


def _rebased_worker(cfg, store, *, transition="rebase"):
    repo, wt = cfg.repo_root, cfg.worktrees_root / "target"
    shared = "".join(f"entry {i}\n" for i in range(20))
    (repo / "shared.score").write_text(shared)
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "shared file")
    _git(repo, "push", "origin", "master")
    base = _git(repo, "rev-parse", "HEAD")
    _git(repo, "worktree", "add", "-b", "factory/target", str(wt), base)
    store.upsert_item("target", "Build target", hold_landing=True)
    store.attach_spec(validate_acceptance_spec(
        "item: target\nallowed_languages: rust, score\nOutcome: Add target\n"
        "Non-goals: Other targets\nSketch: Add to shared registry\nAcceptance: Both files checked\n",
        approved_by="owner"))
    store.record_run_start(run_id="run", item="target", worktree_slug="target", round_number=2,
        arm_key="standard:terra:high:codex", pool="codex", pid=999999, pgid=999999, proc_start_ticks=1,
        base_sha=base)
    store.acquire_worktree_lock("target", item="target", run_id="run", pid=999999, pgid=999999)
    (wt / "target.rs").write_text("pub const TARGET: u32 = 1;\n")
    _git(wt, "add", ".")
    _git(wt, "commit", "-m", "first item change")
    first = _git(wt, "rev-parse", "HEAD")
    (wt / "shared.score").write_text(shared + "item registration\n")
    _git(wt, "commit", "-am", "second item change")
    if transition == "partial":
        _git(repo, "merge", "--ff-only", first)
    else:
        (repo / "release.md").write_text("# Independently landed\n")
        _git(repo, "add", ".")
        _git(repo, "commit", "-m", "upstream docs")
        (repo / "sibling.rs").write_text("pub const SIBLING: u32 = 2;\n")
        (repo / "shared.score").write_text("sibling registration\n" + shared)
        _git(repo, "add", ".")
        _git(repo, "commit", "-m", "upstream sibling")
    _git(repo, "push", "origin", "master")
    upstream = _git(repo, "rev-parse", "HEAD")
    if transition in ("rebase", "merge"):
        _git(wt, transition, "origin/master")
    elif transition == "drop":
        _git(wt, "rebase", "--onto", "origin/master", first)
    head = _git(wt, "rev-parse", "HEAD")
    run_dir = cfg.effective_runs_dir / "run"
    run_dir.mkdir(parents=True)
    (run_dir / "exit.json").write_text('{"exit_code":0}')
    return wt, base, upstream, head


class RebasedWorkerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.repo, self.remote, _ = _init_git_repo_with_origin(root)
        self.cfg = FactoryConfig.default_for_root(root, repo_root=self.repo)
        self.store = FactoryStore(self.cfg.state_db_path)
        self.addCleanup(self.store.close)
        self.disp = Dispatcher(self.cfg, self.store)

    def test_two_worker_commits_reviewed_and_landed_on_advanced_master(self):
        wt, base, upstream, head = _rebased_worker(self.cfg, self.store)
        (self.repo / "later.md").write_text("# After rebase\n")
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-m", "another upstream move")
        _git(self.repo, "push", "origin", "master")
        diffs = []

        def approve(prompt, row, diff):
            self.assertIn(f"Review base: {upstream}", prompt)
            diffs.append(diff)
            return '{"verdict":"approve","notes":"Checked both files"}'

        result = poll_and_advance_runs(self.disp, reviewer_fn=approve)
        self.assertEqual(result[0]["state"], "ready_to_land", result)
        self.assertEqual(diffs[0].strip(), _git(wt, "diff", "--no-renames", upstream, head))
        self.assertIn("+pub const TARGET", diffs[0])
        self.assertIn("+item registration", diffs[0])
        self.assertNotIn("sibling", diffs[0])
        self.assertNotIn("release.md", diffs[0])
        run = self.store.get_run("run")
        self.assertEqual((run["base_sha"], run["head_sha"], run["changed_files_count"]), (upstream, head, 2))
        self.assertEqual(self.store.review_handoff("run")["dispatch_base_sha"], base)
        review = self.store.landing_review(self.store.get_item("target"))
        self.assertEqual((review["review_base_sha"], review["review_head_sha"], review["diff_sha256"]),
                         (upstream, head, review_diff_sha256(wt, upstream, head)))
        self.assertFalse(self.disp.land_ready_batch(merge_and_gate_fn=self.fail).landed)
        self.store.set_item_hold_landing("target", False)
        gate = build_real_merge_and_gate_fn(self.cfg, self.store, gate_cmd=(sys.executable, "-c",
            "from pathlib import Path; assert Path('target.rs').exists() and Path('later.md').exists()"))
        landed = self.disp.land_ready_batch(merge_and_gate_fn=gate)
        self.assertTrue(landed.landed, landed)
        self.assertEqual(_git(self.remote, "show", "master:shared.score"),
                         _git(self.repo, "show", f"{head}:shared.score"))
        self.assertIn("SIBLING", _git(self.remote, "show", "master:sibling.rs"))
        self.assertNotIn("sibling.rs", _git(self.remote, "diff", "--name-only", "master~1", "master"))

    def test_worker_markdown_is_still_a_language_violation(self):
        wt, _, upstream, _ = _rebased_worker(self.cfg, self.store)
        (wt / "release.md").write_text("# Worker edited upstream documentation\n")
        _git(wt, "commit", "-am", "worker docs")
        result = poll_and_advance_runs(self.disp, reviewer_fn=self.fail)
        self.assertEqual(result[0]["rejection_reason"], "language_violation")
        review = self.store.latest_review_for_item("target")
        self.assertIn("release.md", review["notes"])
        self.assertEqual(review["review_base_sha"], upstream)
        self.assertEqual(review["diff_sha256"], review_diff_sha256(wt, upstream, "HEAD"))

    def test_advanced_master_outside_the_branch_preserves_dispatch_base(self):
        _, base, _, head = _rebased_worker(self.cfg, self.store, transition="unchanged")
        poll_and_advance_runs(self.disp, reviewer_fn=lambda *_: '{"verdict":"approve","notes":"Checked"}')
        review = self.store.landing_review(self.store.get_item("target"))
        self.assertEqual((review["review_base_sha"], review["review_head_sha"]), (base, head))

    def test_pinned_predecessor_cannot_be_advanced_at_handoff(self):
        _, base, _, _ = _rebased_worker(self.cfg, self.store)
        self.store.upsert_item("predecessor", "Predecessor")
        self.store.update_item_state("predecessor", status="ready_to_land", head_sha=base)
        self.store.set_item_edges("target", depends_on=["predecessor"])
        poll_and_advance_runs(self.disp, reviewer_fn=self.fail)
        self.assertEqual(self.store.get_run("run")["base_sha"], base)
        self.assertIn("predecessor", self.store.get_item("target").diagnosis_note)
        self.assertFalse(self.store.list_reviews())

    def test_ambiguous_ancestry_needs_uncharged_reconciliation(self):
        for transition in ("merge", "partial", "drop"):
            with self.subTest(transition=transition), tempfile.TemporaryDirectory() as tmp:
                repo, _, _ = _init_git_repo_with_origin(Path(tmp))
                cfg = FactoryConfig.default_for_root(Path(tmp), repo_root=repo)
                with closing(FactoryStore(cfg.state_db_path)) as store:
                    _, base, _, head = _rebased_worker(cfg, store, transition=transition)
                    result = poll_and_advance_runs(Dispatcher(cfg, store), reviewer_fn=self.fail)
                    self.assertEqual(result[0]["state"], "paused_diagnosis")
                    row, run = store.get_item("target"), store.get_run("run")
                    self.assertEqual((row.round_count, row.consecutive_failures, row.hold_landing), (1, 0, True))
                    self.assertTrue(row.park_reason.startswith("[Factory Plumbing]"))
                    self.assertEqual((run["base_sha"], run["head_sha"]), (base, head))
                    self.assertFalse(store.list_reviews())
                    self.assertFalse(store.list_active_runs())
                    self.assertIsNone(store.review_handoff("run"))


class AntiWorkaroundAndObservabilityTests(unittest.TestCase):
    def test_spec_allows_approved_cross_layer_languages_and_short_specs(self) -> None:
        cross_layer = _python_spec_text("stage1-probe").replace(
            "allowed_languages: python, docs", "allowed_languages: score, rust, python, shell"
        )
        spec_cross = validate_acceptance_spec(cross_layer, approved_by="Doug")
        self.assertEqual(spec_cross.allowed_languages, ("python", "rust", "score", "shell"))

        short_spec = "\n".join(
            [
                "item: quick-sh",
                "allowed_languages: shell",
                "## Outcome",
                "Drop legacy flag from accept.sh.",
                "## Non-goals",
                "- No Rust changes.",
                "## Sketch",
                "```bash",
                "./accept.sh",
                "```",
            ]
        )
        self.assertEqual(validate_acceptance_spec(short_spec, approved_by="Doug").item, "quick-sh")

    def test_dispatch_refuses_unconfigured_worker_without_bin_true_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = FactoryConfig.default_for_root(root)
            store = FactoryStore(cfg.state_db_path)
            try:
                disp = Dispatcher(cfg, store)
                store.upsert_item("factory-job-01", "No fallback check", tier=1, requires_spec=False)
                quotas = {"codex": PoolQuotaSnapshot("codex", 90.0, 4.0), "agy": PoolQuotaSnapshot("agy", 90.0, 4.0)}
                with self.assertRaises(RuntimeError):
                    disp.dispatch_one("factory-job-01", base_sha="1" * 40, quotas=quotas)
            finally:
                store.close()

    def test_sealed_language_tamper_and_static_stub_rejections_recorded_in_sqlite(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, _origin, base_sha = _init_git_repo_with_origin(root)
            cfg = FactoryConfig.default_for_root(root / "state", repo_root=repo)
            store = FactoryStore(cfg.state_db_path)
            try:
                store.upsert_item("factory-job-02", "Language & stub gate", tier=2, requires_spec=True)
                spec = validate_acceptance_spec(_python_spec_text("factory-job-02"), approved_by="Doug")
                store.attach_spec(spec)

                # Case A: Worker tries to tamper with docs/plan-reviews/ -> rejected as 'workaround'
                subprocess.run(["git", "-C", str(repo), "checkout", "-b", "tamper-branch", base_sha], check=True, capture_output=True)
                rev_dir = repo / "docs" / "plan-reviews"
                rev_dir.mkdir(parents=True, exist_ok=True)
                (rev_dir / "factory-job-02.md").write_text("allowed_languages: python, rust\n", encoding="utf-8")
                subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True)
                subprocess.run(["git", "-C", str(repo), "commit", "-m", "forged review"], check=True, capture_output=True)
                tamper_sha = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()

                row = store.get_item("factory-job-02")
                assert row is not None
                out_tamper = review_completed_run(
                    config=cfg,
                    store=store,
                    run_id="run-tamper",
                    item=row,
                    base_sha=base_sha,
                    head_sha=tamper_sha,
                    worktree_path=repo,
                    worker_pool="agy",
                )
                self.assertFalse(out_tamper.approved)
                self.assertEqual(out_tamper.rejection_reason, "workaround")

                # Case B: Worker edits unapproved .rs file -> rejected as 'language_violation'
                subprocess.run(["git", "-C", str(repo), "checkout", "-B", "rust-sneak", base_sha], check=True, capture_output=True)
                (repo / "sneak.rs").write_text("pub fn sneak() -> u32 { 1 }\n", encoding="utf-8")
                subprocess.run(["git", "-C", str(repo), "add", "sneak.rs"], check=True, capture_output=True)
                subprocess.run(["git", "-C", str(repo), "commit", "-m", "sneak rust"], check=True, capture_output=True)
                sneak_sha = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()

                out_lang = review_completed_run(
                    config=cfg,
                    store=store,
                    run_id="run-lang",
                    item=row,
                    base_sha=base_sha,
                    head_sha=sneak_sha,
                    worktree_path=repo,
                    worker_pool="agy",
                )
                self.assertFalse(out_lang.approved)
                self.assertEqual(out_lang.rejection_reason, "language_violation")

                # Case C: Worker adds production /bin/true stub -> rejected as 'stub_or_mock'
                subprocess.run(["git", "-C", str(repo), "checkout", "-B", "stub-branch", base_sha], check=True, capture_output=True)
                stub_bin = "/bin/" + "true"
                (repo / "app.py").write_text(f'CMD = ["{stub_bin}"]\n', encoding="utf-8")
                subprocess.run(["git", "-C", str(repo), "add", "app.py"], check=True, capture_output=True)
                subprocess.run(["git", "-C", str(repo), "commit", "-m", "stub"], check=True, capture_output=True)
                stub_sha = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()

                out_stub = review_completed_run(
                    config=cfg,
                    store=store,
                    run_id="run-stub",
                    item=row,
                    base_sha=base_sha,
                    head_sha=stub_sha,
                    worktree_path=repo,
                    worker_pool="agy",
                )
                self.assertFalse(out_stub.approved)
                self.assertEqual(out_stub.rejection_reason, "stub_or_mock")

                # Verify all 3 rejections are persisted & quantified in SQLite!
                disp = Dispatcher(cfg, store)
                telem = disp.telemetry_report()
                self.assertEqual(telem.total_reviews, 3)
                self.assertEqual(telem.rejected_reviews, 3)
                self.assertEqual(telem.rejection_counts["workaround"], 1)
                self.assertEqual(telem.rejection_counts["language_violation"], 1)
                self.assertEqual(telem.rejection_counts["stub_or_mock"], 1)
            finally:
                store.close()

        # Verify test files are exempt from production stub scan
        test_diff = (
            "diff --git a/factory/tests/foo_test.py b/factory/tests/foo_test.py\n"
            "+++ b/factory/tests/foo_test.py\n"
            "@@ -0,0 +1,1 @@\n"
            '+CMD = ["/bin/' + 'true"]\n'
        )
        self.assertEqual(scan_diff_for_production_stubs(test_diff), [])

    def test_hyphenated_dev_script_tests_are_exempt_only_when_anchored_and_production_stays_blocking(self) -> None:
        # Literal stub tokens are assembled so this file never carries a bare runner stub itself.
        stub_bin = "/bin/" + "false"
        fixture_lines = (
            ("production todo!() macro", "+    let src = 'fn parse() { todo!() }'\n"),
            ("production unimplemented!() macro", "+    let src = 'fn parse() { unimplemented!() }'\n"),
            ("stub /bin/true or /bin/false runner command", f'+    runner.return_value = ["{stub_bin}"]\n'),
            ("production raise NotImplementedError", "+    raise NotImplementedError\n"),
        )

        def diff_for(path: str, added: str) -> str:
            return f"diff --git a/{path} b/{path}\n+++ b/{path}\n@@ -0,0 +1,1 @@\n{added}"

        # 1. Direct dev/scripts/<stem>-test.py children are test files; every fixture line is exempt.
        for path in (
            "dev/scripts/replace-python-rust-parser-test.py",
            "dev/scripts/a-test.py",
            "dev/scripts/check-extended-quality-gate-test.py",
        ):
            self.assertTrue(is_test_or_doc_path(path), path)
            for label, added in fixture_lines:
                with self.subTest(path=path, fixture=label):
                    self.assertEqual(scan_diff_for_production_stubs(diff_for(path, added)), [])

        # 2. Production controls and near-miss paths stay blocking for every stub pattern.
        blocking_paths = (
            "dev/scripts/check-extended-quality.py",
            "dev/scripts/check-extended-quality-test-helper.py",
            "dev/scripts/-test.py",
            "dev/scripts/foo-tests.py",
            "dev/scripts/foo-test.py.bak",
            "dev/scripts/foo-test.pyc",
            "dev/scripts/foo-test.sh",
            "dev/scripts/nested/foo-test.py",
            "dev/foo-test.py",
            "scripts/foo-test.py",
            "other/dev/scripts/foo-test.py",
            "open/foo/src/lib.rs",
        )
        for path in blocking_paths:
            self.assertFalse(is_test_or_doc_path(path), path)
            for label, added in fixture_lines:
                with self.subTest(path=path, fixture=label):
                    hits = scan_diff_for_production_stubs(diff_for(path, added))
                    self.assertEqual(len(hits), 1, hits)
                    self.assertIn(label, hits[0])
                    self.assertTrue(hits[0].startswith(f"{path}: "), hits[0])

        # 3. Existing classification is unchanged.
        for path in ("factory/tests/foo_test.py", "dev/scripts/tests/x.py", "open/foo/src/tests.rs", "docs/a.md"):
            self.assertTrue(is_test_or_doc_path(path), path)

        # 4. A test file never suppresses production findings that follow (or precede) it in the same diff.
        mixed_diff = "".join(
            [
                diff_for("dev/scripts/first-test.py", fixture_lines[0][1] + fixture_lines[1][1] + fixture_lines[2][1]),
                diff_for("dev/scripts/check-extended-quality.py", fixture_lines[3][1]),
                diff_for("dev/scripts/check-extended-quality-test-helper.py", fixture_lines[2][1]),
                diff_for("dev/scripts/second-test.py", fixture_lines[0][1]),
                diff_for("open/foo/src/lib.rs", "+    todo!()\n"),
                diff_for("dev/scripts/third-test.py", fixture_lines[1][1]),
            ]
        )
        hits = scan_diff_for_production_stubs(mixed_diff)
        self.assertEqual(len(hits), 3, hits)
        self.assertTrue(hits[0].startswith("dev/scripts/check-extended-quality.py: production raise NotImplementedError"))
        self.assertTrue(hits[1].startswith("dev/scripts/check-extended-quality-test-helper.py: stub /bin/true"))
        self.assertTrue(hits[2].startswith("open/foo/src/lib.rs: production todo!() macro"))

        # 5. Rust #[cfg(test)] state does not leak through a hyphenated test script into a later production file.
        cfg_test_then_script = "".join(
            [
                "diff --git a/open/foo/src/lib.rs b/open/foo/src/lib.rs\n+++ b/open/foo/src/lib.rs\n"
                "@@ -1,0 +1,2 @@ mod tests {\n+    todo!()\n",
                diff_for("dev/scripts/leak-test.py", fixture_lines[0][1]),
                diff_for("open/bar/src/lib.rs", "+    todo!()\n"),
            ]
        )
        hits = scan_diff_for_production_stubs(cfg_test_then_script)
        self.assertEqual(len(hits), 1, hits)
        self.assertTrue(hits[0].startswith("open/bar/src/lib.rs: production todo!() macro"))

    def test_python_macro_diagnostic_entry_shape_accepts_only_one_line_str_pairs_with_empty_macros(self) -> None:
        todo_msg = "new production todo!() macro invocation"
        for line in (
            f'        ("todos", "{todo_msg}"),',
            f'("todos", "{todo_msg}")',
            f"('todos', '{todo_msg}'),  # trailing comment",
            f'    "todos": "{todo_msg}",',
            f'"todos": "{todo_msg}"',
            '    "unimplementeds": "new production unimplemented!() macro invocation",',
            '("a.b-c", "todo!() or unimplemented!(), then more words")',
        ):
            with self.subTest(accepted=line):
                self.assertTrue(_is_python_macro_diagnostic_entry(line))
        for line in (
            "('std::todo!()', 'core::unimplemented!()')",
            "['todo!()', 'unimplemented!()'],",
            "['x: todo!()', 'y: unimplemented!()'],",
            "('todos', 'std::' 'todo!()'),",
            "('todos', 'new production ' 'todo!() macro'),",
            '("todos", "todo!()"),',
            '("todos", "x: todo!()"),',
            '("todos", "new production todo!(\\"arg\\") macro invocation"),',
            '("todos", "new production todo!( ) macro invocation"),',
            '("todos", "new production todo! () macro invocation"),',
            '("todos", "new production mytodo!() macro invocation"),',
            '("todos", "new production (todo!()) macro invocation"),',
            '("todos", "new production std::todo!() macro invocation"),',
            '("todos", "new production x.todo!() macro invocation"),',
            '("todos", "pub fn f() { todo!(); }"),',
            '("todos", "new production todo!() macro; invocation"),',
            '("todos", "new production todo!() macro = invocation"),',
            '("todos", "new production todo!()\\nmacro invocation"),',
            '("todos", f"new production todo!() {x} macro invocation"),',
            '("todos", r"new production todo!() macro invocation"),',
            '("todos", b"new production todo!() macro invocation"),',
            '("todos", """new production todo!() macro invocation"""),',
            "('todos', \'\'\'new production todo!() macro invocation\'\'\'),",
            '("todo!", "new production todo!() macro invocation"),',
            '("to dos", "new production todo!() macro invocation"),',
            '("todos", "new production todo!() macro invocation"))){{{',
            '("todos", "new production todo!() macro invocation"), x',
            '("todos", "new production todo!() macro invocation", "extra"),',
            '("todos", "new production todo!() macro invocation") + ("a", "b"),',
            'x = ("todos", "new production todo!() macro invocation")',
            '",todo!(),",",todo!(),"',
            '"todos" "new production todo!() macro invocation",',
            '"todos": "new production todo!() macro invocation", "b": "c"',
            '"todos": todo!(),',
            'foo("todos", "new production todo!() macro invocation")',
            '("todos", "new production todo!() macro invocation"); y = 1',
            "",
        ):
            with self.subTest(rejected=line):
                self.assertFalse(_is_python_macro_diagnostic_entry(line))

    def test_python_macro_diagnostic_catalog_exemption_requires_full_source_proof(self) -> None:
        todo_entry = '    ("todos", "new production todo!() macro invocation"),'
        unimpl_entry = '    ("unimplementeds", "new production unimplemented!() macro invocation"),'
        catalog = "\n".join(
            [
                "NOTE = 'single-line string with \"\"\" inside'",
                '# comment with """ triple quotes',
                "categories = (",
                todo_entry,
                unimpl_entry,
                ")",
                "LABELS = {",
                '    "todos": "new production todo!() macro invocation",',
                '    "unimplementeds": "new production unimplemented!() macro invocation"',
                "}",
                "",
            ]
        )
        poisoned = "\n".join(
            [
                'DOC = """catalog',
                r"escaped \"\"\" is not a closer",
                "categories = (",
                todo_entry,
                unimpl_entry,
                ")",
                '"""',
                "",
            ]
        )

        def diff_of(path: str, source: str, first: int, count: int, *, extra_head: str = "") -> str:
            body = "".join(f"+{line}\n" for line in source.split("\n")[first - 1 : first - 1 + count])
            return f"diff --git a/{path} b/{path}\n+++ b/{path}\n@@ -{first - 1},0 +{first},{count} @@{extra_head}\n{body}"

        def scan(source: str | bytes, first: int, count: int, *, path: str = "pkg/diag.py", tree: bool = True) -> list[str]:
            text = source if isinstance(source, str) else source.decode("latin-1")
            diff = diff_of(path, text, first, count)
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                (root / path).parent.mkdir(parents=True, exist_ok=True)
                (root / path).write_bytes(source if isinstance(source, bytes) else source.encode("utf-8"))
                return scan_diff_for_production_stubs(diff, worktree_path=root if tree else None)

        # Positive controls: real tuple and dict entries, with single-line triple-quote poison earlier in the file.
        self.assertEqual(scan(catalog, 4, 2), [])
        self.assertEqual(scan(catalog, 8, 2), [])
        self.assertEqual(scan(catalog, 4, 2, path="pkg/sub/mod.py"), [])

        # Negative controls: no source context, poisoned multi-line string, wrong file kinds, other stub patterns.
        self.assertEqual(len(scan(catalog, 4, 2, tree=False)), 2)
        self.assertEqual(len(scan(poisoned, 4, 2)), 2)
        self.assertEqual(len(scan(poisoned, 4, 2, tree=False)), 2)
        self.assertEqual(len(scan(catalog + "def (:\n", 4, 2)), 2)
        self.assertEqual(len(scan(catalog.encode() + b"\xff\n", 4, 2)), 2)
        self.assertEqual(len(scan(catalog.replace("\n", "\r\n"), 4, 2)), 2)
        with tempfile.TemporaryDirectory() as tmp:  # no such file in the worktree
            self.assertEqual(len(scan_diff_for_production_stubs(diff_of("pkg/gone.py", catalog, 4, 2), worktree_path=Path(tmp))), 2)
        self.assertEqual(len(scan(catalog, 4, 2, path="open/x/src/lib.rs")), 2)
        self.assertEqual(len(scan('X = f"""\n' + todo_entry + '\n{1}"""\n', 2, 1)), 1)  # inside an f-string body
        self.assertEqual(len(scan(catalog, 3, 1)), 0)  # `categories = (` has no stub pattern
        self.assertEqual(len(scan(catalog.replace(todo_entry, "    x = 1"), 4, 2)), 1)  # diff text != source line

        # Every non-exempt shape from the brief stays blocking even inside a parseable container.
        for line in (
            "    ('std::todo!()', 'core::unimplemented!()'),",
            "    ['todo!()', 'unimplemented!()'],",
            "    ['x: todo!()', 'y: unimplemented!()'],",
            "    ('todos', 'std::' 'todo!()'),",
            '    ("todos", "todo!()"),',
            '    ("todos", \'new production todo!("arg") macro invocation\'),',
            '    ("todos", "pub fn f() { todo!(); }"),',
            '    ("todos", """new production todo!() macro invocation"""),',
            '    ("todos", f"new production todo!() {x} macro invocation"),',
            '    ",todo!(),",",todo!(),"',
        ):
            with self.subTest(line=line):
                self.assertTrue(scan("X = (\n" + line + "\n)\n", 2, 1), line)

        # Only the two Rust macro labels can be exempted; a valid entry never shields NotImplementedError or runner stubs.
        stub_bin = "/bin/" + "true"
        for line in (
            '    ("todos", "new production todo!() macro invocation"); raise NotImplementedError',
            f'    ("todos", "new production todo!() macro invocation", "{stub_bin}"),',
            "    raise NotImplementedError",
            f'    cmd = ["{stub_bin}"]',
        ):
            with self.subTest(line=line):
                self.assertTrue(scan("def f():\n" + line + "\n", 2, 1), line)

        # A symlink escaping the worktree is never read as the post-image source.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "wt"
            (root / "pkg").mkdir(parents=True)
            outside = Path(tmp) / "outside.py"
            outside.write_text(catalog, encoding="utf-8")
            (root / "pkg" / "diag.py").symlink_to(outside)
            hits = scan_diff_for_production_stubs(diff_of("pkg/diag.py", catalog, 4, 2), worktree_path=root)
            self.assertEqual(len(hits), 2)

        # Hunk line tracking: context, removed, and no-newline marker lines are counted correctly.
        tracked = (
            "diff --git a/pkg/diag.py b/pkg/diag.py\n+++ b/pkg/diag.py\n@@ -1,3 +1,4 @@ def f():\n"
            " NOTE = 'single-line string with \"\"\" inside'\n"
            "-OLD = 1\n"
            "+# comment with \"\"\" triple quotes\n"
            " categories = (\n"
            f"+{todo_entry}\n"
            "\\ No newline at end of file\n"
            f"+{unimpl_entry}\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "pkg").mkdir()
            (root / "pkg" / "diag.py").write_text(catalog, encoding="utf-8")
            self.assertEqual(scan_diff_for_production_stubs(tracked, worktree_path=root), [])
            shifted = tracked.replace("@@ -1,3 +1,4 @@", "@@ -1,3 +2,4 @@")
            self.assertEqual(len(scan_diff_for_production_stubs(shifted, worktree_path=root)), 2)
            self.assertEqual(len(scan_diff_for_production_stubs(tracked.replace("@@ -1,3 +1,4 @@", "@@ nope @@"), worktree_path=root)), 2)

        # With head_sha the committed blob decides, never a dirty working-tree file.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            git = ["git", "-C", str(root), "-c", "user.name=Factory Test", "-c", "user.email=factory@example.test"]
            subprocess.run(["git", "init", "-q", "-b", "master", str(root)], check=True, capture_output=True)
            (root / "pkg").mkdir()
            (root / "pkg" / "diag.py").write_text(catalog, encoding="utf-8")
            subprocess.run([*git, "add", "."], check=True, capture_output=True)
            subprocess.run([*git, "commit", "-q", "-m", "catalog"], check=True, capture_output=True)
            good_sha = subprocess.run([*git, "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
            (root / "pkg" / "diag.py").write_text(poisoned, encoding="utf-8")  # dirty working tree
            diff = diff_of("pkg/diag.py", catalog, 4, 2)
            self.assertEqual(scan_diff_for_production_stubs(diff, worktree_path=root, head_sha=good_sha), [])
            self.assertEqual(len(scan_diff_for_production_stubs(diff, worktree_path=root)), 2)
            self.assertEqual(len(scan_diff_for_production_stubs(diff, worktree_path=root, head_sha="0" * 40)), 2)
            self.assertEqual(len(scan_diff_for_production_stubs(diff, worktree_path=root, head_sha="--version")), 2)
            subprocess.run([*git, "add", "."], check=True, capture_output=True)
            subprocess.run([*git, "commit", "-q", "-m", "poisoned"], check=True, capture_output=True)
            bad_sha = subprocess.run([*git, "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
            (root / "pkg" / "diag.py").write_text(catalog, encoding="utf-8")  # clean dirty file must not rescue it
            self.assertEqual(len(scan_diff_for_production_stubs(diff_of("pkg/diag.py", poisoned, 4, 2), worktree_path=root, head_sha=bad_sha)), 2)

    def test_end_to_end_web_approval_real_git_worker_cold_review_and_batch_land(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, origin, _base_sha = _init_git_repo_with_origin(root)

            # Real Python worker script that reads brief from stdin, edits app.py in worktree, and commits
            worker_script = root / "fake_worker.py"
            worker_script.write_text(
                "\n".join(
                    [
                        "import pathlib, subprocess, sys",
                        "wt = pathlib.Path(sys.argv[1])",
                        "brief = sys.stdin.read()",
                        "assert 'BEGIN APPROVED ACCEPTANCE SPEC' in brief",
                        "(wt / 'app.py').write_text('def greeting(name: str) -> str:\\n    return f\"hello {name}\"\\n', encoding='utf-8')",
                        "subprocess.run(['git', '-C', str(wt), 'add', 'app.py'], check=True)",
                        "subprocess.run(['git', '-C', str(wt), 'commit', '-m', 'implement greeting'], check=True)",
                        "print('Finished `dev` profile in 1.25s job-11111111-2222-3333-4444-555555555555')",
                    ]
                ),
                encoding="utf-8",
            )
            # Cold cross-vendor reviewer script returning strict JSON verdict
            reviewer_script = root / "fake_reviewer.py"
            reviewer_script.write_text(
                "\n".join(
                    [
                        "import json, re, sys",
                        "prompt = sys.stdin.read()",
                        "assert 'def greeting' in prompt",
                        f"token = re.search({PATCH_RE.pattern!r}, prompt)[1]",
                        "print(json.dumps({'verdict': 'approve', 'rejection_reason': 'none', 'notes': 'app.py matches spec cleanly.', 'reviewed_patch': token}))",
                    ]
                ),
                encoding="utf-8",
            )
            # Fast gate script emitting push-gate step timings
            gate_script = root / "fake_gate.py"
            gate_script.write_text(
                "import sys\nprint('[push-gate] plan-reviews PASS (0.4s)')\nprint('[push-gate] unit-tests PASS (1.2s)')\nsys.exit(0)\n",
                encoding="utf-8",
            )

            state_root = root / "state"
            worker_cmd = (sys.executable, "-B", str(worker_script), "{worktree}")
            reviewer_cmd = (sys.executable, "-B", str(reviewer_script), "{worktree}")
            cfg = FactoryConfig(
                state_db_path=state_root / "factory.sqlite3",
                worktrees_root=state_root / "worktrees",
                score_gaps_dir=state_root / "gaps",
                repo_root=repo,
                runs_dir=state_root / "runs",
                fetch_origin_on_worktree_setup=True,
                pools={
                    "codex": PoolConfig("codex", cancelling=False, reset_window_hours=5.0, max_slots=6),
                    "agy": PoolConfig("agy", cancelling=False, reset_window_hours=5.0, max_slots=6),
                },
                worker_commands={"codex": worker_cmd, "agy": worker_cmd},
                reviewer_commands={"codex": reviewer_cmd, "agy": reviewer_cmd},
            )

            # Wildcard bind is mechanically refused
            with self.assertRaises(ValueError):
                validate_bind_host("0.0.0.0")

            store = FactoryStore(cfg.state_db_path)
            try:
                store.upsert_item(
                    "factory-job-01",
                    "Add greeting helper",
                    tier=2,
                    on_milestone=True,
                    estimated_hours=2.0,
                )
                draft = validate_acceptance_spec(_python_spec_text("factory-job-01"))
                store.attach_spec(draft)
            finally:
                store.close()

            server = create_web_server(cfg, host="127.0.0.1", port=0)
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
                conn.request("GET", "/")
                resp = conn.getresponse()
                home_html = resp.read().decode("utf-8")
                self.assertEqual(resp.status, 200)
                self.assertNotIn("<form", home_html)

                # Web UI is strictly read-only: POST /action/approve returns 405 Method Not Allowed
                conn.request(
                    "POST",
                    "/action/approve",
                    body=urlencode({"item": "factory-job-01"}),
                    headers={"Content-Type": "application/x-www-form-urlencoded"},
                )
                r405 = conn.getresponse()
                r405.read()
                self.assertEqual(r405.status, 405)

                # Approve spec via FactoryStore (agy / CLI channel)!
                s_app = FactoryStore(cfg.state_db_path)
                try:
                    s_app.approve_spec("factory-job-01", "Doug")
                finally:
                    s_app.close()

                # Tick 1: Dispatches real worker in linked git worktree!
                store = FactoryStore(cfg.state_db_path)
                try:
                    disp = Dispatcher(cfg, store)
                    t1 = disp.tick()
                    self.assertEqual(len(t1.dispatched), 1)
                finally:
                    store.close()

                # Wait for real setsid child to write exit.json
                run_id = t1.dispatched[0]
                exit_file = cfg.effective_runs_dir / run_id / "exit.json"
                deadline = time.time() + 10.0
                while time.time() < deadline and not exit_file.is_file():
                    time.sleep(0.05)
                self.assertTrue(exit_file.is_file())
                time.sleep(0.1)

                # Tick 2: Reaps finished worker, runs cold cross-vendor diff review, transitions to ready_to_land
                store = FactoryStore(cfg.state_db_path)
                try:
                    disp = Dispatcher(cfg, store)
                    gate_fn = build_real_merge_and_gate_fn(
                        cfg,
                        store,
                        gate_cmd=(sys.executable, "-B", str(gate_script)),
                    )
                    t2 = disp.tick(merge_and_gate_fn=gate_fn)
                    self.assertEqual(len(t2.reaped), 1)
                    self.assertEqual(t2.reaped[0]["review_verdict"], "approve")
                    self.assertIsNotNone(t2.land_outcome)
                    self.assertTrue(t2.land_outcome.landed)
                    self.assertEqual(store.get_item("factory-job-01").status, "landed")

                    # Verify minted plan review & code landed on bare origin/master!
                    origin_files = subprocess.run(
                        ["git", "--git-dir", str(origin), "ls-tree", "-r", "--name-only", "master"],
                        check=True,
                        capture_output=True,
                        text=True,
                    ).stdout.splitlines()
                    self.assertIn("docs/plan-reviews/factory-job-01.md", origin_files)
                    self.assertIn("app.py", origin_files)
                finally:
                    store.close()

                # Verify all 4 mobile UI tabs and /api/status reflect landed run + telemetry
                for route in ("/", "/moving", "/specs", "/decisions", "/builds", "/telemetry", "/milestone", "/api/status", "/api/builds", "/api/health"):
                    conn.request("GET", route)
                    r = conn.getresponse()
                    body = r.read().decode("utf-8")
                    self.assertEqual(r.status, 200, route)
                    if route == "/moving":
                        self.assertIn('/item/factory-job-01', body)
                    if route == "/telemetry":
                        self.assertIn(f'/run/{run_id}', body)
                    if route == "/api/status":
                        status_json = json.loads(body)
                        self.assertEqual(status_json["telemetry"]["approved_reviews"], 1)
                        self.assertEqual(status_json["telemetry"]["remaining_milestone_items"], 0)
                        self.assertEqual(status_json["telemetry"]["scaled_milestone_eta_hours"], 0.0)
                        self.assertGreaterEqual(len(status_json["telemetry"]["phase_breakdown"]), 3)
                        self.assertEqual(len(status_json["recent_landings"]), 1)

                # Verify clickable /item/<id>, /run/<id>, /api/item/<id>, /api/run/<id>, and security guards
                for detail_route, marker in (
                    ("/item/factory-job-01", "Sealed Acceptance Spec"),
                    (f"/run/{run_id}", "Sealed Worker Brief"),
                    ("/api/item/factory-job-01", '"melody_class"'),
                    (f"/api/run/{run_id}", '"phase_spans"'),
                ):
                    conn.request("GET", detail_route)
                    rd = conn.getresponse()
                    dbody = rd.read().decode("utf-8")
                    self.assertEqual(rd.status, 200, detail_route)
                    self.assertIn(marker, dbody)

                conn.request("GET", "/item/nonexistent-item")
                r404 = conn.getresponse()
                r404.read()
                self.assertEqual(r404.status, 404)

                # Verify read-only item detail page has zero <form> elements and POST /action/comment returns 405
                conn.request("GET", "/item/factory-job-01")
                r_det_ro = conn.getresponse()
                self.assertNotIn("<form", r_det_ro.read().decode("utf-8"))
                conn.request(
                    "POST",
                    "/action/comment",
                    body=urlencode({"item": "factory-job-01", "feedback": "Blocked"}),
                    headers={"Content-Type": "application/x-www-form-urlencoded"},
                )
                r_c405 = conn.getresponse()
                r_c405.read()
                self.assertEqual(r_c405.status, 405)
                conn.close()
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=5)

    def test_native_rust_stub_analyzer_decides_rust_macros_and_fails_closed(self) -> None:
        path = "src/lib.rs"
        clean = {"files": {path: {"ok": True, "findings": []}}}

        def answer(*findings: dict[str, object]) -> dict[str, object]:
            return {"files": {path: {"ok": True, "findings": list(findings)}}}

        def scan(source, added, response=None, *, first=1, write=True, tree=True, cmd=None, **fake):
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                if write:
                    (root / "src").mkdir()
                    (root / path).write_bytes(source.encode())
                argv = cmd or _fake_rust_analyzer(root, response, **fake)
                hits = scan_diff_for_production_stubs(
                    _rs_diff(path, source, added, first), worktree_path=root if tree else None, rust_stub_analyzer_cmd=argv
                )
                log = root / "calls.jsonl"
                return hits, [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

        prod = "pub fn prod() {\n    todo!()\n}\n"
        # 1. A test-module edit under a hunk header that does not name #[cfg(test)]: heuristic flags it, the analyzer clears it.
        in_tests = "pub fn real() {}\n#[cfg(test)]\nmod tests {\n    #[test]\n    fn t() {\n        todo!();\n    }\n}\n"
        self.assertEqual(len(scan(in_tests, {6}, clean, tree=False)[0]), 1)
        hits, calls = scan(in_tests, {6}, clean)
        self.assertEqual((hits, len(calls)), ([], 1))
        self.assertEqual(calls[0]["files"][0], {"path": path, "source": in_tests})
        # 2. A production macro on an added line is flagged once; findings on context lines are ignored.
        pre_existing = "pub fn old() { todo!() }\n" + prod
        hits, _ = scan(pre_existing, {2, 3, 4}, answer({"line": 1, "kind": "todo"}, {"line": 3, "kind": "todo", "text": "todo!()"}))
        self.assertEqual(hits, [f"{path}:3: production todo!() macro in added line `todo!()`"])
        # Two files, one batched call.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "src").mkdir()
            for name in ("lib", "other"):
                (root / f"src/{name}.rs").write_text(prod)
            both = {f"src/{n}.rs": {"ok": True, "findings": [{"line": 2, "kind": "unimplemented"}] if n == "other" else []} for n in ("lib", "other")}
            diff = _rs_diff("src/lib.rs", prod, {1, 2, 3}) + _rs_diff("src/other.rs", prod, {1, 2, 3})
            hits = scan_diff_for_production_stubs(diff, worktree_path=root, rust_stub_analyzer_cmd=_fake_rust_analyzer(root, {"files": both}))
            self.assertEqual(hits, ["src/other.rs:2: production unimplemented!() macro in added line `todo!()`"])
            self.assertEqual([[f["path"] for f in c["files"]] for c in map(json.loads, (root / "calls.jsonl").read_text().splitlines())], [["src/lib.rs", "src/other.rs"]])
        # 3. `/*` then `// */ code`: the `//` line is real code, so the analyzer must still see it.
        block = "/*\n// */ pub fn prod() { todo!(); }\n"
        self.assertEqual(scan(block, {1, 2}, clean, tree=False)[0], [])
        hits, calls = scan(block, {1, 2}, answer({"line": 2, "kind": "todo"}))
        self.assertEqual((hits, len(calls)), ([f"{path}:2: production todo!() macro in added line `// */ pub fn prod() {{ todo!(); }}`"], 1))
        spaced = "pub fn prod() {\n    todo !()\n}\n"
        self.assertEqual(len(scan(spaced, {1, 2, 3}, answer({"line": 2, "kind": "todo"}))[0]), 1)
        # 4. Non-macro patterns never defer to the analyzer.
        runner = 'pub fn prod() {\n    let p = "/bin/' + 'true";\n    let s = "todo!()";\n}\n'
        hits, _ = scan(runner, {1, 2, 3, 4}, clean)
        self.assertEqual(len(hits), 1)
        self.assertIn("stub /bin/true or /bin/false runner command", hits[0])
        # 5. Every analyzer, response, or source problem fails closed (and the analyzer is not even run for a bad source).
        entry = lambda **kw: {"files": {path: kw}}  # noqa: E731
        bad_line = lambda line, kind="todo": answer({"line": line, "kind": kind})  # noqa: E731
        cases = [
            ("exit code", prod, dict(response=clean, code=3)),
            ("malformed json", prod, dict(raw="not json")),
            ("non-dict root", prod, dict(raw="[]")),
            ("no files map", prod, dict(raw="{}")),
            ("path missing", prod, dict(response={"files": {}})),
            ("parse error", prod, dict(response=entry(ok=False, error="parse error: boom"))),
            ("ok not true", prod, dict(response=entry(ok=1, findings=[]))),
            ("findings not list", prod, dict(response=entry(ok=True, findings={}))),
            ("non-dict finding", prod, dict(response=answer(1))),
            ("string line", prod, dict(response=bad_line("2"))),
            ("bool line", prod, dict(response=bad_line(True))),
            ("zero line", prod, dict(response=bad_line(0))),
            ("negative line", prod, dict(response=bad_line(-1))),
            ("unknown kind", prod, dict(response=bad_line(2, "panic"))),
            ("unhashable kind", prod, dict(response=bad_line(2, []))),
            ("unrunnable command", prod, dict(response=clean, cmd=("/nonexistent/rust-stub-analyzer",))),
            ("missing candidate", prod, dict(response=clean, write=False, calls=0)),
            ("shifted hunk", prod, dict(response=clean, first=2, added={1, 2}, calls=0)),
            ("hunk past end of file", prod, dict(response=clean, first=3, added={2, 3}, calls=0)),
            ("unparseable hunk header", prod, dict(response=clean, first="x", calls=0)),
            ("carriage return", prod.replace("\n", "\r\n"), dict(response=clean, added={2, 3}, calls=0)),
            ("form feed", prod.replace("{\n", "{\x0c\n"), dict(response=clean, added={2, 3}, calls=0)),
        ]
        for name, source, kwargs in cases:
            with self.subTest(name):
                expected_calls, added = kwargs.pop("calls", None), kwargs.pop("added", {1, 2, 3})
                hits, calls = scan(source, added, **kwargs)
                self.assertTrue(any("native rust stub analyzer" in h for h in hits), hits)
                self.assertTrue(any("production todo!() macro" in h for h in hits), hits)
                if expected_calls is not None:
                    self.assertEqual(len(calls), expected_calls)
        self.assertIn("parse error: boom", scan(prod, {1, 2, 3}, entry(ok=False, error="parse error: boom"))[0][0])
        # Without a worktree the regex scan still flags, and an empty command leaves behavior unchanged.
        self.assertEqual(scan(prod, {1, 2, 3}, clean, tree=False)[0], [f"{path}: production todo!() macro in added line `todo!()`"])
        self.assertEqual(scan_diff_for_production_stubs(_rs_diff(path, prod, {1, 2, 3}), worktree_path=Path("/nonexistent")), [f"{path}: production todo!() macro in added line `todo!()`"])

    def test_load_config_parses_rust_stub_analyzer_cmd(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            base = {
                "repo_root": str(root), "state_db_path": str(root / "state.db"), "pools": {"codex": {}},
                "model_cli_ids": {"astra": "m"}, "class_routing": {"architectural_design": ["codex:astra:high"]},
                "worker_commands": {"codex": ["codex", "-m", "{model}"]},
            }

            def load(**extra: object) -> FactoryConfig:
                (root / "factory.json").write_text(json.dumps({**base, **extra}))
                return load_config(root / "factory.json")

            self.assertEqual(load().rust_stub_analyzer_cmd, ())
            self.assertEqual(load(rust_stub_analyzer_cmd=["python3", "/path/to/tool.py"]).rust_stub_analyzer_cmd, ("python3", "/path/to/tool.py"))
            for bad in ("python3", [""], ["python3", 7], {"cmd": "x"}):
                with self.subTest(bad), self.assertRaises(ValueError):
                    load(rust_stub_analyzer_cmd=bad)

    def test_reviewer_regressions_cfg_test_hunk_reset_comment_transitions_dns_rebind_and_batch_isolation(self) -> None:
        # 1. .rs.txt template classified as rust, not wildcard .txt
        self.assertEqual(classify_repo_path_languages("open/melody-score-package/src/tpl.rs.txt"), {"rust"})

        # 2. Inline #[cfg(test)] exempted in hunk 1, while hunk 2 resets and catches production todo!()
        rust_diff = "\n".join(
            [
                "diff --git a/open/foo/src/lib.rs b/open/foo/src/lib.rs",
                "+++ b/open/foo/src/lib.rs",
                "@@ -10,0 +11,4 @@ pub fn helper() {}",
                "+#[cfg(test)]",
                "+mod tests {",
                "+    fn t() { todo!() }",
                "+}",
                "@@ -50,0 +55,2 @@ pub fn real_prod() {",
                "+    todo!()",
                "+}",
            ]
        )
        hits = scan_diff_for_production_stubs(rust_diff)
        self.assertEqual(len(hits), 1)
        self.assertIn("todo!()", hits[0])

        # 3. validate_bind_host allows loopback & Tailscale CGNAT, rejects IPv6 unspecified & public WAN IPs
        self.assertEqual(validate_bind_host("127.0.0.1"), "127.0.0.1")
        self.assertEqual(validate_bind_host("100.100.1.2"), "100.100.1.2")
        for bad_host in ("0.0.0.0", "::", "0:0:0:0:0:0:0:0", "8.8.8.8", "example.com"):
            with self.assertRaises(ValueError):
                validate_bind_host(bad_host)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = FactoryConfig.default_for_root(root)
            store = FactoryStore(cfg.state_db_path)
            try:
                # 4. Mobile comment_on_item state transitions (unapproved spec -> paused_spec_feedback; paused_escalated -> queued)
                store.upsert_item("factory-spec-fb", "Spec feedback check", requires_spec=True)
                store.attach_spec(validate_acceptance_spec(_python_spec_text("factory-spec-fb")))
                store.comment_on_item("factory-spec-fb", "Doug", "Tighten non-goals")
                self.assertEqual(store.get_item("factory-spec-fb").status, "paused_spec_feedback")

                store.upsert_item("factory-esc-fb", "Escalated check", requires_spec=False)
                store.update_item_state("factory-esc-fb", status="paused_escalated", consecutive_failures=2)
                store.comment_on_item("factory-esc-fb", "Doug", "Use existing table")
                resumed = store.get_item("factory-esc-fb")
                self.assertEqual(resumed.status, "queued")
                self.assertEqual(resumed.consecutive_failures, 0)

                # 5. Batch-poisoning isolation: [clean_A, bad_B] lands clean_A and requeues only bad_B!
                disp = Dispatcher(cfg, store)
                for item_id in ("clean-a", "bad-b"):
                    store.upsert_item(item_id, item_id, requires_spec=False)
                    store.update_item_state(
                        item_id,
                        status="ready_to_land",
                        branch_ref=f"refs/heads/{item_id}",
                        head_sha="2" * 40,
                    )

                def _selective_gate(rows):
                    names = [r.item for r in rows]
                    if "bad-b" in names:
                        return (1, None, [], 0, 0)
                    return (0, "3" * 40, ["app.py"], 0, 5)

                outcome = disp.land_ready_batch(merge_and_gate_fn=_selective_gate)
                self.assertTrue(outcome.landed)
                self.assertEqual(outcome.items, ("clean-a",))
                self.assertEqual(store.get_item("clean-a").status, "landed")
                self.assertEqual(store.get_item("bad-b").status, "queued")
                self.assertEqual(store.get_item("bad-b").consecutive_failures, 1)

                # 6. REVIEW_ALIASES + delivery plan cell citation update
                cand = root / "cand"
                (cand / "dev" / "scripts").mkdir(parents=True, exist_ok=True)
                (cand / "dev" / "scripts" / "check-release-plan.py").write_text(
                    "def review_identity(item):\n    return {'R47-01.03': 'R47-06.04'}.get(item, item)\n",
                    encoding="utf-8",
                )
                self.assertEqual(review_stem_for_item("R47-01.03", cand), "R47-06.04")
                (cand / "docs").mkdir(parents=True, exist_ok=True)
                (cand / "docs" / "application-platform-delivery.md").write_text(
                    "| R5-99.01 | Tag filter | R5 | 1h | — | queued | — | notes |\n",
                    encoding="utf-8",
                )
                updated = _ensure_delivery_plan_citation(
                    cand,
                    item_id="R5-99.01",
                    review_stem="R5-99.01",
                    reviewer_label="codex-rev",
                    review_date="2026-12-02",
                )
                self.assertTrue(updated)
                self.assertIn(
                    "[codex-rev 2026-12-02](plan-reviews/R5-99.01.md)",
                    (cand / "docs" / "application-platform-delivery.md").read_text(encoding="utf-8"),
                )
            finally:
                store.close()

            # 7. DNS-rebinding Host header & cross-origin Origin rejection
            server = create_web_server(cfg, host="127.0.0.1", port=0)
            port = server.server_address[1]
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            try:
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                conn.request("GET", "/", headers={"Host": "evil.rebind.attacker"})
                r_rebind = conn.getresponse()
                r_rebind.read()
                self.assertEqual(r_rebind.status, 403)

                conn.request(
                    "POST",
                    "/action/approve",
                    body="item=x",
                    headers={
                        "Host": f"127.0.0.1:{port}",
                        "Origin": "https://evil.example",
                        "Content-Type": "application/x-www-form-urlencoded",
                    },
                )
                r_origin = conn.getresponse()
                r_origin.read()
                self.assertEqual(r_origin.status, 403)
                conn.close()
            finally:
                server.shutdown()
                server.server_close()
                t.join(timeout=5)

    def test_live_quota_scraping_retry_commit_preservation_and_deferred_check_sync(self) -> None:
        from factory.quota import collect_live_quotas
        from factory.worker import prepare_git_worktree

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, _origin, base_sha = _init_git_repo_with_origin(root)

            # 1. preserve_ahead_commits=True keeps round-1 committed HEAD and cleans untracked dirt!
            wt = root / "wt-retry"
            prepare_git_worktree(repo_root=repo, worktree_path=wt, branch_name="factory/retry", base_sha=base_sha)
            (wt / "app.py").write_text("VALUE = 42\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(wt), "add", "app.py"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(wt), "commit", "-m", "round 1 progress"], check=True, capture_output=True)
            r1_head = subprocess.run(["git", "-C", str(wt), "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
            (wt / "untracked.tmp").write_text("dirt\n", encoding="utf-8")

            prepare_git_worktree(
                repo_root=repo,
                worktree_path=wt,
                branch_name="factory/retry",
                base_sha=base_sha,
                preserve_ahead_commits=True,
            )
            r2_head = subprocess.run(["git", "-C", str(wt), "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
            self.assertEqual(r2_head, r1_head)
            self.assertFalse((wt / "untracked.tmp").exists())

            # 1b. Even when origin/master advances on an unrelated file, preserve_ahead_commits rebases Round-1 work onto new base_sha!
            (repo / "other.py").write_text("OTHER = 1\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "other.py"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-m", "sibling land"], check=True, capture_output=True)
            advanced_base = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
            prepare_git_worktree(
                repo_root=repo,
                worktree_path=wt,
                branch_name="factory/retry",
                base_sha=advanced_base,
                preserve_ahead_commits=True,
            )
            self.assertEqual((wt / "app.py").read_text(encoding="utf-8"), "VALUE = 42\n")
            self.assertEqual((wt / "other.py").read_text(encoding="utf-8"), "OTHER = 1\n")

            # 2. Live quota scraping from usage_history.tsv + Codex session JSONL (with expired secondary reset + 50% reserve vs cancelling=True)
            now_ts = 1_800_000_000.0
            tsv = root / "usage-history.tsv"
            tsv.write_text(
                f"{int(now_ts - 60)}\tagy\t40\t20\n"
                f"{int(now_ts - 60)}\tclaude\t80\t10\tDec 3, 3am\n",
                encoding="utf-8",
            )
            codex_main_dir = root / "codex-main"
            (codex_main_dir / "sessions").mkdir(parents=True)
            (codex_main_dir / "sessions" / "s1.jsonl").write_text(
                json.dumps(
                    {
                        "timestamp": "2026-12-02T16:00:00Z",
                        "payload": {
                            "rate_limits": {
                                "primary": {
                                    "used_percent": 30.0,
                                    "window_minutes": 10080,
                                    "resets_at": int(now_ts + 7200),
                                },
                                "secondary": {
                                    "used_percent": 99.5,
                                    "window_minutes": 300,
                                    "resets_at": int(now_ts - 10),
                                },
                            }
                        },
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            deferred_fail = root / "post-landing.failed"
            cfg = FactoryConfig(
                state_db_path=root / "state.sqlite3",
                worktrees_root=root / "wts",
                score_gaps_dir=root / "gaps",
                repo_root=repo,
                usage_history_tsv=tsv,
                deferred_failed_file=deferred_fail,
                fetch_origin_on_worktree_setup=False,
                pools={
                    "agy": PoolConfig("agy", usage_tsv_key="agy"),
                    "claude": PoolConfig("claude", usage_tsv_key="claude"),
                    "codex": PoolConfig("codex", session_dir=codex_main_dir, weekly_reserve_pct=50.0),
                    "codex2": PoolConfig("codex2", session_dir=codex_main_dir, cancelling=True, weekly_reserve_pct=50.0),
                },
            )
            store = FactoryStore(cfg.state_db_path)
            try:
                quotas = collect_live_quotas(cfg, store, now=now_ts)
                self.assertAlmostEqual(quotas["agy"].remaining_pct, 80.0)
                self.assertAlmostEqual(quotas["agy"].weekly_remaining_pct, 60.0)
                self.assertAlmostEqual(quotas["claude"].remaining_pct, 90.0)
                self.assertAlmostEqual(quotas["claude"].weekly_remaining_pct, 20.0)
                # Main codex: 30% used + 50% reserve => 20% effective weekly remaining
                self.assertAlmostEqual(quotas["codex"].weekly_remaining_pct, 20.0)
                # Cancelling codex2: ignores reserve => 70% remaining & scarcity_weight == 0.0!
                self.assertAlmostEqual(quotas["codex2"].weekly_remaining_pct, 70.0)
                self.assertEqual(quotas["codex2"].scarcity_weight(), 0.0)

                # 3. Deferred post-landing failure marker auto-pauses non-Tier-1 slots on tick() without duplicating alerts
                disp = Dispatcher(cfg, store)
                deferred_fail.write_text("failed range\n", encoding="utf-8")
                disp.tick(now=now_ts)
                disp.tick(now=now_ts + 10)
                self.assertFalse(disp.is_master_green())
                trips = [e for e in store.list_inbox_events(unresolved_only=True) if e["category"] == "budget_trip"]
                self.assertEqual(len(trips), 1)
                deferred_fail.unlink()
                disp.tick(now=now_ts + 20)
                self.assertTrue(disp.is_master_green())
                # Budget-trip inbox card automatically resolved once master recovers!
                trips_after = [e for e in store.list_inbox_events(unresolved_only=True) if e["category"] == "budget_trip"]
                self.assertEqual(len(trips_after), 0)
            finally:
                store.close()

    def test_model_card_ceilings_design_demotion_live_sqlite_roi_and_reclassify(self) -> None:
        from factory.bandit import (
            DEFAULT_MODEL_CARDS,
            ArmSpec,
            ModelCardSpec,
            build_arms_from_model_cards,
        )
        from factory.cli import main as cli_main
        from factory.spec import classify_melody_task
        from factory.web import build_status_payload, render_telemetry_tab

        # Use the preferred effort on each card. Limit core work to capable models.
        opus_card = ModelCardSpec(pool="claude", model="opus", supported_efforts=("high",), ceiling_tier=3)
        self.assertEqual(opus_card.card_key, "claude:opus")
        opus_arm = ArmSpec("single_module_rust", "opus", "high", "claude", tier=3)
        self.assertEqual(opus_arm.model, "opus")
        # Unsupported effort on a model card must still be rejected
        with self.assertRaises(ValueError):
            build_arms_from_model_cards(
                DEFAULT_MODEL_CARDS,
                {"mechanical_sync": ("agy:hydrogen:low",)},
            )

        compiled_arms = build_arms_from_model_cards(DEFAULT_MODEL_CARDS)
        mech_keys = {a.arm_key for a in compiled_arms if a.task_class == "mechanical_sync"}
        self.assertIn("mechanical_sync:astra:xhigh:codex", mech_keys)
        self.assertIn("mechanical_sync:fable:xhigh:claude", mech_keys)
        k3_models = {a.model for a in compiled_arms if a.task_class == "compiler_k3_core"}
        self.assertEqual(
            k3_models,
            {"astra", "opus", "fable", "carbon"},
        )

        # 2. Design routing & design-resolved build demotion
        self.assertEqual(
            classify_melody_task(title="Add tag badge to post header", stage="design"),
            "scoped_spec_draft",
        )
        self.assertEqual(
            classify_melody_task(
                title="Gate-1 SCDE1 durable format and crash recovery boundary",
                stage="design",
            ),
            "architectural_design",
        )
        score_view_spec = (
            "item: R5-80.01\nallowed_languages: score\n## Outcome\nRender header.\n"
            "## Non-goals\n- None.\n## Sketch\n```score\nview Header() { <web.Text value=\"hi\" /> }\n```\n"
        )
        self.assertEqual(
            classify_melody_task(spec_text=score_view_spec, allowed_languages=("score",)),
            "score_ui",
        )
        k3_spec = "\n".join(
            [
                "item: R47-99.01",
                "allowed_languages: rust",
                "## Outcome",
                "Preserve canonical lowering invariant in open/melody-score/src/canonical/check.rs.",
                "Add one focused regression test.",
                "## Non-goals",
                "- No CLI changes.",
                "- No grammar changes.",
                "- No format changes.",
                "## Sketch",
                "```rust",
                "// check canonical diagnostic span",
                "// verify error path",
                "// assert clean exit",
                "// focused unit test",
                "```",
            ]
        )
        self.assertEqual(classify_melody_task(spec_text=k3_spec, allowed_languages=("rust",)), "compiler_k3_core")
        resolved_design = (
            "Resolved design: edit `open/melody-score/src/canonical/check.rs` inside "
            "`pub fn check_package_entry` to return the existing span."
        )
        self.assertEqual(
            classify_melody_task(
                spec_text=k3_spec,
                design_text=resolved_design,
                allowed_languages=("rust",),
            ),
            "single_module_rust",
        )

        # 3. Live SQLite GROUP BY ROI, CLI model+effort resolution, zero-rebuild reclassify, and diff calibration
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = FactoryConfig(
                state_db_path=root / "factory.sqlite3",
                worktrees_root=root / "wts",
                score_gaps_dir=root / "gaps",
                repo_root=root,
                fetch_origin_on_worktree_setup=False,
                pools={
                    "codex": PoolConfig("codex"),
                    "claude": PoolConfig("claude"),
                    "agy": PoolConfig("agy"),
                },
                model_cli_ids={
                    "neon": "gemini-4-neon-high",
                    "neon:medium": "gemini-4-neon-medium",
                    "astra": "gpt-6.2-astra",
                    "fable": "fable",
                },
            )
            self.assertEqual(cfg.resolve_cli_model("neon", "medium"), "gemini-4-neon-medium")
            self.assertEqual(cfg.resolve_cli_model("neon", "high"), "gemini-4-neon-high")

            store = FactoryStore(cfg.state_db_path)
            try:
                # Design-stage item dispatches without needing an already-approved spec
                store.upsert_item(
                    "R5-88.01",
                    "Gate-1 crash recovery design",
                    pipeline_stage="design",
                    requires_spec=True,
                )
                self.assertEqual(store.get_item("R5-88.01").task_class, "architectural_design")
                disp = Dispatcher(cfg, store)
                quotas = {
                    "codex": PoolQuotaSnapshot("codex", 85.0, 4.0),
                    "claude": PoolQuotaSnapshot("claude", 90.0, 4.0),
                    "agy": PoolQuotaSnapshot("agy", 85.0, 4.0),
                }
                eligible_design = disp.select_dispatchable_items(quotas=quotas)
                self.assertEqual([r.item for r in eligible_design], ["R5-88.01"])

                # Build item starts as compiler_k3_core, records a live run + a SIGKILL(137) run,
                # then attaches design + reclassifies -> live ROI immediately regroups to single_module_rust!
                store.upsert_item("R47-99.01", "Canonical span check", requires_spec=True)
                store.attach_spec(validate_acceptance_spec(k3_spec, approved_by="Doug"))
                self.assertEqual(store.get_item("R47-99.01").task_class, "compiler_k3_core")

                store.record_run_start(
                    run_id="r-kill",
                    item="R47-99.01",
                    worktree_slug="r47-99-01",
                    round_number=1,
                    arm_key="compiler_k3_core:astra:high:codex",
                    pid=9001,
                    pgid=9001,
                    model="astra",
                    effort="high",
                    pool="codex",
                    now=100.0,
                )
                store.finish_run_record("r-kill", status="failed", exit_code=137, now=120.0)

                store.record_run_start(
                    run_id="r-pass",
                    item="R47-99.01",
                    worktree_slug="r47-99-01",
                    round_number=1,
                    arm_key="compiler_k3_core:fable:low:claude",
                    pid=9002,
                    pgid=9002,
                    model="fable",
                    effort="low",
                    pool="claude",
                    now=200.0,
                )
                store.finish_run_record(
                    "r-pass",
                    status="succeeded",
                    exit_code=0,
                    head_sha="a" * 40,
                    quota_delta_pct=0.8,
                    changed_files_count=3,
                    changed_crates_count=2,
                    now=380.0,
                )

                telem_before = Dispatcher(cfg, store).telemetry_report()
                self.assertIn("compiler_k3_core", telem_before.roi_by_class)
                # SIGKILL (137) was excluded from live stats -> only fable+low (100% pass) appears!
                self.assertEqual(len(telem_before.roi_by_class["compiler_k3_core"]), 1)
                self.assertEqual(telem_before.roi_by_class["compiler_k3_core"][0].model, "fable")
                self.assertEqual(telem_before.roi_by_class["compiler_k3_core"][0].effort, "low")
                self.assertEqual(telem_before.roi_by_class["compiler_k3_core"][0].measured_pass_rate, 1.0)

                # Attach resolved design & run CLI reclassify -> historical run immediately regroups!
                store.update_item_state("R47-99.01", status="queued", round_count=0)
                design_file = root / "design.md"
                design_file.write_text(resolved_design + "\n", encoding="utf-8")
                self.assertEqual(
                    cli_main(
                        [
                            "--state-db",
                            str(cfg.state_db_path),
                            "attach-design",
                            "--item",
                            "R47-99.01",
                            "--design-file",
                            str(design_file),
                            "--approved-by",
                            "Doug",
                        ]
                    ),
                    0,
                )
                # Legacy item with 'standard' class gets re-labeled by CLI `reclassify` too
                store.upsert_item("R5-77.01", "Legacy item", task_class="standard", requires_spec=False)
                self.assertEqual(
                    cli_main(["--state-db", str(cfg.state_db_path), "reclassify"]),
                    0,
                )
                self.assertEqual(store.get_item("R5-77.01").task_class, "single_module_rust")

                telem_after = Dispatcher(cfg, store).telemetry_report()
                self.assertNotIn("compiler_k3_core", telem_after.roi_by_class)
                self.assertIn("single_module_rust", telem_after.roi_by_class)
                self.assertEqual(telem_after.roi_by_class["single_module_rust"][0].model, "fable")
                # Changed 2 crates under single_module_rust -> calibration flags scope drift!
                self.assertEqual(len(telem_after.class_calibration), 1)
                self.assertTrue(telem_after.class_calibration[0]["scope_drift_flagged"])

                html_tab = render_telemetry_tab(build_status_payload(cfg, store))
                self.assertIn("What we’ve learned", html_tab)
                self.assertIn("Results by kind of work", html_tab)
                self.assertIn("Fable · low reasoning", html_tab)
                self.assertIn("Classifier vs Landed Diff Calibration", html_tab)
            finally:
                store.close()

    def test_design_stage_end_to_end_weighted_stats_non_goals_and_exhaustion_guards(self) -> None:
        from factory.bandit import ArmSpec, BanditRouter
        from factory.spec import classify_melody_task

        # 1. `## Non-goals` negations never trigger false-positive upward escalation
        ui_with_nongoals = "\n".join(
            [
                "item: R5-81.01",
                "allowed_languages: score",
                "## Outcome",
                "Render tag chip badge on post list.",
                "## Non-goals",
                "- No backend workflow, model, or reaction changes.",
                "- No WAL or recovery changes.",
                "## Sketch",
                "```score",
                "view Badge(label: text) { <web.Text value={label} /> }",
                "```",
            ]
        )
        self.assertEqual(
            classify_melody_task(spec_text=ui_with_nongoals, allowed_languages=("score",)),
            "score_ui",
        )
        rust_with_nongoals = "\n".join(
            [
                "item: R47-81.01",
                "allowed_languages: rust",
                "## Outcome",
                "Format error message in open/melody-local-io/src/lib.rs.",
                "## Non-goals",
                "- No relational_dataflow_k3, WAL, or crash recovery changes.",
                "## Sketch",
                "```rust",
                "pub fn fmt_err() {}",
                "```",
            ]
        )
        self.assertEqual(
            classify_melody_task(spec_text=rust_with_nongoals, allowed_languages=("rust",)),
            "single_module_rust",
        )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 2. Explicit `[[arms]]` still enforces model-card supported_efforts!
            with self.assertRaises(ValueError):
                FactoryConfig(
                    state_db_path=root / "bad.sqlite3",
                    worktrees_root=root / "wt",
                    score_gaps_dir=root / "gaps",
                    arms=(ArmSpec("compiler_k3_core", "hydrogen", "low", "agy", tier=1),),
                )

            # 3. Full `pipeline_stage="design"` -> `design_review` -> `build` (gated on requires_spec!)
            repo, origin, _base_sha = _init_git_repo_with_origin(root)
            worker_script = root / "stage_worker.py"
            worker_script.write_text(
                "\n".join(
                    [
                        "import pathlib, subprocess, sys",
                        "wt = pathlib.Path(sys.argv[1])",
                        "brief = sys.stdin.read()",
                        "if 'role: architect_design' in brief:",
                        "    d = wt / 'docs' / 'designs'",
                        "    d.mkdir(parents=True, exist_ok=True)",
                        "    (d / 'r47-55-01.md').write_text('Target `app.py` with `def solved(): return 7`.\\n', encoding='utf-8')",
                        "    subprocess.run(['git', '-C', str(wt), 'add', '.'], check=True)",
                        "    subprocess.run(['git', '-C', str(wt), 'commit', '-m', 'design doc'], check=True)",
                        "else:",
                        "    assert 'BEGIN APPROVED DESIGN' in brief",
                        "    (wt / 'app.py').write_text('def solved() -> int:\\n    return 7\\n', encoding='utf-8')",
                        "    subprocess.run(['git', '-C', str(wt), 'add', 'app.py'], check=True)",
                        "    subprocess.run(['git', '-C', str(wt), 'commit', '-m', 'build app'], check=True)",
                    ]
                ),
                encoding="utf-8",
            )
            gate_script = root / "ok_gate.py"
            gate_script.write_text("import sys; sys.exit(0)\n", encoding="utf-8")
            worker_cmd = (sys.executable, "-B", str(worker_script), "{worktree}")

            cfg = FactoryConfig(
                state_db_path=root / "state" / "factory.sqlite3",
                worktrees_root=root / "state" / "wts",
                score_gaps_dir=root / "state" / "gaps",
                repo_root=repo,
                runs_dir=root / "state" / "runs",
                fetch_origin_on_worktree_setup=True,
                pools={
                    "codex": PoolConfig("codex"),
                    "agy": PoolConfig("agy"),
                },
                worker_commands={"codex": worker_cmd, "agy": worker_cmd},
            )
            store = FactoryStore(cfg.state_db_path)
            try:
                store.upsert_item(
                    "R47-55.01",
                    "Gate-1 crash recovery design then python helper",
                    pipeline_stage="design",
                    requires_spec=True,
                )
                # Draft 1 spec (unapproved!)
                store.attach_spec(validate_acceptance_spec(_python_spec_text("R47-55.01")))
                self.assertEqual(store.get_item("R47-55.01").task_class, "architectural_design")

                disp = Dispatcher(cfg, store)
                # Exhausted pools -> select_dispatchable_items cleanly returns [] instead of crashing!
                exhausted_q = {
                    "codex": PoolQuotaSnapshot("codex", 0.0, 4.0),
                    "agy": PoolQuotaSnapshot("agy", 0.0, 4.0),
                }
                self.assertEqual(disp.select_dispatchable_items(quotas=exhausted_q), [])

                healthy_q = {
                    "codex": PoolQuotaSnapshot("codex", 90.0, 4.0),
                    "agy": PoolQuotaSnapshot("agy", 90.0, 4.0),
                }
                t_design = disp.tick(quotas=healthy_q)
                self.assertEqual(len(t_design.dispatched), 1)
                d_run_id = t_design.dispatched[0]
                d_exit = cfg.effective_runs_dir / d_run_id / "exit.json"
                deadline = time.time() + 10.0
                while time.time() < deadline and not d_exit.is_file():
                    time.sleep(0.05)
                time.sleep(0.05)

                # A review outage retains this candidate and round without launching implementation.
                def _flaky_rev(_p, _i, _u):
                    raise RuntimeError("transient reviewer timeout")

                t_flaky = disp.tick(quotas=healthy_q, reviewer_fn=_flaky_rev)
                self.assertEqual(t_flaky.reaped[0]["state"], "reviewing")
                self.assertEqual(t_flaky.dispatched, ())
                self.assertEqual(store.get_item("R47-55.01").round_count, 1)
                self.assertEqual(store.get_item("R47-55.01").consecutive_failures, 0)
                self.assertEqual([r["run_id"] for r in store.list_active_runs()], [d_run_id])
                pinned_head = store.get_run(d_run_id)["head_sha"]
                self.assertTrue(pinned_head)
                second_timeout = disp.tick(quotas=healthy_q, reviewer_fn=_flaky_rev)
                self.assertEqual(second_timeout.dispatched, ())
                self.assertEqual(store.get_run(d_run_id)["head_sha"], pinned_head)
                self.assertEqual(len([p for p in store.list_phase_spans(run_id=d_run_id)
                    if p["phase"] == "worker_exec"]), 1)

                # Now design review approves -> advances to pipeline_stage='build', demotes task_class
                # to single_module_rust, and DOES NOT land or dispatch build until Doug approves spec!
                t_design_done = disp.tick(
                    quotas=healthy_q,
                    reviewer_fn=lambda _p, _i, _u: '{"verdict":"approve","rejection_reason":"none","notes":"solid design"}',
                )
                self.assertIsNone(t_design_done.land_outcome)
                self.assertEqual(t_design_done.dispatched, ())
                after_design = store.get_item("R47-55.01")
                self.assertEqual(after_design.pipeline_stage, "build")
                self.assertEqual(after_design.status, "queued")
                self.assertEqual(after_design.round_count, 0)
                self.assertEqual(after_design.task_class, "single_module_rust")
                self.assertIn("def solved()", after_design.design_text or "")

                # Approve spec -> next tick dispatches build, then next tick reviews & lands!
                store.approve_spec("R47-55.01", "Doug")
                t_build = disp.tick(quotas=healthy_q)
                self.assertEqual(len(t_build.dispatched), 1)
                b_run = t_build.dispatched[0]
                b_exit = cfg.effective_runs_dir / b_run / "exit.json"
                deadline2 = time.time() + 10.0
                while time.time() < deadline2 and not b_exit.is_file():
                    time.sleep(0.05)
                time.sleep(0.05)

                gate_fn = build_real_merge_and_gate_fn(
                    cfg,
                    store,
                    gate_cmd=(sys.executable, "-B", str(gate_script)),
                )
                t_land = disp.tick(
                    quotas=healthy_q,
                    reviewer_fn=lambda _p, _i, _u: '{"verdict":"approve","rejection_reason":"none","notes":"clean build"}',
                    merge_and_gate_fn=gate_fn,
                )
                self.assertTrue(t_land.land_outcome.landed)
                self.assertEqual(store.get_item("R47-55.01").status, "landed")

                # 4. Weighted averages, neon-medium alias extraction, gate-failure run flip, and custom router preservation
                store.upsert_item("W-1", "Weighted 1", task_class="standard", requires_spec=False)
                store.upsert_item("W-2", "Weighted 2", task_class="single_module_rust", requires_spec=False)
                store.record_run_start(
                    run_id="w-r1", item="W-1", worktree_slug="w1", round_number=1,
                    arm_key="standard:neon:medium:agy-iso", pid=81, pgid=81,
                    model="gemini-4-neon-medium", effort="", pool="agy-iso", now=10.0,
                )
                store.finish_run_record("w-r1", status="succeeded", exit_code=0, quota_delta_pct=2.0, now=70.0)
                store.record_run_start(
                    run_id="w-r2", item="W-2", worktree_slug="w2", round_number=1,
                    arm_key="single_module_rust:neon:medium:agy-iso", pid=82, pgid=82,
                    model="neon", effort="medium", pool="agy-iso", now=10.0,
                )
                store.finish_run_record("w-r2", status="succeeded", exit_code=0, quota_delta_pct=6.0, now=190.0)
                # Push-gate failure on W-2 flips w-r2 from succeeded -> failed!
                store.update_item_state("W-2", status="ready_to_land", branch_ref="refs/heads/w2", head_sha="c" * 40)
                disp.land_ready_batch(merge_and_gate_fn=lambda _rows: (1, None, [], 0, 0))
                stats = {
                    (s["melody_class"], s["pool"], s["model"], s["effort"]): s
                    for s in store.query_live_arm_stats()
                }
                neon_med = stats[("single_module_rust", "agy-iso", "neon", "medium")]
                self.assertEqual(neon_med["passes"], 1)
                self.assertEqual(neon_med["failures"], 1)
                self.assertAlmostEqual(neon_med["avg_quota_pct"], 4.0)  # weighted mean of 2.0 and 6.0!

                custom_arm = ArmSpec("custom_cls", "sol", "low", "codex", tier=1)
                custom_router = BanditRouter((custom_arm,))
                custom_router.load_posterior(
                    custom_arm, alpha=99.0, beta=1.0, observations=98, ewma_quota_pct=0.5, ewma_wall_min=2.0
                )
                disp_custom = Dispatcher(cfg, store, router=custom_router)
                self.assertEqual(disp_custom.router.posteriors[custom_arm.arm_key].alpha, 99.0)

                # 5. Path-traversal guard on log_path + _JOB_ID_RE filename exclusion + paused_diagnosis steer
                from factory.web_detail import build_run_detail_payload
                from factory.worker import inspect_worker_log

                bad_log = root / "state" / "runs" / "jlog.txt"
                bad_log.parent.mkdir(parents=True, exist_ok=True)
                bad_log.write_text("reading docs/plan-reviews/factory-job-01.md\n", encoding="utf-8")
                _ph, extracted_job, _cs = inspect_worker_log(bad_log)
                self.assertIsNone(extracted_job)

                store.record_run_start(
                    run_id="r-outside", item="W-1", worktree_slug="w1", round_number=1,
                    arm_key="single_module_rust:sol:low:codex", pid=99, pgid=99,
                    log_path="/etc/hosts", now=10.0,
                )
                r_detail = build_run_detail_payload(cfg, store, "r-outside")
                assert r_detail is not None
                self.assertEqual(r_detail["log_tail"], "")

                store.update_item_state("W-1", status="paused_diagnosis", consecutive_failures=2)
                store.comment_on_item("W-1", "Doug", "Try keeping release manifest intact")
                self.assertEqual(store.get_item("W-1").status, "queued")

                # 6. Design-stage comment_on_item stays queued/steering, stop_run restores round, git flag guard & master link omission
                from factory.web import render_decisions_tab
                from factory.web_detail import _worktree_diff_summary

                store.upsert_item(
                    "D-NOTE",
                    "Design note steer",
                    task_class="architectural_design",
                    pipeline_stage="design",
                    requires_spec=True,
                )
                store.update_item_state("D-NOTE", status="paused_escalated", consecutive_failures=2)
                store.comment_on_item("D-NOTE", "Doug", "Split into two traits")
                self.assertEqual(store.get_item("D-NOTE").status, "queued")

                store.upsert_item("STOP-R4", "Stop final round", requires_spec=False, max_rounds=4)
                store.update_item_state("STOP-R4", status="running", round_count=4)
                store.acquire_worktree_lock(
                    "stop-r4",
                    item="STOP-R4",
                    run_id="run-stop-r4",
                    pid=999999,
                    pgid=999999,
                    proc_start_ticks=123456789,
                )
                store.record_run_start(
                    run_id="run-stop-r4", item="STOP-R4", worktree_slug="stop-r4", round_number=4,
                    arm_key="single_module_rust:sol:low:codex", pid=999999, pgid=999999,
                    proc_start_ticks=123456789, now=10.0,
                )
                self.assertTrue(disp.stop_run_by_session_id("run-stop-r4", now=20.0))
                stopped_row = store.get_item("STOP-R4")
                assert stopped_row is not None
                self.assertEqual(stopped_row.status, "queued")
                self.assertEqual(stopped_row.round_count, 3)

                pwn_out = root / "pwned_diff_out"
                _worktree_diff_summary(cfg, "R47-55.01", f"--output={pwn_out}")
                self.assertFalse(pwn_out.exists())
                embedded_wt = cfg.worktrees_root / "embedded-repo"
                (embedded_wt / ".git").mkdir(parents=True, exist_ok=True)
                self.assertEqual(_worktree_diff_summary(cfg, "embedded-repo", "a" * 40), "")

                dec_html = render_decisions_tab({"proxy_decisions": []})
                self.assertIn("Read-Only", dec_html)
                # 7. Hermetic /builds Cargo offload receipt leaderboard check
                from factory.web_builds import scan_cargo_offload_jobs

                fake_off = root / "offload"
                rj_dir = fake_off / "requests" / "bucket-a" / "job-1"
                rj_dir.mkdir(parents=True, exist_ok=True)
                now_f = time.time()
                (rj_dir / "request.json").write_text(
                    json.dumps({
                        "job": "job-1",
                        "repo": "/work/repo/.claude/worktrees/r47-55-01",
                        "args": ["test", "-p", "melody-score-package", "--lib", "canonical_tests"],
                        "phase": "terminal",
                        "host": "pc",
                        "captured_at": now_f - 130.0,
                        "result": 0,
                        "receipt": {
                            "execution": {
                                "slot": "2",
                                "preparation-started": str(now_f - 125.0),
                                "preparation-finished": str(now_f - 120.0),
                                "command-started": str(now_f - 120.0),
                                "command-finished": str(now_f - 10.0),
                            }
                        },
                    }),
                    encoding="utf-8",
                )
                scanned = scan_cargo_offload_jobs(fake_off, now=now_f)
                self.assertEqual(len(scanned), 1)
                self.assertAlmostEqual(scanned[0]["cmd_sec"], 110.0, places=1)
                self.assertAlmostEqual(scanned[0]["queue_sec"], 5.0, places=1)
                self.assertIn("melody-score-package", scanned[0]["shape"])

            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
