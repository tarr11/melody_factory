"""Comprehensive unit tests for the single-home Software Factory (#4, #6, #8, #9, #11)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import signal
import tempfile
import time
import unittest

from factory.bandit import (
    ArmSpec,
    BanditRouter,
    PoolQuotaSnapshot,
    parse_agy_usage_text,
    parse_codex_usage,
)
from factory.cli import main as cli_main
from factory.config import FactoryConfig, load_config
from factory.dispatcher import Dispatcher, launch_in_session
from factory.exceptions import (
    EscalateAction,
    ExceptionContext,
    ExceptionTrigger,
    ExceptionValidationError,
    ParkAction,
    RerunAction,
    parse_exception_decision,
)
from factory.metrics import MetricsLedger, RunMetricRecord
from factory.spec import (
    SpecValidationError,
    extract_embedded_spec,
    render_role_packet,
    validate_acceptance_spec,
    verify_untouched_spec,
)
from factory.state import FactoryStore


def sample_spec_text(item: str = "R5-99.01") -> str:
    return "\n".join(
        [
            f"item: {item}",
            "allowed_languages: score, docs",
            "## Outcome",
            "Readers can filter blog posts by tag on the home page with instant LiveView updates.",
            "Selected tag persists in the URL query parameter and renders server-side.",
            "## Non-goals",
            "- No client-side JS bundler or custom Rust HTTP handler.",
            "- No full-text search ranking changes.",
            "- No schema drop or destructive migration.",
            "## Sketch",
            "```score",
            "model PostTag { id: u64 key auto, post: Post.id, tag: text(max: 32B) }",
            "view TagFilter(selected: text(max: 32B)?) {",
            "  <web.List items={blog.posts_for_tag(selected)} as post key={post.id}>",
            "    <web.Text value={post.title} />",
            "  </web.List>",
            "}",
            "```",
        ]
    )


class SpecGateTests(unittest.TestCase):
    def test_valid_15_to_25_line_spec_and_zero_paraphrase_packets(self) -> None:
        raw = sample_spec_text("R5-99.01")
        spec = validate_acceptance_spec(raw, approved_by="Doug")
        self.assertTrue(spec.is_approved)
        self.assertEqual(spec.item, "R5-99.01")
        self.assertEqual(spec.allowed_languages, ("docs", "score"))
        self.assertGreaterEqual(spec.line_count, 15)
        self.assertLessEqual(spec.line_count, 25)

        for role in ("implementor", "reviewer", "architect_diff_check"):
            pkt = render_role_packet(role, spec, base_sha="a" * 40, worktree="/tmp/wt")
            sha, extracted = extract_embedded_spec(pkt)
            self.assertEqual(sha, spec.spec_sha256)
            self.assertEqual(extracted, spec.raw_text)

        with self.assertRaises(SpecValidationError):
            verify_untouched_spec(spec.spec_sha256, spec.raw_text + "# paraphrased\n")

    def test_rejects_too_short_too_long_or_unknown_language(self) -> None:
        with self.assertRaises(SpecValidationError):
            validate_acceptance_spec("item: R1-01.01\nallowed_languages: score\nOutcome: x\n")

        too_long = sample_spec_text() + "\n" + "\n".join(f"# extra {i}" for i in range(50))
        with self.assertRaises(SpecValidationError):
            validate_acceptance_spec(too_long)

        bad_lang = sample_spec_text().replace("allowed_languages: score, docs", "allowed_languages: cpp")
        with self.assertRaises(SpecValidationError):
            validate_acceptance_spec(bad_lang)


class DispatcherStateMachineTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.cfg = FactoryConfig.default_for_root(self.root)
        self.store = FactoryStore(self.cfg.state_db_path)

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def test_requires_approved_spec_and_enforces_worktree_locks(self) -> None:
        alive_pgids = {4100}
        killed: list[tuple[int, int]] = []
        disp = Dispatcher(
            self.cfg,
            self.store,
            is_pgid_alive=lambda pgid: pgid in alive_pgids,
            killpg_fn=lambda pgid, sig: killed.append((pgid, sig)),
        )
        quotas = {"codex": PoolQuotaSnapshot("codex", 80.0, 4.0), "agy": PoolQuotaSnapshot("agy", 80.0, 4.0)}

        self.store.upsert_item("R5-99.01", "Tag filter", tier=2, requires_spec=True, on_milestone=True)
        draft = validate_acceptance_spec(sample_spec_text("R5-99.01"))
        self.store.attach_spec(draft)

        # Unapproved spec cannot dispatch and populates Needs You with push_notify
        self.assertEqual(disp.select_dispatchable_items(quotas=quotas), [])
        snap = self.store.export_mobile_snapshot()
        self.assertTrue(snap["push_required"])
        self.assertEqual(len(snap["needs_you"]), 1)

        # Approve spec -> resolves Needs You and makes item dispatchable
        self.store.approve_spec("R5-99.01", "Doug")
        snap_after = self.store.export_mobile_snapshot()
        self.assertFalse(snap_after["push_required"])
        eligible = disp.select_dispatchable_items(quotas=quotas)
        self.assertEqual([r.item for r in eligible], ["R5-99.01"])

        run = disp.dispatch_one(
            "R5-99.01",
            base_sha="b" * 40,
            quotas=quotas,
            launcher=lambda _cmd, _wt, _pkt: (4100, 4100),
        )
        self.assertEqual(run.round_number, 1)
        # Second lock attempt on live PGID fails
        self.assertFalse(
            self.store.acquire_worktree_lock(
                run.worktree_slug,
                item="R5-99.01",
                run_id="run-dup",
                pid=4200,
                pgid=4200,
                is_pgid_alive=lambda pgid: pgid in alive_pgids,
            )
        )
        # Stop by session id kills exact recorded PGID and releases lock
        self.assertTrue(disp.stop_run_by_session_id(run.run_id))
        self.assertEqual(killed, [(4100, int(signal.SIGTERM))])
        self.assertEqual(self.store.get_item("R5-99.01").status, "queued")

    def test_setsid_launch_and_stop_targets_only_session_group(self) -> None:
        disp = Dispatcher(self.cfg, self.store)
        quotas = {"codex": PoolQuotaSnapshot("codex", 90.0, 4.0), "agy": PoolQuotaSnapshot("agy", 90.0, 4.0)}
        self.store.upsert_item("R47-82.99", "Master fix", tier=1, requires_spec=False)
        dispatched = disp.dispatch_one(
            "R47-82.99",
            base_sha="c" * 40,
            quotas=quotas,
            cmd_builder=lambda _row, _choice, _wt: ["python3", "-c", "import time; time.sleep(30)"],
        )
        self.assertGreater(dispatched.pgid, 1)
        self.assertEqual(dispatched.pid, dispatched.pgid)  # session leader!
        self.assertNotEqual(dispatched.pgid, os.getpgrp())
        self.assertTrue(disp.stop_run_by_session_id(dispatched.run_id))
        # Reap child cleanly
        try:
            os.waitpid(dispatched.pid, 0)
        except ChildProcessError:
            pass

    def test_zero_penalty_score_gap_parks_and_queues_compiler_item(self) -> None:
        router = BanditRouter()
        disp = Dispatcher(self.cfg, self.store, router=router)
        quotas = {"codex": PoolQuotaSnapshot("codex", 90.0, 4.0), "agy": PoolQuotaSnapshot("agy", 90.0, 4.0)}

        self.store.upsert_item("R5-50.01", "App workflow", tier=2, requires_spec=False)
        run = disp.dispatch_one(
            "R5-50.01",
            base_sha="d" * 40,
            quotas=quotas,
            launcher=lambda _cmd, _wt, _pkt: (5001, 5001),
        )
        before_post = router.posteriors[run.routing.arm.arm_key]
        before_beta = before_post.beta
        before_obs = before_post.observations

        self.cfg.score_gaps_dir.mkdir(parents=True, exist_ok=True)
        receipt = self.cfg.score_gaps_dir / "R5-50.01.json"
        receipt.write_text(
            json.dumps(
                {
                    "status": "SCORE_GAP",
                    "exit_code": 42,
                    "item": "R5-50.01",
                    "construct": "window lag() over partition",
                    "why": "Score comprehension lacks lag()",
                    "repro": "app Repro {}",
                    "head_sha": "e" * 40,
                }
            ),
            encoding="utf-8",
        )
        state = disp.complete_run(run.run_id, exit_code=42, score_gap_receipt_path=receipt)
        self.assertEqual(state, "parked_score_gap")
        app_row = self.store.get_item("R5-50.01")
        self.assertEqual(app_row.round_count, 0)
        self.assertEqual(app_row.consecutive_failures, 0)
        gap_compiler = self.store.get_item(self.store.latest_score_gap("R5-50.01")["compiler_item"])
        self.assertIsNotNone(gap_compiler)
        self.assertEqual(gap_compiler.tier, 1)
        # Zero bandit penalty!
        self.assertEqual(before_post.beta, before_beta)
        self.assertEqual(before_post.observations, before_obs)

    def test_second_failure_pause_exception_hook_round_cap_and_backoff(self) -> None:
        decisions = [
            {"action": "rerun", "diagnosis": "missing import in test", "fix_scope": "tests/foo.rs"},
        ]
        disp = Dispatcher(
            self.cfg,
            self.store,
            exception_handler=lambda _ctx: decisions[0],
        )
        quotas = {"codex": PoolQuotaSnapshot("codex", 90.0, 4.0), "agy": PoolQuotaSnapshot("agy", 90.0, 4.0)}
        self.assertEqual(disp.current_lane_cap(host_overloaded=False, elevated_failures=False), 12)
        self.assertEqual(disp.current_lane_cap(host_overloaded=True, elevated_failures=False), 8)
        self.assertEqual(disp.current_lane_cap(host_overloaded=True, elevated_failures=True), 6)

        self.store.upsert_item("R6-10.01", "Off-milestone item", tier=3, requires_spec=False, max_rounds=3)
        # Round 1 failure -> simple requeue without calling exception agent
        r1 = disp.dispatch_one("R6-10.01", base_sha="1" * 40, quotas=quotas, launcher=lambda *_: (601, 601))
        self.assertEqual(disp.complete_run(r1.run_id, exit_code=1, failure_signature="E0425"), "queued")

        # Round 2 failure -> triggers exception agent -> typed RerunAction records diagnosis & escalates round 3
        r2 = disp.dispatch_one("R6-10.01", base_sha="1" * 40, quotas=quotas, launcher=lambda *_: (602, 602))
        self.assertEqual(r2.routing.mode, "middle_preferred")
        self.assertEqual(disp.complete_run(r2.run_id, exit_code=1, failure_signature="E0425"), "queued")
        self.assertIn("missing import", self.store.get_item("R6-10.01").diagnosis_note or "")

        # At the threshold, require a fresh assessment rather than a human cap lift.
        r3 = disp.dispatch_one("R6-10.01", base_sha="1" * 40, quotas=quotas, launcher=lambda *_: (603, 603))
        self.assertEqual(disp.complete_run(r3.run_id, exit_code=1, failure_signature="E0425"), "paused_diagnosis")
        row = self.store.get_item("R6-10.01")
        self.assertIsNone(row.diagnosis_note)
        with self.assertRaises(ValueError):
            disp.dispatch_one(row.item, base_sha="1" * 40, quotas=quotas, launcher=lambda *_: (604, 604))
        self.store.continue_after_checkpoint(row, evidence="Import fixed; generated symbol owner now identified",
                                            fix_scope="Use the generated symbol's actual module")
        r4 = disp.dispatch_one(row.item, base_sha="1" * 40, quotas=quotas, launcher=lambda *_: (604, 604))
        self.assertEqual(disp.complete_run(r4.run_id, exit_code=1, failure_signature="E0425"), "paused_diagnosis")
        self.assertEqual(self.store.get_item(row.item).round_count, 4)

    def test_exception_parser_rejects_raw_kill_and_score_gap_rerun(self) -> None:
        ctx = ExceptionContext(
            trigger=ExceptionTrigger.SECOND_FAILURE,
            item="R2-01.01",
            round_number=2,
            consecutive_failures=2,
            max_rounds=4,
            failure_signature="timeout",
            summary="failed twice",
        )
        # Diagnostic prose mentioning pkill/pgrep parses cleanly as a typed RerunAction (no shell executed)
        ok_rerun = parse_exception_decision(
            {"action": "rerun", "diagnosis": "test script hung because pgrep matched its own shell", "fix_scope": "x"},
            ctx,
        )
        self.assertIsInstance(ok_rerun, RerunAction)

        gap_ctx = ExceptionContext(
            trigger=ExceptionTrigger.SCORE_GAP,
            item="R2-01.01",
            round_number=1,
            consecutive_failures=0,
            max_rounds=4,
            failure_signature="exit:42",
            summary="score gap",
        )
        with self.assertRaises(ExceptionValidationError):
            parse_exception_decision(
                {"action": "rerun", "diagnosis": "write rust workaround", "fix_scope": "open/"},
                gap_ctx,
            )
        esc = parse_exception_decision(
            {"action": "escalate", "question_for_doug": "Add window lag?", "recommendation": "Yes in R25"},
            gap_ctx,
        )
        self.assertIsInstance(esc, EscalateAction)
        park = parse_exception_decision(
            {"action": "park", "reason": "Waiting on compiler item", "queue_compiler_item": "R25-99.01"},
            gap_ctx,
        )
        self.assertIsInstance(park, ParkAction)

    def test_batch_landing_canary_and_error_budget_allocation(self) -> None:
        disp = Dispatcher(self.cfg, self.store)
        quotas = {"codex": PoolQuotaSnapshot("codex", 90.0, 4.0), "agy": PoolQuotaSnapshot("agy", 90.0, 4.0)}
        now = 1_700_000_000.0

        # Seed 6 clean historical runs -> 100% first pass -> 100% of 12 slots on core product
        for i in range(6):
            self.store.record_metric(
                RunMetricRecord(
                    run_id=f"hist-{i}",
                    item=f"R2-00.{i:02d}",
                    outcome="landed",
                    first_pass=True,
                    spec_to_land_min=20.0,
                    gate_wait_min=6.0,
                    score_loc_delta=40,
                    rust_loc_delta=0,
                    is_score_gap=False,
                ),
                now=now + i,
            )
        budget_ok = disp.current_budget()
        self.assertTrue(budget_ok.within_budget)
        self.assertEqual(budget_ok.product_slots, 12)
        self.assertEqual(budget_ok.factory_repair_slots, 0)

        # Enqueue, run, and batch-land a process-touching change -> triggers 10-run canary!
        self.store.upsert_item("R47-90.01", "Gate tweak", tier=1, requires_spec=False, now=now + 10)
        r = disp.dispatch_one(
            "R47-90.01",
            base_sha="a" * 40,
            quotas=quotas,
            launcher=lambda *_: (701, 701),
            now=now + 11,
        )
        disp.complete_run(r.run_id, exit_code=0, branch_ref="refs/heads/w1", head_sha="f" * 40, now=now + 50)
        landed = disp.land_ready_batch(
            merge_and_gate_fn=lambda _rows: (0, "9" * 40, ["dev/scripts/push-gate.sh"], 0, 10),
            now=now + 80,
        )
        self.assertTrue(landed.landed)
        self.assertEqual(self.store.get_item("R47-90.01").status, "landed")

        # Next 10 runs get tagged with epoch "9"*40; simulate regression -> canary flags it & budget diverts slots!
        for j in range(10):
            self.store.record_metric(
                RunMetricRecord(
                    run_id=f"can-{j}",
                    item=f"R5-10.{j:02d}",
                    outcome="failed" if j < 6 else "landed",
                    first_pass=(j >= 6),
                    spec_to_land_min=35.0,
                    gate_wait_min=22.0,
                    score_loc_delta=10,
                    rust_loc_delta=0,
                    is_score_gap=False,
                ),
                now=now + 100 + j,
            )
        canary = disp.metrics.evaluate_canary(self.store.list_metrics(), "9" * 40)
        self.assertTrue(canary.complete)
        self.assertTrue(canary.regressed)

        tripped = disp.current_budget()
        self.assertFalse(tripped.within_budget)
        self.assertGreaterEqual(tripped.factory_repair_slots, 1)
        self.assertEqual(tripped.product_slots + tripped.factory_repair_slots, tripped.total_slots)


class BanditAndConfigTests(unittest.TestCase):
    def test_quota_parsers_and_deterministic_capacity_tie_break(self) -> None:
        agy_snap = parse_agy_usage_text("agy", "5h window: 35% used (3.5h until reset)\nweekly: 20% used (100h)")
        self.assertAlmostEqual(agy_snap.remaining_pct, 65.0)
        self.assertAlmostEqual(agy_snap.weekly_remaining_pct, 80.0)

        cancelling = parse_codex_usage("codex-expiring", used_percent=60.0, hours_until_reset=4.0, cancelling=True)
        self.assertEqual(cancelling.scarcity_weight(), 0.0)

        scarce = parse_codex_usage("codex-main", used_percent=95.0, hours_until_reset=4.5, cancelling=False)
        self.assertGreater(scarce.scarcity_weight(), 0.5)

        arms = (
            ArmSpec("score_app", "hydrogen", "high", "agy", tier=1),
            ArmSpec("score_app", "neon", "high", "codex-main", tier=2),
            ArmSpec("score_app", "neon", "high", "codex-expiring", tier=2),
            ArmSpec("score_app", "fable", "high", "agy", tier=3),
        )
        router = BanditRouter(arms)
        # Seed mature posteriors so tier-2 arms have identical quality, isolating scarcity preference
        for a in arms:
            router.load_posterior(a, alpha=20.0, beta=2.0, observations=22, ewma_quota_pct=4.0, ewma_wall_min=8.0)

        quotas = {
            "agy": agy_snap,
            "codex-expiring": cancelling,
            "codex-main": scarce,
        }
        for r in (1, 2, 7):
            pick = router.select_arm("score_app", quotas, round_number=r)
            self.assertEqual(pick.arm.pool, "codex-expiring")
            self.assertEqual(pick.mode, "middle_preferred")

    def test_cancelling_pool_drains_first_while_preserving_cross_vendor_reviews(self) -> None:
        router = BanditRouter()
        quotas = {
            "codex": PoolQuotaSnapshot("codex", remaining_pct=80.0, hours_until_reset=4.0, weekly_remaining_pct=80.0),
            "agy": PoolQuotaSnapshot("agy", remaining_pct=80.0, hours_until_reset=4.0, weekly_remaining_pct=80.0),
            "claude": PoolQuotaSnapshot(
                "claude", remaining_pct=100.0, hours_until_reset=5.0, weekly_remaining_pct=100.0, cancelling=True
            ),
            "pi": PoolQuotaSnapshot("pi", remaining_pct=0.0, hours_until_reset=5.0, weekly_remaining_pct=0.0),
        }
        # Worker dispatch drains the cancelling pool first (preferring opus over fable on tier 3)
        strongest = router.select_arm("compiler_k3_core", quotas)
        self.assertEqual((strongest.arm.pool, strongest.arm.model), ("claude", "opus"))
        middle = router.select_arm("single_module_rust", quotas)
        self.assertEqual(middle.arm.pool, "claude")
        # Cross-vendor diff review still avoids the worker's cancelling pool
        review = router.select_arm("diff_review", quotas, avoid_pools=({"claude"},))
        self.assertNotEqual(review.arm.pool, "claude")

    def test_external_toml_config_and_cli_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_file = root / "factory.toml"
            cfg_file.write_text(
                "\n".join(
                    [
                        'state_db_path = "db/state.sqlite3"',
                        'worktrees_root = "wt"',
                        'score_gaps_dir = "gaps"',
                        "backoff_ladder = [12, 8, 6]",
                        "explore_rate = 0.12",
                        "[pools.codex]",
                        "cancelling = true",
                        "reset_window_hours = 5.0",
                        "max_slots = 6",
                    ]
                ),
                encoding="utf-8",
            )
            cfg = load_config(cfg_file)
            self.assertTrue(cfg.pools["codex"].cancelling)
            self.assertEqual(cli_main(["--config", str(cfg_file), "enqueue", "--item", "R5-01.01", "--title", "Demo"]), 0)
            spec_file = root / "spec.md"
            spec_file.write_text(sample_spec_text("R5-01.01"), encoding="utf-8")
            self.assertEqual(cli_main(["--config", str(cfg_file), "attach-spec", "--spec-file", str(spec_file)]), 0)
            self.assertEqual(
                cli_main(["--config", str(cfg_file), "approve-spec", "--item", "R5-01.01", "--approved-by", "Doug"]),
                0,
            )
            self.assertEqual(cli_main(["--config", str(cfg_file), "status"]), 0)


    def test_reviewer_soundness_guards_pgid_pid_reuse_bandit_persistence_and_master_red(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = FactoryConfig.default_for_root(root)
            store = FactoryStore(cfg.state_db_path)
            try:
                killed: list[tuple[int, int]] = []
                ticks_map = {9100: 123456}
                disp = Dispatcher(
                    cfg,
                    store,
                    is_pgid_alive=lambda _pgid: True,
                    killpg_fn=lambda pgid, sig: killed.append((pgid, sig)),
                    read_proc_ticks=lambda pid: ticks_map.get(pid),
                )
                quotas = {"codex": PoolQuotaSnapshot("codex", 85.0, 4.0), "agy": PoolQuotaSnapshot("agy", 85.0, 4.0)}

                # 1a. Refuses caller PGID self-kill on dispatch/stop
                store.upsert_item("R47-01.01", "Self-pgid check", tier=1, requires_spec=False)
                with self.assertRaises(RuntimeError):
                    disp.dispatch_one(
                        "R47-01.01",
                        base_sha="a" * 40,
                        quotas=quotas,
                        launcher=lambda *_: (os.getpgrp(), os.getpgrp()),
                    )

                # 1b. Recycled PID/PGID (mismatched proc_start_ticks) skips killpg!
                run = disp.dispatch_one(
                    "R47-01.01",
                    base_sha="a" * 40,
                    quotas=quotas,
                    launcher=lambda *_: (9100, 9100),
                )
                ticks_map[9100] = 999999  # Simulate OS recycling PID 9100
                self.assertTrue(disp.stop_run_by_session_id(run.run_id))
                self.assertEqual(killed, [])

                # 2. Bandit posterior persists across Dispatcher reloads, and diagnosis_note clears on run start
                ticks_map[9200] = 555555
                r_ok = disp.dispatch_one(
                    "R47-01.01",
                    base_sha="a" * 40,
                    quotas=quotas,
                    launcher=lambda *_: (9200, 9200),
                )
                arm_key = r_ok.routing.arm.arm_key
                disp.complete_run(r_ok.run_id, exit_code=0, branch_ref="refs/heads/ok", head_sha="b" * 40)

                disp_reloaded = Dispatcher(cfg, store)
                self.assertEqual(disp_reloaded.router.posteriors[arm_key].observations, 1)

                # 3 & 4. Master-red blocks non-Tier-1 dispatch; ParkAction queues compiler item & records gradable metric
                disp_reloaded.set_master_deferred_failed(True)
                store.upsert_item("R5-88.01", "Feature item", tier=2, requires_spec=False)
                store.upsert_item("R47-88.01", "Master repair", tier=1, requires_spec=False)
                chosen = disp_reloaded.select_dispatchable_items(quotas=quotas)
                self.assertEqual([c.item for c in chosen], ["R47-88.01"])

                disp_reloaded.set_master_deferred_failed(False)
                park_disp = Dispatcher(
                    cfg,
                    store,
                    exception_handler=lambda _ctx: {
                        "action": "park",
                        "reason": "Needs new IR op",
                        "queue_compiler_item": "R25-88.01",
                    },
                )
                f1 = park_disp.dispatch_one("R5-88.01", base_sha="a" * 40, quotas=quotas, launcher=lambda *_: (9301, 9301))
                park_disp.complete_run(f1.run_id, exit_code=1, failure_signature="err")
                f2 = park_disp.dispatch_one("R5-88.01", base_sha="a" * 40, quotas=quotas, launcher=lambda *_: (9302, 9302))
                self.assertEqual(park_disp.complete_run(f2.run_id, exit_code=1, failure_signature="err"), "parked")
                self.assertIsNotNone(store.get_item("R25-88.01"))
                # 5. Two SCORE_GAP records + 1 failure => gradable_count == 1 (< 3), so statistical rate budget does NOT false-trip
                store.record_metric(
                    RunMetricRecord("g1", "R5-01.01", "score_gap", False, None, None, 0, 0, True)
                )
                store.record_metric(
                    RunMetricRecord("g2", "R5-01.02", "score_gap", False, None, None, 0, 0, True)
                )
                snap = park_disp.metrics.summarize(store.list_metrics())
                self.assertEqual(snap.gradable_count, 1)
                self.assertTrue(park_disp.metrics.allocate_slots(12, snap).within_budget)
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
