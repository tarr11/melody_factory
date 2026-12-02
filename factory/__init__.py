"""Single-home Melody Software Factory dispatcher, SQLite telemetry, cold reviewer, and web UI."""

from .bandit import ArmSpec, BanditRouter, PoolQuotaSnapshot
from .config import FactoryConfig, PoolConfig, load_config
from .dispatcher import BatchLandOutcome, DispatchedRun, Dispatcher, TickSummary
from .exceptions import (
    EscalateAction,
    ExceptionContext,
    ExceptionDecision,
    ExceptionTrigger,
    ParkAction,
    RerunAction,
    parse_exception_decision,
)
from .metrics import (
    ArmRoiRow,
    BudgetAllocation,
    CanaryReport,
    MetricsLedger,
    PhaseShare,
    QuantifiedTelemetry,
    compute_quantified_telemetry,
)
from .reviewer import ReviewOutcome, review_completed_run, scan_diff_for_production_stubs
from .spec import (
    AcceptanceSpec,
    SpecValidationError,
    check_diff_against_sealed_languages,
    validate_acceptance_spec,
)
from .state import FactoryStore, WorkItemRow
from .web import create_web_server, validate_bind_host

__all__ = [
    "AcceptanceSpec",
    "ArmRoiRow",
    "ArmSpec",
    "BanditRouter",
    "BatchLandOutcome",
    "BudgetAllocation",
    "CanaryReport",
    "DispatchedRun",
    "Dispatcher",
    "EscalateAction",
    "ExceptionContext",
    "ExceptionDecision",
    "ExceptionTrigger",
    "FactoryConfig",
    "FactoryStore",
    "MetricsLedger",
    "ParkAction",
    "PhaseShare",
    "PoolConfig",
    "PoolQuotaSnapshot",
    "QuantifiedTelemetry",
    "RerunAction",
    "ReviewOutcome",
    "SpecValidationError",
    "TickSummary",
    "check_diff_against_sealed_languages",
    "compute_quantified_telemetry",
    "create_web_server",
    "load_config",
    "parse_exception_decision",
    "review_completed_run",
    "scan_diff_for_production_stubs",
    "validate_acceptance_spec",
    "validate_bind_host",
]
