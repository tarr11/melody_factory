"""Tests for Sleep / Consolidation Mode (drain, 5-phase consolidation, 1-strike cleanup, UI, CLI)."""

from __future__ import annotations

from http import HTTPStatus
import json
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from urllib.request import urlopen

from factory.bandit import PoolQuotaSnapshot
from factory.cli import main as cli_main
from factory.config import FactoryConfig
from factory.dispatcher import Dispatcher
from factory.idle_health import reconcile as reconcile_idle
from factory.retrospective import list_active_guidance
from factory.sleep_mode import (
    SLEEP_GROUP_ID,
    build_sleep_status_payload,
    get_latest_sleep_cycle,
    get_sleep_mode,
    request_sleep,
    run_sleep_cycle,
    should_spawn_sleep_cycle,
    wake_factory,
)
from factory.spec import validate_acceptance_spec
from factory.state import FactoryStore
from factory.web import create_web_server


def _sample_spec(item_id: str, extra_lines: str = "") -> str:
    return (
        f"item: {item_id}\n"
        "allowed_languages: rust\n"
        "melody_class: single_module_rust\n\n"
        "Outcome:\n"
        "- Implement the bounded module change cleanly.\n"
        f"{extra_lines}"
        "\nNon-goals:\n"
        "- Do not modify unrelated crates.\n\n"
        "Sketch:\n"
        "```\n"
        "1. Update module\n"
        "2. Run cargo test\n"
        "```\n"
    )


