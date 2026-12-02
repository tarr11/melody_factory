"""Mobile-first Tailscale HTTP server reading and writing `factory.sqlite3` directly.

Provides four fast, touch-friendly mobile views plus JSON APIs:
  - `/`           : Needs you (one-tap Approve Spec + Send Feedback)
  - `/moving`     : Moving / Landed (Error Budget banner, live runs + PC job IDs, recent landings)
  - `/telemetry`  : Quantified Telemetry & ROI (scaled ETA, rejection reasons, phase %, bandit ROI)
  - `/milestone`  : Left to milestone (remaining milestone items + failure-scaled clock hours)
  - `/api/status` : Full machine-readable snapshot from SQLite
  - `/api/health` : Health probe

Mechanically refuses wildcard binds (`0.0.0.0`, `::`) unless explicitly overridden,
so deployments stay strictly on loopback (`127.0.0.1`) or Tailscale IPv4.
"""

from __future__ import annotations

from dataclasses import asdict
import hmac
import html
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
from pathlib import Path
import secrets
from typing import Any
from urllib.parse import parse_qs, quote_plus, unquote, urlparse

from .config import FactoryConfig
from .dispatcher import Dispatcher
from .quota import collect_live_quotas, load_persisted_quotas
from .state import FactoryStore
from .web_detail import (
    build_item_detail_payload,
    build_run_detail_payload,
    item_href,
    render_item_detail_page,
    render_run_detail_page,
    run_href,
)

_CSS = """
:root {
  --bg: #0f172a; --card: #1e293b; --border: #334155; --fg: #f8fafc;
  --muted: #94a3b8; --accent: #38bdf8; --ok: #22c55e; --warn: #f59e0b; --bad: #ef4444;
}
* { box-sizing: border-box; }
body {
  margin: 0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
  background: var(--bg); color: var(--fg); line-height: 1.45;
}
header {
  position: sticky; top: 0; z-index: 10; background: #0b1120; border-bottom: 1px solid var(--border);
  padding: 10px 14px;
}
.brand { display: flex; justify-content: space-between; align-items: center; margin-bottom: 8px; }
.brand h1 { font-size: 16px; margin: 0; font-weight: 700; letter-spacing: 0.2px; }
.badge { font-size: 12px; padding: 3px 8px; border-radius: 999px; font-weight: 600; }
.badge-ok { background: rgba(34,197,94,0.18); color: #86efac; }
.badge-warn { background: rgba(245,158,11,0.2); color: #fcd34d; }
.badge-bad { background: rgba(239,68,68,0.22); color: #fca5a5; }
nav { display: grid; grid-template-columns: repeat(4, 1fr); gap: 6px; }
nav a {
  text-align: center; text-decoration: none; color: var(--muted); font-size: 13px; font-weight: 600;
  padding: 9px 4px; border-radius: 8px; background: var(--card); border: 1px solid var(--border);
}
nav a.active { color: #0b1120; background: var(--accent); border-color: var(--accent); }
main { max-width: 780px; margin: 0 auto; padding: 14px; }
.card {
  background: var(--card); border: 1px solid var(--border); border-radius: 12px;
  padding: 14px; margin-bottom: 12px;
}
.card h2 { margin: 0 0 8px 0; font-size: 15px; }
.card h3 { margin: 0 0 6px 0; font-size: 14px; }
.muted { color: var(--muted); font-size: 13px; }
.kpi-grid { display: grid; grid-template-columns: repeat(2, 1fr); gap: 10px; margin-bottom: 12px; }
.kpi { background: #0b1120; border: 1px solid var(--border); border-radius: 10px; padding: 10px 12px; }
.kpi .val { font-size: 20px; font-weight: 700; margin-top: 2px; }
pre {
  background: #0b1120; border: 1px solid var(--border); border-radius: 8px; padding: 10px;
  overflow-x: auto; font-size: 12px; white-space: pre-wrap; word-break: break-word;
}
table { width: 100%; border-collapse: collapse; font-size: 13px; }
th, td { text-align: left; padding: 7px 6px; border-bottom: 1px solid var(--border); }
th { color: var(--muted); font-weight: 600; font-size: 12px; }
.btn {
  display: inline-block; min-height: 44px; padding: 10px 16px; border-radius: 8px; border: none;
  font-size: 14px; font-weight: 700; cursor: pointer; width: 100%; margin-top: 6px;
}
.btn-approve { background: var(--ok); color: #052e16; }
.btn-secondary { background: #334155; color: var(--fg); }
.btn-danger { background: rgba(239,68,68,0.2); color: #fca5a5; border: 1px solid var(--bad); }
.item-link { color: var(--accent); text-decoration: none; font-weight: 700; }
.item-link:hover { text-decoration: underline; }
tr.clickable-row { cursor: pointer; transition: background 0.12s ease; }
tr.clickable-row:hover { background: rgba(56,189,248,0.09); }
input[type=text], textarea {
  width: 100%; background: #0b1120; color: var(--fg); border: 1px solid var(--border);
  border-radius: 8px; padding: 10px; font-size: 14px; margin-top: 6px;
}
.flash { background: rgba(56,189,248,0.16); border: 1px solid var(--accent); padding: 10px 12px; border-radius: 8px; margin-bottom: 12px; font-size: 13px; }
.callout {
  background: #0b1120; border-left: 3px solid var(--accent); border-radius: 8px;
  padding: 10px 12px; margin-top: 10px; font-size: 13.5px; line-height: 1.5;
}
.attempt-row {
  border-top: 1px solid var(--border); padding: 12px 0 4px 0; margin-top: 10px;
}
.attempt-row:first-of-type { border-top: none; padding-top: 2px; margin-top: 4px; }
.review-box {
  border-radius: 8px; padding: 9px 11px; margin-top: 8px; border: 1px solid var(--border); background: #0b1120;
}
.review-ok { border-left: 3px solid var(--ok); }
.review-bad { border-left: 3px solid var(--bad); }
details.fold > summary {
  cursor: pointer; font-size: 13.5px; color: var(--fg); padding: 4px 0; user-select: none;
}
details.fold > summary:hover { color: var(--accent); }
"""


