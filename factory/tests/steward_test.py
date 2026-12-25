"""Tests for autonomous Factory Steward (Duty Officer), depends_on DAG edges, and atomic_group batching."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from factory.bandit import PoolQuotaSnapshot
from factory.config import FactoryConfig, PoolConfig
from factory.dispatcher import Dispatcher
from factory.state import FactoryStore
from factory.steward import StewardIncident, detect_steward_incidents, parse_steward_json, run_steward_sweep
from factory.web_detail import build_item_detail_payload, render_item_detail_page


class FactoryStewardAndDagTests(unittest.TestCase):
    def test_zero_steward_invocations_on_healthy_state_and_forbidden_shell_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = FactoryConfig(
                state_db_path=root / "factory.sqlite3",
                worktrees_root=root / "wts",
                score_gaps_dir=root / "gaps",
                repo_root=root,
                pools={"codex": PoolConfig("codex")},
                reviewer_commands={"codex": ("/bin/echo", "{prompt_path}")},
            )
            store = FactoryStore(cfg.state_db_path)
            try:
                store.upsert_item("ok-1", "Healthy item", requires_spec=False)
                self.assertEqual(detect_steward_incidents(cfg, store, now=1000.0), [])
                inc = StewardIncident(kind="paused_diagnosis", item="ok-1", run_id=None, summary="failed 2x")
                parsed_diag = parse_steward_json('{"action":"rerun","diagnosis":"script hung when pgrep matched shell"}', incident=inc)
                self.assertEqual(parsed_diag.action, "rerun")
                with self.assertRaises(ValueError):
                    parse_steward_json('{"action":"unknown_shell_exec","diagnosis":"bad action"}', incident=inc)
            finally:
                store.close()

    def test_steward_stops_runaway_lane_by_session_id_requeues_and_renders_on_ui(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = FactoryConfig(
                state_db_path=root / "factory.sqlite3",
                worktrees_root=root / "wts",
                score_gaps_dir=root / "gaps",
                runs_dir=root / "runs",
                repo_root=root,
                pools={"codex": PoolConfig("codex"), "claude": PoolConfig("claude")},
            )
            store = FactoryStore(cfg.state_db_path)
            killed_pgids: list[tuple[int, int]] = []
            try:
                store.upsert_item("eng", "Engine v0", pipeline_stage="design", requires_spec=False)
                store.update_item_state("eng", status="running", round_count=2)
                store.record_run_start(
                    run_id="run-eng-wedged",
                    item="eng",
                    worktree_slug="eng",
                    round_number=2,
                    arm_key="architectural_design:fable:xhigh:claude",
                    pid=42424,
                    pgid=42424,
                    stage="design",
                    model="fable",
                    effort="xhigh",
                    pool="claude",
                    now=1000.0,
                )
                disp = Dispatcher(
                    cfg,
                    store,
                    is_pgid_alive=lambda pgid: pgid == 42424,
                    killpg_fn=lambda pgid, sig: killed_pgids.append((pgid, sig)),
                    read_proc_ticks=lambda _pid: None,
                )
                # At t=1000 + 30 min (1800s > 25m design limit), Steward wakes and stops run-eng-wedged!
                actions = run_steward_sweep(
                    disp,
                    steward_fn=lambda _inc, _prompt: json.dumps(
                        {
                            "action": "stop_and_requeue",
                            "diagnosis": "Worker wedged in internal subagent loop for 30m without committing.",
                            "fix_scope": "Re-dispatch with --disallowedTools Agent and apply the 3 Chair directives directly.",
                        }
                    ),
                    now=2800.0,
                )
                self.assertEqual(len(actions), 1)
                self.assertEqual(actions[0]["action"], "stop_and_requeue")
                self.assertEqual(len(killed_pgids), 1)
                self.assertEqual(killed_pgids[0][0], 42424)

                updated = store.get_item("eng")
                assert updated is not None
                self.assertEqual(updated.status, "queued")
                self.assertEqual(updated.round_count, 1)
                self.assertIn("internal subagent loop", updated.diagnosis_note or "")

                detail = build_item_detail_payload(cfg, store, "eng")
                assert detail is not None
                html_page = render_item_detail_page(detail, csrf_token="tok")
                self.assertIn("Factory Steward", html_page)
                self.assertIn("runaway_lane", html_page)
            finally:
                store.close()

    def test_depends_on_preserves_own_design_and_atomic_group_lands_together(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = FactoryConfig(
                state_db_path=root / "factory.sqlite3",
                worktrees_root=root / "wts",
                score_gaps_dir=root / "gaps",
                repo_root=root,
                pools={"codex": PoolConfig("codex")},
            )
            store = FactoryStore(cfg.state_db_path)
            try:
                store.upsert_item("eng-v0", "Design", pipeline_stage="design", requires_spec=False)
                store.attach_design("eng-v0", "# Approved v0 Design\n", approved_by="Doug", reset_for_build=False)
                store.upsert_item("s1a", "Score slice", requires_spec=False)
                store.upsert_item("s1b", "Rust slice", requires_spec=False)
                store.set_item_edges("s1a", depends_on=["eng-v0"], atomic_group="probe-batch")
                store.set_item_edges("s1b", depends_on=["eng-v0"], atomic_group="probe-batch")

                disp = Dispatcher(cfg, store)
                quotas = {"codex": PoolQuotaSnapshot("codex", 90.0, 4.0)}

                # While eng-v0 is not yet landed, s1a & s1b wait in queued
                store.update_item_state("eng-v0", status="ready_to_land")
                elig = [r.item for r in disp.select_dispatchable_items(quotas=quotas)]
                self.assertEqual(elig, [])

                # Once eng-v0 lands, slices become dispatchable without inheriting approval.
                store.update_item_state("eng-v0", status="landed")
                elig2 = disp.select_dispatchable_items(quotas=quotas)
                self.assertEqual({r.item for r in elig2}, {"s1a", "s1b"})
                self.assertIsNone(store.get_item("s1a").design_text)
                self.assertIsNone(store.get_item("s1a").design_approved_by)

                # When only s1a is ready_to_land while s1b is still running, land_ready_batch holds s1a!
                store.update_item_state("s1a", status="ready_to_land", branch_ref="refs/heads/factory/s1a", head_sha="a" * 40)
                store.update_item_state("s1b", status="running")
                out_partial = disp.land_ready_batch(merge_and_gate_fn=lambda items: (0, "c" * 40, [], 10, 0))
                self.assertFalse(out_partial.landed)
                self.assertEqual(store.get_item("s1a").status, "ready_to_land")

                # Once s1b also reaches ready_to_land, land_ready_batch merges & lands BOTH together!
                store.update_item_state("s1b", status="ready_to_land", branch_ref="refs/heads/factory/s1b", head_sha="b" * 40)
                seen_batches: list[tuple[str, ...]] = []
                out_full = disp.land_ready_batch(
                    merge_and_gate_fn=lambda items: (seen_batches.append(tuple(i.item for i in items)) or 0, "d" * 40, [], 10, 5)
                )
                self.assertTrue(out_full.landed)
                self.assertEqual(seen_batches, [("s1a", "s1b")])
                self.assertEqual(store.get_item("s1a").status, "landed")
                self.assertEqual(store.get_item("s1b").status, "landed")
            finally:
                store.close()


    def test_atomic_group_context_injected_into_reviewer_and_chair_prompts(self) -> None:
        from factory.chair import build_chair_prompt
        from factory.reviewer import build_cold_review_prompt

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = FactoryConfig(
                state_db_path=root / "factory.sqlite3",
                worktrees_root=root / "wts",
                score_gaps_dir=root / "gaps",
                repo_root=root,
                pools={"codex": PoolConfig("codex")},
            )
            store = FactoryStore(cfg.state_db_path)
            try:
                store.upsert_item("s1a", "Remove Email from Probe Score", requires_spec=False)
                store.upsert_item("s1d", "Update Probe shell script", requires_spec=False)
                store.set_item_edges("s1a", atomic_group="stage1-probe")
                store.set_item_edges("s1d", atomic_group="stage1-probe")
                s1a = store.get_item("s1a")
                s1d = store.get_item("s1d")
                assert s1a is not None and s1d is not None

                r_prompt = build_cold_review_prompt(
                    item=s1d,
                    claude_md_text="# Rules\n",
                    diff_stat="1 file changed",
                    unified_diff="+test",
                    atomic_siblings=[s1a],
                )
                self.assertIn("BEGIN ATOMIC BATCH CONTEXT (`atomic_group = stage1-probe`)", r_prompt)
                self.assertIn("`s1a`", r_prompt)

                c_prompt = build_chair_prompt(
                    item=s1d,
                    review_stage="diff_review",
                    claude_md_text="# Rules\n",
                    memory_index_text="",
                    diff_stat="1 file changed",
                    worktree_path=None,
                    settled_out_of_bounds=[],
                    reviewer_rejections=[("claude", "fable", "bug", "root.score still requires Email")],
                    atomic_siblings=[s1a],
                )
                self.assertIn("BEGIN ATOMIC BATCH CONTEXT (`atomic_group = stage1-probe`)", c_prompt)
                self.assertIn("NEVER reject (and Review Chair MUST rule `out_of_bounds`)", c_prompt)
            finally:
                store.close()


    def test_flag_factory_bug_never_pollutes_doug_needs_you_inbox(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = FactoryConfig(
                state_db_path=root / "factory.sqlite3",
                worktrees_root=root / "wts",
                score_gaps_dir=root / "gaps",
                runs_dir=root / "runs",
                repo_root=root,
                pools={"codex": PoolConfig("codex")},
            )
            store = FactoryStore(cfg.state_db_path)
            try:
                store.upsert_item("s1d", "Shell slice", requires_spec=False)
                store.update_item_state("s1d", status="paused_diagnosis", consecutive_failures=2, last_failure_sig="review_reject:bug")
                disp = Dispatcher(cfg, store)
                actions = run_steward_sweep(
                    disp,
                    steward_fn=lambda _inc, _p: json.dumps(
                        {
                            "action": "flag_factory_bug",
                            "diagnosis": "Atomic group review deadlock in reviewer.py",
                            "fix_scope": "Inject atomic_group sibling context into reviewer prompt",
                        }
                    ),
                    now=5000.0,
                )
                self.assertEqual(actions[0]["action"], "flag_factory_bug")
                # Must NEVER appear in `needs_you` for Doug!
                needs_you = [
                    e for e in store.list_inbox_events(unresolved_only=True) if e["category"] == "needs_you"
                ]
                self.assertEqual(needs_you, [])
            finally:
                store.close()



    def test_steward_catches_idle_pc_starvation_and_unreachable_build_hosts(self) -> None:
        from dataclasses import replace

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            offload = root / "offload"
            offload.mkdir(parents=True, exist_ok=True)
            h1 = offload / "hosts.json"
            h2 = offload / "hosts-pc2.json"
            h1.write_text(json.dumps({"pc": {"root": "/srv/db", "runner": "/bin/r", "port": 22022, "host_key_alias": "host-a"}}), encoding="utf-8")
            h2.write_text(json.dumps({"pc": {"root": "/srv/db", "runner": "/bin/r", "port": 22023, "host_key_alias": "host-b"}}), encoding="utf-8")

            # Simulate 6 recent Cargo jobs ALL hitting hosts.json while hosts-pc2.json got 0!
            now = 5000.0
            for idx in range(6):
                rdir = offload / "requests" / f"slug-{idx % 2}" / f"job-{idx}"
                rdir.mkdir(parents=True, exist_ok=True)
                (rdir / "request.json").write_text(
                    json.dumps({"job": f"job-{idx}", "hosts_config": str(h1), "captured_at": now - 300.0, "phase": "terminal"}),
                    encoding="utf-8",
                )

            cfg = replace(
                FactoryConfig(
                    state_db_path=root / "factory.sqlite3",
                    worktrees_root=root / "wts",
                    score_gaps_dir=root / "gaps",
                    runs_dir=root / "runs",
                    repo_root=root,
                    pools={"codex": PoolConfig("codex")},
                ),
                cargo_offload_dir=offload,
            )
            store = FactoryStore(cfg.state_db_path)
            try:
                store.record_host_samples(
                    [
                        {"host_id": "local", "label": "Local", "hostname": "coord", "sampled_at": now, "reachable": True, "cpus": 16, "cpu_pct": 10.0, "load_1m": 1.0, "mem_total_gib": 60.0, "mem_used_gib": 8.0, "mem_pct": 13.0, "disk_total_gib": 300.0, "disk_free_gib": 100.0, "disk_pct": 66.0},
                        {"host_id": "ssh-22022", "label": "SSH (:22022)", "hostname": "box", "sampled_at": now, "reachable": True, "cpus": 32, "cpu_pct": 50.0, "load_1m": 12.0, "mem_total_gib": 120.0, "mem_used_gib": 40.0, "mem_pct": 33.0, "disk_total_gib": 500.0, "disk_free_gib": 250.0, "disk_pct": 50.0},
                        {"host_id": "ssh-22023", "label": "SSH (:22023)", "hostname": "pc2", "sampled_at": now, "reachable": True, "cpus": 32, "cpu_pct": 0.3, "load_1m": 0.1, "mem_total_gib": 108.0, "mem_used_gib": 2.0, "mem_pct": 1.8, "disk_total_gib": 2000.0, "disk_free_gib": 340.0, "disk_pct": 83.0},
                    ],
                    now=now,
                )
                incs = detect_steward_incidents(cfg, store, now=now)
                self.assertEqual([i.kind for i in incs], ["build_host_starvation"])
                self.assertEqual(incs[0].item, "_fleet")

                disp = Dispatcher(cfg, store)
                captured_prompts: list[str] = []
                actions = run_steward_sweep(
                    disp,
                    steward_fn=lambda _inc, prompt: (
                        captured_prompts.append(prompt)
                        or json.dumps(
                            {
                                "action": "flag_factory_bug",
                                "diagnosis": "All 6 recent Cargo jobs routed to hosts.json (:22022) while reachable pc2 (:22023) received 0.",
                                "fix_scope": "Export MELODY_CARGO_HOSTS per worker session via select_offload_hosts_file.",
                            }
                        )
                    ),
                    now=now,
                )
                self.assertEqual(len(actions), 1)
                self.assertEqual(actions[0]["item"], "_fleet")
                self.assertEqual(actions[0]["incident"], "build_host_starvation")
                self.assertIn("pc2", captured_prompts[0])

                # Cooldown suppresses duplicate _fleet sweep within 1h
                self.assertEqual(detect_steward_incidents(cfg, store, now=now + 600.0), [])

                # Open inbox event recorded under factory_plumbing
                open_ev = [e for e in store.list_inbox_events(unresolved_only=True) if e["item"] == "_fleet"]
                self.assertEqual(len(open_ev), 1)
                self.assertIn("build_host_starvation", open_ev[0]["summary"])
            finally:
                store.close()

    def test_flag_factory_bug_does_not_reloop_or_clobber_concurrent_approve_diagnosis(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = FactoryConfig(
                state_db_path=root / "factory.sqlite3",
                worktrees_root=root / "wts",
                score_gaps_dir=root / "gaps",
                repo_root=root,
                pools={"codex": PoolConfig("codex")},
            )
            store = FactoryStore(cfg.state_db_path)
            try:
                store.upsert_item("lv", "LiveView", pipeline_stage="design", requires_spec=False)
                store.record_run_start(
                    run_id="run-lv-r6",
                    item="lv",
                    worktree_slug="lv",
                    round_number=6,
                    arm_key="architectural_design:astra:xhigh:codex",
                    pid=99999,
                    pgid=99999,
                    stage="design",
                    model="astra",
                    effort="xhigh",
                    pool="codex",
                    now=1000.0,
                )
                store.finish_run_record("run-lv-r6", status="failed", exit_code=1, now=1100.0)
                store.update_item_state("lv", status="paused_diagnosis", consecutive_failures=2, now=1100.0)
                disp = Dispatcher(cfg, store)

                # First Steward sweep flags Factory bug -> stays paused_diagnosis with [Factory Plumbing]
                actions = run_steward_sweep(
                    disp,
                    steward_fn=lambda _inc, _p: json.dumps(
                        {"action": "flag_factory_bug", "diagnosis": "Missing proxy ruling in review prompt.", "fix_scope": "Fix reviewer.py."}
                    ),
                    now=1200.0,
                )
                self.assertEqual(len(actions), 1)
                # Even 10 minutes later (>120s cooldown), Steward MUST NOT re-diagnose the same flagged run!
                self.assertEqual(detect_steward_incidents(cfg, store, now=1800.0), [])

                # Simulate concurrent approve-diagnosis happening WHILE an in-flight Steward call runs
                store.update_item_state("lv", status="paused_diagnosis", park_reason=None, now=2000.0)
                store.record_run_start(
                    run_id="run-lv-r7",
                    item="lv",
                    worktree_slug="lv",
                    round_number=7,
                    arm_key="architectural_design:astra:xhigh:codex",
                    pid=99998,
                    pgid=99998,
                    stage="design",
                    model="astra",
                    effort="xhigh",
                    pool="codex",
                    now=2010.0,
                )
                store.finish_run_record("run-lv-r7", status="failed", exit_code=1, now=2020.0)
                store.update_item_state("lv", status="paused_diagnosis", park_reason=None, now=2020.0)

                def _concurrent_approve(_inc: object, _p: str) -> str:
                    store.update_item_state("lv", status="queued", park_reason=None, diagnosis_note="Fixed Factory bug; resume.", now=2025.0)
                    return json.dumps({"action": "flag_factory_bug", "diagnosis": "Stale in-flight diagnosis.", "fix_scope": "None"})

                run_steward_sweep(disp, steward_fn=_concurrent_approve, now=2030.0)
                row_after = store.get_item("lv")
                assert row_after is not None
                self.assertEqual(row_after.status, "queued")
            finally:
                store.close()

    def test_promote_to_build_graduates_stalled_design_with_mandatory_test_requirements(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = FactoryConfig(
                state_db_path=root / "factory.sqlite3",
                worktrees_root=root / "wts",
                score_gaps_dir=root / "gaps",
                repo_root=root,
                pools={"codex": PoolConfig("codex")},
            )
            store = FactoryStore(cfg.state_db_path)
            try:
                store.upsert_item("ui-step1", "UI Step 1", pipeline_stage="design", requires_spec=True)
                spec_txt = (
                    "item: ui-step1\n"
                    "allowed_languages: rust, docs\n"
                    "## Outcome\nChecked HTML5 in Score pages.\n"
                    "## Non-goals\n- No JS bundler.\n"
                    "## Sketch\n```score\npage Home() at \"/\" { <h1>Hi</h1> }\n```\n"
                )
                from factory.spec import validate_acceptance_spec

                store.attach_spec(validate_acceptance_spec(spec_txt, approved_by="Doug"), now=100.0)
                wt_des = root / "wts" / "ui-step1" / "docs" / "designs"
                wt_des.mkdir(parents=True)
                (wt_des / "ui-step1.md").write_text("# UI Step 1 Design\n\nSyntax and module owners settled.\n", encoding="utf-8")

                store.record_run_start(
                    run_id="run-ui-r3",
                    item="ui-step1",
                    worktree_slug="ui-step1",
                    round_number=3,
                    arm_key="architectural_design:astra:xhigh:codex",
                    pid=88888,
                    pgid=88888,
                    stage="design",
                    model="astra",
                    effort="xhigh",
                    pool="codex",
                    now=200.0,
                )
                store.finish_run_record("run-ui-r3", status="failed", exit_code=1, now=250.0)
                store.update_item_state("ui-step1", status="paused_diagnosis", consecutive_failures=2, round_count=3, now=250.0)

                disp = Dispatcher(cfg, store)
                actions = run_steward_sweep(
                    disp,
                    steward_fn=lambda _inc, _p: json.dumps(
                        {
                            "action": "promote_to_build",
                            "diagnosis": "Syntax and owners settled; remaining lexer findings belong in cargo test.",
                            "fix_scope": "Test 6px stylesheet pass-through and <pre>pattern guide</pre>.",
                        }
                    ),
                    now=300.0,
                )
                self.assertEqual(len(actions), 1)
                self.assertEqual(actions[0]["action"], "promote_to_build")
                promoted = store.get_item("ui-step1")
                assert promoted is not None
                self.assertEqual(promoted.pipeline_stage, "build")
                self.assertEqual(promoted.status, "queued")
                self.assertEqual(promoted.round_count, 0)
                self.assertIn("UI Step 1 Design", promoted.design_text or "")
                self.assertIn("Mandatory tests: Test 6px", promoted.diagnosis_note or "")
            finally:
                store.close()

    def test_fleet_wall_limit_churn_triggers_after_four_runaway_stops(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = FactoryConfig(
                state_db_path=root / "factory.sqlite3",
                worktrees_root=root / "wts",
                score_gaps_dir=root / "gaps",
                runs_dir=root / "runs",
                repo_root=root,
                pools={"codex": PoolConfig("codex")},
            )
            store = FactoryStore(cfg.state_db_path)
            try:
                now = 10000.0
                for idx in range(4):
                    store.record_steward_action(
                        item=f"item-{idx % 2}",
                        run_id=f"run-{idx}",
                        incident_kind="runaway_lane",
                        action="stop_and_requeue",
                        diagnosis="Hit build wall limit",
                        fix_scope="",
                        steward_model="opus",
                        steward_pool="claude",
                        steward_effort="high",
                        now=now - 600.0 * (idx + 1),
                    )
                incs = detect_steward_incidents(cfg, store, now=now)
                kinds = [i.kind for i in incs]
                self.assertIn("wall_limit_churn", kinds)
                churn = [i for i in incs if i.kind == "wall_limit_churn"][0]
                self.assertEqual(churn.item, "_fleet")
                self.assertIn("4 runaway_lane", churn.summary)
            finally:
                store.close()

    def test_build_runaway_uses_inactivity_not_short_wall_clock(self) -> None:
        import os

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = FactoryConfig(
                state_db_path=root / "factory.sqlite3",
                worktrees_root=root / "wts",
                score_gaps_dir=root / "gaps",
                runs_dir=root / "runs",
                repo_root=root,
                pools={"codex": PoolConfig("codex")},
            )
            store = FactoryStore(cfg.state_db_path)
            try:
                log_p = cfg.effective_runs_dir / "run-active" / "worker.log"
                log_p.parent.mkdir(parents=True, exist_ok=True)
                log_p.write_text("compiling...\n", encoding="utf-8")

                t0 = 10000.0
                store.upsert_item("big-build", "Big build", pipeline_stage="build", requires_spec=False, now=t0)
                store.update_item_state("big-build", status="running", round_count=1, now=t0)
                store.record_run_start(
                    run_id="run-active",
                    item="big-build",
                    worktree_slug="big-build",
                    round_number=1,
                    arm_key="compiler_k3_core:sol:high:codex",
                    pid=55555,
                    pgid=55555,
                    stage="build",
                    model="sol",
                    effort="high",
                    pool="codex",
                    log_path=str(log_p),
                    now=t0,
                )
                # At t0 + 75m, log was updated 2m ago -> NOT runaway (old 60m wall would have killed it!)
                os.utime(log_p, (t0 + 73 * 60.0, t0 + 73 * 60.0))
                self.assertEqual(detect_steward_incidents(cfg, store, now=t0 + 75 * 60.0), [])

                # At t0 + 95m (22m since last activity >= 20m idle limit) -> flagged as stalled!
                incs = detect_steward_incidents(cfg, store, now=t0 + 95 * 60.0)
                self.assertEqual(len(incs), 1)
                self.assertEqual(incs[0].kind, "runaway_lane")
                self.assertIn("stalled", incs[0].summary)

                # Even with fresh activity at t0 + 185m -> flagged at 180m hard ceiling!
                os.utime(log_p, (t0 + 184 * 60.0, t0 + 184 * 60.0))
                incs_hard = detect_steward_incidents(cfg, store, now=t0 + 185 * 60.0)
                self.assertEqual(len(incs_hard), 1)
                self.assertIn("hard ceiling", incs_hard[0].summary)
            finally:
                store.close()

    def test_build_host_unreachable_skips_review_only_runs_and_repeat_secondary_outages(self) -> None:
        from dataclasses import replace

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            offload = root / "offload"
            offload.mkdir(parents=True, exist_ok=True)
            (offload / "hosts.json").write_text(
                json.dumps({"pc": {"root": "/srv/db", "runner": "/bin/r", "port": 22022, "host_key_alias": "host-a"}}),
                encoding="utf-8",
            )
            (offload / "hosts-pc2.json").write_text(
                json.dumps({"pc": {"root": "/srv/db", "runner": "/bin/r", "port": 22023, "host_key_alias": "host-b"}}),
                encoding="utf-8",
            )
            cfg = replace(
                FactoryConfig(
                    state_db_path=root / "factory.sqlite3",
                    worktrees_root=root / "wts",
                    score_gaps_dir=root / "gaps",
                    runs_dir=root / "runs",
                    repo_root=root,
                    pools={"codex": PoolConfig("codex")},
                ),
                cargo_offload_dir=offload,
            )
            store = FactoryStore(cfg.state_db_path)
            try:
                t0 = 10000.0
                def sample(ts: float, pc1_ok: bool, pc2_ok: bool) -> None:
                    store.record_host_samples(
                        [
                            {"host_id": "ssh-22022", "label": "SSH (:22022)", "hostname": "box", "sampled_at": ts, "reachable": pc1_ok, "cpus": 32, "cpu_pct": 10.0, "load_1m": 2.0, "mem_total_gib": 120.0, "mem_used_gib": 20.0, "mem_pct": 16.0, "disk_total_gib": 500.0, "disk_free_gib": 250.0, "disk_pct": 50.0},
                            {"host_id": "ssh-22023", "label": "SSH (:22023)", "hostname": "pc2", "sampled_at": ts, "reachable": pc2_ok, "cpus": 32, "cpu_pct": 0.0, "load_1m": 0.0, "mem_total_gib": 0.0, "mem_used_gib": 0.0, "mem_pct": 0.0, "disk_total_gib": 0.0, "disk_free_gib": 0.0, "disk_pct": 0.0},
                        ],
                        now=ts,
                    )

                store.upsert_item("work-1", "Work", requires_spec=False, now=t0)
                store.record_run_start(
                    run_id="run-1", item="work-1", worktree_slug="work-1", round_number=1,
                    arm_key="single_module_rust:astra:high:codex", pid=11111, pgid=11111,
                    stage="build", model="astra", effort="high", pool="codex", now=t0,
                )
                # Review-only run (head_sha already set) must NOT fire build_host_unreachable
                store._conn.execute("UPDATE runs SET head_sha=? WHERE run_id='run-1'", ("a" * 40,))
                sample(t0, pc1_ok=True, pc2_ok=False)
                self.assertEqual([i.kind for i in detect_steward_incidents(cfg, store, now=t0 + 10)], [])

                # Live executing worker + initial secondary-host drop MUST fire once
                store._conn.execute("UPDATE runs SET head_sha=NULL WHERE run_id='run-1'")
                self.assertEqual([i.kind for i in detect_steward_incidents(cfg, store, now=t0 + 20)], ["build_host_unreachable"])

                # Record that initial Steward handled it at t0 + 30; 2h later same contiguous outage -> suppressed
                store.record_steward_action(
                    item="_fleet", run_id=None, incident_kind="build_host_unreachable",
                    action="flag_factory_bug", diagnosis="pc2 offline", fix_scope="",
                    steward_model="carbon", steward_pool="agy", steward_effort="high", now=t0 + 30,
                )
                sample(t0 + 7200, pc1_ok=True, pc2_ok=False)
                self.assertEqual(
                    [i.kind for i in detect_steward_incidents(cfg, store, now=t0 + 7210) if i.kind == "build_host_unreachable"],
                    [],
                )

                # If primary ALSO drops (zero reachable SSH hosts), MUST fire immediately!
                sample(t0 + 7300, pc1_ok=False, pc2_ok=False)
                self.assertEqual(
                    [i.kind for i in detect_steward_incidents(cfg, store, now=t0 + 7310) if i.kind == "build_host_unreachable"],
                    ["build_host_unreachable"],
                )

                # If pc2 recovers then drops again later (new outage epoch), MUST fire again!
                sample(t0 + 7400, pc1_ok=True, pc2_ok=True)
                sample(t0 + 7500, pc1_ok=True, pc2_ok=False)
                self.assertEqual(
                    [i.kind for i in detect_steward_incidents(cfg, store, now=t0 + 7510) if i.kind == "build_host_unreachable"],
                    ["build_host_unreachable"],
                )
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()

class StewardGapRoutingTests(unittest.TestCase):
    def test_compiler_park_uses_gap_verification_not_owner_inbox(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = FactoryConfig.default_for_root(Path(tmp))
            store = FactoryStore(cfg.state_db_path)
            try:
                store.upsert_item('lower', 'Lower and seal', on_milestone=True, requires_spec=False)
                store.update_item_state('lower', status='paused_diagnosis', round_count=6, consecutive_failures=2)
                store.upsert_item('execute', 'Execute later', requires_spec=False)
                store.set_item_edges('execute', depends_on=['lower'])
                before = store.get_item('lower')
                actions = run_steward_sweep(Dispatcher(cfg, store), now=5000,
                    steward_fn=lambda inc, prompt: json.dumps(dict(action='park',
                        diagnosis='Suspected compiled emission gap; execution belongs to successor.',
                        park_reason='Compiler emission unavailable', evidence='Owner refuses IntentRequest; verify whether lowering acceptance needs emission.')))
                self.assertEqual(actions[0]['action'], 'park')
                after = store.get_item('lower')
                self.assertEqual(after.status, 'parked_score_gap')
                self.assertEqual(after.round_count, before.round_count)
                self.assertEqual(after.spec_sha256, before.spec_sha256)
                self.assertEqual(after.depends_on, before.depends_on)
                gap = store.latest_score_gap('lower')
                self.assertIsNone(store.get_item(gap['compiler_item']).spec_approved_by)
                self.assertIsNone(store.score_gap_resolution(gap['id']))
                self.assertFalse(store.list_open_needs_you())
                incidents = detect_steward_incidents(cfg, store, now=5001)
                self.assertTrue(any(i.item == 'lower' and i.kind == 'score_gap' for i in incidents))
                with self.assertRaises(ValueError):
                    store.park_steward_gap(before, construct='duplicate', evidence='x', diagnosis='x')
                with self.assertRaises(ValueError):
                    store.park_steward_gap(after, construct='duplicate', evidence='x', diagnosis='x')
                self.assertEqual(store.latest_score_gap('lower')['id'], gap['id'])
            finally:
                store.close()

    def test_gap_transition_rolls_back_receipt_and_placeholder(self):
        import sqlite3
        with tempfile.TemporaryDirectory() as tmp:
            store = FactoryStore(Path(tmp) / 'factory.sqlite3')
            try:
                store.upsert_item('lower', 'Lower', requires_spec=False)
                store.update_item_state('lower', status='paused_diagnosis')
                before = store.get_item('lower')
                store._conn.execute("CREATE TRIGGER fail_gap_transition BEFORE UPDATE ON work_items WHEN NEW.status='parked_score_gap' BEGIN SELECT RAISE(ABORT, 'injected'); END")
                with self.assertRaises(sqlite3.IntegrityError):
                    store.park_steward_gap(before, construct='claim', evidence='x', diagnosis='x')
                self.assertEqual(store.get_item('lower'), before)
                self.assertIsNone(store.latest_score_gap('lower'))
                self.assertEqual(len(store.list_items()), 1)
            finally:
                store.close()

    def test_gap_transition_refuses_live_worker_on_paused_item(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = FactoryStore(Path(tmp) / 'factory.sqlite3')
            try:
                store.upsert_item('lower', 'Lower', requires_spec=False)
                store.update_item_state('lower', status='paused_diagnosis')
                store.record_run_start(run_id='live', item='lower', worktree_slug='lower',
                    round_number=1, arm_key='test', pid=123, pgid=123)
                store.update_item_state('lower', status='paused_diagnosis')
                before = store.get_item('lower')
                with self.assertRaisesRegex(ValueError, 'active worker'):
                    store.park_steward_gap(before, construct='claim', evidence='x', diagnosis='x')
                self.assertEqual(store.get_item('lower'), before)
                self.assertIsNone(store.latest_score_gap('lower'))
                self.assertEqual(len(store.list_items()), 1)
            finally:
                store.close()

    def test_investigation_visible_during_call_cleared_on_error_and_stale_pid(self):
        from factory.idle_health import active_investigation
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as tmp:
            cfg = FactoryConfig.default_for_root(Path(tmp))
            store = FactoryStore(cfg.state_db_path)
            try:
                store.upsert_item('lower', 'Lower and seal', on_milestone=True, requires_spec=False)
                store.update_item_state('lower', status='paused_diagnosis', consecutive_failures=2)
                seen = []
                def investigate(inc, prompt):
                    seen.append(active_investigation(store))
                    with patch('factory.idle_health.read_proc_start_ticks', return_value=None):
                        self.assertIsNone(active_investigation(store))
                    raise RuntimeError('test failure')
                run_steward_sweep(Dispatcher(cfg, store), steward_fn=investigate)
                self.assertEqual(seen[0]['item'], 'lower')
                self.assertIsNone(active_investigation(store))
                from factory.duty_officer import run_duty_audit
                run_duty_audit(Dispatcher(cfg, store), force=True, audit_fn=investigate)
                self.assertEqual(seen[1]['item'], '_fleet')
                self.assertIsNone(active_investigation(store))
            finally:
                store.close()
