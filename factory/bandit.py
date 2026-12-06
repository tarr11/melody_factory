"""Model-card-driven, quota-aware Thompson-sampling router over (melody_class, model, effort, pool) (#9).

Key properties:
  - Separates Melody task classes (`MELODY_CLASSES` across design, design_review, build,
    diff_review, and diagnosis) from vendor model-card capability profiles (`ModelCardSpec`).
  - Mechanically enforces upward model-card ceilings (never routes small/fast models above
    what their vendor card advertises),
    while allowing strong models at `low`/`medium` effort (`astra+low`, `fable+low`) to compete
    in lighter classes when minimal thinking tokens burn less quota.
  - Derives live pass-rate and quota-burn posteriors directly from SQLite `runs` (`GROUP BY`
    `melody_class, pool, model, effort`) with zero stale cache rebuilds.
  - Explores least-tested eligible models on every round, balancing distinct-item
    coverage before effort coverage; retries retain all eligible candidates.
  - Zero penalty on `SCORE_GAP` (`exit 42`) or host signal aborts (`137`, `-15`).
"""

from __future__ import annotations

from dataclasses import dataclass, field
import math
import random
import re
import threading
import time
from typing import Any

FORBIDDEN_MODELS: frozenset[str] = frozenset()

MELODY_CLASSES: tuple[str, ...] = (
    # Design & pre-code verification stages
    "scoped_spec_draft",
    "architectural_design",
    "design_review",
    "review_chair",
    "product_proxy",
    # Build stages (classified from approved design + spec)
    "mechanical_sync",
    "score_ui",
    "score_workflow",
    "single_module_rust",
    "cross_crate_plumbing",
    "compiler_k3_core",
    # Post-code verification & exception stages
    "diff_review",
    "diagnosis",
)

MELODY_CLASS_SET: frozenset[str] = frozenset(MELODY_CLASSES)

MELODY_CLASS_STAGE: dict[str, str] = {
    "scoped_spec_draft": "design",
    "architectural_design": "design",
    "design_review": "design_review",
    "review_chair": "review_chair",
    "product_proxy": "product_proxy",
    "mechanical_sync": "build",
    "score_ui": "build",
    "score_workflow": "build",
    "single_module_rust": "build",
    "cross_crate_plumbing": "build",
    "compiler_k3_core": "build",
    "diff_review": "diff_review",
    "diagnosis": "diagnosis",
}

# Minimum model-card ceiling_tier required to be eligible for each Melody task class.
# Enforces upward pruning: tier-1 mini/fast models (terra, haiku, hydrogen) can never
# be configured onto tier-2/tier-3 multi-crate, compiler/K3, or adversarial review classes.
MELODY_CLASS_MIN_MODEL_TIER: dict[str, int] = {
    "scoped_spec_draft": 1,
    "architectural_design": 2,
    "design_review": 2,
    "review_chair": 2,
    "product_proxy": 2,
    "mechanical_sync": 1,
    "score_ui": 1,
    "score_workflow": 2,
    "single_module_rust": 1,
    "cross_crate_plumbing": 2,
    "compiler_k3_core": 2,
    "diff_review": 2,
    "diagnosis": 1,
}

LEGACY_CLASS_ALIASES: dict[str, str] = {
    "standard": "single_module_rust",
    "compiler_rust": "compiler_k3_core",
    "score_app": "score_workflow",
    "review": "diff_review",
}


def normalize_melody_class(task_class: str) -> str:
    cleaned = (task_class or "").strip()
    if not cleaned:
        return "single_module_rust"
    return LEGACY_CLASS_ALIASES.get(cleaned, cleaned)


@dataclass(frozen=True)
class ModelCardSpec:
    """Vendor model-card capability ceiling and supported reasoning-effort knobs."""

    pool: str
    model: str
    supported_efforts: tuple[str, ...]
    ceiling_tier: int  # 1 = focused/mini/flash, 2 = everyday/multi-component, 3 = frontier systems/review
    effort_quota_priors: dict[str, float] = field(default_factory=dict)
    input_usd_per_mtok: float = 2.50
    cached_input_usd_per_mtok: float = 0.25
    output_usd_per_mtok: float = 12.00
    summary: str = ""

    def __post_init__(self) -> None:
        if self.model.lower() in FORBIDDEN_MODELS:
            raise ValueError(f"model {self.model!r} is forbidden")
        if self.ceiling_tier not in (1, 2, 3):
            raise ValueError(f"ceiling_tier must be 1, 2, or 3 (got {self.ceiling_tier})")
        if not self.supported_efforts:
            raise ValueError(f"model card {self.pool}:{self.model} must list supported_efforts")

    @property
    def card_key(self) -> str:
        return f"{self.pool}:{self.model}"

    def quota_prior_for(self, effort: str) -> float:
        return float(self.effort_quota_priors.get(effort, 2.0))

    def compute_cost_usd(
        self,
        *,
        uncached_input_tokens: int,
        cached_tokens: int,
        output_tokens: int,
    ) -> float:
        cost = (
            max(0, int(uncached_input_tokens)) * self.input_usd_per_mtok
            + max(0, int(cached_tokens)) * self.cached_input_usd_per_mtok
            + max(0, int(output_tokens)) * self.output_usd_per_mtok
        ) / 1_000_000.0
        return round(cost, 6)

    def cost_prior_usd_for(self, effort: str) -> float:
        out_mtok = {
            "low": 0.005,
            "medium": 0.012,
            "high": 0.025,
            "xhigh": 0.045,
            "max": 0.075,
        }.get(effort, 0.020)
        return round(
            0.03 * self.input_usd_per_mtok
            + 0.12 * self.cached_input_usd_per_mtok
            + out_mtok * self.output_usd_per_mtok,
            4,
        )


