"""Mobile-first Tailscale HTTP server reading and writing `factory.sqlite3` directly.

Provides four fast, touch-friendly mobile views plus JSON APIs:
  - `/`           : Needs you (one-tap Approve Spec + Send Feedback)
  - `/feed`       : Feed (open needs-you items, then landings on master; same text as the push notifications)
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
from datetime import datetime
import hmac
import html
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
from pathlib import Path
import re
import secrets
import struct
import time
from typing import Any
from urllib.parse import parse_qs, quote, quote_plus, unquote, urlparse
import zlib

from .config import FactoryConfig
from .bandit import PoolQuotaSnapshot
from .dispatcher import Dispatcher
from . import push
from .pool_slots import saturated_pools
from .quota import collect_live_quotas, load_persisted_quotas
from .state import FactoryStore, is_landing_capacity_notice
from .web_builds import build_builds_payload, render_builds_tab
from .web_bandit import build_bandit_payload, render_bandit_story, task_name, model_name
from .markdown_render import render_markdown
from .plan_registry import build_debt_view_payload, build_plan_view_payload
from .state import derive_item_group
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
.brand { display: flex; justify-content: space-between; align-items: center; gap: 8px; flex-wrap: wrap; margin-bottom: 8px; }
.badge-neutral { background: rgba(148,163,184,0.18); color: #cbd5e1; }
.ms-hours { display: flex; gap: 6px; align-items: center; flex-wrap: wrap; font-size: 12.5px; font-variant-numeric: tabular-nums; }
.brand h1 { font-size: 16px; margin: 0; font-weight: 700; letter-spacing: 0.2px; }
.badge { font-size: 12px; padding: 3px 8px; border-radius: 999px; font-weight: 600; }
.badge-ok { background: rgba(34,197,94,0.18); color: #86efac; }
.badge-warn { background: rgba(245,158,11,0.2); color: #fcd34d; }
.badge-bad { background: rgba(239,68,68,0.22); color: #fca5a5; }
nav { display: grid; grid-template-columns: repeat(auto-fit, minmax(96px, 1fr)); gap: 6px; }
nav a {
  text-align: center; text-decoration: none; color: var(--muted); font-size: 13px; font-weight: 600;
  padding: 9px 4px; border-radius: 8px; background: var(--card); border: 1px solid var(--border);
}
nav a.active { color: #0b1120; background: var(--accent); border-color: var(--accent); }
main { max-width: 900px; margin: 0 auto; padding: 14px; }
.card {
  background: var(--card); border: 1px solid var(--border); border-radius: 12px;
  padding: 14px; margin-bottom: 12px; overflow: hidden;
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
table { width: 100%; border-collapse: collapse; font-size: 13px; font-variant-numeric: tabular-nums; }
th, td { text-align: left; padding: 7px 6px; border-bottom: 1px solid var(--border); }
th.num, td.num { text-align: right; white-space: nowrap; }
table.roi-table { min-width: 740px; }
.bandit-story p { margin: 8px 0; }
.bandit-story h2 { font-size: 18px; }
.bandit-note, .bandit-choice { border-top: 1px solid var(--border); padding: 14px 0 6px; }
.bandit-note h3, .bandit-choice h3 { line-height: 1.5; }
.bandit-story ul { padding-left: 20px; }
.bandit-story li { margin: 8px 0; }
.bandit-details > summary { cursor: pointer; padding: 14px; margin-bottom: 12px;
  border: 1px solid var(--border); border-radius: 10px; color: var(--accent); font-weight: 600; }
.bandit-details > summary:focus-visible { outline: 2px solid var(--accent); }
.bandit-method summary { cursor: pointer; color: var(--accent); font-size: 13px; padding: 10px 0; }
.bandit-table-scroll { overflow-x: auto; }
.period-picker { display: flex; gap: 8px; margin: 10px 0; flex-wrap: wrap; }
.period-picker select { flex: 1; min-width: 0; max-width: 100%; color: var(--fg); background: var(--bg);
  border: 1px solid var(--border); border-radius: 8px; padding: 10px; font: inherit; }
.period-picker button { width: auto; margin: 0; }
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
.group-row td {
  background: #0b1120; border-top: 1px solid var(--border); border-bottom: 1px solid var(--border);
  padding: 7px 10px; font-size: 12.5px;
}
.group-title { color: var(--accent); font-weight: 700; letter-spacing: 0.2px; }
.tree-branch { color: var(--muted); font-family: monospace; margin-right: 3px; }
.prog-track {
  width: 100%; height: 6px; background: #0b1120; border: 1px solid var(--border);
  border-radius: 999px; overflow: hidden; margin: 5px 0 3px 0;
}
.prog-fill { height: 100%; background: var(--accent); border-radius: 999px; }
.pulse {
  display: inline-block; width: 8px; height: 8px; border-radius: 50%; margin-right: 5px; vertical-align: middle;
}
.pulse-ok { background: var(--ok); box-shadow: 0 0 6px var(--ok); }
.pulse-warn { background: var(--warn); }
.pulse-bad { background: var(--bad); }
.last-cmd {
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 11px;
  color: #cbd5e1; background: #0b1120; border: 1px solid var(--border); border-radius: 5px;
  padding: 3px 6px; margin-top: 4px; max-width: 340px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
}
.sib-pill {
  font-size: 12px; padding: 3px 9px; border-radius: 999px; background: #0b1120;
  border: 1px solid var(--border); color: var(--accent); text-decoration: none;
}
.sib-current { color: var(--fg); border-color: var(--accent); font-weight: 700; }
.epic-bar {
  display: flex; justify-content: space-between; align-items: center; gap: 8px; flex-wrap: wrap;
  background: #0b1120; border: 1px solid var(--border); border-radius: 8px;
  padding: 8px 12px; margin-top: 10px; font-size: 13px;
}
.epic-bar:first-of-type { margin-top: 4px; }
.lane-block {
  padding: 12px 10px 10px 14px; border-bottom: 1px solid var(--border);
  cursor: pointer; transition: background 0.12s ease; border-radius: 6px;
}
.lane-block:last-child { border-bottom: none; padding-bottom: 4px; }
.lane-block:hover { background: rgba(56,189,248,0.08); }
.feed-entry { padding: 10px 2px; border-bottom: 1px solid var(--border); }
.feed-entry:last-child { border-bottom: none; padding-bottom: 2px; }
.lane-top {
  display: flex; justify-content: space-between; align-items: center; gap: 10px; flex-wrap: wrap;
}
.lane-chip {
  font-size: 12px; padding: 2px 8px; border-radius: 6px; background: #0b1120;
  border: 1px solid var(--border); color: #e2e8f0; font-weight: 600;
}
.lane-prog-row {
  display: flex; align-items: center; gap: 12px; margin-top: 8px; flex-wrap: wrap;
}
.lane-prog-row .prog-track { width: 150px; flex-shrink: 0; margin: 0; }
.human-list {
  margin: 12px 0 4px 0; padding: 0; list-style: none; display: grid; gap: 8px;
}
.human-list li {
  background: #0b1120; border: 1px solid var(--border); border-radius: 8px;
  padding: 9px 12px; font-size: 14px; line-height: 1.5;
}
.human-label {
  color: var(--accent); font-weight: 700; font-size: 12px; text-transform: uppercase;
  letter-spacing: 0.4px; display: block; margin-bottom: 2px;
}
.last-cmd-wide {
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 11.5px;
  color: #cbd5e1; background: #0b1120; border: 1px solid var(--border); border-radius: 6px;
  padding: 5px 8px; margin-top: 7px; width: 100%; overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
}
.md-body { font-size: 13.5px; line-height: 1.6; color: #e2e8f0; margin-top: 8px; }
.md-body h1 { font-size: 17px; margin: 12px 0 6px 0; padding-bottom: 4px; border-bottom: 1px solid var(--border); color: #f8fafc; }
.md-body h2 { font-size: 14.5px; margin: 12px 0 6px 0; padding-bottom: 3px; border-bottom: 1px solid rgba(51,65,85,0.65); color: var(--accent); }
.md-body h3 { font-size: 13.5px; margin: 10px 0 4px 0; color: #f1f5f9; }
.md-body h4, .md-body h5, .md-body h6 { font-size: 13px; margin: 8px 0 4px 0; color: #cbd5e1; }
.md-body p { margin: 6px 0; }
.md-body ul, .md-body ol { margin: 6px 0 8px 20px; padding: 0; }
.md-body li { margin: 3px 0; }
.md-inline-code {
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 12px;
  background: #0b1120; border: 1px solid var(--border); border-radius: 4px;
  padding: 1px 5px; color: #7dd3fc;
}
.md-code-wrap { margin: 8px 0; border: 1px solid var(--border); border-radius: 8px; overflow: hidden; background: #0b1120; }
.md-code-lang {
  font-size: 11px; font-weight: 700; text-transform: uppercase; letter-spacing: 0.5px;
  color: var(--muted); background: rgba(255,255,255,0.03); padding: 4px 10px; border-bottom: 1px solid var(--border);
}
pre.md-code {
  margin: 0; border: none; border-radius: 0; padding: 10px 12px; font-size: 12px;
  line-height: 1.5; background: #0b1120; color: #e2e8f0; overflow-x: auto; white-space: pre; word-break: normal;
}
.md-table-wrap { overflow-x: auto; margin: 8px 0; border: 1px solid var(--border); border-radius: 8px; background: #0b1120; }
.md-table-wrap table th { background: rgba(255,255,255,0.04); color: #cbd5e1; padding: 7px 10px; }
.md-table-wrap table td { padding: 6px 10px; vertical-align: top; }
.md-table-wrap table tr:last-child td { border-bottom: none; }
.md-meta-bar { display: flex; flex-wrap: wrap; gap: 6px; margin: 6px 0 10px 0; }
.md-meta-pill { font-size: 11.5px; background: #0b1120; border: 1px solid var(--border); border-radius: 6px; padding: 3px 8px; }
.md-meta-key { color: var(--muted); margin-right: 4px; }
.md-meta-val { color: #f8fafc; font-weight: 600; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; }
.md-quote { border-left: 3px solid var(--accent); background: #0b1120; border-radius: 0 8px 8px 0; padding: 8px 12px; margin: 8px 0; color: #cbd5e1; }
.md-alert-title { font-size: 11px; font-weight: 700; letter-spacing: 0.4px; color: var(--accent); margin-bottom: 2px; }
.md-alert-warning, .md-alert-caution { border-left-color: var(--warn); }
.md-hr { border: none; border-top: 1px solid var(--border); margin: 10px 0; }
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


def _read_latest_backup_manifest(config: FactoryConfig) -> dict[str, Any] | None:
    mf = config.effective_backup_dir / "latest.manifest.json"
    if not mf.is_file():
        return None
    try:
        data = json.loads(mf.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def ensure_csrf_token(store: FactoryStore) -> str:
    tok = store.get_flag("web_csrf_token", "")
    if not tok:
        tok = secrets.token_urlsafe(24)
        store.set_flag("web_csrf_token", tok)
    return tok



_PWA_MANIFEST = json.dumps(
    {
        "name": "Melody Software Factory",
        "short_name": "Factory",
        "start_url": "/",
        "scope": "/",
        "display": "standalone",
        "background_color": "#0f172a",
        "theme_color": "#0b1120",
        "icons": [
            {"src": "/icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any maskable"},
            {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any maskable"},
        ],
    }
).encode("utf-8")

# `skipWaiting` + `clients.claim` make an edited worker replace the installed one on the next page load
# (/sw.js is served `no-store`, so the browser's update check always sees the current bytes).
_SERVICE_WORKER_JS = b"""self.addEventListener('install', () => self.skipWaiting());
self.addEventListener('activate', (event) => event.waitUntil(self.clients.claim()));
self.addEventListener('push', (event) => {
  let data = {};
  try { data = event.data.json(); } catch (_) {}
  event.waitUntil(self.registration.showNotification(data.title || 'Melody Factory', {
    body: data.body || '', tag: data.tag, icon: '/icon-192.png', data: { url: data.url || '/' },
  }));
});
self.addEventListener('notificationclick', (event) => {
  event.notification.close();
  const url = (event.notification.data && event.notification.data.url) || '/';
  event.waitUntil(self.clients.matchAll({ type: 'window', includeUncontrolled: true }).then((wins) => {
    const win = wins.find((w) => 'focus' in w);
    if (!win) return self.clients.openWindow(url);
    // Bring the already-open app to the notification's page; if it cannot be navigated, still focus it.
    return win.navigate(url).then((moved) => (moved || win).focus(), () => win.focus());
  }));
});
"""

# The one page script: registers the service worker and toggles this device's landing-push subscription.
# An installed iPhone app never reloads on resume and has no pull-to-refresh: reload when back after 2+ minutes away.
_RESUME_RELOAD_JS = """(() => {
  let hiddenAt = 0;
  document.addEventListener('visibilitychange', () => {
    if (document.hidden) { hiddenAt = Date.now(); return; }
    if (hiddenAt && Date.now() - hiddenAt > 120000) location.reload();
  });
})();"""

_PUSH_CLIENT_JS = """(async () => {
  const btn = document.getElementById('push-btn'), note = document.getElementById('push-note');
  if (!window.isSecureContext) { note.textContent = 'Landing notifications need the HTTPS address.'; return; }
  if (!('serviceWorker' in navigator) || !('PushManager' in window)) {
    note.textContent = 'To get landing notifications, add this page to your Home Screen and open it from there.';
    return;
  }
  try {
    const reg = await navigator.serviceWorker.register('/sw.js');
    const cfg = await (await fetch('/push/config')).json();
    const send = async (path, body) => {
      const resp = await fetch(path, { method: 'POST', body: JSON.stringify(body),
        headers: { 'Content-Type': 'application/json', 'X-Factory-CSRF': cfg.csrf } });
      if (!resp.ok) throw new Error(await resp.text());
    };
    const keyBytes = Uint8Array.from(atob(cfg.public_key.replace(/-/g, '+').replace(/_/g, '/')), (c) => c.charCodeAt(0));
    let sub = await reg.pushManager.getSubscription();
    const show = () => { btn.textContent = sub ? 'Disable landing notifications' : 'Enable landing notifications'; btn.hidden = false; };
    btn.addEventListener('click', async () => {
      note.textContent = '';
      try {
        if (sub) {
          await send('/push/unsubscribe', { endpoint: sub.endpoint });
          await sub.unsubscribe();
          sub = null;
        } else {
          if (await Notification.requestPermission() !== 'granted') { note.textContent = 'Notifications are blocked for this site.'; return; }
          sub = await reg.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: keyBytes });
          try { await send('/push/subscribe', sub.toJSON()); } catch (err) { await sub.unsubscribe(); sub = null; throw err; }
          note.textContent = 'You will be notified when the factory lands on master.';
        }
      } catch (err) { note.textContent = 'Notification setup failed: ' + err.message; }
      show();
    });
    show();
  } catch (err) { note.textContent = 'Notification setup failed: ' + err.message; }
})();"""


def _pwa_icon_png(size: int) -> bytes:
    """App icon generated in-process: an accent disc on the UI's dark background (full-bleed, so maskable)."""
    bg, fg = bytes((0x0B, 0x11, 0x20)), bytes((0x38, 0xBD, 0xF8))
    center, radius = (size - 1) / 2.0, size * 0.28
    rows = bytearray()
    for y in range(size):
        dy = y - center
        half = int((radius * radius - dy * dy) ** 0.5) if abs(dy) < radius else -1
        left = size if half < 0 else int(center - half)
        span = 0 if half < 0 else 2 * half + 1
        rows += b"\x00" + bg * left + fg * span + bg * (size - left - span)

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    header = struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(bytes(rows), 9)) + chunk(b"IEND", b"")


