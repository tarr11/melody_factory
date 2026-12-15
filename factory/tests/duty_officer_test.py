"""Tests for Whole-Factory Duty Officer (periodic open-ended shipping audit)."""

from __future__ import annotations

import json
import fcntl
from pathlib import Path
import subprocess
import sys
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

    def test_pause_cannot_stop_a_replacement_started_during_the_audit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, store, disp = self._make_env(Path(tmp))
            try:
                store.upsert_item("task", "Task", requires_spec=False, now=1)
                killed = []
                disp._killpg = lambda pgid, sig: killed.append(pgid)
                def audit(*_):
                    store.update_item_state("task", status="running", round_count=5, now=11)
                    store.record_run_start(run_id="new", item="task", worktree_slug="task",
                        round_number=5, arm_key="architectural_design:astra:high:codex",
                        pid=999999, pgid=999999, now=11)
                    return json.dumps({"action": "pause_and_flag_item", "item": "task",
                        "diagnosis": "Old drafts churned", "evidence": "Rounds 1-4",
                        "fix_scope": "Review contract", "recommendation": "Try again"})
                result = run_duty_audit(disp, force=True, audit_fn=audit, now=10)
                self.assertEqual(killed, [])
                self.assertEqual(store.get_run("new")["status"], "running")
                self.assertEqual(store.get_item("task").round_count, 5)
                self.assertEqual(store.get_item("task").status, "running")
                self.assertIn("changed", result["applied_note"])
                saved = store._conn.execute("SELECT action,diagnosis FROM steward_actions ORDER BY id DESC LIMIT 1").fetchone()
                self.assertEqual(saved["action"], "pause_deferred")
                self.assertIn("changed", saved["diagnosis"])
                self.assertEqual(result["action"], "pause_deferred")
            finally:
                store.close()

    def test_pause_preserves_new_approval_and_defers_while_dispatch_owns_lock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, store, disp = self._make_env(Path(tmp))
            try:
                store.upsert_item("task", "Task", requires_spec=False, now=1)
                decision = json.dumps({"action": "pause_and_flag_item", "item": "task",
                    "diagnosis": "Old drafts churned", "evidence": "Old review"})
                def approved(*_):
                    store.update_item_state("task", status="ready_to_land", now=11)
                    return decision
                run_duty_audit(disp, force=True, audit_fn=approved, now=10)
                self.assertEqual(store.get_item("task").status, "ready_to_land")
                with (cfg.state_db_path.parent / "tick.lock").open("a") as lock:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    result = run_duty_audit(disp, force=True, audit_fn=lambda *_: decision, now=20)
                    self.assertIn("busy", result["applied_note"])
                    saved = store._conn.execute("SELECT action,diagnosis FROM steward_actions ORDER BY id DESC LIMIT 1").fetchone()
                    self.assertEqual(saved["action"], "pause_deferred")
                    self.assertIn("busy", saved["diagnosis"])
                    self.assertEqual(store.get_item("task").status, "ready_to_land")
            finally:
                store.close()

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

    def test_paused_gap_with_open_factory_bug_flag_is_not_reaudited(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, store, _disp = self._make_env(Path(tmp))
            try:
                now = 100000.0
                store.upsert_item("item-1", "Active work", requires_spec=False, now=now)
                store.upsert_item("item-0", "Landed work", requires_spec=False, now=now)
                store.update_item_state("item-0", status="landed", now=now - 600)
                store.set_flag("last_duty_audit_at", str(now - 1200), now=now)
                store._conn.execute("PRAGMA foreign_keys=OFF")
                store._conn.execute(
                    """INSERT INTO gap_recoveries(gap_id,repair_item,parent_item,resolution_id,context_json,status,updated_at)
                       VALUES(30,'GAP-p-30','p',1,'{}','paused_diagnosis',?)""", (now,))
                store._conn.commit()
                self.assertEqual(should_run_duty_audit(cfg, store, now=now),
                                 (True, "gap_recovery_paused_diagnosis:gap_id=30"))
                store.add_inbox_event(category="needs_you", item="_fleet",
                    summary="Duty Officer flagged Factory bug (gap_recovery_paused_diagnosis:gap_id=30): loop",
                    detail="", push_notify=True, now=now)
                self.assertEqual(should_run_duty_audit(cfg, store, now=now), (False, "not_due"))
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

    def test_flag_factory_bug_emits_deduped_inbox_event_and_preserves_trigger(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _cfg, store, disp = self._make_env(root)
            try:

                def _bug_audit(reason: str, _prompt: str) -> str:
                    self.assertEqual(reason, "zero_landings_in_3h")
                    return json.dumps({
                        "action": "flag_factory_bug",
                        "diagnosis": "Extended quality gate missing before cold review",
                        "evidence": "landings #133 and #134",
                        "fix_scope": "Run check-extended-quality.py in reviewer.py",
                    })

                res1 = run_duty_audit(
                    disp,
                    force=True,
                    trigger_reason_override="zero_landings_in_3h",
                    audit_fn=_bug_audit,
                    now=10_000.0,
                )
                self.assertIsNotNone(res1)
                self.assertEqual(res1["trigger"], "zero_landings_in_3h")
                # Running again within 3h should deduplicate the inbox event
                run_duty_audit(
                    disp,
                    force=True,
                    trigger_reason_override="zero_landings_in_3h",
                    audit_fn=_bug_audit,
                    now=10_300.0,
                )
                evs = [
                    e for e in store.list_inbox_events(unresolved_only=True)
                    if e.get("category") == "factory_plumbing" and e.get("item") == "_fleet"
                ]
                self.assertEqual(len(evs), 1)
                self.assertIn("zero_landings_in_3h", evs[0]["summary"])
                # Factory repair evidence must not impersonate an owner approval request.
                self.assertEqual(evs[0]["push_notify"], 0)
            finally:
                store.close()

    def test_external_archive_audit_does_not_retarget_a_replaced_capacity_incident(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        _cfg, store, disp = self._make_env(root)
        self.addCleanup(store.close)

        def refuse_landing():
            store.record_landing(candidate_sha="candidate", landed_sha=None, items=["approved"],
                                 gate_exit_code=1, duration_sec=0, capacity_refusal="DISK GUARD: floor 50GB")
            return store.open_landing_capacity_incident()["id"]

        first = refuse_landing()
        unrelated = json.dumps({"action": "flag_factory_bug", "diagnosis": "Host wrapper drops args",
                                "fix_scope": "Repair args in /opt/host/pc-cargo.sh"})
        run_duty_audit(disp, force=True, audit_fn=lambda *_: unrelated)
        self.assertEqual(store.list_open_needs_you(), [])

        report = json.dumps({"action": "flag_factory_bug", "diagnosis": "Archive directory is unset",
                             "fix_scope": "Set cargo_log_archive_dir in /srv/melody/factory.toml"})

        def replace_incident(*_):
            store.resolve_inbox_event(first, "Capacity recovered")
            refuse_landing()
            return report

        run_duty_audit(disp, force=True, audit_fn=replace_incident)
        self.assertEqual(store.list_open_needs_you(), [])

        second = store.open_landing_capacity_incident()["id"]
        run_duty_audit(disp, force=True, audit_fn=lambda *_: report)
        notice, = store.list_open_needs_you(notify_only=True)
        self.assertTrue(notice["summary"].endswith(f"#{second}"))
        store.resolve_inbox_event(notice["id"], "Acknowledged")
        run_duty_audit(disp, force=True, audit_fn=lambda *_: report)
        self.assertEqual([e["id"] for e in store.list_inbox_events() if e["category"] == "needs_you"], [notice["id"]])

    def test_prune_refilled_pool_cooldowns_clears_stale_multi_hour_only(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _cfg, store, _disp = self._make_env(root)
            try:
                now = 50_000.0
                # Multi-hour stale cooldown on claude:fable + short 10m transient cooldown on claude:sonnet
                store.record_model_cooldown("claude", "fable", cooldown_sec=72_000.0, now=now)
                store.record_model_cooldown("claude", "sonnet", cooldown_sec=600.0, now=now)
                quotas = {
                    "claude": PoolQuotaSnapshot(
                        pool_id="claude",
                        remaining_pct=100.0,
                        hours_until_reset=5.0,
                        weekly_remaining_pct=31.0,
                    ),
                }
                cleared = store.prune_refilled_pool_cooldowns(quotas, now=now + 60.0)
                self.assertEqual(cleared, ["claude:fable"])
                active = store.active_model_cooldowns(now=now + 60.0)
                self.assertNotIn("claude:fable", active)
                self.assertIn("claude:sonnet", active)
            finally:
                store.close()

    def test_extended_quality_gate_rejects_before_llm_review(self) -> None:
        from factory.reviewer import review_completed_run
        from factory.spec import validate_acceptance_spec

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repo"
            repo.mkdir()
            subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@e.com"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "T"], check=True)
            scripts = repo / "dev" / "scripts"
            scripts.mkdir(parents=True)
            eq = scripts / "check-extended-quality.py"
            eq.write_text(
                "import sys\nprint('extended-quality: REFUSED: emit_mode is 506 lines (>500)', file=sys.stderr)\nsys.exit(1)\n",
                encoding="utf-8",
            )
            (repo / "lib.rs").write_text("fn a() {}\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "base"], check=True)
            base_sha = subprocess.run(
                ["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True, check=True
            ).stdout.strip()
            (repo / "lib.rs").write_text("fn a() { let _x = 1; }\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "commit", "-q", "-am", "edit"], check=True)
            head_sha = subprocess.run(
                ["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True, check=True
            ).stdout.strip()

            cfg, store, _disp = self._make_env(root)
            try:
                store.upsert_item("EQ-1", "Quality gate test", tier=2, requires_spec=False)
                store.record_run_start(
                    run_id="run-eq-1",
                    item="EQ-1",
                    round_number=1,
                    worktree_slug="factory-eq-1",
                    pid=10,
                    pgid=10,
                    arm_key="rust:sonnet:high:claude",
                    model="sonnet",
                    effort="high",
                    pool="claude",
                )
                item_row = store.get_item("EQ-1")
                assert item_row is not None
                called = []

                def _should_not_run(_prompt: str, _item: object, _stage: str) -> str:
                    called.append(True)
                    return json.dumps({"verdict": "approve", "rejection_reason": "none", "notes": "ok"})

                outcome = review_completed_run(
                    config=cfg,
                    store=store,
                    item=item_row,
                    run_id="run-eq-1",
                    worktree_path=repo,
                    base_sha=base_sha,
                    head_sha=head_sha,
                    worker_pool="claude",
                    review_stage="diff_review",
                    reviewer_fn=_should_not_run,
                )
                self.assertEqual(outcome.verdict, "reject")
                self.assertEqual(outcome.reviewer_model, "extended-quality-gate")
                self.assertIn("506 lines", outcome.notes)
                self.assertEqual(called, [])
            finally:
                store.close()

    def test_prune_disallowed_paths_keeps_valid_work_and_reverts_disallowed(self) -> None:
        from factory.worker import prune_disallowed_paths_in_worktree

        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "repo"
            repo.mkdir()
            subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@e.com"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "T"], check=True)
            (repo / "lib.rs").write_text("fn a() {}\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "base"], check=True)
            base_sha = subprocess.run(
                ["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True, check=True
            ).stdout.strip()
            (repo / "lib.rs").write_text("fn a() { let x = 1; let _ = x; }\n", encoding="utf-8")
            (repo / "stray.score").write_text("app Bad {}\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "work"], check=True)

            pruned = prune_disallowed_paths_in_worktree(
                worktree_path=repo,
                base_sha=base_sha,
                allowed_languages=("rust",),
            )
            self.assertEqual(pruned, ["stray.score"])
            self.assertFalse((repo / "stray.score").exists())
            self.assertIn("let x = 1", (repo / "lib.rs").read_text(encoding="utf-8"))

    def test_pc_cargo_enforces_post_compile_test_limit_only_after_running_line(self) -> None:
        from factory.pc_cargo import run_bounded_cargo

        # Compile phase sleeps 0.4s (> 0.3s limit), then fast test finishes -> must succeed (rc=0)
        rc_ok = run_bounded_cargo(
            [
                "-c",
                "import time; print('Compiling demo v0.1', flush=True); time.sleep(0.4); "
                "print('Running unittests src/lib.rs', flush=True); print('test result: ok', flush=True)",
            ],
            runner=[sys.executable, "-u"],
            test_limit_sec=0.3,
        )
        self.assertEqual(rc_ok, 0)

        # Test phase hangs past 0.3s after 'Running ' -> must abort with rc=124
        rc_timeout = run_bounded_cargo(
            [
                "-c",
                "import time; print('Running unittests src/lib.rs', flush=True); time.sleep(5.0)",
            ],
            runner=[sys.executable, "-u"],
            test_limit_sec=0.3,
        )
        self.assertEqual(rc_timeout, 124)

    def test_wall_time_bandit_mode_and_serial_bottleneck_racing(self) -> None:
        from factory.bandit import ArmSpec, BanditRouter

        # 1. Wall-time bandit mode skips low/tier-1 arms and drops token cost penalty
        arms = (
            ArmSpec("compiler_k3_core", "haiku", "low", "claude", tier=1, cost_prior_usd=0.05),
            ArmSpec("compiler_k3_core", "fable", "high", "claude", tier=3, cost_prior_usd=12.0),
        )
        router = BanditRouter(arms, explore_rate=0.5, token_cost_scale=0.5)
        quotas = {
            "claude": PoolQuotaSnapshot(pool_id="claude", remaining_pct=100.0, hours_until_reset=5.0, weekly_remaining_pct=40.0),
        }
        for _ in range(10):
            choice = router.select_arm("compiler_k3_core", quotas, optimize_wall_time=True)
            self.assertEqual(choice.mode, "wall_time")
            self.assertEqual(choice.arm.model, "fable")

        # 2. Serial bottleneck detection & Best-of-2 sibling lifecycle
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _cfg, store, disp = self._make_env(root)
            try:
                store.upsert_item("A", "Critical blocker", tier=1, requires_spec=False)
                store.upsert_item("B", "Blocked child", tier=1, requires_spec=False)
                store._conn.execute(
                    "UPDATE work_items SET depends_on_json = ? WHERE item = ?",
                    (json.dumps(["A"]), "B"),
                )
                store._conn.commit()
                self.assertTrue(disp.is_serial_bottleneck("A"))

                # Adding an unblocked queued sibling means slots are no longer exclusively waiting on A
                store.upsert_item("C", "Parallel leaf", tier=2, requires_spec=False)
                self.assertFalse(disp.is_serial_bottleneck("A"))
                store.update_item_state("C", status="cancelled")
                self.assertTrue(disp.is_serial_bottleneck("A"))

                # Simulate 2 concurrent racers on A: failure of racer 1 keeps A running; win of racer 2 cancels sibling
                disp._killpg = lambda _pgid, _sig: None  # type: ignore[method-assign]
                store.update_item_state("A", status="running", round_count=1)
                store.record_run_start(
                    run_id="run-a-1", item="A", round_number=1, worktree_slug="a",
                    pid=101, pgid=101, arm_key="compiler_k3_core:fable:high:claude",
                    model="fable", effort="high", pool="claude",
                )
                store.record_run_start(
                    run_id="run-a-2", item="A", round_number=1, worktree_slug="a-race2",
                    pid=102, pgid=102, arm_key="compiler_k3_core:carbon:high:agy",
                    model="carbon", effort="high", pool="agy",
                )
                # Racer 1 fails -> A stays 'running' because Racer 2 is still alive
                st1 = disp.complete_run("run-a-1", exit_code=1, failure_signature="test_fail")
                self.assertEqual(st1, "running")
                self.assertEqual(store.get_item("A").status, "running")

                # Add a 3rd active sibling to verify winning cancels active siblings cleanly
                store.record_run_start(
                    run_id="run-a-3", item="A", round_number=1, worktree_slug="a-race3",
                    pid=103, pgid=103, arm_key="compiler_k3_core:sonnet:high:claude",
                    model="sonnet", effort="high", pool="claude",
                )
                st2 = disp.complete_run("run-a-2", exit_code=0, branch_ref="factory/a-race2", head_sha="deadbeef")
                self.assertEqual(st2, "ready_to_land")
                self.assertEqual(store.get_item("A").status, "ready_to_land")
                self.assertEqual(store.get_run("run-a-3")["status"], "stopped")
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