DEFAULT_MODEL_CARDS: tuple[ModelCardSpec, ...] = (
    # OpenAI / Codex (`models_cache.json` + OpenAI Reasoning Guide)
    ModelCardSpec(
        pool="codex",
        model="terra",
        supported_efforts=("low", "medium", "high"),
        ceiling_tier=1,
        effort_quota_priors={"low": 0.4, "medium": 0.7, "high": 1.1},
        input_usd_per_mtok=0.40,
        cached_input_usd_per_mtok=0.10,
        output_usd_per_mtok=1.60,
        summary="Mini model for focused, mechanical edits and formatting",
    ),
    ModelCardSpec(
        pool="codex",
        model="sol",
        supported_efforts=("low", "medium", "high", "xhigh"),
        ceiling_tier=2,
        effort_quota_priors={"low": 0.6, "medium": 1.2, "high": 2.0, "xhigh": 3.2},
        input_usd_per_mtok=1.50,
        cached_input_usd_per_mtok=0.375,
        output_usd_per_mtok=6.00,
        summary="Everyday coding and multi-component engineering across effort tiers",
    ),
    ModelCardSpec(
        pool="codex",
        model="astra",
        supported_efforts=("low", "medium", "high", "xhigh", "max"),
        ceiling_tier=3,
        effort_quota_priors={"low": 0.9, "medium": 1.6, "high": 2.8, "xhigh": 4.2, "max": 6.0},
        input_usd_per_mtok=2.50,
        cached_input_usd_per_mtok=0.625,
        output_usd_per_mtok=15.00,
        summary="Frontier model for demanding systems reasoning, design, and cold review (default effort: low)",
    ),
    # Anthropic / Claude (Anthropic Model & Effort Docs; `fable` replaces `opus`)
    ModelCardSpec(
        pool="claude",
        model="haiku",
        supported_efforts=("low", "medium", "high"),
        ceiling_tier=1,
        effort_quota_priors={"low": 0.3, "medium": 0.5, "high": 0.9},
        input_usd_per_mtok=0.80,
        cached_input_usd_per_mtok=0.08,
        output_usd_per_mtok=4.00,
        summary="Fastest tier for classification, extraction, and mechanical edits",
    ),
    ModelCardSpec(
        pool="claude",
        model="sonnet",
        supported_efforts=("low", "medium", "high"),
        ceiling_tier=2,
        effort_quota_priors={"low": 0.8, "medium": 1.4, "high": 2.4},
        input_usd_per_mtok=3.00,
        cached_input_usd_per_mtok=0.30,
        output_usd_per_mtok=15.00,
        summary="Balanced everyday software engineering and multi-module coding",
    ),
    ModelCardSpec(
        pool="claude",
        model="opus",
        supported_efforts=("low", "medium", "high", "xhigh", "max"),
        ceiling_tier=3,
        effort_quota_priors={"low": 0.9, "medium": 1.6, "high": 2.6, "xhigh": 3.8, "max": 5.2},
        input_usd_per_mtok=5.00,
        cached_input_usd_per_mtok=0.50,
        output_usd_per_mtok=25.00,
        summary="Cost-efficient high-capability Claude model ($5/$25 MTok) across engineering, design, and review",
    ),
    ModelCardSpec(
        pool="claude",
        model="fable",
        supported_efforts=("low", "medium", "high", "xhigh", "max"),
        ceiling_tier=3,
        effort_quota_priors={"low": 1.2, "medium": 2.2, "high": 3.8, "xhigh": 5.5, "max": 7.5},
        input_usd_per_mtok=15.00,
        cached_input_usd_per_mtok=1.50,
        output_usd_per_mtok=75.00,
        summary="Frontier Claude model for architectural design, deep invariants, diagnosis, and cold review",
    ),
    # Google / Gemini (`agy` CLI + Gemini Thinking Guide)
    ModelCardSpec(
        pool="agy",
        model="hydrogen",
        supported_efforts=("high",),
        ceiling_tier=1,
        effort_quota_priors={"high": 0.6},
        input_usd_per_mtok=0.30,
        cached_input_usd_per_mtok=0.075,
        output_usd_per_mtok=2.50,
        summary="Flash workhorse for scoped plan drafts, first-pass diagnosis, unit tests, and UI scaffolding",
    ),
    ModelCardSpec(
        pool="agy",
        model="neon",
        supported_efforts=("medium", "high", "xhigh"),
        ceiling_tier=2,
        effort_quota_priors={"medium": 1.2, "high": 2.0, "xhigh": 3.2},
        input_usd_per_mtok=1.25,
        cached_input_usd_per_mtok=0.31,
        output_usd_per_mtok=10.00,
        summary="Standard multi-step feature and cross-module implementation",
    ),
    ModelCardSpec(
        pool="agy",
        model="carbon",
        supported_efforts=("medium", "high"),
        ceiling_tier=3,
        effort_quota_priors={"medium": 1.8, "high": 3.0},
        input_usd_per_mtok=2.50,
        cached_input_usd_per_mtok=0.625,
        output_usd_per_mtok=15.00,
        summary="Deep multi-file architectural analysis, invariants, and gating review",
    ),
)

