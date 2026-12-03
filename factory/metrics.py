"""5-metric landing/exit ledger, 10-run canary, Factory Error Budget, and SQLite ROI telemetry (#8).

Tracks per-landing/exit:
  1. `first_pass` (bool -> rolling `first_pass_rate`)
  2. `spec_to_land_min`
  3. `gate_wait_min`
  4. `score_vs_rust_loc` (`score_loc_delta`, `rust_loc_delta`)
  5. `score_gap_count` (cumulative and window count)

Also computes directly from SQLite tables (`phase_spans`, `reviews`, `bandit_posteriors`,
`work_items`, `metrics_ledger`):
  - Failure-scaled milestone ETA (`raw_hours / effective_pass_rate + gate_overhead`)
  - Structured adversarial review rejection breakdown (`workaround`, `stub_or_mock`, etc.)
  - Wall-clock bottleneck % split across phases
  - Per-arm `(model, effort, pool)` ROI (`clean_landings_per_1pct_quota`)
"""

from __future__ import annotations

from dataclasses import dataclass, field
import math
import statistics
from typing import Any

from .bandit import normalize_melody_class

PROCESS_SURFACE_PREFIXES: tuple[str, ...] = (
    "CLAUDE.md",
    "AGENTS.md",
    "docs/codex-claude-parity.md",
    "docs/agent-routing.md",
    "docs/agents/",
    "dev/coordination/codex/",
    "dev/scripts/",
    "dev/hooks/",
    "factory/",
    "dev/factory/",
)

REJECTION_REASON_BUCKETS: tuple[str, ...] = (
    "workaround",
    "overengineering",
    "stub_or_mock",
    "language_violation",
    "unverified_claim",
    "bug",
)


def touches_process_surface(changed_paths: list[str] | tuple[str, ...]) -> bool:
    for path in changed_paths:
        for prefix in PROCESS_SURFACE_PREFIXES:
            if prefix.endswith("/"):
                if path.startswith(prefix):
                    return True
            elif path == prefix:
                return True
    return False


@dataclass(frozen=True)
class RunMetricRecord:
    run_id: str
    item: str
    outcome: str  # "landed", "failed", "score_gap"
    first_pass: bool
    spec_to_land_min: float | None
    gate_wait_min: float | None
    score_loc_delta: int
    rust_loc_delta: int
    is_score_gap: bool
    canary_epoch_sha: str | None = None


@dataclass(frozen=True)
class MetricsSnapshot:
    window_size: int
    gradable_count: int
    first_pass_rate: float
    median_spec_to_land_min: float
    median_gate_wait_min: float
    score_loc_delta_sum: int
    rust_loc_delta_sum: int
    score_gap_count: int
    master_green: bool


@dataclass(frozen=True)
class BudgetAllocation:
    total_slots: int
    product_slots: int
    factory_repair_slots: int
    within_budget: bool
    tripped_reasons: tuple[str, ...]


@dataclass(frozen=True)
class CanaryReport:
    epoch_sha: str
    canary_runs: int
    baseline_runs: int
    complete: bool
    regressed: bool
    reasons: tuple[str, ...]
    canary_first_pass_rate: float
    baseline_first_pass_rate: float
    canary_median_gate_wait_min: float
    baseline_median_gate_wait_min: float


@dataclass(frozen=True)
class PhaseShare:
    phase: str
    total_sec: float
    share_pct: float
    span_count: int


@dataclass(frozen=True)
class ArmRoiRow:
    arm_key: str
    task_class: str
    model: str
    effort: str
    pool: str
    tier: int
    observations: int
    measured_pass_rate: float
    posterior_pass_rate: float
    ewma_quota_pct: float
    ewma_wall_min: float
    clean_landings_per_1pct_quota: float
    ewma_cost_usd: float = 0.25
    has_measured_cost: bool = False
    clean_passes_per_usd: float = 0.0