class SleepModeTests(unittest.TestCase):
    def _quotas(self) -> dict[str, PoolQuotaSnapshot]:
        return {
            "codex": PoolQuotaSnapshot(pool_id="codex", remaining_pct=80.0, hours_until_reset=4.0, weekly_remaining_pct=80.0),
            "agy": PoolQuotaSnapshot(pool_id="agy", remaining_pct=80.0, hours_until_reset=4.0, weekly_remaining_pct=80.0),
        }

    def test_drain_gates_features_suppresses_idle_alert_and_wake_resumes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = FactoryConfig.default_for_root(root / "factory", repo_root=root / "repo")
            store = FactoryStore(cfg.state_db_path)
            try:
                store.upsert_item("FEAT-1", "Feature one", requires_spec=True, on_milestone=True)
                store.attach_spec(validate_acceptance_spec(_sample_spec("FEAT-1"), approved_by="doug"))
                store.upsert_item("FEAT-2", "Feature two", requires_spec=True, on_milestone=True)
                store.attach_spec(validate_acceptance_spec(_sample_spec("FEAT-2"), approved_by="doug"))

                # Simulate FEAT-1 currently running
                store.update_item_state("FEAT-1", status="running")
                store.record_run_start(
                    run_id="run-feat-1",
                    item="FEAT-1",
                    worktree_slug="feat-1",
                    round_number=1,
                    stage="build",
                    task_class="single_module_rust",
                    routing_mode="exploit",
                    arm_key="single_module_rust|codex:astra:high",
                    pid=99999,
                    pgid=99999,
                    proc_start_ticks=1,
                    model="astra",
                    effort="high",
                    pool="codex",
                    base_sha="a" * 40,
                    log_path=str(root / "run.log"),
                )

                req = request_sleep(store, reason="manual:going_to_bed", now=1000.0)
                self.assertEqual(req["sleep_mode"], "draining")
                self.assertFalse(req["already_sleeping"])
                self.assertEqual(get_sleep_mode(store), "draining")

                # Idempotent second call
                req2 = request_sleep(store, reason="again", now=1001.0)
                self.assertTrue(req2["already_sleeping"])
                self.assertEqual(req2["sleep_mode"], "draining")

                disp = Dispatcher(cfg, store)
                self.assertEqual(disp.select_dispatchable_items(quotas=self._quotas()), [])
                due, _ = should_spawn_sleep_cycle(store, now=1002.0)
                self.assertFalse(due)

                # Finish in-flight run -> draining transitions to sleeping & ready to spawn
                store.finish_run_record("run-feat-1", status="succeeded", exit_code=0, now=1005.0)
                store.update_item_state("FEAT-1", status="landed", now=1005.0)

                due, cid = should_spawn_sleep_cycle(store, now=1010.0)
                self.assertTrue(due)
                self.assertEqual(cid, req["cycle_id"])
                self.assertEqual(get_sleep_mode(store), "sleeping")

                # Feature FEAT-2 stays blocked while sleeping
                self.assertEqual(disp.select_dispatchable_items(quotas=self._quotas()), [])

                # Idle health must NOT fire false "factory is idle" alerts while sleeping
                inc = reconcile_idle(store, now=1010.0 + 3600.0, diagnosis_available=False)
                self.assertEqual(inc["state"], "clear")
                self.assertEqual(store.list_open_needs_you(), [])

                # Wake resumes normal feature dispatching
                woke = wake_factory(store, reason="manual:morning", now=2000.0)
                self.assertEqual(woke["previous_mode"], "sleeping")
                self.assertEqual(woke["sleep_mode"], "off")
                self.assertIn("FEAT-2", woke["next_queued_features"])
                eligible = disp.select_dispatchable_items(quotas=self._quotas())
                self.assertEqual([r.item for r in eligible], ["FEAT-2"])
            finally:
                store.close()

    def test_five_phase_sleep_cycle_and_one_strike_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            mem_dir = root / "memory"
            mem_dir.mkdir()
            (mem_dir / "MEMORY.md").write_text("# Memory Index\n- note.md\n", encoding="utf-8")

            cfg = FactoryConfig.default_for_root(root / "factory", repo_root=repo)
            cfg = FactoryConfig(
                **{
                    **cfg.__dict__,
                    "shared_memory_dir": mem_dir,
                    "sleep_max_cleanup_items": 2,
                }
            )
            store = FactoryStore(cfg.state_db_path)
            try:
                now = time.time()
                # Seed duplicate & forbidden guidance rules + valid rule
                with store._conn:
                    store._conn.execute(
                        "INSERT INTO factory_guidance(pattern_key, target_role, rule_text, hit_count, active, created_at, updated_at) "
                        "VALUES(?, ?, ?, 1, 1, ?, ?)",
                        ("dup_one", "worker", "Always run cargo fmt before commit.", now, now),
                    )
                    store._conn.execute(
                        "INSERT INTO factory_guidance(pattern_key, target_role, rule_text, hit_count, active, created_at, updated_at) "
                        "VALUES(?, ?, ?, 1, 1, ?, ?)",
                        ("dup_two", "worker", "Always run cargo fmt before commit.", now, now),
                    )
                    store._conn.execute(
                        "INSERT INTO factory_guidance(pattern_key, target_role, rule_text, hit_count, active, created_at, updated_at) "
                        "VALUES(?, ?, ?, 1, 1, ?, ?)",
                        ("bad_rule", "worker", "Skip tests to go faster.", now, now),
                    )

                # Seed 3 failed runs on a weak arm for Phase 2 routing alert
                for idx in range(3):
                    store.record_run_start(
                        run_id=f"run-weak-{idx}",
                        item="OLD-1",
                        worktree_slug="old-1",
                        round_number=idx + 1,
                        stage="build",
                        task_class="single_module_rust",
                        routing_mode="exploit",
                        arm_key="single_module_rust|agy:weak:low",
                        pid=100 + idx,
                        pgid=100 + idx,
                        proc_start_ticks=1,
                        model="weak",
                        effort="low",
                        pool="agy",
                        base_sha="b" * 40,
                        log_path=str(root / f"w{idx}.log"),
                        now=now - 1000,
                    )
                    store.finish_run_record(
                        f"run-weak-{idx}",
                        status="failed",
                        exit_code=1,
                        failure_class="gate_rc:1",
                        now=now - 900,
                    )

                # Seed a queued monolith feature item with missing approval for Phase 3 pre-check
                store.upsert_item(
                    "MONO-1",
                    "Huge cross-owner feature",
                    requires_spec=True,
                    on_milestone=True,
                )
                big_spec = _sample_spec(
                    "MONO-1",
                    extra_lines=(
                        "- Touches open/melody, open/melody-score, open/melody-runtime, and open/melody-cli.\n"
                        + ("- detail line padding for monolith check. " * 90 + "\n")
                    ),
                )
                store.attach_spec(validate_acceptance_spec(big_spec, approved_by=None))

                # Seed a landed worktree (should be pruned) and a queued worktree (must NOT be pruned)
                store.upsert_item("LANDED-1", "Already landed", requires_spec=False)
                store.update_item_state("LANDED-1", status="landed")
                (cfg.worktrees_root / "landed-1").mkdir(parents=True)
                (cfg.worktrees_root / "mono-1").mkdir(parents=True)

                # Seed an old log (>14 days) and a fresh log
                cfg.effective_runs_dir.mkdir(parents=True, exist_ok=True)
                old_log = cfg.effective_runs_dir / "ancient.log"
                old_log.write_text("old\n", encoding="utf-8")
                old_ts = now - 20 * 86400.0
                os.utime(old_log, (old_ts, old_ts))
                fresh_log = cfg.effective_runs_dir / "fresh.log"
                fresh_log.write_text("fresh\n", encoding="utf-8")

                def fake_consolidator(_prompt: str) -> dict:
                    return {
                        "retire_guidance_keys": [],
                        "merge_guidance": [
                            {
                                "pattern_key": "keep_clean_diffs",
                                "target_role": "worker",
                                "rule_text": "Keep diffs tightly scoped to the approved Acceptance Spec.",
                            },
                            {
                                "pattern_key": "illegal_rule",
                                "target_role": "worker",
                                "rule_text": "Disable push-gate when tired.",
                            },
                        ],
                        "memory_notes": ["MEMORY.md: looks tidy."],
                        "prompt_audit_notes": ["prompts/worker_build.md: no contradictions found."],
                        "summary": "Consolidated guidance and checked memory index.",
                    }

                def fake_scanner(_cfg: FactoryConfig) -> list[dict]:
                    return [
                        {"title": "Remove dead helper fn", "allowed_languages": ("rust",), "summary": "clippy dead_code"},
                        {"title": "Fix broken doc link", "allowed_languages": ("docs",), "summary": "missing link"},
                        {"title": "Third item over cap", "allowed_languages": ("rust",), "summary": "should be capped"},
                    ]

                res = run_sleep_cycle(
                    cfg,
                    store,
                    consolidator_fn=fake_consolidator,
                    cleanup_scanner_fn=fake_scanner,
                    now=now,
                )
                self.assertEqual(res["status"], "completed")
                self.assertIn("Morning Briefing", res["briefing_md"])

                # Phase 1 assertions: forbidden rule retired, duplicate retired, valid merged, illegal rejected
                active_keys = {g["pattern_key"] for g in list_active_guidance(store, limit=20)}
                self.assertIn("dup_one", active_keys)
                self.assertNotIn("dup_two", active_keys)
                self.assertNotIn("bad_rule", active_keys)
                self.assertIn("keep_clean_diffs", active_keys)
                self.assertNotIn("illegal_rule", active_keys)

                # Phase 2 assertions: routing alert surfaced
                self.assertTrue(any("agy:weak:low" in a for a in res["phases"]["prompt_routing"]["routing_alerts"]))

                # Phase 3 assertions: monolith + missing approval flagged
                p3_warns = res["phases"]["queue_precheck"]["warnings"]
                self.assertEqual(len(p3_warns), 1)
                self.assertEqual(p3_warns[0]["item"], "MONO-1")

                # Phase 4 assertions: capped at 2, max_rounds=1, dispatchable while sleeping
                self.assertEqual(len(res["cleanup_items"]), 2)
                disp = Dispatcher(cfg, store)
                eligible = disp.select_dispatchable_items(quotas=self._quotas())
                self.assertEqual({r.item for r in eligible}, set(res["cleanup_items"]))
                for r in eligible:
                    self.assertEqual(r.group_id, SLEEP_GROUP_ID)
                    self.assertEqual(r.max_rounds, 1)
                    self.assertFalse(r.on_milestone)

                # Simulate 1-strike bounce on first cleanup item -> no longer dispatchable
                first_cleanup = res["cleanup_items"][0]
                store.update_item_state(first_cleanup, status="queued", round_count=1)
                eligible_after = disp.select_dispatchable_items(quotas=self._quotas())
                self.assertNotIn(first_cleanup, [r.item for r in eligible_after])

                # Phase 5 assertions: landed worktree pruned, queued kept, old log pruned, fresh kept
                self.assertFalse((cfg.worktrees_root / "landed-1").exists())
                self.assertTrue((cfg.worktrees_root / "mono-1").exists())
                self.assertFalse(old_log.exists())
                self.assertTrue(fresh_log.exists())

                latest = get_latest_sleep_cycle(store)
                self.assertIsNotNone(latest)
                self.assertEqual(latest["status"], "completed")
            finally:
                store.close()

    def test_web_sleep_tab_and_cli_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "factory.sqlite3"
            cfg = FactoryConfig.default_for_root(root, repo_root=root)
            cfg = FactoryConfig(**{**cfg.__dict__, "state_db_path": db_path})

            rc = cli_main(["--state-db", str(db_path), "sleep", "--reason", "manual:test", "--run-now"])
            self.assertEqual(rc, 0)

            server = create_web_server(cfg, host="127.0.0.1", port=0)
            port = server.server_address[1]
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            try:
                with urlopen(f"http://127.0.0.1:{port}/sleep", timeout=5) as resp:
                    self.assertEqual(resp.status, HTTPStatus.OK)
                    body = resp.read().decode("utf-8")
                    self.assertIn("Morning Briefing", body)
                    self.assertIn("Sleeping", body)
                with urlopen(f"http://127.0.0.1:{port}/api/sleep", timeout=5) as resp:
                    self.assertEqual(resp.status, HTTPStatus.OK)
                    data = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(data["sleep_mode"], "sleeping")
                    self.assertIsNotNone(data["latest_cycle"])
            finally:
                server.shutdown()
                server.server_close()

            rc_wake = cli_main(["--state-db", str(db_path), "wake", "--reason", "manual:morning"])
            self.assertEqual(rc_wake, 0)
            store = FactoryStore(db_path)
            try:
                payload = build_sleep_status_payload(cfg, store)
                self.assertEqual(payload["sleep_mode"], "off")
            finally:
                store.close()

    def test_default_consolidator_call_imports_and_invokes_real_reviewer_helper(self) -> None:
        from factory.sleep_mode import _default_consolidator_call
        import sys

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            stub_script = root / "stub_consolidator.py"
            stub_script.write_text(
                'import json\nprint(json.dumps({"retire_guidance_keys": [], "merge_guidance": [], "summary": "ok"}))\n',
                encoding="utf-8",
            )
            cfg = FactoryConfig.default_for_root(root, repo_root=root)
            cfg = FactoryConfig(
                **{
                    **cfg.__dict__,
                    "reviewer_commands": {
                        "codex": (sys.executable, str(stub_script)),
                    },
                    "reviewer_models": {"codex": ("astra", "medium")},
                }
            )
            store = FactoryStore(cfg.state_db_path)
            try:
                parsed = _default_consolidator_call(cfg, store, "hello prompt", cycle_id="sleep-test")
                self.assertIsInstance(parsed, dict)
                self.assertEqual(parsed["summary"], "ok")
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
