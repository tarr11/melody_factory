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
import sys
import time
from typing import Any, Callable
import uuid

from .bandit import BanditRouter, PoolQuotaSnapshot, RoutingChoice
from .cargo_placement import record_cargo_placement
from .config import FactoryConfig, StaleConfigurationError
from .exceptions import (
    EscalateAction,
    ExceptionContext,
    ExceptionHandler,
    ParkAction,
    RerunAction,
    parse_exception_decision,
    should_invoke_exception_agent,
)
from .fleet_resumption import ResumptionHeld, reconcile_fleet_resumptions, recovery_source
from .metrics import (
    BudgetAllocation,
    MetricsLedger,
    QuantifiedTelemetry,
    RunMetricRecord,
    compute_quantified_telemetry,
    touches_process_surface,
)
from .hosts import ensure_fresh_host_samples, is_any_build_host_overloaded, select_offload_hosts_file
from .pool_slots import NoPoolSlot, auth_excluded_pools, pool_counts, reserve_slot, saturated_pools
from .predecessor_recovery import prepare_reconciliation, restore_predecessor_pauses
from .quota import collect_live_quotas
from .recovery_material import (
    RecoveryMaterialError,
    capture_quota_chain_uncommitted,
    capture_uncommitted,
    pin_worktree_head,
    recovery_note,
    restore_uncommitted,
    trailing_quota_exhausted_chain,
)
from .retrospective_split import (
    dispatch_base as split_dispatch_base, get_slice, reconcile_persisted_repairs, reconcile_unrecorded_splits,
    slice_scope_context,
)
from .score_gaps import record_supersession, run_superseded, superseded_run_awaiting_worker
from .spec import render_role_packet, validate_acceptance_spec
from .state import FactoryStore, WorkItemRow, read_proc_start_ticks
from .worker import (
    REBASE_CONFLICT_RC,
    LandingDiskRefusal,
    LandingEligibilityRefusal,
    LandingReviewRefusal,
    build_configured_worker_command,
    build_real_merge_and_gate_fn,
    landing_capacity_blocked,
    poll_and_advance_runs,
    prepare_git_worktree,
    prune_disallowed_paths_in_worktree,
    recover_paused_completions,
    resolve_base_sha,
    restore_timeout_exhausted_reviews,
    write_worker_brief,
)


def reconcile_worker_quota_429_runs(
    store: FactoryStore,
    config: FactoryConfig | None = None,
    *,
    router: Any = None,
    now: float | None = None,
) -> list[str]:
    from .retrospective import reconcile_worker_quota_429_runs as _reconcile

    return _reconcile(store, config, router=router, now=now)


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
            close_fds=True,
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


