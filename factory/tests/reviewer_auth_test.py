"""A failed CLI login rests its pool and fails over; replies that discuss logins do not."""

from contextlib import closing
import json
from pathlib import Path
import re
import subprocess
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from factory.bandit import PoolQuotaSnapshot
from factory.config import FactoryConfig, PoolConfig
from factory.dispatcher import Dispatcher
from factory.pool_slots import AUTH_EXCLUSION_SEC, NoPoolSlot, auth_excluded_pools, exclude_for_auth
from factory.reviewer import (
    _cli_auth_failed,
    _invoke_one_cli_reviewer,
    _review_parts,
    select_cross_vendor_reviewer,
)
from factory.state import FactoryStore
from factory.tests.multipart_review_resume_test import _start_run
from factory.tests.review_coverage_test import RECEIPT_RE, _long_candidate, attest_patch

# The envelope fields and message reported for run f80cf37b; identifiers are placeholders.
INCIDENT = json.dumps({
    "type": "result", "subtype": "success", "is_error": True, "duration_api_ms": 0, "num_turns": 1,
    "result": "Failed to authenticate: this login reached its time limit and cannot be renewed.",
    "session_id": "00000000-0000-0000-0000-000000000000", "total_cost_usd": 0,
    "usage": {"input_tokens": 0, "output_tokens": 0}, "modelUsage": {}, "terminal_reason": "api_error",
})
VERDICT = json.dumps({
    "verdict": "reject", "rejection_reason": "bug",
    "notes": "Your login has expired.\nNot logged in is shown after authentication failed with HTTP 401.",
}, indent=2)


def _done(returncode, stdout="", stderr=""):
    return subprocess.CompletedProcess([], returncode, stdout.encode(), stderr.encode())


class CliAuthDetectionTest(unittest.TestCase):
    def test_cli_reports_are_recognized(self):
        cases = {
            "incident": (1, INCIDENT, ""),
            "incident with a zero exit": (0, INCIDENT, ""),
            "incident after a status line": (0, "root agent idle; waiting\n" + INCIDENT, ""),
            "incident pretty-printed": (1, json.dumps(json.loads(INCIDENT), indent=2), ""),
            "status only": (1, json.dumps({"is_error": True, "api_error_status": 401}), ""),
            "plain text": (1, "Invalid API key · Please run /login\n", ""),
            "api error body": (1, json.dumps({"type": "error", "error": {
                "type": "authentication_error", "message": "invalid x-api-key"}}), ""),
            "event stream": (1, '{"type":"thread.started"}\n' + json.dumps(
                {"type": "turn.failed", "error": {"message": "unexpected status 401 Unauthorized"}}), ""),
            "stderr": (1, "", "session header\nERROR: Your access token could not be refreshed "
                              "because your refresh token was already used.\n"),
        }
        for name, (returncode, stdout, stderr) in cases.items():
            with self.subTest(name):
                self.assertTrue(_cli_auth_failed((stdout,), stderr, returncode))

    def test_replies_and_tool_output_discussing_authentication_are_not_failures(self):
        fenced = f"```json\n{VERDICT}\n```"
        prose = f"I reviewed the login handling.\n{VERDICT}\nNot logged in users are covered."
        quoting = f"The CLI prints:\n```json\n{INCIDENT}\n```\nThat case is now handled."
        chair = f'{{"upheld": [], "summary": "quoted"}}\nThe report was:\n{INCIDENT}'
        wrapped = json.dumps({"type": "result", "is_error": False, "result": VERDICT})
        overloaded = json.dumps({"type": "result", "is_error": True, "terminal_reason": "api_error",
                                 "result": "API Error: 529 overloaded; authentication was not checked"})
        echoed = "\n".join([
            "+Failed to authenticate: this login reached its time limit", "-Not logged in",
            " authentication failed", "Not logged in", *["test output"] * 5, "ERROR: sandbox crashed",
        ])
        for returncode in (0, 1):
            for name, stdout in (("verdict", VERDICT), ("fenced", fenced), ("prose", prose),
                                 ("envelope", wrapped), ("overloaded", overloaded)):
                with self.subTest(name, returncode=returncode):
                    self.assertFalse(_cli_auth_failed((stdout,), "", returncode))
        for name, returncode, stdout, stderr in (
            ("quoted envelope", 0, quoting, ""),
            ("quoted envelope closing a reply", 0, chair, ""),
            ("echoed diff and tool output", 1, "", echoed),
            ("successful run with stderr noise", 0, VERDICT, "Not logged in"),
        ):
            with self.subTest(name):
                self.assertFalse(_cli_auth_failed((stdout,), stderr, returncode))


class ReviewerAuthFailoverTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.clock = time.time()
        clock = patch("factory.pool_slots.time", SimpleNamespace(time=lambda: self.clock))
        clock.start()
        self.addCleanup(clock.stop)

    def _config(self, **extra):
        commands = {
            pool: (f"fixture-{pool}", "{model}", "{prompt_path}", "{result_path}")
            for pool in ("claude", "codex")
        }
        return FactoryConfig(
            self.root / "state.sqlite3", self.root, self.root / "gaps",
            pools={pool: PoolConfig(pool) for pool in commands}, reviewer_commands=commands, **extra,
        )

    def _invoke(self, cfg, selected, **extra):
        prompt = self.root / "prompt.md"
        prompt.write_text("Review candidate")
        return _invoke_one_cli_reviewer(
            selected=selected, config=cfg, quotas={}, run_dir=self.root, worktree_path=self.root,
            prompt_path=prompt, git_common=str(self.root), item_id="s1", run_id="run", **extra,
        )

    def _select(self, cfg, pool="claude"):
        other = {"claude": "codex", "codex": "claude"}[pool]
        return select_cross_vendor_reviewer(cfg, other, quotas={})

    def test_incident_payload_fails_over_at_once_and_rests_the_whole_pool(self):
        cfg = self._config()
        with closing(FactoryStore(cfg.state_db_path)):
            claude = self._select(cfg)
            self.assertEqual(claude[0], "claude")
            with patch("factory.reviewer.subprocess.run",
                       side_effect=[_done(1, INCIDENT), _done(0, VERDICT)]) as run:
                result = self._invoke(cfg, claude, worker_pool="codex")
            self.assertEqual((result[0], result[3]), ("codex", VERDICT))
            self.assertEqual([call.args[0][0] for call in run.call_args_list],
                             ["fixture-claude", "fixture-codex"])
            self.assertEqual(auth_excluded_pools(cfg), {"claude"})
            for stage in ("diff_review", "review_chair", "design_review", "diagnosis"):
                choice = select_cross_vendor_reviewer(cfg, "codex", quotas={}, review_stage=stage)
                self.assertEqual(choice[0], "codex", stage)
            self.clock += AUTH_EXCLUSION_SEC + 1
            self.assertEqual(self._select(cfg)[0], "claude")

    def test_without_an_alternative_the_failed_login_is_not_launched_again(self):
        cfg = self._config()
        cfg.reviewer_commands.pop("codex")
        with closing(FactoryStore(cfg.state_db_path)):
            claude = self._select(cfg)
            with patch("factory.reviewer.subprocess.run", return_value=_done(1, INCIDENT)) as run:
                with self.assertRaisesRegex(RuntimeError, "authentication failed"):
                    self._invoke(cfg, claude)
                with self.assertRaises(NoPoolSlot):
                    self._invoke(cfg, claude)
            self.assertEqual(run.call_count, 1)

    def test_nonzero_exit_verdict_is_rejected_without_resting_the_pool(self):
        cfg = self._config()
        with closing(FactoryStore(cfg.state_db_path)):
            with patch("factory.reviewer.subprocess.run",
                       return_value=_done(1, VERDICT, "unexpected subprocess failure")):
                with self.assertRaisesRegex(RuntimeError, "failed rc=1"):
                    self._invoke(cfg, self._select(cfg))
            self.assertEqual(auth_excluded_pools(cfg), set())

    def test_auth_exclusion_survives_ticks_and_keeps_parts_for_the_chair(self):
        repo, base, head, diff = _long_candidate(self.root)
        cfg = self._config(repo_root=repo)
        quotas = {pool: PoolQuotaSnapshot(pool, 95.0, 4.0) for pool in cfg.pools}
        finding = "The recovery path omits the affected input."
        calls = []
        renewed = False
        real_run = subprocess.run

        def launch(argv, **kwargs):
            if not argv[0].startswith("fixture-"):
                return real_run(argv, **kwargs)
            command, _, prompt_path, result_path = argv
            pool = command.removeprefix("fixture-")
            prompt = Path(prompt_path).read_text()
            part = re.search(r"Raw patch part (\d+),", prompt)
            label = "chair" if Path(prompt_path).name == "chair_prompt.md" else int(part[1]) if part else 0
            calls.append((pool, label))
            # The login expires after the overview, while parts hold a claude selection.
            if pool == "claude" and label != 0 and not renewed:
                return _done(1, INCIDENT)
            if label == "chair":
                self.assertIn(finding, prompt)
                if not renewed:
                    return _done(1, stderr="unrelated launcher failure")
                Path(result_path).write_text(json.dumps({"out_of_bounds": [{
                    "topic": "input", "finding": finding, "why_out_of_bounds": "Separate follow-up",
                }]}))
                return _done(0)
            reply = {"verdict": "approve", "notes": "Read the assigned changes"}
            if part:
                reply["reviewed_part"] = RECEIPT_RE.search(prompt)[1]
                if label == 1:
                    reply.update(verdict="reject", rejection_reason="bug", notes=finding)
            return _done(0, json.dumps(reply))

        def tick(store, snapshots=quotas):
            dispatcher = Dispatcher(cfg, store, read_proc_ticks=lambda _: None)
            outcome, = dispatcher.tick(quotas=snapshots).reaped
            self.assertEqual(store.get_run("run")["head_sha"], head)
            self.assertEqual(store.get_item("s1").round_count, 4)
            return outcome

        def coverage(store):
            return [row for row in store.list_reviews(item="s1") if row["notes"].startswith("Part ")]

        with patch.multiple("factory.reviewer", MAX_REVIEW_DIFF_CHARS=800, REVIEW_PART_CHARS=400), \
                patch("factory.reviewer.subprocess.run", side_effect=launch):
            part_count = len(list(_review_parts(diff, 400)))
            with closing(FactoryStore(cfg.state_db_path)) as store:
                store.upsert_item("s1", "Candidate", requires_spec=False, hold_landing=True)
                _start_run(store, cfg, base)
                self.assertEqual(tick(store)["state"], "reviewing")
                saved_parts = coverage(store)
                self.assertEqual(len(saved_parts), part_count)
                self.assertEqual({row["reviewer_pool"] for row in saved_parts}, {"codex"})
                failed = [label for pool, label in calls if pool == "claude" and label != 0]
                # Only the first parallel batch was already holding the failed login.
                self.assertTrue(failed and set(failed) <= {1, 2, 3, 4}, failed)
                # A model cooldown that healthy quota samples prune must not take the login with it.
                store.record_model_cooldown("claude", "sonnet", 7200.0)

            claude_calls = sum(pool == "claude" for pool, _ in calls)
            with closing(FactoryStore(cfg.state_db_path)) as store:
                for _ in range(2):
                    self.assertEqual(tick(store)["state"], "reviewing")
                    self.assertEqual(store.active_model_cooldowns(), set())
                    self.assertEqual(auth_excluded_pools(cfg), {"claude"})
                    self.assertIsNone(store.latest_review_for_item("s1"))
                    self.assertEqual(store.list_chair_rulings(run_id="run"), [])
                self.assertEqual(sum(pool == "claude" for pool, _ in calls), claude_calls)

                renewed = True
                self.clock += AUTH_EXCLUSION_SEC + 1
                exhausted = quotas | {"codex": PoolQuotaSnapshot("codex", 0.0, 4.0)}
                self.assertEqual(tick(store, exhausted)["review_verdict"], "approve")
                self.assertEqual(calls[-1], ("claude", "chair"))
                self.assertEqual(coverage(store), saved_parts)
                ruling, = store.list_chair_rulings(run_id="run")
                self.assertEqual(ruling["final_verdict"], "approve")
                self.assertEqual(store.get_item("s1").status, "ready_to_land")

    def test_rejection_waits_for_a_chair_instead_of_standing_unadjudicated(self):
        repo, base, _, _ = _long_candidate(self.root)
        cfg = self._config(repo_root=repo)
        quotas = {pool: PoolQuotaSnapshot(pool, 95.0, 4.0) for pool in cfg.pools}
        real_run = subprocess.run

        def launch(argv, **kwargs):
            if not argv[0].startswith("fixture-"):
                return real_run(argv, **kwargs)
            # Other processes lose both logins while this review is in flight.
            for pool in cfg.pools:
                exclude_for_auth(cfg, pool)
            reply = attest_patch(Path(argv[2]).read_text(), json.loads(VERDICT))
            return _done(0, json.dumps(reply))

        with closing(FactoryStore(cfg.state_db_path)) as store, \
                patch("factory.reviewer.subprocess.run", side_effect=launch):
            store.upsert_item("s1", "Candidate", requires_spec=False, hold_landing=True)
            _start_run(store, cfg, base)
            outcome, = Dispatcher(cfg, store, read_proc_ticks=lambda _: None).tick(quotas=quotas).reaped
            self.assertIn("no Chair available", outcome["reviewer_error"])
            self.assertIsNone(store.latest_review_for_item("s1"))


if __name__ == "__main__":
    unittest.main()
