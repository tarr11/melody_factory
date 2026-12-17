"""Tests for opt-in anonymized Piql MCP run sharing."""

from __future__ import annotations

from pathlib import Path
import sys
import tempfile
import unittest

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from factory.config import FactoryConfig, PiqlConfig
from factory.piql_share import (
    build_piql_share_payload,
    compute_project_id,
    share_pending_runs_to_piql,
)
from factory.state import FactoryStore


class PiqlShareTests(unittest.TestCase):
    def test_build_payload_is_abstract_and_preserves_exact_telemetry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            piql_cfg = PiqlConfig(
                enabled=True,
                mcp_url="https://example.test/mcp",
                model_ids={"claude:fable": "anthropic/claude-fable-5-2"},
                harness_versions={"claude": "2.1.0"},
            )
            cfg = FactoryConfig(
                state_db_path=root / "state.sqlite3",
                worktrees_root=root / "wt",
                score_gaps_dir=root / "gaps",
                repo_root=root / "secret-project-name",
                piql=piql_cfg,
            )
            store = FactoryStore(cfg.state_db_path)
            try:
                store.upsert_item("SECRET-ITEM-99", "Secret internal title for SecretProduct", task_class="compiler_k3_core", requires_spec=False)
                row = store.get_item("SECRET-ITEM-99")
                run = {
                    "run_id": "run-secret-1",
                    "item": "SECRET-ITEM-99",
                    "pool": "claude",
                    "model": "fable",
                    "effort": "high",
                    "task_class": "compiler_k3_core",
                    "status": "succeeded",
                    "input_tokens": 12000,
                    "cached_tokens": 80000,
                    "output_tokens": 3500,
                    "est_cost_usd": 0.6125,
                    "started_at": 1000.0,
                    "ended_at": 1125.5,
                }
                payload = build_piql_share_payload(
                    run=run,
                    item=row,
                    latest_review=None,
                    config=cfg,
                    piql_cfg=piql_cfg,
                )
                assert payload is not None
                dumped = str(payload)
                self.assertNotIn("SECRET-ITEM-99", dumped)
                self.assertNotIn("SecretProduct", dumped)
                self.assertNotIn("secret-project-name", dumped)
                self.assertEqual(payload["project_id"], compute_project_id(cfg.repo_root))
                self.assertEqual(payload["config"]["model"], "anthropic/claude-fable-5-2")
                self.assertEqual(payload["config"]["harness"], "claude-code")
                self.assertEqual(payload["config"]["harness_version"], "2.1.0")
                self.assertEqual(payload["config"]["host"], "anthropic")
                self.assertEqual(payload["config"]["reasoning_effort"], "high")
                self.assertEqual(payload["outcome"]["success_rate"], 1.0)
                self.assertEqual(payload["outcome"]["tokens_in"], 12000)
                self.assertEqual(payload["outcome"]["cache_read_tokens"], 80000)
                self.assertEqual(payload["outcome"]["tokens_out"], 3500)
                self.assertEqual(payload["outcome"]["cost_usd_per_task"], 0.6125)
                self.assertEqual(payload["outcome"]["latency_ms_p50"], 125500)
                piql_cfg.model_ids["claude:fable-next"] = "anthropic/claude-fable-next"
                upgraded = build_piql_share_payload(
                    run={**run, "cli_model": "fable-next"}, item=row, latest_review=None,
                    config=cfg, piql_cfg=piql_cfg,
                )
                self.assertEqual(upgraded["config"]["model"], "anthropic/claude-fable-next")
                self.assertEqual(payload["config"]["model"], "anthropic/claude-fable-5-2")
            finally:
                store.close()

    def test_share_pending_runs_is_idempotent_and_skips_ineligible(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            piql_cfg = PiqlConfig(
                enabled=True,
                mcp_url="https://example.test/mcp",
                model_ids={"pi:carbon": "google/gemini-4-carbon"},
                harness_versions={"pi": "1.9.0"},
            )
            cfg = FactoryConfig(
                state_db_path=root / "state.sqlite3",
                worktrees_root=root / "wt",
                score_gaps_dir=root / "gaps",
                repo_root=root,
                piql=piql_cfg,
            )
            store = FactoryStore(cfg.state_db_path)
            try:
                store.upsert_item("JOB-1", "Demo", task_class="single_module_rust", requires_spec=False)
                store.record_run_start(
                    run_id="run-ok-1",
                    item="JOB-1",
                    worktree_slug="job-1",
                    round_number=1,
                    arm_key="single_module_rust:carbon:high:pi",
                    model="carbon",
                    effort="high",
                    pool="pi",
                    pid=123,
                    pgid=123,
                    now=100.0,
                )
                store.finish_run_record(
                    "run-ok-1",
                    status="succeeded",
                    exit_code=0,
                    input_tokens=5000,
                    cached_tokens=10000,
                    output_tokens=1200,
                    est_cost_usd=0.05,
                    now=220.0,
                )
                sent: list[dict] = []

                def fake_transport(payload: dict) -> dict:
                    sent.append(payload)
                    return {"result_id": "res_" + "a" * 32, "url": "https://example.test/r/1"}

                first = share_pending_runs_to_piql(cfg, store, transport_fn=fake_transport, now=300.0)
                self.assertEqual(len(first), 1)
                self.assertTrue(first[0].shared)
                self.assertEqual(first[0].result_id, "res_" + "a" * 32)
                self.assertEqual(len(sent), 1)

                # Second call must not re-share the same run
                second = share_pending_runs_to_piql(cfg, store, transport_fn=fake_transport, now=310.0)
                self.assertEqual(second, [])
                self.assertEqual(len(sent), 1)
            finally:
                store.close()

    def test_claude_model_usage_overrides_truncated_compaction_usage_and_separates_cache_writes(self) -> None:
        import json

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            piql_cfg = PiqlConfig(
                enabled=True,
                mcp_url="https://example.test/mcp",
                model_ids={"claude:haiku": "anthropic/claude-haiku-5-5"},
                harness_versions={"claude": "2.1.340"},
            )
            cfg = FactoryConfig(
                state_db_path=root / "state.sqlite3",
                worktrees_root=root / "wt",
                score_gaps_dir=root / "gaps",
                repo_root=root,
                piql=piql_cfg,
            )
            run_dir = cfg.effective_runs_dir / "run-compacted-1"
            run_dir.mkdir(parents=True, exist_ok=True)
            (run_dir / "worker.log").write_text(
                json.dumps(
                    {
                        "type": "result",
                        "result": "Done",
                        "total_cost_usd": 1.96614943,
                        "usage": {
                            "input_tokens": 12,
                            "cache_creation_input_tokens": 6696,
                            "cache_read_input_tokens": 1433138,
                            "output_tokens": 1633,
                        },
                        "modelUsage": {
                            "claude-haiku-5-5": {
                                "inputTokens": 380,
                                "cacheCreationInputTokens": 279154,
                                "cacheReadInputTokens": 31509525,
                                "outputTokens": 136861,
                                "costUSD": 1.96614943,
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )
            run = {
                "run_id": "run-compacted-1",
                "item": "ITEM-1",
                "pool": "claude",
                "model": "haiku",
                "effort": "medium",
                "task_class": "single_module_rust",
                "status": "failed",
                "input_tokens": 6708,
                "cached_tokens": 1433138,
                "output_tokens": 1633,
                "est_cost_usd": 1.966149,
                "started_at": 1000.0,
                "ended_at": 6388.0,
            }
            payload = build_piql_share_payload(
                run=run,
                item=None,
                latest_review=None,
                config=cfg,
                piql_cfg=piql_cfg,
                replaces="res_" + "1" * 32,
            )
            assert payload is not None
            self.assertEqual(payload["replaces"], "res_" + "1" * 32)
            self.assertEqual(payload["outcome"]["tokens_in"], 380)
            self.assertEqual(payload["outcome"]["cache_write_tokens"], 279154)
            self.assertEqual(payload["outcome"]["cache_read_tokens"], 31509525)
            self.assertEqual(payload["outcome"]["tokens_out"], 136861)
            self.assertEqual(payload["outcome"]["cost_usd_per_task"], 1.966149)


if __name__ == "__main__":
    unittest.main()