@dataclass(frozen=True)
class QuantifiedTelemetry:
    remaining_milestone_items: int
    raw_milestone_hours: float
    effective_pass_rate: float
    pass_rate_uses_prior: bool
    scaled_milestone_eta_hours: float
    total_reviews: int
    approved_reviews: int
    rejected_reviews: int
    rejection_counts: dict[str, int]
    rejection_rates_pct: dict[str, float]
    phase_breakdown: tuple[PhaseShare, ...]
    arm_roi: tuple[ArmRoiRow, ...]
    roi_by_class: dict[str, tuple[ArmRoiRow, ...]] = field(default_factory=dict)
    untested_candidates_by_class: dict[str, int] = field(default_factory=dict)
    class_calibration: tuple[dict[str, Any], ...] = ()


class MetricsLedger:
    """Computes rolling snapshots, canary comparisons, and error-budget slot splits."""

    def __init__(
        self,
        *,
        first_pass_min: float = 0.70,
        median_gate_wait_max_min: float = 15.0,
    ) -> None:
        self.first_pass_min = first_pass_min
        self.median_gate_wait_max_min = median_gate_wait_max_min

    def summarize(
        self,
        records: list[RunMetricRecord],
        *,
        master_green: bool = True,
        window: int = 20,
    ) -> MetricsSnapshot:
        recent = records[-window:] if window > 0 else list(records)
        gradable = [r for r in recent if not r.is_score_gap]
        if gradable:
            first_pass_rate = sum(1 for r in gradable if r.first_pass) / len(gradable)
        else:
            first_pass_rate = 1.0

        spec_mins = [r.spec_to_land_min for r in recent if r.spec_to_land_min is not None]
        gate_mins = [r.gate_wait_min for r in recent if r.gate_wait_min is not None]

        return MetricsSnapshot(
            window_size=len(recent),
            gradable_count=len(gradable),
            first_pass_rate=first_pass_rate,
            median_spec_to_land_min=float(statistics.median(spec_mins)) if spec_mins else 0.0,
            median_gate_wait_min=float(statistics.median(gate_mins)) if gate_mins else 0.0,
            score_loc_delta_sum=sum(r.score_loc_delta for r in recent),
            rust_loc_delta_sum=sum(r.rust_loc_delta for r in recent),
            score_gap_count=sum(1 for r in recent if r.is_score_gap),
            master_green=master_green,
        )

    def allocate_slots(self, total_slots: int, snapshot: MetricsSnapshot) -> BudgetAllocation:
        if total_slots <= 0:
            return BudgetAllocation(
                total_slots=0,
                product_slots=0,
                factory_repair_slots=0,
                within_budget=snapshot.master_green,
                tripped_reasons=() if snapshot.master_green else ("master_red",),
            )
        reasons: list[str] = []
        if not snapshot.master_green:
            reasons.append("master_red")
        if snapshot.gradable_count >= 3 and snapshot.first_pass_rate < self.first_pass_min:
            reasons.append(
                f"first_pass_rate={snapshot.first_pass_rate:.2f}<{self.first_pass_min:.2f}"
            )
        if (
            snapshot.window_size >= 3
            and snapshot.median_gate_wait_min > self.median_gate_wait_max_min
        ):
            reasons.append(
                f"median_gate_wait_min={snapshot.median_gate_wait_min:.1f}>{self.median_gate_wait_max_min:.1f}"
            )

        if not reasons:
            return BudgetAllocation(
                total_slots=total_slots,
                product_slots=total_slots,
                factory_repair_slots=0,
                within_budget=True,
                tripped_reasons=(),
            )

        severe = (not snapshot.master_green) or len(reasons) >= 2
        divert = 2 if (severe and total_slots >= 6) else 1
        divert = min(divert, max(1, total_slots - 1)) if total_slots > 1 else 1
        return BudgetAllocation(
            total_slots=total_slots,
            product_slots=total_slots - divert,
            factory_repair_slots=divert,
            within_budget=False,
            tripped_reasons=tuple(reasons),
        )

    def evaluate_canary(
        self,
        all_records: list[RunMetricRecord],
        epoch_sha: str,
        *,
        canary_target: int = 10,
        prior_window: int = 20,
    ) -> CanaryReport:
        first_idx = next(
            (idx for idx, rec in enumerate(all_records) if rec.canary_epoch_sha == epoch_sha),
            None,
        )
        if first_idx is None:
            return CanaryReport(
                epoch_sha=epoch_sha,
                canary_runs=0,
                baseline_runs=0,
                complete=False,
                regressed=False,
                reasons=(),
                canary_first_pass_rate=1.0,
                baseline_first_pass_rate=1.0,
                canary_median_gate_wait_min=0.0,
                baseline_median_gate_wait_min=0.0,
            )

        baseline_slice = all_records[max(0, first_idx - prior_window) : first_idx]
        canary_slice = [
            rec for rec in all_records[first_idx:] if rec.canary_epoch_sha == epoch_sha
        ][:canary_target]

        base_snap = self.summarize(baseline_slice, window=prior_window)
        canary_snap = self.summarize(canary_slice, window=canary_target)
        complete = len(canary_slice) >= canary_target
        reasons: list[str] = []

        if complete and len(baseline_slice) >= 5:
            if canary_snap.first_pass_rate + 0.15 < base_snap.first_pass_rate:
                reasons.append(
                    f"canary first_pass_rate dropped {base_snap.first_pass_rate:.2f} -> {canary_snap.first_pass_rate:.2f}"
                )
            if (
                canary_snap.median_gate_wait_min > base_snap.median_gate_wait_min + 5.0
                and canary_snap.median_gate_wait_min > self.median_gate_wait_max_min
            ):
                reasons.append(
                    f"canary median_gate_wait_min rose {base_snap.median_gate_wait_min:.1f}m -> {canary_snap.median_gate_wait_min:.1f}m"
                )

        return CanaryReport(
            epoch_sha=epoch_sha,
            canary_runs=len(canary_slice),
            baseline_runs=len(baseline_slice),
            complete=complete,
            regressed=bool(reasons),
            reasons=tuple(reasons),
            canary_first_pass_rate=canary_snap.first_pass_rate,
            baseline_first_pass_rate=base_snap.first_pass_rate,
            canary_median_gate_wait_min=canary_snap.median_gate_wait_min,
            baseline_median_gate_wait_min=base_snap.median_gate_wait_min,
        )


