"""An expired CLI login asks the owner to sign in once, rests the pool and charges no work."""

import json
from pathlib import Path
import subprocess
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from factory.bandit import PoolQuotaSnapshot
from factory.config import FactoryConfig, PoolConfig
from factory.dispatcher import Dispatcher
from factory.pool_slots import (
    AUTH_EXCLUSION_SEC,
    NoPoolSlot,
    auth_excluded_pools,
    exclude_for_auth,
)
from factory.retrospective import needs_retrospective
from factory.reviewer import _invoke_one_cli_reviewer, select_cross_vendor_reviewer
from factory.state import FactoryStore
from factory.worker import poll_and_advance_runs

PAYLOAD = ("Your access token could not be refreshed because your refresh token has expired. "
           "Please log out and sign in again.")
FAILED_LOG = f"session header\nuser\nImplement the item\nERROR: {PAYLOAD}\n"
VERDICT = json.dumps({"verdict": "approve", "notes": "Read the change"})


class _Fixture(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.offset = 0.0
        clock = SimpleNamespace(time=lambda: time.time() + self.offset, monotonic=time.monotonic)
        for module in ("factory.pool_slots", "factory.reviewer"):
            patcher = patch(f"{module}.time", clock)
            patcher.start()
            self.addCleanup(patcher.stop)
        commands = {
            pool: (f"fixture-{pool}", "{model}", "{prompt_path}", "{result_path}")
            for pool in ("claude", "codex")
        }
        self.session_dir = self.root / "codex-home"
        self.cfg = FactoryConfig(
            self.root / "state.sqlite3", self.root / "wt", self.root / "gaps",
            repo_root=self.root, runs_dir=self.root / "runs",
            pools={"claude": PoolConfig("claude"), "codex": PoolConfig("codex", session_dir=self.session_dir)},
            reviewer_commands=commands, worker_commands=commands,
        )
        self.store = FactoryStore(self.cfg.state_db_path)
        self.addCleanup(self.store.close)

    def notices(self, pool="codex"):
        return [event for event in self.store.list_open_needs_you()
                if event["summary"].startswith(f"CLI sign-in needed for pool {pool}:")]

    def expire_exclusion(self):
        self.offset += AUTH_EXCLUSION_SEC + 1


class ReviewerSignInNoticeTest(_Fixture):
    def _review(self, *replies, during=lambda: None):
        prompt = self.root / "prompt.md"
        prompt.write_text("Review candidate")
        queue = list(replies)

        def run(argv, **_):
            during()
            returncode, stdout, stderr = queue.pop(0)
            return subprocess.CompletedProcess(argv, returncode, stdout.encode(), stderr.encode())

        with patch("factory.reviewer.subprocess.run", side_effect=run):
            return _invoke_one_cli_reviewer(
                selected=select_cross_vendor_reviewer(self.cfg, "claude", quotas={}), config=self.cfg,
                quotas={}, run_dir=self.root, worktree_path=self.root, prompt_path=prompt,
                git_common=str(self.root), item_id="s1", run_id="run", worker_pool="claude",
            )

    def test_one_notice_per_pool_until_a_later_call_on_that_pool_succeeds(self):
        failure = (1, "", f"ERROR: {PAYLOAD}\n")
        success = (0, VERDICT, "")
        # The other pool's success says nothing about this login.
        self.assertEqual(self._review(failure, success)[0], "claude")
        notice, = self.notices()
        self.assertEqual((notice["item"], notice["push_notify"]), ("_fleet", 1))
        self.assertIn("codex login", notice["summary"])
        self.assertIn(PAYLOAD, notice["summary"])
        for command in ("logout", "login"):
            self.assertIn(f"CODEX_HOME={self.session_dir} codex {command}", notice["detail"])
        self.assertIn("factory/self_repair.py", notice["detail"])

        self.expire_exclusion()
        self._review(failure, success)
        self.assertEqual([event["id"] for event in self.notices()], [notice["id"]])
        exclude_for_auth(self.cfg, "claude", "Not logged in")
        self.assertEqual(len(self.notices("claude")), 1)

        self.expire_exclusion()
        self.assertEqual(self._review(success)[0], "codex")
        self.assertEqual(self.notices(), [])
        self.assertEqual(len(self.notices("claude")), 1)

    def test_success_of_a_call_begun_before_the_failure_keeps_the_notice(self):
        self._review((0, VERDICT, ""), during=lambda: exclude_for_auth(self.cfg, "codex", PAYLOAD))
        self.assertEqual(len(self.notices()), 1)


class WorkerSignInTest(_Fixture):
    def setUp(self):
        super().setUp()
        self.dispatcher = Dispatcher(self.cfg, self.store, read_proc_ticks=lambda _: None,
                                     killpg_fn=lambda *_: None)
        self.quotas = {pool: PoolQuotaSnapshot(pool, 95.0, 4.0) for pool in self.cfg.pools}

    def _checkout(self, item):
        """A worker checkout whose HEAD is the dispatch base."""
        repo = self.cfg.worktrees_root / item
        repo.mkdir(parents=True)
        git = ["git", "-C", str(repo), "-c", "user.name=Fixture", "-c", "user.email=fixture@example.com"]
        for args in (["init", "-q"], ["commit", "-q", "--allow-empty", "-m", "base"]):
            subprocess.run([*git, *args], check=True)
        return subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip()

    def _dispatch(self, item, *, base="a" * 40, exclude=("claude",)):
        if self.store.get_item(item) is None:
            self.store.upsert_item(item, item, requires_spec=False)
        return self.dispatcher.dispatch_one(
            item, base_sha=base, quotas=self.quotas, launcher=lambda *_: (999999, 999999),
            extra_exclude_pools=set(exclude),
        )

    def _exit(self, run, code, log, result=None):
        run_dir = self.cfg.effective_runs_dir / run.run_id
        run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / "worker.log").write_text(log)
        if result is not None:
            (run_dir / "worker_result.txt").write_text(result)
        (run_dir / "exit.json").write_text(json.dumps({"exit_code": code}))
        outcome, = poll_and_advance_runs(self.dispatcher, quotas=self.quotas)
        return outcome

    def test_login_failure_requeues_without_charge_and_routing_skips_the_pool(self):
        first = self._dispatch("s1")
        self.assertEqual((first.routing.arm.pool, self.store.get_item("s1").round_count), ("codex", 1))
        arm_stats = self.store.query_live_arm_stats()

        outcome = self._exit(first, 1, FAILED_LOG)

        self.assertEqual((outcome["state"], outcome["auth_failed"]), ("queued", True))
        item = self.store.get_item("s1")
        self.assertEqual((item.status, item.round_count, item.consecutive_failures, item.last_failure_sig),
                         ("queued", 0, 0, None))
        run = self.store.get_run(first.run_id)
        self.assertEqual((run["status"], run["failure_class"]), ("auth_failed", "worker_auth"))
        self.assertEqual(self.store.query_live_arm_stats(), arm_stats)
        self.assertIsNone(needs_retrospective(self.store, "s1"))
        self.assertEqual(auth_excluded_pools(self.cfg), {"codex"})
        self.assertEqual(len(self.notices()), 1)

        self.assertEqual(self.dispatcher.worker_choice(item, self.quotas).arm.pool, "claude")
        blockers = set()
        with patch.dict(self.cfg.worker_commands, clear=True, values={"codex": ("fixture-codex",)}):
            self.assertIsNone(self.dispatcher.worker_choice(item, self.quotas, blockers=blockers))
            self.assertEqual(self.dispatcher.select_dispatchable_items(quotas=self.quotas), [])
        self.assertEqual(blockers, {"codex CLI needs sign-in"})
        with self.assertRaises(NoPoolSlot):
            self._dispatch("s1")
        self.assertEqual(self._dispatch("s1", exclude=()).routing.arm.pool, "claude")

    def test_next_successful_worker_on_the_pool_resolves_the_notice(self):
        self._exit(self._dispatch("s1"), 1, FAILED_LOG)
        self.expire_exclusion()
        self.assertEqual(len(self.notices()), 1)
        self._exit(self._dispatch("s2"), 0, "done\n")
        self.assertEqual(self.notices(), [])

    def test_zero_exit_login_report_without_a_commit_is_also_uncharged(self):
        base = self._checkout("s1")
        report = json.dumps({"type": "result", "is_error": True, "result": PAYLOAD})
        outcome = self._exit(self._dispatch("s1", base=base), 0, report + "\n", result=report)
        self.assertTrue(outcome["auth_failed"])
        self.assertEqual(self.store.get_item("s1").round_count, 0)

    def test_worker_output_quoting_the_message_is_an_ordinary_failure(self):
        later = "".join(f"test output {n}\n" for n in range(6))
        cases = {
            "prose": (f'The CLI printed "{PAYLOAD}" and I handled it.\n', None),
            "diff": (f"+{PAYLOAD}\n-ERROR: {PAYLOAD}\n", None),
            "earlier line": (f"ERROR: {PAYLOAD}\n{later}", None),
            "quoted reply": (f"{later}tests failed\n", f"The CLI prints:\n```\n{PAYLOAD}\n```"),
        }
        for index, (name, (log, result)) in enumerate(cases.items()):
            item = f"q{index}"
            with self.subTest(name):
                run = self._dispatch(item)
                outcome = self._exit(run, 1, log, result)
                self.assertNotIn("auth_failed", outcome)
                row = self.store.get_item(item)
                self.assertEqual((row.round_count, row.consecutive_failures), (1, 1))
                self.assertEqual(self.store.get_run(run.run_id)["status"], "failed")
                self.assertEqual(auth_excluded_pools(self.cfg), set())
                self.assertEqual(self.notices(), [])


if __name__ == "__main__":
    unittest.main()
