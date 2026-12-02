"""Builds & Tests bottleneck analyzer for the Melody Software Factory (/builds, /api/builds).

Aggregates structured Cargo/test execution receipts from `<cargo_offload_dir>/requests/*/*/request.json`
alongside SQLite `phase_spans` and `landings` so slow crates, test targets, slot queue waits, and
push-gate bottlenecks are immediately visible.
"""

from __future__ import annotations

import html
import json
from pathlib import Path
import time
from typing import Any

from .config import FactoryConfig
from .state import FactoryStore
from .web_detail import item_href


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
    max_files: int = 250,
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
        slug = _worktree_slug_from_repo(str(data.get("repo") or ""))

        receipt = data.get("receipt") or {}
        exec_info = receipt.get("execution") or {}
        slot = str(exec_info.get("slot") or "-")

        prep_start = float(exec_info["preparation-started"]) if exec_info.get("preparation-started") else None
        prep_end = float(exec_info["preparation-finished"]) if exec_info.get("preparation-finished") else None
        cmd_start = float(exec_info["command-started"]) if exec_info.get("command-started") else None
        cmd_end = float(exec_info["command-finished"]) if exec_info.get("command-finished") else None

        if phase != "terminal":
            is_running = True
            cmd_sec = max(0.0, ts_now - (cmd_start or prep_start or captured_at))
            prep_sec = max(0.0, (prep_end - prep_start)) if (prep_start and prep_end) else float(data.get("capture_seconds") or 0.0)
            queue_sec = max(0.0, (prep_start - captured_at)) if prep_start else 0.0
            exit_code = None
        else:
            is_running = False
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
                "slot": slot,
                "is_running": is_running,
                "exit_code": exit_code,
                "captured_at": captured_at,
                "ended_at": cmd_end or mtime,
                "queue_sec": round(queue_sec, 2),
                "prep_sec": round(prep_sec, 2),
                "cmd_sec": round(cmd_sec, 2),
                "total_sec": round(total_sec, 2),
            }
        )
    return jobs


def build_builds_payload(
    config: FactoryConfig,
    store: FactoryStore,
    *,
    now: float | None = None,
) -> dict[str, Any]:
    ts_now = time.time() if now is None else now
    offload_dir = getattr(config, "cargo_offload_dir", None)
    if offload_dir is None:
        default_offload = Path.home() / ".cache" / "melody-cargo-offload"
        if default_offload.is_dir():
            offload_dir = default_offload

    jobs = scan_cargo_offload_jobs(offload_dir, now=ts_now)
    known_items = {row.item.lower().replace(".", "-"): row.item for row in store.list_items()}
    for j in jobs:
        j["factory_item"] = known_items.get(j["worktree_slug"])

    active_jobs = [j for j in jobs if j["is_running"]]
    finished_jobs = [j for j in jobs if not j["is_running"] and j["total_sec"] > 0.0]

    total_cmd_sec = sum(j["cmd_sec"] for j in finished_jobs)
    total_queue_sec = sum(j["queue_sec"] for j in finished_jobs)
    total_prep_sec = sum(j["prep_sec"] for j in finished_jobs)
    grand_cargo_sec = max(0.001, total_cmd_sec + total_queue_sec + total_prep_sec)

    # Group by shape -> Top Time Hogs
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

    # Group by crate/package -> Top Crates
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

    # Factory pipeline phase split from SQLite phase_spans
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
            "finished_count_24h": len(finished_jobs),
            "total_cmd_sec": round(total_cmd_sec, 1),
            "total_queue_sec": round(total_queue_sec, 1),
            "total_prep_sec": round(total_prep_sec, 1),
            "queue_share_pct": round((total_queue_sec / grand_cargo_sec) * 100.0, 1) if finished_jobs else 0.0,
        },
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


def render_builds_tab(builds: dict[str, Any]) -> str:
    now = float(builds["now"])
    s = builds["summary"]
    active = builds["active_jobs"]
    shapes = builds["shape_leaderboard"]
    crates = builds["crate_leaderboard"]
    phases = builds["phase_summary"]
    recent = builds["recent_jobs"]

    kpis = f"""
    <div class="kpi-grid">
      <div class="kpi"><div class="muted">Active Builds / Tests Now</div><div class="val">{s['active_count']}</div><div class="muted">{s['finished_count_24h']} jobs in last 24h</div></div>
      <div class="kpi"><div class="muted">Compile &amp; Test Execution</div><div class="val">{_esc(_fmt_dur(s['total_cmd_sec']))}</div><div class="muted">Sync/prep: {_esc(_fmt_dur(s['total_prep_sec']))}</div></div>
      <div class="kpi"><div class="muted">Slot Queue Wait</div><div class="val">{_esc(_fmt_dur(s['total_queue_sec']))}</div><div class="muted">{s['queue_share_pct']:.1f}% of Cargo wall time</div></div>
      <div class="kpi"><div class="muted">Top Bottleneck Crate</div><div class="val" style="font-size:16px;">{_esc(crates[0]['package'] if crates else '-')}</div><div class="muted">{crates[0]['share_pct'] if crates else 0.0:.0f}% of build/test time</div></div>
    </div>
    """

    # 1. Active Build/Test Jobs right now (if any)
    active_html = ""
    if active:
        a_rows: list[str] = []
        for j in active:
            it_link = (
                f"<a class='item-link' href='{_esc(item_href(str(j['factory_item'])))}'>{_esc(j['factory_item'])}</a>"
                if j.get("factory_item")
                else f"<code>{_esc(j['worktree_slug'])}</code>"
            )
            a_rows.append(
                f"<tr><td>{it_link}<div class='muted'>{_esc(j['shape'])}</div></td>"
                f"<td>{_esc(j['host'])} · slot {_esc(j['slot'])}</td>"
                f"<td><span class='pulse pulse-ok'></span><strong>{_esc(_fmt_dur(j['cmd_sec']))}</strong></td></tr>"
            )
        active_html = (
            '<div class="card"><h2>Running on Build Host Right Now</h2>'
            f"<table><tr><th>Worktree &amp; Command</th><th>Slot</th><th>Elapsed</th></tr>{''.join(a_rows)}</table></div>"
        )

    # 2. Where Factory Wall-Clock Time Goes (Pipeline Phases)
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

    # 3. Top Cargo Build & Test Time Hogs (Leaderboard by Command Shape)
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

    # 4. Recent Individual Build & Test Jobs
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
            r_rows.append(
                f"<tr>"
                f"<td>{it_cell}<div style='font-size:12px;margin-top:2px;'><code>{_esc(j['shape'])}</code></div></td>"
                f"<td>{badge}<div class='muted' style='font-size:11px;'>{_esc(j['host'])}·s{_esc(j['slot'])}</div></td>"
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

    return kpis + active_html + phase_card + shapes_card + recent_card