def _esc(val: Any) -> str:
    return html.escape(str(val if val is not None else ""))


_TAILSCALE_IPV4_NET = ipaddress.ip_network("100.64.0.0/10")
_TAILSCALE_IPV6_NET = ipaddress.ip_network("fd7a:115c:a1e0::/48")


def validate_bind_host(host: str, *, allow_wildcard: bool = False) -> str:
    cleaned = host.strip()
    if not cleaned:
        raise ValueError("web_bind_host must be non-empty")
    if allow_wildcard:
        return cleaned
    if cleaned == "localhost":
        return "127.0.0.1"
    try:
        addr = ipaddress.ip_address(cleaned)
    except ValueError as exc:
        raise ValueError(
            f"refusing non-IP bind host {cleaned!r}; specify 127.0.0.1 or Tailscale IP"
        ) from exc
    if addr.is_unspecified:
        raise ValueError(
            f"refusing wildcard bind {cleaned!r}; bind strictly to 127.0.0.1 or Tailscale IP"
        )
    if not (addr.is_loopback or addr in _TAILSCALE_IPV4_NET or addr in _TAILSCALE_IPV6_NET):
        raise ValueError(
            f"refusing public/non-Tailscale bind {cleaned!r}; allowed: loopback or Tailscale CGNAT/ULA"
        )
    return str(addr)


def ensure_csrf_token(store: FactoryStore) -> str:
    tok = store.get_flag("web_csrf_token", "")
    if not tok:
        tok = secrets.token_urlsafe(24)
        store.set_flag("web_csrf_token", tok)
    return tok


def build_status_payload(config: FactoryConfig, store: FactoryStore) -> dict[str, Any]:
    disp = Dispatcher(config, store)
    budget = disp.current_budget()
    snap = disp.metrics.summarize(store.list_metrics(), master_green=disp.is_master_green())
    telem = disp.telemetry_report()
    inbox = store.export_mobile_snapshot()
    pool_quotas = load_persisted_quotas(store)
    if not pool_quotas:
        pool_quotas = {pid: asdict(s) for pid, s in collect_live_quotas(config, None).items()}
    return {
        "budget": asdict(budget),
        "metrics": asdict(snap),
        "telemetry": asdict(telem),
        "pool_quotas": pool_quotas,
        "inbox": inbox,
        "recent_reviews": store.list_reviews(limit=20),
        "recent_landings": store.list_landings(limit=20),
    }


