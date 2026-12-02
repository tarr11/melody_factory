"""Stateless exception-only agent hook (#6).

Normal slot-filling and batch landing never invoke an LLM coordinator.
An exception agent is called ONLY on:
  1. `second_failure` (2nd consecutive failure on the same item/path)
  2. `score_gap` (`exit 42` SCORE_GAP receipt)
  3. `shared_cause_cluster` (>= 2 active items failing with the same signature)

The hook parses and validates untrusted JSON output strictly into typed actions
(`RerunAction`, `ParkAction`, `EscalateAction`) and rejects raw shell commands,
kill lists, or unverified cap overrides.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
import json
import re
from typing import Any, Callable

_FORBIDDEN_SHELL_RE = re.compile(r"\b(?:kill|pkill|killall|pgrep|rm\s+-rf)\b")


class ExceptionTrigger(str, Enum):
    SECOND_FAILURE = "second_failure"
    SCORE_GAP = "score_gap"
    SHARED_CAUSE_CLUSTER = "shared_cause_cluster"


@dataclass(frozen=True)
class ExceptionContext:
    trigger: ExceptionTrigger
    item: str
    round_number: int
    consecutive_failures: int
    max_rounds: int
    failure_signature: str
    summary: str
    score_gap_construct: str | None = None
    clustered_items: tuple[str, ...] = ()


@dataclass(frozen=True)
class RerunAction:
    diagnosis: str
    fix_scope: str
    escalate_model: bool = True
    kind: str = "rerun"


@dataclass(frozen=True)
class ParkAction:
    reason: str
    queue_compiler_item: str | None = None
    kind: str = "park"


@dataclass(frozen=True)
class EscalateAction:
    question_for_doug: str
    recommendation: str
    kind: str = "escalate"


ExceptionDecision = RerunAction | ParkAction | EscalateAction
ExceptionHandler = Callable[[ExceptionContext], str | dict[str, Any]]


class ExceptionValidationError(ValueError):
    """Raised when an exception-agent response violates typed action constraints."""


def should_invoke_exception_agent(
    *,
    exit_code: int,
    consecutive_failures: int,
    diagnosis_threshold: int = 2,
    cluster_size: int = 1,
) -> ExceptionTrigger | None:
    if exit_code == 42:
        return ExceptionTrigger.SCORE_GAP
    if cluster_size >= 2:
        return ExceptionTrigger.SHARED_CAUSE_CLUSTER
    if exit_code != 0 and consecutive_failures >= diagnosis_threshold:
        return ExceptionTrigger.SECOND_FAILURE
    return None


def _require_clean_text(field_name: str, value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ExceptionValidationError(f"missing or empty {field_name}")
    cleaned = value.strip()
    if _FORBIDDEN_SHELL_RE.search(cleaned):
        raise ExceptionValidationError(
            f"{field_name} contains forbidden raw process/shell directive: {cleaned!r}"
        )
    return cleaned


def parse_exception_decision(
    raw: str | dict[str, Any],
    context: ExceptionContext,
) -> ExceptionDecision:
    if isinstance(raw, str):
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ExceptionValidationError(f"exception response is not valid JSON: {exc}") from exc
    elif isinstance(raw, dict):
        payload = raw
    else:
        raise ExceptionValidationError("exception response must be a JSON object")

    if not isinstance(payload, dict):
        raise ExceptionValidationError("exception response must be a JSON object")

    action = payload.get("action")
    if action == "rerun":
        if context.trigger == ExceptionTrigger.SCORE_GAP:
            raise ExceptionValidationError(
                "SCORE_GAP items must park or escalate, never rerun with a workaround"
            )
        if context.round_number >= context.max_rounds:
            raise ExceptionValidationError(
                f"item {context.item} reached round cap ({context.round_number}/{context.max_rounds}); "
                "cannot rerun without DP cap lift"
            )
        diagnosis = _require_clean_text("diagnosis", payload.get("diagnosis"))
        fix_scope = _require_clean_text("fix_scope", payload.get("fix_scope"))
        escalate_model = bool(payload.get("escalate_model", True))
        return RerunAction(
            diagnosis=diagnosis,
            fix_scope=fix_scope,
            escalate_model=escalate_model,
        )

    if action == "park":
        reason = _require_clean_text("reason", payload.get("reason"))
        compiler_item = payload.get("queue_compiler_item")
        if compiler_item is not None:
            compiler_item = _require_clean_text("queue_compiler_item", compiler_item)
        return ParkAction(reason=reason, queue_compiler_item=compiler_item)

    if action == "escalate":
        question = _require_clean_text("question_for_doug", payload.get("question_for_doug"))
        recommendation = _require_clean_text("recommendation", payload.get("recommendation"))
        return EscalateAction(question_for_doug=question, recommendation=recommendation)

    raise ExceptionValidationError(
        f"unknown exception action {action!r}; expected one of 'rerun', 'park', 'escalate'"
    )
