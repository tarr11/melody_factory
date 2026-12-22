"""External configuration loader for the single-home Software Factory (#9, #11).

Keeps repository code 100% Apache-2.0 clean with zero private hostnames, IPs,
tokens, or account paths hardcoded in-tree. Private host/pool/worker/web settings
and model-card routing tables load from MELODY_FACTORY_CONFIG (JSON or TOML).
"""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
import os
import re
from pathlib import Path
import tomllib
from typing import Any

from .bandit import (
    default_class_routing,
    DEFAULT_MODEL_CARDS,
    FORBIDDEN_MODELS,
    ArmSpec,
    ModelCardSpec,
    build_arms_from_model_cards,
    validate_arms_against_model_cards,
)

BACKOFF_LADDER: tuple[int, ...] = (12, 8, 6)


class StaleConfigurationError(RuntimeError):
    """A queued launch must be retried against the current configuration."""


def _reject_forbidden_model(name: str, context: str) -> None:
    low = name.strip().lower()
    if low in FORBIDDEN_MODELS:
        raise ValueError(f"{context} references forbidden model {name!r}")


@dataclass(frozen=True)
class PoolConfig:
    pool_id: str
    cancelling: bool = False
    reset_window_hours: float = 5.0
    max_slots: int = 6
    reserve_pct: float = 1.0
    weekly_reserve_pct: float = 0.0
    session_dir: Path | None = None
    usage_tsv_key: str | None = None
    quota_command: tuple[str, ...] = ()
    disabled_models: tuple[str, ...] = ()


