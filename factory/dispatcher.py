"""Deterministic Software Factory dispatcher, `setsid` session lifecycle, and batch lander (#6, #11).

All routine slot selection, spec verification, real git worktree + worker CLI launch,
`12 -> 8 -> 6` back-off, `SCORE_GAP` parking, cold adversarial diff review, and serial
batch landing run deterministically here with SQLite as sole source of truth.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import signal
import subprocess
import time
from typing import Any, Callable
import uuid

from .bandit import BanditRouter, PoolQuotaSnapshot, RoutingChoice
from .config import FactoryConfig
from .exceptions import (
    EscalateAction,
    ExceptionContext,
    ExceptionHandler,
    ParkAction,
    RerunAction,
    parse_exception_decision,
    should_invoke_exception_agent,
)
from .metrics import (
    BudgetAllocation,
    MetricsLedger,
    QuantifiedTelemetry,
    RunMetricRecord,
    compute_quantified_telemetry,
    touches_process_surface,
)
from .hosts import ensure_fresh_host_samples
from .quota import collect_live_quotas
from .spec import render_role_packet, validate_acceptance_spec
from .state import FactoryStore, WorkItemRow, read_proc_start_ticks
from .worker import (
    build_configured_worker_command,
    build_real_merge_and_gate_fn,
    poll_and_advance_runs,
    prepare_git_worktree,
    resolve_base_sha,
    write_worker_brief,
)


def _default_is_pgid_alive(pgid: int) -> bool:
    if pgid <= 0:
        return False
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def launch_in_session(
    cmd: list[str],
    *,
    cwd: Path,
    env: dict[str, str] | None = None,
    log_path: Path,
) -> subprocess.Popen[bytes]:
    """Launch a worker in its own `setsid` process group so stops target exact PGID only."""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_fh = log_path.open("ab")
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=str(cwd),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=log_fh,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    finally:
        log_fh.close()
    return proc


@dataclass(frozen=True)
class DispatchedRun:
    run_id: str
    item: str
    worktree_slug: str
    round_number: int
    routing: RoutingChoice
    worker_packet: str
    pid: int
    pgid: int


@dataclass(frozen=True)
class BatchLandOutcome:
    landed: bool
    items: tuple[str, ...]
    candidate_sha: str | None
    gate_exit_code: int
    reason: str


@dataclass(frozen=True)
class TickSummary:
    reaped: tuple[dict[str, Any], ...]
    land_outcome: BatchLandOutcome | None
    dispatched: tuple[str, ...]
    active_runs: int
    steward_actions: tuple[dict[str, Any], ...] = ()


class Dispatcher:
    """Single-home deterministic coordinator replacement."""

    def __init__(
        self,
        config: FactoryConfig,
        store: FactoryStore,
        router: BanditRouter | None = None,
        metrics: MetricsLedger | None = None,
        *,
        is_pgid_alive: Callable[[int], bool] = _default_is_pgid_alive,
        killpg_fn: Callable[[int, int], None] = os.killpg,
        read_proc_ticks: Callable[[int], int | None] = read_proc_start_ticks,
        exception_handler: ExceptionHandler | None = None,
    ) -> None:
        self.config = config
        self.store = store
        self._custom_router = router is not None
        self.router = router or BanditRouter(config.arms, explore_rate=config.explore_rate)
        if not self._custom_router:
            live_stats = self.store.query_live_arm_stats()
            if live_stats:
                self.router.hydrate_from_live_rows(live_stats)
            else:
                for saved_arm, saved_stats in self.store.load_bandit_posteriors():
                    self.router.load_posterior(saved_arm, **saved_stats)
        self.metrics = metrics or MetricsLedger(
            first_pass_min=config.first_pass_budget_min,
            median_gate_wait_max_min=config.median_gate_wait_budget_max_min,
        )
        self._is_pgid_alive = is_pgid_alive
        self._killpg = killpg_fn
        self._read_proc_ticks = read_proc_ticks
        self._exception_handler = exception_handler

    # --- Hold & Back-off Controls ---

    def set_global_hold(self, held: bool) -> None:
        self.store.set_flag("global_hold", "1" if held else "0")

    def is_global_hold(self) -> bool:
        return self.store.get_flag("global_hold", "0") == "1"

    def set_master_deferred_failed(self, failed: bool, *, sync_marker_file: bool = True) -> None:
        was_failed = not self.is_master_green()
        self.store.set_flag("master_deferred_failed", "1" if failed else "0")
        if sync_marker_file and self.config.deferred_failed_file is not None:
            marker = self.config.deferred_failed_file
            if failed:
                if not marker.is_file() or marker.stat().st_size == 0:
                    marker.parent.mkdir(parents=True, exist_ok=True)
                    marker.write_text("deferred post-push check failed\n", encoding="utf-8")
            else:
                marker.unlink(missing_ok=True)
        if failed and not was_failed:
            self.store.add_inbox_event(
                category="budget_trip",
                item="master",
                summary="Deferred post-push check failed on master; feature landings paused",
                detail="Tier-1 master repair remains open; feature landings wait until green.",
                push_notify=True,
            )
        elif not failed and was_failed:
            self.store.resolve_budget_trips("master", "master_green")

    def is_master_green(self) -> bool:
        return self.store.get_flag("master_deferred_failed", "0") != "1"

    def current_lane_cap(self, *, host_overloaded: bool = False, elevated_failures: bool = False) -> int:
        """Apply the 12 -> 8 -> 6 back-off ladder deterministically."""
        ladder = self.config.backoff_ladder
        idx = 0
        if host_overloaded and elevated_failures:
            idx = min(2, len(ladder) - 1)
        elif host_overloaded or elevated_failures:
            idx = min(1, len(ladder) - 1)
        cap = ladder[idx]
        self.store.set_flag("active_lane_cap", str(cap))
        return cap

    def current_budget(self, *, host_overloaded: bool = False) -> BudgetAllocation:
        records = self.store.list_metrics()
        snap = self.metrics.summarize(records, master_green=self.is_master_green())
        elevated_failures = snap.gradable_count >= 3 and snap.first_pass_rate < self.config.first_pass_budget_min
        cap = self.current_lane_cap(
            host_overloaded=host_overloaded,
            elevated_failures=elevated_failures,
        )
        return self.metrics.allocate_slots(cap, snap)

    def telemetry_report(self, *, now: float | None = None) -> QuantifiedTelemetry:
        if not self._custom_router:
            live_stats = self.store.query_live_arm_stats()
            if live_stats:
                self.router.hydrate_from_live_rows(live_stats)
        snap = self.metrics.summarize(
            self.store.list_metrics(),
            master_green=self.is_master_green(),
        )
        mobile = self.store.export_mobile_snapshot(now=now)
        return compute_quantified_telemetry(
            snapshot=snap,
            milestone_items=mobile["left_to_milestone"],
            reviews=self.store.list_reviews(limit=500),
            phase_spans=self.store.list_phase_spans(limit=1000),
            posteriors=list(self.router.posteriors.values()),
            class_calibration=self.store.query_class_diff_calibration(),
        )

    # --- Eligible Selection & Dispatch ---

    def select_dispatchable_items(
        self,
        *,
        quotas: dict[str, PoolQuotaSnapshot],
        host_overloaded: bool = False,
    ) -> list[WorkItemRow]:
        if self.is_global_hold():
            return []

        budget = self.current_budget(host_overloaded=host_overloaded)
        active = len(self.store.list_active_runs())
        available_slots = max(0, budget.total_slots - active)
        if available_slots == 0:
            return []

        all_by_id = {it.item: it for it in self.store.list_items()}
        queued = [it for it in all_by_id.values() if it.status == "queued"]
        selected: list[WorkItemRow] = []
        repair_used = 0
        product_used = 0

        for row in queued:
            if len(selected) >= available_slots:
                break
            if row.depends_on:
                if any(all_by_id.get(dep) is None or all_by_id[dep].status != "landed" for dep in row.depends_on):
                    continue
                # Automatically inherit approved design_text from landed design predecessor if unset
                if not row.design_text:
                    for dep in row.depends_on:
                        pred = all_by_id.get(dep)
                        if pred and pred.design_text:
                            self.store.attach_design(
                                row.item,
                                pred.design_text,
                                approved_by=pred.design_approved_by or "factory-dag",
                                reset_for_build=False,
                            )
                            row = self.store.get_item(row.item) or row
                            break
            if not row.on_milestone and row.round_count >= row.max_rounds:
                continue
            if (
                row.consecutive_failures >= self.config.diagnosis_pause_failures
                and not row.diagnosis_note
            ):
                continue
            if row.pipeline_stage != "design" and row.requires_spec and not row.spec_approved_by:
                continue
            if not self.router.has_available_arm(row.task_class, quotas):
                continue

            is_repair = row.tier == 1
            if not self.is_master_green() and not is_repair:
                continue
            if is_repair and repair_used < budget.factory_repair_slots:
                selected.append(row)
                repair_used += 1
            elif product_used < budget.product_slots:
                selected.append(row)
                product_used += 1
            elif is_repair and (repair_used + product_used) < available_slots:
                selected.append(row)
                repair_used += 1

        return selected

    def dispatch_one(
        self,
        item_id: str,
        *,
        base_sha: str,
        quotas: dict[str, PoolQuotaSnapshot],
        launcher: Callable[[list[str], Path, str], tuple[int, int]] | None = None,
        cmd_builder: Callable[[WorkItemRow, RoutingChoice, Path], list[str]] | None = None,
        now: float | None = None,
    ) -> DispatchedRun:
        if self.is_global_hold():
            raise RuntimeError("dispatcher is under global hold")
        row = self.store.get_item(item_id)
        if row is None:
            raise KeyError(f"unknown item {item_id!r}")
        if row.status != "queued":
            raise ValueError(f"item {item_id!r} is {row.status!r}, expected 'queued'")
        if not row.on_milestone and row.round_count >= row.max_rounds:
            raise ValueError(f"item {item_id!r} reached max_rounds ({row.max_rounds})")
        if (
            row.consecutive_failures >= self.config.diagnosis_pause_failures
            and not row.diagnosis_note
        ):
            raise ValueError(f"item {item_id!r} is paused awaiting whole-path diagnosis")

        next_round = row.round_count + 1
        slug = item_id.lower().replace(".", "-")
        worktree_path = self.config.worktrees_root / slug
        if row.pipeline_stage == "design":
            worker_packet = (
                f"role: architect_design\n"
                f"item: {row.item}\n"
                f"title: {row.title}\n"
                f"base: {base_sha}\n"
                f"worktree: {worktree_path}\n"
            )
            if row.spec_text:
                worker_packet += f"\n{row.spec_text}"
        elif row.requires_spec:
            if not row.spec_text or not row.spec_approved_by:
                raise ValueError(f"item {item_id!r} requires an Approved Acceptance Spec before dispatch")
            spec = validate_acceptance_spec(
                row.spec_text,
                approved_by=row.spec_approved_by,
                design_text=row.design_text,
            )
            worker_packet = render_role_packet(
                "implementor",
                spec,
                base_sha=base_sha,
                worktree=str(worktree_path),
                design_text=row.design_text,
                design_sha256=row.design_sha256,
            )
        else:
            worker_packet = f"role: implementor\nitem: {row.item}\nbase: {base_sha}\nworktree: {worktree_path}\n"
            if row.design_text:
                worker_packet += (
                    "--- BEGIN APPROVED DESIGN ---\n"
                    f"{row.design_text.strip()}\n"
                    "--- END APPROVED DESIGN ---\n"
                )

        routing = self.router.select_arm(row.task_class, quotas, round_number=next_round)
        run_id = f"run-{slug}-r{next_round}-{uuid.uuid4().hex[:8]}"
        log_path = self.config.effective_runs_dir / run_id / "worker.log"
        wt_setup_span: tuple[float, float] | None = None

        if launcher is not None:
            cmd = cmd_builder(row, routing, worktree_path) if cmd_builder else ["worker-launcher"]
            pid, pgid = launcher(cmd, worktree_path, worker_packet)
            proc_start_ticks = self._read_proc_ticks(pid)
        elif cmd_builder is not None:
            worktree_path.mkdir(parents=True, exist_ok=True)
            cmd = cmd_builder(row, routing, worktree_path)
            proc = launch_in_session(cmd, cwd=worktree_path, log_path=log_path)
            pid = proc.pid
            pgid = pid
            proc_start_ticks = self._read_proc_ticks(pid)
        else:
            # Real factory execution path: NEVER fall back to /bin/true!
            if routing.arm.pool not in self.config.worker_commands:
                raise RuntimeError(
                    f"no worker_commands[{routing.arm.pool!r}] configured; refusing unconfigured dispatch"
                )
            t_wt0 = time.time()
            branch_name = f"factory/{slug}"
            preserve_commits = next_round >= 2 and row.last_failure_sig not in {
                "review_reject:language_violation",
                "review_reject:workaround",
            }
            prepare_git_worktree(
                repo_root=self.config.repo_root,
                worktree_path=worktree_path,
                branch_name=branch_name,
                base_sha=base_sha,
                fetch_origin=self.config.fetch_origin_on_worktree_setup,
                preserve_ahead_commits=preserve_commits,
            )
            t_wt1 = time.time()
            wt_setup_span = (t_wt0, t_wt1)
            brief_path = write_worker_brief(
                config=self.config,
                run_id=run_id,
                row=row,
                worker_packet=worker_packet,
                worktree_path=worktree_path,
                branch_name=branch_name,
                prior_review=self.store.latest_review_for_item(item_id),
                settled_out_of_bounds=self.store.settled_out_of_bounds_topics(
                    item_id,
                    spec_sha256=row.spec_sha256,
                ),
            )
            cmd = build_configured_worker_command(
                config=self.config,
                run_id=run_id,
                row=row,
                routing=routing,
                worktree_path=worktree_path,
                brief_path=brief_path,
            )
            proc = launch_in_session(cmd, cwd=worktree_path, log_path=log_path)
            pid = proc.pid
            pgid = pid
            proc_start_ticks = self._read_proc_ticks(pid)

        if pgid <= 1 or pgid == os.getpgrp():
            raise RuntimeError(f"refusing unsafe session pgid {pgid} (caller pgid={os.getpgrp()})")

        if not self.store.acquire_worktree_lock(
            slug,
            item=item_id,
            run_id=run_id,
            pid=pid,
            pgid=pgid,
            proc_start_ticks=proc_start_ticks,
            is_pgid_alive=self._is_pgid_alive,
            read_proc_ticks=self._read_proc_ticks,
            now=now,
        ):
            if pgid > 1 and pgid != os.getpgrp():
                try:
                    self._killpg(pgid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
            raise RuntimeError(f"worktree {slug!r} is locked by an active session")

        if wt_setup_span is not None:
            self.store.record_phase_span(
                run_id=run_id,
                item=item_id,
                phase="worktree_setup",
                started_at=wt_setup_span[0],
                ended_at=wt_setup_span[1],
                detail=base_sha[:12],
            )

        snap_q = quotas.get(routing.arm.pool)
        self.store.record_run_start(
            run_id=run_id,
            item=item_id,
            worktree_slug=slug,
            round_number=next_round,
            stage=row.pipeline_stage,
            task_class=routing.arm.task_class,
            arm_key=routing.arm.arm_key,
            pid=pid,
            pgid=pgid,
            proc_start_ticks=proc_start_ticks,
            model=routing.arm.model,
            effort=routing.arm.effort,
            pool=routing.arm.pool,
            base_sha=base_sha,
            log_path=str(log_path),
            quota_before_pct=snap_q.remaining_pct if snap_q is not None else None,
            now=now,
        )
        return DispatchedRun(
            run_id=run_id,
            item=item_id,
            worktree_slug=slug,
            round_number=next_round,
            routing=routing,
            worker_packet=worker_packet,
            pid=pid,
            pgid=pgid,
        )

    def tick(
        self,
        *,
        quotas: dict[str, PoolQuotaSnapshot] | None = None,
        base_sha: str | None = None,
        host_overloaded: bool = False,
        reviewer_fn: Callable[[str, WorkItemRow, str], str] | None = None,
        merge_and_gate_fn: Callable[[list[WorkItemRow]], tuple[int, str | None, list[str], int, int]] | None = None,
        now: float | None = None,
    ) -> TickSummary:
        """Execute one deterministic factory cycle: deferred sync -> live quotas -> reap/review -> batch land -> dispatch."""
        if self.config.deferred_failed_file is not None:
            failed_marker = self.config.deferred_failed_file
            is_red = failed_marker.is_file() and failed_marker.stat().st_size > 0
            self.set_master_deferred_failed(is_red, sync_marker_file=False)

        effective_quotas = quotas or collect_live_quotas(self.config, self.store, now=now)
        if quotas is None and self.config.worker_commands:
            ensure_fresh_host_samples(self.config, self.store, min_interval_sec=60.0, now=now)
        reaped = poll_and_advance_runs(
            self,
            quotas=effective_quotas,
            reviewer_fn=reviewer_fn,
            now=now,
        )

        land_outcome: BatchLandOutcome | None = None
        if [r for r in self.store.list_items(status="ready_to_land") if not r.hold_landing]:
            gate_fn = merge_and_gate_fn or build_real_merge_and_gate_fn(self.config, self.store)
            land_outcome = self.land_ready_batch(merge_and_gate_fn=gate_fn, now=now)

        from .steward import run_steward_sweep

        steward_outcomes = run_steward_sweep(
            self,
            quotas=effective_quotas,
            now=now,
        )

        eligible = self.select_dispatchable_items(
            quotas=effective_quotas,
            host_overloaded=host_overloaded,
        )
        dispatched_ids: list[str] = []
        if eligible:
            resolved_base = base_sha or resolve_base_sha(
                self.config.repo_root,
                fetch_origin=self.config.fetch_origin_on_worktree_setup,
            )
            for row in eligible:
                run = self.dispatch_one(
                    row.item,
                    base_sha=resolved_base,
                    quotas=effective_quotas,
                    now=now,
                )
                dispatched_ids.append(run.run_id)

        return TickSummary(
            reaped=tuple(reaped),
            land_outcome=land_outcome,
            dispatched=tuple(dispatched_ids),
            active_runs=len(self.store.list_active_runs()),
            steward_actions=tuple(steward_outcomes),
        )

    # --- Session-ID Only Stop (`never-script-kill-lists.md`) ---

    def stop_run_by_session_id(self, run_id: str, *, sig: int = signal.SIGTERM, now: float | None = None) -> bool:
        """Stop a running lane strictly by its recorded `setsid` PGID — never by pkill/pgrep."""
        run = self.store.get_run(run_id)
        if run is None or run["status"] != "running":
            return False
        pid = int(run["pid"])
        pgid = int(run["pgid"])
        if pgid <= 1 or pgid == os.getpgrp():
            raise ValueError(f"refusing unsafe pgid {pgid} (caller pgid={os.getpgrp()}) for {run_id}")
        rec_ticks = run.get("proc_start_ticks")
        recycled = False
        if rec_ticks is not None:
            cur_ticks = self._read_proc_ticks(pid)
            if cur_ticks != int(rec_ticks):
                recycled = True
        if not recycled:
            try:
                self._killpg(pgid, sig)
            except ProcessLookupError:
                pass
        self.store.finish_run_record(run_id, status="stopped", exit_code=-int(sig), now=now)
        self.store.release_worktree_lock(str(run["worktree_slug"]), run_id=run_id)
        row = self.store.get_item(str(run["item"]))
        restored_round = max(0, row.round_count - 1) if row is not None else None
        self.store.update_item_state(
            str(run["item"]),
            status="queued",
            round_count=restored_round,
            now=now,
        )
        return True

    # --- Completion, SCORE_GAP, Plumbing-Not-A-Round & Exception Handling ---

    def complete_run(
        self,
        run_id: str,
        *,
        exit_code: int,
        branch_ref: str | None = None,
        head_sha: str | None = None,
        plumbing_only_refusal: bool = False,
        failure_signature: str = "",
        score_gap_receipt_path: Path | None = None,
        quota_delta_pct: float = 1.0,
        wall_minutes: float = 5.0,
        input_tokens: int = 0,
        cached_tokens: int = 0,
        output_tokens: int = 0,
        est_cost_usd: float = 0.0,
        score_loc_delta: int = 0,
        rust_loc_delta: int = 0,
        changed_files_count: int | None = None,
        changed_crates_count: int | None = None,
        completed_design_text: str | None = None,
        design_approved_by: str | None = None,
        now: float | None = None,
    ) -> str:
        ts = time.time() if now is None else now
        self.store.set_flag("last_tick_at", str(ts), now=ts)
        run = self.store.get_run(run_id)
        if run is None:
            raise KeyError(f"unknown run_id {run_id!r}")
        item_id = str(run["item"])
        slug = str(run["worktree_slug"])
        arm_key = str(run["arm_key"])
        row = self.store.get_item(item_id)
        if row is None:
            raise KeyError(f"unknown item {item_id!r}")

        self.store.release_worktree_lock(slug, run_id=run_id)

        # Case 1: Zero-penalty SCORE_GAP exit (exit 42)
        if exit_code == 42:
            self.store.finish_run_record(
                run_id,
                status="score_gap",
                exit_code=42,
                head_sha=head_sha,
                quota_delta_pct=quota_delta_pct,
                failure_class="score_gap",
                input_tokens=input_tokens,
                cached_tokens=cached_tokens,
                output_tokens=output_tokens,
                est_cost_usd=est_cost_usd,
                now=ts,
            )
            construct, why, repro, receipt_sha = self._load_score_gap_receipt(
                item_id, score_gap_receipt_path, head_sha or "unknown"
            )
            compiler_item = f"GAP-{item_id}"
            self.store.record_score_gap(
                app_item=item_id,
                compiler_item=compiler_item,
                construct=construct,
                why=why,
                repro=repro,
                head_sha=receipt_sha,
                now=ts,
            )
            restored_round = max(0, row.round_count - 1)
            self.store.update_item_state(
                item_id,
                status="parked_score_gap",
                round_count=restored_round,
                park_reason=f"SCORE_GAP ({compiler_item}): {construct}",
                now=ts,
            )
            post = self.router.record_outcome(
                arm_key,
                clean_land=False,
                zero_penalty=True,
                quota_delta_pct=quota_delta_pct,
                wall_minutes=wall_minutes,
                cost_usd=est_cost_usd if est_cost_usd > 0 else None,
            )
            self.store.save_bandit_posterior(post, now=ts)
            self.store.record_metric(
                RunMetricRecord(
                    run_id=run_id,
                    item=item_id,
                    outcome="score_gap",
                    first_pass=False,
                    spec_to_land_min=None,
                    gate_wait_min=None,
                    score_loc_delta=score_loc_delta,
                    rust_loc_delta=rust_loc_delta,
                    is_score_gap=True,
                ),
                now=ts,
            )
            return "parked_score_gap"

        # Case 2: Plumbing-only refusal when behavioral tests passed (`plumbing-not-a-round.md`)
        if exit_code != 0 and plumbing_only_refusal and branch_ref and head_sha:
            self.store.finish_run_record(
                run_id,
                status="plumbing_ready",
                exit_code=0,
                head_sha=head_sha,
                quota_delta_pct=quota_delta_pct,
                input_tokens=input_tokens,
                cached_tokens=cached_tokens,
                output_tokens=output_tokens,
                est_cost_usd=est_cost_usd,
                now=ts,
            )
            restored_round = max(1, row.round_count - 1)
            self.store.update_item_state(
                item_id,
                status="ready_to_land",
                round_count=restored_round,
                consecutive_failures=0,
                diagnosis_note=None,
                branch_ref=branch_ref,
                head_sha=head_sha,
                now=ts,
            )
            return "ready_to_land"

        # Case 3: Clean pass -> advance design->build OR mark build ready_to_land
        if exit_code == 0:
            run_stage = str(run.get("stage") or row.pipeline_stage or "build")
            if run_stage == "design":
                design_doc = (completed_design_text or row.design_text or f"# Design for {item_id}").strip()
                self.store.finish_run_record(
                    run_id,
                    status="succeeded",
                    exit_code=0,
                    head_sha=head_sha,
                    quota_delta_pct=quota_delta_pct,
                    input_tokens=input_tokens,
                    cached_tokens=cached_tokens,
                    output_tokens=output_tokens,
                    est_cost_usd=est_cost_usd,
                    now=ts,
                )
                is_docs_only_deliverable = tuple(row.allowed_languages) == ("docs",) and bool(branch_ref and head_sha)
                self.store.attach_design(
                    item_id,
                    design_doc,
                    approved_by=design_approved_by or "factory-design-review",
                    reset_for_build=True,
                    now=ts,
                )
                post = self.router.record_outcome(
                    arm_key,
                    clean_land=(row.round_count == 1),
                    zero_penalty=False,
                    quota_delta_pct=quota_delta_pct,
                    wall_minutes=wall_minutes,
                    cost_usd=est_cost_usd if est_cost_usd > 0 else None,
                )
                self.store.save_bandit_posterior(post, now=ts)
                if is_docs_only_deliverable:
                    self.store.update_item_state(
                        item_id,
                        status="ready_to_land",
                        round_count=row.round_count,
                        consecutive_failures=0,
                        diagnosis_note=None,
                        branch_ref=branch_ref,
                        head_sha=head_sha,
                        now=ts,
                    )
                    return "ready_to_land"
                return "queued"

            if not branch_ref or not head_sha:
                raise ValueError("successful run completion requires branch_ref and head_sha")
            self.store.finish_run_record(
                run_id,
                status="succeeded",
                exit_code=0,
                head_sha=head_sha,
                quota_delta_pct=quota_delta_pct,
                changed_files_count=changed_files_count,
                changed_crates_count=changed_crates_count,
                input_tokens=input_tokens,
                cached_tokens=cached_tokens,
                output_tokens=output_tokens,
                est_cost_usd=est_cost_usd,
                now=ts,
            )
            self.store.update_item_state(
                item_id,
                status="ready_to_land",
                consecutive_failures=0,
                diagnosis_note=None,
                branch_ref=branch_ref,
                head_sha=head_sha,
                now=ts,
            )
            post = self.router.record_outcome(
                arm_key,
                clean_land=(row.round_count == 1),
                zero_penalty=False,
                quota_delta_pct=quota_delta_pct,
                wall_minutes=wall_minutes,
                cost_usd=est_cost_usd if est_cost_usd > 0 else None,
            )
            self.store.save_bandit_posterior(post, now=ts)
            return "ready_to_land"

        # Case 4: Failure -> update counts, check cluster/2nd-failure/round-cap
        sig = failure_signature.strip() or f"exit:{exit_code}"
        self.store.finish_run_record(
            run_id,
            status="failed",
            exit_code=exit_code,
            head_sha=head_sha,
            quota_delta_pct=quota_delta_pct,
            changed_files_count=changed_files_count,
            changed_crates_count=changed_crates_count,
            failure_class=sig,
            input_tokens=input_tokens,
            cached_tokens=cached_tokens,
            output_tokens=output_tokens,
            est_cost_usd=est_cost_usd,
            now=ts,
        )
        host_signal_abort = exit_code in (137, -15)
        post = self.router.record_outcome(
            arm_key,
            clean_land=False,
            zero_penalty=host_signal_abort,
            quota_delta_pct=quota_delta_pct,
            wall_minutes=wall_minutes,
            cost_usd=est_cost_usd if est_cost_usd > 0 else None,
        )
        self.store.save_bandit_posterior(post, now=ts)
        new_failures = row.consecutive_failures + 1
        clustered = [
            other.item
            for other in self.store.list_items()
            if other.item != item_id and other.last_failure_sig == sig
        ]
        cluster_size = 1 + len(clustered)

        if not row.on_milestone and row.round_count >= row.max_rounds:
            self.store.update_item_state(
                item_id,
                status="parked",
                consecutive_failures=new_failures,
                last_failure_sig=sig,
                park_reason=f"reached {row.max_rounds}-round cap ({sig})",
                now=ts,
            )
            self.store.record_metric(
                RunMetricRecord(
                    run_id=run_id,
                    item=item_id,
                    outcome="failed",
                    first_pass=False,
                    spec_to_land_min=None,
                    gate_wait_min=None,
                    score_loc_delta=score_loc_delta,
                    rust_loc_delta=rust_loc_delta,
                    is_score_gap=False,
                ),
                now=ts,
            )
            return "parked"

        trigger = should_invoke_exception_agent(
            exit_code=exit_code,
            consecutive_failures=new_failures,
            diagnosis_threshold=self.config.diagnosis_pause_failures,
            cluster_size=cluster_size,
        )
        if trigger is None:
            self.store.update_item_state(
                item_id,
                status="queued",
                consecutive_failures=new_failures,
                last_failure_sig=sig,
                now=ts,
            )
            return "queued"

        if self._exception_handler is None:
            self.store.update_item_state(
                item_id,
                status="paused_diagnosis",
                consecutive_failures=new_failures,
                last_failure_sig=sig,
                diagnosis_note=None,
                now=ts,
            )
            return "paused_diagnosis"

        ctx = ExceptionContext(
            trigger=trigger,
            item=item_id,
            round_number=row.round_count,
            consecutive_failures=new_failures,
            max_rounds=row.max_rounds,
            failure_signature=sig,
            summary=f"{item_id} failed round {row.round_count} ({sig})",
            clustered_items=tuple([item_id, *clustered]),
        )
        decision = parse_exception_decision(self._exception_handler(ctx), ctx)
        if isinstance(decision, RerunAction):
            self.store.update_item_state(
                item_id,
                status="queued",
                consecutive_failures=new_failures,
                last_failure_sig=sig,
                diagnosis_note=f"{decision.diagnosis} | fix: {decision.fix_scope}",
                now=ts,
            )
            return "queued"
        if isinstance(decision, ParkAction):
            if decision.queue_compiler_item:
                self.store.enqueue_compiler_item_if_absent(
                    decision.queue_compiler_item,
                    f"Compiler prerequisite for {item_id}: {decision.reason}",
                    now=ts,
                )
            self.store.update_item_state(
                item_id,
                status="parked",
                consecutive_failures=new_failures,
                last_failure_sig=sig,
                park_reason=decision.reason,
                now=ts,
            )
            self.store.record_metric(
                RunMetricRecord(
                    run_id=run_id,
                    item=item_id,
                    outcome="failed",
                    first_pass=False,
                    spec_to_land_min=None,
                    gate_wait_min=None,
                    score_loc_delta=score_loc_delta,
                    rust_loc_delta=rust_loc_delta,
                    is_score_gap=False,
                ),
                now=ts,
            )
            return "parked"
        if isinstance(decision, EscalateAction):
            self.store.update_item_state(
                item_id,
                status="paused_escalated",
                consecutive_failures=new_failures,
                last_failure_sig=sig,
                park_reason=decision.question_for_doug,
                now=ts,
            )
            self.store.add_inbox_event(
                category="needs_you",
                item=item_id,
                summary=decision.question_for_doug,
                detail=f"Recommendation: {decision.recommendation}",
                push_notify=True,
                now=ts,
            )
            self.store.record_metric(
                RunMetricRecord(
                    run_id=run_id,
                    item=item_id,
                    outcome="failed",
                    first_pass=False,
                    spec_to_land_min=None,
                    gate_wait_min=None,
                    score_loc_delta=score_loc_delta,
                    rust_loc_delta=rust_loc_delta,
                    is_score_gap=False,
                ),
                now=ts,
            )
            return "paused_escalated"
        raise AssertionError("unreachable decision type")

    def _load_score_gap_receipt(
        self,
        item_id: str,
        explicit_path: Path | None,
        fallback_sha: str,
    ) -> tuple[str, str, str, str]:
        path = explicit_path or (self.config.score_gaps_dir / f"{item_id}.json")
        if path.is_file():
            data = json.loads(path.read_text(encoding="utf-8"))
            return (
                str(data.get("construct", "unspecified construct")),
                str(data.get("why", "unspecified reason")),
                str(data.get("repro", "")),
                str(data.get("head_sha", fallback_sha)),
            )
        return ("unspecified construct", "receipt file missing", "", fallback_sha)

    # --- Serial Batch Landing (#1, #8) ---

    def land_ready_batch(
        self,
        *,
        merge_and_gate_fn: Callable[[list[WorkItemRow]], tuple[int, str | None, list[str], int, int]],
        now: float | None = None,
    ) -> BatchLandOutcome:
        """Batch-merge ready items onto one candidate, run push-gate once, and record metrics."""
        ts = time.time() if now is None else now
        all_items = self.store.list_items()
        by_id = {m.item: m for m in all_items}
        ready_candidates = [r for r in all_items if r.status == "ready_to_land" and not r.hold_landing]
        if not self.is_master_green():
            ready_candidates = [r for r in ready_candidates if r.tier == 1]
        ready_ids = {r.item for r in ready_candidates}
        ready: list[WorkItemRow] = []
        for r in ready_candidates:
            if r.depends_on:
                if any(
                    by_id.get(dep) is None or (by_id[dep].status != "landed" and dep not in ready_ids)
                    for dep in r.depends_on
                ):
                    continue
            if r.atomic_group:
                grp_members = [
                    m for m in all_items if m.atomic_group == r.atomic_group and m.status != "landed"
                ]
                if any(m.item not in ready_ids for m in grp_members):
                    continue
            ready.append(r)
        if not ready:
            return BatchLandOutcome(
                landed=False,
                items=(),
                candidate_sha=None,
                gate_exit_code=0,
                reason="no eligible ready_to_land items",
            )

        t0 = time.monotonic()
        gate_rc, pushed_sha, changed_paths, score_loc, rust_loc = merge_and_gate_fn(ready)
        gate_wait_min = max(0.01, (time.monotonic() - t0) / 60.0)
        names = tuple(r.item for r in ready)

        if gate_rc == 75:
            return BatchLandOutcome(
                landed=False,
                items=names,
                candidate_sha=None,
                gate_exit_code=75,
                reason="origin/master advanced during gate; retry reconcile",
            )

        if gate_rc != 0 or not pushed_sha:
            # Partition `ready` into indivisible atomic units (`atomic_group` stays together!)
            units: list[list[WorkItemRow]] = []
            seen_groups: set[str] = set()
            for r in ready:
                if r.atomic_group:
                    if r.atomic_group in seen_groups:
                        continue
                    seen_groups.add(r.atomic_group)
                    units.append([x for x in ready if x.atomic_group == r.atomic_group])
                else:
                    units.append([r])
            if len(units) > 1:
                landed_items: list[str] = []
                last_sha: str | None = None
                last_rc = gate_rc
                for unit in units:
                    s_t0 = time.monotonic()
                    s_rc, s_sha, s_paths, s_score, s_rust = merge_and_gate_fn(unit)
                    s_wait = max(0.01, (time.monotonic() - s_t0) / 60.0)
                    if s_rc == 75:
                        last_rc = 75
                        continue
                    if s_rc == 0 and s_sha:
                        if touches_process_surface(s_paths):
                            self.store.register_canary_epoch(s_sha, runs=10, now=ts)
                        for u_item in unit:
                            self._mark_item_landed(
                                u_item,
                                pushed_sha=s_sha,
                                gate_wait_min=s_wait,
                                score_loc_delta=s_score // len(unit),
                                rust_loc_delta=s_rust // len(unit),
                                now=ts,
                            )
                            landed_items.append(u_item.item)
                        last_sha = s_sha
                    else:
                        last_rc = s_rc
                        for u_item in unit:
                            self.store.mark_latest_succeeded_run_failed(
                                u_item.item,
                                f"gate_rc:{s_rc}",
                                now=ts,
                            )
                            self.store.update_item_state(
                                u_item.item,
                                status="queued",
                                consecutive_failures=u_item.consecutive_failures + 1,
                                last_failure_sig=f"gate_rc:{s_rc}",
                                now=ts,
                            )
                if landed_items:
                    return BatchLandOutcome(
                        landed=True,
                        items=tuple(landed_items),
                        candidate_sha=last_sha,
                        gate_exit_code=0,
                        reason="landed_isolated_subset",
                    )
                return BatchLandOutcome(
                    landed=False,
                    items=names,
                    candidate_sha=None,
                    gate_exit_code=last_rc,
                    reason=f"batch and isolated push-gate refused with rc={last_rc}",
                )

            for r in ready:
                self.store.mark_latest_succeeded_run_failed(
                    r.item,
                    f"gate_rc:{gate_rc}",
                    now=ts,
                )
                self.store.update_item_state(
                    r.item,
                    status="queued",
                    consecutive_failures=r.consecutive_failures + 1,
                    last_failure_sig=f"gate_rc:{gate_rc}",
                    now=ts,
                )
            return BatchLandOutcome(
                landed=False,
                items=names,
                candidate_sha=None,
                gate_exit_code=gate_rc,
                reason=f"batch push-gate refused with rc={gate_rc}",
            )

        if touches_process_surface(changed_paths):
            self.store.register_canary_epoch(pushed_sha, runs=10, now=ts)

        per_item_score = score_loc // len(ready)
        per_item_rust = rust_loc // len(ready)
        for r in ready:
            self._mark_item_landed(
                r,
                pushed_sha=pushed_sha,
                gate_wait_min=gate_wait_min,
                score_loc_delta=per_item_score,
                rust_loc_delta=per_item_rust,
                now=ts,
            )

        return BatchLandOutcome(
            landed=True,
            items=names,
            candidate_sha=pushed_sha,
            gate_exit_code=0,
            reason="landed",
        )

    def _mark_item_landed(
        self,
        row: WorkItemRow,
        *,
        pushed_sha: str,
        gate_wait_min: float,
        score_loc_delta: int,
        rust_loc_delta: int,
        now: float,
    ) -> None:
        self.store.update_item_state(
            row.item,
            status="landed",
            head_sha=pushed_sha,
            now=now,
        )
        spec_to_land = (
            max(0.01, (now - row.spec_approved_at) / 60.0)
            if row.spec_approved_at is not None
            else None
        )
        self.store.record_metric(
            RunMetricRecord(
                run_id=f"land-{row.item}-{pushed_sha[:8]}",
                item=row.item,
                outcome="landed",
                first_pass=(row.round_count <= 1),
                spec_to_land_min=spec_to_land,
                gate_wait_min=gate_wait_min,
                score_loc_delta=score_loc_delta,
                rust_loc_delta=rust_loc_delta,
                is_score_gap=False,
            ),
            now=now,
        )
        self.store.add_inbox_event(
            category="landed",
            item=row.item,
            summary=f"Landed {row.item}: {row.title}",
            detail=f"Commit {pushed_sha[:12]} on origin/master",
            push_notify=False,
            now=now,
        )