# Canonical Melody class -> eligible `pool:model:effort` candidates (with optional `:tier` override).
# Tier 1 = cheap/low-effort discovery candidate, Tier 2 = workhorse for the class, Tier 3 = frontier candidate (not a retry restriction).
DEFAULT_CLASS_ROUTING: dict[str, tuple[str, ...]] = {
    "scoped_spec_draft": (
        "codex:terra:low:1",
        "claude:haiku:medium:1",
        "agy:hydrogen:high:1",
        "codex:sol:low:1",
        "codex:astra:low:1",
        "claude:opus:low:1",
        "codex:sol:medium:2",
        "claude:sonnet:medium:2",
        "claude:opus:medium:2",
        "agy:neon:medium:2",
        "codex:astra:high:3",
        "claude:opus:high:3",
        "claude:fable:high:3",
    ),
    "architectural_design": (
        "codex:sol:high:1",
        "claude:sonnet:high:1",
        "agy:neon:high:1",
        "codex:astra:medium:1",
        "claude:opus:medium:1",
        "claude:fable:medium:1",
        "agy:carbon:medium:1",
        "claude:opus:high:2",
        "claude:fable:high:2",
        "codex:astra:high:2",
        "agy:carbon:high:2",
        "claude:opus:xhigh:3",
        "claude:fable:xhigh:3",
        "codex:astra:xhigh:3",
    ),
    "design_review": (
        "codex:sol:high:2",
        "claude:sonnet:high:2",
        "agy:neon:high:2",
        "claude:opus:high:2",
        "claude:fable:high:2",
        "codex:astra:high:2",
        "agy:carbon:high:2",
        "claude:opus:xhigh:3",
        "claude:fable:xhigh:3",
        "codex:astra:xhigh:3",
    ),
    "review_chair": (
        "codex:sol:high:2",
        "claude:sonnet:high:2",
        "agy:neon:high:2",
        "claude:opus:high:2",
        "claude:fable:high:2",
        "codex:astra:high:2",
        "agy:carbon:high:2",
        "claude:opus:xhigh:3",
        "claude:fable:xhigh:3",
        "codex:astra:xhigh:3",
    ),
    "product_proxy": (
        "codex:sol:high:2",
        "claude:sonnet:high:2",
        "agy:neon:high:2",
        "claude:opus:high:2",
        "claude:fable:high:2",
        "codex:astra:high:2",
        "agy:carbon:high:2",
        "claude:opus:xhigh:3",
        "claude:fable:xhigh:3",
        "codex:astra:xhigh:3",
    ),
    "mechanical_sync": (
        "codex:terra:low:1",
        "codex:terra:medium:1",
        "claude:haiku:medium:1",
        "agy:hydrogen:high:1",
        "codex:sol:low:2",
        "codex:astra:low:2",
        "claude:opus:low:2",
        "claude:fable:low:2",
        "codex:sol:medium:3",
        "claude:sonnet:medium:3",
        "claude:opus:medium:3",
    ),
    "score_ui": (
        "codex:terra:low:1",
        "claude:haiku:medium:1",
        "agy:hydrogen:high:1",
        "codex:sol:low:1",
        "codex:astra:low:1",
        "claude:opus:low:1",
        "claude:fable:low:1",
        "codex:sol:medium:2",
        "claude:sonnet:medium:2",
        "claude:opus:medium:2",
        "agy:neon:high:2",
        "claude:opus:high:3",
        "claude:fable:high:3",
        "codex:astra:high:3",
    ),
    "score_workflow": (
        "codex:sol:medium:1",
        "claude:sonnet:medium:1",
        "claude:opus:low:1",
        "codex:astra:low:1",
        "claude:fable:low:1",
        "agy:neon:high:2",
        "codex:sol:high:2",
        "claude:sonnet:high:2",
        "claude:opus:high:2",
        "claude:opus:xhigh:3",
        "claude:fable:high:3",
        "codex:astra:high:3",
    ),
    "single_module_rust": (
        "codex:terra:low:1",
        "codex:terra:medium:1",
        "claude:haiku:medium:1",
        "agy:hydrogen:high:1",
        "codex:sol:low:1",
        "codex:astra:low:1",
        "claude:opus:low:1",
        "claude:fable:low:1",
        "codex:sol:medium:2",
        "claude:sonnet:medium:2",
        "claude:opus:medium:2",
        "agy:neon:medium:2",
        "codex:astra:medium:2",
        "claude:opus:high:3",
        "claude:fable:high:3",
        "codex:astra:high:3",
    ),
    "cross_crate_plumbing": (
        "codex:sol:medium:1",
        "claude:sonnet:medium:1",
        "claude:opus:medium:1",
        "codex:astra:medium:1",
        "claude:fable:medium:1",
        "codex:sol:high:2",
        "claude:sonnet:high:2",
        "claude:opus:high:2",
        "agy:neon:high:2",
        "claude:opus:xhigh:3",
        "claude:fable:high:3",
        "codex:astra:high:3",
    ),
    "compiler_k3_core": (
        "codex:sol:high:1",
        "claude:sonnet:high:1",
        "agy:neon:high:1",
        "codex:astra:medium:1",
        "claude:opus:medium:1",
        "claude:fable:medium:1",
        "agy:carbon:medium:1",
        "claude:opus:high:2",
        "claude:fable:high:2",
        "codex:astra:high:2",
        "agy:carbon:high:2",
        "claude:opus:xhigh:3",
        "claude:fable:xhigh:3",
        "codex:astra:xhigh:3",
    ),
    "diff_review": (
        "codex:sol:high:2",
        "claude:sonnet:high:2",
        "agy:neon:high:2",
        "claude:opus:high:2",
        "claude:fable:high:2",
        "codex:astra:high:2",
        "agy:carbon:high:2",
        "claude:opus:xhigh:3",
        "claude:fable:xhigh:3",
        "codex:astra:xhigh:3",
    ),
    "diagnosis": (
        "codex:terra:medium:1",
        "claude:haiku:high:1",
        "agy:hydrogen:high:1",
        "codex:astra:low:1",
        "claude:opus:low:1",
        "claude:fable:low:1",
        "claude:opus:high:2",
        "claude:fable:high:2",
        "codex:astra:high:2",
        "agy:neon:xhigh:2",
        "claude:opus:xhigh:3",
        "claude:fable:xhigh:3",
        "codex:astra:xhigh:3",
    ),
}


