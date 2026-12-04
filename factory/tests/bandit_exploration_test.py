"""Behavioral regression tests for exploration and delayed diagnosis credit."""
from contextlib import closing
import random
import tempfile
import unittest
from pathlib import Path

from factory.bandit import ArmSpec, BanditRouter
from factory.config import FactoryConfig
from factory.dispatcher import Dispatcher
from factory.state import FactoryStore


class ExploreRandom(random.Random):
    def random(self):
        return 0.0


class ExplorationTests(unittest.TestCase):
    def test_exploration_balances_models_then_efforts_on_retries(self):
        arms = [ArmSpec("diagnosis", "astra", e, "codex", tier=3) for e in ("high", "xhigh")]
        arms += [ArmSpec("diagnosis", "sol", "high", "codex", tier=2)]
        router = BanditRouter(arms, explore_rate=0.125, rng=ExploreRandom(1))
        # Astra has repeated successes on one task; Sol has no trial at all.
        for _ in range(50):
            router.record_outcome(arms[0].arm_key, clean_land=True)
        router.set_trial_items({arms[0].arm_key: {"same-task"}})
        self.assertEqual(router.select_arm("diagnosis", {}, round_number=9).arm.model, "sol")
        # After Sol has seen two distinct tasks, Astra gets a new effort trial.
        router.set_trial_items({arms[0].arm_key: {"same-task"}, arms[2].arm_key: {"a", "b"}})
        self.assertEqual(router.select_arm("diagnosis", {}, round_number=9).arm.effort, "xhigh")
        router.set_model_cooldowns({"codex:astra"})
        self.assertEqual(router.select_arm("diagnosis", {}, round_number=9).arm.model, "sol")

    def test_successful_cheaper_repair_remains_eligible_without_exploration(self):
        arms = [ArmSpec("diagnosis", "astra", "xhigh", "codex", tier=3),
                ArmSpec("diagnosis", "sol", "high", "codex", tier=2)]
        router = BanditRouter(arms, explore_rate=0, rng=random.Random(4))
        for _ in range(100):
            router.record_outcome(arms[0].arm_key, clean_land=False)
            router.record_outcome(arms[1].arm_key, clean_land=True)
        self.assertEqual(router.select_arm("diagnosis", {}, round_number=2).arm.model, "sol")

    def test_retry_success_survives_router_reload(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = FactoryConfig.default_for_root(Path(tmp))
            with closing(FactoryStore(cfg.state_db_path)) as store:
                store.upsert_item("repair", "Repair", requires_spec=False)
                store.update_item_state("repair", status="queued", round_count=1)
                disp = Dispatcher(cfg, store)
                run = disp.dispatch_one("repair", base_sha="a" * 40, quotas={}, launcher=lambda *_: (999, 999))
                before = disp.router.posteriors[run.routing.arm.arm_key].alpha
                disp.complete_run(run.run_id, exit_code=0, branch_ref="repair", head_sha="b" * 40)
                self.assertEqual(disp.router.posteriors[run.routing.arm.arm_key].alpha, before + 1)
                self.assertEqual(Dispatcher(cfg, store).router.posteriors[run.routing.arm.arm_key].alpha, 3)


class DiagnosisTests(unittest.TestCase):
    def test_only_next_run_grades_latest_rerun_and_legacy_rewards_are_ignored(self):
        with tempfile.TemporaryDirectory() as tmp:
            with closing(FactoryStore(Path(tmp) / "state.db")) as store:
                store.upsert_item("fix", "Fix", requires_spec=False, task_class="compiler_k3_core")
                def action(at, model="astra", kind="rerun"):
                    store.record_steward_action(item="fix", run_id="broken", incident_kind="paused_diagnosis",
                        steward_pool="codex", steward_model=model, steward_effort="high", action=kind,
                        diagnosis="Repair", duration_sec=2, est_cost_usd=0.2, now=at)
                def run(name, at, status=None, code=0):
                    store.record_run_start(run_id=name, item="fix", worktree_slug="fix", round_number=2,
                        arm_key="compiler_k3_core:astra:high:codex", model="astra", effort="high", pool="codex",
                        pid=1, pgid=1, now=at)
                    if status:
                        store.finish_run_record(name, status=status, exit_code=code, now=at+1)
                def grades():
                    return {r["model"]: (r["passes"], r["failures"]) for r in store.query_live_arm_stats()
                            if r["melody_class"] == "diagnosis"}
                store.record_role_arm_outcome(run_id="broken", item="fix", melody_class="diagnosis",
                    pool="codex", model="astra", effort="high", succeeded=True, duration_sec=2, now=1)
                action(10)
                self.assertEqual(grades()["astra"], (0, 0))
                action(11, "sol")
                run("next", 20)
                self.assertEqual(grades()["sol"], (0, 0))
                store.finish_run_record("next", status="failed", exit_code=1, now=21)
                self.assertEqual(grades(), {"astra": (0, 0), "sol": (0, 1)})
                run("later-success", 30, "succeeded")
                self.assertEqual(grades()["sol"], (0, 1))
                action(40)
                run("recovered", 50, "succeeded")
                self.assertEqual(grades()["astra"], (1, 0))
                action(60, kind="park")
                run("unrelated", 70, "succeeded")
                self.assertEqual(grades()["astra"], (1, 0))
                action(80)
                run("host-abort", 90, "failed", 137)
                self.assertEqual(grades()["astra"], (1, 0))
                trials = store.query_arm_trial_items()
                self.assertEqual(trials["compiler_k3_core:astra:high:codex"], {"fix"})
