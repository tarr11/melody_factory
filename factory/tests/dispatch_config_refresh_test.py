"""A restored capacity window cannot be reused by an older dispatcher."""
from contextlib import closing
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from factory.cli import main
from factory.config import load_config, StaleConfigurationError
from factory.dispatcher import Dispatcher, FactoryRepairPromoted, TickSummary
from factory.state import FactoryStore


class DispatchConfigRefreshTests(unittest.TestCase):
    def write_config(self, root, model="window-model"):
        path = root / "factory.json"
        path.write_text(json.dumps({
            "repo_root": str(root), "state_db_path": str(root / "state.db"),
            "pools": {"codex": {}},
            "model_cli_ids": {"astra": model},
            "class_routing": {"architectural_design": ["codex:astra:high"]},
            "worker_commands": {"codex": ["codex", "-m", "{model}"]},
        }))
        return path

    def test_restoration_during_worktree_setup_defers_without_consuming_a_round(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = self.write_config(root)
            config = load_config(path)
            with closing(FactoryStore(config.state_db_path)) as store:
                store.upsert_item("task", "Task", task_class="architectural_design", requires_spec=False)
                disp = Dispatcher(config, store)
                with patch("factory.dispatcher.prepare_git_worktree",
                           side_effect=lambda **_: self.write_config(root, "normal-model")), \
                     patch("factory.dispatcher.write_worker_brief", return_value=root / "brief"), \
                     patch("factory.dispatcher.build_configured_worker_command", return_value=["codex"]), \
                     patch("factory.dispatcher.launch_in_session") as launch:
                    self.assertEqual(disp._dispatch_eligible_batch(quotas={}, host_overloaded=False,
                        explicit_base_sha="a" * 40, cached_default_base=[], now=10), [])
                    launch.assert_not_called()
                self.assertEqual(store.get_item("task").status, "queued")
                self.assertEqual(store.get_item("task").round_count, 0)
                self.assertEqual(store.list_runs(), [])
                fresh = load_config(path)
                self.assertEqual(fresh.resolve_cli_model("astra"), "normal-model")
                run = Dispatcher(fresh, store).dispatch_one("task", base_sha="a" * 40, quotas={},
                                                            launcher=lambda *_: (999, 999))
                self.assertEqual(run.routing.arm.effort, "high")

    def test_changed_or_missing_source_blocks_each_launch_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = self.write_config(root)
            config = load_config(path)
            with closing(FactoryStore(config.state_db_path)) as store:
                store.upsert_item("task", "Task", task_class="architectural_design", requires_spec=False)
                for custom_launcher in (False, True):
                    self.write_config(root)
                    disp = Dispatcher(config, store)
                    def build(*_):
                        self.write_config(root, "normal-model")
                        return ["codex"]
                    with patch("factory.dispatcher.launch_in_session") as launch:
                        with self.assertRaises(StaleConfigurationError):
                            disp.dispatch_one("task", base_sha="a" * 40, quotas={}, cmd_builder=build,
                                launcher=launch if custom_launcher else None)
                        launch.assert_not_called()
                path.unlink()
                with self.assertRaises(StaleConfigurationError):
                    config.ensure_current_source()
                self.assertEqual(store.list_runs(), [])
                self.assertEqual(store.get_item("task").round_count, 0)

    def test_daemon_reloads_between_ticks_and_preserves_db_override(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = self.write_config(root)
            override = root / "override.db"
            def tick(**_):
                self.write_config(root, "normal-model")
                return TickSummary((), None, (), 0)
            with patch("factory.cli.Dispatcher") as dispatcher, patch("factory.cli.time.sleep"):
                dispatcher.return_value.tick.side_effect = tick
                self.assertEqual(main(["--config", str(path), "--state-db", str(override),
                                       "daemon", "--max-ticks", "2"]), 0)
                configs = [call.args[0] for call in dispatcher.call_args_list]
                self.assertEqual([c.resolve_cli_model("astra") for c in configs],
                                 ["window-model", "normal-model"])
                self.assertEqual([c.state_db_path for c in configs], [override, override])

    def test_daemon_restarts_interpreter_after_promotion_with_remaining_ticks(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            options = ["--config", str(self.write_config(root)), "--state-db", str(root / "override.db")]
            with (patch("factory.cli.Dispatcher.tick", side_effect=FactoryRepairPromoted(0)) as tick,
                  patch("factory.cli.time.sleep"), patch("factory.cli.os.execv", side_effect=SystemExit) as restart,
                  self.assertRaises(SystemExit)):
                main([*options, "daemon", "--max-ticks", "3"])
            tick.assert_called_once()
            command = restart.call_args.args[1]
            self.assertEqual(command[1:3], ["-m", "factory.cli"])
            from factory.cli import build_parser
            args = build_parser().parse_args(command[3:])
            self.assertEqual((args.command, args.max_ticks, args.state_db), ("daemon", 2, options[-1]))

    def test_daemon_reloads_when_a_detached_role_promotes_factory(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            options = ["--config", str(self.write_config(root)), "--state-db", str(root / "override.db")]
            with (patch("factory.split_review._factory_revision", side_effect=["before", "after"]),
                  patch("factory.cli.Dispatcher.tick", return_value=TickSummary((), None, (), 0)) as tick,
                  patch("factory.cli.time.sleep"), patch("factory.cli.os.execv", side_effect=SystemExit) as restart,
                  self.assertRaises(SystemExit)):
                main([*options, "daemon", "--max-ticks", "2"])
            tick.assert_called_once()
            self.assertEqual(restart.call_args.args[1][-2:], ["--max-ticks", "1"])

    def test_pool_disabled_models_excludes_arms_while_preserving_model_cards(self):
        from factory.bandit import BanditRouter, PoolQuotaSnapshot

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "factory.json"
            path.write_text(json.dumps({
                "repo_root": str(root),
                "state_db_path": str(root / "state.db"),
                "pools": {
                    "claude": {"cancelling": True, "disabled_models": ["sonnet"]},
                    "codex": {},
                    "agy": {},
                },
            }))
            cfg = load_config(path)
            self.assertFalse(any(a.pool == "claude" and a.model == "sonnet" for a in cfg.arms))
            self.assertTrue(any(c.pool == "claude" and c.model == "sonnet" for c in cfg.model_cards))
            router = BanditRouter(cfg.arms)
            quotas = {
                "claude": PoolQuotaSnapshot("claude", 100.0, 5.0, cancelling=True, weekly_remaining_pct=80.0),
                "codex": PoolQuotaSnapshot("codex", 60.0, 5.0, weekly_remaining_pct=60.0),
                "agy": PoolQuotaSnapshot("agy", 90.0, 5.0, weekly_remaining_pct=50.0),
            }
            for cls in ("single_module_rust", "cross_crate_plumbing", "score_workflow", "compiler_k3_core"):
                choice = router.select_arm(cls, quotas)
                self.assertEqual((choice.arm.pool, choice.arm.model, choice.arm.effort), ("claude", "opus", "xhigh"))
            rev = router.select_arm("diff_review", quotas, avoid_pools=({"codex", "agy"},))
            self.assertEqual((rev.arm.pool, rev.arm.model, rev.arm.effort), ("claude", "opus", "xhigh"))