@dataclass(frozen=True)
class PoolQuotaSnapshot:
    pool_id: str
    remaining_pct: float  # 0.0 .. 100.0
    hours_until_reset: float
    cancelling: bool = False
    weekly_remaining_pct: float = 100.0
    weekly_hours_until_reset: float = 168.0
    reserve_pct: float = 1.0

    def scarcity_weight(self) -> float:
        if self.cancelling:
            return 0.0
        if self.remaining_pct <= 0.0 or self.weekly_remaining_pct <= 0.0:
            return float("inf")
        short_term = max(0.0, self.hours_until_reset) / max(self.remaining_pct, 1.0)
        weekly = max(0.0, self.weekly_hours_until_reset) / max(self.weekly_remaining_pct * 8.0, 1.0)
        return max(short_term, weekly)

    @property
    def exhausted(self) -> bool:
        floor = 0.0 if self.cancelling else max(0.0, self.reserve_pct)
        return self.remaining_pct <= floor or self.weekly_remaining_pct <= floor


_AGY_5H_RE = re.compile(
    r"5h[^\n]*?([0-9]+(?:\.[0-9]+)?)%\s*(?:used|remaining)?[^\n]*?([0-9]+(?:\.[0-9]+)?)h",
    re.IGNORECASE,
)
_AGY_WEEK_RE = re.compile(
    r"weekly[^\n]*?([0-9]+(?:\.[0-9]+)?)%\s*(?:used|remaining)?[^\n]*?([0-9]+(?:\.[0-9]+)?)h",
    re.IGNORECASE,
)


def parse_agy_usage_text(
    pool_id: str,
    text: str,
    *,
    cancelling: bool = False,
    reserve_pct: float = 1.0,
) -> PoolQuotaSnapshot:
    """Parse `agy /usage` output reporting 5h and weekly usage/remaining percentages."""
    rem_5h = 100.0
    hrs_5h = 5.0
    m5 = _AGY_5H_RE.search(text)
    if m5:
        pct = float(m5.group(1))
        rem_5h = pct if "remaining" in m5.group(0).lower() else max(0.0, 100.0 - pct)
        hrs_5h = float(m5.group(2))

    rem_wk = 100.0
    hrs_wk = 168.0
    mw = _AGY_WEEK_RE.search(text)
    if mw:
        pct = float(mw.group(1))
        rem_wk = pct if "remaining" in mw.group(0).lower() else max(0.0, 100.0 - pct)
        hrs_wk = float(mw.group(2))

    return PoolQuotaSnapshot(
        pool_id=pool_id,
        remaining_pct=rem_5h,
        hours_until_reset=hrs_5h,
        cancelling=cancelling,
        weekly_remaining_pct=rem_wk,
        weekly_hours_until_reset=hrs_wk,
        reserve_pct=reserve_pct,
    )


def parse_codex_usage(
    pool_id: str,
    used_percent: float,
    hours_until_reset: float,
    *,
    weekly_used_percent: float = 0.0,
    weekly_hours_until_reset: float = 168.0,
    cancelling: bool = False,
    reserve_pct: float = 1.0,
) -> PoolQuotaSnapshot:
    return PoolQuotaSnapshot(
        pool_id=pool_id,
        remaining_pct=max(0.0, 100.0 - float(used_percent)),
        hours_until_reset=max(0.0, float(hours_until_reset)),
        cancelling=cancelling,
        weekly_remaining_pct=max(0.0, 100.0 - float(weekly_used_percent)),
        weekly_hours_until_reset=max(0.0, float(weekly_hours_until_reset)),
        reserve_pct=reserve_pct,
    )


_MONTH_MAP: dict[str, int] = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}
_REL_RESET_RE = re.compile(
    r"(?:resets?\s+in|try\s+again\s+in|retry\s+after)\s*"
    r"(?:(\d+)\s*d(?:ays?)?\s*)?(?:(\d+)\s*h(?:ours?|rs?)?\s*)?(?:(\d+)\s*m(?:in(?:ute)?s?)?\s*)?(?:(\d+)\s*s(?:ec(?:ond)?s?)?)?",
    re.IGNORECASE,
)
_CAL_RESET_RE = re.compile(
    r"resets?\s+([A-Za-z]{3,9})\s+(\d{1,2})(?:,\s*|\s+)(\d{1,2})(?::(\d{2}))?\s*(am|pm)?(?:\s*\(([^)]+)\))?",
    re.IGNORECASE,
)