@dataclass(frozen=True)
class PiqlConfig:
    enabled: bool = False
    mcp_url: str = ""
    credentials_path: Path | None = None
    project_id: str = ""
    min_ended_at: float | None = None
    model_ids: dict[str, str] = field(default_factory=dict)
    harness_versions: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class FactoryConfig:
    state_db_path: Path
    worktrees_root: Path
    score_gaps_dir: Path
    repo_root: Path = field(default_factory=Path.cwd)
    runs_dir: Path | None = None
    backup_dir: Path | None = None
    backup_env_file: Path | None = None
    shared_memory_dir: Path | None = None
    sleep_max_cleanup_items: int = 2
    cargo_offload_dir: Path | None = None
    usage_history_tsv: Path | None = None
    deferred_failed_file: Path | None = None
    deferred_check_cmd: tuple[str, ...] = ()
    rust_stub_analyzer_cmd: tuple[str, ...] = ()
    backoff_ladder: tuple[int, ...] = BACKOFF_LADDER
    max_rounds_off_milestone: int = 4
    diagnosis_pause_failures: int = 2
    first_pass_budget_min: float = 0.70
    median_gate_wait_budget_max_min: float = 15.0
    web_bind_host: str = "127.0.0.1"
    web_bind_port: int = 8780
    web_extra_hosts: tuple[str, ...] = ()
    fetch_origin_on_worktree_setup: bool = True
    enable_serial_racing: bool = False
    pools: dict[str, PoolConfig] = field(default_factory=dict)
    model_cards: tuple[ModelCardSpec, ...] = DEFAULT_MODEL_CARDS
    arms: tuple[ArmSpec, ...] = ()
    model_cli_ids: dict[str, str] = field(default_factory=dict)
    worker_commands: dict[str, tuple[str, ...]] = field(default_factory=dict)
    reviewer_commands: dict[str, tuple[str, ...]] = field(default_factory=dict)
    piql: PiqlConfig | None = None
    cargo_log_archive_dir: Path | None = None
    cargo_runner: Path | None = None
    self_repair_auto_merge: bool = False
    _source_path: Path | None = field(default=None, repr=False, compare=False)
    _source_sha256: str | None = field(default=None, repr=False, compare=False)

    def ensure_current_source(self) -> None:
        if self._source_path is None:
            return
        try:
            current = hashlib.sha256(self._source_path.read_bytes()).hexdigest()
        except OSError as exc:
            raise StaleConfigurationError("Factory configuration unavailable; defer worker launch") from exc
        if current != self._source_sha256:
            raise StaleConfigurationError("Factory configuration changed; defer worker launch until reloaded")

    def __post_init__(self) -> None:
        for k, v in self.model_cli_ids.items():
            _reject_forbidden_model(k.split(":")[0], "model_cli_ids")
            _reject_forbidden_model(v, "model_cli_ids")
        disabled = {f"{pid}:{m}" for pid, p in self.pools.items() for m in p.disabled_models}
        if not self.arms:
            compiled = build_arms_from_model_cards(self.model_cards, allowed_pools=set(self.pools) or None)
            if disabled:
                compiled = tuple(a for a in compiled if f"{a.pool}:{a.model}" not in disabled)
            object.__setattr__(self, "arms", compiled)
        else:
            if disabled:
                object.__setattr__(
                    self,
                    "arms",
                    tuple(a for a in self.arms if f"{a.pool}:{a.model}" not in disabled),
                )
            validate_arms_against_model_cards(self.arms, self.model_cards)

    def runner_pools(self, *, review: bool) -> set[str]:
        commands = self.reviewer_commands if review else self.worker_commands
        return {
            pool for pool, cmd in commands.items()
            if cmd and (not self.pools or (pool in self.pools and self.pools[pool].max_slots > 0))
        }

    @property
    def effective_runs_dir(self) -> Path:
        return self.runs_dir if self.runs_dir is not None else (self.state_db_path.parent / "runs")

    @property
    def effective_backup_dir(self) -> Path:
        return self.backup_dir if self.backup_dir is not None else (self.state_db_path.parent / "backups")

    @property
    def effective_backup_env_file(self) -> Path | None:
        if self.backup_env_file is not None:
            return self.backup_env_file
        for fname in ("cloudflare-r2.env", "cloudflare.env"):
            cand = Path.home() / ".config" / "melodydb" / fname
            if cand.is_file():
                return cand
        return None

    def resolve_cli_model(
        self,
        model_name: str,
        effort: str | None = None,
        *,
        pool: str | None = None,
    ) -> str:
        _reject_forbidden_model(model_name, "resolve_cli_model")
        candidates: list[str] = []
        if pool:
            if effort:
                candidates.append(f"{pool}:{model_name}:{effort}")
            candidates.append(f"{pool}:{model_name}")
        if effort:
            candidates.append(f"{model_name}:{effort}")
        candidates.append(model_name)
        for key in candidates:
            if key in self.model_cli_ids:
                resolved = self.model_cli_ids[key]
                _reject_forbidden_model(resolved, "model_cli_ids")
                return resolved
        if pool == "codex":
            return {"astra": "gpt-6.3-astra", "sol": "gpt-6.2-sol",
                    "terra": "gpt-6.1-terra"}.get(model_name, model_name)
        if pool in {"agy", "pi"} and model_name in {"hydrogen", "neon", "carbon"} and effort:
            if pool == "pi":
                return f"google-ai-ultra/gemini-4-{model_name}:{effort}"
            return f"gemini-4-{model_name}-{effort}"
        return model_name

    @classmethod
    def default_for_root(cls, root: Path, *, repo_root: Path | None = None) -> "FactoryConfig":
        pools = {
            "codex": PoolConfig(pool_id="codex", cancelling=False, reset_window_hours=5.0, max_slots=6),
            "agy": PoolConfig(pool_id="agy", cancelling=False, reset_window_hours=5.0, max_slots=6),
        }
        return cls(
            state_db_path=root / "factory-state.sqlite3",
            worktrees_root=root / "worktrees",
            score_gaps_dir=root / "score-gaps",
            repo_root=repo_root or root,
            runs_dir=root / "runs",
            fetch_origin_on_worktree_setup=False,
            pools=pools,
        )


def _parse_raw_config(path: Path, raw: bytes | None = None) -> dict[str, Any]:
    if raw is None:
        raw = path.read_bytes()
    if path.suffix.lower() == ".toml":
        return tomllib.loads(raw.decode("utf-8"))
    data = json.loads(raw.decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"factory config at {path} must be a JSON/TOML object")
    return data


