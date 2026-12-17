"""Regression tests for Codex invocation usage and bandit cost provenance."""

from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from factory.config import FactoryConfig, PoolConfig
from factory.dispatcher import Dispatcher
from factory.proxy import adjudicate_escalation_via_proxy
from factory.state import FactoryStore, SCHEMA_SQL
from factory.usage import UsageMetrics, parse_codex_session_tokens_since, unwrap_cli_output_and_usage
from factory.worker import poll_and_advance_runs


SESSION_A = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
SESSION_B = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
STARTED_AT = 1_797_500_000.0
WORKER_ARM = "single_module_rust:astra:high:codex"
PROXY_ARM = "product_proxy:astra:high:codex"


class CodexUsageTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.session_dir = self.root / "codex"
        self.rollouts = self.session_dir / "sessions" / "2026" / "12" / "17"
        self.rollouts.mkdir(parents=True)
        self.config = FactoryConfig.default_for_root(self.root)
        self.config.pools["codex"] = PoolConfig("codex", session_dir=self.session_dir)
        self.write_rollout(SESSION_A, STARTED_AT + 2, (0, 0, 60_000_000))
        self.write_rollout(SESSION_B, STARTED_AT + 1, (400, 0, 60), (500_000, 400_000, 100_000))

    def write_rollout(self, session_id, mtime, *counts, filename_id=None):
        events = [{"type": "session_meta", "payload": {"id": session_id}}]
        events.extend({
            "type": "event_msg",
            "payload": {"type": "token_count", "info": {"total_token_usage": {
                "input_tokens": inputs, "cached_input_tokens": cached, "output_tokens": outputs,
            }}},
        } for inputs, cached, outputs in counts)
        path = self.rollouts / f"rollout-2026-12-17T00-00-00-{filename_id or session_id}.jsonl"
        path.write_text("".join(json.dumps(event) + "\n" for event in events), encoding="utf-8")
        os.utime(path, (mtime, mtime))

    def unwrap(self, log_text="", **kwargs):
        _, usage = unwrap_cli_output_and_usage(
            "done", log_text=log_text, pool="codex", model="astra",
            codex_session_dir=self.session_dir, started_at=STARTED_AT, **kwargs,
        )
        return usage

    def assert_small_rollout(self, usage):
        self.assertEqual(usage.uncached_input_tokens, 100_000)
        self.assertEqual(usage.cached_tokens, 400_000)
        self.assertEqual(usage.output_tokens, 100_000)
        self.assertEqual(usage.est_cost_usd, 2.0)
        self.assertTrue(usage.cost_reliable)

    def test_concurrent_rollouts_match_session_id(self):
        self.assertEqual(self.unwrap(f"session id: {SESSION_A}\n").est_cost_usd, 900.0)
        self.assert_small_rollout(self.unwrap(f"OpenAI Codex\nsession id: {SESSION_B}\n"))
        self.assert_small_rollout(self.unwrap(codex_session_id=SESSION_B))

    def test_missing_or_unmatched_id_has_unknown_usage(self):
        spoofed_id = "cccccccc-cccc-4ccc-8ccc-cccccccccccc"
        self.write_rollout(SESSION_A, STARTED_AT + 3, (0, 0, 60_000_000), filename_id=spoofed_id)
        for banner in ("", f"session id: {spoofed_id}\n", f"session id: {SESSION_B[:12]}\n"):
            with self.subTest(banner=banner):
                self.assertEqual(self.unwrap(banner), UsageMetrics())
        self.assertIsNone(parse_codex_session_tokens_since(self.session_dir, started_at=STARTED_AT))
        self.assertEqual(self.unwrap(f"session id: {SESSION_B}\n", codex_session_id=""), UsageMetrics())
        self.assertEqual(self.unwrap("tokens used\n50,000\n").total_tokens, 50_000)

    def test_worker_reads_session_banner_from_long_log(self):
        with closing(FactoryStore(self.config.state_db_path)) as store:
            store.upsert_item("task", "Synthetic task", requires_spec=False)
            store.record_run_start(
                run_id="worker", item="task", worktree_slug="task", round_number=1,
                arm_key=WORKER_ARM, pool="codex", model="astra", effort="high",
                pid=99, pgid=99, proc_start_ticks=1, now=STARTED_AT,
            )
            run_dir = self.config.effective_runs_dir / "worker"
            run_dir.mkdir(parents=True)
            (run_dir / "worker.log").write_text(
                f"OpenAI Codex\nmodel: astra\nprovider: openai\n--------\nsession id: {SESSION_B}\n"
                + ("worker output\n" * 3_000) + "tokens used\n1,000\n", encoding="utf-8",
            )
            (run_dir / "exit.json").write_text('{"exit_code": 1}', encoding="utf-8")
            dispatcher = Dispatcher(self.config, store, read_proc_ticks=lambda _: None)
            poll_and_advance_runs(dispatcher, now=STARTED_AT + 5)
            run = store.get_run("worker")
            self.assertEqual(run["status"], "failed")
            self.assertEqual(run["input_tokens"], 100_000)
            self.assertEqual(run["cached_tokens"], 400_000)
            self.assertEqual(run["output_tokens"], 100_000)
            self.assertEqual(run["est_cost_usd"], 2.0)
            self.assertEqual(run["cost_reliable"], 1)
            self.assertTrue(dispatcher.router.posteriors[WORKER_ARM].has_measured_cost)

    def test_completing_a_legacy_worker_excludes_its_unverified_cost(self):
        with closing(FactoryStore(self.config.state_db_path)) as store:
            store.upsert_item("task", "Synthetic task", requires_spec=False)
            store.record_run_start(
                run_id="legacy", item="task", worktree_slug="task", round_number=1,
                arm_key=WORKER_ARM, pool="codex", model="astra", effort="high",
                pid=99, pgid=99, now=STARTED_AT,
            )
            dispatcher = Dispatcher(self.config, store)
            dispatcher.complete_run("legacy", exit_code=1, est_cost_usd=903.27, now=STARTED_AT + 5)
            post = dispatcher.router.posteriors[WORKER_ARM]
            self.assertEqual(post.observations, 1)
            self.assertFalse(post.has_measured_cost)
            self.assertIsNone(store.query_live_arm_stats()[0]["avg_cost_usd"])

    def test_proxy_uses_its_stderr_and_cannot_reuse_a_previous_banner(self):
        self.config.reviewer_commands["codex"] = ("codex",)
        selected = ("codex", "astra", "astra", "high", ("codex",))
        response = json.dumps({
            "action": "decide_and_continue", "decision_made": "Proceed",
            "why": "Matches the spec", "undo_how": "Revert the decision",
        }).encode()
        with closing(FactoryStore(self.config.state_db_path)) as store:
            store.upsert_item("task", "Synthetic task", requires_spec=False)
            dispatcher = Dispatcher(self.config, store)
            with patch("factory.proxy.select_proxy_arm", return_value=selected), patch(
                "factory.reviewer.subprocess.run",
                side_effect=[
                    subprocess.CompletedProcess(["codex"], 0, response, f"session id: {SESSION_B}\n".encode()),
                    subprocess.CompletedProcess(["codex"], 0, response, b""),
                ],
            ), patch.object(dispatcher.router, "record_outcome", wraps=dispatcher.router.record_outcome) as record:
                for expected in (2.0, None):
                    adjudicate_escalation_via_proxy(
                        config=self.config, store=store, router=dispatcher.router, quotas=None,
                        item=store.get_item("task"), run_id="shared-run", source_role="review_chair",
                        question="Proceed?", recommendation="Yes",
                    )
                    self.assertEqual(record.call_args.kwargs["cost_usd"], expected)
            rows = store.query_live_arm_stats()
            self.assertEqual(rows[0]["avg_cost_usd"], 2.0)
            self.assertEqual(rows[0]["passes"], 2)

    def test_hydration_ignores_legacy_codex_cost_and_keeps_verified_cost(self):
        with closing(sqlite3.connect(self.config.state_db_path)) as legacy:
            legacy.executescript(SCHEMA_SQL)
            legacy.executemany(
                """INSERT INTO role_arm_outcomes
                    (run_id, item, melody_class, pool, model, effort, succeeded,
                     duration_sec, est_cost_usd, created_at)
                    VALUES ('legacy', 'task', 'product_proxy', ?, ?, 'high', 1, 60, ?, ?)""",
                [("codex", "astra", 903.27, STARTED_AT), ("claude", "opus", 5.0, STARTED_AT)],
            )
            legacy.commit()
        with closing(FactoryStore(self.config.state_db_path)) as store:
            costs = {row["pool"]: row["avg_cost_usd"] for row in store.query_live_arm_stats()}
            self.assertEqual(costs, {"codex": None, "claude": 5.0})
            legacy_post = Dispatcher(self.config, store).router.posteriors[PROXY_ARM]
            self.assertEqual(legacy_post.observations, 1)
            self.assertFalse(legacy_post.has_measured_cost)
            store.record_role_arm_outcome(
                run_id="verified", item="task", melody_class="product_proxy", pool="codex",
                model="astra", effort="high", succeeded=True, duration_sec=60,
                est_cost_usd=20.60, cost_reliable=True, now=STARTED_AT + 1,
            )
        with closing(FactoryStore(self.config.state_db_path)) as store:
            post = Dispatcher(self.config, store).router.posteriors[PROXY_ARM]
            self.assertEqual(post.observations, 2)
            self.assertTrue(post.has_measured_cost)
            self.assertAlmostEqual(post.ewma_cost_usd, 20.60)