def parse_429_cooldown_seconds(text: str, *, now: float | None = None) -> float | None:
    """Return cooldown duration in seconds when CLI output indicates a 429 / quota limit, else `None`."""
    low = text.lower()
    is_429 = (
        "usage_limit_reached" in low
        or "rate_limit_error" in low
        or '"api_error_status": 429' in low
        or '"api_error_status":429' in low
        or "api_error_status=429" in low
        or "http 429" in low
        or ("hit your " in low and " limit" in low)
    )
    if not is_429:
        return None

    ts = time.time() if now is None else float(now)

    rel_m = _REL_RESET_RE.search(text)
    if rel_m and any(rel_m.groups()):
        days = int(rel_m.group(1) or 0)
        hours = int(rel_m.group(2) or 0)
        mins = int(rel_m.group(3) or 0)
        secs = int(rel_m.group(4) or 0)
        total = days * 86400.0 + hours * 3600.0 + mins * 60.0 + secs
        if total > 0:
            return max(60.0, min(7 * 86400.0, total))

    cal_m = _CAL_RESET_RE.search(text)
    if cal_m:
        from datetime import datetime, timezone
        from zoneinfo import ZoneInfo

        mon_key = cal_m.group(1)[:3].lower()
        month = _MONTH_MAP.get(mon_key)
        day = int(cal_m.group(2))
        hour = int(cal_m.group(3))
        minute = int(cal_m.group(4) or 0)
        ampm = (cal_m.group(5) or "").lower()
        tz_name = (cal_m.group(6) or "").strip()
        if ampm == "pm" and hour < 12:
            hour += 12
        elif ampm == "am" and hour == 12:
            hour = 0
        if month is not None and 0 <= hour <= 23 and 0 <= minute <= 59:
            try:
                tz = ZoneInfo(tz_name) if tz_name else datetime.fromtimestamp(ts).astimezone().tzinfo or timezone.utc
            except Exception:
                tz = timezone.utc
            cur_dt = datetime.fromtimestamp(ts, tz=tz)
            for yr in (cur_dt.year, cur_dt.year + 1):
                try:
                    cand = datetime(yr, month, day, hour, minute, tzinfo=tz)
                except ValueError:
                    continue
                delta = cand.timestamp() - ts
                if delta > -300.0:
                    return max(60.0, min(7 * 86400.0, max(60.0, delta)))

    return 900.0


@dataclass(frozen=True)
class ArmSpec:
    task_class: str  # Melody task class (e.g. "score_ui", "single_module_rust", "compiler_k3_core", "diff_review")
    model: str  # e.g. "hydrogen", "neon", "carbon", "terra", "sol", "astra", "haiku", "sonnet", "fable"
    effort: str  # e.g. "low", "medium", "high", "xhigh", "max"
    pool: str  # e.g. "codex", "claude", "agy"
    tier: int  # within-class role: 1 = cheaper discovery, 2 = workhorse, 3 = frontier candidate
    quota_prior_pct: float = 2.0
    cost_prior_usd: float = 0.25

    def __post_init__(self) -> None:
        if self.model.lower() in FORBIDDEN_MODELS:
            raise ValueError(f"model {self.model!r} is forbidden")

    @property
    def arm_key(self) -> str:
        return f"{self.task_class}:{self.model}:{self.effort}:{self.pool}"


def build_arms_from_model_cards(
    model_cards: tuple[ModelCardSpec, ...] | list[ModelCardSpec] = DEFAULT_MODEL_CARDS,
    class_routing: dict[str, tuple[str, ...] | list[str]] | None = None,
    *,
    allowed_pools: set[str] | frozenset[str] | None = None,
) -> tuple[ArmSpec, ...]:
    """Compile `(melody_class, model, effort, pool)` arms from model cards + routing map.

    Mechanically enforces:
      1. Every referenced `pool:model` exists in `model_cards` (when `allowed_pools` includes `pool`).
      2. Every `effort` is advertised in `card.supported_efforts`.
      3. Upward pruning: `card.ceiling_tier >= MELODY_CLASS_MIN_MODEL_TIER[melody_class]`.
    """
    cards_by_key = {card.card_key: card for card in model_cards}
    routing = DEFAULT_CLASS_ROUTING if class_routing is None else class_routing
    built: list[ArmSpec] = []
    for melody_class, specs in routing.items():
        min_tier = MELODY_CLASS_MIN_MODEL_TIER.get(melody_class, 1)
        for raw in specs:
            parts = [p.strip() for p in str(raw).split(":")]
            if len(parts) not in (3, 4):
                raise ValueError(
                    f"invalid routing spec {raw!r} in class {melody_class!r}; "
                    "expected 'pool:model:effort' or 'pool:model:effort:tier'"
                )
            pool, model, effort = parts[0], parts[1], parts[2]
            explicit_tier = int(parts[3]) if len(parts) == 4 else None
            if allowed_pools is not None and pool not in allowed_pools:
                continue
            card = cards_by_key.get(f"{pool}:{model}")
            if card is None:
                raise ValueError(
                    f"class {melody_class!r} references unadvertised model {pool}:{model} "
                    f"(known cards: {sorted(cards_by_key)})"
                )
            if effort not in card.supported_efforts:
                raise ValueError(
                    f"model card {pool}:{model} does not advertise effort={effort!r} "
                    f"(supported: {list(card.supported_efforts)})"
                )
            if card.ceiling_tier < min_tier:
                raise ValueError(
                    f"upward model-card violation: {pool}:{model} (ceiling_tier={card.ceiling_tier}) "
                    f"cannot be routed to {melody_class!r} (requires ceiling_tier>={min_tier})"
                )
            if explicit_tier is not None:
                arm_tier = explicit_tier
            elif effort == "low" or card.ceiling_tier == 1:
                arm_tier = 1
            elif effort in {"xhigh", "max"} or card.ceiling_tier == 3:
                arm_tier = 3
            else:
                arm_tier = 2
            built.append(
                ArmSpec(
                    task_class=melody_class,
                    model=model,
                    effort=effort,
                    pool=pool,
                    tier=arm_tier,
                    quota_prior_pct=card.quota_prior_for(effort),
                    cost_prior_usd=card.cost_prior_usd_for(effort),
                )
            )
    return tuple(built)


