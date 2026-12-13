"""Clean, human-first Item and Run detail pages for the Melody Software Factory."""

from __future__ import annotations

from dataclasses import asdict
import html
import os
from pathlib import Path
import re
import stat
import subprocess
import time
from typing import Any
from urllib.parse import quote

from .bandit import normalize_melody_class
from .config import FactoryConfig
from .markdown_render import render_markdown
from .state import FactoryStore, derive_item_group

_NOISY_LOG_SUBSTRINGS: tuple[str, ...] = (
    "failed to record rollout items: thread-store internal error",
)


def _esc(val: Any) -> str:
    return html.escape(str(val if val is not None else ""))


def item_href(item_id: str) -> str:
    return f"/item/{quote(str(item_id), safe='')}"


def run_href(run_id: str) -> str:
    return f"/run/{quote(str(run_id), safe='')}"


def _clean_log_lines(lines: list[str]) -> list[str]:
    return [
        ln for ln in lines
        if not any(noise in ln for noise in _NOISY_LOG_SUBSTRINGS)
    ]


def _safe_read_tail(
    candidate: Path | None,
    allowed_roots: tuple[Path, ...],
    *,
    max_bytes: int = 24576,
    max_lines: int = 120,
) -> str:
    if candidate is None:
        return ""
    try:
        if candidate.is_symlink():
            return ""
        resolved = candidate.resolve(strict=False)
        if not any(resolved.is_relative_to(root.resolve(strict=False)) for root in allowed_roots):
            return ""
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(str(resolved), flags)
        with os.fdopen(fd, "rb") as fh:
            st = os.fstat(fh.fileno())
            if not stat.S_ISREG(st.st_mode):
                return ""
            size = st.st_size
            if size > max_bytes:
                fh.seek(size - max_bytes)
            raw = fh.read().decode("utf-8", errors="replace")
        lines = raw.splitlines()
        if size > max_bytes and lines:
            lines = lines[1:]
        cleaned = _clean_log_lines(lines)
        return "\n".join(cleaned[-max_lines:])
    except OSError:
        return ""


def _detect_live_activity(
    config: FactoryConfig,
    run: dict[str, Any],
    *,
    now: float,
) -> dict[str, Any] | None:
    """Detect the freshest live activity signal (Cargo offload, worktree edits, agent transcript)."""
    import json as _json

    started = float(run.get("started_at") or 0.0)
    best_ts = 0.0
    best_label = ""

    def _consider(ts: float, label: str) -> None:
        nonlocal best_ts, best_label
        if ts > best_ts and ts >= started - 5.0:
            best_ts = ts
            best_label = label

    slug = str(run.get("worktree_slug") or "").strip()
    run_id = str(run.get("run_id") or "").strip()
    wt = (config.worktrees_root / slug) if slug else None
    if wt is not None and wt.is_dir():
        if (wt / ".git").exists():
            try:
                st_proc = subprocess.run(
                    ["git", "-c", "core.fsmonitor=false", "-C", str(wt), "status", "--porcelain"],
                    capture_output=True,
                    text=True,
                    timeout=2,
                    check=False,
                )
                if st_proc.returncode == 0:
                    for ln in st_proc.stdout.splitlines()[:40]:
                        rel = ln[3:].strip().split(" -> ")[-1].strip('"')
                        if not rel:
                            continue
                        try:
                            mt = (wt / rel).stat().st_mtime
                            _consider(mt, f"Edited {Path(rel).name}")
                        except OSError:
                            continue
            except (OSError, subprocess.SubprocessError):
                pass

        offload_dir = getattr(config, "cargo_offload_dir", None) or (Path.home() / ".cache" / "melody-cargo-offload")
        req_root = Path(offload_dir) / "requests"
        if req_root.is_dir():
            wt_str = str(wt)
            try:
                for rj in req_root.glob("*/*/request.json"):
                    try:
                        st_r = rj.stat()
                        if st_r.st_mtime < started - 5.0:
                            continue
                        rec = _json.loads(rj.read_text(encoding="utf-8", errors="replace"))
                        if isinstance(rec, dict) and str(rec.get("repo") or "") == wt_str:
                            latest_c = st_r.st_mtime
                            for child in rj.parent.iterdir():
                                try:
                                    latest_c = max(latest_c, child.stat().st_mtime)
                                except OSError:
                                    continue
                            _consider(latest_c, "Running Cargo on build PC")
                    except (OSError, ValueError):
                        continue
            except OSError:
                pass

    pool = str(run.get("pool") or "").strip().lower()
    if pool == "claude" and slug:
        claude_projects = Path.home() / ".claude" / "projects"
        if claude_projects.is_dir():
            try:
                for proj_dir in claude_projects.iterdir():
                    if slug not in proj_dir.name or not proj_dir.is_dir():
                        continue
                    for tf in proj_dir.glob("*.jsonl"):
                        try:
                            _consider(tf.stat().st_mtime, "Agent active in Claude session transcript")
                        except OSError:
                            continue
            except OSError:
                pass
    elif pool == "agy" and (slug or run_id):
        agy_brain = Path.home() / ".gemini" / "antigravity-cli" / "brain"
        if agy_brain.is_dir():
            try:
                for tf in agy_brain.glob("*/.system_generated/logs/transcript.jsonl"):
                    try:
                        mt = tf.stat().st_mtime
                        if mt <= best_ts or mt < started - 5.0:
                            continue
                        with tf.open("r", encoding="utf-8", errors="replace") as fh:
                            head_txt = fh.read(8192)
                        if (run_id and run_id in head_txt) or (slug and slug in head_txt):
                            _consider(mt, "Agent active in session transcript")
                    except OSError:
                        continue
            except OSError:
                pass

    if best_ts <= 0.0:
        return None
    age_sec = max(0.0, now - best_ts)
    return {"ts": best_ts, "age_sec": age_sec, "label": f"{best_label} ({_fmt_dur(age_sec)} ago)"}


