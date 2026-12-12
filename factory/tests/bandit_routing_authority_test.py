"""Historical evidence must not grant permission to dispatch a retired arm."""
from contextlib import closing
from dataclasses import replace
from pathlib import Path
import random
import tempfile
import unittest

from factory.bandit import ArmSpec, BanditRouter, PoolQuotaSnapshot
from factory.config import FactoryConfig
from factory.dispatcher import Dispatcher
from factory.state import FactoryStore


class RoutingAuthorityTests(unittest.TestCase):
    active = ArmSpec("architectural_design", "astra", "high", "codex", tier=3)
    retired = (
        ArmSpec("architectural_design", "astra", "low", "codex", tier=3),
        ArmSpec("architectural_design", "sol", "high", "codex", tier=2),
        ArmSpec("architectural_design", "haiku", "high", "claude", tier=1),
    )

    def history(self, arms):
        return [dict(melody_class=a.task_class, model=a.model, effort=a.effort,
                     pool=a.pool, passes=100, failures=0, avg_cost_usd=0.01)
                for a in arms]

    def test_history_stays_visible_but_only_configured_arm_can_be_selected(self):
        for explore, wall_time in ((0, False), (0.5, False), (0, True)):
            with self.subTest(explore=explore, wall_time=wall_time):
                router = BanditRouter([self.active], explore_rate=explore, rng=random.Random(4))
                for _ in range(2):
                    router.hydrate_from_live_rows(self.history([self.active, *self.retired]))
                    for arm in (self.active, *self.retired):
                        self.assertEqual(router.posteriors[arm.arm_key].observations, 100)
                    for _ in range(30):
                        choice = router.select_arm(self.active.task_class, {}, round_number=5,
                                                   avoid_arm_keys={self.active.arm_key},
                                                   optimize_wall_time=wall_time)
                        self.assertEqual(choice.arm, self.active)

    def test_retired_arms_cannot_supply_availability_or_quota_fallback(self):
        cases = ({"exclude_pools": {"codex"}}, {"allowed_pools": {"claude"}}, {})
        for filters in cases:
            with self.subTest(filters=filters):
                router = BanditRouter([self.active])
                router.hydrate_from_live_rows(self.history(self.retired))
                quotas = {} if filters else {"codex": PoolQuotaSnapshot("codex", 0, 5)}
                self.assertFalse(router.has_available_arm(self.active.task_class, quotas, **filters))
                with self.assertRaises(RuntimeError):
                    router.select_arm(self.active.task_class, quotas, **filters)
        router = BanditRouter([self.active])
        router.hydrate_from_live_rows(self.history(self.retired))
        router.set_model_cooldowns({"codex:astra"})
        self.assertFalse(router.has_available_arm(self.active.task_class, {}))
        with self.assertRaises(RuntimeError):
            router.select_arm(self.active.task_class, {})

    def test_loading_stats_and_late_outcomes_do_not_register_arms(self):
        router = BanditRouter([])
        router.load_posterior(self.active, alpha=100, beta=1, observations=99,
                              ewma_quota_pct=1, ewma_wall_min=1)
        router.record_outcome(self.retired[0].arm_key, clean_land=True)
        self.assertFalse(router.has_available_arm(self.active.task_class, {}))
        with self.assertRaises(RuntimeError):
            router.select_arm(self.active.task_class, {})
        router.register_arm(self.active)
        self.assertEqual(router.select_arm(self.active.task_class, {}).arm, self.active)
        self.assertEqual(router.posteriors[self.active.arm_key].observations, 99)

    def test_retired_exact_alias_does_not_shadow_configured_normalized_class(self):
        active = replace(self.active, task_class="single_module_rust")
        retired = replace(self.retired[0], task_class="standard")
        router = BanditRouter([active])
        router.record_outcome(retired.arm_key, clean_land=True)
        self.assertTrue(router.has_available_arm("standard", {}))
        self.assertEqual(router.select_arm("standard", {}).arm, active)
        router.register_arm(retired)
        self.assertEqual(router.select_arm("standard", {}).arm, retired)

    def test_restored_configuration_reenables_arms_without_losing_history(self):
        rows = self.history(self.retired)
        pinned = BanditRouter([self.active])
        pinned.hydrate_from_live_rows(rows)
        self.assertFalse(pinned.has_available_arm(self.active.task_class, {}, allowed_pools={"claude"}))
        restored = BanditRouter([self.active, *self.retired])
        restored.hydrate_from_live_rows(rows)
        chosen = restored.select_arm(self.active.task_class, {}, allowed_pools={"claude"})
        self.assertEqual(chosen.arm, self.retired[-1])
        self.assertEqual(restored.posteriors[chosen.arm.arm_key].observations, 100)

    def test_dispatcher_rehydration_honors_pin_without_manual_exclusions(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = replace(FactoryConfig.default_for_root(Path(tmp)), arms=(self.active,))
            with closing(FactoryStore(cfg.state_db_path)) as store:
                store.upsert_item("old", "Historical work", task_class=self.active.task_class,
                                  requires_spec=False)
                disp = Dispatcher(cfg, store)
                # Add evidence after construction to exercise dispatch_one's refresh too.
                for i, arm in enumerate(self.retired):
                    store.record_run_start(run_id=f"old-{i}", item="old", worktree_slug="old",
                        round_number=i + 1, arm_key=arm.arm_key, model=arm.model, effort=arm.effort,
                        pool=arm.pool, pid=1, pgid=1, now=10)
                    store.finish_run_record(f"old-{i}", status="succeeded", exit_code=0, now=20)
                for i, dispatcher in enumerate((disp, Dispatcher(cfg, store))):
                    item = f"new-{i}"
                    store.upsert_item(item, "Pinned work", task_class=self.active.task_class,
                                      requires_spec=False)
                    run = dispatcher.dispatch_one(item, base_sha="a" * 40, quotas={},
                                                  launcher=lambda *_: (999, 999), now=30)
                    self.assertEqual(run.routing.arm, self.active)