class FactoryRepairPromoted(SystemExit):
    """The dispatcher must resume in a new interpreter."""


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
        self.router = router or BanditRouter(config.arms)
        if not self._custom_router:
            # Load the historical ledger for reports. Choices use configured cards only.
            self.router.hydrate_from_live_rows(self.store.query_live_arm_stats())
        self.router.set_model_cooldowns(self.store.active_model_cooldowns())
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

    def sleep_mode_state(self) -> str:
        from .sleep_mode import get_sleep_mode

        return get_sleep_mode(self.store)

    def is_sleep_active(self) -> bool:
        return self.sleep_mode_state() in {"draining", "sleeping"}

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

    def telemetry_report(self, *, now: float | None = None, period_id: int | None = None) -> QuantifiedTelemetry:
        report_router = self.router
        if period_id is not None:
            report_router = BanditRouter(self.config.arms)
            report_router.hydrate_from_live_rows(self.store.query_live_arm_stats(period_id))
        elif not self._custom_router:
            report_router.hydrate_from_live_rows(self.store.query_live_arm_stats())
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
            posteriors=list(report_router.posteriors.values()),
            class_calibration=self.store.query_class_diff_calibration(),
        )

    # --- Eligible Selection & Dispatch ---

    def worker_choice(
        self, row: WorkItemRow, quotas: dict[str, PoolQuotaSnapshot], *,
        saturated: set[str] | None = None, avoid_arms: set[str] | None = None,
        blockers: set[str] | None = None,
    ) -> RoutingChoice | None:
        """Same selection for queue admission, launch, and CLI inspection."""
        return self.router.choose(
            row.task_class, quotas, level=row.routing_level,
            allowed_pools=self.config.runner_pools(review=False) if self.config.worker_commands else None,
            saturated_pools=saturated if saturated is not None else saturated_pools(self.config),
            auth_failed_pools=auth_excluded_pools(self.config),
            avoid_arm_keys=avoid_arms, blockers=blockers,
        )

    @staticmethod
    def _is_dep_satisfied_for_start(dep_row: WorkItemRow | None) -> bool:
        if dep_row is None:
            return False
        if dep_row.status == "landed":
            return True
        # Start-on-unlanded-predecessor: allow coding once predecessor passed cold review (`ready_to_land` + `head_sha`).
        return dep_row.status == "ready_to_land" and bool(dep_row.head_sha)

    def resolve_item_base_sha(
        self,
        row: WorkItemRow,
        all_by_id: dict[str, WorkItemRow],
        default_base_sha: str,
    ) -> str | None:
        """Resolve the required start commit, including exact landed bases for split slices."""
        slice_pin = get_slice(self.store, row.item)
        if slice_pin:
            return split_dispatch_base(self.store, self.config.repo_root, slice_pin)
        unlanded_shas: list[str] = []
        for dep in row.depends_on:
            pred = all_by_id.get(dep)
            if pred is not None and pred.status == "ready_to_land" and pred.head_sha:
                if pred.head_sha not in unlanded_shas:
                    unlanded_shas.append(pred.head_sha)
        if not unlanded_shas:
            return default_base_sha
        if len(unlanded_shas) == 1:
            return unlanded_shas[0]
        # Multiple unlanded predecessors: allow only if one tip is a descendant of all others (linear chain).
        if (self.config.repo_root / ".git").exists():
            for cand in unlanded_shas:
                if all(
                    other == cand
                    or subprocess.run(
                        ["git", "-C", str(self.config.repo_root), "merge-base", "--is-ancestor", other, cand],
                        capture_output=True,
                        check=False,
                    ).returncode
                    == 0
                    for other in unlanded_shas
                ):
                    return cand
        return None

    def select_dispatchable_items(
        self,
        *,
        quotas: dict[str, PoolQuotaSnapshot],
        host_overloaded: bool = False,
    ) -> list[WorkItemRow]:
        if self.is_global_hold():
            return []

        sleep_state = self.sleep_mode_state()
        if sleep_state == "draining":
            return []

        budget = self.current_budget(host_overloaded=host_overloaded)
        active_runs = self.store.list_active_runs()
        active = len(active_runs)
        available_slots = max(0, budget.total_slots - active)
        if available_slots == 0:
            return []

        sim_pool_counts = pool_counts(self.config)
        all_by_id = {it.item: it for it in self.store.list_items()}
        if sleep_state == "sleeping":
            from .sleep_mode import SLEEP_GROUP_ID

            queued = [
                it for it in all_by_id.values()
                if it.status == "queued" and it.group_id == SLEEP_GROUP_ID and it.round_count < 1
            ]
        else:
            queued = [it for it in all_by_id.values() if it.status == "queued"]
        selected: list[WorkItemRow] = []
        repair_used = 0
        product_used = 0

        from .reviewed_handoffs import admission_allowed
        for row in queued:
            if not admission_allowed(self.store, row.item, landing=False):
                continue
            if self.store.recovery_stop(row.item) is not None:
                continue
            try:
                recovery_source(self.store, row, row.item.lower().replace(".", "-"))
            except ResumptionHeld:
                continue
            if len(selected) >= available_slots:
                break
            if row.depends_on:
                if row.requires_landed_dependencies and any(
                    all_by_id.get(dep) is None or all_by_id[dep].status != "landed"
                    for dep in row.depends_on
                ):
                    continue
                if any(not self._is_dep_satisfied_for_start(all_by_id.get(dep)) for dep in row.depends_on):
                    continue
                if self.resolve_item_base_sha(row, all_by_id, "HEAD") is None:
                    continue
            if not row.on_milestone and row.round_count >= row.max_rounds:
                continue
            if (
                row.consecutive_failures >= self.config.diagnosis_pause_failures
                and not row.diagnosis_note
            ):
                continue
            if row.pipeline_stage != "design" and row.requires_spec and not row.spec_approved_by:
                continue

            saturated = saturated_pools(self.config, sim_pool_counts)
            choice = self.worker_choice(row, quotas, saturated=saturated)
            if choice is None:
                continue

            is_repair = row.tier == 1
            if not self.is_master_green() and not is_repair:
                continue
            admitted = False
            if is_repair and repair_used < budget.factory_repair_slots:
                selected.append(row)
                repair_used += 1
                admitted = True
            elif product_used < budget.product_slots:
                selected.append(row)
                product_used += 1
                admitted = True
            elif is_repair and (repair_used + product_used) < available_slots:
                selected.append(row)
                repair_used += 1
                admitted = True

            if admitted:
                pool = choice.arm.pool
                sim_pool_counts[pool] = sim_pool_counts.get(pool, 0) + 1

        return selected

    def count_downstream_dependents(self, item_id: str) -> int:
        """Count non-landed/non-cancelled items transitively blocked by `item_id`."""
        all_items = self.store.list_items()
        active_items = [
            it for it in all_items
            if it.status not in {"landed", "cancelled", "abandoned", "parked"}
        ]
        frontier = {item_id}
        seen = {item_id}
        # Include any parked_score_gap parent waiting on this compiler repair item
        try:
            gap_parents = self.store._conn.execute(
                "SELECT app_item FROM score_gaps WHERE compiler_item = ?",
                (item_id,),
            ).fetchall()
            for r in gap_parents:
                p_id = str(r["app_item"] or "").strip()
                if p_id and p_id not in seen:
                    seen.add(p_id)
                    frontier.add(p_id)
        except Exception:
            pass
        while frontier:
            nxt: set[str] = set()
            for cand in active_items:
                if cand.item in seen:
                    continue
                if any(dep in frontier for dep in cand.depends_on):
                    seen.add(cand.item)
                    nxt.add(cand.item)
            frontier = nxt
        return max(0, len(seen) - 1)

    def is_serial_bottleneck(self, item_id: str) -> bool:
        """True when `item_id` blocks downstream work and no other unblocked queued items compete for slots."""
        if self.count_downstream_dependents(item_id) < 1:
            return False
        all_by_id = {it.item: it for it in self.store.list_items()}
        for cand in all_by_id.values():
            if cand.item == item_id or cand.status != "queued":
                continue
            if cand.requires_spec and (not cand.spec_text or not cand.spec_approved_by):
                continue
            deps_ok = all(
                (d := all_by_id.get(dep)) is not None and d.status in {"landed", "ready_to_land"}
                for dep in cand.depends_on
            )
            if deps_ok:
                return False
        return True

    def _apply_offload_host_env(self, worker_env: dict[str, str], slug: str) -> str | None:
        selected_hosts = select_offload_hosts_file(self.config, self.store, slug)
        if selected_hosts:
            worker_env["MELODY_CARGO_HOSTS"] = selected_hosts
            legacy_codex_dir = self.config.state_db_path.parent.parent / "codex"
            if legacy_codex_dir.is_dir():
                marker = legacy_codex_dir / f"build-host.{slug}"
                try:
                    if Path(selected_hosts).name.startswith("hosts-pc2"):
                        marker.write_text("pc2\n", encoding="utf-8")
                    else:
                        marker.unlink(missing_ok=True)
                except OSError:
                    pass
        return selected_hosts

    def dispatch_one(
        self,
        item_id: str,
        *,
        base_sha: str,
        quotas: dict[str, PoolQuotaSnapshot],
        launcher: Callable[[list[str], Path, str], tuple[int, int]] | None = None,
        cmd_builder: Callable[[WorkItemRow, RoutingChoice, Path], list[str]] | None = None,
        worktree_slug_override: str | None = None,
        allow_concurrent_race: bool = False,
        extra_exclude_pools: set[str] | frozenset[str] | None = None,
        extra_avoid_arm_keys: set[str] | frozenset[str] | None = None,
        now: float | None = None,
    ) -> DispatchedRun:
        self.config.ensure_current_source()
        if self.is_global_hold():
            raise RuntimeError("dispatcher is under global hold")
        reconcile_persisted_repairs(self.store, now, item=item_id)
        row = self.store.get_item(item_id)
        if row is None:
            raise KeyError(f"unknown item {item_id!r}")
        from .reviewed_handoffs import admission_allowed
        if not admission_allowed(self.store, item_id, landing=False):
            raise ValueError("reviewed handoff has not authorized construction")
        if row.status != "queued" and not (allow_concurrent_race and row.status == "running"):
            raise ValueError(f"item {item_id!r} is {row.status!r}, expected 'queued'")
        if not row.on_milestone and row.round_count >= row.max_rounds:
            raise ValueError(f"item {item_id!r} reached max_rounds ({row.max_rounds})")
        stop = self.store.recovery_stop(item_id)
        if stop is not None:
            raise ValueError(f"item {item_id!r} may not renew its failed approach: {stop.reason}")
        if (
            row.consecutive_failures >= self.config.diagnosis_pause_failures
            and not row.diagnosis_note
        ):
            raise ValueError(f"item {item_id!r} is paused awaiting whole-path diagnosis")

        if row.requires_landed_dependencies and any(
            (dep_row := self.store.get_item(dep)) is None or dep_row.status != "landed"
            for dep in row.depends_on
        ):
            raise ValueError("contract prerequisites must land before dispatch")
        slice_pin = get_slice(self.store, item_id)
        if slice_pin and base_sha != split_dispatch_base(self.store, self.config.repo_root, slice_pin):
            raise ValueError("split slice must dispatch from its required landed base")
        next_round = max(1, row.round_count) if allow_concurrent_race else (row.round_count + 1)
        slug = worktree_slug_override or item_id.lower().replace(".", "-")
        if any(run["worktree_slug"] == slug and run["head_sha"] for run in self.store.list_active_runs()):
            raise ValueError(f"worktree {slug!r} is reserved by a completed run")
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

        if slice_pin:
            worker_packet += slice_scope_context(self.store, item_id)

        # Dependency designs are context, never approval of this item's spec.
        for dependency in row.depends_on:
            predecessor = self.store.get_item(dependency)
            if predecessor and predecessor.design_text:
                worker_packet += (
                    f"\n--- BEGIN PREREQUISITE DESIGN REFERENCE: {dependency} ---\n"
                    "Reference only; this does not approve the current item's design or spec.\n"
                    f"{predecessor.design_text.strip()}\n"
                    f"--- END PREREQUISITE DESIGN REFERENCE: {dependency} ---\n"
                )

        excluded = saturated_pools(self.config) | set(extra_exclude_pools or ())
        while True:
            routing = self.worker_choice(row, quotas, saturated=excluded,
                                         avoid_arms=set(extra_avoid_arm_keys or ()))
            if routing is None:
                raise NoPoolSlot(f"no eligible worker with available capacity for {row.task_class!r}")
            with reserve_slot(self.config, routing.arm.pool) as acquired:
                if acquired:
                    return self._launch_worker(
                        row, routing, quotas, base_sha, slug, next_round, worker_packet, launcher, cmd_builder, now,
                    )
                excluded.add(routing.arm.pool)

    def _launch_worker(
        self, row: WorkItemRow, routing: RoutingChoice, quotas: dict[str, PoolQuotaSnapshot],
        base_sha: str, slug: str, next_round: int, worker_packet: str,
        launcher: Callable[[list[str], Path, str], tuple[int, int]] | None,
        cmd_builder: Callable[[WorkItemRow, RoutingChoice, Path], list[str]] | None,
        now: float | None,
    ) -> DispatchedRun:
        item_id = row.item
        worktree_path = self.config.worktrees_root / slug
        run_id = f"run-{slug}-r{next_round}-{uuid.uuid4().hex[:8]}"
        log_path = self.config.effective_runs_dir / run_id / "worker.log"
        wt_setup_span: tuple[float, float] | None = None
        selected_hosts = None
        fleet_source = recovery_source(self.store, row, slug)
        reconciliation, replay_note = prepare_reconciliation(self, row, slug, base_sha)
        worker_packet += replay_note

        if launcher is not None:
            cmd = cmd_builder(row, routing, worktree_path) if cmd_builder else ["worker-launcher"]
            self.config.ensure_current_source()
            pid, pgid = launcher(cmd, worktree_path, worker_packet)
            proc_start_ticks = self._read_proc_ticks(pid)
        elif cmd_builder is not None:
            worktree_path.mkdir(parents=True, exist_ok=True)
            cmd = cmd_builder(row, routing, worktree_path)
            worker_env = dict(os.environ)
            selected_hosts = self._apply_offload_host_env(worker_env, slug)
            self.config.ensure_current_source()
            proc = launch_in_session(cmd, cwd=worktree_path, env=worker_env, log_path=log_path)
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
            from .chair import chair_spec_identity, current_repair_directives

            recent_item_runs = self.store.list_runs_for_item(row.item, limit=1)
            had_resumable_prior = bool(
                recent_item_runs
                and (
                    str(recent_item_runs[0].get("status") or "")
                    in {"stopped", "score_gap", "quota_exhausted", "auth_failed"}
                    or (
                        row.pipeline_stage == "build"
                        and str(recent_item_runs[0].get("status") or "") == "reviewer_error"
                        and bool(recent_item_runs[0].get("head_sha"))
                        and str(recent_item_runs[0].get("head_sha")) != base_sha
                    )
                )
            )
            prior_run = recent_item_runs[0] if recent_item_runs else None
            active_sups = self.store.active_supersessions(item_id, spec_sha256=chair_spec_identity(row))
            expected_review_stage = "design_review" if row.pipeline_stage == "design" else "diff_review"
            clean_base = bool(
                prior_run and prior_run["stage"] == row.pipeline_stage and prior_run["status"] == "failed"
                and any(s["stage"] == expected_review_stage and s["created_at"] > prior_run["started_at"]
                        for s in active_sups)
            )
            if clean_base:
                prior_review = self.store.latest_review_for_item(item_id, run_id=prior_run["run_id"])
                clean_base = not (prior_review and prior_review["verdict"] == "approve")
            preserve_commits = not clean_base and (next_round >= 2 or had_resumable_prior)
            if self.store.is_worktree_locked(
                slug,
                is_pgid_alive=self._is_pgid_alive,
                read_proc_ticks=self._read_proc_ticks,
            ):
                raise RuntimeError(f"worktree {slug!r} is locked by an active session")
            clean_base_recovery_note = ""
            if clean_base:
                rejected_head = prior_run["head_sha"]
                if (worktree_path / ".git").exists():
                    current_head = subprocess.check_output(
                        ["git", "rev-parse", "--verify", "HEAD^{commit}"], cwd=worktree_path, text=True,
                    ).strip()
                    if current_head != base_sha:
                        rejected_head = current_head
                clean_base_recovery_note = (
                    f"## Clean-Base Rebuild\nA Chair supersession applies to the failed prior run in this stage. "
                    f"Rebuild from `{base_sha}` using the sealed criteria and active Chair rulings.\n"
                )
                if rejected_head and rejected_head != base_sha:
                    ref = f"refs/factory/recovery/{rejected_head}"
                    subprocess.run(["git", "update-ref", ref, rejected_head], cwd=self.config.repo_root,
                                   capture_output=True, check=True)
                    clean_base_recovery_note += f"The rejected commit is preserved at `{ref}` for evidence.\n"
            material = evidence = None
            quota_interrupted = False
            source = fleet_source
            if source:
                # Even a resumable checkout is hard-reset before rebase. A transient retry
                # must use the same pin, including after an interrupted partial restore.
                if (worktree_path / ".git").exists():
                    head_ref = pin_worktree_head(worktree_path, source)
                    worker_packet += f"\nPre-resumption worktree HEAD preserved at `{head_ref}`.\n"
                material = capture_uncommitted(self.config.repo_root, worktree_path, source)
            elif superseded := superseded_run_awaiting_worker(self.store, item_id):
                source = superseded["run_id"]
                evidence = run_superseded(self.store, superseded)
                record_supersession(self.store, source, evidence, now=now)
                material = capture_uncommitted(
                    self.config.repo_root,
                    self.config.worktrees_root / str(superseded["worktree_slug"]),
                    source,
                )
            elif not clean_base:
                quota_chain = trailing_quota_exhausted_chain(
                    self.store, item_id, row.pipeline_stage, slug,
                )
                if quota_chain:
                    pinned_or_new = capture_quota_chain_uncommitted(
                        self.config.repo_root,
                        worktree_path,
                        quota_chain,
                        capture_fn=capture_uncommitted,
                    )
                    if pinned_or_new is not None:
                        source, material = pinned_or_new
                        quota_interrupted = True
            if reconciliation is None:
                prepare_git_worktree(
                    repo_root=self.config.repo_root,
                    worktree_path=worktree_path,
                    branch_name=branch_name,
                    base_sha=base_sha,
                    fetch_origin=self.config.fetch_origin_on_worktree_setup,
                    preserve_ahead_commits=preserve_commits,
                )
            if reconciliation is None and preserve_commits and row.allowed_languages:
                prune_disallowed_paths_in_worktree(
                    worktree_path=worktree_path,
                    base_sha=base_sha,
                    allowed_languages=row.allowed_languages,
                )
            if material and clean_base:
                clean_base_recovery_note += f"Uncommitted edits are preserved at `{material[0]}` for evidence.\n"
            elif material:
                ref, commit = material
                outcome = restore_uncommitted(worktree_path, commit, allowed_languages=row.allowed_languages)
                worker_packet += recovery_note(
                    source, ref, evidence, outcome, quota_interrupted=quota_interrupted,
                )
            t_wt1 = time.time()
            wt_setup_span = (t_wt0, t_wt1)
            from .retrospective import format_active_guidance
            brief_path = write_worker_brief(
                config=self.config,
                run_id=run_id,
                row=row,
                worker_packet=worker_packet,
                worktree_path=worktree_path,
                branch_name=branch_name,
                base_sha=base_sha,
                prior_review=self.store.latest_review_for_item(item_id),
                proxy_decisions=self.store.effective_proxy_decisions(row.item),
                repair_directives=current_repair_directives(self.store, row),
                settled_out_of_bounds=self.store.settled_out_of_bounds_topics(
                    item_id,
                    spec_sha256=row.spec_sha256,
                ),
                synthesized_guidance=format_active_guidance(self.store, "worker", item_row=row),
                superseded_rulings=active_sups,
                clean_base_recovery_note=clean_base_recovery_note,
            )
            cmd = build_configured_worker_command(
                config=self.config,
                run_id=run_id,
                row=row,
                routing=routing,
                worktree_path=worktree_path,
                brief_path=brief_path,
            )
            worker_env = dict(os.environ)
            selected_hosts = self._apply_offload_host_env(worker_env, slug)
            self.config.ensure_current_source()
            if fleet_source and (self.store.get_item(item_id) != row
                                 or recovery_source(self.store, row, slug) != fleet_source):
                raise ResumptionHeld(f"Fleet resumption of {item_id} changed during checkout")
            proc = launch_in_session(cmd, cwd=worktree_path, env=worker_env, log_path=log_path)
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

        try:
            if wt_setup_span is not None:
                self.store.record_phase_span(
                    run_id=run_id,
                    item=item_id,
                    phase="worktree_setup",
                    started_at=wt_setup_span[0],
                    ended_at=wt_setup_span[1],
                    detail=base_sha[:12],
                )

            if selected_hosts:
                record_cargo_placement(log_path.parent, selected_hosts)
            snap_q = quotas.get(routing.arm.pool)
            self.store.record_run_start(
                run_id=run_id,
                item=item_id,
                worktree_slug=slug,
                round_number=next_round,
                stage=row.pipeline_stage,
                task_class=routing.arm.task_class,
                routing_mode=routing.mode,
                cli_model=self.config.resolve_cli_model(
                    routing.arm.model, routing.arm.effort, pool=routing.arm.pool,
                ),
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
                reconciliation_claim=reconciliation,
                now=now,
            )
        except Exception:
            if pgid > 1 and pgid != os.getpgrp():
                try:
                    self._killpg(pgid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
            self.store.release_worktree_lock(slug, run_id=run_id)
            raise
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

    def _dispatch_eligible_batch(
        self,
        *,
        quotas: dict[str, PoolQuotaSnapshot],
        host_overloaded: bool,
        explicit_base_sha: str | None,
        cached_default_base: list[str],
        now: float | None,
    ) -> list[str]:
        reconcile_persisted_repairs(self.store, now)
        reconcile_worker_quota_429_runs(self.store, self.config, router=self.router, now=now)
        from .patch_recovery import restore_superseded_recoveries
        restore_superseded_recoveries(self.store, self.config.repo_root, now=now)
        from .retrospective import restore_gap_superseded_pauses
        restore_gap_superseded_pauses(self.store, now=now)
        from .review_range import restore_rebased_reviews
        restore_rebased_reviews(self, now=now)
        restore_predecessor_pauses(self, now=now)
        if not self.is_sleep_active():
            reconcile_fleet_resumptions(self.store, now=now)
        eligible = self.select_dispatchable_items(
            quotas=quotas,
            host_overloaded=host_overloaded,
        )
        if not eligible:
            return []
        if not cached_default_base:
            cached_default_base.append(
                explicit_base_sha
                or resolve_base_sha(
                    self.config.repo_root,
                    fetch_origin=self.config.fetch_origin_on_worktree_setup,
                )
            )
        default_base = cached_default_base[0]
        all_by_id = {it.item: it for it in self.store.list_items()}
        active_runs = self.store.list_active_runs()
        active_items = {r["item"] for r in active_runs}
        review_worktrees = {r["worktree_slug"] for r in active_runs if r["head_sha"]}
        dispatched_ids: list[str] = []
        from .retrospective import needs_retrospective, run_retrospective_for_run
        from .split_review import factory_promotion_claim
        ordered = (
            sorted(
                eligible,
                key=lambda r: 1 if needs_retrospective(self.store, r.item, repo=self.config.repo_root) is not None else 0,
            )
            if self.config.reviewer_commands
            else eligible
        )
        for row in ordered:
            if row.item in active_items or row.item.lower().replace(".", "-") in review_worktrees:
                continue
            if self.config.reviewer_commands:
                pending_retro_run = needs_retrospective(self.store, row.item, repo=self.config.repo_root)
                if pending_retro_run is not None:
                    try:
                        with factory_promotion_claim(self, enabled=self.config.self_repair_auto_merge) as (allowed, _):
                            if not allowed:
                                continue
                            retro = run_retrospective_for_run(
                                self.config,
                                self.store,
                                pending_retro_run,
                                quotas=quotas,
                                enable_self_repair=True,
                                now=now,
                            )
                    except Exception as exc:
                        self.store.add_inbox_event(
                            category="factory_plumbing",
                            item=row.item,
                            summary=f"Retrospective Facilitator failed on {pending_retro_run['run_id']}: {exc}",
                            detail=str(exc),
                            push_notify=False,
                        )
                        # Promotion is committed before the retrospective writes its final disposition.
                        if self.store._conn.execute(
                            "SELECT 1 FROM self_repairs s JOIN retrospectives r USING(retro_id) "
                            "WHERE r.run_id=? AND s.status='landed'", (pending_retro_run["run_id"],),
                        ).fetchone():
                            raise FactoryRepairPromoted(0) from exc
                        continue
                    if (retro.get("self_repair") or {}).get("status") == "landed":
                        # The one-shot tick must exit with its pre-promotion modules,
                        # before any later batch, serial racer, or review can launch.
                        raise FactoryRepairPromoted(0)
                    updated_row = self.store.get_item(row.item)
                    if (retro.get("disposition") != "item_fix"
                            or updated_row is None or updated_row.status != "queued"):
                        if updated_row is not None:
                            all_by_id[row.item] = updated_row
                        continue
            item_base = self.resolve_item_base_sha(row, all_by_id, default_base)
            if item_base is None:
                continue
            saturated = saturated_pools(self.config)
            if self.worker_choice(row, quotas, saturated=saturated) is None:
                continue
            try:
                run = self.dispatch_one(
                    row.item,
                    base_sha=item_base,
                    quotas=quotas,
                    now=now,
                )
            except (NoPoolSlot, ResumptionHeld):
                continue
            except RecoveryMaterialError as exc:
                summary = f"Dispatch held: uncommitted edits for {row.item} could not be preserved and reapplied"
                if not self.store._conn.execute(
                    "SELECT 1 FROM inbox_events WHERE item=? AND summary=? AND resolved=0", (row.item, summary),
                ).fetchone():
                    self.store.add_inbox_event(category="factory_plumbing", item=row.item, summary=summary,
                                               detail=str(exc), push_notify=False, now=now)
                continue
            except StaleConfigurationError:
                break  # Next tick reloads config; this is not an item failure or a round.
            dispatched_ids.append(run.run_id)
            updated = self.store.get_item(row.item)
            if updated is not None:
                all_by_id[row.item] = updated
        return dispatched_ids

    def _dispatch_serial_races(
        self,
        *,
        quotas: dict[str, PoolQuotaSnapshot],
        host_overloaded: bool,
        explicit_base_sha: str | None,
        cached_default_base: list[str],
        now: float | None,
        min_weekly_quota_pct: float = 20.0,
        min_5h_quota_pct: float = 25.0,
    ) -> list[str]:
        """Spawn a 2nd strong racer on a serial bottleneck when slots are idle and quota is healthy."""
        if host_overloaded or self.is_global_hold() or not self.config.worker_commands:
            return []
        active_runs = self.store.list_active_runs()
        budget = self.current_budget()
        if (budget.total_slots - len(active_runs)) < 1:
            return []
        if self.select_dispatchable_items(quotas=quotas, host_overloaded=host_overloaded):
            return []

        runs_by_item: dict[str, list[dict[str, Any]]] = {}
        for r in active_runs:
            runs_by_item.setdefault(str(r["item"]), []).append(r)

        healthy_pools = {
            pid
            for pid, q in quotas.items()
            if pid in self.config.worker_commands
            and not q.exhausted
            and q.remaining_pct >= min_5h_quota_pct
            and (q.weekly_remaining_pct is None or q.weekly_remaining_pct >= min_weekly_quota_pct)
        }
        if not healthy_pools:
            return []

        # A second racer must not be planned on a pool that cannot sign in.
        saturated = saturated_pools(self.config) | auth_excluded_pools(self.config)
        dispatched: list[str] = []
        for item_id, item_runs in runs_by_item.items():
            if len(item_runs) != 1:
                continue
            row = self.store.get_item(item_id)
            if row is None or row.status != "running" or row.pipeline_stage != "build":
                continue
            if not self.is_serial_bottleneck(item_id):
                continue
            primary = item_runs[0]
            primary_run_id = str(primary.get("run_id") or "")
            if self.store.reconciliation_for_run(primary_run_id):
                continue
            if primary_run_id and (self.config.effective_runs_dir / primary_run_id / "exit.json").is_file():
                continue  # Primary already exited and is in cold review; wait for verdict before racing.
            primary_round = int(primary.get("round_number") or row.round_count or 1)
            race_slug = f"{row.item.lower().replace('.', '-')}-race2"
            already_raced_round = any(
                str(r_hist.get("worktree_slug") or "") == race_slug
                and int(r_hist.get("round_number") or 0) == primary_round
                and str(r_hist.get("status") or "") not in {"quota_exhausted", "auth_failed"}
                for r_hist in self.store.list_runs_for_item(item_id, limit=10)
            )
            if already_raced_round:
                continue
            primary_pool = str(primary.get("pool") or "")
            primary_arm = str(primary.get("arm_key") or "")
            base_sha = str(primary.get("base_sha") or "").strip()
            if not base_sha:
                if not cached_default_base:
                    cached_default_base.append(
                        explicit_base_sha
                        or resolve_base_sha(
                            self.config.repo_root,
                            fetch_origin=self.config.fetch_origin_on_worktree_setup,
                        )
                    )
                base_sha = cached_default_base[0]

            # Prefer a different healthy pool first; fall back to a different strong arm on a healthy pool.
            other_healthy = healthy_pools - {primary_pool} - saturated
            candidate_pools = other_healthy if other_healthy else (healthy_pools - saturated)
            if not candidate_pools:
                continue
            exclude_pools = (set(self.config.worker_commands.keys()) - candidate_pools) | saturated
            if self.worker_choice(row, quotas, saturated=exclude_pools) is None:
                continue

            if self.store.is_worktree_locked(
                race_slug,
                is_pgid_alive=self._is_pgid_alive,
                read_proc_ticks=self._read_proc_ticks,
            ):
                continue
            try:
                run = self.dispatch_one(
                    item_id,
                    base_sha=base_sha,
                    quotas=quotas,
                    worktree_slug_override=race_slug,
                    allow_concurrent_race=True,
                    extra_exclude_pools=exclude_pools,
                    extra_avoid_arm_keys={primary_arm} if primary_arm else None,
                    now=now,
                )
                dispatched.append(run.run_id)
                break  # At most one race launch per tick
            except Exception:
                continue
        return dispatched

    def _spawn_async_land_batch(
        self,
        ready: list[WorkItemRow],
        *,
        config_path: Path | None,
        now: float | None,
    ) -> BatchLandOutcome:
        names = tuple(r.item for r in ready)
        if self.store.is_worktree_locked(
            "_batch_land",
            is_pgid_alive=self._is_pgid_alive,
            read_proc_ticks=self._read_proc_ticks,
        ):
            return BatchLandOutcome(
                landed=False,
                items=names,
                candidate_sha=None,
                gate_exit_code=0,
                reason="async_land_already_running",
            )
        if landing_capacity_blocked(self.config, self.store):
            return BatchLandOutcome(False, names, None, 0, "landing waits for disk capacity")
        land_run_id = f"land-batch-{uuid.uuid4().hex[:8]}"
        cmd = [sys.executable, "-B", "-m", "factory.cli"]
        if config_path is not None:
            cmd.extend(["--config", str(config_path)])
        else:
            cmd.extend(["--state-db", str(self.config.state_db_path)])
        cmd.extend(["land-batch", "--lock-run-id", land_run_id])

        pkg_parent = str(Path(__file__).resolve().parents[1])
        env = dict(os.environ)
        cur_py = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = f"{pkg_parent}:{cur_py}" if cur_py else pkg_parent
        log_path = self.config.effective_runs_dir / "land-batch.log"
        proc = launch_in_session(
            cmd,
            cwd=self.config.repo_root if self.config.repo_root.is_dir() else Path.cwd(),
            env=env,
            log_path=log_path,
        )
        pid = proc.pid
        proc_ticks = self._read_proc_ticks(pid)
        if not self.store.acquire_worktree_lock(
            "_batch_land",
            item="_batch_land",
            run_id=land_run_id,
            pid=pid,
            pgid=pid,
            proc_start_ticks=proc_ticks,
            is_pgid_alive=self._is_pgid_alive,
            read_proc_ticks=self._read_proc_ticks,
            now=now,
        ):
            if pid > 1 and pid != os.getpgrp():
                try:
                    self._killpg(pid, signal.SIGTERM)
                except (ProcessLookupError, PermissionError, OSError):
                    pass
            return BatchLandOutcome(
                landed=False,
                items=names,
                candidate_sha=None,
                gate_exit_code=0,
                reason="async_land_already_running",
            )
        return BatchLandOutcome(
            landed=False,
            items=names,
            candidate_sha=None,
            gate_exit_code=0,
            reason=f"async_land_spawned:{land_run_id}",
        )

    def tick(
        self,
        *,
        quotas: dict[str, PoolQuotaSnapshot] | None = None,
        base_sha: str | None = None,
        host_overloaded: bool | None = None,
        reviewer_fn: Callable[[str, WorkItemRow, str], str] | None = None,
        merge_and_gate_fn: Callable[[list[WorkItemRow]], tuple[int, str | None, list[str], int, int]] | None = None,
        async_land: bool = False,
        background_reviews: bool = False,
        config_path: Path | None = None,
        now: float | None = None,
    ) -> TickSummary:
        """Execute one non-blocking factory cycle: fast dispatch -> reap/review -> steward -> dispatch -> land."""
        if self.config.deferred_failed_file is not None:
            failed_marker = self.config.deferred_failed_file
            is_red = failed_marker.is_file() and failed_marker.stat().st_size > 0
            self.set_master_deferred_failed(is_red, sync_marker_file=False)

        from .score_gaps import reconcile_gap_prerequisites

        from .reviewed_handoffs import reconcile
        reconcile(self.store, now=now)
        from .completion_handoffs import reconcile as reconcile_completions
        reconcile_completions(self.store, now=now)
        reconcile_gap_prerequisites(self.store, now=now)
        reconcile_unrecorded_splits(self.store, self.config.repo_root, now=now)
        reconcile_worker_quota_429_runs(self.store, self.config, router=self.router, now=now)
        effective_quotas = quotas or collect_live_quotas(self.config, self.store, now=now)
        self.store.prune_refilled_pool_cooldowns(effective_quotas, now=now)
        self.router.set_model_cooldowns(self.store.active_model_cooldowns(now=now))
        if quotas is None and self.config.worker_commands:
            ensure_fresh_host_samples(self.config, self.store, min_interval_sec=60.0, now=now)

        if host_overloaded is None:
            effective_overloaded = (
                is_any_build_host_overloaded(self.store.latest_host_samples())
                if self.config.worker_commands
                else False
            )
        else:
            effective_overloaded = bool(host_overloaded)

        cached_base: list[str] = []
        dispatched_ids: list[str] = []

        # Pass 1: Immediately fill any already-open worker slots (<1s) so queued items never wait behind slow reviews.
        dispatched_ids.extend(
            self._dispatch_eligible_batch(
                quotas=effective_quotas,
                host_overloaded=effective_overloaded,
                explicit_base_sha=base_sha,
                cached_default_base=cached_base,
                now=now,
            )
        )

        # Pass 1b: Optional Best-of-2 racing on serial critical-path bottlenecks (opt-in via enable_serial_racing).
        if self.config.enable_serial_racing:
            dispatched_ids.extend(
                self._dispatch_serial_races(
                    quotas=effective_quotas,
                    host_overloaded=effective_overloaded,
                    explicit_base_sha=base_sha,
                    cached_default_base=cached_base,
                    now=now,
                )
            )

        # Pass 2: Reap exited runs and hand off cold reviews in CLI ticks.
        restore_timeout_exhausted_reviews(
            self,
            quotas=effective_quotas,
            reviewer_fn=reviewer_fn,
            now=now,
        )
        reaped = poll_and_advance_runs(
            self,
            quotas=effective_quotas,
            reviewer_fn=reviewer_fn,
            background_reviews=background_reviews,
            config_path=config_path,
            now=now,
        )
        reaped.extend(recover_paused_completions(
            self, quotas=effective_quotas, reviewer_fn=reviewer_fn, background_reviews=background_reviews,
            config_path=config_path, now=now))
        from .landing_recovery import recover_landing_reviews
        reaped.extend(recover_landing_reviews(
            self, quotas=effective_quotas, reviewer_fn=reviewer_fn, background_reviews=background_reviews,
            config_path=config_path, now=now))

        from .steward import run_steward_sweep

        steward_outcomes = run_steward_sweep(
            self,
            quotas=effective_quotas,
            now=now,
        )

        if config_path is not None and self.config.reviewer_commands:
            from .duty_officer import should_run_duty_audit
            from .duty_owner import launch as launch_duty_owner

            duty_due, _duty_reason = should_run_duty_audit(self.config, self.store, now=now)
            if duty_due:
                ts_d = time.time() if now is None else now
                d_log = self.config.effective_runs_dir / f"duty-audit-{int(ts_d)}.log"
                d_log.parent.mkdir(parents=True, exist_ok=True)
                with d_log.open("ab") as lf:
                    # The child is reserved as the audit owner in the same transaction that spawns it,
                    # so overlapping ticks cannot start a second audit.
                    launch_duty_owner(
                        self.store,
                        lambda: subprocess.Popen(
                            [
                                sys.executable,
                                "-B",
                                "-m",
                                "factory.cli",
                                "--config",
                                str(config_path),
                                "duty-audit",
                                "--force",
                                "--trigger-reason",
                                _duty_reason,
                            ],
                            cwd=str(Path(__file__).resolve().parent.parent),
                            stdout=lf,
                            stderr=subprocess.STDOUT,
                            start_new_session=True,
                        ),
                        now=ts_d,
                    )

        from .gap_recovery import advance_gap_recovery, has_pending_gap_recovery

        if config_path is not None and self.config.reviewer_commands:
            ts_g = time.time() if now is None else now
            g_started_raw = self.store.get_flag("last_gap_recovery_started_at")
            g_in_flight = False
            if g_started_raw:
                try:
                    g_in_flight = (ts_g - float(g_started_raw)) < 600.0
                except ValueError:
                    g_in_flight = False
            if not g_in_flight and has_pending_gap_recovery(self.store, now=ts_g):
                self.store.set_flag("last_gap_recovery_started_at", str(ts_g), now=ts_g)
                g_log = self.config.effective_runs_dir / f"gap-recovery-{int(ts_g)}.log"
                g_log.parent.mkdir(parents=True, exist_ok=True)
                with g_log.open("ab") as gf:
                    subprocess.Popen(
                        [
                            sys.executable,
                            "-B",
                            "-m",
                            "factory.cli",
                            "--config",
                            str(config_path),
                            "gap-recovery",
                        ],
                        cwd=str(Path(__file__).resolve().parent.parent),
                        stdout=gf,
                        stderr=subprocess.STDOUT,
                        start_new_session=True,
                    )
        else:
            advance_gap_recovery(self, quotas=effective_quotas, now=now)

        from .sleep_mode import run_sleep_cycle, should_spawn_sleep_cycle

        sleep_due, sleep_cycle_id = should_spawn_sleep_cycle(self.store, now=now)
        if sleep_due:
            ts_s = time.time() if now is None else now
            if config_path is not None:
                self.store.set_flag("sleep_cycle_started_at", str(ts_s), now=ts_s)
                s_log = self.config.effective_runs_dir / f"sleep-cycle-{sleep_cycle_id}.log"
                s_log.parent.mkdir(parents=True, exist_ok=True)
                with s_log.open("ab") as sf:
                    subprocess.Popen(
                        [
                            sys.executable,
                            "-B",
                            "-m",
                            "factory.cli",
                            "--config",
                            str(config_path),
                            "run-sleep-cycle",
                            "--cycle-id",
                            sleep_cycle_id,
                        ],
                        cwd=str(Path(__file__).resolve().parent.parent),
                        stdout=sf,
                        stderr=subprocess.STDOUT,
                        start_new_session=True,
                    )
            else:
                run_sleep_cycle(self.config, self.store, cycle_id=sleep_cycle_id, now=ts_s)

        # Pass 3: Dispatch into newly freed slots & pipeline `depends_on` successors onto newly `ready_to_land` items.
        dispatched_ids.extend(
            self._dispatch_eligible_batch(
                quotas=effective_quotas,
                host_overloaded=effective_overloaded,
                explicit_base_sha=base_sha,
                cached_default_base=cached_base,
                now=now,
            )
        )

        # Pass 4: Batch land (`async_land=True` spawns detached `land-batch` session so push-gate never blocks ticks).
        land_outcome: BatchLandOutcome | None = None
        ready_batch = self._select_ready_to_land_batch()
        if ready_batch:
            if async_land and merge_and_gate_fn is None:
                land_outcome = self._spawn_async_land_batch(
                    ready_batch,
                    config_path=config_path,
                    now=now,
                )
            else:
                gate_fn = merge_and_gate_fn or build_real_merge_and_gate_fn(self.config, self.store)
                land_outcome = self.land_ready_batch(merge_and_gate_fn=gate_fn, now=now)
                if land_outcome.landed or land_outcome.gate_exit_code == REBASE_CONFLICT_RC:
                    cached_base.clear()
                    dispatched_ids.extend(
                        self._dispatch_eligible_batch(
                            quotas=effective_quotas,
                            host_overloaded=effective_overloaded,
                            explicit_base_sha=base_sha,
                            cached_default_base=cached_base,
                            now=now,
                        )
                    )

        from .development_plans import launch_observers
        launch_observers(self.config, self.store)

        from .split_review import schedule_split_review
        schedule_split_review(self, config_path=config_path, now=now)

        from .patch_recovery import reconcile_patch_recoveries
        reconcile_patch_recoveries(self.store, self.config.repo_root, now=now)
        from .self_repair import reconcile_self_repair_recoveries
        for rec_out in reconcile_self_repair_recoveries(self.store, now=now):
            if rec_out.get("status") == "recovery_failed":
                self.store.add_inbox_event(
                    category="factory_plumbing",
                    item=str(rec_out.get("item") or "_fleet"),
                    summary=f"Promoted self-repair did not recover {rec_out.get('item')} within timeout",
                    detail=f"self_repair_recoveries #{rec_out.get('id')} timed out awaiting live work.",
                    push_notify=False,
                    now=now,
                )

        from .idle_health import reconcile as reconcile_idle
        reconcile_idle(self.store, now=now, diagnosis_available=bool(config_path and self.config.reviewer_commands))

        # Notification networking runs outside the tick and its lock.
        try:
            from .push import spawn_delivery

            spawn_delivery(self.config, self.store)
        except Exception as push_exc:
            print(f"warning: push launch failed: {type(push_exc).__name__}: {push_exc}", file=sys.stderr, flush=True)

        tick_ts = time.time() if now is None else now
        self.store.set_flag("last_tick_at", str(tick_ts), now=tick_ts)

        return TickSummary(
            reaped=tuple(reaped),
            land_outcome=land_outcome,
            dispatched=tuple(dispatched_ids),
            active_runs=len(self.store.list_active_runs()),
            steward_actions=tuple(steward_outcomes),
        )

    # --- Session-ID Only Stop (`never-script-kill-lists.md`) ---

    def stop_run_by_session_id(
        self,
        run_id: str,
        *,
        sig: int = signal.SIGTERM,
        requeue_item: bool = True,
        now: float | None = None,
    ) -> bool:
        """Stop a running lane strictly by its recorded `setsid` PGID — never by pkill/pgrep."""
        run = self.store.get_run(run_id)
        if run is None or run["status"] != "running":
            return False
        if (self.config.effective_runs_dir / run_id / "exit.json").is_file():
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
        wt_path = self.config.worktrees_root / str(run["worktree_slug"])
        if (wt_path / ".git").exists():
            try:
                from .worker import _git_commit_checked

                subprocess.run(
                    ["git", "-C", str(wt_path), "add", "-A"],
                    capture_output=True,
                    check=False,
                )
                _git_commit_checked(
                    wt_path,
                    f"WIP({run['item']}): checkpoint uncommitted edits before stop",
                )
            except Exception:
                pass
        self.store.finish_run_record(run_id, status="stopped", exit_code=-int(sig), now=now)
        self.store.release_worktree_lock(str(run["worktree_slug"]), run_id=run_id)
        if requeue_item:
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
        cache_write_tokens: int = 0,
        output_tokens: int = 0,
        est_cost_usd: float = 0.0,
        cost_reliable: bool = False,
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
        pool = run.get("pool") or arm_key.rsplit(":", 1)[-1]
        cost_usd = est_cost_usd if est_cost_usd > 0.0 and (pool != "codex" or cost_reliable) else None
        row = self.store.get_item(item_id)
        if row is None:
            raise KeyError(f"unknown item {item_id!r}")

        self.store.release_worktree_lock(slug, run_id=run_id)

        # If a Best-of-2 sibling already reached a terminal/parked state, retire this late run cleanly.
        if row.status in {"ready_to_land", "landed", "parked_score_gap", "parked_for_doug"}:
            self.store.finish_run_record(
                run_id,
                status="stopped",
                exit_code=-int(signal.SIGTERM),
                head_sha=head_sha,
                quota_delta_pct=quota_delta_pct,
                input_tokens=input_tokens,
                cached_tokens=cached_tokens,
                cache_write_tokens=cache_write_tokens,
                output_tokens=output_tokens,
                est_cost_usd=est_cost_usd,
                cost_reliable=cost_reliable,
                now=ts,
            )
            return row.status

        other_active_siblings = [
            str(r["run_id"])
            for r in self.store.list_active_runs()
            if str(r.get("item")) == item_id and str(r.get("run_id")) != run_id
        ]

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
                cache_write_tokens=cache_write_tokens,
                output_tokens=output_tokens,
                est_cost_usd=est_cost_usd,
                cost_reliable=cost_reliable,
                now=ts,
            )
            post = self.router.record_outcome(
                arm_key,
                learning_eligible=self.store.run_in_active_learning_period(run_id),
                clean_land=False,
                zero_penalty=True,
                quota_delta_pct=quota_delta_pct,
                wall_minutes=wall_minutes,
                cost_usd=cost_usd,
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
            # Best-of-2 racing: if a sibling racer is still actively running, let it finish
            # before parking the item or spawning a compiler-gap child.
            if other_active_siblings:
                return "running"
            construct, why, repro, receipt_sha = self._load_score_gap_receipt(
                item_id, score_gap_receipt_path, head_sha or "unknown"
            )
            compiler_item = f"GAP-{item_id}"
            compiler_item = self.store.record_score_gap(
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
                cache_write_tokens=cache_write_tokens,
                output_tokens=output_tokens,
                est_cost_usd=est_cost_usd,
                cost_reliable=cost_reliable,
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
                    cost_reliable=cost_reliable,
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
                # A recovery stop leaves the build reset undone; the item then waits instead of re-queueing.
                reset_refused = self.store.get_item(item_id).status != "queued"
                post = self.router.record_outcome(
                    arm_key,
                    learning_eligible=self.store.run_in_active_learning_period(run_id),
                    clean_land=True,
                    zero_penalty=False,
                    quota_delta_pct=quota_delta_pct,
                    wall_minutes=wall_minutes,
                    cost_usd=cost_usd,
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
                if reset_refused:
                    self.store.update_item_state(item_id, status="paused_diagnosis", now=ts)
                    return "paused_diagnosis"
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
                cache_write_tokens=cache_write_tokens,
                output_tokens=output_tokens,
                est_cost_usd=est_cost_usd,
                cost_reliable=cost_reliable,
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
            for sib_id in other_active_siblings:
                self.stop_run_by_session_id(sib_id, requeue_item=False, now=ts)
            post = self.router.record_outcome(
                arm_key,
                learning_eligible=self.store.run_in_active_learning_period(run_id),
                clean_land=True,
                zero_penalty=False,
                quota_delta_pct=quota_delta_pct,
                wall_minutes=wall_minutes,
                cost_usd=cost_usd,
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
            cost_reliable=cost_reliable,
            now=ts,
        )
        host_signal_abort = exit_code in (137, -15)
        post = self.router.record_outcome(
            arm_key,
            learning_eligible=self.store.run_in_active_learning_period(run_id),
            clean_land=False,
            zero_penalty=host_signal_abort,
            quota_delta_pct=quota_delta_pct,
            wall_minutes=wall_minutes,
            cost_usd=cost_usd,
        )
        self.store.save_bandit_posterior(post, now=ts)
        # If a Best-of-2 sibling racer is still running for this item, keep the item in 'running' until it finishes.
        if other_active_siblings:
            return "running"
        new_failures = row.consecutive_failures + 1
        clustered = [
            other.item
            for other in self.store.list_items()
            if other.item != item_id
            and other.status in {"queued", "running", "paused_diagnosis"}
            and other.last_failure_sig == sig
        ]
        cluster_size = 1 + len(clustered)

        if not row.on_milestone and row.round_count >= row.max_rounds:
            self.store.update_item_state(
                item_id,
                status="paused_diagnosis",
                consecutive_failures=new_failures,
                last_failure_sig=sig,
                diagnosis_note=None,
                park_reason=None,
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
            return "paused_diagnosis"

        trigger = should_invoke_exception_agent(
            exit_code=exit_code,
            consecutive_failures=new_failures,
            diagnosis_threshold=self.config.diagnosis_pause_failures,
            cluster_size=cluster_size,
        )
        if trigger is None:
            if not self.store.update_item_state(
                item_id,
                status="queued",
                consecutive_failures=new_failures,
                last_failure_sig=sig,
                now=ts,
            ):
                return "paused_diagnosis"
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
            if not self.store.update_item_state(
                item_id,
                status="queued",
                consecutive_failures=new_failures,
                last_failure_sig=sig,
                diagnosis_note=f"{decision.diagnosis} | fix: {decision.fix_scope}",
                now=ts,
            ):
                return "paused_diagnosis"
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
            from .proxy import adjudicate_escalation_via_proxy

            p_dec = adjudicate_escalation_via_proxy(
                config=self.config,
                store=self.store,
                router=self.router,
                quotas=None,
                item=row,
                run_id=run_id,
                source_role="exception_handler",
                question=decision.question_for_doug,
                recommendation=decision.recommendation,
                now=ts,
            )
            if p_dec.action == "decide_and_continue":
                if not self.store.update_item_state(
                    item_id,
                    status="queued",
                    consecutive_failures=0,
                    last_failure_sig=sig,
                    park_reason=None,
                    diagnosis_note=f"[Doug's Proxy — unreviewed guess]: {p_dec.decision_made} (Why: {p_dec.why})",
                    now=ts,
                ):
                    return "paused_diagnosis"
                return "queued"
            self.store.update_item_state(
                item_id,
                status="parked_for_doug",
                consecutive_failures=new_failures,
                last_failure_sig=sig,
                park_reason=p_dec.decision_made,
                diagnosis_note=f"[Parked for Doug via agy ({p_dec.reserved_reason})]: {p_dec.decision_made}",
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
            return "parked_for_doug"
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

    @staticmethod
    def _toposort_ready_items(items: list[WorkItemRow]) -> list[WorkItemRow]:
        by_id = {r.item: r for r in items}
        visited: set[str] = set()
        visiting: set[str] = set()
        ordered: list[WorkItemRow] = []

        def _visit(item_id: str) -> None:
            if item_id in visited or item_id in visiting or item_id not in by_id:
                return
            visiting.add(item_id)
            row = by_id[item_id]
            for dep in row.depends_on:
                if dep in by_id:
                    _visit(dep)
            visiting.remove(item_id)
            visited.add(item_id)
            ordered.append(row)

        for r in items:
            _visit(r.item)
        return ordered

    def _select_ready_to_land_batch(self, *, subset: set[str] | None = None,
                                    refusals: dict[str, str] | None = None) -> list[WorkItemRow]:
        all_items = self.store.list_items()
        by_id = {m.item: m for m in all_items}
        from .reviewed_handoffs import admission_allowed
        ready_candidates = [r for r in all_items if r.status == "ready_to_land" and not r.hold_landing
                            and (subset is None or r.item in subset)
                            and admission_allowed(self.store, r.item, landing=True)]
        if not self.is_master_green():
            ready_candidates = [
                r for r in ready_candidates
                if r.tier == 1 and (r.item.upper().startswith("MASTER-") or not r.on_milestone)
            ]

        # Keep known review refusals out of both synchronous and detached
        # batches. The real lander independently requires evidence for every row.
        eligible: list[WorkItemRow] = []
        batch = {r.item for r in ready_candidates}
        for row in ready_candidates:
            check = self.store.check_batch_review(row, self.config.repo_root, batch)
            if check.refusal and (check.review or row.review_verdict):
                detail = check.detail()
                if refusals is not None:
                    refusals[row.item] = detail
                with self.store._conn:
                    self.store.record_landing_refusal_tx(row.item, detail, now=time.time())
            else:
                eligible.append(row)
        # Fixed-point prune so transitive depends_on / atomic_group constraints hold cleanly.
        while True:
            ready_ids = {r.item for r in eligible}
            filtered: list[WorkItemRow] = []
            for r in eligible:
                if r.requires_landed_dependencies and any(
                    by_id.get(dep) is None or by_id[dep].status != "landed" for dep in r.depends_on
                ):
                    continue
                if r.depends_on and any(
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
                filtered.append(r)
            if len(filtered) == len(eligible):
                break
            eligible = filtered
        return self._toposort_ready_items(eligible)

    def _requeue_after_gate_failure(self, item: WorkItemRow, rc: int, *, ts: float) -> None:
        current = self.store.get_item(item.item)
        if current is None or (current.status, current.hold_landing, current.spec_sha256, current.head_sha) != (
                item.status, item.hold_landing, item.spec_sha256, item.head_sha):
            # A hold or other decision made while the gate ran outranks this refusal.
            return
        if rc == REBASE_CONFLICT_RC:
            # Zero-penalty 3-way merge overlap: origin/master moved underneath a clean run.
            self.store.update_item_state(
                item.item,
                status="queued",
                round_count=max(0, item.round_count - 1),
                consecutive_failures=item.consecutive_failures,
                last_failure_sig="rebase_conflict",
                diagnosis_note=(
                    "origin/master advanced with overlapping edits while this run was in flight; "
                    "rebase cleanly onto current origin/master and re-verify."
                ),
                now=ts,
            )
            return
        gate_tail = ""
        runs_dir = self.config.effective_runs_dir
        if runs_dir.is_dir():
            cand_logs = sorted(
                runs_dir.glob(f"land-{item.item}-*.log"),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            if cand_logs and cand_logs[0].stat().st_mtime >= ts:
                try:
                    lines = cand_logs[0].read_text(encoding="utf-8", errors="replace").strip().splitlines()
                    gate_tail = "\n".join(lines[-25:])[-2200:]
                except OSError:
                    gate_tail = ""
        diag_note = f"[push-gate failed (rc={rc})]\n{gate_tail}" if gate_tail else item.diagnosis_note
        new_fails = item.consecutive_failures + 1
        next_status = "paused_diagnosis" if new_fails >= self.config.diagnosis_pause_failures else "queued"
        self.store.mark_latest_succeeded_run_failed(
            item.item,
            f"gate_rc:{rc}",
            now=ts,
        )
        self.store.update_item_state(
            item.item,
            status=next_status,
            consecutive_failures=new_fails,
            last_failure_sig=f"gate_rc:{rc}",
            diagnosis_note=diag_note,
            now=ts,
        )

    def land_ready_batch(
        self,
        *,
        merge_and_gate_fn: Callable[[list[WorkItemRow]], tuple[int, str | None, list[str], int, int]],
        now: float | None = None,
    ) -> BatchLandOutcome:
        """Batch-merge ready items onto one candidate, run push-gate once, and record metrics."""
        ts = time.time() if now is None else now
        refusals = {}
        ready = self._select_ready_to_land_batch(refusals=refusals)
        if not ready:
            if refusals:
                return BatchLandOutcome(False, tuple(refusals), None, 0, str(LandingReviewRefusal(refusals)))
            return BatchLandOutcome(
                landed=False,
                items=(),
                candidate_sha=None,
                gate_exit_code=0,
                reason="no eligible ready_to_land items",
            )

        names = tuple(r.item for r in ready)
        if landing_capacity_blocked(self.config, self.store):
            return BatchLandOutcome(False, names, None, 0, "landing waits for disk capacity")

        while True:
            t0 = time.monotonic()
            try:
                gate_rc, pushed_sha, changed_paths, score_loc, rust_loc = merge_and_gate_fn(ready)
                break
            except LandingReviewRefusal as exc:
                # No gate ran. Recompute the dependency closure and atomic groups
                # over a strictly smaller set, without retrying the refused items.
                remaining = set(names).difference(exc.refusals)
                ready = self._select_ready_to_land_batch(subset=remaining)
                if not ready or len(ready) >= len(names):
                    return BatchLandOutcome(False, names, None, 0, str(exc))
                names = tuple(r.item for r in ready)
            except LandingDiskRefusal as exc:
                return BatchLandOutcome(False, names, None, exc.gate_exit_code, str(exc))
            except LandingEligibilityRefusal as exc:
                # No item is penalized; the next tick selects again from current state.
                return BatchLandOutcome(False, names, None, 1, str(exc))
        gate_wait_min = max(0.01, (time.monotonic() - t0) / 60.0)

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
                batch_ids = {r.item for r in ready}
                for unit in units:
                    if any(
                        dep in batch_ids and dep not in landed_items
                        for u_item in unit
                        for dep in u_item.depends_on
                    ):
                        continue
                    s_t0 = time.monotonic()
                    try:
                        s_rc, s_sha, s_paths, s_score, s_rust = merge_and_gate_fn(unit)
                    except LandingDiskRefusal as exc:
                        if landed_items:
                            break
                        return BatchLandOutcome(False, names, None, exc.gate_exit_code, str(exc))
                    except LandingEligibilityRefusal:
                        last_rc = 1
                        continue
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
                            self._requeue_after_gate_failure(u_item, s_rc, ts=ts)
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
                self._requeue_after_gate_failure(r, gate_rc, ts=ts)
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
        from .completion_handoffs import register_design
        register_design(self.store, row.item, now=now)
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
        slug = row.item.lower().replace(".", "-")
        wt_path = self.config.worktrees_root / slug
        if (wt_path / ".git").exists():
            try:
                subprocess.run(
                    ["git", "-C", str(self.config.repo_root), "worktree", "remove", "--force", str(wt_path)],
                    capture_output=True,
                    check=False,
                    timeout=30,
                )
            except Exception:
                pass