def _parse_command_map(raw: Any, label: str) -> dict[str, tuple[str, ...]]:
    if not raw:
        return {}
    if not isinstance(raw, dict):
        raise ValueError(f"{label} must be a mapping of pool_id -> argv list")
    out: dict[str, tuple[str, ...]] = {}
    for pool_id, argv in raw.items():
        if not isinstance(argv, list) or not argv or any(not isinstance(x, str) or not x for x in argv):
            raise ValueError(f"{label}.{pool_id} must be a non-empty list of strings")
        out[str(pool_id)] = tuple(argv)
    return out


_WEB_HOST_RE = re.compile(r"^[a-z0-9]([a-z0-9.-]*[a-z0-9])?(:[0-9]{1,5})?$")


def _parse_web_extra_hosts(raw: Any) -> tuple[str, ...]:
    """Extra `host[:port]` values the web UI accepts in Host/Origin (an HTTPS reverse proxy in front of it)."""
    if not raw:
        return ()
    if not isinstance(raw, list) or any(not isinstance(x, str) for x in raw):
        raise ValueError("web_extra_hosts must be a list of host[:port] strings")
    out: list[str] = []
    for entry in raw:
        cleaned = entry.strip().lower()
        if not _WEB_HOST_RE.match(cleaned):
            raise ValueError(f"web_extra_hosts entry {entry!r} must be host[:port] with no scheme or path")
        out.append(cleaned)
    return tuple(out)


def _parse_model_cards(raw: Any) -> tuple[ModelCardSpec, ...]:
    if not raw:
        return DEFAULT_MODEL_CARDS
    if not isinstance(raw, list):
        raise ValueError("model_cards must be an array of model card tables")
    cards: list[ModelCardSpec] = []
    for entry in raw:
        if not isinstance(entry, dict):
            raise ValueError("each [[model_cards]] entry must be a mapping")
        efforts = tuple(str(e) for e in entry.get("supported_efforts", []))
        priors_raw = entry.get("effort_quota_priors", {}) or {}
        priors = {str(k): float(v) for k, v in priors_raw.items()}
        cards.append(
            ModelCardSpec(
                pool=str(entry["pool"]),
                model=str(entry["model"]),
                supported_efforts=efforts,
                ceiling_tier=int(entry["ceiling_tier"]),
                effort_quota_priors=priors,
                summary=str(entry.get("summary", "")),
            )
        )
    return tuple(cards)


def _parse_class_routing(raw: Any, cards: tuple[ModelCardSpec, ...]) -> dict[str, tuple[str, ...]]:
    if not raw:
        return default_class_routing(cards)
    if not isinstance(raw, dict):
        raise ValueError("class_routing must be a mapping of melody_class -> list of 'pool:model:effort'")
    out = default_class_routing(cards)
    for cls_name, entries in raw.items():
        if not isinstance(entries, list) or not entries:
            raise ValueError(f"class_routing.{cls_name} must be a non-empty list")
        out[str(cls_name)] = tuple(str(x) for x in entries)
    return out


def _parse_arms(
    raw_arms: Any,
    model_cards: tuple[ModelCardSpec, ...],
    class_routing: dict[str, tuple[str, ...]],
    allowed_pools: set[str],
) -> tuple[ArmSpec, ...]:
    if not raw_arms:
        return build_arms_from_model_cards(
            model_cards,
            class_routing,
            allowed_pools=allowed_pools or None,
        )
    if not isinstance(raw_arms, list):
        raise ValueError("arms must be an array of arm tables")
    parsed: list[ArmSpec] = []
    for entry in raw_arms:
        if not isinstance(entry, dict):
            raise ValueError("each [[arms]] entry must be a mapping")
        parsed.append(
            ArmSpec(
                task_class=str(entry["task_class"]),
                model=str(entry["model"]),
                effort=str(entry["effort"]),
                pool=str(entry["pool"]),
                tier=int(entry["tier"]),
                quota_prior_pct=float(entry.get("quota_prior_pct", 2.0)),
            )
        )
    return tuple(parsed)


