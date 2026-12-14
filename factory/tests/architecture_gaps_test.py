"""End-to-end tests for the 7 first-principles Factory architectural fixes."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

from factory.bandit import ArmSpec, BanditRouter, PoolQuotaSnapshot
from factory.config import FactoryConfig, PoolConfig
from factory.dispatcher import Dispatcher
from factory.exceptions import EscalateAction
from factory.hosts import is_any_build_host_overloaded
from factory.quota import read_usage_history_tsv_quota
from factory.reviewer import DESIGN_MAX_BYTES, DESIGN_MAX_NON_EMPTY_LINES, review_completed_run
from factory.spec import validate_acceptance_spec
from factory.state import FactoryStore
from factory.web_detail import build_item_detail_payload, render_item_detail_page
from factory.worker import REBASE_CONFLICT_RC, build_real_merge_and_gate_fn, write_worker_brief


def _sample_spec(item_id: str, lang: str = "rust") -> str:
    return "\n".join(
        [
            f"item: {item_id}",
            f"allowed_languages: {lang}",
            "## Outcome",
            f"Deliver {item_id} behavior cleanly with focused tests.",
            "Do not alter unrelated crates or compatibility shims.",
            "## Non-goals",
            "- No extra subsystems or speculative configuration knobs.",
            "- No changes outside the named module.",
            "## Sketch",
            "```rust",
            "pub fn execute_unit() -> bool { true }",
            "```",
            "Verify deterministic pass under unit test.",
            "Keep implementation minimal and direct.",
            "Done when focused test passes.",
        ]
    )


class ArchitectureGapsTest(unittest.TestCase):
    def test_1_async_land_and_pre_review_dispatch_do_not_block_tick(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = FactoryConfig.default_for_root(root)
            store = FactoryStore(cfg.state_db_path)
            try:
                store.upsert_item("A-READY", "Already reviewed item", tier=2, on_milestone=True)
                store.attach_spec(validate_acceptance_spec(_sample_spec("A-READY"), approved_by="Doug"))
                store.update_item_state("A-READY", status="ready_to_land", branch_ref="refs/heads/factory/a-ready", head_sha="a" * 40)

                store.upsert_item("B-QUEUED", "Independent queued item", tier=2, on_milestone=True)
                store.attach_spec(validate_acceptance_spec(_sample_spec("B-QUEUED"), approved_by="Doug"))

                disp = Dispatcher(cfg, store)
                # Override dispatch_one via monkeypatch-free stubbed worker command so real tick runs fast
                object.__setattr__(cfg, "worker_commands", {"codex": ("/bin/sh", "-c", "sleep 0.2"), "agy": ("/bin/sh", "-c", "sleep 0.2")})
                subprocess.run(["git", "init", str(root)], capture_output=True, check=True)
                subprocess.run(["git", "-C", str(root), "config", "user.email", "t@example.com"], check=True)
                subprocess.run(["git", "-C", str(root), "config", "user.name", "Test"], check=True)
                (root / "README.md").write_text("hi\n", encoding="utf-8")
                subprocess.run(["git", "-C", str(root), "add", "README.md"], check=True)
                subprocess.run(["git", "-C", str(root), "commit", "-m", "init"], capture_output=True, check=True)

                # Pre-lock _batch_land as if a 20-minute push-gate is currently running in background!
                store.acquire_worktree_lock(
                    "_batch_land",
                    item="_batch_land",
                    run_id="land-batch-live",
                    pid=os.getpid(),
                    pgid=os.getpgrp(),
                    proc_start_ticks=None,
                )
                quotas = {
                    "codex": PoolQuotaSnapshot("codex", 90.0, 4.0),
                    "agy": PoolQuotaSnapshot("agy", 90.0, 4.0),
                }
                summary = disp.tick(quotas=quotas, async_land=True)
                self.assertEqual(len(summary.dispatched), 1)
                self.assertIsNotNone(summary.land_outcome)
                assert summary.land_outcome is not None
                self.assertEqual(summary.land_outcome.reason, "async_land_already_running")
            finally:
                store.close()

    def test_2_runner_shim_kills_orphan_pgid_children_and_reaper_honors_exit_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            exit_file = Path(tmp) / "exit.json"
            shim = Path(__file__).resolve().parents[1] / "runner_shim.py"
            # Spawn shim in its own setsid session; inner command forks a background `sleep 60` and exits 0.
            proc = subprocess.Popen(
                [
                    sys.executable,
                    "-B",
                    str(shim),
                    "--exit-file",
                    str(exit_file),
                    "--",
                    "/bin/sh",
                    "-c",
                    "sleep 60 >/dev/null 2>&1 & exit 0",
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            rc = proc.wait(timeout=5.0)
            self.assertEqual(rc, 0)
            self.assertTrue(exit_file.is_file())
            data = json.loads(exit_file.read_text(encoding="utf-8"))
            self.assertEqual(data["exit_code"], 0)
            # Give kernel a brief moment to deliver SIGTERM to background sleep 60 in PGID == proc.pid
            deadline = time.time() + 2.0
            pgid_alive = True
            while time.time() < deadline:
                try:
                    os.killpg(proc.pid, 0)
                except ProcessLookupError:
                    pgid_alive = False
                    break
                time.sleep(0.05)
            self.assertFalse(pgid_alive, "Orphan background child in worker PGID should be terminated on shim exit")

    def test_3_host_overload_auto_wired_and_per_pool_max_slots_enforced(self) -> None:
        self.assertFalse(
            is_any_build_host_overloaded(
                [{"reachable": True, "cpus": 16, "load_1m": 4.0, "mem_pct": 55.0, "disk_total_gib": 500.0, "disk_free_gib": 120.0, "disk_pct": 76.0}]
            )
        )
        self.assertTrue(
            is_any_build_host_overloaded(
                [{"reachable": True, "cpus": 8, "load_1m": 3.0, "mem_pct": 92.5, "disk_total_gib": 500.0, "disk_free_gib": 120.0, "disk_pct": 76.0}]
            )
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pools = {
                "codex": PoolConfig(pool_id="codex", max_slots=1),
                "agy": PoolConfig(pool_id="agy", max_slots=1),
            }
            arms = (
                ArmSpec("single_module_rust", "astra", "high", "codex", tier=2),
                ArmSpec("single_module_rust", "neon", "high", "agy", tier=2),
            )
            cfg = FactoryConfig(
                state_db_path=root / "state.sqlite3",
                worktrees_root=root / "wt",
                score_gaps_dir=root / "gaps",
                repo_root=root,
                fetch_origin_on_worktree_setup=False,
                pools=pools,
                arms=arms,
            )
            store = FactoryStore(cfg.state_db_path)
            try:
                for idx in range(3):
                    iid = f"SLOT-{idx}"
                    store.upsert_item(iid, f"Slot item {idx}", tier=2, task_class="single_module_rust", requires_spec=False)
                disp = Dispatcher(cfg, store, router=BanditRouter(arms, explore_rate=0.0))
                # Exhaust agy so ONLY codex (max_slots=1) is eligible!
                quotas = {
                    "codex": PoolQuotaSnapshot("codex", 80.0, 4.0),
                    "agy": PoolQuotaSnapshot("agy", 0.0, 4.0),
                }
                elig = disp.select_dispatchable_items(quotas=quotas)
                self.assertEqual(len(elig), 1, "Single pool with max_slots=1 must cap selection at 1 item")
                disp.dispatch_one("SLOT-0", base_sha="0" * 40, quotas=quotas, launcher=lambda c, w, p: (99991, 99991))
                with self.assertRaises(RuntimeError):
                    disp.dispatch_one("SLOT-1", base_sha="0" * 40, quotas=quotas, launcher=lambda c, w, p: (99992, 99992))
            finally:
                store.close()

    def test_4_stale_tsv_preserves_low_quota_floor_until_window_resets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tsv = Path(tmp) / "usage-history.tsv"
            now = 1_800_000_000.0
            # Row is 3 hours old (> 2h max_age_sec), 5h window is 5.0h, 99.5% used (0.5% left <= 1.0% reserve)
            tsv.write_text(f"{now - 10800:.0f}\tcodex_main\t40.0\t99.5\n", encoding="utf-8")
            pool = PoolConfig(pool_id="codex", reset_window_hours=5.0, reserve_pct=1.0, usage_tsv_key="codex_main")
            snap = read_usage_history_tsv_quota(pool, tsv, max_age_sec=7200.0, now=now)
            self.assertIsNotNone(snap)
            assert snap is not None
            self.assertTrue(snap.exhausted)
            self.assertAlmostEqual(snap.remaining_pct, 0.5)
            # Once 6 hours pass (> 5h reset window) and weekly still has 60% left, stale row expires cleanly
            snap_after_reset = read_usage_history_tsv_quota(pool, tsv, max_age_sec=7200.0, now=now + 12000)
            self.assertIsNone(snap_after_reset)

    def test_5_and_6_unlanded_predecessor_pipelining_and_zero_penalty_rebase_conflict(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            remote = root / "remote.git"
            repo = root / "repo"
            subprocess.run(["git", "init", "--bare", str(remote)], capture_output=True, check=True)
            subprocess.run(["git", "clone", str(remote), str(repo)], capture_output=True, check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.email", "f@example.com"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "Factory"], check=True)
            (repo / "a.txt").write_text("base\n", encoding="utf-8")
            (repo / "shared.txt").write_text("line1\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-m", "initial"], capture_output=True, check=True)
            subprocess.run(["git", "-C", str(repo), "push", "-u", "origin", "HEAD:master"], capture_output=True, check=True)
            base_sha = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()

            cfg = FactoryConfig.default_for_root(root / "state", repo_root=repo)
            store = FactoryStore(cfg.state_db_path)
            try:
                store.upsert_item("PRED-1", "Predecessor item", tier=2, requires_spec=False, on_milestone=True)
                store.upsert_item("SUCC-2", "Successor item", tier=2, requires_spec=False, on_milestone=True)
                store.set_item_edges("SUCC-2", depends_on=["PRED-1"])

                # Create PRED-1 worktree commit adding pred.txt
                wt_pred = cfg.worktrees_root / "pred-1"
                subprocess.run(["git", "-C", str(repo), "worktree", "add", "-B", "factory/pred-1", str(wt_pred), base_sha], capture_output=True, check=True)
                (wt_pred / "pred.txt").write_text("from pred\n", encoding="utf-8")
                subprocess.run(["git", "-C", str(wt_pred), "add", "pred.txt"], check=True)
                subprocess.run(["git", "-C", str(wt_pred), "commit", "-m", "pred work"], capture_output=True, check=True)
                pred_sha = subprocess.run(["git", "-C", str(wt_pred), "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
                store.record_run_start(run_id="r-pred", item="PRED-1", worktree_slug="pred-1", round_number=1, arm_key="single_module_rust:astra:high:codex", pid=10, pgid=10, pool="codex", model="astra", effort="high", base_sha=base_sha)
                review_completed_run(config=cfg, store=store, run_id="r-pred", item=store.get_item("PRED-1"),
                    base_sha=base_sha, head_sha=pred_sha, worktree_path=wt_pred, worker_pool="codex",
                    reviewer_fn=lambda *_: '{"verdict":"approve","notes":"checked"}')
                store.finish_run_record("r-pred", status="succeeded", exit_code=0, head_sha=pred_sha)
                store.update_item_state("PRED-1", status="ready_to_land", branch_ref="refs/heads/factory/pred-1", head_sha=pred_sha, round_count=1)

                disp = Dispatcher(cfg, store)
                quotas = {"codex": PoolQuotaSnapshot("codex", 90.0, 4.0), "agy": PoolQuotaSnapshot("agy", 90.0, 4.0)}

                # UI payload for SUCC-2 should see PRED-1 satisfied_for_start=True!
                det_ready = build_item_detail_payload(cfg, store, "SUCC-2")
                assert det_ready is not None
                self.assertTrue(det_ready["dependencies"][0]["satisfied_for_start"])

                # SUCC-2 is immediately eligible on PRED-1's unlanded head_sha!
                elig = disp.select_dispatchable_items(quotas=quotas)
                self.assertEqual([x.item for x in elig], ["SUCC-2"])
                all_map = {x.item: x for x in store.list_items()}
                self.assertEqual(disp.resolve_item_base_sha(all_map["SUCC-2"], all_map, base_sha), pred_sha)

                # Create SUCC-2 commit branching off pred_sha
                wt_succ = cfg.worktrees_root / "succ-2"
                subprocess.run(["git", "-C", str(repo), "worktree", "add", "-B", "factory/succ-2", str(wt_succ), pred_sha], capture_output=True, check=True)
                (wt_succ / "succ.txt").write_text("from succ\n", encoding="utf-8")
                subprocess.run(["git", "-C", str(wt_succ), "add", "succ.txt"], check=True)
                subprocess.run(["git", "-C", str(wt_succ), "commit", "-m", "succ work"], capture_output=True, check=True)
                succ_sha = subprocess.run(["git", "-C", str(wt_succ), "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
                store.record_run_start(run_id="r-succ", item="SUCC-2", worktree_slug="succ-2", round_number=1, arm_key="single_module_rust:astra:high:codex", pid=11, pgid=11, pool="codex", model="astra", effort="high", base_sha=pred_sha)
                review_completed_run(config=cfg, store=store, run_id="r-succ", item=store.get_item("SUCC-2"),
                    base_sha=pred_sha, head_sha=succ_sha, worktree_path=wt_succ, worker_pool="codex",
                    reviewer_fn=lambda *_: '{"verdict":"approve","notes":"checked"}')
                store.finish_run_record("r-succ", status="succeeded", exit_code=0, head_sha=succ_sha)
                store.update_item_state("SUCC-2", status="ready_to_land", branch_ref="refs/heads/factory/succ-2", head_sha=succ_sha, round_count=1)

                # Land both in a single batch (SUCC-2 listed even if PRED-1 was squashed first!)
                gate_fn = build_real_merge_and_gate_fn(cfg, store, gate_cmd=("/bin/true",))
                out = disp.land_ready_batch(merge_and_gate_fn=gate_fn)
                self.assertTrue(out.landed)
                self.assertEqual(out.items, ("PRED-1", "SUCC-2"))

                # Now test Fix #6: conflicting edit on origin/master triggers REBASE_CONFLICT_RC (74) with ZERO bandit penalty!
                store.upsert_item("CONFLICT-1", "Conflicting item", tier=2, requires_spec=False)
                wt_conf = cfg.worktrees_root / "conflict-1"
                subprocess.run(["git", "-C", str(repo), "worktree", "add", "-B", "factory/conflict-1", str(wt_conf), base_sha], capture_output=True, check=True)
                (wt_conf / "shared.txt").write_text("worker_change\n", encoding="utf-8")
                subprocess.run(["git", "-C", str(wt_conf), "add", "shared.txt"], check=True)
                subprocess.run(["git", "-C", str(wt_conf), "commit", "-m", "worker edit"], capture_output=True, check=True)
                conf_sha = subprocess.run(["git", "-C", str(wt_conf), "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
                store.record_run_start(run_id="r-conf", item="CONFLICT-1", worktree_slug="conflict-1", round_number=1, arm_key="single_module_rust:astra:high:codex", pid=12, pgid=12, pool="codex", model="astra", effort="high", base_sha=base_sha)
                review_completed_run(config=cfg, store=store, run_id="r-conf", item=store.get_item("CONFLICT-1"),
                    base_sha=base_sha, head_sha=conf_sha, worktree_path=wt_conf, worker_pool="codex",
                    reviewer_fn=lambda *_: '{"verdict":"approve","notes":"checked"}')
                store.finish_run_record("r-conf", status="succeeded", exit_code=0, head_sha=conf_sha)
                store.update_item_state("CONFLICT-1", status="ready_to_land", branch_ref="refs/heads/factory/conflict-1", head_sha=conf_sha, round_count=1)

                # Advance origin/master on the exact same line in shared.txt!
                subprocess.run(["git", "-C", str(repo), "pull", "--ff-only", "origin", "master"], capture_output=True, check=True)
                (repo / "shared.txt").write_text("master_conflicting_change\n", encoding="utf-8")
                subprocess.run(["git", "-C", str(repo), "add", "shared.txt"], check=True)
                subprocess.run(["git", "-C", str(repo), "commit", "-m", "master conflict"], capture_output=True, check=True)
                subprocess.run(["git", "-C", str(repo), "push", "origin", "HEAD:master"], capture_output=True, check=True)

                out_conf = disp.land_ready_batch(merge_and_gate_fn=gate_fn)
                self.assertFalse(out_conf.landed)
                self.assertEqual(out_conf.gate_exit_code, REBASE_CONFLICT_RC)
                conf_row = store.get_item("CONFLICT-1")
                assert conf_row is not None
                self.assertEqual(conf_row.status, "queued")
                self.assertEqual(conf_row.consecutive_failures, 0)
                self.assertEqual(conf_row.round_count, 0)
                # Verify r-conf remained 'succeeded' (not marked failed in SQLite bandit stats!)
                run_rec = store.get_run("r-conf")
                assert run_rec is not None
                self.assertEqual(run_rec["status"], "succeeded")
            finally:
                store.close()

    def test_7_single_source_design_constants_and_proxy_routed_exception_escalation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = FactoryConfig.default_for_root(root)
            store = FactoryStore(cfg.state_db_path)
            try:
                store.upsert_item("DES-1", "Design item", pipeline_stage="design", requires_spec=False)
                d_row = store.get_item("DES-1")
                assert d_row is not None
                brief = write_worker_brief(
                    config=cfg,
                    run_id="r-des",
                    row=d_row,
                    worker_packet="role: architect_design",
                    worktree_path=root / "wt",
                    branch_name="factory/des-1",
                ).read_text(encoding="utf-8")
                self.assertIn(f"<= {DESIGN_MAX_NON_EMPTY_LINES} non-empty lines", brief)
                self.assertIn(f"<= {DESIGN_MAX_BYTES:,} bytes", brief)

                # Exception EscalateAction routes via Doug's Proxy -> decide_and_continue -> 'queued' (zero needs_you!)
                store.upsert_item("ESC-1", "Exception item", requires_spec=False)
                store.update_item_state("ESC-1", status="queued", consecutive_failures=1)
                disp = Dispatcher(
                    cfg,
                    store,
                    exception_handler=lambda _ctx: {
                        "action": "escalate",
                        "question_for_doug": "Should helper live in mod A or mod B?",
                        "recommendation": "Put helper in mod A alongside existing owner.",
                    },
                )
                run = disp.dispatch_one("ESC-1", base_sha="0" * 40, quotas={"codex": PoolQuotaSnapshot("codex", 90.0, 4.0)}, launcher=lambda c, w, p: (88888, 88888))
                next_state = disp.complete_run(run.run_id, exit_code=1, failure_signature="exit:1")
                self.assertEqual(next_state, "queued")
                self.assertEqual(len(store.list_inbox_events(unresolved_only=True)), 0)
                self.assertEqual(len(store.list_proxy_decisions(item="ESC-1")), 1)

                # Also verify web_detail explains dependency blocker clearly when queued behind a running predecessor
                store.upsert_item("WAIT-CHILD", "Blocked child", requires_spec=False)
                store.set_item_edges("WAIT-CHILD", depends_on=["DES-1"])
                store.update_item_state("DES-1", status="running")
                det = build_item_detail_payload(cfg, store, "WAIT-CHILD")
                assert det is not None
                html = render_item_detail_page(det, "tok")
                self.assertIn("waiting on prerequisite DES-1", html)
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