def validate_arms_against_model_cards(
    arms: tuple[ArmSpec, ...] | list[ArmSpec],
    model_cards: tuple[ModelCardSpec, ...] | list[ModelCardSpec] = DEFAULT_MODEL_CARDS,
) -> None:
    """Enforce model-card supported_efforts and upward ceiling_tier on explicit arms."""
    cards_by_key = {card.card_key: card for card in model_cards}
    for arm in arms:
        card = cards_by_key.get(f"{arm.pool}:{arm.model}")
        if card is None:
            continue
        if arm.effort not in card.supported_efforts:
            raise ValueError(
                f"model card {arm.pool}:{arm.model} does not advertise effort={arm.effort!r} "
                f"(supported: {list(card.supported_efforts)})"
            )
        norm_cls = normalize_melody_class(arm.task_class)
        min_tier = MELODY_CLASS_MIN_MODEL_TIER.get(norm_cls, 1)
        if card.ceiling_tier < min_tier:
            raise ValueError(
                f"upward model-card violation: {arm.pool}:{arm.model} (ceiling_tier={card.ceiling_tier}) "
                f"cannot be routed to {arm.task_class!r} (requires ceiling_tier>={min_tier})"
            )


DEFAULT_ARMS: tuple[ArmSpec, ...] = build_arms_from_model_cards(
    DEFAULT_MODEL_CARDS,
    DEFAULT_CLASS_ROUTING,
)


@dataclass
class ArmPosterior:
    arm: ArmSpec
    alpha: float = 2.0
    beta: float = 1.0
    observations: int = 0
    ewma_quota_pct: float = 2.0
    ewma_wall_min: float = 10.0
    ewma_cost_usd: float = 0.25
    has_measured_cost: bool = False


@dataclass(frozen=True)
class RoutingChoice:
    arm: ArmSpec
    mode: str  # "thompson", "explore"; historical records may contain "escalate"
    sampled_score: float
    scarcity_penalty: float


