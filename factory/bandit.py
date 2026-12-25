"""Card-based routing. Historical posteriors are retained for reporting only."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import math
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
    "factory_repair",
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
    "factory_repair": "build",
    "cross_crate_plumbing": "build",
    "compiler_k3_core": "build",
    "diff_review": "diff_review",
    "diagnosis": "diagnosis",
}

# These levels describe the work. A card's ceiling is independent of reasoning effort.
FOCUSED, MIDDLE, STRONGEST = 1, 2, 3
LEVEL_NAMES = {FOCUSED: "focused", MIDDLE: "middle", STRONGEST: "strongest"}
PREFERRED_MODEL = {STRONGEST: "astra", MIDDLE: "neon"}
STRONGEST_TASKS = frozenset({
    "architectural_design", "compiler_k3_core", "design_review", "review_chair", "diagnosis",
})
EFFORT_ORDER = ("xhigh", "high", "medium", "low")


def task_level(task_class: str) -> int:
    task_class = normalize_melody_class(task_class)
    if task_class == "mechanical_sync":
        return FOCUSED
    if task_class in STRONGEST_TASKS:
        return STRONGEST
    return MIDDLE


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
        supported_efforts=("low", "medium", "high", "xhigh"),
        ceiling_tier=1,
        effort_quota_priors={"low": 0.4, "medium": 0.7, "high": 1.1},
        input_usd_per_mtok=0.40,
        cached_input_usd_per_mtok=0.10,
        output_usd_per_mtok=1.60,
        summary="Focused visual understanding and computer use",
    ),
    ModelCardSpec(
        pool="codex",
        model="sol",
        supported_efforts=("low", "medium", "high", "xhigh", "max"),
        ceiling_tier=2,
        effort_quota_priors={"low": 0.6, "medium": 1.2, "high": 2.0, "xhigh": 3.2, "max": 4.5},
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
        summary="Frontier model for demanding systems reasoning, design, and cold review",
    ),
    # Anthropic / Claude (Anthropic Model & Effort Docs)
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
        supported_efforts=("low", "medium", "high", "xhigh"),
        ceiling_tier=2,
        effort_quota_priors={"low": 0.8, "medium": 1.4, "high": 2.4, "xhigh": 3.6},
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
        supported_efforts=("high", "xhigh"),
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
    # Google / Gemini via Pi (`pi` CLI / Google AI Ultra)
    ModelCardSpec(
        pool="pi",
        model="hydrogen",
        supported_efforts=("high",),
        ceiling_tier=1,
        effort_quota_priors={"high": 0.6},
        input_usd_per_mtok=0.30,
        cached_input_usd_per_mtok=0.075,
        output_usd_per_mtok=2.50,
        summary="Flash workhorse via Pi for scoped plan drafts, first-pass diagnosis, unit tests, and UI scaffolding",
    ),
    ModelCardSpec(
        pool="pi",
        model="neon",
        supported_efforts=("medium", "high", "xhigh"),
        ceiling_tier=2,
        effort_quota_priors={"medium": 1.2, "high": 2.0, "xhigh": 3.2},
        input_usd_per_mtok=1.25,
        cached_input_usd_per_mtok=0.31,
        output_usd_per_mtok=10.00,
        summary="Standard multi-step feature and cross-module implementation via Pi",
    ),
    ModelCardSpec(
        pool="pi",
        model="carbon",
        supported_efforts=("medium", "high"),
        ceiling_tier=3,
        effort_quota_priors={"medium": 1.8, "high": 3.0},
        input_usd_per_mtok=2.50,
        cached_input_usd_per_mtok=0.625,
        output_usd_per_mtok=15.00,
        summary="Deep multi-file architectural analysis, invariants, and gating review via Pi",
    ),
)

def default_class_routing(cards: tuple[ModelCardSpec, ...] | list[ModelCardSpec]) -> dict[str, tuple[str, ...]]:
    """Expand the cards for existing per-class telemetry. No per-class model menus."""
    choices = []
    for card in cards:
        effort = next((e for e in EFFORT_ORDER if e in card.supported_efforts), None)
        if effort is None:
            raise ValueError(f"{card.card_key} has no supported effort at or below xhigh")
        choices.append((card.ceiling_tier, f"{card.card_key}:{effort}"))
    return {cls: tuple(key for tier, key in choices if tier >= task_level(cls))
            for cls in MELODY_CLASSES}


DEFAULT_CLASS_ROUTING = default_class_routing(DEFAULT_MODEL_CARDS)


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
    def headroom(self) -> float:
        # Preserve the pool floor on both windows, including net weekly capacity.
        floor = 0.0 if self.cancelling else max(0.0, self.reserve_pct)
        weekly = self.weekly_remaining_pct if self.weekly_remaining_pct is not None else 100.0
        return min(self.remaining_pct, weekly) - floor

    @property
    def exhausted(self) -> bool:
        return self.headroom <= 0.0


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
    if not (m5 or mw):
        raise ValueError("quota command did not report a usage window")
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
    r"(?:resets?\s+(?:in|after)|try\s+again\s+in|retry\s+(?:in|after))\s*"
    r"(?:(\d+)\s*d(?:ays?)?\s*)?(?:(\d+)\s*h(?:ours?|rs?)?\s*)?"
    r"(?:(\d+)\s*m(?:in(?:ute)?s?)?(?!s)\s*)?(?:(\d+(?:\.\d+)?)\s*ms\b\s*)?"
    r"(?:(\d+(?:\.\d+)?)\s*s(?:ec(?:ond)?s?)?)?",
    re.IGNORECASE,
)
_RETRY_DELAY_RE = re.compile(
    r'"?retry_?delay"?\s*[:=]\s*"?(?:(\d+)\s*h(?:ours?|rs?)?\s*)?'
    r"(?:(\d+)\s*m(?:in(?:ute)?s?)?(?!s)\s*)?(\d+(?:\.\d+)?)\s*(ms|s(?:ec(?:ond)?s?)?)?\"?",
    re.IGNORECASE,
)
_CAL_RESET_RE = re.compile(
    r"resets?\s+([A-Za-z]{3,9})\s+(\d{1,2})(?:,\s*|\s+)(\d{1,2})(?::(\d{2}))?\s*(am|pm)?(?:\s*\(([^)]+)\))?",
    re.IGNORECASE,
)
_MODEL_REPLY_KEYS: frozenset[str] = frozenset({"verdict", "upheld", "timeline", "split_slices"})
_STATUS_429_TOKENS: frozenset[str] = frozenset({
    "resource_exhausted", "rate_limit_error", "rate_limit_exceeded", "usage_limit_reached",
})
_AGY_ERROR_PREFIX_RE = re.compile(
    r"^(?:\[?\d{4}-\d{2}-\d{2}[T ][0-9:.+-]+Z?\]?\s+)?(?:(?:ERROR|FATAL)\s*[:\-]?\s*)?"
    r"\[?AGY_ERROR\]?(?:\s*[:\-]\s*|\s+|$)",
    re.IGNORECASE,
)
_ERROR_FIELD_429_RE = re.compile(
    r"(?:\busage_limit_reached\b|\brate_limit_(?:error|exceeded)\b|\bresource_exhausted\b"
    r"|\bindividual\s+quota\s+reached\b|\bquota\s+exceeded\b|\bexhausted\s+your\s+(?:quota|capacity)\b"
    r"|\bhit\s+your\s+[^\n]{0,80}?\blimit\b|\bhttp[/ ]?(?:1\.[01]|2)?\s*429\b|\b429\s+too\s+many\s+requests\b"
    r"|\(code\s*[:=]?\s*429\)"
    r"|\b(?:api_error_status|error_code|status_code|http_status|unexpected\s+status|api\s+error|status|code)\s*[:= ]\s*429\b)",
    re.IGNORECASE,
)
_QUOTED_OR_CODE_SPAN_RE = re.compile(r"`[^`\n]*`|\"[^\"\n]*\"|(?<![A-Za-z0-9])'[^'\n]*'(?![A-Za-z0-9])")
_FILE_LINE_DIAG_RE = re.compile(r"^[A-Za-z0-9_./-]+:\d+:")
_CLI_TS_PREFIX = r"^(?:\[?\d{4}-\d{2}-\d{2}[T ][0-9:.+-]+Z?\]?\s+)?(?:(?:⚠|✕|✖|❌)\s*)?"
_PLAIN_CLI_ERROR_PREFIX_RE = re.compile(
    _CLI_TS_PREFIX
    + r"(?:\[?AGY_ERROR\]?(?:\s*[:\-]|\s+)"
    + r"|(?:(?:fatal|stream|api|cli|gemini(?:\s+cli)?|codex|claude)\s+error|error|fatal"
    + r"|[A-Za-z0-9_.]*(?:Error|Exception|Exhausted))\s*(?:\([^)\n]*\)\s*)?[:\-]"
    + r"|(?:is_error|api_error|api_error_status|status|error_code)\s*="
    + r"|(?:request|api\s+request|turn)\s+failed\b)",
    re.IGNORECASE,
)
_PLAIN_CLI_DIRECT_429_RE = re.compile(
    _CLI_TS_PREFIX
    + r"(?:RESOURCE_EXHAUSTED\b|Individual\s+quota\s+reached\b|Quota\s+exceeded\b"
    + r"|(?:You(?:'ve|\s+have)\s+)?hit\s+your\s+[^\n]{0,80}?\blimit\b"
    + r"|HTTP[/ ]?(?:1\.[01]|2)?\s*429\b|429\s+Too\s+Many\s+Requests\b"
    + r"|(?:usage_limit_reached|rate_limit_error|rate_limit_exceeded)\b)",
    re.IGNORECASE,
)
_PROSE_QUOTE_INTRO_RE = re.compile(r"^[A-Z][A-Za-z0-9 ,()'\"_-]{2,80}:\s*$")


def _is_model_reply_dict(obj: dict[str, Any]) -> bool:
    return any(k in obj for k in _MODEL_REPLY_KEYS) or (
        "action" in obj and ("diagnosis" in obj or "decision_made" in obj)
    )


def _is_cli_error_dict(obj: dict[str, Any], *, agy_error: bool = False) -> bool:
    if _is_model_reply_dict(obj):
        return False
    status_up = str(obj.get("status") or "").strip().upper()
    type_low = str(obj.get("type") or "").strip().lower()
    err_val = obj.get("error")
    if (
        agy_error
        or obj.get("is_error") is True
        or status_up in {"ERROR", "RESOURCE_EXHAUSTED"}
        or type_low in {"error", "turn.failed"}
        or obj.get("error_code") in (429, "429")
        or obj.get("api_error_status") in (429, "429")
        or (isinstance(err_val, dict) and bool(err_val))
    ):
        return True
    return (
        isinstance(err_val, str)
        and bool(err_val.strip())
        and status_up not in {"OK", "SUCCESS"}
        and obj.get("is_error") is not False
        and set(obj.keys()) <= {"error", "message", "code", "status", "details", "error_code", "type"}
    )


def _parse_retry_delay_value(val: Any) -> float | None:
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return float(val) if float(val) > 0 else None
    if isinstance(val, dict) and ("seconds" in val or "nanos" in val):
        try:
            secs = float(val.get("seconds") or 0.0) + float(val.get("nanos") or 0.0) / 1_000_000_000.0
            return secs if secs > 0 else None
        except (TypeError, ValueError):
            return None
    if isinstance(val, str) and val.strip():
        m = re.fullmatch(r"(?:(\d+)\s*h\s*)?(?:(\d+)\s*m(?!s)\s*)?(?:(\d+(?:\.\d+)?)\s*(ms|s)?)?", val.strip(), re.I)
        if m and any(m.groups()):
            num, unit = float(m.group(3) or 0.0), (m.group(4) or "s").lower()
            total = int(m.group(1) or 0) * 3600.0 + int(m.group(2) or 0) * 60.0 + (num / 1000.0 if unit == "ms" else num)
            return total if total > 0 else None
    return None


def _is_plain_cli_429_line(raw_line: str) -> bool:
    s = raw_line.strip()
    if not s or s[0] in "+->#*|" or s.startswith(("diff --git ", "@@ ", "index ")) or _FILE_LINE_DIAG_RE.match(s):
        return False
    unquoted = _QUOTED_OR_CODE_SPAN_RE.sub(" ", s).strip()
    if not unquoted:
        return False
    return bool(
        _PLAIN_CLI_DIRECT_429_RE.match(unquoted)
        or (_PLAIN_CLI_ERROR_PREFIX_RE.match(unquoted) and _ERROR_FIELD_429_RE.search(unquoted))
    )


def _has_dict_429_code(d: dict[str, Any]) -> bool:
    if str(d.get("status") or "").strip().upper() == "RESOURCE_EXHAUSTED":
        return True
    if str(d.get("type") or "").strip().lower() in _STATUS_429_TOKENS:
        return True
    for k in ("error_code", "api_error_status", "code", "status_code", "http_status"):
        cv = d.get(k)
        if cv in (429, "429") or (isinstance(cv, str) and cv.strip().lower() in _STATUS_429_TOKENS):
            return True
    return False


def _extract_429_from_error_dict(
    obj: dict[str, Any], *, agy_error: bool = False,
) -> tuple[bool, list[str], float | None]:
    """Inspect a CLI error dict for 429/quota signals without scanning model response/verdict fields."""
    if not _is_cli_error_dict(obj, agy_error=agy_error):
        return (False, [], None)
    matched = _has_dict_429_code(obj)
    diag_texts: list[str] = []
    explicit_delay: float | None = None

    def _collect_delay(d: dict[str, Any]) -> None:
        nonlocal explicit_delay
        for k in ("retryDelay", "retry_delay", "retry_after_sec", "retry_after"):
            if k in d and explicit_delay is None:
                explicit_delay = _parse_retry_delay_value(d[k])
        if "retry_after_ms" in d and explicit_delay is None:
            try:
                if float(d["retry_after_ms"]) > 0:
                    explicit_delay = float(d["retry_after_ms"]) / 1000.0
            except (TypeError, ValueError):
                pass

    def _inspect_details(details: Any) -> None:
        nonlocal matched
        if isinstance(details, str) and details.strip():
            diag_texts.append(details)
        elif isinstance(details, list):
            for item in details:
                if isinstance(item, str) and item.strip():
                    diag_texts.append(item)
                elif isinstance(item, dict):
                    _collect_delay(item)
                    for dk in ("reason", "message", "detail", "description", "@type", "type"):
                        dv = item.get(dk)
                        if isinstance(dv, str) and dv.strip():
                            diag_texts.append(dv)
                            if any(t in dv.upper() for t in ("RESOURCE_EXHAUSTED", "RATE_LIMIT", "QUOTAFAILURE", "QUOTA_EXCEEDED")):
                                matched = True

    _collect_delay(obj)
    err_val = obj.get("error")
    if isinstance(err_val, dict):
        _collect_delay(err_val)
        matched = matched or _has_dict_429_code(err_val)
        for ek in ("message", "error", "detail", "reason"):
            if isinstance(err_val.get(ek), str) and err_val[ek].strip():
                diag_texts.append(err_val[ek])
        _inspect_details(err_val.get("details"))
    elif isinstance(err_val, str) and err_val.strip():
        diag_texts.append(err_val)

    for key in ("message", "error_message", "detail", "reason", "terminal_reason", "api_error"):
        if isinstance(obj.get(key), str) and obj[key].strip():
            diag_texts.append(obj[key])
    _inspect_details(obj.get("details"))

    if obj.get("is_error") is True and isinstance(obj.get("result"), str) and "response" not in obj and obj["result"].strip():
        diag_texts.append(obj["result"])

    status_up = str(obj.get("status") or "").strip().upper()
    if not diag_texts and status_up in {"ERROR", "RESOURCE_EXHAUSTED"} and isinstance(obj.get("response"), str):
        resp_s = obj["response"].strip()
        if len(resp_s) < 400 and "\n" not in resp_s and "{" not in resp_s and _is_plain_cli_429_line(resp_s):
            diag_texts.append(resp_s)

    if any(_ERROR_FIELD_429_RE.search(seg) for seg in diag_texts):
        matched = True
    return (matched, diag_texts, explicit_delay)


def _try_parse_multiline_json(lines: list[str], start: int, first_json_str: str) -> tuple[dict[str, Any] | None, int]:
    if first_json_str.endswith("}"):
        try:
            parsed = json.loads(first_json_str)
            if isinstance(parsed, dict):
                return parsed, start + 1
        except json.JSONDecodeError:
            pass
    acc = [first_json_str]
    for j in range(start + 1, min(len(lines), start + 120)):
        acc.append(lines[j])
        if lines[j].rstrip().endswith("}"):
            try:
                parsed = json.loads("\n".join(acc))
                if isinstance(parsed, dict):
                    return parsed, j + 1
            except json.JSONDecodeError:
                continue
    return None, start + 1


def _scan_cli_errors(text: str) -> tuple[bool, bool, list[str], float | None]:
    """Return `(saw_outer_cli_error, matched_429, diag_segments, explicit_delay)`."""
    stripped = text.strip()
    if not stripped:
        return (False, False, [], None)
    if stripped.startswith("{") and stripped.endswith("}"):
        try:
            single = json.loads(stripped)
        except json.JSONDecodeError:
            single = None
        if isinstance(single, dict):
            if not _is_cli_error_dict(single):
                return (False, False, [], None)
            ok, segs, delay = _extract_429_from_error_dict(single)
            return (True, ok, segs, delay)

    active_lines: list[str] = []
    in_fence = False
    for ln in text.splitlines():
        if ln.lstrip().startswith(("```", "~~~")):
            in_fence = not in_fence
            continue
        if not in_fence:
            active_lines.append(ln)

    saw_cli_err = matched_429 = saw_verdict_reply = prose_after_verdict = quoted_next = False
    diag_segments: list[str] = []
    explicit_delay: float | None = None
    i = 0
    while i < len(active_lines):
        s = active_lines[i].strip()
        if not s:
            i += 1
            continue
        suppressed = quoted_next or (saw_verdict_reply and prose_after_verdict)
        m_agy = _AGY_ERROR_PREFIX_RE.match(s)
        if m_agy and not suppressed:
            saw_cli_err = True
            rest = s[m_agy.end():].strip()
            if rest.startswith("{"):
                obj, nxt = _try_parse_multiline_json(active_lines, i, rest)
                if obj is not None:
                    ok, segs, delay = _extract_429_from_error_dict(obj, agy_error=True)
                    if ok:
                        matched_429 = True
                        diag_segments.extend(segs)
                        explicit_delay = explicit_delay if explicit_delay is not None else delay
                    i = nxt
                    continue
            if _is_plain_cli_429_line(s):
                matched_429 = True
                diag_segments.append(s)
            i += 1
            continue
        if s.startswith("{"):
            obj, nxt = _try_parse_multiline_json(active_lines, i, s)
            if obj is not None:
                if "verdict" in obj or "upheld" in obj:
                    saw_verdict_reply = True
                elif not suppressed and _is_cli_error_dict(obj):
                    saw_cli_err = True
                    ok, segs, delay = _extract_429_from_error_dict(obj)
                    if ok:
                        matched_429 = True
                        diag_segments.extend(segs)
                        explicit_delay = explicit_delay if explicit_delay is not None else delay
                quoted_next = False
                i = nxt
                continue
        if not suppressed and _is_plain_cli_429_line(s):
            matched_429 = True
            diag_segments.append(s)
            quoted_next = False
        else:
            if saw_verdict_reply:
                prose_after_verdict = True
            quoted_next = bool(_PROSE_QUOTE_INTRO_RE.match(s) and not _PLAIN_CLI_ERROR_PREFIX_RE.match(s))
        i += 1
    return (saw_cli_err, matched_429, diag_segments, explicit_delay)


def is_cli_error_output(raw_text: str) -> bool:
    """Return True if `raw_text` is an outer CLI error envelope or contains unquoted AGY_ERROR diagnostics."""
    return _scan_cli_errors(raw_text)[0]


def _extract_cooldown_duration(segments: list[str], explicit_delay: float | None, ts: float) -> float:
    if explicit_delay is not None and explicit_delay > 0:
        return max(60.0, min(7 * 86400.0, explicit_delay))
    joined = "\n".join(segments)
    rd_m = _RETRY_DELAY_RE.search(joined)
    if rd_m:
        num, unit = float(rd_m.group(3) or 0.0), (rd_m.group(4) or "s").lower()
        total = int(rd_m.group(1) or 0) * 3600.0 + int(rd_m.group(2) or 0) * 60.0 + (num / 1000.0 if unit.startswith("ms") else num)
        if total > 0:
            return max(60.0, min(7 * 86400.0, total))
    rel_m = _REL_RESET_RE.search(joined)
    if rel_m and any(rel_m.groups()):
        total = (
            int(rel_m.group(1) or 0) * 86400.0
            + int(rel_m.group(2) or 0) * 3600.0
            + int(rel_m.group(3) or 0) * 60.0
            + float(rel_m.group(4) or 0.0) / 1000.0
            + float(rel_m.group(5) or 0.0)
        )
        if total > 0:
            return max(60.0, min(7 * 86400.0, total))
    cal_m = _CAL_RESET_RE.search(joined)
    if cal_m:
        from datetime import datetime, timezone
        from zoneinfo import ZoneInfo

        month = _MONTH_MAP.get(cal_m.group(1)[:3].lower())
        day, hour, minute = int(cal_m.group(2)), int(cal_m.group(3)), int(cal_m.group(4) or 0)
        ampm, tz_name = (cal_m.group(5) or "").lower(), (cal_m.group(6) or "").strip()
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


def parse_429_cooldown_seconds(text: str, *, now: float | None = None) -> float | None:
    """Return cooldown duration in seconds when CLI output indicates a 429 / quota limit, else `None`."""
    ts = time.time() if now is None else float(now)
    _, matched_429, segs, delay = _scan_cli_errors(text)
    return _extract_cooldown_duration(segs, delay, ts) if matched_429 else None


@dataclass(frozen=True)
class ArmSpec:
    task_class: str  # Melody task class (e.g. "score_ui", "single_module_rust", "compiler_k3_core", "diff_review")
    model: str  # e.g. "hydrogen", "neon", "carbon", "terra", "sol", "astra", "haiku", "sonnet", "fable"
    effort: str  # e.g. "low", "medium", "high", "xhigh", "max"
    pool: str  # e.g. "codex", "claude", "agy"
    tier: int  # Maximum work level supported by the model.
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
      3. Upward pruning: `card.ceiling_tier >= task_level(melody_class)`.
    """
    cards_by_key = {card.card_key: card for card in model_cards}
    routing = default_class_routing(model_cards) if class_routing is None else class_routing
    built: list[ArmSpec] = []
    for melody_class, specs in routing.items():
        min_tier = task_level(melody_class)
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
            # Legacy explicit menus can restrict eligibility, never raise a card ceiling.
            arm_tier = card.ceiling_tier if explicit_tier is None else min(explicit_tier, card.ceiling_tier)
            if arm_tier < min_tier:
                continue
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
            raise ValueError(f"no model card for {arm.pool}:{arm.model}")
        if arm.effort not in card.supported_efforts:
            raise ValueError(
                f"model card {arm.pool}:{arm.model} does not advertise effort={arm.effort!r} "
                f"(supported: {list(card.supported_efforts)})"
            )
        norm_cls = normalize_melody_class(arm.task_class)
        min_tier = task_level(norm_cls)
        if arm.tier > card.ceiling_tier or min(arm.tier, card.ceiling_tier) < min_tier:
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
    mode: str
    level: str = ""
    reason: str = ""