_PWA_STATIC: dict[str, tuple[str, bytes]] = {
    "/manifest.webmanifest": ("application/manifest+json", _PWA_MANIFEST),
    "/sw.js": ("text/javascript; charset=utf-8", _SERVICE_WORKER_JS),
    "/icon-180.png": ("image/png", _pwa_icon_png(180)),
    "/icon-192.png": ("image/png", _pwa_icon_png(192)),
    "/icon-512.png": ("image/png", _pwa_icon_png(512)),
}


def _fmt_dur_short(seconds: float) -> str:
    s = max(0.0, float(seconds))
    if s < 60.0:
        return f"{s:.0f}s"
    m = s / 60.0
    if m < 60.0:
        return f"{m:.1f}m"
    h = int(m // 60)
    rem = int(m % 60)
    return f"{h}h {rem}m"


def _fmt_ago(seconds: float | None) -> str:
    if seconds is None:
        return "unknown"
    return f"{_fmt_dur_short(seconds)} ago"


def _strip_md_inline(text: str) -> str:
    cleaned = re.sub(r"\*\*(.+?)\*\*", r"\1", text)
    cleaned = cleaned.replace("**", "").replace("`", "")
    cleaned = re.sub(r"^#+\s*", "", cleaned.strip())
    return cleaned.strip()


def _extract_last_action_line(raw_tail: str) -> str:
    from .activity import last_action
    return last_action(raw_tail)


def _enrich_moving_lane(config: FactoryConfig, m: dict[str, Any], now: float) -> dict[str, Any]:
    """Read live worker.log mtime/size, exit.json, and worktree commit/diff count (<3ms)."""
    import subprocess as _sp

    enriched = dict(m)
    item_id = str(m["item"])
    run_id = str(m.get("run_id") or "")
    slug = item_id.lower().replace(".", "-")
    run_dir = config.effective_runs_dir / run_id if run_id else None
    log_p = Path(str(m["log_path"])) if m.get("log_path") else ((run_dir / "worker.log") if run_dir else None)

    log_age_sec: float | None = None
    log_kb = 0
    last_action = ""
    worker_exited = bool(run_dir and (run_dir / "exit.json").is_file())

    if log_p is not None and log_p.is_file():
        try:
            st = log_p.stat()
            log_age_sec = max(0.0, now - st.st_mtime)
            log_kb = max(1, int(st.st_size // 1024)) if st.st_size > 0 else 0
            with log_p.open("rb") as fh:
                if st.st_size > 131072:
                    fh.seek(st.st_size - 131072)
                tail = fh.read().decode("utf-8", errors="replace")
            last_action = _extract_last_action_line(tail)
        except OSError:
            pass

    commits_ahead = 0
    changed_files = 0
    wt = config.worktrees_root / slug
    base_sha = str(m.get("base_sha") or "")
    if (wt / ".git").is_file():
        git_base = ["git", "-c", "core.fsmonitor=false", "-C", str(wt)]
        try:
            if len(base_sha) == 40:
                cnt_p = _sp.run(
                    [*git_base, "rev-list", "--count", f"{base_sha}..HEAD"],
                    capture_output=True, text=True, timeout=1, check=False,
                )
                if cnt_p.returncode == 0 and cnt_p.stdout.strip().isdigit():
                    commits_ahead = int(cnt_p.stdout.strip())
                files_p = _sp.run(
                    [*git_base, "diff", "--name-only", base_sha, "HEAD", "--"],
                    capture_output=True, text=True, timeout=1, check=False,
                )
                if files_p.returncode == 0:
                    changed_files = len([x for x in files_p.stdout.splitlines() if x.strip()])
            if changed_files == 0:
                st_p = _sp.run(
                    [*git_base, "status", "--porcelain"],
                    capture_output=True, text=True, timeout=1, check=False,
                )
                if st_p.returncode == 0:
                    changed_files = len([x for x in st_p.stdout.splitlines() if x.strip()])
        except (OSError, _sp.TimeoutExpired):
            pass

    status = str(m.get("status") or "")
    phase = str(m.get("phase") or "")
    if status == "ready_to_land" or phase == "push_gate":
        step_num, step_label, pct = 4, "Step 4/4 · Ready for Push-Gate", 92
    elif phase in {"development_plan_drafting", "development_plan_reviewing"}:
        step_num, step_label, pct = 0, ("Preparing development plan" if phase.endswith("drafting") else "Reviewing development plan"), 0
    elif worker_exited or phase == "adversarial_review":
        step_num, step_label, pct = 3, "Step 3/4 · Cold Code Review", 78
    elif phase == "pc_cargo" or "cargo-on-pc" in last_action or commits_ahead > 0:
        step_num = 2
        step_label = "Step 2/4 · Cargo Build & Tests" if ("cargo" in last_action.lower() or phase == "pc_cargo") else "Step 2/4 · Verifying Commit"
        pct = 55 if commits_ahead > 0 else 45
    else:
        step_num, step_label, pct = 1, "Step 1/4 · Exploring & Editing", 25

    enriched.update(
        {
            "step_num": step_num,
            "step_label": step_label,
            "progress_pct": pct,
            "log_age_sec": round(log_age_sec, 1) if log_age_sec is not None else None,
            "log_kb": log_kb,
            "last_action": last_action,
            "commits_ahead": commits_ahead,
            "changed_files": changed_files,
            "worker_exited": worker_exited,
        }
    )
    return enriched


def _group_items_for_table(
    rows: list[dict[str, Any]],
    group_rollups: dict[str, dict[str, Any]],
) -> list[tuple[str, str, dict[str, Any] | None, list[dict[str, Any]]]]:
    """Preserve order of first appearance while grouping sibling tasks under their Epic/Batch."""
    order: list[str] = []
    by_gid: dict[str, list[dict[str, Any]]] = {}
    titles: dict[str, str] = {}
    for r in rows:
        gid = str(r.get("group_id") or "standalone")
        gtitle = str(r.get("group_title") or "Standalone Items")
        if gid not in by_gid:
            order.append(gid)
            by_gid[gid] = []
            titles[gid] = gtitle
        by_gid[gid].append(r)
    return [(gid, titles[gid], group_rollups.get(gid), by_gid[gid]) for gid in order]


def build_status_payload(config: FactoryConfig, store: FactoryStore, *, learning_period_id: int | None = None) -> dict[str, Any]:
    disp = Dispatcher(config, store)
    budget = disp.current_budget()
    snap = disp.metrics.summarize(store.list_metrics(), master_green=disp.is_master_green())
    telem = disp.telemetry_report(period_id=learning_period_id)
    now_ts = time.time()
    inbox = store.export_mobile_snapshot(now=now_ts)
    from .idle_health import read as read_idle_health, active_investigation
    inbox['idle_health'] = read_idle_health(store)
    inbox['investigation'] = active_investigation(store)
    rows = {row.item: row for row in store.list_items()}
    inbox["moving"] = [_enrich_moving_lane(config, m, now_ts)
                       if m.get("run_id") else dict(m) for m in inbox["moving"]]
    for entry in inbox["moving"] + inbox.get("queued_or_paused", []):
        row = rows[entry["item"]]
        entry.update(human_summary=row.human_summary, hold_landing=row.hold_landing,
                     park_reason=row.park_reason, requires_landed_dependencies=row.requires_landed_dependencies)
    overview_items = {key: {"title": row.human_summary or row.title,
        "status": row.status, "hold_landing": row.hold_landing,
        "depends_on": list(row.depends_on)} for key, row in rows.items()}
    recent_reviews = store.list_reviews(limit=20)
    recent_landings = store.list_landings(limit=20)
    proxy_decisions = store.list_proxy_decisions(limit=50)
    est_by_item = store.compute_item_clock_estimates(now=now_ts)
    specs_list = []
    for row in store.list_items():
        if (row.spec_text or row.design_text) and row.status not in {"cancelled", "abandoned"}:
            gid, gtitle = derive_item_group(row.item, row.group_id, row.group_title)
            specs_list.append(
                {
                    "item": row.item,
                    "title": row.title,
                    "human_summary": row.human_summary,
                    "status": row.status,
                    "pipeline_stage": row.pipeline_stage,
                    "group_id": gid,
                    "group_title": gtitle,
                    "spec_text": row.spec_text,
                    "spec_sha256": row.spec_sha256,
                    "spec_approved_by": row.spec_approved_by,
                    "design_text": row.design_text,
                    "design_approved_by": row.design_approved_by,
                    **est_by_item.get(row.item, {}),
                }
            )
    raw_last_tick = store.get_flag("last_tick_at", "")
    candidate_stamps: list[float] = []
    if raw_last_tick:
        candidate_stamps.append(float(raw_last_tick))
    for rv_item in recent_reviews[:3]:
        if rv_item.get("created_at"):
            candidate_stamps.append(float(rv_item["created_at"]))
    for ld_item in recent_landings[:3]:
        if ld_item.get("created_at"):
            candidate_stamps.append(float(ld_item["created_at"]))
    for act_r in store.list_active_runs():
        if act_r.get("last_heartbeat_at"):
            candidate_stamps.append(float(act_r["last_heartbeat_at"]))
    last_tick_age_sec = (
        round(max(0.0, now_ts - max(candidate_stamps)), 1)
        if candidate_stamps
        else None
    )
    pool_quotas = load_persisted_quotas(store)
    if not pool_quotas:
        pool_quotas = {pid: asdict(s) for pid, s in collect_live_quotas(config, None).items()}
    snapshots = {pool: PoolQuotaSnapshot(**values) for pool, values in pool_quotas.items()}
    saturated = saturated_pools(config)
    for entry in inbox.get("queued_or_paused", []):
        if entry["status"] != "queued" or entry.get("waiting_on"):
            continue
        blockers: set[str] = set()
        if not config.worker_commands:
            entry["routing_blocker"] = "No worker commands configured."
        elif disp.worker_choice(rows[entry["item"]], snapshots, saturated=saturated, blockers=blockers) is None:
            entry["routing_blocker"] = "Waiting for a worker. " + ", ".join(sorted(blockers)) + "."
    raw_duty = store.get_flag("last_duty_audit_json", "")
    duty_audit: dict[str, Any] | None = None
    if raw_duty:
        try:
            parsed_duty = json.loads(raw_duty)
            if isinstance(parsed_duty, dict):
                duty_audit = parsed_duty
        except json.JSONDecodeError:
            duty_audit = None
    from .sleep_mode import build_sleep_status_payload

    return {
        "overview_items": overview_items,
        "snapshot_at": now_ts,
        "budget": asdict(budget),
        "metrics": asdict(snap),
        "telemetry": asdict(telem),
        "bandit": build_bandit_payload(config, store, period_id=learning_period_id),
        "pool_quotas": pool_quotas,
        "inbox": inbox,
        "last_tick_age_sec": last_tick_age_sec,
        "recent_reviews": recent_reviews,
        "recent_landings": recent_landings,
        "proxy_decisions": proxy_decisions,
        "duty_audit": duty_audit,
        "plan_counts": store.plan_registry_counts(),
        "latest_backup": _read_latest_backup_manifest(config),
        "specs": specs_list,
        "sleep_status": build_sleep_status_payload(config, store),
    }


def _layout(title: str, active_tab: str, payload: dict[str, Any], body_html: str, flash: str = "") -> bytes:
    budget = payload["budget"]
    inbox = payload["inbox"]
    proxy_cnt = sum(1 for d in payload.get("proxy_decisions", []) if d.get("status") in {"proxy_decided", "parked_for_doug"})
    moving_cnt = sum(bool(m.get("run_id")) and m["status"] != "ready_to_land" for m in inbox["moving"])
    ms_cnt = len(inbox["left_to_milestone"])
    badge_cls = "badge-ok" if budget["within_budget"] else "badge-warn"
    badge_txt = (
        f"Read-Only · Slots {budget['product_slots']}/{budget['total_slots']}"
        if budget["within_budget"]
        else f"Budget Trip ({', '.join(budget['tripped_reasons'])})"
    )
    if active_tab == "moving":
        badge_cls = "badge-neutral"
        badge_txt = f"{moving_cnt} running"
    sleep_mode_val = str((payload.get("sleep_status") or {}).get("sleep_mode") or "off")
    if sleep_mode_val == "draining":
        badge_cls = "badge-warn"
        badge_txt = "Draining -> Sleep"
    elif sleep_mode_val == "sleeping":
        badge_cls = "badge-neutral"
        badge_txt = "Sleeping"
    specs_cnt = len(payload.get("specs", []))
    p_counts = payload.get("plan_counts") or {}
    plan_lbl = f"Plan ({p_counts['plan_open']})" if p_counts.get("plan_total") else "Plan"
    debt_lbl = f"Debt ({p_counts['debt_open']})" if p_counts.get("debt_total") else "Debt"
    sleep_lbl = "Sleep (Zzz)" if sleep_mode_val in {"draining", "sleeping"} else "Sleep"
    tabs = [
        ("/", "moving", "Overview"),
        (push.FEED_PATH, "feed", "Feed"),
        ("/specs", "specs", f"Specs ({specs_cnt})"),
        ("/plan", "plan", plan_lbl),
        ("/debt", "debt", debt_lbl),
        ("/decisions", "decisions", "Decisions"),
        ("/builds", "builds", "Builds"),
        ("/telemetry", "telemetry", "Models"),
        ("/milestone", "milestone", f"Milestone ({ms_cnt})"),
        ("/sleep", "sleep", sleep_lbl),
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
  <link rel="manifest" href="/manifest.webmanifest">
  <meta name="theme-color" content="#0b1120">
  <meta name="apple-mobile-web-app-capable" content="yes">
  <meta name="mobile-web-app-capable" content="yes">
  <meta name="apple-mobile-web-app-title" content="Factory">
  <link rel="apple-touch-icon" href="/icon-180.png">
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
    <div class="card">
      <button id="push-btn" class="btn btn-secondary" type="button" hidden>Enable landing notifications</button>
      <p id="push-note" class="muted"></p>
    </div>
  </main>
  <script>{_RESUME_RELOAD_JS}</script>
  <script>{_PUSH_CLIENT_JS}</script>
</body>
</html>
"""
    return doc.encode("utf-8")



def render_plan_tab(plan_data: dict[str, Any], latest_backup: dict[str, Any] | None = None) -> str:
    """Read-only view of the SQLite Release Plan (`R1`..`R7`), batches, and items."""
    bkp_note = ""
    if latest_backup:
        r2_tag = (
            f"R2 bucket `{latest_backup['r2_bucket']}` verified"
            if latest_backup.get("r2_uploaded_gzip_sha256")
            else "Local WAL-safe snapshot verified · awaiting R2 credentials"
        )
        bkp_note = (
            f"<div class='muted' style='margin-top:6px;font-size:12px;'>"
            f"Latest SQLite backup: <code>{_esc(latest_backup.get('snapshot_name') or '')}</code> "
            f"({_esc(r2_tag)}, sha256 <code>{_esc(str(latest_backup.get('sqlite_sha256') or '')[:12])}</code>)</div>"
        )

    if not plan_data.get("has_plan"):
        return (
            "<div class='card'><h2>Melody Release Plan (SQLite)</h2>"
            "<p class='muted'>No release plan imported yet. Run <code>factory.cli import-plan</code>.</p>"
            f"{bkp_note}</div>"
        )

    rel_cur = str(plan_data.get("release_filter") or "")
    st_cur = str(plan_data.get("state_filter") or "open")

    state_links = []
    for key, lbl in (("open", "Open / Active"), ("factory", "In Factory Queue"), ("done", "Done"), ("all", "All")):
        href = f"/plan?state={quote(key)}" + (f"&release={quote(rel_cur)}" if rel_cur else "")
        cls = "badge badge-ok" if st_cur == key else "sib-pill"
        state_links.append(f"<a class='{cls}' style='text-decoration:none;' href='{_esc(href)}'>{_esc(lbl)}</a>")
    if rel_cur:
        state_links.append(
            f"<a class='sib-pill' style='text-decoration:none;' href='/plan?state={_esc(quote(st_cur))}'>Clear release filter ({_esc(rel_cur)})</a>"
        )

    rel_rows: list[str] = []
    for r in plan_data.get("releases", []):
        rid = str(r["release_id"])
        tot = int(r["total"])
        done = int(r["done"])
        open_c = int(r["open"])
        inf = int(r["in_factory"])
        href = f"/plan?release={quote(rid)}&state={quote(st_cur)}"
        active_mark = " &larr; viewing" if rid == rel_cur else ""
        inf_badge = f" <span class='badge badge-warn'>{inf} in factory</span>" if inf > 0 else ""
        rel_rows.append(
            f"<tr class='clickable-row' onclick=\"window.location='{_esc(href)}'\">"
            f"<td><a class='item-link' href='{_esc(href)}'><strong>{_esc(rid)}</strong> — {_esc(r['title'])}</a>{active_mark}{inf_badge}"
            f"<br><span class='muted'>{_esc(str(r.get('what_someone_can_do') or '')[:160])}</span></td>"
            f"<td class='num'>{done} / {tot}</td>"
            f"<td class='num'>{open_c}</td>"
            f"<td class='num'>{int(r['rem_low'])}–{int(r['rem_high'])}</td></tr>"
        )

    item_rows: list[str] = []
    for it in plan_data.get("items", []):
        iid = str(it["item_id"])
        id_cell = (
            f"<a class='item-link' href='{_esc(item_href(iid))}'>{_esc(iid)}</a>"
            if it.get("in_factory")
            else f"<code>{_esc(iid)}</code>"
        )
        f_st = it.get("factory_status")
        st_cell = (
            f"<span class='badge badge-ok'>factory:{_esc(f_st)}</span>"
            if f_st
            else f"<code>{_esc(it['effective_state'])}</code>"
        )
        deps_txt = ", ".join(it.get("depends_on") or []) or "—"
        item_rows.append(
            f"<tr><td>{id_cell}<br><span class='muted'>{_esc(it['batch_id'])} · {_esc(it.get('role') or '')}</span></td>"
            f"<td>{_esc(str(it['change_summary'])[:220])}</td>"
            f"<td>{st_cell}</td>"
            f"<td class='muted'>{_esc(deps_txt)}</td>"
            f"<td class='num'>{int(it['remaining_low'])}–{int(it['remaining_high'])}</td></tr>"
        )

    return (
        f"<div class='card'><h2>Melody Release Plan (SQLite Authority)</h2>"
        f"<p class='muted'><strong>{plan_data['done_items']}</strong> done / <strong>{plan_data['total_items']}</strong> total items "
        f"(<strong>{plan_data['open_items']}</strong> open across R1–R7).</p>"
        f"{bkp_note}"
        f"<div style='display:flex;gap:6px;flex-wrap:wrap;margin-top:10px;'>{''.join(state_links)}</div></div>"
        f"<div class='card'><h2>Releases (Click to Filter)</h2>"
        f"<table><tr><th>Release</th><th class='num'>Done</th><th class='num'>Open</th><th class='num'>Rem Changes</th></tr>"
        f"{''.join(rel_rows)}</table></div>"
        f"<div class='card'><h2>Plan Items ({plan_data['matching_items_count']} matching, showing up to 300)</h2>"
        f"<table><tr><th>Item</th><th>Change</th><th>State</th><th>Depends On</th><th class='num'>Rem</th></tr>"
        f"{''.join(item_rows) or '<tr><td colspan=5 class=muted>No items match current filter.</td></tr>'}</table></div>"
    )


def render_debt_tab(debt_data: dict[str, Any]) -> str:
    """Read-only view of the SQLite `APD-*` / `APD-NEW-*` Debt Register."""
    if not debt_data.get("has_debt"):
        return (
            "<div class='card'><h2>Delivery Debt Register (SQLite)</h2>"
            "<p class='muted'>No debt register imported yet. Run <code>factory.cli import-plan</code>.</p></div>"
        )

    st_cur = str(debt_data.get("status_filter") or "open")
    filter_links = []
    for key, lbl in (
        ("open", f"Open / Deferred ({debt_data['open_count']})"),
        ("closed", f"Closed ({debt_data['closed_count']})"),
        ("all", f"All ({debt_data['total_count']})"),
    ):
        cls = "badge badge-ok" if st_cur == key else "sib-pill"
        filter_links.append(f"<a class='{cls}' style='text-decoration:none;' href='/debt?filter={_esc(quote(key))}'>{_esc(lbl)}</a>")

    rows_html: list[str] = []
    for d in debt_data.get("items", []):
        f_links = set(d.get("factory_owner_links") or [])
        owners_parts = [
            f"<a class='item-link' href='{_esc(item_href(oid))}'>{_esc(oid)}</a>" if oid in f_links else f"<code>{_esc(oid)}</code>"
            for oid in (d.get("owner_items") or [])
        ]
        owners_html = ", ".join(owners_parts) if owners_parts else "—"
        st_badge = (
            "<span class='badge badge-ok'>closed</span>"
            if d.get("is_closed")
            else "<span class='badge badge-warn'>open</span>"
        )
        rows_html.append(
            f"<tr><td><code>{_esc(d['debt_id'])}</code><br>{st_badge}</td>"
            f"<td><strong>{_esc(str(d.get('area') or '')[:120])}</strong>"
            f"<br><span class='muted'>{_esc(str(d.get('impact') or d.get('evidence') or '')[:220])}</span></td>"
            f"<td>{owners_html}</td>"
            f"<td class='muted'>{_esc(str(d.get('status_cell') or '')[:180])}</td></tr>"
        )

    return (
        f"<div class='card'><h2>Delivery Debt Register (SQLite)</h2>"
        f"<p class='muted'>Losslessly tracks all <code>APD-*</code> and <code>APD-NEW-*</code> records outside git table churn.</p>"
        f"<div style='display:flex;gap:6px;flex-wrap:wrap;margin-top:10px;'>{''.join(filter_links)}</div></div>"
        f"<div class='card'><h2>Debt Items ({debt_data['matching_count']} matching, showing up to 400)</h2>"
        f"<table><tr><th>ID</th><th>Area &amp; Impact</th><th>Owners</th><th>Status</th></tr>"
        f"{''.join(rows_html) or '<tr><td colspan=4 class=muted>No debt items match filter.</td></tr>'}</table></div>"
    )

def render_specs_tab(payload: dict[str, Any]) -> str:
    """Read-only view of all Sealed Acceptance Specs & Design Docs, rendered as clean Markdown."""
    specs = payload.get("specs", [])
    group_rollups = payload.get("inbox", {}).get("groups", {})
    intro = (
        '<div class="card"><h2>Sealed Acceptance Specs &amp; Agreed Contracts</h2>'
        '<p class="muted">Exact specs approved before implementation, sealed by SHA-256 in SQLite and passed untouched to workers, cold reviewers, and Review Chair.</p></div>'
    )
    if not specs:
        return intro + '<div class="card"><p class="muted">No Acceptance Specs recorded yet.</p></div>'

    grouped = _group_items_for_table(specs, group_rollups)
    out: list[str] = [intro]
    for gid, gtitle, rollup, gitems in grouped:
        if gid != "standalone" or len(grouped) > 1:
            stat_txt = f"{rollup['landed']}/{rollup['total']} landed" if rollup else ""
            out.append(
                f"<div class='epic-bar'><span class='group-title'>{_esc(gtitle)}</span>"
                f"<span class='muted' style='font-size:12px;'>{_esc(stat_txt)}</span></div>"
            )
        for s in gitems:
            raw_item = str(s["item"])
            st = str(s.get("status") or "queued")
            is_landed = st == "landed"
            b_cls = "badge-ok" if st in {"landed", "ready_to_land"} else ("badge-warn" if st == "running" else "badge-ok")
            app_by = f"approved by {s['spec_approved_by']}" if s.get("spec_approved_by") else "draft"
            sha_txt = f" · sha256 {str(s['spec_sha256'])[:10]}" if s.get("spec_sha256") else ""
            open_attr = "" if is_landed else " open"
            summary_sub = (
                f"<div class='muted' style='margin:4px 0 6px 0;'>{_esc(s['human_summary'])}</div>"
                if s.get("human_summary")
                else ""
            )
            spec_md = render_markdown(str(s.get("spec_text") or ""), parse_leading_meta=True) if s.get("spec_text") else ""
            des_md = (
                f"<details class='fold' style='margin-top:8px;'><summary><strong>Design Document</strong> "
                f"<span class='muted'>({_esc(s.get('design_approved_by') or 'draft')})</span></summary>"
                f"{render_markdown(str(s['design_text']), parse_leading_meta=False)}</details>"
                if s.get("design_text")
                else ""
            )
            s_fp = float(s.get("first_pass_hours") or 0.4)
            s_sc = float(s.get("scaled_hours") or 0.7)
            s_el = float(s.get("elapsed_hours") or 0.0)
            est_pill = (
                f"Actual {s_el:.1f}h (est {s_fp:.1f}h / {s_sc:.1f}h)"
                if is_landed
                else f"Est {s_fp:.1f}h 1st · {s_sc:.1f}h scaled"
            )
            out.append(
                f"<div class='card' style='margin-top:8px;'>"
                f"<div style='display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;'>"
                f"<div><a class='item-link' href='{_esc(item_href(raw_item))}'>{_esc(raw_item)}</a> "
                f"&middot; <span style='font-weight:600;'>{_esc(s.get('title') or '')}</span></div>"
                f"<div style='display:flex;gap:6px;align-items:center;'><span class='lane-chip'>{_esc(est_pill)}</span>"
                f"<span class='badge {b_cls}'>{_esc(st.replace('_', ' '))}</span></div></div>"
                f"{summary_sub}"
                f"<details class='fold'{open_attr} style='margin-top:4px;'>"
                f"<summary><strong>Sealed Acceptance Spec</strong> <span class='muted'>({_esc(app_by + sha_txt)})</span></summary>"
                f"{spec_md}</details>"
                f"{des_md}"
                f"</div>"
            )
    return "".join(out)


def render_decisions_tab(payload: dict[str, Any]) -> str:
    """Read-only view of Doug's Proxy assumed decisions and any reserved red-line holds."""
    decisions = payload.get("proxy_decisions", [])
    intro = (
        '<div class="card"><h2>Doug\'s Proxy &amp; Milestone Review List (Read-Only)</h2>'
        '<p class="muted">Reversible design/UX forks are decided automatically by <strong>Doug\'s Proxy</strong> so lanes never wait on web forms. '
        'Every guess below is explicitly marked unreviewed — tell <code>agy</code> in chat to override any choice at milestone review.</p></div>'
    )
    if not decisions:
        return intro + '<div class="card"><p class="muted">No Proxy guesses or reserved holds recorded yet.</p></div>'

    cards: list[str] = []
    for d in decisions:
        raw_item = str(d["item"])
        st = str(d.get("status") or "proxy_decided")
        if st == "deferred":
            badge = '<span class="badge badge-warn">Deferred · not applied</span>'
        elif st == "parked_for_doug":
            badge = '<span class="badge badge-bad">Reserved for Doug (ask via agy)</span>'
        elif st == "overridden_by_doug":
            badge = '<span class="badge badge-warn">Overridden by Doug</span>'
        else:
            badge = '<span class="badge badge-ok">Proxy guess · unreviewed by Doug</span>'
        ov_html = (
            f"<div class='callout'><strong>Doug override:</strong> {_esc(d.get('doug_override'))}</div>"
            if d.get("doug_override")
            else ""
        )
        cards.append(
            f"<div class='card'>"
            f"<div style='display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;margin-bottom:6px;'>"
            f"<div><strong>#{int(d['id'])}</strong> &middot; <a class='item-link' href='{_esc(item_href(raw_item))}'>{_esc(raw_item)}</a> "
            f"<span class='muted'>({_esc(d.get('proxy_pool'))}:{_esc(d.get('proxy_model'))} via {_esc(d.get('source_role'))})</span></div>"
            f"{badge}</div>"
            f"<div style='font-size:14px;margin-bottom:4px;'><strong>{_esc(d.get('decision_made'))}</strong></div>"
            f"<div class='muted'>Question: {_esc(d.get('question'))}</div>"
            f"<div class='muted'>Why: {_esc(d.get('why'))} &middot; How to undo: {_esc(d.get('undo_how'))}</div>"
            f"{ov_html}</div>"
        )
    return intro + "".join(cards)


def _overview_link(entry: dict[str, Any]) -> str:
    label = entry.get("human_summary") or entry.get("title") or entry["item"]
    return f"<a class='item-link' href='{_esc(item_href(str(entry['item'])))}'>{_esc(label)}</a>"


def _render_capacity_instruction(event: dict[str, Any]) -> str:
    if is_landing_capacity_notice(event):
        return f"<p style='white-space:pre-wrap;overflow-wrap:anywhere;'>{_esc(event['detail'])}</p>"
    return ""


def render_moving_tab(payload: dict[str, Any]) -> str:
    """Separate actual worker activity from finished candidates and explicit blockers."""
    inbox = payload["inbox"]
    moving = inbox["moving"]
    running = [m for m in moving if m.get("run_id") and m["status"] != "ready_to_land"]
    ready = [m for m in moving if m["status"] == "ready_to_land"]
    held = [m for m in ready if m.get("hold_landing")]
    orphaned = [m for m in moving if not m.get("run_id") and m["status"] != "ready_to_land"]
    queued = inbox.get("queued_or_paused", [])
    names = payload.get("overview_items", {})
    heading = f"{len(running)} item{'s' if len(running) != 1 else ''} running" if running else "No workers are running"
    investigation = inbox.get("investigation")
    if investigation and not running:
        heading = "Investigating a blocker"
    summary = f"{len(ready)} finished but not merged. {len(held)} have an explicit hold."
    snapshot = payload.get("snapshot_at")
    checked = datetime.fromtimestamp(snapshot).strftime("%H:%M:%S") if snapshot else "now"
    activity = []
    for entry in running:
        last_action = entry.get('last_action') or 'Activity details unavailable'
        phase = str(entry.get('phase') or '')
        if phase in {'development_plan_drafting', 'development_plan_reviewing'}:
            state = 'Preparing development plan' if phase.endswith('drafting') else 'Reviewing development plan'
            detail = 'Implementation starts after plan approval.'
        elif entry.get('worker_exited') or phase == 'adversarial_review':
            state = 'In independent review' if 'review' in phase else 'Worker finished; awaiting review'
            detail = f"Last worker action: {last_action}"
        else:
            state = f"Last action: {last_action}"
            detail = ''
        if entry.get('log_age_sec') is not None:
            age = float(entry['log_age_sec'])
            stamp = f"Log updated {_fmt_ago(age)}"
            if age > 300:
                stamp += ' · check for a stall'
            detail = f"{detail} · {stamp}" if detail else stamp
        activity.append(f"<div class='lane-block'><strong>{_overview_link(entry)}</strong>"
                        f"<p>{_esc(state)}</p><p class='muted'>{_esc(detail)}</p></div>")
    if investigation:
        age = max(0, (snapshot or time.time()) - investigation['started_at'])
        target = (_overview_link(investigation) if investigation['item'] != '_fleet'
                  else 'Factory progress')
        activity.append(f"<div class='lane-block'><strong>{target}</strong>"
                        f"<p>Duty Officer is checking the blocker and next recovery step.</p>"
                        f"<p class='muted'>Investigation started {_fmt_ago(age)}.</p></div>")
    for entry in orphaned:
        activity.append(f"<div class='lane-block'>{_overview_link(entry)}<p>No worker is attached. Factory investigation needed.</p></div>")

    parts = [f"<div class='card'><h2>{heading}</h2>"
             + "".join(activity) + f"<p>{summary}</p>"
             f"<p class='muted'>Checked {checked} · <a class='item-link' href='/'>Refresh</a></p></div>"]

    idle = inbox.get('idle_health', {})
    if not running and not investigation and idle.get('state') not in {None, 'clear'}:
        parts.append("<div class='card'><h2>Factory needs attention</h2><p>" + _esc(idle.get('summary')) + "</p></div>")
    if inbox.get('needs_you'):
        parts.append("<div class='card'><h2>Needs your decision</h2>" + "".join(
            f"<div><p>{_esc(e['summary'])}</p>"
            + (_render_capacity_instruction(e) or f"<a class='item-link' href='{_esc(push.decision_url(e))}'>Read the decision</a>")
            + "</div>"
            for e in inbox['needs_you']) + "</div>")
    if held:
        cards = []
        for entry in held:
            reason = entry.get("park_reason") or "A landing hold is set, but its reason has not been recorded. The factory owner needs to explain or clear it."
            cards.append(f"<div class='lane-block'><strong>{_overview_link(entry)}</strong>"
                         f"<p>{_esc(reason)}</p></div>")
        parts.append("<div class='card'><h2>What is blocking progress</h2>" + "".join(cards) + "</div>")
    elif not running and not investigation and not ready and queued:
        parts.append("<div class='card'><h2>What is blocking progress</h2>"
                     "<p>Work is queued or paused, but no worker is running. The factory owner needs to check the blockers below.</p></div>")

    eligible = [m for m in ready if not m.get("hold_landing")]
    if eligible:
        parts.append("<div class='card'><h2>Waiting to merge</h2>" + "".join(
            f"<p>{_overview_link(m)} — awaiting final checks and merge.</p>" for m in eligible) + "</div>")

    waiting = []
    for entry in queued:
        row = names.get(entry["item"], {})
        deps = entry.get("waiting_on", [])
        if entry["status"] == "parked_score_gap":
            deps = [d for d in row.get("depends_on", []) if names.get(d, {}).get("status") != "landed"]
        if deps:
            reason = "Waiting for: " + ", ".join(names.get(d, {}).get("title", d) for d in deps)
        elif entry.get("park_reason"):
            reason = str(entry["park_reason"])
        elif entry["status"] == "parked_score_gap":
            reason = "Waiting for a missing compiler capability to be repaired."
        elif entry["status"] == "queued":
            reason = entry.get("routing_blocker") or "Queued. No worker assigned."
        else:
            reason = "Paused; see item details for the recorded decision."
        waiting.append(f"<p><strong>{_overview_link(entry)}</strong><br><span class='muted'>{_esc(reason)}</span></p>")
    if waiting:
        parts.append(f"<details class='card'><summary>Remaining work ({len(waiting)})</summary>{''.join(waiting)}</details>")

    landings = [l for l in payload["recent_landings"] if int(l.get("gate_exit_code", 1)) == 0][:3]
    if landings:
        done = []
        for landing in landings:
            links = ", ".join(_overview_link({"item": item, "title": names.get(item, {}).get("title", item)}) for item in landing["items"])
            ago = _fmt_ago(max(0, time.time() - float(landing["created_at"])))
            done.append(f"<p>{links}<br><span class='muted'>Merged {ago}</span></p>")
        parts.append("<div class='card'><h2>Recently completed</h2>" + "".join(done) + "<a class='item-link' href='/feed'>All completed work</a></div>")
    return "".join(parts)

FEED_PAGE_LANDINGS = 100


def render_handoff(store: FactoryStore, identity: str) -> str | None:
    import difflib
    row = store._conn.execute("SELECT * FROM reviewed_handoffs WHERE id=?", (identity,)).fetchone()
    if row is None:
        return None
    proposal = json.loads(row['payload_json'])
    choices = "".join(f"<li>{_esc(choice)}</li>" for choice in proposal['choices'])
    amendments = []
    for amendment in proposal['amendments']:
        diff = ''.join(difflib.unified_diff(amendment['old_text'].splitlines(True),
            amendment['new_text'].splitlines(True), fromfile='Current spec', tofile='Proposed spec'))
        amendments.append(f"<details><summary>{_esc(amendment['item'])}: exact changes</summary><pre>{_esc(diff)}</pre></details>")
    state = {'awaiting_owner': 'Waiting for your decision', 'approved': 'Approved; Factory is continuing',
             'done': 'Handoff complete; normal Factory work continues', 'rejected': 'Changes requested',
             'blocked': 'Factory repair needed'}.get(row['state'], row['state'])
    return ("<!doctype html><html><meta name='viewport' content='width=device-width,initial-scale=1'>"
            "<title>Reviewed decision</title><style>body{font:17px system-ui;max-width:850px;margin:24px auto;padding:0 16px;}"
            "pre{white-space:pre-wrap;overflow-wrap:anywhere;font-size:13px;}li{margin:12px 0}details{margin:20px 0}</style>"
            f"<a href='/'>Factory</a><h1>{_esc(proposal['question'])}</h1><p><strong>{_esc(state)}</strong></p>"
            f"<ul>{choices}</ul><p>Approval lets Factory land the reviewed contracts in order, apply the exact spec changes, "
            "and resume construction through its existing reviews and checks.</p>"
            f"<p>{_esc(row['error'] or '')}</p>"
            + ''.join(amendments) + f"<details><summary>Reviewed proposal and evidence</summary><pre>{_esc(proposal['document'])}</pre></details>"
            f"<details><summary>Decision identity</summary><pre>{_esc(identity)}\n{_esc(row['payload_sha256'])}</pre></details></html>")


def render_needs_you_card(store: FactoryStore) -> str:
    """Open needs-you events (oldest first) with exactly the text of their push notification; empty when none."""
    rows: list[str] = []
    for event in store.list_open_needs_you(limit=FEED_PAGE_LANDINGS):
        when = datetime.fromtimestamp(event["created_at"]).astimezone().strftime("%a %b %d, %Y %H:%M %Z")
        handoff = store._conn.execute("SELECT id FROM reviewed_handoffs WHERE event_id=?", (event['id'],)).fetchone()
        link = f"<p><a href='/handoff/{_esc(handoff['id'])}'>Read the decision and exact changes</a></p>" if handoff else ""
        body = _esc(push.needs_you_message(event)['body'])
        if store.get_item(str(event['item'])) is not None:
            body = f"<a class='item-link' href='{_esc(item_href(str(event['item'])))}'>{body}</a>"
        rows.append(
            f"<div class='feed-entry'><div class='muted' style='font-size:12px;'>{_esc(when)}</div>"
            f"<div style='margin-top:3px;font-size:14px;color:#e2e8f0;overflow-wrap:anywhere;'>"
            f"{body}</div>{_render_capacity_instruction(event)}{link}</div>"
        )
    if not rows:
        return '<div class="card"><h2>Needs Your Decision</h2><p>No decisions are blocking active work.</p></div>'
    return f'<div class="card"><h2>Needs Your Decision</h2>{"".join(rows)}</div>'


def render_feed_tab(store: FactoryStore) -> str:
    """Open needs-you items, then landings on master newest first, each with exactly its push text."""
    return render_needs_you_card(store) + _render_landings_card(store)


def _render_landings_card(store: FactoryStore) -> str:
    rows: list[str] = []
    for landing in store.list_recent_successful_landings(limit=FEED_PAGE_LANDINGS):
        when = datetime.fromtimestamp(landing["created_at"]).astimezone().strftime("%a %b %d, %Y %H:%M %Z")
        body = _esc(push.landing_message(store, landing)['body'])
        items = [str(item) for item in landing['items'] if store.get_item(str(item)) is not None]
        if len(landing['items']) == 1 and items:
            body = f"<a class='item-link' href='{_esc(item_href(items[0]))}'>{body}</a>"
        elif items:
            body += "<p>" + " · ".join(
                f"<a class='item-link' href='{_esc(item_href(item))}'>{_esc(item)}</a>" for item in items
            ) + "</p>"
        rows.append(
            f"<div class='feed-entry'><div class='muted' style='font-size:12px;'>{_esc(when)}</div>"
            f"<div style='margin-top:3px;font-size:14px;color:#e2e8f0;overflow-wrap:anywhere;'>"
            f"{body}</div></div>"
        )
    if not rows:
        return '<div class="card"><h2>Landed on Master</h2><p class="muted">No completed landings recorded yet.</p></div>'
    note = f"<p class='muted'>Latest {len(rows)} landings, newest first; the same text as the landing notifications.</p>"
    return f'<div class="card"><h2>Landed on Master</h2>{note}{"".join(rows)}</div>'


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
        f'<div class="card"><h2>Remaining capacity</h2><table><tr><th>Pool</th><th>5-hour remaining</th><th>Weekly remaining</th></tr>{q_rows}</table></div>'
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
            f"<tr><td><code>{_esc(p['phase'])}</code></td><td>{p['span_count']}</td><td>{_esc(_fmt_dur_short(float(p['total_sec'])))}</td><td><strong>{p['share_pct']:.1f}%</strong></td></tr>"
            for p in t["phase_breakdown"]
        )
        ph_card = f'<div class="card"><h2>Wall-Clock Bottleneck Split (SQLite phase_spans)</h2><table><tr><th>Phase</th><th>Spans</th><th>Total</th><th>Share</th></tr>{ph_rows}</table></div>'
    else:
        ph_card = '<div class="card"><h2>Wall-Clock Bottleneck Split</h2><p class="muted">No phase spans recorded yet.</p></div>'

    roi_by_class = t.get("roi_by_class", {})
    bandit = payload.get("bandit", {})
    evidence = {r['arm_key']: r for r in bandit.get('evidence', [])}
    roi_rows_html = []
    for cls_name, crows in sorted(roi_by_class.items()):
        roi_rows_html.append(
            f"<tr class='group-row'><td colspan='7'><span class='group-title'>{_esc(task_name(cls_name))}</span></td></tr>"
        )
        for r in crows:
            actual = evidence.get(r['arm_key'])
            successes = str(actual['passes']) if actual else str(round(r['measured_pass_rate'] * r['observations']))
            tasks = str(actual['distinct_tasks']) if actual else '—'
            cost = (f"${r['ewma_cost_usd']:.2f}" if r.get('has_measured_cost')
                    else f"~${r['ewma_cost_usd']:.2f} (estimated prior)")
            roi_rows_html.append(
                f"<tr><td>{_esc(model_name(r))}<br><span class='muted'>{_esc(r['pool'])}</span></td>"
                f"<td class='num'>{successes} / {r['observations']}</td><td class='num'>{tasks}</td>"
                f"<td class='num'>{r['measured_pass_rate']*100:.0f}%</td><td class='num'>{_esc(cost)}</td>"
                f"<td class='num'>{r['ewma_wall_min']:.1f}m</td>"
                f"<td class='num'>{float(r.get('clean_passes_per_usd', 0)):.2f}</td></tr>"
            )
    roi_card = (
        '<div class="card"><h2>Results by kind of work</h2>'
        '<p class="muted">Successful outcomes / evaluated attempts excludes unresolved outcomes. '
        'Distinct tasks counts tasks tried, including those still running. Costs are API-equivalent estimates, '
        'not subscription bills. Some costs still use a prior estimate.</p>'
        '<div class="bandit-table-scroll"><table class="roi-table"><thead><tr><th>Model and reasoning</th>'
        '<th class="num">Successes / evaluated</th><th class="num">Distinct tasks</th><th class="num">Success rate</th>'
        '<th class="num">Avg estimated cost</th><th class="num">Avg time</th><th class="num">Successes / $1</th>'
        '</tr></thead><tbody>' + ''.join(roi_rows_html) + '</tbody></table></div></div>'
        if roi_rows_html else '<div class="card"><h2>Results by kind of work</h2><p>No evaluated results yet.</p></div>'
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

    return (
        q_card + render_bandit_story(bandit)
        + '<details class="bandit-details"><summary>Detailed results and factory health</summary>'
        + roi_card + '<h2>Factory health across periods</h2>' + eta_card + rej_card + ph_card + calib_card + rev_list + '</details>'
    )


def render_milestone_tab(payload: dict[str, Any]) -> str:
    t = payload["telemetry"]
    items = payload["inbox"]["left_to_milestone"]
    group_rollups = payload["inbox"].get("groups", {})
    rem_scaled_sum = sum(float(m.get("remaining_scaled_hours") or m.get("scaled_hours") or m.get("estimated_hours", 1.0)) for m in items)
    fp_sum = sum(float(m.get("first_pass_hours") or m.get("estimated_hours", 1.0)) for m in items)
    shown_scaled = rem_scaled_sum if items else float(t["scaled_milestone_eta_hours"])
    header = (
        f'<div class="card"><h2>Left to Milestone — {shown_scaled:.1f}h remaining (scaled) &middot; {fp_sum:.1f}h first-pass</h2>'
        f'<p class="muted">{len(items)} unlanded milestone item(s) — each item shows both single-pass clock hours '
        f'and failure/gate-scaled clock hours ({t["effective_pass_rate"]*100:.0f}% rolling first-pass rate).</p></div>'
    )
    if not items:
        return header + '<div class="card"><p class="muted">No unlanded milestone items queued.</p></div>'
    grouped = _group_items_for_table(items, group_rollups)
    blocks: list[str] = []
    for gid, gtitle, rollup, gitems in grouped:
        grp_sc = sum(
            float(x.get("remaining_scaled_hours") or x.get("scaled_hours") or x.get("estimated_hours", 1.0))
            for x in gitems
        )
        if gid != "standalone" or len(grouped) > 1:
            stat_parts = []
            if rollup:
                stat_parts.append(f"{rollup['landed']}/{rollup['total']} landed")
            stat_parts.append(f"{grp_sc:.1f}h rem")
            blocks.append(
                f"<div class='epic-bar'>"
                f"<span class='group-title'>{_esc(gtitle)}</span>"
                f"<span class='muted' style='font-size:12px;'>{_esc(' · '.join(stat_parts))}</span>"
                f"</div>"
            )
        for idx, m in enumerate(gitems):
            branch_chr = ("└─ " if idx == len(gitems) - 1 else "├─ ") if gid != "standalone" else ""
            fp_h = float(m.get("first_pass_hours") or m.get("estimated_hours", 0.4))
            sc_h = float(m.get("scaled_hours") or (fp_h / 0.7 + 0.08))
            el_h = float(m.get("elapsed_hours") or 0.0)
            st_raw = str(m.get("status") or "queued")
            if st_raw == "ready_to_land":
                b_cls = "badge-ok"
            elif st_raw == "running":
                b_cls = "badge-warn"
            elif "paused" in st_raw or "parked" in st_raw:
                b_cls = "badge-bad"
            else:
                b_cls = "badge-neutral"
            indent = "18px" if gid != "standalone" else "0"
            wait_list = m.get("waiting_on") or []
            sub_meta = (
                f"<div class='muted' style='margin-top:3px;font-size:12px;padding-left:{indent};'>"
                f"Waiting on {_esc(', '.join(str(w) for w in wait_list))}</div>"
                if wait_list
                else ""
            )
            blocks.append(
                f"<div class='lane-block' onclick=\"window.location='{_esc(item_href(str(m['item'])))}'\">"
                f"<div class='lane-top'>"
                f"<div style='display:flex;align-items:center;gap:6px;flex-wrap:wrap;'>"
                f"<span class='tree-branch'>{_esc(branch_chr)}</span>"
                f"<a class='item-link' href='{_esc(item_href(str(m['item'])))}'>{_esc(m['item'])}</a>"
                f"<span class='lane-chip'>T{m['tier']}</span>"
                f"<span class='badge {b_cls}'>{_esc(st_raw.replace('_', ' '))}</span>"
                f"</div>"
                f"<div class='ms-hours'>"
                f"<span class='lane-chip'><strong>{sc_h:.1f}h</strong> scaled</span>"
                f"<span class='muted'>{fp_h:.1f}h 1st &middot; {el_h:.1f}h elapsed</span>"
                f"</div></div>"
                f"<div style='margin-top:5px;font-size:13.5px;color:#e2e8f0;padding-left:{indent};'>{_esc(m['title'])}</div>"
                f"{sub_meta}</div>"
            )
    return header + f"<div class='card'>{''.join(blocks)}</div>"


def render_sleep_tab(sleep_data: dict[str, Any]) -> str:
    """Read-only Sleep / Consolidation Mode status, Morning Briefing, and cycle history."""
    mode = str(sleep_data.get("sleep_mode") or "off")
    if mode == "sleeping":
        mode_badge = "<span class='badge badge-neutral'>Sleeping (Features Paused)</span>"
    elif mode == "draining":
        mode_badge = "<span class='badge badge-warn'>Draining In-Flight Runs</span>"
    else:
        mode_badge = "<span class='badge badge-ok'>Awake (Normal Feature Mode)</span>"

    reason = str(sleep_data.get("requested_reason") or "").strip()
    reason_line = f"<p class='muted'>Last trigger: <code>{_esc(reason)}</code></p>" if reason else ""
    header_card = (
        "<div class='card'>"
        f"<div class='lane-top'><h2>Sleep / Consolidation Mode</h2>{mode_badge}</div>"
        f"{reason_line}"
        "<p class='muted'>Trigger via <code>factory.cli sleep</code> (or say &ldquo;going to bed&rdquo;) "
        "and resume via <code>factory.cli wake</code> (or &ldquo;morning&rdquo;). "
        f"Max bounded cleanup PRs per sleep cycle: <strong>{int(sleep_data.get('sleep_max_cleanup_items', 2))}</strong> (1-strike rule).</p>"
        "</div>"
    )

    latest = sleep_data.get("latest_cycle")
    if latest and latest.get("briefing_md"):
        briefing_card = (
            "<div class='card'>"
            f"<div class='md-body'>{render_markdown(str(latest['briefing_md']))}</div>"
            "</div>"
        )
    elif latest:
        briefing_card = (
            "<div class='card'><h2>Morning Briefing</h2>"
            f"<p class='muted'>Cycle <code>{_esc(latest.get('cycle_id'))}</code> is currently "
            f"<strong>{_esc(latest.get('status'))}</strong>. Briefing will appear once consolidation completes.</p></div>"
        )
    else:
        briefing_card = (
            "<div class='card'><h2>Morning Briefing</h2>"
            "<p class='muted'>No sleep cycles have run yet.</p></div>"
        )

    cleanup_items = sleep_data.get("cleanup_items") or []
    cleanup_card = ""
    if cleanup_items:
        rows_html = "".join(
            f"<tr class='clickable-row' onclick=\"window.location='{_esc(item_href(str(c['item'])))}'\">"
            f"<td><a class='item-link' href='{_esc(item_href(str(c['item'])))}'>{_esc(c['item'])}</a></td>"
            f"<td>{_esc(c['title'])}</td>"
            f"<td>{_esc(c['status'])} (r{int(c.get('round_count', 0))})</td>"
            f"</tr>"
            for c in cleanup_items[:10]
        )
        cleanup_card = (
            "<div class='card'><h2>Sleep Mode Code Cleanup Items</h2>"
            f"<table><tr><th>Item</th><th>Title</th><th>Status</th></tr>{rows_html}</table></div>"
        )

    cycles = sleep_data.get("recent_cycles") or []
    history_card = ""
    if cycles:
        c_rows = []
        for cyc in cycles:
            st_ts = float(cyc.get("started_at") or 0.0)
            st_lbl = datetime.fromtimestamp(st_ts).strftime("%Y-%m-%d %H:%M") if st_ts else "?"
            g_cnt = len(cyc.get("guidance_changes") or [])
            cl_cnt = len(cyc.get("cleanup_items") or [])
            c_rows.append(
                f"<tr><td><code>{_esc(cyc.get('cycle_id'))}</code></td>"
                f"<td>{_esc(st_lbl)}</td>"
                f"<td>{_esc(cyc.get('status'))}</td>"
                f"<td class='num'>{g_cnt}</td>"
                f"<td class='num'>{cl_cnt}</td></tr>"
            )
        history_card = (
            "<div class='card'><h2>Recent Sleep Cycles</h2>"
            "<table><tr><th>Cycle</th><th>Started</th><th>Status</th>"
            f"<th class='num'>Guidance</th><th class='num'>Cleanup PRs</th></tr>{''.join(c_rows)}</table></div>"
        )

    return header_card + briefing_card + cleanup_card + history_card


def _sanitize_return_to(raw_ret: str) -> str:
    cleaned = raw_ret.strip()
    if not cleaned or "\\" in cleaned or any(ord(c) < 0x20 for c in cleaned):
        return "/"
    parsed_ret = urlparse(cleaned)
    if parsed_ret.scheme or parsed_ret.netloc:
        return "/"
    path = parsed_ret.path
    if path in {"/", "/moving", "/builds", "/telemetry", "/milestone", "/sleep"} or path.startswith(("/item/", "/run/")):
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
    extra_netlocs = {h.lower() for h in config.web_extra_hosts}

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
            return allowed | extra_netlocs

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
            if parsed.path in _PWA_STATIC:
                self._send_bytes(HTTPStatus.OK, *_PWA_STATIC[parsed.path])
                return
            store = FactoryStore(db_path)
            try:
                if parsed.path.startswith("/handoff/"):
                    page = render_handoff(store, unquote(parsed.path[len("/handoff/"):]))
                    self._send_bytes(HTTPStatus.OK if page else HTTPStatus.NOT_FOUND,
                        "text/html; charset=utf-8", (page or "Unknown handoff").encode())
                    return
                if parsed.path == "/push/config":
                    vapid_key = push.load_or_create_vapid_key(db_path.parent)
                    cfg_pay = {"public_key": push.vapid_public_key_b64(vapid_key), "csrf": ensure_csrf_token(store)}
                    self._send_bytes(HTTPStatus.OK, "application/json; charset=utf-8", json.dumps(cfg_pay).encode("utf-8"))
                    return
                if parsed.path == "/api/plan":
                    p_pay = build_plan_view_payload(store, release_filter=qs.get("release", [""])[0], state_filter=qs.get("state", ["open"])[0])
                    body = json.dumps(p_pay, indent=2, sort_keys=True).encode("utf-8")
                    self._send_bytes(HTTPStatus.OK, "application/json; charset=utf-8", body)
                    return
                if parsed.path == "/api/debt":
                    d_pay = build_debt_view_payload(store, status_filter=qs.get("filter", ["open"])[0])
                    body = json.dumps(d_pay, indent=2, sort_keys=True).encode("utf-8")
                    self._send_bytes(HTTPStatus.OK, "application/json; charset=utf-8", body)
                    return
                if parsed.path == "/api/builds":
                    b_payload = build_builds_payload(config, store)
                    body = json.dumps(b_payload, indent=2, sort_keys=True).encode("utf-8")
                    self._send_bytes(HTTPStatus.OK, "application/json; charset=utf-8", body)
                    return
                if parsed.path == "/api/sleep":
                    from .sleep_mode import build_sleep_status_payload

                    s_payload = build_sleep_status_payload(config, store)
                    body = json.dumps(s_payload, indent=2, sort_keys=True).encode("utf-8")
                    self._send_bytes(HTTPStatus.OK, "application/json; charset=utf-8", body)
                    return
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
                period_id = None
                if parsed.path in {"/telemetry", "/api/status"} and "period" in qs:
                    try:
                        period_id = int(qs["period"][0])
                        store.learning_period(period_id)
                    except ValueError:
                        self._send_bytes(HTTPStatus.BAD_REQUEST, "text/plain; charset=utf-8", b"Unknown learning period")
                        return
                payload = build_status_payload(config, store, learning_period_id=period_id)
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
                if parsed.path in {"/", "/moving"}:
                    html_bytes = _layout("Factory status", "moving", payload, render_moving_tab(payload), flash)
                    self._send_bytes(HTTPStatus.OK, "text/html; charset=utf-8", html_bytes)
                    return
                if parsed.path == push.FEED_PATH:
                    html_bytes = _layout("Feed", "feed", payload, render_feed_tab(store), flash)
                    self._send_bytes(HTTPStatus.OK, "text/html; charset=utf-8", html_bytes)
                    return
                if parsed.path == "/specs":
                    html_bytes = _layout("Specs", "specs", payload, render_specs_tab(payload), flash)
                    self._send_bytes(HTTPStatus.OK, "text/html; charset=utf-8", html_bytes)
                    return
                if parsed.path == "/plan":
                    p_pay = build_plan_view_payload(store, release_filter=qs.get("release", [""])[0], state_filter=qs.get("state", ["open"])[0])
                    html_bytes = _layout("Plan", "plan", payload, render_plan_tab(p_pay, payload.get("latest_backup")), flash)
                    self._send_bytes(HTTPStatus.OK, "text/html; charset=utf-8", html_bytes)
                    return
                if parsed.path == "/debt":
                    d_pay = build_debt_view_payload(store, status_filter=qs.get("filter", ["open"])[0])
                    html_bytes = _layout("Debt", "debt", payload, render_debt_tab(d_pay), flash)
                    self._send_bytes(HTTPStatus.OK, "text/html; charset=utf-8", html_bytes)
                    return
                if parsed.path == "/decisions":
                    html_bytes = _layout("Proxy Decisions", "decisions", payload, render_decisions_tab(payload), flash)
                    self._send_bytes(HTTPStatus.OK, "text/html; charset=utf-8", html_bytes)
                    return
                if parsed.path == "/builds":
                    b_payload = build_builds_payload(config, store)
                    html_bytes = _layout("Builds", "builds", payload, render_builds_tab(b_payload), flash)
                    self._send_bytes(HTTPStatus.OK, "text/html; charset=utf-8", html_bytes)
                    return
                if parsed.path == "/telemetry":
                    html_bytes = _layout("Model learning", "telemetry", payload, render_telemetry_tab(payload), flash)
                    self._send_bytes(HTTPStatus.OK, "text/html; charset=utf-8", html_bytes)
                    return
                if parsed.path == "/milestone":
                    html_bytes = _layout("Milestone", "milestone", payload, render_milestone_tab(payload), flash)
                    self._send_bytes(HTTPStatus.OK, "text/html; charset=utf-8", html_bytes)
                    return
                if parsed.path == "/sleep":
                    html_bytes = _layout("Sleep Mode", "sleep", payload, render_sleep_tab(payload.get("sleep_status") or {}), flash)
                    self._send_bytes(HTTPStatus.OK, "text/html; charset=utf-8", html_bytes)
                    return
                self._send_bytes(HTTPStatus.NOT_FOUND, "text/plain; charset=utf-8", b"not found")
            finally:
                store.close()

        def _refuse(self, status: int, reason: str) -> None:
            self.close_connection = True  # the request body may be unread
            self._send_bytes(status, "text/plain; charset=utf-8", reason.encode("utf-8"))

        def do_POST(self) -> None:  # noqa: N802
            if not self._check_request_host_and_origin(is_post=True):
                return
            path = urlparse(self.path).path
            if path not in {"/push/subscribe", "/push/unsubscribe"}:
                self._send_bytes(
                    HTTPStatus.METHOD_NOT_ALLOWED,
                    "text/plain; charset=utf-8",
                    b"factory web UI is read-only; steer via agy / factory.cli",
                )
                return
            # The single write exception: this device's own Web Push subscription for landing notifications.
            if (self.headers.get("Content-Type") or "").split(";")[0].strip().lower() != "application/json":
                self._refuse(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "expected application/json")
                return
            raw_len = (self.headers.get("Content-Length") or "").strip()
            if not raw_len.isdigit():
                self._refuse(HTTPStatus.LENGTH_REQUIRED, "Content-Length required")
                return
            if int(raw_len) > push.MAX_SUBSCRIPTION_BODY_BYTES:
                self._refuse(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "subscription too large")
                return
            store = FactoryStore(db_path)
            try:
                sent_csrf = self.headers.get("X-Factory-CSRF") or ""
                if not hmac.compare_digest(sent_csrf.encode("utf-8"), ensure_csrf_token(store).encode("utf-8")):
                    self._refuse(HTTPStatus.FORBIDDEN, "bad csrf token")
                    return
                try:
                    data = json.loads(self.rfile.read(int(raw_len)).decode("utf-8"))
                    if path == "/push/unsubscribe":
                        if not isinstance(data, dict):
                            raise ValueError("expected a JSON object")
                        store.delete_push_subscription(push.validate_endpoint(data.get("endpoint")))
                    else:
                        endpoint, p256dh, auth = push.validate_subscription(data)
                        if not store.upsert_push_subscription(
                            endpoint=endpoint, p256dh=p256dh, auth=auth, max_subscriptions=push.MAX_SUBSCRIPTIONS
                        ):
                            self._refuse(HTTPStatus.CONFLICT, "too many subscriptions")
                            return
                except ValueError as exc:  # includes JSON and UTF-8 decode errors
                    self._refuse(HTTPStatus.BAD_REQUEST, str(exc))
                    return
                self._send_bytes(HTTPStatus.OK, "application/json; charset=utf-8", b'{"ok": true}')
            finally:
                store.close()

    return ThreadingHTTPServer((bind_host, bind_port), FactoryHandler)