class BanditRouter:
    """Thompson-sampling router balancing clean-landing probability against pool scarcity."""

    def __init__(
        self,
        arms: list[ArmSpec] | tuple[ArmSpec, ...] = DEFAULT_ARMS,
        *,
        explore_rate: float = 0.125,
        cost_scale: float = 0.0,
        token_cost_scale: float = 0.08,
        rng: random.Random | None = None,
    ) -> None:
        if not (0.0 <= explore_rate <= 0.50):
            raise ValueError(f"explore_rate must be in [0.0, 0.5], got {explore_rate}")
        self.explore_rate = explore_rate
        self.cost_scale = cost_scale
        self.token_cost_scale = token_cost_scale
        self._rng = rng or random.Random()
        self._lock = threading.RLock()
        self._cooled_models: set[str] = set()
        self.trial_items: dict[str, set[str]] = {}
        self.posteriors: dict[str, ArmPosterior] = {
            arm.arm_key: ArmPosterior(
                arm=arm,
                ewma_quota_pct=max(0.1, arm.quota_prior_pct),
                ewma_cost_usd=max(0.005, arm.cost_prior_usd),
            )
            for arm in arms
        }

    def register_arm(self, arm: ArmSpec) -> None:
        self.posteriors.setdefault(
            arm.arm_key,
            ArmPosterior(
                arm=arm,
                ewma_quota_pct=max(0.1, arm.quota_prior_pct),
                ewma_cost_usd=max(0.005, arm.cost_prior_usd),
            ),
        )

    def load_posterior(
        self,
        arm: ArmSpec,
        *,
        alpha: float,
        beta: float,
        observations: int,
        ewma_quota_pct: float,
        ewma_wall_min: float,
        ewma_cost_usd: float | None = None,
    ) -> None:
        self.posteriors[arm.arm_key] = ArmPosterior(
            arm=arm,
            alpha=max(0.5, alpha),
            beta=max(0.5, beta),
            observations=max(0, observations),
            ewma_quota_pct=max(0.05, ewma_quota_pct),
            ewma_wall_min=max(0.1, ewma_wall_min),
            ewma_cost_usd=max(0.005, ewma_cost_usd if ewma_cost_usd is not None else arm.cost_prior_usd),
        )

    def hydrate_from_live_rows(self, rows: list[dict[str, Any]]) -> None:
        """Populate posteriors directly from a live SQLite `GROUP BY` over `runs`."""
        for post in self.posteriors.values():
            post.alpha = 2.0
            post.beta = 1.0
            post.observations = 0
            post.ewma_quota_pct = max(0.1, post.arm.quota_prior_pct)
            post.ewma_wall_min = 10.0
            post.ewma_cost_usd = max(0.005, post.arm.cost_prior_usd)
            post.has_measured_cost = False

        cards_by_key = {c.card_key: c for c in DEFAULT_MODEL_CARDS}
        for row in rows:
            raw_cls = str(row.get("melody_class") or "single_module_rust")
            norm_cls = normalize_melody_class(raw_cls)
            model = str(row["model"])
            effort = str(row.get("effort") or "high")
            pool = str(row["pool"])
            passes = int(row.get("passes") or 0)
            failures = int(row.get("failures") or 0)
            obs = passes + failures
            if obs <= 0 and not row.get("avg_cost_usd"):
                continue

            key = f"{norm_cls}:{model}:{effort}:{pool}"
            exact_key = f"{raw_cls}:{model}:{effort}:{pool}"
            target_key = exact_key if exact_key in self.posteriors else key
            if target_key not in self.posteriors:
                # Historical run from an older arm config: preserve visibility in telemetry with model-card cost prior
                card = cards_by_key.get(f"{pool}:{model}")
                c_prior = card.cost_prior_usd_for(effort) if card is not None else 0.25
                synth = ArmSpec(norm_cls, model, effort, pool, tier=2, cost_prior_usd=c_prior)
                self.posteriors[synth.arm_key] = ArmPosterior(arm=synth, ewma_cost_usd=max(0.005, c_prior))
                target_key = synth.arm_key

            post = self.posteriors[target_key]
            post.alpha = 2.0 + float(passes)
            post.beta = 1.0 + float(failures)
            post.observations = obs
            avg_q = row.get("avg_quota_pct")
            if avg_q is not None and float(avg_q) > 0.0:
                post.ewma_quota_pct = max(0.05, float(avg_q))
            avg_m = row.get("avg_wall_min")
            if avg_m is not None and float(avg_m) > 0.0:
                post.ewma_wall_min = max(0.1, float(avg_m))
            avg_c = row.get("avg_cost_usd")
            if avg_c is not None and float(avg_c) > 0.0:
                post.ewma_cost_usd = max(0.005, float(avg_c))
                post.has_measured_cost = True

    def set_trial_items(self, trials: dict[str, set[str]]) -> None:
        """Distinct items attempted, including active runs, independently of reward."""
        with self._lock:
            self.trial_items = trials

    def set_model_cooldowns(self, cooled: set[str] | frozenset[str]) -> None:
        with self._lock:
            self._cooled_models = set(cooled)

    def mark_model_cooled_down(self, pool: str, model: str) -> None:
        with self._lock:
            self._cooled_models.add(f"{pool}:{model}")

    def cooled_models(self) -> frozenset[str]:
        with self._lock:
            return frozenset(self._cooled_models)

    def has_available_arm(
        self,
        task_class: str,
        quotas: dict[str, PoolQuotaSnapshot],
        *,
        exclude_pools: set[str] | frozenset[str] | None = None,
        allowed_pools: set[str] | frozenset[str] | None = None,
    ) -> bool:
        with self._lock:
            return self._has_available_arm_unlocked(
                task_class, quotas, exclude_pools=exclude_pools, allowed_pools=allowed_pools
            )

    def _has_available_arm_unlocked(
        self,
        task_class: str,
        quotas: dict[str, PoolQuotaSnapshot],
        *,
        exclude_pools: set[str] | frozenset[str] | None = None,
        allowed_pools: set[str] | frozenset[str] | None = None,
    ) -> bool:
        blocked = exclude_pools or frozenset()
        has_exact = any(p.arm.task_class == task_class for p in self.posteriors.values())
        effective_class = task_class if has_exact else normalize_melody_class(task_class)
        return any(
            post.arm.task_class == effective_class
            and post.arm.pool not in blocked
            and f"{post.arm.pool}:{post.arm.model}" not in self._cooled_models
            and (allowed_pools is None or post.arm.pool in allowed_pools)
            and not quotas.get(
                post.arm.pool,
                PoolQuotaSnapshot(post.arm.pool, 100.0, 5.0),
            ).exhausted
            for post in self.posteriors.values()
        )

    def select_arm(
        self,
        task_class: str,
        quotas: dict[str, PoolQuotaSnapshot],
        *,
        round_number: int = 1,
        exclude_pools: set[str] | frozenset[str] | None = None,
        allowed_pools: set[str] | frozenset[str] | None = None,
        avoid_arm_keys: set[str] | frozenset[str] | None = None,
    ) -> RoutingChoice:
        with self._lock:
            return self._select_arm_unlocked(
                task_class,
                quotas,
                round_number=round_number,
                exclude_pools=exclude_pools,
                allowed_pools=allowed_pools,
                avoid_arm_keys=avoid_arm_keys,
            )

    def _select_arm_unlocked(
        self,
        task_class: str,
        quotas: dict[str, PoolQuotaSnapshot],
        *,
        round_number: int = 1,
        exclude_pools: set[str] | frozenset[str] | None = None,
        allowed_pools: set[str] | frozenset[str] | None = None,
        avoid_arm_keys: set[str] | frozenset[str] | None = None,
    ) -> RoutingChoice:
        blocked = exclude_pools or frozenset()
        has_exact = any(p.arm.task_class == task_class for p in self.posteriors.values())
        effective_class = task_class if has_exact else normalize_melody_class(task_class)

        candidates = [
            post
            for post in self.posteriors.values()
            if post.arm.task_class == effective_class
            and post.arm.pool not in blocked
            and f"{post.arm.pool}:{post.arm.model}" not in self._cooled_models
            and (allowed_pools is None or post.arm.pool in allowed_pools)
            and not quotas.get(
                post.arm.pool,
                PoolQuotaSnapshot(post.arm.pool, 100.0, 5.0),
            ).exhausted
        ]
        if not candidates:
            raise RuntimeError(
                f"no non-exhausted bandit arms available for task_class={task_class!r} "
                f"(resolved={effective_class!r})"
            )
        if avoid_arm_keys:
            filtered = [p for p in candidates if p.arm.arm_key not in avoid_arm_keys]
            if filtered:
                candidates = filtered

        # Choose models before efforts; retries retain all eligible candidates.
        if self._rng.random() < self.explore_rate:
            families: dict[tuple[str, str], list[ArmPosterior]] = {}
            for post in candidates:
                families.setdefault((post.arm.pool, post.arm.model), []).append(post)
            def coverage(posts: list[ArmPosterior]) -> int:
                return len(set().union(*(self.trial_items.get(p.arm.arm_key, set()) for p in posts)))
            least = min(coverage(posts) for posts in families.values())
            family = self._rng.choice([posts for posts in families.values() if coverage(posts) == least])
            least_arm = min(len(self.trial_items.get(p.arm.arm_key, set())) for p in family)
            post = self._rng.choice([p for p in family if len(self.trial_items.get(p.arm.arm_key, set())) == least_arm])
            return RoutingChoice(post.arm, "explore", post.alpha / (post.alpha + post.beta), 0.0)

        return self._score_and_pick(candidates, quotas, mode="thompson")

    def _score_and_pick(
        self,
        pool_candidates: list[ArmPosterior],
        quotas: dict[str, PoolQuotaSnapshot],
        *,
        mode: str,
    ) -> RoutingChoice:
        best_choice: RoutingChoice | None = None
        best_utility = float("-inf")
        measured_costs = sorted(
            p.ewma_cost_usd for p in pool_candidates if p.has_measured_cost and p.ewma_cost_usd > 0.0
        )
        peer_median_cost = measured_costs[len(measured_costs) // 2] if measured_costs else 0.0
        for post in pool_candidates:
            snap = quotas.get(
                post.arm.pool,
                PoolQuotaSnapshot(post.arm.pool, 100.0, 5.0),
            )
            sampled_prob = self._rng.betavariate(post.alpha, post.beta)
            # Remaining % only gates the 1% reserve (`exhausted`); cost uses pure API-equivalent USD ($1 = $1 across pools).
            # Arms without measured token cost cannot undercut measured peers via cheap priors.
            effective_cost_usd = (
                post.ewma_cost_usd
                if post.has_measured_cost
                else max(post.ewma_cost_usd, peer_median_cost)
            )
            quota_penalty = (self.cost_scale * snap.scarcity_weight() * post.ewma_quota_pct) if self.cost_scale > 0.0 else 0.0
            token_penalty = 0.0 if snap.cancelling else (self.token_cost_scale * math.log1p(max(0.0, effective_cost_usd)))
            cancelling_bonus = 0.12 if snap.cancelling else 0.0
            penalty = quota_penalty + token_penalty
            speed_penalty = 0.002 * min(post.ewma_wall_min, 60.0)
            utility = sampled_prob + cancelling_bonus - penalty - speed_penalty
            if utility > best_utility:
                best_utility = utility
                best_choice = RoutingChoice(
                    arm=post.arm,
                    mode=mode,
                    sampled_score=sampled_prob,
                    scarcity_penalty=penalty,
                )
        if best_choice is None:
            raise RuntimeError("bandit candidate list unexpectedly empty")
        return best_choice

    def record_outcome(
        self,
        arm_key: str,
        *,
        clean_land: bool,
        learning_eligible: bool = True,
        zero_penalty: bool = False,
        quota_delta_pct: float = 0.0,
        wall_minutes: float = 1.0,
        cost_usd: float | None = None,
    ) -> ArmPosterior:
        with self._lock:
            return self._record_outcome_unlocked(
                arm_key,
                clean_land=clean_land,
                learning_eligible=learning_eligible,
                zero_penalty=zero_penalty,
                quota_delta_pct=quota_delta_pct,
                wall_minutes=wall_minutes,
                cost_usd=cost_usd,
            )

    def _record_outcome_unlocked(
        self,
        arm_key: str,
        *,
        clean_land: bool,
        learning_eligible: bool = True,
        zero_penalty: bool = False,
        quota_delta_pct: float = 0.0,
        wall_minutes: float = 1.0,
        cost_usd: float | None = None,
    ) -> ArmPosterior:
        if arm_key not in self.posteriors:
            parts = arm_key.split(":")
            if len(parts) == 4:
                synth = ArmSpec(parts[0], parts[1], parts[2], parts[3], tier=2)
                if not learning_eligible:
                    return ArmPosterior(arm=synth)
                self.posteriors[arm_key] = ArmPosterior(arm=synth)
            else:
                raise KeyError(f"unknown bandit arm: {arm_key}")
        post = self.posteriors[arm_key]
        if not learning_eligible:
            return post
        weight = 0.25
        if quota_delta_pct > 0.0:
            post.ewma_quota_pct = (1.0 - weight) * post.ewma_quota_pct + weight * quota_delta_pct
        elif cost_usd is not None and cost_usd > 0.0:
            # Estimate subscription window burn when coarse integer pool snapshots did not tick
            est_pct = max(0.05, min(15.0, cost_usd * 2.5))
            post.ewma_quota_pct = (1.0 - weight) * post.ewma_quota_pct + weight * est_pct
        if cost_usd is not None and cost_usd > 0.0:
            post.ewma_cost_usd = (1.0 - weight) * post.ewma_cost_usd + weight * max(0.005, cost_usd)
            post.has_measured_cost = True
        post.ewma_wall_min = (1.0 - weight) * post.ewma_wall_min + weight * max(0.1, wall_minutes)
        if not zero_penalty:
            post.observations += 1
            if clean_land:
                post.alpha += 1.0
            else:
                post.beta += 1.0
        return post