def compute_quantified_telemetry(
    *,
    snapshot: MetricsSnapshot,
    milestone_items: list[dict[str, Any]],
    reviews: list[dict[str, Any]],
    phase_spans: list[dict[str, Any]],
    posteriors: list[Any],
    class_calibration: list[dict[str, Any]] | None = None,
) -> QuantifiedTelemetry:
    """Compute honest failure-scaled ETA, workaround rejection rates, phase % split, and model ROI."""
    rem_count = len(milestone_items)
    raw_hours = sum(max(0.0, float(m.get("estimated_hours", 1.0))) for m in milestone_items)
    uses_prior = snapshot.gradable_count == 0
    raw_rate = 0.70 if uses_prior else snapshot.first_pass_rate
    effective_rate = max(0.25, min(1.0, raw_rate))
    expected_batches = math.ceil(rem_count / 3.0) if rem_count > 0 else 0
    gate_hours = expected_batches * (snapshot.median_gate_wait_min / 60.0)
    scaled_eta = (raw_hours / effective_rate + gate_hours) if rem_count > 0 else 0.0

    total_rev = len(reviews)
    approved_rev = sum(1 for r in reviews if r.get("verdict") == "approve")
    rejected_rev = sum(1 for r in reviews if r.get("verdict") == "reject")
    rej_counts = {reason: 0 for reason in REJECTION_REASON_BUCKETS}
    for r in reviews:
        reason = str(r.get("rejection_reason", "none"))
        if reason in rej_counts:
            rej_counts[reason] += 1
    rej_rates = {
        reason: round((count * 100.0 / total_rev), 1) if total_rev > 0 else 0.0
        for reason, count in rej_counts.items()
    }

    by_phase_sec: dict[str, float] = {}
    by_phase_cnt: dict[str, int] = {}
    for sp in phase_spans:
        ph = str(sp.get("phase", "unknown"))
        dur = max(0.0, float(sp.get("duration_sec", 0.0)))
        by_phase_sec[ph] = by_phase_sec.get(ph, 0.0) + dur
        by_phase_cnt[ph] = by_phase_cnt.get(ph, 0) + 1
    total_phase_sec = sum(by_phase_sec.values())
    phase_rows = tuple(
        PhaseShare(
            phase=ph,
            total_sec=round(sec, 2),
            share_pct=round((sec * 100.0 / total_phase_sec), 1) if total_phase_sec > 0.0 else 0.0,
            span_count=by_phase_cnt[ph],
        )
        for ph, sec in sorted(by_phase_sec.items(), key=lambda kv: (-kv[1], kv[0]))
    )

    roi_rows: list[ArmRoiRow] = []
    by_class_lists: dict[str, list[ArmRoiRow]] = {}
    untested_by_class: dict[str, int] = {}

    for post in posteriors:
        cls_name = normalize_melody_class(post.arm.task_class)
        if post.observations <= 0:
            untested_by_class[cls_name] = untested_by_class.get(cls_name, 0) + 1
            continue
        denom = post.alpha + post.beta
        mean_pass = (post.alpha / denom) if denom > 0 else 0.5
        empirical_pass = max(0.0, min(1.0, (post.alpha - 2.0) / float(post.observations)))
        roi = empirical_pass / max(post.ewma_quota_pct, 0.1)
        cost_usd = float(getattr(post, "ewma_cost_usd", 0.25))
        has_meas = bool(getattr(post, "has_measured_cost", False))
        passes_per_usd = empirical_pass / max(cost_usd, 0.02)
        row_obj = ArmRoiRow(
            arm_key=post.arm.arm_key,
            task_class=cls_name,
            model=post.arm.model,
            effort=post.arm.effort,
            pool=post.arm.pool,
            tier=post.arm.tier,
            observations=post.observations,
            measured_pass_rate=round(empirical_pass, 3),
            posterior_pass_rate=round(mean_pass, 3),
            ewma_quota_pct=round(post.ewma_quota_pct, 2),
            ewma_wall_min=round(post.ewma_wall_min, 1),
            clean_landings_per_1pct_quota=round(roi, 3),
            ewma_cost_usd=round(cost_usd, 2),
            has_measured_cost=has_meas,
            clean_passes_per_usd=round(passes_per_usd, 2),
        )
        roi_rows.append(row_obj)
        by_class_lists.setdefault(cls_name, []).append(row_obj)

    roi_rows.sort(key=lambda r: (r.task_class, -r.clean_passes_per_usd, -r.measured_pass_rate, r.arm_key))
    roi_by_class = {
        cls_name: tuple(sorted(rows, key=lambda r: (-r.clean_passes_per_usd, -r.measured_pass_rate, r.arm_key)))
        for cls_name, rows in sorted(by_class_lists.items())
    }

    return QuantifiedTelemetry(
        remaining_milestone_items=rem_count,
        raw_milestone_hours=round(raw_hours, 2),
        effective_pass_rate=round(effective_rate, 3),
        pass_rate_uses_prior=uses_prior,
        scaled_milestone_eta_hours=round(scaled_eta, 2),
        total_reviews=total_rev,
        approved_reviews=approved_rev,
        rejected_reviews=rejected_rev,
        rejection_counts=rej_counts,
        rejection_rates_pct=rej_rates,
        phase_breakdown=phase_rows,
        arm_roi=tuple(roi_rows),
        roi_by_class=roi_by_class,
        untested_candidates_by_class=dict(sorted(untested_by_class.items())),
        class_calibration=tuple(class_calibration or ()),
    )