def _layout(title: str, active_tab: str, payload: dict[str, Any], body_html: str, flash: str = "") -> bytes:
    budget = payload["budget"]
    inbox = payload["inbox"]
    needs_cnt = len(inbox["needs_you"])
    moving_cnt = len(inbox["moving"])
    ms_cnt = len(inbox["left_to_milestone"])
    badge_cls = "badge-ok" if budget["within_budget"] else "badge-warn"
    badge_txt = (
        f"Slots {budget['product_slots']}/{budget['total_slots']} Product"
        if budget["within_budget"]
        else f"Budget Trip ({', '.join(budget['tripped_reasons'])})"
    )
    tabs = [
        ("/", "needs", f"Needs ({needs_cnt})"),
        ("/moving", "moving", f"Moving ({moving_cnt})"),
        ("/telemetry", "telemetry", "Telemetry"),
        ("/milestone", "milestone", f"Milestone ({ms_cnt})"),
    ]
    nav_links = "".join(
        f'<a href="{href}" class="{"active" if key == active_tab else ""}">{_esc(label)}</a>'
        for href, key, label in tabs
    )
    flash_html = f'<div class="flash">{_esc(flash)}</div>' if flash else ""
    doc = f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{_esc(title)} — Melody Factory</title>
  <style>{_CSS}</style>
</head>
<body>
  <header>
    <div class="brand">
      <h1>Melody Software Factory</h1>
      <span class="badge {badge_cls}">{_esc(badge_txt)}</span>
    </div>
    <nav>{nav_links}</nav>
  </header>
  <main>
    {flash_html}
    {body_html}
  </main>
