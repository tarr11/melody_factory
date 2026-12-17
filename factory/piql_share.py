"""Opt-in automatic sharing of anonymized Factory run telemetry to a Piql MCP endpoint.

Zero private paths, URLs, project names, or secrets are hardcoded in-tree.
Enabled only when `[piql]` with `enabled = true` and `mcp_url` is configured in
external `FactoryConfig`. All task titles, descriptions, and reviews are
generated strictly from abstract structured metadata (never raw specs, item IDs,
file paths, or diff text).
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import time
from typing import Any
from urllib import error as urllib_error
from urllib import parse as urllib_parse
from urllib import request as urllib_request

from .config import FactoryConfig, PiqlConfig
from .state import FactoryStore, WorkItemRow
from .usage import unwrap_cli_output_and_usage

_POOL_HARNESS_HOST: dict[str, tuple[str, str]] = {
    "claude": ("claude-code", "anthropic"),
    "codex": ("codex", "openai"),
    "agy": ("antigravity-cli", "google"),
    "pi": ("pi", "google"),
}

_CLASS_METADATA: dict[str, tuple[str, str, tuple[str, ...]]] = {
    "compiler_k3_core": (
        "Compiler & runtime core subsystem change",
        "Implement and verify a core compiler, type-checker, or codegen subsystem change with automated regression tests.",
        ("coding", "compiler", "testing"),
    ),
    "cross_crate_plumbing": (
        "Cross-module systems plumbing update",
        "Wire and verify a multi-module systems interface change with automated tests.",
        ("coding", "backend", "refactor"),
    ),
    "single_module_rust": (
        "Single-module systems implementation",
        "Implement and test a scoped change in a single systems module.",
        ("coding", "backend", "testing"),
    ),
    "mechanical_sync": (
        "Mechanical refactor and synchronization",
        "Apply a bounded mechanical synchronization edit and verify existing tests stay green.",
        ("coding", "refactor", "testing"),
    ),
    "score_workflow": (
        "Declarative workflow application logic",
        "Author and verify declarative application workflow logic with automated tests.",
        ("coding", "backend", "testing"),
    ),
    "score_ui": (
        "Server-rendered UI view implementation",
        "Implement and verify server-rendered UI components and interaction handlers.",
        ("coding", "frontend", "testing"),
    ),
    "architectural_design": (
        "Technical architecture design document",
        "Draft a concise technical architecture specification covering interfaces, invariants, and verification.",
        ("writing", "architecture", "design"),
    ),
    "scoped_spec_draft": (
        "Scoped engineering specification draft",
        "Draft a bounded engineering acceptance specification for an implementation task.",
        ("writing", "design"),
    ),
}

_LANG_TO_STACK: dict[str, str] = {
    "rust": "Rust",
    "python": "Python",
    "shell": "Bash",
    "js": "JavaScript",
    "ts": "TypeScript",
    "typescript": "TypeScript",
    "javascript": "JavaScript",
    "sql": "SQL",
    "html": "HTML",
    "css": "CSS",
    "go": "Go",
}

_SHAREABLE_TERMINAL_STATUSES: frozenset[str] = frozenset({"succeeded", "failed"})
_VALID_EFFORTS: frozenset[str] = frozenset(
    {"none", "minimal", "low", "medium", "high", "xhigh", "max", "default"}
)
_VERSION_RE = re.compile(r"\b(\d+\.\d+\.\d+(?:[-+][A-Za-z0-9._-]+)?)\b")
_HARNESS_VERSION_CACHE: dict[str, str] = {}


@dataclass(frozen=True)
class PiqlShareResult:
    run_id: str
    shared: bool
    result_id: str | None = None
    page_url: str | None = None
    error: str | None = None


def compute_project_id(repo_root: Path, configured_id: str = "") -> str:
    cleaned = (configured_id or "").strip()
    if cleaned:
        return cleaned
    return hashlib.sha256(str(repo_root).encode("utf-8")).hexdigest()[:8]


def _detect_harness_version(pool: str, config: FactoryConfig, piql_cfg: PiqlConfig) -> str:
    if pool in piql_cfg.harness_versions and piql_cfg.harness_versions[pool].strip():
        return piql_cfg.harness_versions[pool].strip()[:40]
    if pool in _HARNESS_VERSION_CACHE:
        return _HARNESS_VERSION_CACHE[pool]

    # Discover CLI binary from worker_commands if configured
    cli_bin: list[str] = []
    cmd = config.worker_commands.get(pool) or ()
    for idx, tok in enumerate(cmd):
        base = Path(tok).name
        if base in {"claude", "codex", "agy", "pi"}:
            if base == "pi" and idx > 0 and Path(cmd[idx - 1]).name == "node":
                cli_bin = [cmd[idx - 1], tok]
            else:
                cli_bin = [tok]
            break
    if not cli_bin:
        cli_bin = [pool]

    version = "unknown"
    try:
        proc = subprocess.run(
            [*cli_bin, "--version"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        raw = (proc.stdout or proc.stderr or "").strip()
        m = _VERSION_RE.search(raw)
        if m:
            version = m.group(1)[:40]
        elif raw:
            version = raw.splitlines()[0].strip()[:40]
    except (OSError, subprocess.SubprocessError):
        version = "unknown"

    _HARNESS_VERSION_CACHE[pool] = version
    return version


def resolve_piql_model_id(pool: str, model: str, piql_cfg: PiqlConfig) -> str:
    for key in (f"{pool}:{model}", model):
        if key in piql_cfg.model_ids and piql_cfg.model_ids[key].strip():
            return piql_cfg.model_ids[key].strip()
    _harness, host = _POOL_HARNESS_HOST.get(pool, ("custom", pool or "unknown"))
    if "/" in model:
        return model
    return f"{host}/{model}"


def build_piql_share_payload(
    *,
    run: dict[str, Any],
    item: WorkItemRow | None,
    latest_review: dict[str, Any] | None,
    config: FactoryConfig,
    piql_cfg: PiqlConfig,
    replaces: str | None = None,
) -> dict[str, Any] | None:
    """Build an anonymized `piql` `share` payload from one terminal run, or `None` if ineligible."""
    status = str(run.get("status") or "").strip().lower()
    if status not in _SHAREABLE_TERMINAL_STATUSES:
        return None

    in_tok = int(run.get("input_tokens") or 0)
    cached_tok = int(run.get("cached_tokens") or 0)
    cache_write_tok = int(run.get("cache_write_tokens") or 0)
    out_tok = int(run.get("output_tokens") or 0)
    cost_usd = round(max(0.0, float(run.get("est_cost_usd") or 0.0)), 6)

    pool = str(run.get("pool") or "").strip().lower()
    model = str(run.get("model") or "").strip()
    if not pool or not model:
        return None

    # Prefer full-session usage directly from the run log when present on disk
    # (captures full `modelUsage` across compactions and separates `cache_write_tokens`).
    run_id = str(run.get("run_id") or "").strip()
    if run_id:
        run_dir = config.effective_runs_dir / run_id
        w_res = run_dir / "worker_result.txt"
        w_log = run_dir / "worker.log"
        raw_log = ""
        try:
            if w_res.is_file() and w_res.stat().st_size > 0:
                raw_log = w_res.read_text(encoding="utf-8", errors="replace")
            elif w_log.is_file() and w_log.stat().st_size > 0:
                raw_log = w_log.read_text(encoding="utf-8", errors="replace")
        except OSError:
            raw_log = ""
        if raw_log.strip():
            _u_txt, parsed_u = unwrap_cli_output_and_usage(
                raw_log,
                log_text=raw_log[-16_000:],
                pool=pool,
                model=model,
                cards=config.model_cards,
                codex_session_dir=config.pools["codex"].session_dir if "codex" in config.pools else None,
                started_at=float(run.get("started_at") or 0.0) or None,
            )
            if parsed_u.total_tokens > 0:
                in_tok = parsed_u.uncached_input_tokens
                cached_tok = parsed_u.cached_tokens
                cache_write_tok = parsed_u.cache_write_tokens
                out_tok = parsed_u.output_tokens
                if parsed_u.est_cost_usd > 0.0:
                    cost_usd = round(parsed_u.est_cost_usd, 6)

    if in_tok + cache_write_tok + out_tok <= 0:
        return None

    started_at = float(run.get("started_at") or 0.0)
    ended_at = float(run.get("ended_at") or 0.0)
    wall_ms = int(round(max(0.0, ended_at - started_at) * 1000.0))
    if wall_ms <= 0:
        return None
    effort = str(run.get("effort") or "default").strip().lower()
    if effort not in _VALID_EFFORTS:
        effort = "default"

    harness, host = _POOL_HARNESS_HOST.get(pool, ("custom", pool))
    # Prefer a configured version-specific mapping. Old runs retain their
    # existing alias mapping, even after a runner upgrades that alias.
    version = str(run.get("cli_model") or "")
    if version and f"{pool}:{version}" in piql_cfg.model_ids:
        model_id = resolve_piql_model_id(pool, version, piql_cfg)
    else:
        model_id = resolve_piql_model_id(pool, model, piql_cfg)
    harness_ver = _detect_harness_version(pool, config, piql_cfg)

    task_class = str(run.get("task_class") or (item.task_class if item else "") or "single_module_rust").strip()
    title, desc, tags = _CLASS_METADATA.get(
        task_class,
        (
            "Automated software engineering task",
            "Implement and verify a scoped software engineering change with automated tests.",
            ("coding", "testing"),
        ),
    )

    stack: list[str] = []
    if item and item.allowed_languages:
        for lang in item.allowed_languages:
            mapped = _LANG_TO_STACK.get(lang.strip().lower())
            if mapped and mapped not in stack:
                stack.append(mapped)
    elif task_class in {"compiler_k3_core", "cross_crate_plumbing", "single_module_rust"}:
        stack = ["Rust"]

    failure_class = str(run.get("failure_class") or "").strip()
    rev_verdict = str((latest_review or {}).get("verdict") or "").strip().lower()
    rev_reason = str((latest_review or {}).get("rejection_reason") or "").strip().lower()

    if status == "succeeded":
        success_rate = 1.0
        signal = "tests"
        review_text = (
            "Completed the scoped implementation, passed automated test verification, "
            "and cleared independent cold code review."
        )
    else:
        success_rate = 0.0
        if rev_verdict == "reject":
            signal = "llm_judge"
            reason_label = rev_reason.replace("_", " ") if rev_reason and rev_reason != "none" else "review defect"
            review_text = (
                f"Produced a candidate change that was rejected in independent cold code review "
                f"for {reason_label}."
            )
        elif failure_class:
            signal = "tests"
            clean_fc = re.sub(r"[^a-zA-Z0-9_ -]+", " ", failure_class).strip().replace("_", " ")[:80]
            review_text = (
                f"Run did not complete cleanly and failed automated verification ({clean_fc})."
            )
        else:
            signal = "tests"
            review_text = "Run did not pass automated verification and required a follow-up retry."

    task_obj: dict[str, Any] = {
        "title": title,
        "description": desc,
        "tags": list(tags[:5]),
        "output_type": "prose" if task_class in {"architectural_design", "scoped_spec_draft"} else "code",
    }
    if stack:
        task_obj["stack"] = stack[:6]

    outcome_obj: dict[str, Any] = {
        "kind": "field",
        "signal": signal,
        "n_runs": 1,
        "success_rate": success_rate,
        "tokens_in": in_tok,
        "tokens_out": out_tok,
        "cost_usd_per_task": cost_usd,
        "latency_ms_p50": wall_ms,
    }
    if cached_tok > 0:
        outcome_obj["cache_read_tokens"] = cached_tok
    if cache_write_tok > 0:
        outcome_obj["cache_write_tokens"] = cache_write_tok

    payload: dict[str, Any] = {
        "project_id": compute_project_id(config.repo_root, piql_cfg.project_id),
        "task": task_obj,
        "config": {
            "model": model_id,
            "harness": harness,
            "harness_version": harness_ver,
            "host": host,
            "reasoning_effort": effort,
        },
        "outcome": outcome_obj,
        "review": review_text,
    }
    if replaces and replaces.strip():
        payload["replaces"] = replaces.strip()
    return payload


def _load_or_refresh_oauth_token(credentials_path: Path, mcp_url: str, *, now: float | None = None) -> str:
    """Read OAuth access token for `mcp_url` from credentials JSON, refreshing if near expiry."""
    raw = json.loads(credentials_path.read_text(encoding="utf-8"))
    oauth_map = raw.get("mcpOAuth") if isinstance(raw, dict) else None
    if not isinstance(oauth_map, dict):
        raise RuntimeError(f"no mcpOAuth section in {credentials_path}")

    target_key: str | None = None
    entry: dict[str, Any] | None = None
    norm_url = mcp_url.rstrip("/")
    for k, v in oauth_map.items():
        if isinstance(v, dict) and str(v.get("serverUrl") or "").rstrip("/") == norm_url:
            target_key = k
            entry = v
            break
    if entry is None or target_key is None:
        raise RuntimeError(f"no OAuth credential found for {mcp_url}")

    ts_ms = int((time.time() if now is None else now) * 1000)
    expires_at = int(entry.get("expiresAt") or 0)
    access_token = str(entry.get("accessToken") or "").strip()
    refresh_token = str(entry.get("refreshToken") or "").strip()

    if access_token and (expires_at == 0 or expires_at > ts_ms + 60_000):
        return access_token

    if not refresh_token:
        if access_token:
            return access_token
        raise RuntimeError(f"OAuth token for {mcp_url} expired and has no refreshToken")

    disc = entry.get("discoveryState") if isinstance(entry.get("discoveryState"), dict) else {}
    meta = disc.get("oauthMetadata") if isinstance(disc.get("oauthMetadata"), dict) else {}
    token_endpoint = str(meta.get("token_endpoint") or "").strip()
    client_id = str(entry.get("clientId") or "").strip()
    if not token_endpoint or not client_id:
        raise RuntimeError(f"cannot refresh OAuth token for {mcp_url}: missing token_endpoint or clientId")

    form = urllib_parse.urlencode(
        {
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": client_id,
        }
    ).encode("utf-8")
    req = urllib_request.Request(
        token_endpoint,
        data=form,
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
            "User-Agent": "melody-factory/1.0",
        },
        method="POST",
    )
    with urllib_request.urlopen(req, timeout=15) as resp:
        refreshed = json.loads(resp.read().decode("utf-8"))

    new_access = str(refreshed.get("access_token") or "").strip()
    if not new_access:
        raise RuntimeError("OAuth refresh response missing access_token")
    entry["accessToken"] = new_access
    if refreshed.get("refresh_token"):
        entry["refreshToken"] = str(refreshed["refresh_token"])
    if refreshed.get("expires_in"):
        entry["expiresAt"] = ts_ms + int(float(refreshed["expires_in"]) * 1000)
    raw["mcpOAuth"][target_key] = entry
    tmp_path = credentials_path.with_suffix(credentials_path.suffix + f".tmp.{os.getpid()}")
    tmp_path.write_text(json.dumps(raw), encoding="utf-8")
    os.replace(tmp_path, credentials_path)
    return new_access


def _parse_mcp_response_body(body: str) -> dict[str, Any]:
    text = body.strip()
    if text.startswith("{"):
        return json.loads(text)
    # Handle text/event-stream (SSE) responses (`data: {...}`)
    last_obj: dict[str, Any] | None = None
    for line in text.splitlines():
        if line.startswith("data:"):
            chunk = line[5:].strip()
            if chunk.startswith("{"):
                try:
                    parsed = json.loads(chunk)
                    if isinstance(parsed, dict):
                        last_obj = parsed
                except json.JSONDecodeError:
                    continue
    if last_obj is not None:
        return last_obj
    raise RuntimeError(f"unexpected MCP response body: {text[:240]!r}")


def _post_mcp_jsonrpc(
    mcp_url: str,
    access_token: str,
    payload: dict[str, Any],
    *,
    session_id: str | None = None,
    timeout_sec: int = 15,
) -> tuple[dict[str, Any] | None, str | None]:
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "User-Agent": "melody-factory/1.0",
    }
    if session_id:
        headers["Mcp-Session-Id"] = session_id
    req = urllib_request.Request(
        mcp_url,
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    with urllib_request.urlopen(req, timeout=timeout_sec) as resp:
        new_sid = resp.headers.get("Mcp-Session-Id") or session_id
        raw = resp.read().decode("utf-8", errors="replace").strip()
        if not raw:
            return None, new_sid
        return _parse_mcp_response_body(raw), new_sid


def call_piql_share_mcp(
    *,
    mcp_url: str,
    access_token: str,
    arguments: dict[str, Any],
    timeout_sec: int = 15,
) -> dict[str, Any]:
    """Invoke the `share` tool on a Streamable HTTP MCP server."""
    init_resp, sid = _post_mcp_jsonrpc(
        mcp_url,
        access_token,
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "melody-factory", "version": "1.0.0"},
            },
        },
        timeout_sec=timeout_sec,
    )
    if isinstance(init_resp, dict) and init_resp.get("error"):
        raise RuntimeError(f"MCP initialize error: {init_resp['error']}")

    try:
        _post_mcp_jsonrpc(
            mcp_url,
            access_token,
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            session_id=sid,
            timeout_sec=timeout_sec,
        )
    except urllib_error.HTTPError:
        pass

    call_resp, _sid2 = _post_mcp_jsonrpc(
        mcp_url,
        access_token,
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "share", "arguments": arguments},
        },
        session_id=sid,
        timeout_sec=timeout_sec,
    )
    if not isinstance(call_resp, dict):
        raise RuntimeError("empty MCP tools/call response")
    if call_resp.get("error"):
        raise RuntimeError(f"MCP share error: {call_resp['error']}")
    result = call_resp.get("result") or {}
    if isinstance(result, dict) and result.get("isError"):
        raise RuntimeError(f"piql share rejected: {result}")

    # Extract JSON payload from MCP content[0].text when present
    if isinstance(result, dict):
        content = result.get("content")
        if isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and isinstance(block.get("text"), str):
                    try:
                        parsed = json.loads(block["text"])
                        if isinstance(parsed, dict):
                            return parsed
                    except json.JSONDecodeError:
                        return {"raw_text": block["text"]}
        if isinstance(result.get("structuredContent"), dict):
            return result["structuredContent"]
    return result if isinstance(result, dict) else {"raw": result}


def share_pending_runs_to_piql(
    config: FactoryConfig,
    store: FactoryStore,
    *,
    max_per_tick: int = 3,
    min_ended_at: float | None = None,
    transport_fn: Any | None = None,
    now: float | None = None,
) -> list[PiqlShareResult]:
    """Share up to `max_per_tick` unshared terminal runs to Piql; fail-open on network errors."""
    piql_cfg = config.piql
    if piql_cfg is None or not piql_cfg.enabled or not piql_cfg.mcp_url:
        return []

    ts = time.time() if now is None else now
    candidates = store.list_unshared_terminal_runs(limit=max(1, int(max_per_tick)), min_ended_at=min_ended_at)
    if not candidates:
        return []

    token: str | None = None
    if transport_fn is None:
        if piql_cfg.credentials_path is None or not piql_cfg.credentials_path.is_file():
            return [
                PiqlShareResult(
                    run_id=str(candidates[0]["run_id"]),
                    shared=False,
                    error="piql credentials_path missing",
                )
            ]
        try:
            token = _load_or_refresh_oauth_token(piql_cfg.credentials_path, piql_cfg.mcp_url, now=ts)
        except Exception as exc:
            return [PiqlShareResult(run_id=str(candidates[0]["run_id"]), shared=False, error=str(exc))]

    results: list[PiqlShareResult] = []
    for run in candidates:
        run_id = str(run["run_id"])
        item_row = store.get_item(str(run.get("item") or ""))
        reviews = store.list_reviews(item=str(run.get("item") or ""), limit=5)
        latest_rev = next((r for r in reviews if str(r.get("run_id") or "") == run_id), None)
        payload = build_piql_share_payload(
            run=run,
            item=item_row,
            latest_review=latest_rev,
            config=config,
            piql_cfg=piql_cfg,
        )
        if payload is None:
            store.record_piql_share(run_id, status="skipped", error="ineligible_run", now=ts)
            continue
        try:
            if transport_fn is not None:
                resp = transport_fn(payload)
            else:
                assert token is not None
                resp = call_piql_share_mcp(
                    mcp_url=piql_cfg.mcp_url,
                    access_token=token,
                    arguments=payload,
                )
            res_id = str(resp.get("result_id") or resp.get("id") or "").strip() or None
            page_url = str(resp.get("url") or resp.get("page_url") or resp.get("task_url") or "").strip() or None
            store.record_piql_share(run_id, status="shared", result_id=res_id, page_url=page_url, now=ts)
            results.append(PiqlShareResult(run_id=run_id, shared=True, result_id=res_id, page_url=page_url))
        except Exception as exc:
            err_msg = str(exc)[:300]
            # Do not permanently skip transient network failures; record error only for observability if desired
            results.append(PiqlShareResult(run_id=run_id, shared=False, error=err_msg))
            break
    return results
