"""Detached review claims leave dispatched ticks and Duty Officer pauses responsive."""

from contextlib import closing
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from factory.config import FactoryConfig, load_config
from factory.dispatcher import Dispatcher
from factory.duty_officer import run_duty_audit
from factory.retrospective_split import COMPLETION_HOLD, execute_split_item
from factory.reviewer import (
    MAX_REVIEW_DIFF_CHARS, _compact_exact_renames, _coverage_receipt, _review_parts, sealed_review_spec_identity,
)
from factory.spec import validate_acceptance_spec
from factory.state import FactoryStore, read_proc_start_ticks
from factory.tests.chair_test import _init_repo, _spec_text
from factory.tests.factory_live_test import _git, _init_git_repo_with_origin, _rebased_worker
from factory.tests.review_coverage_test import RECEIPT_RE
from factory.worker import poll_and_advance_runs
from factory.tests.review_coverage_test import PATCH_RE


class BackgroundReviewTest(unittest.TestCase):
    def test_rebased_claim_survives_restart_and_refuses_dispatch_receipts(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, _, _ = _init_git_repo_with_origin(root)
            cfg = FactoryConfig.default_for_root(root, repo_root=repo)
            with closing(FactoryStore(cfg.state_db_path)) as store:
                wt, base, upstream, head = _rebased_worker(cfg, store)
                old_diff = subprocess.check_output(["git", "-C", str(wt), "diff", "--no-renames", base, head])
                old_digest = hashlib.sha256(old_diff).hexdigest()
                old_token = _coverage_receipt(("run", "target", "diff_review",
                    sealed_review_spec_identity(store.get_item("target")), base, head, old_digest),
                    "patch", old_diff.decode())
                with patch("factory.worker._launch_review", return_value=False) as launch:
                    poll_and_advance_runs(Dispatcher(cfg, store), background_reviews=True)
                claim = launch.call_args.args[1]
                self.assertEqual((claim.dispatch_base_sha, claim.base_sha, claim.head_sha), (base, upstream, head))
                self.assertEqual((claim.score_loc, claim.rust_loc), (1, 1))
                self.assertNotEqual(claim.diff_sha256, old_digest)
            script = root / "review.py"
            script.write_text(
                "import json, sys\nfrom pathlib import Path\n"
                "prompt = Path(sys.argv[1]).read_text()\n"
                f"assert {upstream!r} in prompt and 'release.md' not in prompt\n"
                f"print(json.dumps(dict(verdict='approve', notes='Checked', reviewed_patch={old_token!r}, "
                f"reviewed_part={old_token!r})))\n")
            config = root / "config.json"
            config.write_text(json.dumps(dict(state_db_path=str(cfg.state_db_path), repo_root=str(repo),
                worktrees_root=str(cfg.worktrees_root), runs_dir=str(cfg.effective_runs_dir),
                pools={"codex": {}, "agy": {}}, reviewer_commands={"agy": [sys.executable, str(script), "{prompt_path}"]})))
            with closing(FactoryStore(cfg.state_db_path)) as store:
                disp = Dispatcher(load_config(config), store)
                children = []
                popen = subprocess.Popen

                def launch_child(*args, **kwargs):
                    process = popen(*args, **kwargs)
                    if kwargs.get("start_new_session"):
                        children.append(process)
                    return process

                with patch("factory.worker.subprocess.Popen", side_effect=launch_child):
                    result = poll_and_advance_runs(disp, background_reviews=True, config_path=config)
                self.assertEqual(result[0]["state"], "reviewing")
                log = cfg.effective_runs_dir / "run" / "review-session.log"
                child, = children
                self.assertEqual(child.wait(timeout=10), 0, log.read_text())
                self.assertIn('"reviewer_error"', log.read_text())
                self.assertIsNone(store.get_item("target").review_verdict)
                self.assertIsNone(store.landing_review(store.get_item("target")))
                review = store.list_reviews(item="target")[0]
                self.assertEqual((review["verdict"], review["review_base_sha"], review["diff_sha256"]),
                                 ("reject", upstream, claim.diff_sha256))
                # A different branch at the same head cannot inherit the claim.
                _git(wt, "checkout", "-b", "different")
                with patch("factory.worker._launch_review") as retry:
                    poll_and_advance_runs(disp, background_reviews=True)
                    retry.assert_not_called()
                self.assertEqual(store.get_run("run")["failure_class"], "review_candidate_changed")

    def _wait_for(self, predicate, log: Path) -> None:
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(0.02)
        self.fail(log.read_text() if log.is_file() else f"No session log at {log}")

    def _tick(self, config_path: Path, db_path: Path, base_sha: str) -> dict:
        proc = subprocess.run(
            ["flock", "-n", str(db_path.parent / "tick.lock"), sys.executable, "-B", "-m", "factory.cli",
             "--config", str(config_path), "--state-db", str(db_path), "tick", "--base-sha", base_sha],
            capture_output=True, text=True, timeout=6,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout)

    def test_blocked_multipart_review_allows_another_exit_and_a_generation_matched_pause(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, _, _ = _init_repo(root)

            def git(*args):
                return subprocess.check_output(["git", "-C", str(repo), *args], text=True)

            (repo / "original.txt").write_text("Unchanged file contents\n")
            git("add", "original.txt")
            git("commit", "-qm", "split base")
            base = git("rev-parse", "HEAD").strip()
            git("mv", "original.txt", "renamed.txt")
            (repo / "long.txt").write_text("".join(f"additional line {i}\n" for i in range(20000)))
            git("add", "long.txt")
            git("commit", "-qm", "large split candidate")
            head = git("rev-parse", "HEAD").strip()
            raw_diff = git("diff", "--no-renames", base, head)
            self.assertGreater(len(raw_diff), MAX_REVIEW_DIFF_CHARS)
            part_diff = _compact_exact_renames(repo, base, head, raw_diff)
            git("worktree", "add", "--detach", str(root / "small"), base)
            (root / "small" / "addition.txt").write_text("Independent change\n")
            git("-C", str(root / "small"), "add", ".")
            git("-C", str(root / "small"), "commit", "-qm", "small candidate")
            small_head = git("-C", str(root / "small"), "rev-parse", "HEAD").strip()

            reviewer = root / "reviewer.py"
            reviewer.write_text(
                "import json, re, sys, time\n"
                "from pathlib import Path\n"
                "prompt = Path(sys.argv[1])\n"
                "answer = dict(verdict='approve', rejection_reason='none', notes='Checked')\n"
                f"token = re.search({PATCH_RE.pattern!r}, prompt.read_text())\n"
                "if token:\n"
                "    answer['reviewed_patch'] = token[1]\n"
                "if 'Advisory size warning' in prompt.read_text():\n"
                "    answer['split_recommendation'] = 'The fixture and its callers build together.'\n"
                f"match = re.search({RECEIPT_RE.pattern!r}, prompt.read_text())\n"
                "if match:\n"
                "    with Path('part-calls').open('a') as calls:\n"
                "        print(match[1], file=calls)\n"
                "    deadline = time.monotonic() + 18\n"
                "    while not Path('release').exists() and time.monotonic() < deadline:\n"
                "        time.sleep(0.02)\n"
                "    assert Path('release').exists()\n"
                "    answer['reviewed_part'] = match[1]\n"
                "print(json.dumps(answer))\n"
            )
            config_path = root / "config.json"
            config_path.write_text(json.dumps({
                "state_db_path": "unused.sqlite3", "repo_root": str(repo), "worktrees_root": str(root),
                "pools": {"codex": {}, "agy": {}, "claude": {}},
                "reviewer_commands": {"claude": [sys.executable, str(reviewer), "{prompt_path}"]},
            }))
            cfg = replace(load_config(config_path), state_db_path=root / "state.sqlite3")
            store = FactoryStore(cfg.state_db_path)
            slow_dir = cfg.effective_runs_dir / "run-slow"
            small_dir = cfg.effective_runs_dir / "run-small"
            session_log = slow_dir / "review-session.log"
            with subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"],
                                  stdin=subprocess.PIPE, start_new_session=True) as worker:
                try:
                    store.set_flag("last_duty_audit_at", str(time.time()))
                    def spec(item):
                        return (
                            f"item: {item}\nallowed_languages: rust\nOutcome: Extract compiler pieces\n"
                            "Non-goals: Preserve behavior\nSketch: Move helper\nAcceptance: Tests pass\n"
                        )

                    store.upsert_item("parent", "Parent", hold_landing=True)
                    store.attach_spec(validate_acceptance_spec(spec("parent"), approved_by="Doug"))
                    execute_split_item(store, "parent", [
                        {"item": item, "title": item, "task_class": "standard", "depends_on": [],
                         "spec_text": spec(item)} for item in ("slow", "successor")
                    ], retro_id="test-split")
                    identity = ("run-slow", "slow", "diff_review", sealed_review_spec_identity(store.get_item("slow")),
                                base, head, hashlib.sha256(raw_diff.encode()).hexdigest())
                    expected_receipts = {
                        _coverage_receipt(identity, f"part:{i}:{offset}", body)
                        for i, (offset, _, body) in enumerate(_review_parts(part_diff, min(64_000, MAX_REVIEW_DIFF_CHARS)), 1)
                    }
                    self.assertGreater(len(expected_receipts), 4)
                    store.upsert_item("small", "Small", requires_spec=False, hold_landing=True)
                    for item, slug, pid in (("slow", "repo", 999999), ("small", "small", worker.pid)):
                        store.record_run_start(run_id=f"run-{item}", item=item, worktree_slug=slug,
                            round_number=1, arm_key="standard:terra:high:codex", pid=pid, pgid=pid,
                            proc_start_ticks=read_proc_start_ticks(pid) or 1, stage="build",
                            pool="codex", base_sha=base)
                    slow_dir.mkdir(parents=True)
                    (slow_dir / "exit.json").write_text('{"exit_code": 0}')
                    tick = self._tick(config_path, cfg.state_db_path, base)
                    self.assertEqual(tick["reaped"], [{"run_id": "run-slow", "item": "slow", "state": "reviewing"}])
                    self.assertEqual(store.get_run("run-slow")["head_sha"], head)
                    parts = slow_dir / "part-calls"
                    self._wait_for(lambda: parts.is_file() and len(parts.read_text().splitlines()) >= 4, session_log)

                    worker.communicate(timeout=3)
                    small_dir.mkdir()
                    (small_dir / "exit.json").write_text('{"exit_code": 0}')
                    tick = self._tick(config_path, cfg.state_db_path, base)
                    self.assertEqual(tick["reaped"], [{"run_id": "run-small", "item": "small", "state": "reviewing"}])
                    self.assertEqual(store.get_run("run-small")["head_sha"], small_head)
                    self._wait_for(lambda: store.get_item("small").status == "ready_to_land",
                                   small_dir / "review-session.log")
                    self.assertEqual(store.landing_review(store.get_item("small"))["review_base_sha"], base)
                    self.assertIsNone(store.get_item("slow").review_verdict)

                    audit = run_duty_audit(Dispatcher(cfg, store), force=True, audit_fn=lambda *_: json.dumps({
                        "action": "pause_and_flag_item", "item": "slow",
                        "diagnosis": "Needs narrower scope", "evidence": "Multipart review",
                    }))
                    self.assertEqual(audit["action"], "pause_and_flag_item")
                    self.assertEqual(store.get_item("slow").status, "paused_diagnosis")
                    self.assertFalse(self._tick(config_path, cfg.state_db_path, base)["dispatched"])
                    self.assertEqual(len(parts.read_text().splitlines()), 4)
                    self.assertEqual(store.get_item("parent").park_reason, COMPLETION_HOLD)
                    self.assertEqual(store.get_item("successor").round_count, 0)

                    (slow_dir / "release").touch()
                    self._wait_for(lambda: store.get_run("run-slow")["status"] == "stopped", session_log)
                    self.assertEqual(store.get_item("slow").status, "paused_diagnosis")
                    self.assertEqual(store.get_item("slow").round_count, 1)
                    self.assertIsNone(store.get_item("slow").review_verdict)
                    self.assertIsNone(store.landing_review(store.get_item("slow")))
                    self.assertIsNone(store.latest_review_for_item("slow"))
                    receipts = parts.read_text().splitlines()
                    self.assertEqual(len(receipts), len(expected_receipts))
                    self.assertEqual(set(receipts), expected_receipts)
                    self.assertEqual(
                        {r["diff_sha256"] for r in store.list_reviews(item="slow") if r["notes"].startswith("Part ")},
                        expected_receipts,
                    )
                    self.assertEqual(len(store.list_reviews(item="small")), 1)
                    self.assertEqual(len(store.list_runs(item="slow")), 1)
                    self.assertFalse((root / "unused.sqlite3").exists())
                finally:
                    if slow_dir.exists():
                        (slow_dir / "release").touch()
                    if worker.stdin and not worker.stdin.closed:
                        worker.stdin.close()
                    store.close()

    def test_final_approval_cannot_cross_a_spec_or_revision_change(self):
        for changed in ("spec", "base", "candidate", "run", "spec_identity", "diff_sha256"):
            with self.subTest(changed=changed), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                repo, base, head = _init_repo(root)
                config_path = root / "config.json"
                config_path.write_text(json.dumps({
                    "state_db_path": "state.sqlite3", "repo_root": str(repo), "worktrees_root": str(root),
                }))
                cfg = load_config(config_path)
                store = FactoryStore(cfg.state_db_path)
                try:
                    store.upsert_item("eng", "Engine", pipeline_stage="design")
                    store.attach_spec(validate_acceptance_spec(_spec_text(), approved_by="Doug"))
                    store.record_run_start(run_id="run", item="eng", worktree_slug="repo", stage="design",
                        round_number=1, arm_key="architectural_design:terra:high:codex", pid=999999, pgid=999999,
                        proc_start_ticks=1, pool="codex", base_sha=base)
                    run_dir = cfg.effective_runs_dir / "run"
                    run_dir.mkdir(parents=True)
                    (run_dir / "exit.json").write_text('{"exit_code": 0}')

                    def review(*_):
                        if changed == "spec":
                            revised = _spec_text().replace("Interface v0", "Interface v1")
                            self.assertNotEqual(revised, _spec_text())
                            store.attach_spec(validate_acceptance_spec(revised, approved_by="Doug"))
                        elif changed in ("spec_identity", "diff_sha256"):
                            with store._conn:
                                store._conn.execute(f"UPDATE review_handoffs SET {changed}=? WHERE run_id='run'",
                                                    ("f" * 64,))
                        elif changed == "base":
                            with store._conn:
                                store._conn.execute("UPDATE runs SET base_sha=? WHERE run_id='run'", (head,))
                        elif changed == "candidate":
                            subprocess.run(["git", "-C", str(repo), "reset", "--hard", base],
                                           check=True, capture_output=True)
                        else:
                            store.finish_run_record("run", status="stopped", exit_code=-2)
                        return json.dumps({"verdict": "approve", "rejection_reason": "none", "notes": "Checked"})

                    poll_and_advance_runs(Dispatcher(cfg, store), reviewer_fn=review)
                    if changed == "run":
                        self.assertEqual(store.get_run("run")["status"], "stopped")
                    else:
                        self.assertEqual(store.get_run("run")["failure_class"], "review_candidate_changed")
                        self.assertEqual(store.get_item("eng").status, "paused_diagnosis")
                    self.assertIsNone(store.get_item("eng").review_verdict)
                    self.assertFalse(store.list_reviews(item="eng"))
                finally:
                    store.close()

    def test_failed_publication_rolls_back_verdict_and_run_transition(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, base, _ = _init_repo(root)
            config_path = root / "config.json"
            config_path.write_text(json.dumps({
                "state_db_path": "state.sqlite3", "repo_root": str(repo), "worktrees_root": str(root),
            }))
            cfg = load_config(config_path)
            with closing(FactoryStore(cfg.state_db_path)) as store:
                store.upsert_item("eng", "Engine", pipeline_stage="design", requires_spec=False)
                store.record_run_start(run_id="run", item="eng", worktree_slug="repo", stage="design",
                    round_number=1, arm_key="architectural_design:terra:high:codex", pid=999999, pgid=999999,
                    proc_start_ticks=1, pool="codex", base_sha=base)
                run_dir = cfg.effective_runs_dir / "run"
                run_dir.mkdir(parents=True)
                (run_dir / "exit.json").write_text('{"exit_code": 0}')
                dispatcher = Dispatcher(cfg, store)
                complete = dispatcher.complete_run

                def interrupted(*args, **kwargs):
                    complete(*args, **kwargs)
                    raise RuntimeError("interrupted before commit")

                def review(*_):
                    return json.dumps({"verdict": "approve", "rejection_reason": "none", "notes": "Checked"})

                with patch.object(dispatcher, "complete_run", side_effect=interrupted):
                    with self.assertRaisesRegex(RuntimeError, "interrupted before commit"):
                        poll_and_advance_runs(dispatcher, reviewer_fn=review)
                self.assertEqual(store.get_run("run")["status"], "running")
                self.assertIsNone(store.get_item("eng").review_verdict)
                self.assertFalse(store.list_reviews(item="eng"))
                poll_and_advance_runs(Dispatcher(cfg, store), reviewer_fn=review)
                self.assertEqual(store.get_run("run")["status"], "succeeded")
                self.assertFalse(poll_and_advance_runs(dispatcher, reviewer_fn=review))
                self.assertEqual(len(store.list_reviews(item="eng")), 1)
