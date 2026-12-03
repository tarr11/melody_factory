"""Live multi-pool quota telemetry scraper for Codex, Claude, and Agy (#9).

Reads local host quota telemetry without hardcoding private paths in-tree:
  - Codex session JSONL logs (`<session_dir>/sessions/**/*.jsonl` `rate_limits.primary` & `secondary`)
    with support for `weekly_reserve_pct` and window reset expiration on both windows.
  - Host `usage_history_tsv` (`<epoch>\\t<key>\\t<weekly_used_pct>\\t<five_hour_used_pct>`).
  - Optional per-pool `quota_command` CLI probes (`agy -p /usage`, etc.) with bounded timeout.
"""

from __future__ import annotations

from dataclasses import asdict, replace
import json
from pathlib import Path
import subprocess
import time
from typing import Any

from .bandit import PoolQuotaSnapshot, parse_agy_usage_text, parse_codex_usage
from .config import FactoryConfig, PoolConfig
from .state import FactoryStore


def _window_used_and_hours(
    win: dict[str, Any] | None,
    *,
    ts_now: float,
    default_hours: float,
) -> tuple[float | None, float]:
    if not isinstance(win, dict) or win.get("used_percent") is None:
        return (None, default_hours)
    resets_at = win.get("resets_at")
    if isinstance(resets_at, (int, float)):
        if float(resets_at) <= ts_now:
            return (0.0, default_hours)
        return (float(win["used_percent"]), max(0.1, (float(resets_at) - ts_now) / 3600.0))
    return (float(win["used_percent"]), default_hours)


def read_codex_session_quota(
    pool: PoolConfig,
    *,
    now: float | None = None,
) -> PoolQuotaSnapshot | None:
    """Read newest `rate_limits` event from `<session_dir>/sessions/**/*.jsonl`."""
    if pool.session_dir is None:
        return None
    sessions_root = pool.session_dir / "sessions"
    if not sessions_root.is_dir():
        return None
    ts_now = time.time() if now is None else now
    try:
        candidates = sorted(
            sessions_root.rglob("*.jsonl"),
            key=lambda p: p.stat().st_mtime,
        )[-25:]
    except OSError:
        return None

    best_ts = ""
    best_primary: dict[str, Any] | None = None
    best_secondary: dict[str, Any] | None = None
    for path in candidates:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for line in text.splitlines():
            if '"used_percent"' not in line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            rl = (obj.get("payload") or {}).get("rate_limits") or {}
            primary = rl.get("primary")
            if isinstance(primary, dict) and primary.get("used_percent") is not None:
                stamp = str(obj.get("timestamp") or "")
                if stamp >= best_ts:
                    best_ts = stamp
                    best_primary = primary
                    sec = rl.get("secondary")
                    best_secondary = sec if isinstance(sec, dict) else None

    if best_primary is None:
        return None

    win_mins = int(best_primary.get("window_minutes") or 300)
    reserve = 0.0 if pool.cancelling else max(0.0, pool.weekly_reserve_pct)

    if win_mins >= 1440:
        prim_used, prim_hrs = _window_used_and_hours(best_primary, ts_now=ts_now, default_hours=168.0)
        assert prim_used is not None
        sec_used, sec_hrs = _window_used_and_hours(
            best_secondary,
            ts_now=ts_now,
            default_hours=pool.reset_window_hours,
        )
        effective_weekly_used = min(100.0, prim_used + reserve)
        short_used = sec_used if sec_used is not None else effective_weekly_used
        short_hrs = sec_hrs if sec_used is not None else min(prim_hrs, pool.reset_window_hours)
        return parse_codex_usage(
            pool.pool_id,
            used_percent=short_used,
            hours_until_reset=short_hrs,
            weekly_used_percent=effective_weekly_used,
            weekly_hours_until_reset=prim_hrs,
            cancelling=pool.cancelling,
            reserve_pct=pool.reserve_pct,
        )

    prim_used, prim_hrs = _window_used_and_hours(
        best_primary,
        ts_now=ts_now,
        default_hours=pool.reset_window_hours,
    )
    assert prim_used is not None
    sec_used, sec_hrs = _window_used_and_hours(best_secondary, ts_now=ts_now, default_hours=168.0)
    weekly_used = min(100.0, (sec_used if sec_used is not None else 0.0) + reserve)
    return parse_codex_usage(
        pool.pool_id,
        used_percent=prim_used,
        hours_until_reset=prim_hrs,
        weekly_used_percent=weekly_used,
        weekly_hours_until_reset=sec_hrs,
        cancelling=pool.cancelling,
        reserve_pct=pool.reserve_pct,
    )