def _worktree_diff_summary(config: FactoryConfig, item_id: str, base_sha: str | None) -> str:
    slug = item_id.lower().replace(".", "-")
    wt_root = config.worktrees_root.resolve(strict=False)
    wt = (config.worktrees_root / slug).resolve(strict=False)
    if not wt.is_relative_to(wt_root) or not (wt / ".git").is_file():
        return ""
    chunks: list[str] = []
    git_base = ["git", "-c", "core.fsmonitor=false", "-C", str(wt)]
    try:
        head_p = subprocess.run(
            [*git_base, "log", "-n", "3", "--oneline"],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
        if head_p.returncode == 0 and head_p.stdout.strip():
            chunks.append("# Recent branch commits\n" + head_p.stdout.strip())
        if base_sha and re.fullmatch(r"[0-9a-f]{40}", base_sha):
            stat_p = subprocess.run(
                [*git_base, "diff", "--stat", "--no-renames", base_sha, "HEAD", "--"],
                capture_output=True,
                text=True,
                timeout=2,
                check=False,
            )
            if stat_p.returncode == 0 and stat_p.stdout.strip():
                chunks.append(f"# Committed diff vs {base_sha[:10]}\n" + stat_p.stdout.strip())
        dirty_p = subprocess.run(
            [*git_base, "status", "--short"],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
        if dirty_p.returncode == 0 and dirty_p.stdout.strip():
            chunks.append("# Uncommitted working tree files\n" + dirty_p.stdout.strip())
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return "\n\n".join(chunks)


def _fmt_dur(seconds: float) -> str:
    secs = max(0.0, float(seconds))
    if secs < 60.0:
        return f"{secs:.0f}s"
    mins = secs / 60.0
    if mins < 60.0:
        return f"{mins:.1f}m"
    hrs = int(mins // 60)
    rem = int(mins % 60)
    return f"{hrs}h {rem}m"


def _format_duration_min(run: dict[str, Any], now: float) -> str:
    start = float(run.get("started_at") or 0.0)
    if start <= 0.0:
        return "-"
    end = float(run["ended_at"]) if run.get("ended_at") else now
    return _fmt_dur(end - start)


def _human_phase_label(phase: str | None) -> str:
    mapping = {
        "development_plan_drafting": "Preparing development plan",
        "development_plan_reviewing": "Reviewing development plan",
        "worker_exec": "Editing & testing",
        "pc_cargo": "Running Cargo on PC",
        "adversarial_review": "Subtractive pre-screen",
        "review_chair": "Review Chair ruling",
        "push_gate": "Running push-gate",
        "worktree_setup": "Preparing worktree",
    }
    return mapping.get(str(phase or ""), str(phase or "Working"))


def _human_item_badge(status: str) -> str:
    labels = {
        "running": ("Running now", "badge-warn"),
        "queued": ("Queued", "badge-warn"),
        "ready_to_land": ("Pre-screened · Ready for gate", "badge-ok"),
        "landed": ("Landed on master", "badge-ok"),
        "paused_escalated": ("Paused · Proxy reviewing", "badge-warn"),
        "parked_for_doug": ("Parked · Reserved for Doug (via agy)", "badge-bad"),
        "paused_diagnosis": ("Paused · Diagnosis ready", "badge-bad"),
        "paused_spec_feedback": ("Waiting on spec update", "badge-warn"),
        "parked_score_gap": ("Parked · Score compiler gap", "badge-warn"),
    }
    txt, cls = labels.get(status, (status.replace("_", " "), "badge-bad"))
    return f'<span class="badge {cls}">{_esc(txt)}</span>'


def _describe_attempt_outcome(
    run: dict[str, Any],
    review: dict[str, Any] | None,
    gate_span: dict[str, Any] | None,
    item_status: str,
) -> tuple[str, str]:
    """Return `(human_label, badge_class)` for a single attempt."""
    st = str(run.get("status") or "")
    fcls = str(run.get("failure_class") or "")
    exit_code = run.get("exit_code")

    if st == "running":
        return (f"Running · {_human_phase_label(run.get('current_phase'))}", "badge-warn")
    if st == "stopped" or exit_code in {-15, 137, 143}:
        return ("Stopped / Interrupted", "badge-warn")
    if fcls.startswith("gate_rc:") or (gate_span and str(gate_span.get("detail", "")).startswith("rc=") and gate_span.get("detail") != "rc=0"):
        rc = fcls.split(":", 1)[1] if ":" in fcls else str(gate_span.get("detail", "")).replace("rc=", "")
        hint = ": tool missing on PATH" if rc == "127" else ""
        return (f"Pre-screened · Push-Gate Failed (exit {rc}{hint})", "badge-bad")
    if review is not None and review.get("verdict") == "reject":
        reason = str(review.get("rejection_reason") or "rejected").replace("_", " ")
        return (f"Rejected in Review · {reason}", "badge-bad")
    if fcls.startswith("review_reject:"):
        reason = fcls.split(":", 1)[1].replace("_", " ")
        return (f"Rejected in Review · {reason}", "badge-bad")
    if review is not None and review.get("verdict") == "approve":
        if item_status == "landed":
            return ("Landed on master", "badge-ok")
        return ("Pre-screened", "badge-ok")
    if st == "succeeded":
        return ("Completed", "badge-ok")
    if exit_code is not None and int(exit_code) != 0:
        return (f"Worker Exited ({exit_code})", "badge-bad")
    return (st.replace("_", " ").title() or "Failed", "badge-bad")


def _associate_gate_spans(
    runs: list[dict[str, Any]],
    spans: list[dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    """Match `land-<item>-...` `push_gate` spans to the run that immediately preceded them."""
    gate_spans = [s for s in spans if s.get("phase") == "push_gate"]
    asc_runs = sorted(runs, key=lambda r: float(r.get("started_at") or 0.0))
    by_run: dict[str, dict[str, Any]] = {}
    for gs in gate_spans:
        g_start = float(gs.get("started_at") or 0.0)
        candidate_run: dict[str, Any] | None = None
        for r in asc_runs:
            r_end = float(r.get("ended_at") or 0.0)
            if r_end > 0.0 and r_end <= g_start + 5.0:
                candidate_run = r
        if candidate_run is not None:
            by_run[str(candidate_run["run_id"])] = gs
    return by_run


def build_item_detail_payload(
    config: FactoryConfig,
    store: FactoryStore,
    item_id: str,
) -> dict[str, Any] | None:
    row = store.get_item(item_id)
    if row is None:
        return None
    now = time.time()
    runs = store.list_runs(item=item_id, limit=30)
    reviews = store.list_reviews(item=item_id, limit=30)
    chair_rulings = store.list_chair_rulings(item=item_id, limit=30)
    steward_actions = store.list_steward_actions(item=item_id, limit=20)
    proxy_decisions = store.list_proxy_decisions(item=item_id, limit=20)
    spans = store.list_phase_spans(item=item_id, limit=80)
    allowed_roots = (config.effective_runs_dir, config.worktrees_root)

    latest_run = runs[0] if runs else None
    latest_log_tail = ""
    latest_result_text = ""
    latest_worker_exited = False
    base_sha: str | None = None
    if latest_run is not None:
        run_id = str(latest_run["run_id"])
        base_sha = latest_run.get("base_sha")
        log_p = (
            Path(str(latest_run["log_path"]))
            if latest_run.get("log_path")
            else (config.effective_runs_dir / run_id / "worker.log")
        )
        latest_log_tail = _safe_read_tail(log_p, allowed_roots, max_bytes=20480, max_lines=80)
        latest_worker_exited = (config.effective_runs_dir / run_id / "exit.json").is_file()
        res_p = config.effective_runs_dir / run_id / "worker_result.txt"
        latest_result_text = _safe_read_tail(res_p, allowed_roots, max_bytes=16384, max_lines=80)

    gate_logs: dict[str, str] = {}
    for s in spans:
        if s.get("phase") == "push_gate":
            s_run_id = str(s.get("run_id") or "")
            gl_path = config.effective_runs_dir / f"{s_run_id}.log"
            tail = _safe_read_tail(gl_path, allowed_roots, max_bytes=12288, max_lines=45)
            if tail:
                gate_logs[s_run_id] = tail

    item_dict = asdict(row)
    item_dict["melody_class"] = normalize_melody_class(row.task_class)
    est_map = store.compute_item_clock_estimates(now=now)
    item_dict.update(est_map.get(item_id, {}))
    gid, gtitle = derive_item_group(row.item, row.group_id, row.group_title)
    item_dict["resolved_group_id"] = gid
    item_dict["resolved_group_title"] = gtitle
    all_items = store.list_items()
    all_by_id = {x.item: x for x in all_items}
    active_by_item = {str(r['item']): r for r in store.list_active_runs()}
    dependencies: list[dict[str, Any]] = []
    for dep_id in row.depends_on:
        d_row = all_by_id.get(dep_id)
        d_run = active_by_item.get(dep_id)
        d_status = d_row.status if d_row else 'missing'
        d_ready = bool(d_row and (d_row.status == 'landed' or (d_row.status == 'ready_to_land' and d_row.head_sha)))
        dependencies.append(
            {
                "item": dep_id,
                "title": d_row.title if d_row else "",
                "status": d_status,
                "phase": _human_phase_label(d_run.get("current_phase")) if d_run else d_status.replace("_", " "),
                "satisfied_for_start": d_ready,
            }
        )
    # Build transitive downstream DAG in actual execution order (longest-path topological waves)
    active_children: dict[str, list[str]] = {}
    for other in all_items:
        if other.status in {"cancelled", "abandoned", "parked"}:
            continue
        for dep_id in other.depends_on:
            active_children.setdefault(dep_id, []).append(other.item)
    for k in active_children:
        active_children[k].sort()

    # Collect all reachable downstream nodes from item_id
    reachable: set[str] = set()
    stack = list(active_children.get(item_id, []))
    while stack:
        cur = stack.pop()
        if cur == item_id or cur in reachable or cur not in all_by_id:
            continue
        reachable.add(cur)
        stack.extend(active_children.get(cur, []))

    # Longest-path depth from item_id within the reachable subgraph (so prerequisites always appear before dependents)
    depth_map: dict[str, int] = {item_id: 0}
    for _ in range(len(reachable) + 1):
        changed = False
        for nid in reachable:
            n_row = all_by_id[nid]
            best = 0
            for dep_id in n_row.depends_on:
                if dep_id in depth_map:
                    best = max(best, depth_map[dep_id] + 1)
            if best > depth_map.get(nid, 0):
                depth_map[nid] = best
                changed = True
        if not changed:
            break

    downstream_nodes: list[dict[str, Any]] = []
    terminal_milestones: list[str] = []
    ordered_ids = sorted(reachable, key=lambda x: (depth_map.get(x, 1), x))
    for cid in ordered_ids[:40]:
        c_row = all_by_id[cid]
        has_active_kids = any(k in reachable for k in active_children.get(cid, []))
        is_leaf = not has_active_kids
        if is_leaf:
            terminal_milestones.append(cid)
        downstream_nodes.append(
            {
                "item": cid,
                "title": c_row.title,
                "status": c_row.status,
                "depth": max(1, depth_map.get(cid, 1)),
                "is_leaf": is_leaf,
            }
        )
    downstream_remaining = sum(1 for n in downstream_nodes if n["status"] != "landed")
    siblings: list[dict[str, Any]] = []
    if gid != "standalone":
        for other in all_items:
            o_gid, _ = derive_item_group(other.item, other.group_id, other.group_title)
            if o_gid == gid:
                siblings.append(
                    {
                        "item": other.item,
                        "title": other.title,
                        "status": other.status,
                    }
                )
    recovery = store._conn.execute(
        "SELECT * FROM gap_recoveries WHERE parent_item=? ORDER BY gap_id DESC LIMIT 1",
        (item_id,)).fetchone()
    from .completion_handoffs import page_payload as completion_payload
    from .development_plans import page_payload as development_plan_payload
    from .retrospective import list_retrospectives
    decisions = [dict(event) for event in store.list_open_needs_you(limit=10000) if event["item"] == item_id]
    for event in decisions:
        handoff = store._conn.execute("SELECT id FROM reviewed_handoffs WHERE event_id=?", (event['id'],)).fetchone()
        event['handoff_id'] = handoff['id'] if handoff else None
    return {
        "development_plan": development_plan_payload(store, config, item_id),
        "retrospectives": list_retrospectives(store, item=item_id, limit=10),
        "completion_handoff": completion_payload(store, item_id),
        "current_decisions": decisions,
        "recovery": dict(recovery) if recovery else None,
        "now": now,
        "item": item_dict,
        "dependencies": dependencies,
        "downstream_tree": downstream_nodes,
        "downstream_remaining": downstream_remaining,
        "terminal_milestones": terminal_milestones,
        "siblings": siblings,
        "runs": runs,
        "reviews": reviews,
        "chair_rulings": chair_rulings,
        "steward_actions": steward_actions,
        "proxy_decisions": proxy_decisions,
        "phase_spans": spans,
        "gate_logs": gate_logs,
        "latest_worker_exited": latest_worker_exited,
        "live_activity": (
            _detect_live_activity(config, latest_run, now=now)
            if latest_run is not None and latest_run.get("status") == "running" and not latest_worker_exited
            else None
        ),
        "latest_result_text": latest_result_text,
        "latest_log_tail": latest_log_tail,
        "worktree_diff_summary": _worktree_diff_summary(config, item_id, base_sha),
    }


def build_run_detail_payload(
    config: FactoryConfig,
    store: FactoryStore,
    run_id: str,
) -> dict[str, Any] | None:
    run = store.get_run(run_id)
    if run is None:
        return None
    item_id = str(run["item"])
    allowed_roots = (config.effective_runs_dir, config.worktrees_root)
    run_dir = config.effective_runs_dir / run_id
    log_p = Path(str(run["log_path"])) if run.get("log_path") else (run_dir / "worker.log")

    matching_reviews = [
        r for r in store.list_reviews(item=item_id, limit=50) if str(r.get("run_id")) == run_id
    ]
    return {
        "now": time.time(),
        "run": run,
        "reviews": matching_reviews,
        "phase_spans": store.list_phase_spans(run_id=run_id, limit=50),
        "brief_text": _safe_read_tail(run_dir / "brief.md", allowed_roots, max_bytes=24576, max_lines=120),
        "result_text": _safe_read_tail(run_dir / "worker_result.txt", allowed_roots, max_bytes=24576, max_lines=120),
        "log_tail": _safe_read_tail(log_p, allowed_roots, max_bytes=32768, max_lines=160),
    }


def _build_plain_summary(
    it: dict[str, Any],
    runs: list[dict[str, Any]],
    reviews_by_run: dict[str, dict[str, Any]],
    gates_by_run: dict[str, dict[str, Any]],
    now: float,
) -> str:
    total = len(runs)
    status = str(it.get("status") or "")
    needs_spec = bool(it.get("pipeline_stage") != "design" and it.get("spec_text") and not it.get("spec_approved_by"))
    needs_des = bool(it.get("design_text") and not it.get("design_approved_by"))
    if needs_des and not needs_spec:
        return "Waiting on your approval of the design below before starting implementation."
    if needs_spec:
        return "Waiting on your approval of the acceptance spec below before dispatching a worker."
    if status == "landed":
        sha = str(it.get("head_sha") or "")[:10]
        return f"Completed and landed onto master ({sha}) after {max(1, total)} attempt(s)."
    if status == "ready_to_land":
        return "Code changes passed cold cross-vendor review and are queued for batch push-gate landing."

    parts: list[str] = []
    if runs:
        latest = runs[0]
        latest_num = total
        model_lbl = f"{latest.get('pool') or '-'} · {latest.get('model') or '-'} ({latest.get('effort') or 'high'})"
        dur = _format_duration_min(latest, now)
        if latest.get("status") == "running":
            phase = _human_phase_label(latest.get("current_phase"))
            parts.append(f"<strong>Attempt #{latest_num}</strong> is running now on <code>{_esc(model_lbl)}</code> — {_esc(phase)} ({_esc(dur)} elapsed).")
            if len(runs) >= 2:
                prev = runs[1]
                prev_rev = reviews_by_run.get(str(prev["run_id"]))
                prev_gate = gates_by_run.get(str(prev["run_id"]))
                prev_lbl, _ = _describe_attempt_outcome(prev, prev_rev, prev_gate, status)
                parts.append(f"Previous attempt (#{latest_num - 1}) outcome: <strong>{_esc(prev_lbl)}</strong>.")
        else:
            rev = reviews_by_run.get(str(latest["run_id"]))
            gate = gates_by_run.get(str(latest["run_id"]))
            lbl, _ = _describe_attempt_outcome(latest, rev, gate, status)
            parts.append(f"Latest attempt (#{latest_num} on <code>{_esc(model_lbl)}</code>) finished with: <strong>{_esc(lbl)}</strong>.")
    elif status == "queued":
        parts.append("Queued and waiting for the next 60-second factory tick to dispatch a worker.")

    if it.get("diagnosis_note"):
        parts.append(f"Guidance note: <em>{_esc(it['diagnosis_note'])}</em>")
    elif it.get("park_reason") and status.startswith(("paused", "parked")):
        parts.append(f"Reason: {_esc(it['park_reason'])}")

    return " ".join(parts) or f"Current state: {_esc(status)}."


def _extract_plain_goal(it: dict[str, Any]) -> str:
    """Return human_summary if set, else extract a clean plain-English goal sentence from ## Outcome."""
    explicit = str(it.get("human_summary") or "").strip()
    if explicit:
        return explicit
    spec = str(it.get("spec_text") or "")
    in_outcome = False
    for raw_ln in spec.splitlines():
        ln = raw_ln.strip()
        if ln.lower().startswith("## outcome"):
            in_outcome = True
            continue
        if in_outcome:
            if ln.startswith("## "):
                break
            if ln:
                # Unwrap inline code backticks and strip leading bullet markers without deleting nouns/paths!
                cleaned = re.sub(r"^[-*]\s+", "", ln)
                cleaned = re.sub(r"`([^`]+)`", r"\1", cleaned)
                cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
                if cleaned:
                    return cleaned
    return str(it.get("title") or "")


def _format_item_clock_line(it: dict[str, Any]) -> str:
    fp = float(it.get("first_pass_hours") or it.get("estimated_hours") or 0.4)
    sc = float(it.get("scaled_hours") or (fp / 0.7 + 0.08))
    el = float(it.get("elapsed_hours") or 0.0)
    rem = float(it.get("remaining_scaled_hours") or 0.0)
    rate_pct = round(float(it.get("effective_class_pass_rate") or 0.70) * 100)
    st = str(it.get("status") or "")
    if st == "landed":
        return f"Completed in {el:.1f}h actual clock time (estimated {fp:.1f}h first-pass · {sc:.1f}h failure/gate-scaled)."
    if st == "ready_to_land":
        return f"{fp:.1f}h first-pass · {sc:.1f}h scaled ({rate_pct}% class pass rate) · {el:.1f}h elapsed (~{rem:.1f}h gate wait left)."
    if el > 0.02:
        return f"{fp:.1f}h first-pass · {sc:.1f}h scaled ({rate_pct}% class pass rate) · {el:.1f}h elapsed (~{rem:.1f}h remaining)."
    return f"{fp:.1f}h first-pass · {sc:.1f}h failure/gate-scaled ({rate_pct}% class pass rate + push-gate)."


def _build_human_card_bullets(
    it: dict[str, Any],
    detail: dict[str, Any],
    runs: list[dict[str, Any]],
) -> tuple[str, str, str]:
    """Return `(goal_sentence, progress_sentence, status_sentence)` in plain English."""
    goal = _extract_plain_goal(it)
    status = str(it.get("status") or "")
    needs_spec = bool(it.get("spec_text") and not it.get("spec_approved_by"))
    needs_des = bool(it.get("design_text") and not it.get("design_approved_by"))

    diff_txt = str(detail.get("worktree_diff_summary") or "")
    stat_m = re.search(r"(\d+) files? changed(?:, (\d+) insertions?\(\+\))?(?:, (\d+) deletions?\(-\))?", diff_txt)
    if status == "landed":
        progress = "Finished, verified by push-gate, and merged onto master."
    elif stat_m:
        f_cnt = stat_m.group(1)
        ins = stat_m.group(2)
        dels = stat_m.group(3)
        delta_bits = []
        if ins:
            delta_bits.append(f"+{ins}")
        if dels:
            delta_bits.append(f"-{dels}")
        delta_str = f" ({' / '.join(delta_bits)} lines)" if delta_bits else ""
        progress = f"Updated {f_cnt} file(s){delta_str} on the feature branch."
    elif runs:
        progress = f"{len(runs)} attempt(s) run so far; exploring and testing changes."
    else:
        progress = "No code changes written yet."

    if needs_des and not needs_spec:
        right_now = "Needs your approval on the design below before implementation starts."
    elif needs_spec and it.get("design_text"):
        right_now = "Design is pre-screened (not yet approved) — awaiting your review below before any build starts."
    elif needs_spec:
        right_now = "Needs your approval on the spec below before work starts."
    elif status == "landed":
        right_now = "Complete — nothing needed from you."
    elif status == "ready_to_land":
        right_now = ("Review passed. Merging is on hold." if it.get("hold_landing")
                     else "Review passed. Waiting for final checks and merge.")
    elif status == "running" and runs:
        latest = runs[0]
        ph = str(latest.get("current_phase") or "")
        run_dir_exited = bool(latest.get("ended_at"))
        if ph in {"development_plan_drafting", "development_plan_reviewing"}:
            right_now = _human_phase_label(ph) + ". Coding starts after plan approval."
        elif ph == "adversarial_review" or run_dir_exited or "Cold code review" in _human_phase_label(ph):
            right_now = "Nothing needed from you — coding is done and an independent reviewer is checking the changes before merging."
        elif ph == "pc_cargo":
            right_now = "Nothing needed from you — running build and test checks on the build PC right now."
        elif it.get("pipeline_stage") == "design":
            right_now = "Nothing needed from you — drafting the design document right now (you'll review it once cold design review finishes)."
        else:
            right_now = "Nothing needed from you — a worker is actively editing and testing on the branch right now."
    elif status == "paused_diagnosis":
        right_now = "The factory is diagnosing the problem and assessing the next repair."
    elif status == "paused_escalated":
        note = str(it.get("diagnosis_note") or it.get("park_reason") or "hit repeated failures")
        right_now = f"Paused and waiting on your direction ({note}). Leave a note below to resume."
    elif status == "parked_score_gap":
        recovery = detail.get("recovery") or {}
        stage = recovery.get("status")
        messages = {
            "draft": "Preparing a repair spec from the diagnosed compiler gap.",
            "proxy": "Your Proxy is checking whether the repair fits existing authorization.",
            "review": "An independent reviewer is checking the exact repair spec.",
            "materialize": "Repair authorization and review passed; queueing the prerequisite.",
            "dispatched": f"Waiting for repair {recovery.get('repair_item')} to land; then this task resumes automatically.",
            "parked_for_doug": "The repair crosses a reserved decision; your Proxy has requested your direction.",
            "paused_diagnosis": "Repair spec review reached its retry limit and needs whole-path diagnosis.",
            "cancelled": "The repair was cancelled; an explicit diagnosed restart is required.",
            "superseded": "The gap or its resolution changed; recovery is being reconciled.",
        }
        right_now = messages.get(stage, "The factory is diagnosing the missing compiler capability.")
        if recovery.get("last_error"):
            right_now += " Latest preparation error: " + str(recovery["last_error"])
    elif status == "queued":
        blockers = [d for d in (detail.get("dependencies") or []) if not d.get("satisfied_for_start")]
        if blockers:
            b_desc = ", ".join(f"{b['item']} ({b['phase']})" for b in blockers)
            right_now = f"Nothing needed from you — waiting on prerequisite {b_desc}; starts automatically as soon as it passes review."
        else:
            right_now = "Nothing needed from you — ready to start on the next factory tick."
    else:
        right_now = f"Status: {status.replace('_', ' ')}."

    return (goal, progress, right_now)


def _status_glyph(status: str) -> str:
    if status == "landed":
        return "✓"
    if status == "running":
        return "●"
    if status == "ready_to_land":
        return "◐"
    return "○"


def _render_milestone_tree_card(it: dict[str, Any], detail: dict[str, Any]) -> str:
    deps = detail.get("dependencies") or []
    downstream = detail.get("downstream_tree") or []
    if not deps and not downstream:
        return ""

    item_id = str(it.get("item") or "")
    status = str(it.get("status") or "")
    remaining = int(detail.get("downstream_remaining") or 0)
    milestones = [str(m) for m in (detail.get("terminal_milestones") or [])]

    parts: list[str] = ['<div class="card"><h2>Milestone &amp; dependency path</h2>']

    if downstream:
        if remaining > 0:
            ms_txt = (
                " toward " + ", ".join(f'<a class="item-link" href="{_esc(item_href(m))}">{_esc(m)}</a>' for m in milestones[:4])
                if milestones
                else ""
            )
            parts.append(f'<p>Blocking <strong>{remaining} remaining item(s)</strong>{ms_txt}.</p>')
        else:
            parts.append('<p class="muted">All downstream items have landed.</p>')
    else:
        unmet = sum(1 for d in deps if not d.get("satisfied_for_start"))
        if unmet:
            parts.append(f'<p>Waiting on <strong>{unmet} prerequisite(s)</strong>; no downstream items depend on this task.</p>')
        else:
            parts.append('<p class="muted">All prerequisites satisfied; milestone leaf (no downstream items depend on this task).</p>')

    if deps:
        dep_bits: list[str] = []
        for d in deps:
            did = str(d["item"])
            dst = str(d.get("status") or "")
            dep_bits.append(
                f'<a class="sib-pill" href="{_esc(item_href(did))}">{_status_glyph(dst)} {_esc(did)} &middot; {_esc(dst.replace("_", " "))}</a>'
            )
        parts.append(
            '<div style="margin:8px 0;display:flex;gap:6px;flex-wrap:wrap;align-items:center;">'
            '<span class="muted" style="font-size:12px;">Prerequisites:</span>'
            + "".join(dep_bits)
            + "</div>"
        )

    parts.append(
        f'<div style="margin:8px 0 4px 0;font-weight:700;">&#9654; {_esc(item_id)} '
        f'<span class="muted" style="font-weight:400;">&middot; {_esc(status.replace("_", " "))} (you are here)</span></div>'
    )

    if downstream:
        waves: dict[int, list[dict[str, Any]]] = {}
        for node in downstream:
            waves.setdefault(max(1, int(node.get("depth") or 1)), []).append(node)
        wave_blocks: list[str] = []
        for idx, wave_num in enumerate(sorted(waves)):
            w_nodes = waves[wave_num]
            if idx > 0:
                wave_blocks.append('<div class="muted" style="text-align:center;font-size:13px;line-height:1.1;margin:2px 0;">&darr;</div>')
            wave_hdr = (
                f"Step {wave_num} · unblocks next"
                if wave_num == 1
                else (f"Step {wave_num} · {len(w_nodes)} in parallel" if len(w_nodes) > 1 else f"Step {wave_num}")
            )
            inner_rows: list[str] = []
            for node in w_nodes:
                nid = str(node["item"])
                nst = str(node.get("status") or "")
                ntitle = str(node.get("title") or "")
                if len(ntitle) > 72:
                    ntitle = ntitle[:69] + "..."
                leaf_tag = ' <span class="badge badge-ok" style="font-size:10px;padding:1px 6px;">milestone</span>' if node.get("is_leaf") else ""
                inner_rows.append(
                    f'<div style="padding:3px 0;font-size:13px;">'
                    f'<span>{_status_glyph(nst)}</span> '
                    f'<a class="item-link" href="{_esc(item_href(nid))}">{_esc(nid)}</a>'
                    f'{leaf_tag} '
                    f'<span class="muted">&middot; {_esc(nst.replace("_", " "))}</span>'
                    f'<div class="muted" style="font-size:12px;margin-left:16px;">{_esc(ntitle)}</div>'
                    f'</div>'
                )
            wave_blocks.append(
                f'<div style="border:1px solid rgba(148,163,184,0.22);border-radius:8px;padding:6px 10px;margin:2px 0;">'
                f'<div class="muted" style="font-size:11px;font-weight:700;text-transform:uppercase;letter-spacing:0.03em;margin-bottom:2px;">{_esc(wave_hdr)}</div>'
                + "".join(inner_rows)
                + "</div>"
            )
        parts.append(
            '<div class="muted" style="text-align:center;font-size:13px;line-height:1.1;margin:4px 0 2px 0;">&darr;</div>'
            + "".join(wave_blocks)
        )

    parts.append("</div>")
    return "".join(parts)


def render_item_detail_page(detail: dict[str, Any], csrf_token: str) -> str:
    now = float(detail["now"])
    it = detail["item"]
    item_id = str(it["item"])
    runs = detail["runs"]
    reviews = detail["reviews"]
    spans = detail["phase_spans"]
    gate_logs: dict[str, str] = detail.get("gate_logs") or {}
    self_url = item_href(item_id)

    reviews_by_run: dict[str, dict[str, Any]] = {}
    for rv in reviews:
        rid = str(rv.get("run_id") or "")
        if rid and rid not in reviews_by_run:
            reviews_by_run[rid] = rv

    chair_by_run: dict[str, dict[str, Any]] = {}
    for cr in detail.get("chair_rulings") or []:
        rid = str(cr.get("run_id") or "")
        if rid and rid not in chair_by_run:
            chair_by_run[rid] = cr

    spans_by_run: dict[str, list[dict[str, Any]]] = {}
    for sp in spans:
        rid = str(sp.get("run_id") or "")
        spans_by_run.setdefault(rid, []).append(sp)
    gates_by_run = _associate_gate_spans(runs, spans)

    # Read-only dashboard: all steering happens via agy / factory.cli

    active_run = next((r for r in runs if r.get("status") == "running"), None)

    siblings = detail.get("siblings") or []
    group_banner = ""
    siblings_html = ""
    if it.get("resolved_group_id") and it.get("resolved_group_id") != "standalone":
        landed_cnt = sum(1 for s in siblings if s["status"] == "landed")
        tot_cnt = max(1, len(siblings))
        group_banner = (
            f"<div class='muted' style='font-size:12px;font-weight:700;color:var(--accent);margin-bottom:4px;'>"
            f"{_esc(it['resolved_group_title'])} &middot; {landed_cnt}/{tot_cnt} landed</div>"
        )
        if len(siblings) >= 2:
            sib_links: list[str] = []
            for s in siblings:
                sid = str(s["item"])
                if sid == item_id:
                    sib_links.append(f"<span class='sib-pill sib-current'>{_esc(sid)} (viewing)</span>")
                else:
                    sib_links.append(
                        f"<a class='sib-pill' href='{_esc(item_href(sid))}'>{_esc(sid)} &middot; {_esc(s['status'].replace('_', ' '))}</a>"
                    )
            siblings_html = (
                "<div style='margin-top:10px;display:flex;gap:6px;flex-wrap:wrap;align-items:center;'>"
                "<span class='muted' style='font-size:12px;'>Siblings in epic:</span>"
                + "".join(sib_links)
                + "</div>"
            )

    if runs and detail.get("latest_worker_exited") and runs[0].get("status") == "running":
        runs = [dict(runs[0], current_phase="adversarial_review"), *runs[1:]]
    goal_txt, prog_txt, now_txt = _build_human_card_bullets(it, detail, runs)
    development_plan = detail.get("development_plan") or {}
    if not development_plan.get("stale_context") and development_plan.get("state") in {"drafting", "reviewing"}:
        now_txt = ("Preparing the development plan before coding." if development_plan['state']=='drafting'
                   else "An independent reviewer is checking the development plan before coding.")
        if development_plan.get('retrospective'):
            now_txt = "The factory is documenting and reviewing the plan for this already-running attempt."
    clean_title = re.sub(r"^#\d+\s*·\s*", "", str(it.get("human_summary") or it["title"])).strip()

    steward_banner = ""
    s_acts = detail.get("steward_actions") or []
    if s_acts:
        sa0 = s_acts[0]
        steward_banner = (
            f"<div class='card' style='border-left:3px solid #f59e0b;'>"
            f"<div style='font-size:12px;font-weight:700;color:#fbbf24;margin-bottom:4px;'>"
            f"Factory Steward ({_esc(sa0.get('steward_pool'))}:{_esc(sa0.get('steward_model'))}) &middot; "
            f"{_esc(sa0.get('incident_kind'))} &rarr; {_esc(sa0.get('action'))}</div>"
            f"<div>{render_markdown(str(sa0.get('diagnosis') or ''), parse_leading_meta=False)}</div>"
            f"</div>"
        )

    proxy_banner = ""
    p_decs = [d for d in (detail.get("proxy_decisions") or []) if d.get("status") != "deferred"]
    if p_decs:
        pd0 = p_decs[0]
        p_lbl = "Parked for Doug (via agy)" if pd0.get("status") == "parked_for_doug" else "Doug's Proxy Guess (unreviewed by Doug)"
        proxy_banner = (
            f"<div class='card' style='border-left:3px solid #38bdf8;'>"
            f"<div style='font-size:12px;font-weight:700;color:#38bdf8;margin-bottom:4px;'>"
            f"{_esc(p_lbl)} &middot; {_esc(pd0.get('proxy_pool'))}:{_esc(pd0.get('proxy_model'))}</div>"
            f"<div style='font-size:13.5px;'><strong>{_esc(pd0.get('decision_made') or '')}</strong></div>"
            f"<div class='muted' style='margin-top:4px;'>Why: {_esc(pd0.get('why') or '')} &middot; Undo: {_esc(pd0.get('undo_how') or '')}</div>"
            f"</div>"
        )

    from .activity import last_action
    action_text = last_action(str(detail.get("latest_log_tail") or "")) or "Activity details unavailable"
    live_act = detail.get("live_activity")
    activity_html = ""
    if active_run is not None:
        activity_label = "Last worker action" if detail.get("latest_worker_exited") else "Last action"
        if live_act and live_act.get("label"):
            extra = (
                f'<br><span class="muted" style="font-size:12px;">Log: {_esc(action_text)}</span>'
                if action_text and action_text != "Activity details unavailable"
                else ""
            )
            activity_html = f'<p><strong>{activity_label}</strong><br>{_esc(live_act["label"])}{extra}</p>'
        else:
            activity_html = f'<p><strong>{activity_label}</strong><br>{_esc(action_text)}</p>'
    current_decisions = detail.get("current_decisions") or []
    attention_html = ""
    if current_decisions:
        now_txt = "Blocked pending your decision."
        attention_html = '<div class="callout"><strong>Needs your decision</strong>' + "".join(
            f'<p>{_esc(event["summary"])}</p>'
            + render_markdown(str(event.get("detail") or ""), parse_leading_meta=False)
            + (f'<a class="item-link" href="/handoff/{_esc(quote(str(event["handoff_id"]), safe=""))}">Read the exact changes</a>' if event.get("handoff_id") else "")
            for event in current_decisions
        ) + '</div>'
        proxy_banner = ""  # The current decision is above, not historical context.
    elif it.get("hold_landing") and it.get("status") != "landed":
        attention_html = ('<div class="callout"><strong>Merge hold</strong><p>'
                          + _esc(it.get("park_reason") or "The reason for this hold has not been recorded.") + '</p></div>')
    completion = detail.get("completion_handoff")
    if completion and completion['outcome'] == 'continue':
        attention_html += ('<div class="callout"><strong>Next step</strong><p>'
            + f'<a class="item-link" href="{_esc(item_href(completion["next_item"]))}">{_esc(completion["next_title"] or completion["next_item"])}</a>'
            + f' — {_esc(completion["next_status"])}</p><p>The design is delivered; the broader work continues here.</p></div>')
    elif completion and completion['outcome'] == 'complete':
        attention_html += '<div class="callout"><strong>Design-only goal complete</strong><p>' + _esc(completion['evidence']) + '</p></div>'
    history_notes = ""
    if proxy_banner or steward_banner:
        history_notes = ('<details class="card fold"><summary>Previous factory decisions</summary>'
                         + proxy_banner + steward_banner + '</details>')
    header_card = f"""
    <div style="margin-bottom:10px;"><a class="item-link" href="/">&larr; Factory overview</a></div>
    <div class="card">
      <div style="display:flex;justify-content:space-between;align-items:flex-start;gap:10px;flex-wrap:wrap;">
        <div>
          {group_banner}
          <h2 style="font-size:19px;margin-bottom:2px;">{_esc(clean_title)}</h2>
        </div>
        {_human_item_badge(str(it['status']))}
      </div>
      <p style="font-size:17px;line-height:1.6;margin:18px 0;">{_esc(now_txt)}</p>
      {activity_html}
      {attention_html}
      <p class="muted">Attempt {int(it.get('round_count') or 0)} &middot; {_esc(item_id)}</p>
      <details class="fold">
        <summary>Task context and estimates</summary>
        <p><strong>Goal</strong><br>{_esc(goal_txt)}</p>
        <p><strong>Branch changes</strong><br>{_esc(prog_txt)}</p>
        <p><strong>Time estimate</strong><br>{_esc(_format_item_clock_line(it))}</p>
        <p><strong>Technical title</strong><br>{_esc(it['title'])}</p>
        {siblings_html}
      </details>
    </div>
    """

    # 2. Unified Attempt History (newest first, numbered #N..#1)
    total_runs = len(runs)
    if runs:
        attempt_cards: list[str] = []
        for idx, r in enumerate(runs):
            att_num = total_runs - idx
            rid = str(r["run_id"])
            rv = reviews_by_run.get(rid)
            gs = gates_by_run.get(rid)
            outcome_lbl, outcome_cls = _describe_attempt_outcome(r, rv, gs, str(it["status"]))
            model_str = f"{r.get('pool') or '-'} · {r.get('model') or '-'} ({r.get('effort') or 'high'})"
            dur_str = _format_duration_min(r, now)

            # Build readable step pipeline for this attempt
            r_spans = sorted(
                spans_by_run.get(rid, []),
                key=lambda s: float(s.get("started_at") or 0.0),
            )
            step_pills: list[str] = []
            for sp in r_spans:
                ph = str(sp.get("phase") or "")
                if ph == "worktree_setup" or ph == "sealed_diff_check":
                    continue
                sdur = _fmt_dur(float(sp.get("duration_sec") or 0.0))
                if ph == "worker_exec":
                    step_pills.append(f"Coding: {sdur}")
                elif ph == "adversarial_review":
                    v_word = "Passed" if (rv and rv.get("verdict") == "approve" and rid not in chair_by_run) else "Flagged" if rid in chair_by_run else "Rejected"
                    step_pills.append(f"Pre-screen: {sdur} ({v_word})")
                elif ph == "review_chair":
                    cr_i = chair_by_run.get(rid)
                    if cr_i:
                        u_cnt = len(cr_i.get("upheld") or [])
                        o_cnt = len(cr_i.get("out_of_bounds") or [])
                        step_pills.append(f"Chair: {sdur} ({u_cnt} upheld, {o_cnt} out-of-bounds)")
                    else:
                        step_pills.append(f"Chair: {sdur}")
                else:
                    step_pills.append(f"{ph}: {sdur}")
            if gs is not None:
                gdur = _fmt_dur(float(gs.get("duration_sec") or 0.0))
                gdet = str(gs.get("detail") or "")
                gword = "Passed" if gdet == "rc=0" else f"Failed ({gdet.replace('rc=', 'exit ')})"
                step_pills.append(f"Push-Gate: {gdur} ({gword})")
            elif r.get("status") == "running":
                pc_note = f" · PC job {str(r['pc_job_id'])[:8]}" if r.get("pc_job_id") else ""
                step_pills.append(f"Now: {_human_phase_label(r.get('current_phase'))} ({dur_str}{pc_note})")

            pipeline_html = (
                f"<div class='muted' style='margin-top:6px;'>{' &rarr; '.join(_esc(p) for p in step_pills)}</div>"
                if step_pills
                else ""
            )

            rev_box = ""
            if rv is not None:
                is_ok = rv.get("verdict") == "approve"
                box_cls = "review-ok" if is_ok else "review-bad"
                rev_who = f"{rv['reviewer_pool']} · {rv['reviewer_model']}"
                verdict_title = (
                    f"Pre-screen Passed ({rev_who})"
                    if is_ok
                    else f"Pre-screen Rejected ({rev_who} — {str(rv.get('rejection_reason') or '').replace('_', ' ')})"
                )
                cr_card = ""
                cr_rec = chair_by_run.get(rid)
                if cr_rec is not None:
                    oob_items = "".join(
                        f"<li><code>{_esc(o.get('topic', ''))}</code>: {_esc(o.get('why_out_of_bounds', ''))}</li>"
                        for o in (cr_rec.get("out_of_bounds") or [])
                    )
                    oob_html = (
                        f"<div style='margin-top:6px;font-size:12px;'><strong>Chair ruled out of bounds:</strong><ul style='margin:4px 0 0 18px;'>{oob_items}</ul></div>"
                        if oob_items
                        else ""
                    )
                    cr_card = (
                        f"<div style='margin-top:6px;padding-top:6px;border-top:1px solid rgba(255,255,255,0.12);font-size:12px;'>"
                        f"<strong>Chair ({_esc(cr_rec.get('chair_pool'))} &middot; {_esc(cr_rec.get('chair_model'))}):</strong>"
                        f"{render_markdown(str(cr_rec.get('chair_summary') or ''), parse_leading_meta=False)}{oob_html}</div>"
                    )
                rev_box = (
                    f"<details class='review-box {box_cls}'><summary>Review findings</summary>"
                    f"<div style='font-weight:700;font-size:12px;margin-bottom:4px;'>{_esc(verdict_title)}</div>"
                    f"{render_markdown(str(rv.get('notes') or ''), parse_leading_meta=False)}"
                    f"{cr_card}"
                    f"</details>"
                )

            gate_box = ""
            if gs is not None:
                gs_id = str(gs.get("run_id") or "")
                gtail = gate_logs.get(gs_id, "")
                if gtail:
                    gate_box = (
                        f"<details class='fold' style='margin-top:6px;'>"
                        f"<summary>Push-gate failure output</summary><pre>{_esc(gtail)}</pre></details>"
                    )

            attempt_cards.append(
                f"<div class='attempt-row'>"
                f"<div style='display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;'>"
                f"<div><strong>Attempt #{att_num}</strong> · <span class='muted'>{_esc(model_str)} · {_esc(dur_str)}</span> "
                f"· <a class='item-link' style='font-size:12px;' href='{_esc(run_href(rid))}'>Full log &rarr;</a></div>"
                f"<span class='badge {outcome_cls}'>{_esc(outcome_lbl)}</span>"
                f"</div>"
                f"{pipeline_html}"
                f"{rev_box}"
                f"{gate_box}"
                f"</div>"
            )
        attempts_section = (
            f'<details class="card fold"><summary><strong>Attempt History ({total_runs})</strong></summary>'
            + "".join(attempt_cards) + "</details>"
        )
    else:
        attempts_section = '<details class="card fold"><summary>Attempt History</summary><p>No worker attempts yet.</p></details>'

    # Agreed scope is available on demand below the current status.
    contract_blocks = ""
    if it.get("spec_text"):
        app_by = f"approved by {it['spec_approved_by']}" if it.get("spec_approved_by") else "awaiting approval"
        sha_short = f" · sha256 {str(it['spec_sha256'])[:10]}" if it.get("spec_sha256") else ""
        contract_blocks += (
            '<div class="card"><details class="fold">'
            f"<summary><strong>Sealed Acceptance Spec</strong> · {'Approved' if it.get('spec_approved_by') else 'Awaiting approval'}</summary>"
            f"<p class='muted'>{_esc(app_by + sha_short)}</p>"
            f"{render_markdown(str(it['spec_text']), parse_leading_meta=True)}</details></div>"
        )
    if it.get("design_text"):
        raw_d_by = str(it.get("design_approved_by") or "")
        d_by = (
            f"{raw_d_by} · awaiting your approval"
            if (not raw_d_by or raw_d_by.startswith("pre-screened:") or ":" in raw_d_by) and not it.get("spec_approved_by")
            else (f"approved by {raw_d_by}" if raw_d_by else "awaiting approval")
        )
        contract_blocks += (
            '<div class="card"><details class="fold">'
            "<summary><strong>Design Document</strong></summary>"
            f"<p class='muted'>{_esc(d_by)}</p>"
            f"{render_markdown(str(it['design_text']), parse_leading_meta=False)}</details></div>"
        )

    # 3. Clean Collapsible Reference Cards (Worker Summary in Markdown; Diffstat & Terminal Output in monospace <pre>)
    ref_blocks = ""
    if detail["latest_result_text"]:
        ref_blocks += (
            '<div class="card"><details class="fold">'
            "<summary><strong>Latest Worker Summary</strong></summary>"
            f"{render_markdown(str(detail['latest_result_text']), parse_leading_meta=False)}</details></div>"
        )
    if detail["worktree_diff_summary"]:
        ref_blocks += (
            '<div class="card"><details class="fold">'
            "<summary><strong>Current Branch Commits &amp; Diffstat</strong></summary>"
            f"<pre>{_esc(detail['worktree_diff_summary'])}</pre></details></div>"
        )
    if detail["latest_log_tail"]:
        ref_blocks += (
            '<div class="card"><details class="fold">'
            "<summary><strong>Live Worker Terminal Output (recent lines)</strong></summary>"
            f"<pre>{_esc(detail['latest_log_tail'])}</pre></details></div>"
        )

    from .development_plan_view import render_plan
    from .retrospective import render_item_retrospectives_card
    dep_tree_card = _render_milestone_tree_card(it, detail)
    retro_card = render_item_retrospectives_card(detail.get("retrospectives") or [])
    return header_card + dep_tree_card + render_plan(detail.get("development_plan"), now=now) + retro_card + contract_blocks + attempts_section + history_notes + ref_blocks


def render_run_detail_page(detail: dict[str, Any], csrf_token: str) -> str:
    del csrf_token
    now = float(detail["now"])
    r = detail["run"]
    run_id = str(r["run_id"])
    item_id = str(r["item"])

    rv = detail["reviews"][0] if detail["reviews"] else None
    outcome_lbl, outcome_cls = _describe_attempt_outcome(r, rv, None, "")

    model_str = f"{r.get('pool') or '-'} · {r.get('model') or '-'} ({r.get('effort') or 'high'})"
    pc_job = str(r.get("pc_job_id") or "none")
    q_delta = f"{r['quota_delta_pct']}%" if r.get("quota_delta_pct") is not None else "in progress"

    head_card = f"""
    <div style="margin-bottom:10px;"><a class="item-link" href="{_esc(item_href(item_id))}">&larr; Back to {_esc(item_id)}</a></div>
    <div class="card">
      <div style="display:flex;justify-content:space-between;align-items:flex-start;gap:8px;flex-wrap:wrap;">
        <div>
          <h2 style="font-size:16px;">Run Details · <a class="item-link" href="{_esc(item_href(item_id))}">{_esc(item_id)}</a></h2>
          <div class="muted"><code>{_esc(run_id)}</code> · {_esc(r.get('stage') or 'build')}</div>
        </div>
        <span class="badge {outcome_cls}">{_esc(outcome_lbl)}</span>
      </div>
      <div class="kpi-grid" style="margin-top:10px;">
        <div class="kpi"><div class="muted">Model</div><div style="font-weight:700;margin-top:2px;">{_esc(model_str)}</div></div>
        <div class="kpi"><div class="muted">Elapsed Time</div><div style="font-weight:700;margin-top:2px;">{_format_duration_min(r, now)}</div></div>
        <div class="kpi"><div class="muted">Quota Used</div><div style="font-weight:700;margin-top:2px;">{_esc(q_delta)}</div></div>
        <div class="kpi"><div class="muted">PC Cargo Job</div><div style="font-weight:700;margin-top:2px;"><code>{_esc(pc_job[:18])}</code></div></div>
      </div>
    </div>
    """

    rev_html = ""
    for rev in detail["reviews"]:
        is_ok = rev.get("verdict") == "approve"
        b_cls = "badge-ok" if is_ok else "badge-bad"
        rev_html += (
            f'<div class="card"><h2>Cold Code Review <span class="badge {b_cls}">{_esc(rev["verdict"])}</span> '
            f'<span class="muted">({_esc(rev["reviewer_pool"])} · {_esc(rev["reviewer_model"])})</span></h2>'
            f"{render_markdown(str(rev.get('notes') or ''), parse_leading_meta=False)}</div>"
        )

    res_html = (
        f'<div class="card"><h2>Worker Result Summary</h2>{render_markdown(str(detail["result_text"]), parse_leading_meta=False)}</div>'
        if detail["result_text"]
        else ""
    )
    log_html = (
        f'<div class="card"><h2>Worker Terminal Log (recent lines)</h2><pre>{_esc(detail["log_tail"])}</pre></div>'
        if detail["log_tail"]
        else '<div class="card"><h2>Worker Terminal Log</h2><p class="muted">No log lines written yet.</p></div>'
    )
    brief_html = (
        f'<div class="card"><details class="fold"><summary><strong>Sealed Worker Brief</strong></summary>'
        f'{render_markdown(str(detail["brief_text"]), parse_leading_meta=False)}</details></div>'
        if detail["brief_text"]
        else ""
    )

    return head_card + rev_html + res_html + log_html + brief_html