def load_config(config_path: Path | str | None = None, *, fallback_dir: Path | None = None) -> FactoryConfig:
    selected = config_path or os.environ.get("MELODY_FACTORY_CONFIG")
    if not selected:
        base = fallback_dir or Path(os.environ.get("MELODY_FACTORY_STATE_DIR", "/tmp/melody-factory"))
        return FactoryConfig.default_for_root(base, repo_root=Path.cwd())

    path = Path(selected).expanduser().resolve()
    raw = path.read_bytes()
    data = _parse_raw_config(path, raw)
    base_dir = path.parent

    def resolve_path(key: str, default_rel: str) -> Path:
        val = data.get(key)
        if not val:
            return (base_dir / default_rel).resolve()
        p = Path(str(val)).expanduser()
        return p if p.is_absolute() else (base_dir / p).resolve()

    raw_ladder = data.get("backoff_ladder", list(BACKOFF_LADDER))
    ladder = tuple(int(x) for x in raw_ladder)
    if not ladder or any(x <= 0 for x in ladder) or list(ladder) != sorted(ladder, reverse=True):
        raise ValueError(f"backoff_ladder must be positive and strictly descending, got {ladder!r}")

    pools: dict[str, PoolConfig] = {}
    raw_pools = data.get("pools", {})
    if not isinstance(raw_pools, dict):
        raise ValueError("pools must be a mapping of pool_id -> table")
    for pool_id, entry in raw_pools.items():
        if not isinstance(entry, dict):
            raise ValueError(f"pool {pool_id!r} entry must be a mapping")
        raw_disabled = entry.get("disabled_models", [])
        if not isinstance(raw_disabled, (list, tuple)) or any(
            not isinstance(x, str) or not x.strip() for x in raw_disabled
        ):
            raise ValueError(f"pool {pool_id!r} disabled_models must be a list of non-empty strings")
        pools[str(pool_id)] = PoolConfig(
            pool_id=str(pool_id),
            cancelling=bool(entry.get("cancelling", False)),
            reset_window_hours=float(entry.get("reset_window_hours", 5.0)),
            max_slots=int(entry.get("max_slots", 6)),
            reserve_pct=float(entry.get("reserve_pct", 1.0)),
            weekly_reserve_pct=float(entry.get("weekly_reserve_pct", 0.0)),
            session_dir=(
                Path(str(entry["session_dir"])).expanduser().resolve()
                if entry.get("session_dir")
                else None
            ),
            usage_tsv_key=str(entry["usage_tsv_key"]) if entry.get("usage_tsv_key") else None,
            quota_command=tuple(str(x) for x in entry.get("quota_command", [])),
            disabled_models=tuple(x.strip() for x in raw_disabled),
        )
    if not pools:
        pools = FactoryConfig.default_for_root(base_dir).pools

    raw_model_ids = data.get("model_cli_ids", {})
    if not isinstance(raw_model_ids, dict):
        raise ValueError("model_cli_ids must be a mapping")
    model_cli_ids = {str(k): str(v) for k, v in raw_model_ids.items()}

    repo_root = (
        resolve_path("repo_root", ".")
        if "repo_root" in data
        else Path.cwd().resolve()
    )

    def resolve_optional_path(key: str) -> Path | None:
        val = data.get(key)
        if not val:
            return None
        p = Path(str(val)).expanduser()
        return p if p.is_absolute() else (base_dir / p).resolve()

    raw_def_cmd = data.get("deferred_check_cmd", [])
    if not isinstance(raw_def_cmd, list) or any(not isinstance(x, str) or not x for x in raw_def_cmd):
        raise ValueError("deferred_check_cmd must be a list of non-empty strings")
    raw_rust_cmd = data.get("rust_stub_analyzer_cmd", [])
    if not isinstance(raw_rust_cmd, (list, tuple)) or any(not isinstance(x, str) or not x for x in raw_rust_cmd):
        raise ValueError("rust_stub_analyzer_cmd must be a list of non-empty strings")

    model_cards = _parse_model_cards(data.get("model_cards"))
    # Treat legacy pins as restrictions until the host configuration is migrated.
    class_routing = _parse_class_routing(data.get("class_routing"), model_cards)
    arms = _parse_arms(data.get("arms"), model_cards, class_routing, set(pools))
    disabled_models = {f"{pid}:{m}" for pid, p in pools.items() for m in p.disabled_models}
    if disabled_models:
        arms = tuple(arm for arm in arms if f"{arm.pool}:{arm.model}" not in disabled_models)
    if not arms:
        raise ValueError("no qualified routes for the configured pools and model cards")
    if any(arm.pool not in pools for arm in arms):
        raise ValueError("explicit arm references an unconfigured pool")

    piql_cfg: PiqlConfig | None = None
    raw_piql = data.get("piql")
    if isinstance(raw_piql, dict):
        creds_raw = raw_piql.get("credentials_path")
        creds_path = None
        if creds_raw:
            cp = Path(str(creds_raw)).expanduser()
            creds_path = cp if cp.is_absolute() else (base_dir / cp).resolve()
        raw_mids = raw_piql.get("model_ids") or {}
        raw_hvers = raw_piql.get("harness_versions") or {}
        min_end_raw = raw_piql.get("min_ended_at")
        piql_cfg = PiqlConfig(
            enabled=bool(raw_piql.get("enabled", False)),
            mcp_url=str(raw_piql.get("mcp_url") or "").strip(),
            credentials_path=creds_path,
            project_id=str(raw_piql.get("project_id") or "").strip(),
            min_ended_at=float(min_end_raw) if min_end_raw is not None else None,
            model_ids={str(k): str(v) for k, v in raw_mids.items()} if isinstance(raw_mids, dict) else {},
            harness_versions={str(k): str(v) for k, v in raw_hvers.items()} if isinstance(raw_hvers, dict) else {},
        )

    return FactoryConfig(
        state_db_path=resolve_path("state_db_path", "state/factory.sqlite3"),
        worktrees_root=resolve_path("worktrees_root", "worktrees"),
        score_gaps_dir=resolve_path("score_gaps_dir", "score-gaps"),
        repo_root=repo_root,
        runs_dir=resolve_path("runs_dir", "runs"),
        backup_dir=resolve_optional_path("backup_dir"),
        backup_env_file=resolve_optional_path("backup_env_file"),
        shared_memory_dir=resolve_optional_path("shared_memory_dir"),
        sleep_max_cleanup_items=max(0, min(2, int(data.get("sleep_max_cleanup_items", 2)))),
        cargo_offload_dir=resolve_optional_path("cargo_offload_dir"),
        cargo_log_archive_dir=resolve_optional_path("cargo_log_archive_dir"),
        cargo_runner=resolve_optional_path("cargo_runner"),
        self_repair_auto_merge=bool(data.get("self_repair_auto_merge", False)),
        usage_history_tsv=resolve_optional_path("usage_history_tsv"),
        deferred_failed_file=resolve_optional_path("deferred_failed_file"),
        deferred_check_cmd=tuple(raw_def_cmd),
        rust_stub_analyzer_cmd=tuple(raw_rust_cmd),
        backoff_ladder=ladder,
        max_rounds_off_milestone=int(data.get("max_rounds_off_milestone", 4)),
        diagnosis_pause_failures=int(data.get("diagnosis_pause_failures", 2)),
        first_pass_budget_min=float(data.get("first_pass_budget_min", 0.70)),
        median_gate_wait_budget_max_min=float(data.get("median_gate_wait_budget_max_min", 15.0)),
        web_bind_host=str(data.get("web_bind_host", "127.0.0.1")),
        web_bind_port=int(data.get("web_bind_port", 8780)),
        web_extra_hosts=_parse_web_extra_hosts(data.get("web_extra_hosts")),
        fetch_origin_on_worktree_setup=bool(data.get("fetch_origin_on_worktree_setup", True)),
        enable_serial_racing=bool(data.get("enable_serial_racing", False)),
        pools=pools,
        model_cards=model_cards,
        arms=arms,
        model_cli_ids=model_cli_ids,
        worker_commands=_parse_command_map(data.get("worker_commands"), "worker_commands"),
        reviewer_commands=_parse_command_map(data.get("reviewer_commands"), "reviewer_commands"),
        piql=piql_cfg,
        _source_path=path,
        _source_sha256=hashlib.sha256(raw).hexdigest(),
    )