def read_usage_history_tsv_quota(
    pool: PoolConfig,
    tsv_path: Path,
    *,
    max_age_sec: float = 7200.0,
    now: float | None = None,
) -> PoolQuotaSnapshot | None:
    """Read newest `<epoch>\\t<key>\\t<weekly_used_pct>\\t<five_hour_used_pct>` row from TSV."""
    if not pool.usage_tsv_key or not tsv_path.is_file():
        return None
    ts_now = time.time() if now is None else now
    try:
        size = tsv_path.stat().st_size
        with tsv_path.open("rb") as fh:
            if size > 65536:
                fh.seek(size - 65536)
            tail = fh.read().decode("utf-8", errors="replace")
    except OSError:
        return None

    raw_lines = tail.splitlines()
    lines = raw_lines[1:] if size > 65536 and len(raw_lines) > 1 else raw_lines
    for line in reversed(lines):
        parts = line.split("\t")
        if len(parts) < 4 or parts[1].strip() != pool.usage_tsv_key:
            continue
        try:
            row_ts = float(parts[0])
            weekly_used = float(parts[2])
            five_hr_used = float(parts[3])
        except ValueError:
            continue
        reserve = 0.0 if pool.cancelling else max(0.0, pool.weekly_reserve_pct)
        eff_weekly_rem = max(0.0, (100.0 - weekly_used) - reserve)
        eff_five_rem = max(0.0, 100.0 - five_hr_used)
        age_sec = max(0.0, ts_now - row_ts)
        if age_sec > max_age_sec:
            age_hours = age_sec / 3600.0
            guard_floor = max(5.0, pool.reserve_pct * 2.0)
            five_still_low = (age_hours < pool.reset_window_hours) and (eff_five_rem <= guard_floor)
            weekly_still_low = (age_hours < 168.0) and (eff_weekly_rem <= guard_floor)
            if not (five_still_low or weekly_still_low):
                return None
            if age_hours >= pool.reset_window_hours:
                eff_five_rem = max(0.0, 100.0 - reserve)
                rem_five_hrs = pool.reset_window_hours
            else:
                rem_five_hrs = max(0.1, pool.reset_window_hours - age_hours)
            rem_week_hrs = max(0.1, 168.0 - age_hours)
            return PoolQuotaSnapshot(
                pool_id=pool.pool_id,
                remaining_pct=eff_five_rem,
                hours_until_reset=rem_five_hrs,
                cancelling=pool.cancelling,
                weekly_remaining_pct=eff_weekly_rem,
                weekly_hours_until_reset=rem_week_hrs,
                reserve_pct=pool.reserve_pct,
            )
        return PoolQuotaSnapshot(
            pool_id=pool.pool_id,
            remaining_pct=eff_five_rem,
            hours_until_reset=pool.reset_window_hours,
            cancelling=pool.cancelling,
            weekly_remaining_pct=eff_weekly_rem,
            weekly_hours_until_reset=168.0,
            reserve_pct=pool.reserve_pct,
        )
    return None


def probe_pool_quota(
    pool: PoolConfig,
    config: FactoryConfig,
    *,
    now: float | None = None,
) -> PoolQuotaSnapshot:
    """Resolve live `PoolQuotaSnapshot` via TSV -> session JSONL -> command -> safe fallback."""
    if config.usage_history_tsv is not None and pool.usage_tsv_key:
        snap = read_usage_history_tsv_quota(pool, config.usage_history_tsv, now=now)
        if snap is not None:
            return snap

    if pool.session_dir is not None:
        snap = read_codex_session_quota(pool, now=now)
        if snap is not None:
            return snap

    reserve = 0.0 if pool.cancelling else max(0.0, pool.weekly_reserve_pct)
    if pool.quota_command:
        try:
            proc = subprocess.run(
                list(pool.quota_command),
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                parsed = parse_agy_usage_text(pool.pool_id, proc.stdout, cancelling=pool.cancelling, reserve_pct=pool.reserve_pct)
                if reserve > 0.0:
                    parsed = replace(
                        parsed,
                        weekly_remaining_pct=max(0.0, parsed.weekly_remaining_pct - reserve),
                    )
                return parsed
        except (OSError, subprocess.SubprocessError):
            pass

    return PoolQuotaSnapshot(
        pool_id=pool.pool_id,
        remaining_pct=max(0.0, 100.0 - reserve),
        hours_until_reset=pool.reset_window_hours,
        cancelling=pool.cancelling,
        weekly_remaining_pct=max(0.0, 100.0 - reserve),
        weekly_hours_until_reset=168.0,
        reserve_pct=pool.reserve_pct,
    )


def collect_live_quotas(
    config: FactoryConfig,
    store: FactoryStore | None = None,
    *,
    now: float | None = None,
) -> dict[str, PoolQuotaSnapshot]:
    """Collect live quota snapshots for all configured pools and persist into SQLite flags."""
    ts_now = time.time() if now is None else now
    quotas: dict[str, PoolQuotaSnapshot] = {}
    for pool_id, pool_cfg in config.pools.items():
        quotas[pool_id] = probe_pool_quota(pool_cfg, config, now=ts_now)
    if store is not None:
        envelope = {
            "captured_at": ts_now,
            "pools": {pid: asdict(s) for pid, s in quotas.items()},
        }
        store.set_flag("live_pool_quotas", json.dumps(envelope, sort_keys=True), now=ts_now)
    return quotas


def load_persisted_quotas(
    store: FactoryStore,
    *,
    max_age_sec: float = 900.0,
    now: float | None = None,
) -> dict[str, dict[str, Any]]:
    raw = store.get_flag("live_pool_quotas", "")
    if not raw:
        return {}
    ts_now = time.time() if now is None else now
    try:
        data = json.loads(raw)
        if not isinstance(data, dict):
            return {}
        if "pools" in data and isinstance(data["pools"], dict):
            captured_at = float(data.get("captured_at") or 0.0)
            if (ts_now - captured_at) > max_age_sec:
                return {}
            return data["pools"]
        return data
    except (ValueError, TypeError, json.JSONDecodeError):
        return {}
