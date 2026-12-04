"""Tests for Doug's Proxy (`product_proxy`), unreviewed attribution, red-line parking, overrides, and read-only web UI."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from factory.bandit import BanditRouter, build_arms_from_model_cards
from factory.config import FactoryConfig, PoolConfig
from factory.proxy import adjudicate_escalation_via_proxy, build_milestone_review_digest
from factory.state import FactoryStore
from factory.web import render_decisions_tab


class DougProxyTests(unittest.TestCase):
    def test_proxy_decides_reversible_fork_marks_unreviewed_and_supports_override_penalty(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mem = root / "memory"
            mem.mkdir()
            (mem / "MEMORY.md").write_text("- [Declare once](declare-once-principle.md)\n", encoding="utf-8")
            cfg = FactoryConfig(
                state_db_path=root / "factory.sqlite3",
                worktrees_root=root / "wts",
                score_gaps_dir=root / "gaps",
                runs_dir=root / "runs",
                shared_memory_dir=mem,
                repo_root=root,
                pools={"codex": PoolConfig("codex")},
            )
            store = FactoryStore(cfg.state_db_path)
            router = BanditRouter(build_arms_from_model_cards())
            try:
                store.upsert_item("r5-std", "Add join_bytes helper", requires_spec=False)
                item = store.get_item("r5-std")
                assert item is not None

                dec = adjudicate_escalation_via_proxy(
                    config=cfg,
                    store=store,
                    router=router,
                    quotas=None,
                    item=item,
                    run_id="run-1",
                    source_role="review_chair",
                    question="Should Std gain join_bytes or keep it in chord?",
                    recommendation="Put join_bytes in chord to keep Std small.",
                    proxy_fn=lambda _prompt, _it: json.dumps(
                        {
                            "action": "decide_and_continue",
                            "decision_made": "Keep join_bytes in a reusable Score chord rather than Std.",
                            "why": "CLAUDE.md keeps Std small.",
                            "undo_how": "Move to Std in a 20-line follow-up if needed across planner.",
                            "reserved_reason": None,
                        }
                    ),
                )
                self.assertEqual(dec.action, "decide_and_continue")
                digest = build_milestone_review_digest(store)
                self.assertEqual(len(digest["unreviewed_proxy_guesses"]), 1)
                self.assertEqual(len(digest["parked_for_doug"]), 0)

                html_tab = render_decisions_tab({"proxy_decisions": store.list_proxy_decisions()})
                self.assertIn("Proxy guess &middot; unreviewed by Doug", html_tab.replace("·", "&middot;"))
                self.assertNotIn("<form", html_tab)

                # Override by Doug via agy re-queues item with Doug's direction
                d_id = int(digest["unreviewed_proxy_guesses"][0]["id"])
                store.override_proxy_decision(d_id, "Actually expose Std.join_bytes directly")
                updated = store.get_item("r5-std")
                assert updated is not None
                self.assertEqual(updated.status, "queued")
                self.assertIn("Doug Override", updated.diagnosis_note or "")
            finally:
                store.close()

    def test_proxy_parks_reserved_red_line_for_doug_via_agy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = FactoryConfig(
                state_db_path=root / "factory.sqlite3",
                worktrees_root=root / "wts",
                score_gaps_dir=root / "gaps",
                repo_root=root,
                pools={"codex": PoolConfig("codex")},
            )
            store = FactoryStore(cfg.state_db_path)
            try:
                store.upsert_item("gate-edit", "Gate edit", requires_spec=False)
                item = store.get_item("gate-edit")
                assert item is not None
                dec = adjudicate_escalation_via_proxy(
                    config=cfg,
                    store=store,
                    router=None,
                    quotas=None,
                    item=item,
                    run_id="run-g",
                    source_role="factory_steward",
                    question="May we skip push-gate check X?",
                    recommendation="Do not loosen push-gate without Doug.",
                    proxy_fn=lambda _p, _it: json.dumps(
                        {
                            "action": "park_for_doug",
                            "decision_made": "Ask Doug via agy whether check X in push-gate may be relaxed.",
                            "why": "Loosening push-gate is on Doug's reserved red-line list.",
                            "undo_how": "N/A — parked before change.",
                            "reserved_reason": "loosen_gate_or_security",
                        }
                    ),
                )
                self.assertEqual(dec.action, "park_for_doug")
                digest = build_milestone_review_digest(store)
                self.assertEqual(len(digest["parked_for_doug"]), 1)
            finally:
                store.close()

    def test_extract_plain_goal_preserves_backticked_nouns_and_paths(self) -> None:
        from factory.web_detail import _extract_plain_goal

        spec = (
            "item: stage1b-probe-rust\n"
            "## Outcome\n"
            "- Remove `alert_email`, `email_provider`, and `SendAlert` layout encoding in `open/control/melody-probe/src/lib.rs`.\n"
        )
        goal = _extract_plain_goal({"title": "Stage 1b", "human_summary": None, "spec_text": spec})
        self.assertEqual(
            goal,
            "Remove alert_email, email_provider, and SendAlert layout encoding in open/control/melody-probe/src/lib.rs.",
        )

    def test_proxy_decisions_injected_into_reviewer_and_chair_prompts(self) -> None:
        from factory.chair import build_chair_prompt
        from factory.reviewer import build_cold_review_prompt

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = FactoryStore(root / "state.sqlite3")
            try:
                store.upsert_item("staged-doc", "Staged doc", requires_spec=False)
                store.record_proxy_decision(
                    item="staged-doc",
                    run_id="run-1",
                    source_role="factory_steward",
                    question="Split design into per-step designs starting with Step 1?",
                    decision_made="Yes, split the work and review Step 1 first.",
                    why="Smaller slices avoid full-document review ping-pong.",
                    undo_how="Merge step designs at milestone review.",
                )
                item = store.get_item("staged-doc")
                assert item is not None
                decs = store.list_proxy_decisions(item="staged-doc")
                rev_prompt = build_cold_review_prompt(
                    item=item,
                    claude_md_text="# Rules",
                    diff_stat="1 file changed",
                    unified_diff="+Step 1",
                    review_stage="design_review",
                    proxy_decisions=decs,
                )
                chair_prompt = build_chair_prompt(
                    item=item,
                    review_stage="design_review",
                    claude_md_text="# Rules",
                    memory_index_text="",
                    diff_stat="1 file changed",
                    unified_diff="+Step 1",
                    worktree_path=None,
                    settled_out_of_bounds=[],
                    reviewer_rejections=[("codex", "astra", "bug", "Stage 3 missing")],
                    proxy_decisions=decs,
                )
                self.assertIn("Authoritative Scope Rulings", rev_prompt)
                self.assertIn("Yes, split the work and review Step 1 first.", rev_prompt)
                self.assertIn("Authoritative Scope Rulings", chair_prompt)
                self.assertIn("Yes, split the work and review Step 1 first.", chair_prompt)
            finally:
                store.close()

    def test_cli_check_citations_invokes_verify_changed_markdown_citations(self) -> None:
        import subprocess
        from factory.cli import main as cli_main

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_file = root / "factory.toml"
            wt = root / "repo"
            wt.mkdir()
            subprocess.run(["git", "-C", str(wt), "init", "-q"], check=True)
            subprocess.run(["git", "-C", str(wt), "config", "user.email", "t@example.com"], check=True)
            subprocess.run(["git", "-C", str(wt), "config", "user.name", "Test"], check=True)
            (wt / "README.md").write_text("# Root\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(wt), "add", "README.md"], check=True)
            subprocess.run(["git", "-C", str(wt), "commit", "-q", "-m", "base"], check=True)
            base_sha = subprocess.run(
                ["git", "-C", str(wt), "rev-parse", "HEAD"], capture_output=True, text=True, check=True
            ).stdout.strip()
            (wt / "NOTE.md").write_text("See [Root](README.md).\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(wt), "add", "NOTE.md"], check=True)
            subprocess.run(["git", "-C", str(wt), "commit", "-q", "-m", "head"], check=True)
            cfg_file.write_text(
                f'repo_root = "{wt}"\nstate_db_path = "{root / "s.db"}"\nworktrees_root = "{root / "wt"}"\nscore_gaps_dir = "{root / "gaps"}"\n',
                encoding="utf-8",
            )
            rc = cli_main(["--config", str(cfg_file), "check-citations", "--worktree", str(wt), "--base", base_sha])
            self.assertEqual(rc, 0)

    def test_429_model_cooldown_parses_reset_and_fails_over_across_models_and_pools(self) -> None:
        import sys
        from factory.bandit import BanditRouter, PoolQuotaSnapshot, build_arms_from_model_cards, parse_429_cooldown_seconds
        from factory.reviewer import _invoke_one_cli_reviewer

        # 1. Calendar reset parsing ("resets Dec 10, 3am (America/Los_Angeles)") and relative fallback
        msg = 'is_error=true api_error=usage_limit_reached "You\'ve hit your Fable limit · resets Dec 10, 3am (America/Los_Angeles)"'
        cd = parse_429_cooldown_seconds(msg, now=1796390000.0)
        self.assertIsNotNone(cd)
        assert cd is not None
        self.assertGreater(cd, 3600.0)
        self.assertEqual(parse_429_cooldown_seconds("plain compile failure"), None)
        self.assertEqual(parse_429_cooldown_seconds("HTTP 429 rate_limit_error"), 900.0)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = FactoryStore(root / "state.sqlite3")
            try:
                # 2. Store + BanditRouter skip cooled-down pool:model until expiry
                store.record_model_cooldown("claude", "fable", 1800.0, now=1000.0)
                self.assertEqual(store.active_model_cooldowns(now=1500.0), {"claude:fable"})
                self.assertEqual(store.active_model_cooldowns(now=2900.0), set())

                arms = build_arms_from_model_cards()
                router = BanditRouter(arms, explore_rate=0.0)
                router.set_model_cooldowns(store.active_model_cooldowns(now=1500.0))
                quotas = {
                    "claude": PoolQuotaSnapshot("claude", 100.0, 5.0),
                    "codex": PoolQuotaSnapshot("codex", 80.0, 5.0),
                    "agy": PoolQuotaSnapshot("agy", 3.0, 5.0, reserve_pct=5.0),
                }
                for _ in range(20):
                    ch = router.select_arm("compiler_k3_core", quotas, round_number=2)
                    self.assertNotEqual(f"{ch.arm.pool}:{ch.arm.model}", "claude:fable")
                    self.assertNotEqual(ch.arm.pool, "agy")

                # 3. Cross-pool review failover when claude models 429 -> fails over to codex without raising!
                mock_cli = root / "mock_rev.py"
                mock_cli.write_text(
                    "import sys\n"
                    "m = sys.argv[1]\n"
                    "if m in ('fable', 'opus', 'sonnet'):\n"
                    "    print('{\"is_error\": true, \"api_error_status\": 429, \"message\": \"usage_limit_reached\"}')\n"
                    "    raise SystemExit(1)\n"
                    "print('{\"verdict\": \"approve\", \"rejection_reason\": \"none\", \"notes\": \"ok\"}')\n",
                    encoding="utf-8",
                )
                cmd_tpl = (sys.executable, str(mock_cli), "{model}")
                cfg = FactoryConfig(
                    state_db_path=root / "state.sqlite3",
                    worktrees_root=root / "wts",
                    score_gaps_dir=root / "gaps",
                    repo_root=root,
                    pools={"claude": PoolConfig("claude"), "codex": PoolConfig("codex"), "agy": PoolConfig("agy", reserve_pct=5.0)},
                    reviewer_commands={"claude": cmd_tpl, "codex": cmd_tpl, "agy": cmd_tpl},
                    reviewer_models={"claude": ("fable", "high"), "codex": ("astra", "high"), "agy": ("carbon", "high")},
                )
                p_file = root / "prompt.md"
                p_file.write_text("review prompt", encoding="utf-8")
                out_pool, out_model, _eff, raw = _invoke_one_cli_reviewer(
                    selected=("claude", "fable", "fable", "high", cmd_tpl),
                    run_dir=root,
                    prompt_path=p_file,
                    worktree_path=root,
                    git_common=str(root),
                    run_id="r1",
                    item_id="it1",
                    config=cfg,
                    store=store,
                    router=router,
                    quotas=quotas,
                    worker_pool="agy",
                    now=1500.0,
                )
                self.assertEqual(out_pool, "codex")
                self.assertEqual(out_model, "astra")
                self.assertIn('"verdict": "approve"', raw)
                cooled_after = store.active_model_cooldowns(now=1500.0)
                self.assertIn("claude:fable", cooled_after)
                self.assertIn("claude:opus", cooled_after)
                self.assertIn("claude:sonnet", cooled_after)
                self.assertNotIn("agy:carbon", cooled_after)
            finally:
                store.close()

    def test_cancelled_and_abandoned_items_excluded_from_home_queued_and_specs(self) -> None:
        from factory.web import build_status_payload

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = FactoryConfig(
                state_db_path=root / "state.sqlite3",
                worktrees_root=root / "wts",
                score_gaps_dir=root / "gaps",
                repo_root=root,
                pools={"codex": PoolConfig("codex")},
            )
            store = FactoryStore(cfg.state_db_path)
            try:
                store.upsert_item("retired-parent", "Retired Parent", requires_spec=False, on_milestone=True)
                store.update_item_state("retired-parent", status="cancelled")
                store.upsert_item("live-child", "Live Child", requires_spec=False, on_milestone=True)
                payload = build_status_payload(cfg, store)
                qp_ids = [x["item"] for x in payload["inbox"]["queued_or_paused"]]
                ms_ids = [x["item"] for x in payload["inbox"]["left_to_milestone"]]
                self.assertNotIn("retired-parent", qp_ids)
                self.assertNotIn("retired-parent", ms_ids)
                self.assertIn("live-child", qp_ids)
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
