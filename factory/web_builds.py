"""Builds, Hosts & Utilization Over Time analyzer for the Melody Software Factory (/builds, /api/builds).

Aggregates:
  1. Live + historical per-host CPU %, Memory GiB/%, Disk GiB/%, and reachability (`host_samples`)
  2. 24-hour per-host utilization timelines (48 x 30m buckets) combining Cargo job intervals + OS samples
  3. Slowest Cargo build/test command shapes, crate shares, slot queue waits, and pipeline stages
"""

from __future__ import annotations

from datetime import datetime
import html
import json
from pathlib import Path
import time
from typing import Any

from .config import FactoryConfig
from .hosts import BuildHostSpec, discover_build_hosts, ensure_fresh_host_samples
from .state import FactoryStore
from .web_detail import item_href

_HOST_PALETTE: tuple[str, ...] = ("#38bdf8", "#22c55e", "#f59e0b", "#c084fc", "#fb7185")


def _esc(val: Any) -> str:
    return html.escape(str(val if val is not None else ""))


def _fmt_dur(seconds: float) -> str:
    s = max(0.0, float(seconds))
    if s < 10.0:
        return f"{s:.1f}s"
    if s < 60.0:
        return f"{s:.0f}s"
    m = s / 60.0
    if m < 60.0:
        return f"{m:.1f}m"
    h = int(m // 60)
    rem = int(m % 60)
    return f"{h}h {rem}m"


def _fmt_ago(seconds: float) -> str:
    return f"{_fmt_dur(seconds)} ago"


def _summarize_cargo_args(args: list[str]) -> tuple[str, str, str]:
    """Return `(verb, package_summary, shape_label)` from a cargo-on-pc argv list."""
    if not args:
        return ("cargo", "-", "cargo")
    verb = str(args[0])
    pkgs: list[str] = []
    targets: list[str] = []
    positional_filters: list[str] = []
    lib_flag = False
    after_ddash = False
    i = 1
    while i < len(args):
        tok = str(args[i])
        if tok == "--":
            after_ddash = True
            i += 1
            continue
        if after_ddash:
            if tok in ("--test-threads", "--skip") and i + 1 < len(args):
                i += 2
                continue
            if not tok.startswith("-"):
                positional_filters.append(tok)
            i += 1
            continue
        if tok in ("-p", "--package") and i + 1 < len(args):
            pkgs.append(str(args[i + 1]))
            i += 2
            continue
        if tok in ("--test", "--bin") and i + 1 < len(args):
            targets.append(f"{tok} {args[i + 1]}")
            i += 2
            continue
        if tok in ("--jobs", "-j", "--config", "--target", "--manifest-path") and i + 1 < len(args):
            i += 2
            continue
        if tok == "--lib":
            lib_flag = True
        elif not tok.startswith("-"):
            positional_filters.append(tok)
        i += 1

    pkg_str = ",".join(pkgs) if pkgs else "workspace"
    qualifiers: list[str] = []
    if lib_flag:
        qualifiers.append("--lib")
    qualifiers.extend(targets[:2])
    if positional_filters:
        qualifiers.append(positional_filters[0][:42])
    qual_str = (" " + " ".join(qualifiers)) if qualifiers else ""
    shape = f"{verb} [{pkg_str}]{qual_str}"
    return (verb, pkg_str, shape)


def _worktree_slug_from_repo(repo_path: str) -> str:
    marker = "/.claude/worktrees/"
    if marker in repo_path:
        rest = repo_path.split(marker, 1)[1]
        return rest.split("/", 1)[0]
    return Path(repo_path).name if repo_path else "-"


def scan_cargo_offload_jobs(
    offload_root: Path | None,
    *,
    max_files: int = 2000,
    window_hours: float = 24.0,
    now: float | None = None,
) -> list[dict[str, Any]]:
    """Scan recent `request.json` receipts under `<offload_root>/requests/*/*/request.json`."""
    if offload_root is None:
        return []
    req_root = offload_root / "requests"
    if not req_root.is_dir():
        return []
    ts_now = time.time() if now is None else now
    cutoff = ts_now - (window_hours * 3600.0)

    candidates: list[tuple[float, Path]] = []
    try:
        for bucket in req_root.iterdir():
            if not bucket.is_dir():
                continue
            for job_dir in bucket.iterdir():
                rj = job_dir / "request.json"
                try:
                    st = rj.stat()
                except OSError:
                    continue
                if st.st_mtime >= cutoff:
                    candidates.append((st.st_mtime, rj))
    except OSError:
        return []

    candidates.sort(key=lambda pair: pair[0], reverse=True)
    jobs: list[dict[str, Any]] = []
    for mtime, rj in candidates[:max_files]:
        try:
            data = json.loads(rj.read_text(encoding="utf-8", errors="replace"))
        except (OSError, json.JSONDecodeError):
            continue
        raw_args = [str(x) for x in (data.get("args") or [])]
        verb, pkg_str, shape = _summarize_cargo_args(raw_args)
        captured_at = float(data.get("captured_at") or mtime)
        phase = str(data.get("phase") or "unknown")
        host = str(data.get("host") or (data.get("preparing") or ["-"])[0])
        hosts_cfg_raw = str(data.get("hosts_config") or "")
        hosts_cfg_name = Path(hosts_cfg_raw).name if hosts_cfg_raw else "hosts.json"
        slug = _worktree_slug_from_repo(str(data.get("repo") or ""))

        receipt = data.get("receipt") or {}
        exec_info = receipt.get("execution") or {}
        slot = str(exec_info.get("slot") or "-")

        exec_settings = data.get("execution_settings") or receipt.get("settings") or {}
        try:
            cpu_demand = max(1, int(exec_settings.get("cpu") or 4))
        except (TypeError, ValueError):
            cpu_demand = 4

        prep_start = float(exec_info["preparation-started"]) if exec_info.get("preparation-started") else None
        prep_end = float(exec_info["preparation-finished"]) if exec_info.get("preparation-finished") else None
        cmd_start = float(exec_info["command-started"]) if exec_info.get("command-started") else None
        cmd_end = float(exec_info["command-finished"]) if exec_info.get("command-finished") else None

        active_start = prep_start or cmd_start or captured_at
        stale_unterminated = (phase != "terminal") and ((ts_now - mtime) > 3600.0)
        if stale_unterminated:
            continue
        if phase != "terminal":
            is_running = True
            active_end = ts_now
            cmd_sec = max(0.0, ts_now - (cmd_start or prep_start or captured_at))
            prep_sec = max(0.0, (prep_end - prep_start)) if (prep_start and prep_end) else float(data.get("capture_seconds") or 0.0)
            queue_sec = max(0.0, (prep_start - captured_at)) if prep_start else 0.0
            exit_code = None
        else:
            is_running = False
            active_end = cmd_end or prep_end or mtime
            cmd_sec = max(0.0, cmd_end - cmd_start) if (cmd_start and cmd_end) else 0.0
            prep_sec = (
                max(0.0, prep_end - prep_start)
                if (prep_start and prep_end)
                else sum(float(v) for v in (data.get("prepare_seconds") or {}).values())
            )
            queue_sec = max(0.0, prep_start - captured_at) if prep_start else 0.0
            res_code = data.get("result")
            if res_code is None and isinstance(receipt.get("result"), dict):
                res_code = receipt["result"].get("code")
            exit_code = int(res_code) if isinstance(res_code, int) else None

        total_sec = queue_sec + prep_sec + cmd_sec
        jobs.append(
            {
                "job_id": str(data.get("job") or rj.parent.name),
                "worktree_slug": slug,
                "verb": verb,
                "package": pkg_str,
                "shape": shape,
                "host": host,
                "hosts_config": hosts_cfg_name,
                "slot": slot,
                "cpu_demand": cpu_demand,
                "is_running": is_running,
                "exit_code": exit_code,
                "captured_at": captured_at,
                "started_at": active_start,
                "ended_at": active_end,
                "queue_sec": round(queue_sec, 2),
                "prep_sec": round(prep_sec, 2),
                "cmd_sec": round(cmd_sec, 2),
                "total_sec": round(total_sec, 2),
            }
        )
    return jobs


def resolve_job_host_id(job: dict[str, Any], specs: list[BuildHostSpec]) -> str:
    """Map a `request.json` job record to its physical `BuildHostSpec.host_id`."""
    raw_host = str(job.get("host") or "").strip()
    cfg_name = str(job.get("hosts_config") or "hosts.json").strip()
    if raw_host in ("codex", "local"):
        return "local"
    tag = f"{raw_host}@{cfg_name}"
    for s in specs:
        if tag in s.config_sources:
            return s.host_id
    for s in specs:
        if any(src.endswith(f"@{cfg_name}") for src in s.config_sources):
            return s.host_id
    for s in specs:
        if s.mode == "ssh":
            return s.host_id
    return raw_host or "local"


def _union_interval_length(intervals: list[tuple[float, float]]) -> float:
    if not intervals:
        return 0.0
    ordered = sorted(intervals, key=lambda pair: pair[0])
    cur_s, cur_e = ordered[0]
    total = 0.0
    for s, e in ordered[1:]:
        if s <= cur_e:
            cur_e = max(cur_e, e)
        else:
            total += max(0.0, cur_e - cur_s)
            cur_s, cur_e = s, e
    total += max(0.0, cur_e - cur_s)
    return total


def _peak_concurrent(intervals: list[tuple[float, float]]) -> int:
    if not intervals:
        return 0
    events: list[tuple[float, int]] = []
    for s, e in intervals:
        if e > s:
            events.append((s, 1))
            events.append((e, -1))
    events.sort(key=lambda pair: (pair[0], pair[1]))
    cur = 0
    peak = 0
    for _t, delta in events:
        cur += delta
        if cur > peak:
            peak = cur
    return peak


def compute_hosts_and_utilization(
    *,
    specs: list[BuildHostSpec],
    latest_samples: dict[str, dict[str, Any]],
    historical_samples: list[dict[str, Any]],
    jobs: list[dict[str, Any]],
    now: float,
    window_hours: float = 24.0,
    bucket_count: int = 48,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Build per-host live status + 48-bucket (30m) 24h utilization timelines."""
    window_sec = window_hours * 3600.0
    start_ts = now - window_sec
    bucket_sec = window_sec / max(1, bucket_count)
    bucket_starts = [start_ts + i * bucket_sec for i in range(bucket_count)]

    jobs_by_host: dict[str, list[dict[str, Any]]] = {s.host_id: [] for s in specs}
    for j in jobs:
        hid = resolve_job_host_id(j, specs)
        j["resolved_host_id"] = hid
        jobs_by_host.setdefault(hid, []).append(j)

    samples_by_host: dict[str, list[dict[str, Any]]] = {s.host_id: [] for s in specs}
    for smp in historical_samples:
        hid = str(smp.get("host_id") or "")
        samples_by_host.setdefault(hid, []).append(smp)

    host_cards: list[dict[str, Any]] = []
    series_list: list[dict[str, Any]] = []

    for idx, spec in enumerate(specs):
        hid = spec.host_id
        color = _HOST_PALETTE[idx % len(_HOST_PALETTE)]
        live = latest_samples.get(hid) or {
            "host_id": hid,
            "label": spec.label,
            "hostname": spec.host_key_alias or hid,
            "reachable": False,
            "cpus": 1,
            "cpu_pct": 0.0,
            "load_1m": 0.0,
            "mem_total_gib": 0.0,
            "mem_used_gib": 0.0,
            "mem_pct": 0.0,
            "disk_total_gib": 0.0,
            "disk_free_gib": 0.0,
            "disk_pct": 0.0,
        }
        cpus = max(1, int(live.get("cpus") or 1))
        h_jobs = jobs_by_host.get(hid, [])
        h_samples = samples_by_host.get(hid, [])

        active_cnt = sum(1 for j in h_jobs if j.get("is_running"))
        finished_h = [j for j in h_jobs if not j.get("is_running") and float(j.get("total_sec") or 0.0) > 0.0]
        total_exec_sec = sum(float(j.get("prep_sec") or 0.0) + float(j.get("cmd_sec") or 0.0) for j in h_jobs)

        all_intervals: list[tuple[float, float]] = []
        for j in h_jobs:
            js = max(start_ts, float(j.get("started_at") or j.get("captured_at") or start_ts))
            je = min(now, float(j.get("ended_at") or now))
            if je > js:
                all_intervals.append((js, je))

        busy_24h_sec = _union_interval_length(all_intervals)
        duty_24h_pct = round(min(100.0, (busy_24h_sec / max(1.0, window_sec)) * 100.0), 1)
        peak_24h = _peak_concurrent(all_intervals)

        buckets: list[dict[str, Any]] = []
        for b_idx, b0 in enumerate(bucket_starts):
            b1 = b0 + bucket_sec
            b_intervals: list[tuple[float, float]] = []
            core_sec_sum = 0.0
            for j in h_jobs:
                js = float(j.get("started_at") or j.get("captured_at") or b0)
                je = float(j.get("ended_at") or now)
                ov_s = max(b0, js)
                ov_e = min(b1, je)
                if ov_e > ov_s:
                    ov = ov_e - ov_s
                    b_intervals.append((ov_s, ov_e))
                    demand = min(cpus, max(1, int(j.get("cpu_demand") or 4)))
                    core_sec_sum += ov * demand

            b_busy_sec = _union_interval_length(b_intervals)
            duty_pct = round(min(100.0, (b_busy_sec / bucket_sec) * 100.0), 1)
            cargo_cpu_pct = round(min(100.0, (core_sec_sum / (bucket_sec * cpus)) * 100.0), 1)

            in_bucket = [
                smp for smp in h_samples
                if b0 <= float(smp.get("sampled_at") or 0.0) < (b1 + (0.001 if b_idx == bucket_count - 1 else 0.0))
                and smp.get("reachable")
            ]
            os_cpu_pct = (
                round(sum(float(x["cpu_pct"]) for x in in_bucket) / len(in_bucket), 1)
                if in_bucket
                else None
            )
            os_mem_pct = (
                round(sum(float(x["mem_pct"]) for x in in_bucket) / len(in_bucket), 1)
                if in_bucket
                else None
            )
            effective_pct = (
                round(max(cargo_cpu_pct, os_cpu_pct), 1)
                if os_cpu_pct is not None
                else cargo_cpu_pct
            )
            buckets.append(
                {
                    "t_start": round(b0, 1),
                    "t_end": round(b1, 1),
                    "duty_pct": duty_pct,
                    "cargo_cpu_pct": cargo_cpu_pct,
                    "os_cpu_pct": os_cpu_pct,
                    "os_mem_pct": os_mem_pct,
                    "util_pct": effective_pct,
                    "peak_jobs": _peak_concurrent(b_intervals),
                }
            )

        hostname_str = str(live.get("hostname") or hid)
        for j in h_jobs:
            j["hostname"] = hostname_str

        host_cards.append(
            {
                "host_id": hid,
                "label": spec.label,
                "hostname": hostname_str,
                "color": color,
                "reachable": bool(live.get("reachable")),
                "cpus": cpus,
                "cpu_pct": round(float(live.get("cpu_pct") or 0.0), 1),
                "load_1m": round(float(live.get("load_1m") or 0.0), 2),
                "mem_used_gib": round(float(live.get("mem_used_gib") or 0.0), 1),
                "mem_total_gib": round(float(live.get("mem_total_gib") or 0.0), 1),
                "mem_pct": round(float(live.get("mem_pct") or 0.0), 1),
                "disk_free_gib": round(float(live.get("disk_free_gib") or 0.0), 1),
                "disk_total_gib": round(float(live.get("disk_total_gib") or 0.0), 1),
                "disk_pct": round(float(live.get("disk_pct") or 0.0), 1),
                "active_jobs": active_cnt,
                "jobs_24h": len(finished_h) + active_cnt,
                "exec_sec_24h": round(total_exec_sec, 1),
                "duty_24h_pct": duty_24h_pct,
                "peak_concurrent_24h": peak_24h,
            }
        )
        series_list.append(
            {
                "host_id": hid,
                "hostname": hostname_str,
                "label": spec.label,
                "color": color,
                "buckets": buckets,
            }
        )

    timeline = {
        "window_hours": window_hours,
        "bucket_minutes": int(round(bucket_sec / 60.0)),
        "start_ts": round(start_ts, 1),
        "end_ts": round(now, 1),
        "series": series_list,
    }
    return host_cards, timeline


def build_builds_payload(
    config: FactoryConfig,
    store: FactoryStore,
    *,
    probe_fn: Any = None,
    now: float | None = None,
) -> dict[str, Any]:
    ts_now = time.time() if now is None else now
    offload_dir = getattr(config, "cargo_offload_dir", None)
    if offload_dir is None:
        default_offload = Path.home() / ".cache" / "melody-cargo-offload"
        if default_offload.is_dir():
            offload_dir = default_offload

    specs = discover_build_hosts(config, offload_root=offload_dir)
    ensure_fresh_host_samples(
        config,
        store,
        min_interval_sec=60.0,
        offload_root=offload_dir,
        probe_fn=probe_fn,
        now=ts_now,
    )
    latest_samples = store.latest_host_samples()
    historical_samples = store.list_host_samples(since_ts=ts_now - 86400.0)

    jobs = scan_cargo_offload_jobs(offload_dir, now=ts_now)
    known_items = {row.item.lower().replace(".", "-"): row.item for row in store.list_items()}
    for j in jobs:
        j["factory_item"] = known_items.get(j["worktree_slug"])

    host_cards, timeline = compute_hosts_and_utilization(
        specs=specs,
        latest_samples=latest_samples,
        historical_samples=historical_samples,
        jobs=jobs,
        now=ts_now,
    )

    active_jobs = [j for j in jobs if j["is_running"]]
    finished_jobs = [j for j in jobs if not j["is_running"] and j["total_sec"] > 0.0]

    total_cmd_sec = sum(j["cmd_sec"] for j in finished_jobs)
    total_queue_sec = sum(j["queue_sec"] for j in finished_jobs)
    total_prep_sec = sum(j["prep_sec"] for j in finished_jobs)
    grand_cargo_sec = max(0.001, total_cmd_sec + total_queue_sec + total_prep_sec)

    by_shape: dict[str, dict[str, Any]] = {}
    for j in finished_jobs:
        sh = j["shape"]
        agg = by_shape.setdefault(
            sh,
            {
                "shape": sh,
                "package": j["package"],
                "verb": j["verb"],
                "count": 0,
                "failures": 0,
                "cmd_sum": 0.0,
                "queue_sum": 0.0,
                "prep_sum": 0.0,
                "max_sec": 0.0,
            },
        )
        agg["count"] += 1
        if j["exit_code"] not in (None, 0):
            agg["failures"] += 1
        agg["cmd_sum"] += j["cmd_sec"]
        agg["queue_sum"] += j["queue_sec"]
        agg["prep_sum"] += j["prep_sec"]
        agg["max_sec"] = max(agg["max_sec"], j["total_sec"])

    shape_leaderboard: list[dict[str, Any]] = []
    for agg in by_shape.values():
        cnt = max(1, agg["count"])
        tot = agg["cmd_sum"] + agg["queue_sum"] + agg["prep_sum"]
        shape_leaderboard.append(
            {
                "shape": agg["shape"],
                "package": agg["package"],
                "verb": agg["verb"],
                "count": cnt,
                "failures": agg["failures"],
                "total_sec": round(tot, 1),
                "avg_cmd_sec": round(agg["cmd_sum"] / cnt, 1),
                "avg_queue_sec": round(agg["queue_sum"] / cnt, 1),
                "max_sec": round(agg["max_sec"], 1),
                "share_pct": round((tot / grand_cargo_sec) * 100.0, 1),
            }
        )
    shape_leaderboard.sort(key=lambda r: r["total_sec"], reverse=True)

    by_pkg: dict[str, dict[str, Any]] = {}
    for j in finished_jobs:
        pk = j["package"]
        p_agg = by_pkg.setdefault(pk, {"package": pk, "count": 0, "total_sec": 0.0, "cmd_sum": 0.0})
        p_agg["count"] += 1
        p_agg["total_sec"] += j["total_sec"]
        p_agg["cmd_sum"] += j["cmd_sec"]
    crate_leaderboard = sorted(
        [
            {
                "package": p["package"],
                "count": p["count"],
                "total_sec": round(p["total_sec"], 1),
                "avg_sec": round(p["total_sec"] / max(1, p["count"]), 1),
                "share_pct": round((p["total_sec"] / grand_cargo_sec) * 100.0, 1),
            }
            for p in by_pkg.values()
        ],
        key=lambda r: r["total_sec"],
        reverse=True,
    )

    spans = store.list_phase_spans(limit=300)
    by_phase: dict[str, list[float]] = {}
    for s in spans:
        ph = str(s.get("phase") or "other")
        by_phase.setdefault(ph, []).append(max(0.0, float(s.get("duration_sec") or 0.0)))
    total_span_sec = max(0.001, sum(sum(v) for v in by_phase.values()))
    phase_rows = sorted(
        [
            {
                "phase": ph,
                "count": len(vals),
                "total_sec": round(sum(vals), 1),
                "avg_sec": round(sum(vals) / max(1, len(vals)), 1),
                "max_sec": round(max(vals), 1),
                "share_pct": round((sum(vals) / total_span_sec) * 100.0, 1),
            }
            for ph, vals in by_phase.items()
        ],
        key=lambda r: r["total_sec"],
        reverse=True,
    )

    return {
        "now": ts_now,
        "summary": {
            "active_count": len(active_jobs),
            "host_count": len(host_cards),
            "reachable_hosts": sum(1 for h in host_cards if h["reachable"]),
            "finished_count_24h": len(finished_jobs),
            "total_cmd_sec": round(total_cmd_sec, 1),
            "total_queue_sec": round(total_queue_sec, 1),
            "total_prep_sec": round(total_prep_sec, 1),
            "queue_share_pct": round((total_queue_sec / grand_cargo_sec) * 100.0, 1) if finished_jobs else 0.0,
        },
        "hosts": host_cards,
        "utilization_timeline": timeline,
        "active_jobs": active_jobs,
        "shape_leaderboard": shape_leaderboard[:15],
        "crate_leaderboard": crate_leaderboard[:10],
        "phase_summary": phase_rows,
        "recent_jobs": jobs[:30],
    }


_HUMAN_PHASE_NAMES: dict[str, str] = {
    "worker_exec": "Worker Coding & Local Tests",
    "adversarial_review": "Cold Code / Design Review",
    "push_gate": "Push-Gate Verification",
    "worktree_setup": "Git Worktree Setup",
    "sealed_diff_check": "Static Diff & Language Check",
}


def _bar_color(pct: float) -> str:
    if pct >= 85.0:
        return "var(--bad)"
    if pct >= 65.0:
        return "var(--warn)"
    return "var(--accent)"


def _render_hosts_card(hosts: list[dict[str, Any]]) -> str:
    if not hosts:
        return ""
    blocks: list[str] = []
    for h in hosts:
        pulse_cls = "pulse-ok" if h["reachable"] else "pulse-bad"
        status_txt = "Online" if h["reachable"] else "Unreachable"
        cpu_pct = float(h["cpu_pct"])
        mem_pct = float(h["mem_pct"])
        disk_pct = float(h["disk_pct"])
        color = _esc(h["color"])

        blocks.append(
            f"<div style='background:#0b1120;border:1px solid var(--border);border-left:3px solid {color};"
            f"border-radius:10px;padding:11px 13px;margin-top:9px;'>"
            f"<div style='display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:6px;'>"
            f"<div><strong style='font-size:14.5px;'>{_esc(h['hostname'])}</strong> "
            f"<span class='lane-chip'>{_esc(h['label'])}</span> "
            f"<span class='muted'>{h['cpus']} CPUs</span></div>"
            f"<div style='font-size:12.5px;'><span class='pulse {pulse_cls}'></span>"
            f"<strong>{status_txt}</strong> · {h['active_jobs']} running now</div>"
            f"</div>"
            f"<div style='display:grid;grid-template-columns:repeat(auto-fit,minmax(175px,1fr));gap:10px;margin-top:9px;font-size:12.5px;'>"
            f"<div><div style='display:flex;justify-content:space-between;'>"
            f"<span class='muted'>CPU</span><strong>{cpu_pct:.0f}% <span class='muted'>(load {h['load_1m']:.1f})</span></strong></div>"
            f"<div class='prog-track'><div class='prog-fill' style='width:{min(100.0, cpu_pct):.1f}%;background:{_bar_color(cpu_pct)};'></div></div></div>"
            f"<div><div style='display:flex;justify-content:space-between;'>"
            f"<span class='muted'>Memory</span><strong>{h['mem_used_gib']:.0f}/{h['mem_total_gib']:.0f} GiB ({mem_pct:.0f}%)</strong></div>"
            f"<div class='prog-track'><div class='prog-fill' style='width:{min(100.0, mem_pct):.1f}%;background:{_bar_color(mem_pct)};'></div></div></div>"
            f"<div><div style='display:flex;justify-content:space-between;'>"
            f"<span class='muted'>Disk</span><strong>{h['disk_free_gib']:.0f} GiB free ({disk_pct:.0f}%)</strong></div>"
            f"<div class='prog-track'><div class='prog-fill' style='width:{min(100.0, disk_pct):.1f}%;background:{_bar_color(disk_pct)};'></div></div></div>"
            f"</div>"
            f"<div class='muted' style='margin-top:7px;font-size:12px;'>"
            f"Last 24h: <strong>{h['jobs_24h']}</strong> build/test jobs · "
            f"<strong>{_esc(_fmt_dur(h['exec_sec_24h']))}</strong> total execution · "
            f"<strong>{h['duty_24h_pct']:.1f}%</strong> busy duty cycle · "
            f"peak <strong>{h['peak_concurrent_24h']}</strong> concurrent"
            f"</div></div>"
        )
    return '<div class="card"><h2>Build Hosts (Live CPU / RAM / Disk &amp; 24h Load)</h2>' + "".join(blocks) + "</div>"


def _render_utilization_svg(timeline: dict[str, Any]) -> str:
    series = timeline.get("series") or []
    if not series:
        return ""
    width, height = 760, 210
    pad_l, pad_r, pad_t, pad_b = 40, 16, 16, 28
    plot_w = width - pad_l - pad_r
    plot_h = height - pad_t - pad_b

    start_ts = float(timeline.get("start_ts") or 0.0)
    end_ts = float(timeline.get("end_ts") or (start_ts + 86400.0))
    span_ts = max(1.0, end_ts - start_ts)

    def x_of(ts: float) -> float:
        return pad_l + ((ts - start_ts) / span_ts) * plot_w

    def y_of(pct: float) -> float:
        clamped = max(0.0, min(100.0, pct))
        return pad_t + plot_h - (clamped / 100.0) * plot_h

    grid_svg: list[str] = []
    for y_pct in (0, 25, 50, 75, 100):
        yy = y_of(float(y_pct))
        grid_svg.append(
            f"<line x1='{pad_l}' y1='{yy:.1f}' x2='{width - pad_r}' y2='{yy:.1f}' "
            f"stroke='#334155' stroke-width='1' stroke-dasharray='{'none' if y_pct == 0 else '3,3'}' />"
            f"<text x='{pad_l - 6}' y='{yy + 4:.1f}' fill='#94a3b8' font-size='10.5' text-anchor='end'>{y_pct}%</text>"
        )

    for frac in (0.0, 0.25, 0.5, 0.75, 1.0):
        ts_tick = start_ts + frac * span_ts
        xx = x_of(ts_tick)
        lbl = "Now" if frac >= 0.99 else datetime.fromtimestamp(ts_tick).strftime("%H:%M")
        anchor = "end" if frac >= 0.99 else ("start" if frac <= 0.01 else "middle")
        grid_svg.append(
            f"<line x1='{xx:.1f}' y1='{pad_t}' x2='{xx:.1f}' y2='{pad_t + plot_h}' stroke='#1e293b' stroke-width='1' />"
            f"<text x='{xx:.1f}' y='{height - 7}' fill='#94a3b8' font-size='10.5' text-anchor='{anchor}'>{_esc(lbl)}</text>"
        )

    paths_svg: list[str] = []
    legend_items: list[str] = []
    for s in series:
        buckets = s.get("buckets") or []
        if not buckets:
            continue
        color = _esc(s.get("color") or "#38bdf8")
        pts: list[tuple[float, float]] = []
        peak_u = 0.0
        sum_u = 0.0
        for b in buckets:
            mid_t = 0.5 * (float(b["t_start"]) + float(b["t_end"]))
            # Plot the larger of core-weighted CPU % and busy duty % so single-slot test runs are clearly visible
            u_val = max(float(b.get("util_pct") or 0.0), float(b.get("duty_pct") or 0.0))
            peak_u = max(peak_u, u_val)
            sum_u += u_val
            pts.append((x_of(mid_t), y_of(u_val)))

        avg_u = sum_u / max(1, len(buckets))
        poly_pts = " ".join(f"{px:.1f},{py:.1f}" for px, py in pts)
        area_pts = (
            f"{pts[0][0]:.1f},{pad_t + plot_h:.1f} "
            + poly_pts
            + f" {pts[-1][0]:.1f},{pad_t + plot_h:.1f}"
        )
        paths_svg.append(
            f"<polygon points='{area_pts}' fill='{color}' fill-opacity='0.11' />"
            f"<polyline points='{poly_pts}' fill='none' stroke='{color}' stroke-width='2.2' stroke-linejoin='round' />"
        )
        legend_items.append(
            f"<span style='display:inline-flex;align-items:center;gap:5px;font-size:12px;margin-right:12px;'>"
            f"<span style='display:inline-block;width:10px;height:10px;border-radius:2px;background:{color};'></span>"
            f"<strong>{_esc(s['hostname'])}</strong> "
            f"<span class='muted'>(avg {avg_u:.0f}% · peak {peak_u:.0f}%)</span></span>"
        )

    svg = (
        f"<div style='margin-bottom:6px;display:flex;flex-wrap:wrap;gap:4px;'>{''.join(legend_items)}</div>"
        f"<svg viewBox='0 0 {width} {height}' style='width:100%;height:auto;background:#0b1120;"
        f"border:1px solid var(--border);border-radius:8px;display:block;'>"
        f"{''.join(grid_svg)}"
        f"{''.join(paths_svg)}"
        f"</svg>"
    )
    return (
        '<div class="card"><h2>Host Utilization Over Time (Last 24h · 30m Buckets)</h2>'
        '<div class="muted" style="margin-bottom:8px;font-size:12px;">'
        "Combines continuous OS CPU samples with 24h Cargo build/test busy duty per host."
        "</div>"
        f"{svg}</div>"
    )


def render_builds_tab(builds: dict[str, Any]) -> str:
    now = float(builds["now"])
    s = builds["summary"]
    hosts = builds.get("hosts") or []
    timeline = builds.get("utilization_timeline") or {}
    active = builds["active_jobs"]
    shapes = builds["shape_leaderboard"]
    crates = builds["crate_leaderboard"]
    phases = builds["phase_summary"]
    recent = builds["recent_jobs"]

    kpis = f"""
    <div class="kpi-grid">
      <div class="kpi"><div class="muted">Active Builds / Hosts Online</div><div class="val">{s['active_count']} <span class="muted" style="font-size:14px;">on {s.get('reachable_hosts', 0)}/{s.get('host_count', 0)} hosts</span></div><div class="muted">{s['finished_count_24h']} jobs in last 24h</div></div>
      <div class="kpi"><div class="muted">Compile &amp; Test Execution</div><div class="val">{_esc(_fmt_dur(s['total_cmd_sec']))}</div><div class="muted">Sync/prep: {_esc(_fmt_dur(s['total_prep_sec']))}</div></div>
      <div class="kpi"><div class="muted">Slot Queue Wait</div><div class="val">{_esc(_fmt_dur(s['total_queue_sec']))}</div><div class="muted">{s['queue_share_pct']:.1f}% of Cargo wall time</div></div>
      <div class="kpi"><div class="muted">Top Bottleneck Crate</div><div class="val" style="font-size:16px;">{_esc(crates[0]['package'] if crates else '-')}</div><div class="muted">{crates[0]['share_pct'] if crates else 0.0:.0f}% of build/test time</div></div>
    </div>
    """

    hosts_card = _render_hosts_card(hosts)
    timeline_card = _render_utilization_svg(timeline)

    active_html = ""
    if active:
        a_rows: list[str] = []
        for j in active:
            it_link = (
                f"<a class='item-link' href='{_esc(item_href(str(j['factory_item'])))}'>{_esc(j['factory_item'])}</a>"
                if j.get("factory_item")
                else f"<code>{_esc(j['worktree_slug'])}</code>"
            )
            host_lbl = str(j.get("hostname") or j["host"])
            a_rows.append(
                f"<tr><td>{it_link}<div class='muted'>{_esc(j['shape'])}</div></td>"
                f"<td>{_esc(host_lbl)} · slot {_esc(j['slot'])}</td>"
                f"<td><span class='pulse pulse-ok'></span><strong>{_esc(_fmt_dur(j['cmd_sec']))}</strong></td></tr>"
            )
        active_html = (
            '<div class="card"><h2>Running on Build Hosts Right Now</h2>'
            f"<table><tr><th>Worktree &amp; Command</th><th>Host &amp; Slot</th><th>Elapsed</th></tr>{''.join(a_rows)}</table></div>"
        )

    if phases:
        p_rows = "".join(
            f"<tr>"
            f"<td><strong>{_esc(_HUMAN_PHASE_NAMES.get(p['phase'], p['phase']))}</strong>"
            f"<div class='prog-track' style='width:140px;'><div class='prog-fill' style='width:{min(100.0, float(p['share_pct']))}%;'></div></div></td>"
            f"<td>{p['count']}</td>"
            f"<td>{_esc(_fmt_dur(p['avg_sec']))}</td>"
            f"<td>{_esc(_fmt_dur(p['max_sec']))}</td>"
            f"<td><strong>{_esc(_fmt_dur(p['total_sec']))}</strong> <span class='muted'>({p['share_pct']:.0f}%)</span></td>"
            f"</tr>"
            for p in phases
        )
        phase_card = (
            '<div class="card"><h2>Where Factory Wall-Clock Time Goes (by Stage)</h2>'
            "<table><tr><th>Stage</th><th>Runs</th><th>Avg</th><th>Slowest</th><th>Total</th></tr>"
            f"{p_rows}</table></div>"
        )
    else:
        phase_card = ""

    if shapes:
        sh_rows = "".join(
            f"<tr>"
            f"<td><code>{_esc(sh['shape'])}</code>"
            f"<div class='prog-track' style='width:160px;'><div class='prog-fill' style='width:{min(100.0, float(sh['share_pct']))}%;'></div></div></td>"
            f"<td>{sh['count']}</td>"
            f"<td>{_esc(_fmt_dur(sh['avg_cmd_sec']))}</td>"
            f"<td class='muted'>{_esc(_fmt_dur(sh['avg_queue_sec']))}</td>"
            f"<td>{_esc(_fmt_dur(sh['max_sec']))}</td>"
            f"<td><strong>{_esc(_fmt_dur(sh['total_sec']))}</strong> <span class='muted'>({sh['share_pct']:.0f}%)</span></td>"
            f"</tr>"
            for sh in shapes
        )
        shapes_card = (
            '<div class="card"><h2>Slowest Build &amp; Test Commands (Last 24h, Ranked by Total Time)</h2>'
            "<table><tr><th>Command / Target</th><th>Runs</th><th>Avg Run</th><th>Avg Wait</th><th>Max</th><th>Total</th></tr>"
            f"{sh_rows}</table></div>"
        )
    else:
        shapes_card = (
            '<div class="card"><h2>Slowest Build &amp; Test Commands</h2>'
            '<p class="muted">No Cargo offload receipts recorded in the last 24h.</p></div>'
        )

    if recent:
        r_rows: list[str] = []
        for j in recent[:25]:
            it_cell = (
                f"<a class='item-link' href='{_esc(item_href(str(j['factory_item'])))}'>{_esc(j['factory_item'])}</a>"
                if j.get("factory_item")
                else f"<span class='muted'>{_esc(j['worktree_slug'][:22])}</span>"
            )
            if j["is_running"]:
                badge = "<span class='badge badge-warn'>Running</span>"
            elif j["exit_code"] == 0:
                badge = "<span class='badge badge-ok'>Pass</span>"
            else:
                badge = f"<span class='badge badge-bad'>Exit {_esc(j['exit_code'])}</span>"
            when_str = _fmt_ago(max(0.0, now - float(j["ended_at"])))
            host_lbl = str(j.get("hostname") or j["host"])
            r_rows.append(
                f"<tr>"
                f"<td>{it_cell}<div style='font-size:12px;margin-top:2px;'><code>{_esc(j['shape'])}</code></div></td>"
                f"<td>{badge}<div class='muted' style='font-size:11px;'>{_esc(host_lbl)}·s{_esc(j['slot'])}</div></td>"
                f"<td><strong>{_esc(_fmt_dur(j['cmd_sec']))}</strong>"
                f"<div class='muted' style='font-size:11px;'>wait {_esc(_fmt_dur(j['queue_sec']))} · sync {_esc(_fmt_dur(j['prep_sec']))}</div></td>"
                f"<td class='muted' style='white-space:nowrap;'>{_esc(when_str)}</td>"
                f"</tr>"
            )
        recent_card = (
            '<div class="card"><h2>Recent Build &amp; Test Runs</h2>'
            "<table><tr><th>Item &amp; Command</th><th>Status</th><th>Run / Wait</th><th>When</th></tr>"
            f"{''.join(r_rows)}</table></div>"
        )
    else:
        recent_card = ""

    return kpis + hosts_card + timeline_card + active_html + phase_card + shapes_card + recent_card
