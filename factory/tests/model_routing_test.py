"""Route selection using real card defaults, isolated SQLite state and stubbed CLIs."""
from contextlib import redirect_stdout
from dataclasses import replace
from io import StringIO
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from factory.bandit import ArmSpec, BanditRouter, PoolQuotaSnapshot, STRONGEST
from factory.cli import main
from factory.config import FactoryConfig, PoolConfig, load_config
from factory.dispatcher import Dispatcher
from factory.quota import probe_pool_quota
from factory.reviewer import _invoke_one_cli_reviewer, select_cross_vendor_reviewer
from factory.state import FactoryStore
from factory.web import build_status_payload
from factory.worker import build_configured_worker_command


class ModelRoutingTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        commands = {"codex": ("codex", "-m", "{model}", "-c", "model_reasoning_effort={effort}"),
                    "agy": ("agy", "--model", "{model}")}
        self.cfg = FactoryConfig(
            self.root / "state.db", self.root / "wt", self.root / "gaps", repo_root=self.root,
            pools={p: PoolConfig(p, max_slots=1) for p in commands},
            worker_commands=commands, reviewer_commands=commands,
        )
        self.store = FactoryStore(self.cfg.state_db_path)
        self.addCleanup(self.store.close)
        self.store.upsert_item("slice", "Compiler cleanup", task_class="cross_crate_plumbing",
                               requires_spec=False)
        self.row = self.store.get_item("slice")
        self.quotas = {"codex": PoolQuotaSnapshot("codex", 80, 3),
                       "agy": PoolQuotaSnapshot("agy", 60, 2)}
        self.dispatcher = Dispatcher(self.cfg, self.store)

    def test_same_class_different_scope_selects_different_worker_and_effort(self):
        for spec, mode, model in (
            ("## Outcome\nSever the remaining reverse dependencies.",
             "strongest_preferred", "gpt-6.3-astra"),
            ("## Outcome\nUpdate all callers.\n## Non-goals\nChange compiler invariants.",
             "middle_preferred", "gemini-4-neon-xhigh"),
        ):
            with self.subTest(spec=spec):
                row = replace(self.row, spec_text=spec)
                choice = self.dispatcher.worker_choice(row, self.quotas)
                self.assertEqual((choice.mode, choice.arm.effort), (mode, "xhigh"))
                argv = build_configured_worker_command(
                    config=self.cfg, run_id="test", row=row, routing=choice,
                    worktree_path=self.root, brief_path=self.root / "brief",
                )
                self.assertIn(model, argv)
                if choice.arm.pool == "codex":
                    self.assertIn("model_reasoning_effort=xhigh", argv)
                    reviewer = select_cross_vendor_reviewer(
                        self.cfg, "codex", quotas=self.quotas, level=row.routing_level,
                    )
                    self.assertEqual(reviewer[1:4], ("carbon", "gemini-4-carbon-high", "high"))

    def test_dispatch_records_resolved_version_and_releases_slot_after_worker_exits(self):
        run = self.dispatcher.dispatch_one("slice", base_sha="a" * 40, quotas=self.quotas,
                                           launcher=lambda *_: (987654, 987654))
        record = self.store.get_run(run.run_id)
        self.assertEqual(record["cli_model"], "gemini-4-neon-xhigh")
        self.assertEqual(record["routing_mode"], "middle_preferred")
        busy = Dispatcher(self.cfg, self.store)
        self.assertEqual(busy.worker_choice(self.row, self.quotas).arm.pool, "codex")
        run_dir = self.cfg.effective_runs_dir / run.run_id
        run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / "exit.json").write_text('{"exit_code": 0}')
        ready = Dispatcher(self.cfg, self.store)
        self.assertEqual(ready.worker_choice(self.row, self.quotas).arm.model, "neon")

    def test_capacity_uses_the_tighter_window_after_reserve(self):
        router = self.dispatcher.router
        self.quotas["codex"] = PoolQuotaSnapshot("codex", 90, 2, weekly_remaining_pct=65, reserve_pct=10)
        focused = router.select_arm("mechanical_sync", self.quotas)
        self.assertEqual((focused.mode, focused.arm.pool), ("focused_capacity", "agy"))
        self.assertEqual(router.select_arm("diagnosis", self.quotas).arm.model, "astra")
        self.quotas["codex"] = replace(self.quotas["codex"], weekly_remaining_pct=10)
        self.assertEqual(router.select_arm("diagnosis", self.quotas).arm.model, "carbon")
        self.quotas["agy"] = replace(self.quotas["agy"], remaining_pct=0)
        blockers = set()
        self.assertIsNone(router.choose("diagnosis", self.quotas, blockers=blockers))
        self.assertEqual(blockers, {"agy has no usable quota", "codex has no usable quota"})
        self.assertIsNone(select_cross_vendor_reviewer(self.cfg, "codex", quotas=self.quotas))

    def test_meter_failure_and_incompatible_runner_do_not_grant_capacity(self):
        unknown = PoolConfig("agy", usage_tsv_key="agy")
        cfg = replace(self.cfg, usage_history_tsv=self.root / "missing.tsv")
        self.assertTrue(probe_pool_quota(unknown, cfg).exhausted)
        cfg = replace(cfg, worker_commands={"codex": ("codex",), "agy": ()})
        choice = Dispatcher(cfg, self.store).worker_choice(self.row, self.quotas)
        self.assertEqual(choice.arm.pool, "codex")
        with self.assertRaisesRegex(ValueError, "model card"):
            replace(cfg, arms=(ArmSpec("diagnosis", "invented", "xhigh", "codex", 3),))

    def test_429_reselects_at_original_level_in_fresh_session_and_skips_cooled_parts(self):
        router = self.dispatcher.router
        selected = select_cross_vendor_reviewer(
            self.cfg, "codex", router=router, quotas=self.quotas, review_stage="design_review",
        )
        self.assertEqual(selected[1], "carbon")
        prompt = self.root / "prompt"
        prompt.write_text("Review this design")
        success = subprocess.CompletedProcess([], 0, b'{"verdict": "approve"}', b"")
        limited = subprocess.CompletedProcess([], 1, b"", b"HTTP 429 rate_limit_error")
        with patch("factory.reviewer.subprocess.run", side_effect=[limited, success, success]) as run:
            for part in ("a", "b"):
                result = _invoke_one_cli_reviewer(
                    selected=selected, config=self.cfg, store=self.store, router=router,
                    quotas=self.quotas, worker_pool="codex", review_stage="design_review",
                    run_dir=self.root, prompt_path=prompt, worktree_path=self.root,
                    git_common=str(self.root), run_id="review", item_id="slice", suffix=part,
                )
                self.assertEqual(result[:3], ("codex", "astra", "xhigh"))
            self.assertEqual([c.args[0][0] for c in run.call_args_list], ["agy", "codex", "codex"])
        self.assertEqual(self.store.active_model_cooldowns(), {"agy:carbon"})
        router.mark_model_cooled_down("codex", "astra")
        self.assertIsNone(select_cross_vendor_reviewer(
            self.cfg, "codex", router=router, quotas=self.quotas, level=STRONGEST,
        ))

    def test_preview_and_status_explain_unavailable_capacity_without_dispatch(self):
        path = self.root / "config.json"
        path.write_text(json.dumps({
            "state_db_path": str(self.cfg.state_db_path),
            "worker_commands": self.cfg.worker_commands,
            "reviewer_commands": self.cfg.reviewer_commands,
            "pools": {"codex": {"reserve_pct": 100}, "agy": {}},
        }))
        output = StringIO()
        with redirect_stdout(output):
            self.assertEqual(main(["--config", str(path), "route-model", "--item", "slice"]), 0)
        self.assertEqual(json.loads(output.getvalue())["cli_model"], "gemini-4-neon-xhigh")
        self.assertEqual(self.store.get_flag("live_pool_quotas"), "")
        self.assertFalse(self.store.list_active_runs())
        for model in ("neon", "carbon"):
            self.store.record_model_cooldown("agy", model, 300)
        with self.assertRaisesRegex(ValueError, "no usable quota"):
            main(["--config", str(path), "route-model", "--item", "slice"])
        status = build_status_payload(load_config(path), self.store)
        reason = status["inbox"]["queued_or_paused"][0]["routing_blocker"]
        self.assertIn("agy:neon is cooling down", reason)
        self.assertIn("codex has no usable quota", reason)

    def test_history_cannot_upgrade_an_arm_or_add_a_subscription(self):
        router = BanditRouter([ArmSpec("diff_review", "sol", "xhigh", "codex", 2)])
        router.load_posterior(ArmSpec("diff_review", "sol", "xhigh", "codex", 3),
                              alpha=100, beta=1, observations=100, ewma_quota_pct=1, ewma_wall_min=1)
        self.assertIsNone(router.choose("diff_review", self.quotas, level=STRONGEST))
        self.assertIsNone(router.choose("diff_review", {"agy": self.quotas["agy"]}))
