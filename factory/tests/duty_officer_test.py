"""Tests for Whole-Factory Duty Officer (periodic open-ended shipping audit)."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from factory.bandit import PoolQuotaSnapshot
from factory.config import FactoryConfig, PoolConfig
from factory.dispatcher import Dispatcher
from factory.duty_officer import (
    FRONTIER_DUTY_MODELS,
    build_duty_prompt,
    parse_duty_json,
    run_duty_audit,
    select_frontier_duty_arm,
    should_run_duty_audit,
)
from factory.state import FactoryStore


class DutyOfficerTests(unittest.TestCase):
    def _make_env(self, root: Path) -> tuple[FactoryConfig, FactoryStore, Dispatcher]:
        cfg = FactoryConfig(
            state_db_path=root / "factory.sqlite3",
            worktrees_root=root / "wts",
            score_gaps_dir=root / "gaps",
            runs_dir=root / "runs",
            repo_root=root,
            pools={
                "codex": PoolConfig("codex"),
                "claude": PoolConfig("claude"),
                "agy": PoolConfig("agy"),
            },
            reviewer_commands={
                "codex": ("codex", "exec"),
                "claude": ("claude", "-p"),
                "agy": ("agy", "-p"),
            },
        )
        store = FactoryStore(cfg.state_db_path)
        disp = Dispatcher(cfg, store)
        return cfg, store, disp

    def test_select_frontier_duty_arm_excludes_weak_models_and_respects_cooldowns(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, store, _disp = self._make_env(Path(tmp))
            try:
                now = 50000.0
                quotas = {
                    "codex": PoolQuotaSnapshot("codex", remaining_pct=80.0, hours_until_reset=5.0, weekly_remaining_pct=80.0),
                    "claude": PoolQuotaSnapshot("claude", remaining_pct=90.0, hours_until_reset=5.0, weekly_remaining_pct=20.0),
                    "agy": PoolQuotaSnapshot("agy", remaining_pct=95.0, hours_until_reset=5.0, weekly_remaining_pct=95.0),
                }
                sel = select_frontier_duty_arm(cfg, store=store, quotas=quotas, now=now)
                self.assertIsNotNone(sel)
                assert sel is not None
                self.assertIn(sel[1], FRONTIER_DUTY_MODELS)
                self.assertEqual((sel[0], sel[1]), ("agy", "carbon"))

                # Cool down agy:carbon -> should pick codex:astra (80% headroom)
                store.record_model_cooldown("agy", "carbon", now + 3600.0, now=now)
                sel2 = select_frontier_duty_arm(cfg, store=store, quotas=quotas, now=now)
                self.assertIsNotNone(sel2)
                assert sel2 is not None
                self.assertEqual((sel2[0], sel2[1]), ("codex", "astra"))
                self.assertNotIn("opus", FRONTIER_DUTY_MODELS)
            finally:
                store.close()

    def test_should_run_duty_audit_triggers_on_red_master_stall_and_periodic(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, store, _disp = self._make_env(Path(tmp))
            try:
                now = 100000.0
                # No active work -> False
                due, reason = should_run_duty_audit(cfg, store, now=now)
                self.assertFalse(due)
                self.assertEqual(reason, "no_active_work")

                # Add active item + recent landing 10m ago
                store.upsert_item("item-1", "Active work", pipeline_stage="build", requires_spec=False, now=now - 1000)
                store.upsert_item("item-0", "Landed work", pipeline_stage="build", requires_spec=False, now=now - 1000)
                store.update_item_state("item-0", status="landed", now=now - 600)
                store.set_flag("last_duty_audit_at", str(now - 1200), now=now)

                # Recently audited + recently landed + green master -> not due
                due, reason = should_run_duty_audit(cfg, store, now=now)
                self.assertFalse(due)
                self.assertEqual(reason, "not_due")

                # Master goes red with no MASTER-* item -> due after 15m
                store.set_flag("master_deferred_failed", "1", now=now)
                due, reason = should_run_duty_audit(cfg, store, now=now)
                self.assertTrue(due)
                self.assertEqual(reason, "master_deferred_failed_without_repair")

                # Add active MASTER-* fix -> no longer triggers red-master urgent audit
                store.upsert_item("MASTER-FIX", "Repair master", tier=1, pipeline_stage="build", requires_spec=False, now=now)
                due, _ = should_run_duty_audit(cfg, store, now=now)
                self.assertFalse(due)

                # 4 hours later with 0 landings -> triggers zero_landings_in_3h
                due, reason = should_run_duty_audit(cfg, store, now=now + 14400)
                self.assertTrue(due)
                self.assertEqual(reason, "zero_landings_in_3h")
            finally:
                store.close()

    def test_run_duty_audit_executes_enqueue_master_fix_and_pause_and_flag(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, store, disp = self._make_env(Path(tmp))
            try:
                now = 200000.0
                store.upsert_item("churn-item", "Looping item", pipeline_stage="build", requires_spec=False, now=now - 5000)
                store.update_item_state("churn-item", status="running", round_count=12, now=now - 1000)

                spec_body = (
                    "item: MASTER-SMOKE-FIX\n"
                    "allowed_languages: rust\n"
                    "Outcome:\n- Fix deferred smoke.\n"
                    "Evidence:\n- post-landing failed.\n"
                    "Sketch:\n- Fix binding.\n"
                    "Non-goals:\n- No unrelated edits.\n"
                )
                res = run_duty_audit(
                    disp,
                    force=True,
                    audit_fn=lambda _trig, _prompt: json.dumps(
                        {
                            "action": "enqueue_master_fix",
                            "item": "MASTER-SMOKE-FIX",
                            "title": "Fix deferred smoke",
                            "task_class": "single_module_rust",
                            "spec_text": spec_body,
                            "diagnosis": "Master red with no active fix",
                            "evidence": "post-landing.failed present",
                        }
                    ),
                    now=now,
                )
                self.assertIsNotNone(res)
                assert res is not None
                self.assertEqual(res["action"], "enqueue_master_fix")
                created = store.get_item("MASTER-SMOKE-FIX")
                self.assertIsNotNone(created)
                assert created is not None
                self.assertEqual(created.tier, 1)
                self.assertEqual(created.spec_approved_by, "duty-officer")

                # Pause and flag churning item
                res2 = run_duty_audit(
                    disp,
                    force=True,
                    audit_fn=lambda _trig, _prompt: json.dumps(
                        {
                            "action": "pause_and_flag_item",
                            "item": "churn-item",
                            "diagnosis": "Burned 12 rounds with no convergence",
                            "evidence": "12 review rejections",
                        }
                    ),
                    now=now + 1000,
                )
                self.assertIsNotNone(res2)
                paused = store.get_item("churn-item")
                assert paused is not None
                self.assertEqual(paused.status, "paused_diagnosis")
                self.assertIn("[Duty Officer]", paused.diagnosis_note or "")

                # Prompt is short and open-ended
                prompt = build_duty_prompt(cfg, trigger_reason="periodic_90m_audit")
                self.assertIn("real root cause", prompt)
                self.assertLess(len(prompt.splitlines()), 40)
            finally:
                store.close()

    def test_stop_run_checkpoints_uncommitted_worktree_edits(self) -> None:
        import subprocess

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg, store, disp = self._make_env(root)
            try:
                wt = cfg.worktrees_root / "wip-item"
                wt.mkdir(parents=True)
                subprocess.run(["git", "-C", str(wt), "init", "-q"], check=True)
                (wt / "a.txt").write_text("base\n", encoding="utf-8")
                subprocess.run(["git", "-C", str(wt), "add", "a.txt"], check=True)
                subprocess.run(
                    ["git", "-C", str(wt), "-c", "user.name=Test", "-c", "user.email=t@t", "commit", "-q", "-m", "base"],
                    check=True,
                )
                (wt / "a.txt").write_text("edited\n", encoding="utf-8")

                store.upsert_item("wip-item", "WIP item", pipeline_stage="build", requires_spec=False)
                store.update_item_state("wip-item", status="running", round_count=1)
                store.record_run_start(
                    run_id="run-wip-1",
                    item="wip-item",
                    worktree_slug="wip-item",
                    round_number=1,
                    arm_key="single_module_rust:sol:medium:codex",
                    pid=999999,
                    pgid=999999,
                    stage="build",
                    model="sol",
                    effort="medium",
                    pool="codex",
                )
                disp._killpg = lambda _pgid, _sig: None  # type: ignore[method-assign]
                self.assertTrue(disp.stop_run_by_session_id("run-wip-1"))
                msg = subprocess.run(
                    ["git", "-C", str(wt), "log", "-n", "1", "--pretty=%s"],
                    capture_output=True,
                    text=True,
                    check=True,
                ).stdout.strip()
                self.assertIn("WIP(wip-item)", msg)
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