</body>
</html>
"""
    return doc.encode("utf-8")


def render_needs_you_tab(payload: dict[str, Any], csrf_token: str) -> str:
    events = payload["inbox"]["needs_you"]
    if not events:
        return (
            '<div class="card"><h2>Nothing needs you</h2>'
            '<p class="muted">All queued specs are approved and no lanes are escalated.</p></div>'
        )
    parts: list[str] = []
    for ev in events:
        raw_item = str(ev["item"])
        item = _esc(raw_item)
        ev_id = int(ev["id"])
        cat = _esc(ev["category"])
        approve_form = ""
        summary_txt = str(ev.get("summary", ""))
        if ev["category"] == "needs_you" and (
            "Approve Acceptance Spec" in summary_txt or "Approve Design" in summary_txt
        ):
            btn_label = "Approve Design" if "Approve Design" in summary_txt else "Approve Spec"
            approve_form = f"""
            <form method="post" action="/action/approve">
              <input type="hidden" name="csrf_token" value="{_esc(csrf_token)}">
              <input type="hidden" name="item" value="{item}">
              <button class="btn btn-approve" type="submit">{btn_label} ({item})</button>
            </form>
            """
        item_link_html = (
            ""
            if ev["category"] == "budget_trip" or raw_item == "master"
            else f' · <a class="item-link" href="{_esc(item_href(raw_item))}">View {item} &rarr;</a>'
        )
        parts.append(
            f"""
            <div class="card">
              <div class="muted">{cat} · #{ev_id}{item_link_html}</div>
              <h3>{_esc(ev["summary"])}</h3>
              <pre>{_esc(ev["detail"])}</pre>
              {approve_form}
              <form method="post" action="/action/comment">
                <input type="hidden" name="csrf_token" value="{_esc(csrf_token)}">
                <input type="hidden" name="item" value="{item}">
                <input type="hidden" name="event_id" value="{ev_id}">
                <textarea name="feedback" rows="2" placeholder="Reply or request spec change..."></textarea>
                <button class="btn btn-secondary" type="submit">Send Feedback</button>
              </form>
            </div>
            """
        )
    return "".join(parts)


def render_moving_tab(payload: dict[str, Any]) -> str:
    budget = payload["budget"]
    metrics = payload["metrics"]
    moving = payload["inbox"]["moving"]
    landings = payload["recent_landings"]

    kpis = f"""
    <div class="kpi-grid">
      <div class="kpi"><div class="muted">First-Pass Rate (last 20)</div><div class="val">{metrics['first_pass_rate']*100:.0f}%</div></div>
      <div class="kpi"><div class="muted">Median Gate Wait</div><div class="val">{metrics['median_gate_wait_min']:.1f}m</div></div>
      <div class="kpi"><div class="muted">Active / Lane Cap</div><div class="val">{len(moving)} / {budget['total_slots']}</div></div>
      <div class="kpi"><div class="muted">Score vs Rust LOC</div><div class="val">{metrics['score_loc_delta_sum']:+d} / {metrics['rust_loc_delta_sum']:+d}</div></div>
    </div>
    """

    if moving:
        rows = "".join(
            f"<tr class='clickable-row' onclick=\"window.location='{_esc(item_href(str(m['item'])))}'\">"
            f"<td><a class='item-link' href='{_esc(item_href(str(m['item'])))}'>{_esc(m['item'])}</a>"
            f"<br><span class='muted'>{_esc(m.get('task_class') or '')} · {_esc(m['title'])}</span></td>"
            f"<td>{_esc(m.get('pool') or '-')}:{_esc(m.get('model') or '-')}+{_esc(m.get('effort') or 'high')}</td>"
            f"<td>{_esc(m.get('phase') or m['status'])}<br><span class='muted'>r{m['round']}/{m['max_rounds']}"
            f"{' · ' + _esc(m['pc_job_id']) if m.get('pc_job_id') else ''}</span></td>"
            f"<td>{m.get('age_min', 0.0)}m</td></tr>"
            for m in moving
        )
        moving_html = f'<div class="card"><h2>Active & Ready Lanes — tap any lane for details</h2><table><tr><th>Item</th><th>Model</th><th>Phase</th><th>Age</th></tr>{rows}</table></div>'
    else:
        moving_html = '<div class="card"><h2>Active & Ready Lanes</h2><p class="muted">No active worker sessions running right now.</p></div>'

    queued_paused = payload["inbox"].get("queued_or_paused", [])
    qp_html = ""
    if queued_paused:
        qp_rows = "".join(
            f"<tr class='clickable-row' onclick=\"window.location='{_esc(item_href(str(q['item'])))}'\">"
            f"<td><a class='item-link' href='{_esc(item_href(str(q['item'])))}'>{_esc(q['item'])}</a>"
            f"<br><span class='muted'>{_esc(q.get('task_class') or '')} · {_esc(q['title'])}</span></td>"
            f"<td><code>{_esc(q['status'])}</code></td>"
            f"<td>r{q['round']}/{q['max_rounds']}</td>"
            f"<td class='muted'>{_esc(q.get('last_failure_sig') or '-')}</td></tr>"
            for q in queued_paused
        )
        qp_html = f'<div class="card"><h2>Queued & Paused Items</h2><table><tr><th>Item</th><th>Status</th><th>Round</th><th>Last Note</th></tr>{qp_rows}</table></div>'

    if landings:
        lrows = "".join(
            "<tr><td>"
            + ", ".join(
                f"<a class='item-link' href='{_esc(item_href(str(it)))}'>{_esc(it)}</a>"
                for it in l["items"]
            )
            + "</td>"
            f"<td><code>{_esc((l.get('landed_sha') or l.get('candidate_sha') or '-')[:10])}</code></td>"
            f"<td>rc={l['gate_exit_code']}</td>"
            f"<td>{l['duration_sec']:.1f}s</td></tr>"
            for l in landings
        )
        landed_html = f'<div class="card"><h2>Recent Batch Landings</h2><table><tr><th>Items</th><th>Commit</th><th>Gate</th><th>Time</th></tr>{lrows}</table></div>'
    else:
        landed_html = '<div class="card"><h2>Recent Batch Landings</h2><p class="muted">No batch landings recorded in SQLite yet.</p></div>'

    return kpis + moving_html + qp_html + landed_html


def render_telemetry_tab(payload: dict[str, Any]) -> str:
    t = payload["telemetry"]
    reviews = payload["recent_reviews"]
    pool_quotas = payload.get("pool_quotas", {})
    prior_note = " (70% prior until >=1 run)" if t["pass_rate_uses_prior"] else ""

    q_rows = "".join(
        f"<tr><td><strong>{_esc(pid)}</strong>{' (cancelling)' if q.get('cancelling') else ''}</td>"
        f"<td>{float(q.get('remaining_pct', 0.0)):.0f}%</td>"
        f"<td>{float(q.get('weekly_remaining_pct', 0.0)):.0f}%</td></tr>"
        for pid, q in sorted(pool_quotas.items())
    )
    q_card = (
        f'<div class="card"><h2>Live Pool Quotas</h2><table><tr><th>Pool</th><th>5h Rem</th><th>Weekly Rem</th></tr>{q_rows}</table></div>'
        if q_rows
        else ""
    )

    eta_card = f"""
    <div class="kpi-grid">
      <div class="kpi"><div class="muted">Scaled Milestone ETA</div><div class="val">{t['scaled_milestone_eta_hours']:.1f}h</div><div class="muted">Raw: {t['raw_milestone_hours']:.1f}h</div></div>
      <div class="kpi"><div class="muted">Effective Pass Rate</div><div class="val">{t['effective_pass_rate']*100:.0f}%</div><div class="muted">{_esc(prior_note)}</div></div>
      <div class="kpi"><div class="muted">Cold Reviews</div><div class="val">{t['approved_reviews']} ok / {t['rejected_reviews']} rej</div></div>
      <div class="kpi"><div class="muted">Remaining Milestone</div><div class="val">{t['remaining_milestone_items']} items</div></div>
    </div>
    """

    rej_rows = "".join(
        f"<tr><td><code>{_esc(reason)}</code></td><td>{count}</td><td>{t['rejection_rates_pct'][reason]:.1f}%</td></tr>"
        for reason, count in t["rejection_counts"].items()
    )
    rej_card = f'<div class="card"><h2>Anti-Workaround Rejection Ledger</h2><table><tr><th>Reason</th><th>Count</th><th>% of Reviews</th></tr>{rej_rows}</table></div>'

    if t["phase_breakdown"]:
        ph_rows = "".join(
            f"<tr><td><code>{_esc(p['phase'])}</code></td><td>{p['span_count']}</td><td>{p['total_sec']:.1f}s</td><td><strong>{p['share_pct']:.1f}%</strong></td></tr>"
            for p in t["phase_breakdown"]
        )
        ph_card = f'<div class="card"><h2>Wall-Clock Bottleneck Split (SQLite phase_spans)</h2><table><tr><th>Phase</th><th>Spans</th><th>Total</th><th>Share</th></tr>{ph_rows}</table></div>'
    else:
        ph_card = '<div class="card"><h2>Wall-Clock Bottleneck Split</h2><p class="muted">No phase spans recorded yet.</p></div>'

    roi_by_class = t.get("roi_by_class", {})
    untested = t.get("untested_candidates_by_class", {})
    if roi_by_class:
        cls_blocks: list[str] = []
        for cls_name, crows in sorted(roi_by_class.items()):
            u_cnt = int(untested.get(cls_name, 0))
            sub_note = f" · +{u_cnt} untested card candidates" if u_cnt else ""
            tr_html = "".join(
                f"<tr><td>{_esc(r['pool'])}:<strong>{_esc(r['model'])}+{_esc(r['effort'])}</strong></td>"
                f"<td>{r['observations']}</td><td>{r['measured_pass_rate']*100:.0f}%</td>"
                f"<td>{r['ewma_quota_pct']:.1f}% / {r['ewma_wall_min']:.1f}m</td>"
                f"<td><strong>{r['clean_landings_per_1pct_quota']:.2f}</strong></td></tr>"
                for r in crows
            )
            cls_blocks.append(
                f"<h3 style='margin-top:10px;'><code>{_esc(cls_name)}</code>"
                f"<span class='muted'>{_esc(sub_note)}</span></h3>"
                f"<table><tr><th>Model + Strength</th><th>Runs</th><th>Pass</th><th>Quota / Min</th><th>ROI</th></tr>{tr_html}</table>"
            )
        other_untested = [f"{k} ({v})" for k, v in sorted(untested.items()) if k not in roi_by_class]
        footer = (
            f"<p class='muted' style='margin-top:10px;'>Untested classes with eligible model-card arms: {_esc(', '.join(other_untested))}</p>"
            if other_untested
            else ""
        )
        roi_card = (
            '<div class="card"><h2>Model + Strength ROI by Melody Class (Measured Runs)</h2>'
            + "".join(cls_blocks)
            + footer
            + "</div>"
        )
    else:
        total_untested = sum(int(v) for v in untested.values())
        roi_card = (
            '<div class="card"><h2>Model + Strength ROI by Melody Class</h2>'
            f'<p class="muted">No completed runs yet across {len(untested)} Melody classes '
            f'({total_untested} model-card combinations eligible).</p></div>'
        )

    calib = t.get("class_calibration", [])
    calib_card = ""
    if calib:
        c_rows = "".join(
            f"<tr><td><code>{_esc(c['melody_class'])}</code></td><td>{c['runs_with_diff']}</td>"
            f"<td>{c['avg_files']:.1f}</td><td>{c['avg_crates']:.1f} (max {c['max_crates']})</td>"
            f"<td>{'<span class=\"badge badge-warn\">drift</span>' if c.get('scope_drift_flagged') else 'ok'}</td></tr>"
            for c in calib
        )
        calib_card = (
            '<div class="card"><h2>Classifier vs Landed Diff Calibration</h2>'
            f"<table><tr><th>Melody Class</th><th>Runs</th><th>Avg Files</th><th>Crates</th><th>Check</th></tr>{c_rows}</table></div>"
        )

    rev_list = ""
    if reviews:
        r_rows = "".join(
            f"<tr class='clickable-row' onclick=\"window.location='{_esc(run_href(str(r['run_id'])))}'\">"
            f"<td><a class='item-link' href='{_esc(item_href(str(r['item'])))}'>{_esc(r['item'])}</a>"
            f"<br><a class='muted' href='{_esc(run_href(str(r['run_id'])))}'>{_esc(str(r['run_id'])[-10:])}</a></td>"
            f"<td>{_esc(r['reviewer_pool'])}:{_esc(r['reviewer_model'])}</td>"
            f"<td>{_esc(r['verdict'])} ({_esc(r['rejection_reason'])})</td><td>{_esc(r['notes'][:140])}</td></tr>"
            for r in reviews[:10]
        )
        rev_list = f'<div class="card"><h2>Latest Cold Diff Reviews — tap for full notes</h2><table><tr><th>Item</th><th>Reviewer</th><th>Verdict</th><th>Notes</th></tr>{r_rows}</table></div>'

    return eta_card + q_card + rej_card + ph_card + roi_card + calib_card + rev_list


def render_milestone_tab(payload: dict[str, Any]) -> str:
    t = payload["telemetry"]
    items = payload["inbox"]["left_to_milestone"]
    header = (
        f'<div class="card"><h2>Left to Milestone — {t["scaled_milestone_eta_hours"]:.1f} clock hours (scaled)</h2>'
        f'<p class="muted">{len(items)} unlanded milestone item(s), {t["raw_milestone_hours"]:.1f}h unscaled estimate '
        f'at {t["effective_pass_rate"]*100:.0f}% effective first-pass rate.</p></div>'
    )
    if not items:
        return header + '<div class="card"><p class="muted">No unlanded milestone items queued.</p></div>'
    rows = "".join(
        f"<tr class='clickable-row' onclick=\"window.location='{_esc(item_href(str(m['item'])))}'\">"
        f"<td><a class='item-link' href='{_esc(item_href(str(m['item'])))}'>{_esc(m['item'])}</a></td><td>T{m['tier']}</td>"
        f"<td>{_esc(m['status'])}</td><td>{float(m.get('estimated_hours', 1.0)):.1f}h</td>"
        f"<td>{_esc(m['title'])}</td></tr>"
        for m in items
    )
    return header + f'<div class="card"><table><tr><th>Item</th><th>Tier</th><th>Status</th><th>Est</th><th>Title</th></tr>{rows}</table></div>'


def _sanitize_return_to(raw_ret: str) -> str:
    cleaned = raw_ret.strip()
    if not cleaned or "\\" in cleaned or any(ord(c) < 0x20 for c in cleaned):
        return "/"
    parsed_ret = urlparse(cleaned)
    if parsed_ret.scheme or parsed_ret.netloc:
        return "/"
    path = parsed_ret.path
    if path in {"/", "/moving", "/telemetry", "/milestone"} or path.startswith(("/item/", "/run/")):
        return cleaned
    return "/"


def create_web_server(
    config: FactoryConfig,
    *,
    host: str | None = None,
    port: int | None = None,
    allow_wildcard: bool = False,
) -> ThreadingHTTPServer:
    bind_host = validate_bind_host(host or config.web_bind_host, allow_wildcard=allow_wildcard)
    bind_port = config.web_bind_port if port is None else int(port)
    db_path = Path(config.state_db_path)

    # Seed schema + CSRF token once on startup
    init_store = FactoryStore(db_path)
    try:
        ensure_csrf_token(init_store)
    finally:
        init_store.close()

    class FactoryHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _send_bytes(self, status: int, content_type: str, body: bytes) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _allowed_netlocs(self) -> set[str]:
            bound_ip, bound_port = self.server.server_address[:2]
            hosts = {str(bound_ip)}
            if str(bound_ip) in {"127.0.0.1", "::1"}:
                hosts.update({"127.0.0.1", "localhost", "[::1]"})
            allowed: set[str] = set()
            for h in hosts:
                allowed.add(h.lower())
                allowed.add(f"{h.lower()}:{bound_port}")
            return allowed

        def _check_request_host_and_origin(self, *, is_post: bool) -> bool:
            allowed = self._allowed_netlocs()
            req_host = (self.headers.get("Host") or "").strip().lower()
            if not req_host or req_host not in allowed:
                self._send_bytes(HTTPStatus.FORBIDDEN, "text/plain; charset=utf-8", b"forbidden host header")
                return False
            if is_post:
                sec_site = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
                if sec_site == "cross-site":
                    self._send_bytes(HTTPStatus.FORBIDDEN, "text/plain; charset=utf-8", b"cross-site post refused")
                    return False
                origin = (self.headers.get("Origin") or "").strip()
                if origin:
                    origin_netloc = urlparse(origin).netloc.strip().lower()
                    if not origin_netloc or origin_netloc not in allowed:
                        self._send_bytes(HTTPStatus.FORBIDDEN, "text/plain; charset=utf-8", b"cross-origin post refused")
                        return False
            return True

        def _redirect(self, location: str) -> None:
            safe_loc = location.replace("\r", "").replace("\n", "")
            self.send_response(HTTPStatus.SEE_OTHER)
            self.send_header("Location", safe_loc)
            self.end_headers()

        def do_GET(self) -> None:  # noqa: N802
            if not self._check_request_host_and_origin(is_post=False):
                return
            parsed = urlparse(self.path)
            qs = parse_qs(parsed.query)
            flash = qs.get("msg", [""])[0]
            store = FactoryStore(db_path)
            try:
                if parsed.path == "/api/health":
                    body = json.dumps({"ok": True, "state_db": str(db_path)}).encode("utf-8")
                    self._send_bytes(HTTPStatus.OK, "application/json; charset=utf-8", body)
                    return
                if parsed.path.startswith("/api/item/"):
                    item_id = unquote(parsed.path[len("/api/item/") :]).strip()
                    detail = build_item_detail_payload(config, store, item_id)
                    if detail is None:
                        self._send_bytes(HTTPStatus.NOT_FOUND, "text/plain; charset=utf-8", b"unknown item")
                        return
                    body = json.dumps(detail, indent=2, sort_keys=True).encode("utf-8")
                    self._send_bytes(HTTPStatus.OK, "application/json; charset=utf-8", body)
                    return
                if parsed.path.startswith("/api/run/"):
                    run_id = unquote(parsed.path[len("/api/run/") :]).strip()
                    detail = build_run_detail_payload(config, store, run_id)
                    if detail is None:
                        self._send_bytes(HTTPStatus.NOT_FOUND, "text/plain; charset=utf-8", b"unknown run")
                        return
                    body = json.dumps(detail, indent=2, sort_keys=True).encode("utf-8")
                    self._send_bytes(HTTPStatus.OK, "application/json; charset=utf-8", body)
                    return
                payload = build_status_payload(config, store)
                if parsed.path == "/api/status":
                    body = json.dumps(payload, indent=2, sort_keys=True).encode("utf-8")
                    self._send_bytes(HTTPStatus.OK, "application/json; charset=utf-8", body)
                    return
                csrf = ensure_csrf_token(store)
                if parsed.path.startswith("/item/"):
                    item_id = unquote(parsed.path[len("/item/") :]).strip()
                    detail = build_item_detail_payload(config, store, item_id)
                    if detail is None:
                        self._send_bytes(HTTPStatus.NOT_FOUND, "text/plain; charset=utf-8", b"unknown item")
                        return
                    html_bytes = _layout(item_id, "moving", payload, render_item_detail_page(detail, csrf), flash)
                    self._send_bytes(HTTPStatus.OK, "text/html; charset=utf-8", html_bytes)
                    return
                if parsed.path.startswith("/run/"):
                    run_id = unquote(parsed.path[len("/run/") :]).strip()
                    detail = build_run_detail_payload(config, store, run_id)
                    if detail is None:
                        self._send_bytes(HTTPStatus.NOT_FOUND, "text/plain; charset=utf-8", b"unknown run")
                        return
                    html_bytes = _layout(run_id, "moving", payload, render_run_detail_page(detail, csrf), flash)
                    self._send_bytes(HTTPStatus.OK, "text/html; charset=utf-8", html_bytes)
                    return
                if parsed.path == "/":
                    html_bytes = _layout("Needs You", "needs", payload, render_needs_you_tab(payload, csrf), flash)
                    self._send_bytes(HTTPStatus.OK, "text/html; charset=utf-8", html_bytes)
                    return
                if parsed.path == "/moving":
                    html_bytes = _layout("Moving", "moving", payload, render_moving_tab(payload), flash)
                    self._send_bytes(HTTPStatus.OK, "text/html; charset=utf-8", html_bytes)
                    return
                if parsed.path == "/telemetry":
                    html_bytes = _layout("Telemetry", "telemetry", payload, render_telemetry_tab(payload), flash)
                    self._send_bytes(HTTPStatus.OK, "text/html; charset=utf-8", html_bytes)
                    return
                if parsed.path == "/milestone":
                    html_bytes = _layout("Milestone", "milestone", payload, render_milestone_tab(payload), flash)
                    self._send_bytes(HTTPStatus.OK, "text/html; charset=utf-8", html_bytes)
                    return
                self._send_bytes(HTTPStatus.NOT_FOUND, "text/plain; charset=utf-8", b"not found")
            finally:
                store.close()

        def do_POST(self) -> None:  # noqa: N802
            if not self._check_request_host_and_origin(is_post=True):
                return
            parsed = urlparse(self.path)
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                self._send_bytes(HTTPStatus.BAD_REQUEST, "text/plain; charset=utf-8", b"invalid Content-Length")
                return
            if length <= 0 or length > 65536:
                self._send_bytes(HTTPStatus.BAD_REQUEST, "text/plain; charset=utf-8", b"invalid body length")
                return
            raw_form = self.rfile.read(length).decode("utf-8", errors="replace")
            form = {k: v[0] for k, v in parse_qs(raw_form, keep_blank_values=True).items()}

            store = FactoryStore(db_path)
            try:
                expected_csrf = ensure_csrf_token(store)
                supplied_csrf = form.get("csrf_token", "")
                if not supplied_csrf or not hmac.compare_digest(supplied_csrf, expected_csrf):
                    self._send_bytes(HTTPStatus.FORBIDDEN, "text/plain; charset=utf-8", b"csrf check failed")
                    return

                base_dest = _sanitize_return_to(form.get("return_to", ""))
                sep = "&" if "?" in base_dest else "?"

                if parsed.path == "/action/approve":
                    item = form.get("item", "").strip()
                    approver = form.get("approved_by", "Doug").strip() or "Doug"
                    row = store.get_item(item)
                    if row is not None and row.design_text and not row.spec_text:
                        store.approve_design(item, approver)
                    else:
                        store.approve_spec(item, approver)
                    self._redirect(f"{base_dest}{sep}msg={quote_plus(f'Approved {item}')}")
                    return

                if parsed.path == "/action/comment":
                    item = form.get("item", "").strip()
                    feedback = form.get("feedback", "").strip()
                    ev_raw = form.get("event_id", "").strip()
                    ev_id = int(ev_raw) if ev_raw.isdigit() else None
                    if not feedback:
                        self._redirect(f"{base_dest}{sep}msg={quote_plus('Feedback cannot be empty')}")
                        return
                    store.comment_on_item(item, "Doug", feedback, event_id=ev_id)
                    self._redirect(f"{base_dest}{sep}msg={quote_plus(f'Recorded feedback on {item}')}")
                    return

                if parsed.path == "/action/stop-run":
                    run_id = form.get("run_id", "").strip()
                    stopped = Dispatcher(config, store).stop_run_by_session_id(run_id)
                    msg = f"Stopped {run_id}" if stopped else f"Run {run_id} already finished"
                    self._redirect(f"{base_dest}{sep}msg={quote_plus(msg)}")
                    return

                self._send_bytes(HTTPStatus.NOT_FOUND, "text/plain; charset=utf-8", b"unknown action")
            except (KeyError, ValueError) as exc:
                self._send_bytes(HTTPStatus.BAD_REQUEST, "text/plain; charset=utf-8", str(exc).encode("utf-8"))
            finally:
                store.close()

    return ThreadingHTTPServer((bind_host, bind_port), FactoryHandler)
