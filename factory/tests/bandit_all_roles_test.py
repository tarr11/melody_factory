"""Tests for closed-loop BanditRouter across all roles + per-model token & USD cost normalization."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from factory.bandit import BanditRouter, DEFAULT_MODEL_CARDS, PoolQuotaSnapshot, build_arms_from_model_cards
from factory.chair import select_chair_reviewer
from factory.config import FactoryConfig, PoolConfig
from factory.reviewer import review_completed_run
from factory.spec import validate_acceptance_spec
from factory.state import FactoryStore
from factory.usage import unwrap_cli_output_and_usage
from factory.tests.review_coverage_test import PATCH_RE


def _init_repo(root: Path) -> tuple[Path, str, str]:
    repo = root / "repo"
    subprocess.run(["git", "init", "-b", "master", str(repo)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.com"], check=True)
    (repo / "CLAUDE.md").write_text("# Rules\n", encoding="utf-8")
    (repo / "docs" / "designs").mkdir(parents=True)
    (repo / "docs" / "designs" / "eng.md").write_text("# Draft v0\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "base"], check=True)
    base_sha = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
    (repo / "docs" / "designs" / "eng.md").write_text("# Clean\n\n## Back-of-the-Envelope & Concurrency\n| A | B |\n|---|---|\n| 1 | 1 |\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "update"], check=True)
    head_sha = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
    return repo, base_sha, head_sha


def _spec_text() -> str:
    return "\n".join(
        [
            "item: eng",
            "melody_class: architectural_design",
            "allowed_languages: docs",
            "## Outcome",
            "Define Public Engine Interface v0 seven-method trait.",
            "Specify Score release operator boundaries.",
            "Document Stage 1-5 deletion exit criteria.",
            "## Non-goals",
            "- Never put SQL ASTs in the public engine interface.",
            "- Never add `.rs` files under `open/control/`.",
            "- Never invent pre-launch state migrations.",
            "## Sketch",
            "```score",
            "release Prod for App {",
            "  use { Sqlite, LocalServer }",
            "}",
            "```",
        ]
    )


class BanditAllRolesAndTokenCostTests(unittest.TestCase):
    def test_intra_family_rates_and_strongest_preference(self) -> None:
        by_key = {c.card_key: c for c in DEFAULT_MODEL_CARDS}
        # Within Codex family: terra < sol < astra per MTok
        self.assertLess(by_key["codex:terra"].output_usd_per_mtok, by_key["codex:sol"].output_usd_per_mtok)
        self.assertLess(by_key["codex:sol"].output_usd_per_mtok, by_key["codex:astra"].output_usd_per_mtok)
        # Within Claude family: haiku < sonnet < fable per MTok
        self.assertLess(by_key["claude:haiku"].output_usd_per_mtok, by_key["claude:sonnet"].output_usd_per_mtok)
        self.assertLess(by_key["claude:sonnet"].output_usd_per_mtok, by_key["claude:fable"].output_usd_per_mtok)

        # Observations stay available without changing the configured preference.
        router = BanditRouter()
        a_key = "review_chair:astra:xhigh:codex"
        f_key = "review_chair:fable:xhigh:claude"
        for _ in range(25):
            router.record_outcome(a_key, clean_land=True, cost_usd=0.35, wall_minutes=3.0)
            router.record_outcome(f_key, clean_land=True, cost_usd=1.80, wall_minutes=4.0)

        quotas = {
            "codex": PoolQuotaSnapshot("codex", remaining_pct=98.0, hours_until_reset=4.5),
            "claude": PoolQuotaSnapshot("claude", remaining_pct=98.0, hours_until_reset=4.5),
            "agy": PoolQuotaSnapshot("agy", remaining_pct=0.0, hours_until_reset=4.5),
            "pi": PoolQuotaSnapshot("pi", remaining_pct=0.0, hours_until_reset=4.5),
        }
        wins = {"codex": 0, "claude": 0}
        for _ in range(100):
            ch = router.select_arm("review_chair", quotas, round_number=2)
            wins[ch.arm.pool] += 1
        self.assertEqual(wins["codex"], 100)

    def test_claude_and_codex_json_usage_unwrapping_and_pricing(self) -> None:
        inner_verdict = json.dumps(
            {
                "multiply_n_and_rtt_flaws": [],
                "concurrency_and_crash_bugs": [],
                "redundant_layers_or_stepping_stones": [],
                "spec_or_thesis_conflicts": [],
                "verdict": "approve",
                "rejection_reason": "none",
                "notes": "Clean.",
            }
        )
        claude_envelope = json.dumps(
            {
                "type": "result",
                "subtype": "success",
                "result": inner_verdict,
                "total_cost_usd": 0.4125,
                "usage": {
                    "input_tokens": 1500,
                    "cache_creation_input_tokens": 2500,
                    "cache_read_input_tokens": 40000,
                    "output_tokens": 900,
                },
            }
        )
        unwrapped, usage = unwrap_cli_output_and_usage(claude_envelope, pool="claude", model="fable")
        self.assertEqual(unwrapped, inner_verdict)
        self.assertEqual(usage.uncached_input_tokens, 1500)
        self.assertEqual(usage.cache_write_tokens, 2500)
        self.assertEqual(usage.cached_tokens, 40000)
        self.assertEqual(usage.output_tokens, 900)
        self.assertAlmostEqual(usage.est_cost_usd, 0.4125, places=4)

        # Codex text log fallback priced with sol vs astra rate cards
        _, u_sol = unwrap_cli_output_and_usage("done", log_text="tokens used\n50,000\n", pool="codex", model="sol")
        _, u_astra = unwrap_cli_output_and_usage("done", log_text="tokens used\n50,000\n", pool="codex", model="astra")
        self.assertEqual(u_sol.total_tokens, 50000)
        self.assertLess(u_sol.est_cost_usd, u_astra.est_cost_usd)

    def test_chair_routes_via_bandit_and_penalizes_overruled_weed_chasing_reviewers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, base_sha, head_sha = _init_repo(root)
            cfg = FactoryConfig(
                state_db_path=root / "factory.sqlite3",
                worktrees_root=root / "wts",
                score_gaps_dir=root / "gaps",
                runs_dir=root / "runs",
                repo_root=repo,
                pools={"codex": PoolConfig("codex"), "claude": PoolConfig("claude")},
                reviewer_commands={
                    "claude": ("/bin/echo", "{prompt_path}"),
                    "codex": ("/bin/echo", "{prompt_path}"),
                },
            )
            router = BanditRouter(build_arms_from_model_cards())
            sel = select_chair_reviewer(cfg, router=router, round_number=2)
            assert sel is not None
            self.assertIn(sel[0], {"claude", "codex"})
            self.assertTrue(any(a.task_class == "review_chair" and (a.pool, a.model, a.effort) == (sel[0], sel[1], sel[3]) for a in cfg.arms))

            # Verify Chair overruling a weed-only CLI reviewer records a failure in role_arm_outcomes & router
            fake_claude = root / "fake_claude.py"
            fake_claude.write_text(
                "#!/usr/bin/env python3\nimport json,re,sys\n"
                f"token = re.search({PATCH_RE.pattern!r}, open(sys.argv[1]).read())[1]\n"
                "print(json.dumps({'type':'result','total_cost_usd':0.22,'usage':{'input_tokens':500,'cache_read_input_tokens':5000,'output_tokens':300},'result':json.dumps({'multiply_n_and_rtt_flaws':[],'concurrency_and_crash_bugs':['PRAGMA nitpick'],'redundant_layers_or_stepping_stones':[],'spec_or_thesis_conflicts':[],'verdict':'reject','rejection_reason':'bug','notes':'PRAGMA nitpick','reviewed_patch':token})}))\n",
                encoding="utf-8",
            )
            fake_claude.chmod(0o755)
            cfg2 = FactoryConfig(
                state_db_path=root / "factory2.sqlite3",
                worktrees_root=root / "wts2",
                score_gaps_dir=root / "gaps2",
                runs_dir=root / "runs2",
                repo_root=repo,
                pools={"codex": PoolConfig("codex"), "claude": PoolConfig("claude")},
                reviewer_commands={"claude": (str(fake_claude), "{prompt_path}")},
            )
            store = FactoryStore(cfg2.state_db_path)
            try:
                store.upsert_item("eng", "Engine v0", pipeline_stage="design")
                spec = validate_acceptance_spec(_spec_text(), approved_by="Doug")
                store.attach_spec(spec)
                store.record_run_start(
                    run_id="run-eng-1",
                    item="eng",
                    worktree_slug="eng",
                    round_number=2,
                    arm_key="architectural_design:astra:xhigh:codex",
                    pid=999,
                    pgid=999,
                )
                row = store.get_item("eng")
                assert row is not None
                out = review_completed_run(
                    config=cfg2,
                    store=store,
                    run_id="run-eng-1",
                    item=row,
                    base_sha=base_sha,
                    head_sha=head_sha,
                    worktree_path=repo,
                    worker_pool="codex",
                    router=router,
                    review_stage="design_review",
                    round_number=2,
                    chair_fn=lambda *_: json.dumps(
                        {
                            "upheld": [],
                            "out_of_bounds": [
                                {"topic": "pragma-weeds", "finding": "PRAGMA nitpick", "why_out_of_bounds": "Stage 2 driver detail"}
                            ],
                            "escalate": None,
                            "rejection_reason": "none",
                            "summary": "Ruled PRAGMA nitpick out of bounds.",
                        }
                    ),
                )
                self.assertTrue(out.approved)
                live = store.query_live_arm_stats()
                claude_stats = [r for r in live if r["melody_class"] == "design_review" and r["pool"] == "claude"]
                self.assertEqual(len(claude_stats), 1)
                self.assertEqual(claude_stats[0]["failures"], 1)
                self.assertAlmostEqual(claude_stats[0]["avg_cost_usd"], 0.22, places=3)
            finally:
                store.close()


    def test_threaded_review_persists_429_without_lowering_design_capability(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, base, head = _init_repo(root)
            stub = root / "review.py"
            stub.write_text(
                "import json,re,sys\n"
                "if 'carbon' in sys.argv[1]:\n"
                "    sys.exit('HTTP 429 rate_limit_error')\n"
                f"token = re.search({PATCH_RE.pattern!r}, sys.stdin.read())[1]\n"
                "print(json.dumps(dict(verdict='approve', rejection_reason='none', notes='checked', reviewed_patch=token)))\n"
            )
            commands = {p: (sys.executable, str(stub), "{model}") for p in ("agy", "codex", "claude")}
            cfg = FactoryConfig(root / "state.db", root / "wt", root / "gaps", repo_root=repo,
                                pools={p: PoolConfig(p) for p in commands}, reviewer_commands=commands)
            store = FactoryStore(cfg.state_db_path)
            try:
                store.upsert_item("eng", "Engine v0", pipeline_stage="design")
                store.attach_spec(validate_acceptance_spec(_spec_text(), approved_by="Doug"))
                store.record_run_start(run_id="threaded", item="eng", worktree_slug="eng", round_number=1,
                                       arm_key="architectural_design:astra:xhigh:codex", pid=999, pgid=999)
                quotas = {p: PoolQuotaSnapshot(p, 90 if p == "agy" else 70, 4) for p in commands}
                result = review_completed_run(
                    config=cfg, store=store, run_id="threaded", item=store.get_item("eng"),
                    base_sha=base, head_sha=head, worktree_path=repo, worker_pool="codex",
                    router=BanditRouter(cfg.arms), review_stage="design_review", quotas=quotas,
                )
                self.assertTrue(result.approved)
                self.assertEqual(store.active_model_cooldowns(), {"agy:carbon"})
                self.assertEqual(set(result.reviewer_pool.split("+")), {"codex", "claude"})
                self.assertIn("astra", result.reviewer_model.split("+"))
            finally:
                store.close()

    def test_remaining_pct_gates_one_percent_reserve_only_without_distorting_cost(self) -> None:
        router = BanditRouter()
        # Equal pass rate & equal $0.50 USD cost on codex vs claude
        for _ in range(30):
            router.record_outcome("review_chair:astra:xhigh:codex", clean_land=True, cost_usd=0.50, wall_minutes=3.0)
            router.record_outcome("review_chair:fable:xhigh:claude", clean_land=True, cost_usd=0.50, wall_minutes=3.0)

        # Even if claude is at 5% remaining (> 1% reserve) and codex is at 95% remaining,
        # both are eligible, but the preferred model wins every time.
        quotas = {
            "codex": PoolQuotaSnapshot("codex", remaining_pct=95.0, hours_until_reset=4.5, reserve_pct=1.0),
            "claude": PoolQuotaSnapshot("claude", remaining_pct=5.0, hours_until_reset=4.5, reserve_pct=1.0),
            "agy": PoolQuotaSnapshot("agy", remaining_pct=0.0, hours_until_reset=4.5, reserve_pct=1.0),
            "pi": PoolQuotaSnapshot("pi", remaining_pct=0.0, hours_until_reset=4.5, reserve_pct=1.0),
        }
        picks = {"codex": 0, "claude": 0}
        for _ in range(200):
            ch = router.select_arm("review_chair", quotas, round_number=2)
            picks[ch.arm.pool] += 1
        self.assertEqual(picks, {"codex": 200, "claude": 0})

        # Once claude hits <= 1.0% reserve, it is cleanly gated out (100% -> codex)!
        quotas_at_reserve = {
            "codex": PoolQuotaSnapshot("codex", remaining_pct=95.0, hours_until_reset=4.5, reserve_pct=1.0),
            "claude": PoolQuotaSnapshot("claude", remaining_pct=1.0, hours_until_reset=4.5, reserve_pct=1.0),
            "agy": PoolQuotaSnapshot("agy", remaining_pct=0.5, hours_until_reset=4.5, reserve_pct=1.0),
            "pi": PoolQuotaSnapshot("pi", remaining_pct=0.0, hours_until_reset=4.5, reserve_pct=1.0),
        }
        for _ in range(20):
            ch = router.select_arm("review_chair", quotas_at_reserve, round_number=2)
            self.assertEqual(ch.arm.pool, "codex")


    def test_telemetry_roi_table_renders_api_equivalent_usd_and_passes_per_dollar(self) -> None:
        from dataclasses import asdict
        from factory.metrics import MetricsSnapshot, compute_quantified_telemetry
        from factory.web import render_telemetry_tab

        router = BanditRouter()
        router.record_outcome("design_review:astra:xhigh:codex", clean_land=True, cost_usd=1.40, wall_minutes=5.6)
        router.record_outcome("design_review:fable:xhigh:claude", clean_land=True, cost_usd=6.36, wall_minutes=11.0)
        snap = MetricsSnapshot(20, 2, 1.0, 10.0, 2.0, 0, 0, 0, True)
        telem = compute_quantified_telemetry(
            snapshot=snap,
            milestone_items=[],
            reviews=[],
            phase_spans=[],
            posteriors=list(router.posteriors.values()),
        )
        rows = telem.roi_by_class["design_review"]
        self.assertEqual(rows[0].model, "astra")
        self.assertGreater(rows[0].clean_passes_per_usd, rows[1].clean_passes_per_usd)
        html_out = render_telemetry_tab({"telemetry": asdict(telem), "recent_reviews": [], "pool_quotas": {}})
        self.assertIn('class="roi-table"', html_out)
        self.assertIn('<th class="num">Avg estimated cost</th>', html_out)
        self.assertIn('<th class="num">Avg time</th>', html_out)
        self.assertIn('<th class="num">Successes / $1</th>', html_out)
        self.assertNotIn("Quota / Min", html_out)

        # Verify per-item first-pass & scaled clock-hour estimates
        with tempfile.TemporaryDirectory() as tmp:
            s_est = FactoryStore(Path(tmp) / "est.sqlite3")
            try:
                s_est.upsert_item("m-1", "Compiler slice", task_class="compiler_k3_core", on_milestone=True, requires_spec=False)
                s_est.upsert_item("m-2", "Mechanical slice", task_class="mechanical_sync", on_milestone=True, requires_spec=False)
                est_map = s_est.compute_item_clock_estimates()
                self.assertGreater(est_map["m-1"]["first_pass_hours"], est_map["m-2"]["first_pass_hours"])
                self.assertGreater(est_map["m-1"]["scaled_hours"], est_map["m-1"]["first_pass_hours"])
            finally:
                s_est.close()


    def test_opus_and_terra_are_active_at_supported_levels(self) -> None:
        from factory.config import load_config

        arms = build_arms_from_model_cards()
        opus_classes = {a.task_class for a in arms if a.pool == "claude" and a.model == "opus"}
        terra_classes = {a.task_class for a in arms if a.pool == "codex" and a.model == "terra"}
        self.assertGreaterEqual(len(opus_classes), 12)
        self.assertEqual(terra_classes, {"mechanical_sync"})
        # Verify opus is 3x cheaper than fable per MTok on card priors
        cards = {c.card_key: c for c in DEFAULT_MODEL_CARDS}
        self.assertLess(cards["claude:opus"].cost_prior_usd_for("high"), cards["claude:fable"].cost_prior_usd_for("high"))

        # Verify external TOML model_cli_ids mapping resolves opus and terra cleanly on any host
        with tempfile.TemporaryDirectory() as tmp_cfg_dir:
            cfg_toml = Path(tmp_cfg_dir) / "factory.toml"
            cfg_toml.write_text(
                "[model_cli_ids]\nopus = \"opus\"\nterra = \"gpt-6.1-terra\"\n",
                encoding="utf-8",
            )
            ext_cfg = load_config(cfg_toml)
            self.assertEqual(ext_cfg.resolve_cli_model("opus"), "opus")
            self.assertEqual(ext_cfg.resolve_cli_model("terra"), "gpt-6.1-terra")

        router = BanditRouter(arms)
        self.assertEqual(router.select_arm("mechanical_sync", {}, allowed_pools={"codex"}).arm.model, "terra")
        self.assertTrue(router.has_available_arm("design_review", {}, allowed_pools={"claude"}))

    def test_reserve_pct_threshold_excludes_pool_across_all_roles(self) -> None:
        from factory.bandit import BanditRouter, PoolQuotaSnapshot
        from factory.chair import select_chair_reviewer
        from factory.config import FactoryConfig, PoolConfig
        from factory.proxy import select_proxy_arm
        from factory.reviewer import select_cross_vendor_reviewer, select_dual_red_team_reviewers
        from factory.steward import select_steward_arm

        cfg = FactoryConfig(
            state_db_path=Path("/tmp/test-res-5pct.sqlite3"),
            worktrees_root=Path("/tmp/wts"),
            score_gaps_dir=Path("/tmp/gaps"),
            pools={
                "agy": PoolConfig("agy", reserve_pct=5.0),
                "claude": PoolConfig("claude", reserve_pct=1.0),
                "codex": PoolConfig("codex", reserve_pct=1.0),
            },
            reviewer_commands={
                "agy": ("agy", "{prompt_path}"),
                "claude": ("claude", "{prompt_path}"),
                "codex": ("codex", "{prompt_path}"),
            },
        )
        router = BanditRouter(cfg.arms)
        quotas = {
            "agy": PoolQuotaSnapshot("agy", remaining_pct=69.0, hours_until_reset=5.0, weekly_remaining_pct=5.0, reserve_pct=5.0),
            "claude": PoolQuotaSnapshot("claude", remaining_pct=90.0, hours_until_reset=5.0, weekly_remaining_pct=65.0, reserve_pct=1.0),
            "codex": PoolQuotaSnapshot("codex", remaining_pct=80.0, hours_until_reset=5.0, weekly_remaining_pct=80.0, reserve_pct=1.0),
        }
        self.assertTrue(quotas["agy"].exhausted)
        for _ in range(25):
            self.assertNotEqual(router.select_arm("single_module_rust", quotas, round_number=1).arm.pool, "agy")
        rev1 = select_cross_vendor_reviewer(cfg, "claude", router=router, quotas=quotas)
        assert rev1 is not None
        self.assertEqual(rev1[0], "codex")
        dual = select_dual_red_team_reviewers(cfg, "claude", router=router, quotas=quotas)
        self.assertEqual([d[0] for d in dual], ["codex", "claude"])
        chair = select_chair_reviewer(cfg, router=router, quotas=quotas)
        assert chair is not None
        self.assertIn(chair[0], {"claude", "codex"})
        stew = select_steward_arm(cfg, router=router, quotas=quotas)
        assert stew is not None
        self.assertIn(stew[0], {"claude", "codex"})
        prx = select_proxy_arm(cfg, router=router, quotas=quotas)
        assert prx is not None
        self.assertIn(prx[0], {"claude", "codex"})

    def test_pi_ndjson_usage_pool_cli_resolution_and_cross_vendor_family(self) -> None:
        from factory.config import FactoryConfig, PoolConfig
        from factory.reviewer import select_cross_vendor_reviewer
        from factory.usage import unwrap_cli_output_and_usage

        ndjson = "\n".join([
            json.dumps({"type": "session", "version": 3, "id": "s1"}),
            json.dumps({
                "type": "turn_end",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "inspecting files..."}],
                    "usage": {"input": 1000, "output": 50, "cacheRead": 200, "cacheWrite": 100, "reasoning": 20, "cost": {"total": 0, "totalFromProvider": False}},
                },
            }),
            json.dumps({
                "type": "turn_end",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "thinking", "thinking": "done"}, {"type": "text", "text": '{"verdict":"approve"}'}],
                    "usage": {"input": 500, "output": 10, "cacheRead": 800, "cacheWrite": 0, "reasoning": 5, "cost": {"total": 0, "totalFromProvider": False}},
                },
            }),
            json.dumps({"type": "agent_settled", "aborted": False}),
        ])
        unwrapped, usage = unwrap_cli_output_and_usage(ndjson, pool="pi", model="carbon")
        self.assertEqual(unwrapped, '{"verdict":"approve"}')
        self.assertEqual(usage.uncached_input_tokens, 1500)
        self.assertEqual(usage.cache_write_tokens, 100)
        self.assertEqual(usage.cached_tokens, 1000)
        self.assertEqual(usage.output_tokens, 85)
        self.assertGreater(usage.est_cost_usd, 0.0)

        cfg = FactoryConfig(
            state_db_path=Path("/tmp/test-pi.sqlite3"),
            worktrees_root=Path("/tmp/test-pi-wt"),
            score_gaps_dir=Path("/tmp/test-pi-gaps"),
            pools={
                "agy": PoolConfig(pool_id="agy"),
                "pi": PoolConfig(pool_id="pi"),
                "claude": PoolConfig(pool_id="claude"),
            },
            model_cli_ids={
                "carbon:high": "gemini-4-carbon-high",
                "pi:carbon:high": "google-ai-ultra/gemini-4-carbon:high",
                "pi:neon:high": "google-ai-ultra/gemini-4-neon:high",
                "pi:hydrogen:high": "google-ai-ultra/gemini-4-hydrogen:high",
            },
            reviewer_commands={
                "agy": ("agy", "{model}"),
                "pi": ("pi", "{model}"),
                "claude": ("claude", "{model}"),
            },
        )
        self.assertEqual(cfg.resolve_cli_model("carbon", "high", pool="agy"), "gemini-4-carbon-high")
        self.assertEqual(cfg.resolve_cli_model("carbon", "high", pool="pi"), "google-ai-ultra/gemini-4-carbon:high")

        router = BanditRouter(cfg.arms)
        quotas = {
            "agy": PoolQuotaSnapshot("agy", remaining_pct=90.0, hours_until_reset=5.0, weekly_remaining_pct=90.0),
            "pi": PoolQuotaSnapshot("pi", remaining_pct=100.0, hours_until_reset=5.0, weekly_remaining_pct=100.0),
            "claude": PoolQuotaSnapshot("claude", remaining_pct=90.0, hours_until_reset=5.0, weekly_remaining_pct=90.0),
        }
        # Pi and AGY share Google Gemini vendor family -> Pi worker is reviewed by Claude, never AGY
        for _ in range(15):
            rev = select_cross_vendor_reviewer(cfg, "pi", router=router, quotas=quotas)
            assert rev is not None
            self.assertEqual(rev[0], "claude")


if __name__ == "__main__":
    unittest.main()
