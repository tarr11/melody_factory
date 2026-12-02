"""Item and Run drilldown payload builders and HTML renderers for the Factory Web UI."""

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
from .state import FactoryStore


def _esc(val: Any) -> str:
    return html.escape(str(val if val is not None else ""))


def item_href(item_id: str) -> str:
    return f"/item/{quote(str(item_id), safe='')}"


def run_href(run_id: str) -> str:
    return f"/run/{quote(str(run_id), safe='')}"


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
        return "\n".join(lines[-max_lines:])
    except OSError:
        return ""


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
            chunks.append("# Working tree changes\n" + dirty_p.stdout.strip())
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return "\n\n".join(chunks)


def _status_badge(status: str) -> str:
    if status in {"landed", "succeeded", "approve", "ready_to_land"}:
        cls = "badge-ok"
    elif status in {"running", "queued"}:
        cls = "badge-warn"
    else:
        cls = "badge-bad"
    return f'<span class="badge {cls}">{_esc(status)}</span>'


def _format_duration_min(run: dict[str, Any], now: float) -> str:
    start = float(run.get("started_at") or 0.0)
    if start <= 0.0:
        return "-"
    end = float(run["ended_at"]) if run.get("ended_at") else now
    mins = max(0.0, (end - start) / 60.0)
    return f"{mins:.1f}m"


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
    spans = store.list_phase_spans(item=item_id, limit=60)
    allowed_roots = (config.effective_runs_dir, config.worktrees_root)

    latest_run = runs[0] if runs else None
    latest_log_tail = ""
    latest_result_text = ""
    base_sha: str | None = None
    if latest_run is not None:
        run_id = str(latest_run["run_id"])
        base_sha = latest_run.get("base_sha")
        log_p = (
            Path(str(latest_run["log_path"]))
            if latest_run.get("log_path")
            else (config.effective_runs_dir / run_id / "worker.log")
        )
        latest_log_tail = _safe_read_tail(log_p, allowed_roots, max_bytes=20480, max_lines=90)
        res_p = config.effective_runs_dir / run_id / "worker_result.txt"
        latest_result_text = _safe_read_tail(res_p, allowed_roots, max_bytes=16384, max_lines=80)

    item_dict = asdict(row)
    item_dict["melody_class"] = normalize_melody_class(row.task_class)
    return {
        "now": now,
        "item": item_dict,
        "runs": runs,
        "reviews": reviews,
        "phase_spans": spans,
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


def render_item_detail_page(detail: dict[str, Any], csrf_token: str) -> str:
    now = float(detail["now"])
    it = detail["item"]
    item_id = str(it["item"])
    runs = detail["runs"]
    reviews = detail["reviews"]
    spans = detail["phase_spans"]
    self_url = item_href(item_id)

    langs = ", ".join(it.get("allowed_languages") or ()) or "unrestricted"
    notes_html = ""
    for label, key in (
        ("Last Failure", "last_failure_sig"),
        ("Diagnosis / Feedback", "diagnosis_note"),
        ("Park Reason", "park_reason"),
    ):
        if it.get(key):
            notes_html += f"<div style='margin-top:8px;'><strong>{_esc(label)}:</strong><pre>{_esc(it[key])}</pre></div>"

    approve_btn = ""
    needs_spec_app = bool(it.get("spec_text") and not it.get("spec_approved_by"))
    needs_des_app = bool(it.get("design_text") and not it.get("design_approved_by"))
    if needs_spec_app or needs_des_app:
        lbl = "Approve Design" if (needs_des_app and not needs_spec_app) else "Approve Spec"
        approve_btn = f"""
        <form method="post" action="/action/approve">
          <input type="hidden" name="csrf_token" value="{_esc(csrf_token)}">
          <input type="hidden" name="item" value="{_esc(item_id)}">
          <input type="hidden" name="return_to" value="{_esc(self_url)}">
          <button class="btn btn-approve" type="submit">{lbl} ({_esc(item_id)})</button>
        </form>
        """

    stop_btn = ""
    active_run = next((r for r in runs if r.get("status") == "running"), None)
    if active_run is not None:
        ar_id = str(active_run["run_id"])
        stop_btn = f"""
        <form method="post" action="/action/stop-run">
          <input type="hidden" name="csrf_token" value="{_esc(csrf_token)}">
          <input type="hidden" name="run_id" value="{_esc(ar_id)}">
          <input type="hidden" name="return_to" value="{_esc(self_url)}">
          <button class="btn btn-danger" type="submit">Stop Active Session ({_esc(ar_id)})</button>
        </form>
        """

    header_card = f"""
    <div style="margin-bottom:10px;"><a class="item-link" href="/moving">&larr; Back to Lanes</a></div>
    <div class="card">
      <div style="display:flex;justify-content:space-between;align-items:flex-start;gap:8px;">
        <div>
          <h2 style="font-size:17px;">{_esc(item_id)}</h2>
          <div class="muted">{_esc(it['title'])}</div>
        </div>
        {_status_badge(str(it['status']))}
      </div>
      <div class="kpi-grid" style="margin-top:10px;margin-bottom:6px;">
        <div class="kpi"><div class="muted">Melody Class / Stage</div><div style="font-weight:700;margin-top:2px;"><code>{_esc(it['melody_class'])}</code> · {_esc(it['pipeline_stage'])}</div></div>
        <div class="kpi"><div class="muted">Round / Tier / Est</div><div style="font-weight:700;margin-top:2px;">r{it['round_count']}/{it['max_rounds']} · T{it['tier']} · {float(it['estimated_hours']):.1f}h</div></div>
        <div class="kpi"><div class="muted">Allowed Languages</div><div style="font-weight:700;margin-top:2px;"><code>{_esc(langs)}</code></div></div>
        <div class="kpi"><div class="muted">Head SHA / Failures</div><div style="font-weight:700;margin-top:2px;"><code>{_esc((it.get('head_sha') or '-')[:10])}</code> · fail={it['consecutive_failures']}</div></div>
      </div>
      {notes_html}
      {approve_btn}
      {stop_btn}
      <form method="post" action="/action/comment" style="margin-top:8px;">
        <input type="hidden" name="csrf_token" value="{_esc(csrf_token)}">
        <input type="hidden" name="item" value="{_esc(item_id)}">
        <input type="hidden" name="return_to" value="{_esc(self_url)}">
        <textarea name="feedback" rows="2" placeholder="Add guidance or unpause/requeue with direction..."></textarea>
        <button class="btn btn-secondary" type="submit">Save Note / Steer Item</button>
      </form>
    </div>
    """

    spec_blocks = ""
    if it.get("spec_text"):
        app_by = it.get("spec_approved_by") or "unapproved"
        sha12 = (it.get("spec_sha256") or "")[:12]
        spec_blocks += (
            f'<div class="card"><h2>Sealed Acceptance Spec <span class="muted">(approved: {_esc(app_by)} · {sha12})</span></h2>'
            f"<pre>{_esc(it['spec_text'])}</pre></div>"
        )
    if it.get("design_text"):
        d_by = it.get("design_approved_by") or "unapproved"
        spec_blocks += (
            f'<div class="card"><h2>Approved Design <span class="muted">({_esc(d_by)})</span></h2>'
            f"<pre>{_esc(it['design_text'])}</pre></div>"
        )

    live_blocks = ""
    if detail["worktree_diff_summary"]:
        live_blocks += (
            '<div class="card"><h2>Worktree Git State</h2>'
            f"<pre>{_esc(detail['worktree_diff_summary'])}</pre></div>"
        )
    if detail["latest_result_text"]:
        live_blocks += (
            '<div class="card"><h2>Latest Worker Summary</h2>'
            f"<pre>{_esc(detail['latest_result_text'])}</pre></div>"
        )
    if detail["latest_log_tail"]:
        live_blocks += (
            '<div class="card"><h2>Latest Worker Log (tail)</h2>'
            f"<pre>{_esc(detail['latest_log_tail'])}</pre></div>"
        )

    if runs:
        r_rows = "".join(
            f"<tr class='clickable-row' onclick=\"window.location='{_esc(run_href(str(r['run_id'])))}'\">"
            f"<td><a class='item-link' href='{_esc(run_href(str(r['run_id'])))}'>r{r['round_number']} · {_esc(str(r['run_id'])[-8:])}</a>"
            f"<br><span class='muted'>{_esc(r.get('stage') or 'build')} · {_esc(r.get('pc_job_id') or '')}</span></td>"
            f"<td>{_esc(r.get('pool') or '-')}:{_esc(r.get('model') or '-')}+{_esc(r.get('effort') or 'high')}</td>"
            f"<td>{_status_badge(str(r['status']))}<br><span class='muted'>exit={_esc(r.get('exit_code'))}</span></td>"
            f"<td>{_format_duration_min(r, now)}<br><span class='muted'>Δq={_esc(r.get('quota_delta_pct'))}%</span></td></tr>"
            for r in runs
        )
        runs_card = f'<div class="card"><h2>Runs ({len(runs)}) — tap a run for full log</h2><table><tr><th>Run</th><th>Model</th><th>Status</th><th>Time</th></tr>{r_rows}</table></div>'
    else:
        runs_card = '<div class="card"><h2>Runs</h2><p class="muted">No runs recorded yet.</p></div>'

    if reviews:
        rev_cards = "".join(
            f"<div style='border-top:1px solid var(--border);padding-top:10px;margin-top:10px;'>"
            f"<div style='display:flex;justify-content:space-between;align-items:center;'>"
            f"<span><a class='item-link' href='{_esc(run_href(str(rv['run_id'])))}'>{_esc(str(rv['run_id'])[-12:])}</a> · "
            f"{_esc(rv['reviewer_pool'])}:{_esc(rv['reviewer_model'])}+{_esc(rv.get('reviewer_effort') or 'high')} ({rv['duration_sec']:.1f}s)</span>"
            f"{_status_badge(str(rv['verdict']))}</div>"
            f"<div class='muted' style='margin-top:4px;'>stage={_esc(rv.get('stage') or 'diff_review')} · reason=<code>{_esc(rv['rejection_reason'])}</code></div>"
            f"<pre>{_esc(rv['notes'])}</pre></div>"
            for rv in reviews
        )
        rev_section = f'<div class="card"><h2>Cold Reviews ({len(reviews)})</h2>{rev_cards}</div>'
    else:
        rev_section = '<div class="card"><h2>Cold Reviews</h2><p class="muted">No reviews recorded yet.</p></div>'

    span_section = ""
    if spans:
        sp_rows = "".join(
            f"<tr><td><code>{_esc(s['phase'])}</code></td><td>{float(s['duration_sec']):.1f}s</td>"
            f"<td class='muted'>{_esc(str(s['run_id'])[-8:])} · {_esc(s.get('detail') or '')}</td></tr>"
            for s in spans[:20]
        )
        span_section = f'<div class="card"><h2>Phase Spans</h2><table><tr><th>Phase</th><th>Duration</th><th>Detail</th></tr>{sp_rows}</table></div>'

    return header_card + spec_blocks + live_blocks + runs_card + rev_section + span_section


def render_run_detail_page(detail: dict[str, Any], csrf_token: str) -> str:
    now = float(detail["now"])
    r = detail["run"]
    run_id = str(r["run_id"])
    item_id = str(r["item"])
    self_url = run_href(run_id)

    stop_btn = ""
    if r.get("status") == "running":
        stop_btn = f"""
        <form method="post" action="/action/stop-run">
          <input type="hidden" name="csrf_token" value="{_esc(csrf_token)}">
          <input type="hidden" name="run_id" value="{_esc(run_id)}">
          <input type="hidden" name="return_to" value="{_esc(self_url)}">
          <button class="btn btn-danger" type="submit">Stop Session ({_esc(run_id)})</button>
        </form>
        """

    head_card = f"""
    <div style="margin-bottom:10px;"><a class="item-link" href="{_esc(item_href(item_id))}">&larr; Back to {_esc(item_id)}</a></div>
    <div class="card">
      <div style="display:flex;justify-content:space-between;align-items:flex-start;gap:8px;">
        <div>
          <h2 style="font-size:16px;">{_esc(run_id)}</h2>
          <div class="muted">Item <a class="item-link" href="{_esc(item_href(item_id))}">{_esc(item_id)}</a> · Round {r['round_number']} · {_esc(r.get('stage') or 'build')}</div>
        </div>
        {_status_badge(str(r['status']))}
      </div>
      <div class="kpi-grid" style="margin-top:10px;">
        <div class="kpi"><div class="muted">Model + Strength</div><div style="font-weight:700;margin-top:2px;">{_esc(r.get('pool') or '-')}:{_esc(r.get('model') or '-')}+{_esc(r.get('effort') or 'high')}</div></div>
        <div class="kpi"><div class="muted">Duration / Exit</div><div style="font-weight:700;margin-top:2px;">{_format_duration_min(r, now)} · exit={_esc(r.get('exit_code'))}</div></div>
        <div class="kpi"><div class="muted">Quota Before / Delta</div><div style="font-weight:700;margin-top:2px;">{_esc(r.get('quota_before_pct'))}% / Δ{_esc(r.get('quota_delta_pct'))}%</div></div>
        <div class="kpi"><div class="muted">PID/PGID · PC Job</div><div style="font-weight:700;margin-top:2px;">{r['pid']}/{r['pgid']} · <code>{_esc(r.get('pc_job_id') or '-')}</code></div></div>
      </div>
      <div class="muted">base=<code>{_esc((r.get('base_sha') or '-')[:12])}</code> · head=<code>{_esc((r.get('head_sha') or '-')[:12])}</code> · files={_esc(r.get('changed_files_count'))} · crates={_esc(r.get('changed_crates_count'))} · fail_sig=<code>{_esc(r.get('failure_class') or '-')}</code></div>
      {stop_btn}
    </div>
    """

    rev_html = ""
    for rv in detail["reviews"]:
        rev_html += (
            f'<div class="card"><h2>Cold Review — {_status_badge(str(rv["verdict"]))} '
            f'<span class="muted">({_esc(rv["reviewer_pool"])}:{_esc(rv["reviewer_model"])} · <code>{_esc(rv["rejection_reason"])}</code>)</span></h2>'
            f"<pre>{_esc(rv['notes'])}</pre></div>"
        )

    res_html = (
        f'<div class="card"><h2>Worker Result Summary</h2><pre>{_esc(detail["result_text"])}</pre></div>'
        if detail["result_text"]
        else ""
    )
    log_html = (
        f'<div class="card"><h2>Worker Log (tail)</h2><pre>{_esc(detail["log_tail"])}</pre></div>'
        if detail["log_tail"]
        else '<div class="card"><h2>Worker Log</h2><p class="muted">Log empty or not yet written.</p></div>'
    )
    brief_html = (
        f'<div class="card"><h2>Sealed Worker Brief</h2><pre>{_esc(detail["brief_text"])}</pre></div>'
        if detail["brief_text"]
        else ""
    )

    spans = detail["phase_spans"]
    sp_html = ""
    if spans:
        sp_rows = "".join(
            f"<tr><td><code>{_esc(s['phase'])}</code></td><td>{float(s['duration_sec']):.1f}s</td><td>{_esc(s.get('detail') or '')}</td></tr>"
            for s in spans
        )
        sp_html = f'<div class="card"><h2>Phase Spans</h2><table><tr><th>Phase</th><th>Duration</th><th>Detail</th></tr>{sp_rows}</table></div>'

    return head_card + rev_html + res_html + log_html + brief_html + sp_html