class BanditRouter:
    """Deterministic selector with a separate historical ledger for telemetry."""

    def __init__(
        self,
        arms: list[ArmSpec] | tuple[ArmSpec, ...] = DEFAULT_ARMS,
    ) -> None:
        self._lock = threading.RLock()
        self._cooled_models: set[str] = set()
        self.posteriors: dict[str, ArmPosterior] = {
            arm.arm_key: ArmPosterior(
                arm=arm,
                ewma_quota_pct=max(0.1, arm.quota_prior_pct),
                ewma_cost_usd=max(0.005, arm.cost_prior_usd),
            )
            for arm in arms
        }
        # Historical evidence remains reportable, but only configuration (or an
        # explicit registration) grants permission to route new work to an arm.
        self._configured_arms = {arm.arm_key: arm for arm in arms}

    def register_arm(self, arm: ArmSpec) -> None:
        with self._lock:
            post = self.posteriors.setdefault(
                arm.arm_key,
                ArmPosterior(
                    arm=arm,
                    ewma_quota_pct=max(0.1, arm.quota_prior_pct),
                    ewma_cost_usd=max(0.005, arm.cost_prior_usd),
                ),
            )
            post.arm = arm
            self._configured_arms[arm.arm_key] = arm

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
            passes = float(row.get("passes") or 0.0)
            failures = float(row.get("failures") or 0.0)
            obs = int(math.ceil(passes + failures))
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

    def set_model_cooldowns(self, cooled: set[str] | frozenset[str]) -> None:
        with self._lock:
            self._cooled_models = set(cooled)

    def mark_model_cooled_down(self, pool: str, model: str) -> None:
        with self._lock:
            self._cooled_models.add(f"{pool}:{model}")

    def cooled_models(self) -> frozenset[str]:
        with self._lock:
            return frozenset(self._cooled_models)

    def has_available_arm(self, task_class: str, quotas: dict[str, PoolQuotaSnapshot], **filters: Any) -> bool:
        return self.choose(task_class, quotas, **filters) is not None

    def select_arm(self, task_class: str, quotas: dict[str, PoolQuotaSnapshot], **filters: Any) -> RoutingChoice:
        choice = self.choose(task_class, quotas, **filters)
        if choice is None:
            raise RuntimeError(f"no eligible model with available capacity for {task_class!r}")
        return choice

    def choose(
        self,
        task_class: str,
        quotas: dict[str, PoolQuotaSnapshot],
        *,
        level: int | None = None,
        exclude_pools: set[str] | frozenset[str] = frozenset(),
        allowed_pools: set[str] | frozenset[str] | None = None,
        avoid_arm_keys: set[str] | frozenset[str] | None = None,
        avoid_models: set[str] | frozenset[str] = frozenset(),
        avoid_pools: tuple[set[str], ...] = (),
        tried: set[str] | frozenset[str] = frozenset(),
        saturated_pools: set[str] | frozenset[str] = frozenset(),
        auth_failed_pools: set[str] | frozenset[str] = frozenset(),
        blockers: set[str] | None = None,
        round_number: int = 1,
        optimize_wall_time: bool = False,
    ) -> RoutingChoice | None:
        """Availability, dispatch and failover use identical eligibility and ordering.

        Round and serial status do not change model preferences or effort.
        """
        with self._lock:
            arms = self._configured_arms.values()
            cls = task_class if any(a.task_class == task_class for a in arms) else normalize_melody_class(task_class)
            required = max(task_level(cls), level or FOCUSED)
            preferred = PREFERRED_MODEL.get(required)
            ranked = []
            for arm in arms:
                if arm.task_class != cls or arm.tier < required:
                    continue
                model_key = f"{arm.pool}:{arm.model}"
                snap = quotas.get(arm.pool)
                reason = None
                if arm.pool in exclude_pools or (allowed_pools is not None and arm.pool not in allowed_pools):
                    continue
                if arm.pool in auth_failed_pools:
                    reason = f"{arm.pool} CLI needs sign-in"
                elif arm.pool in saturated_pools:
                    reason = f"{arm.pool} has no open slots"
                elif model_key in self._cooled_models or model_key in tried:
                    reason = f"{model_key} is cooling down"
                elif quotas and snap is None:
                    reason = f"{arm.pool} has no quota reading"
                elif snap and snap.exhausted:
                    reason = f"{arm.pool} has no usable quota"
                if reason:
                    if blockers is not None:
                        blockers.add(reason)
                    continue
                # Recent role timeouts outrank vendor diversity, but leave
                # every otherwise qualified fallback in the ranking.
                rank = (
                    model_key in avoid_models,
                    tuple(arm.pool in group for group in avoid_pools),
                    bool(avoid_arm_keys and arm.arm_key in avoid_arm_keys),
                    not (snap.cancelling if snap else False),
                    arm.model != preferred,
                    -(snap.headroom if snap else 0.0),
                    arm.tier,
                    EFFORT_ORDER.index(arm.effort) if arm.effort in EFFORT_ORDER else len(EFFORT_ORDER),
                    arm.cost_prior_usd,
                    arm.arm_key,
                )
                ranked.append((rank, arm))
            if not ranked:
                if blockers is not None and not blockers:
                    blockers.add(f"no compatible runner for {LEVEL_NAMES[required]} work")
                return None
            _, arm = min(ranked, key=lambda pair: pair[0])
            reason = "preferred" if arm.model == preferred else "capacity"
            level_name = LEVEL_NAMES[required]
            return RoutingChoice(arm, f"{level_name}_{reason}", level_name, reason)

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
