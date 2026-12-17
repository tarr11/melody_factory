"""Sleep / Consolidation Mode for the autonomous Software Factory.

When triggered manually (e.g. "going to bed" / `factory.cli sleep`), the Factory:
  1. Drains any in-flight feature runs cleanly (no mid-run kills, no new feature dispatches).
  2. Runs one bounded 5-phase consolidation pass:
     - Phase 1: Memory & `factory_guidance` consolidation (dedupe, prune, optional LLM synthesis)
     - Phase 2: Prompt bloat/contradiction audit & 7-day arm win-rate / 429 routing check
     - Phase 3: Queue & spec pre-check (missing approvals, broken deps, oversized monolith risk)
     - Phase 4: Bounded code cleanup (at most `sleep_max_cleanup_items`, max 2, 1-strike rule)
     - Phase 5: Workspace & log hygiene + disk headroom + Morning Briefing
  3. Rests cleanly in `sleeping` (suppressing false idle alerts) until `factory.cli wake`.
"""

from __future__ import annotations

from datetime import datetime
import json
from pathlib import Path
import shutil
import subprocess
import time
from typing import Any, Callable
import uuid

from .config import FactoryConfig
from .development_plans import obj as extract_json_obj
from .prompts import list_prompt_files, render_prompt
from .quota import load_persisted_quotas
from .retrospective import (
    VALID_GUIDANCE_ROLES,
    _FORBIDDEN_GUIDANCE_RE,
    _PATTERN_KEY_RE,
    list_active_guidance,
    list_retrospectives,
)
from .spec import extract_referenced_owners, validate_acceptance_spec
from .state import FactoryStore

SLEEP_GROUP_ID = "sleep-cleanup"
SLEEP_GROUP_TITLE = "Sleep Mode Code Cleanup"
SLEEP_CYCLE_STALE_SEC = 3 * 3600.0
MAX_SLEEP_CLEANUP_ITEMS = 2
PROMPT_BLOAT_BYTES = 12_000
SPEC_MONOLITH_CHARS = 3_500
SPEC_MONOLITH_OWNERS = 4
STALE_LOG_AGE_DAYS = 14

SLEEP_SCHEMA = """
CREATE TABLE IF NOT EXISTS sleep_cycles (
    cycle_id TEXT PRIMARY KEY,
    status TEXT NOT NULL,
    triggered_by TEXT NOT NULL DEFAULT 'manual',
    reason TEXT NOT NULL DEFAULT '',
    phases_json TEXT NOT NULL DEFAULT '{}',
    briefing_md TEXT NOT NULL DEFAULT '',
    cleanup_items_json TEXT NOT NULL DEFAULT '[]',
    guidance_changes_json TEXT NOT NULL DEFAULT '[]',
    pre_splits_json TEXT NOT NULL DEFAULT '[]',
    started_at REAL NOT NULL,
    finished_at REAL
);
CREATE INDEX IF NOT EXISTS sleep_cycles_started_idx ON sleep_cycles(started_at DESC);
"""


def get_sleep_mode(store: FactoryStore) -> str:
    mode = (store.get_flag("sleep_mode", "off") or "off").strip().lower()
    return mode if mode in {"off", "draining", "sleeping"} else "off"


def is_sleep_active(store: FactoryStore) -> bool:
    return get_sleep_mode(store) in {"draining", "sleeping"}


def list_sleep_cycles(store: FactoryStore, *, limit: int = 10) -> list[dict[str, Any]]:
    rows = store._conn.execute(
        "SELECT * FROM sleep_cycles ORDER BY started_at DESC LIMIT ?",
        (max(1, int(limit)),),
    ).fetchall()
    out: list[dict[str, Any]] = []
    for r in rows:
        d = dict(r)
        for col in ("phases_json", "cleanup_items_json", "guidance_changes_json", "pre_splits_json"):
            raw = d.get(col) or ("{}" if col == "phases_json" else "[]")
            try:
                d[col[:-5]] = json.loads(raw)
            except json.JSONDecodeError:
                d[col[:-5]] = {} if col == "phases_json" else []
        out.append(d)
    return out


def get_latest_sleep_cycle(store: FactoryStore) -> dict[str, Any] | None:
    cycles = list_sleep_cycles(store, limit=1)
    return cycles[0] if cycles else None


def request_sleep(
    store: FactoryStore,
    *,
    reason: str = "manual:going_to_bed",
    triggered_by: str = "manual",
    now: float | None = None,
) -> dict[str, Any]:
    """Enter Sleep Mode (draining if runs are active, otherwise sleeping immediately)."""
    ts = time.time() if now is None else now
    cur_mode = get_sleep_mode(store)
    active_runs = store.list_active_runs()
    if cur_mode in {"draining", "sleeping"}:
        active_id = store.get_flag("sleep_cycle_active_id", "") or ""
        return {
            "already_sleeping": True,
            "sleep_mode": cur_mode,
            "cycle_id": active_id or (get_latest_sleep_cycle(store) or {}).get("cycle_id"),
            "active_runs": len(active_runs),
        }

    next_mode = "draining" if active_runs else "sleeping"
    cycle_status = "draining" if active_runs else "pending"
    cycle_id = f"sleep-{datetime.fromtimestamp(ts).strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
    with store._conn:
        store._conn.execute(
            """INSERT INTO sleep_cycles(
                   cycle_id, status, triggered_by, reason, phases_json, briefing_md,
                   cleanup_items_json, guidance_changes_json, pre_splits_json, started_at, finished_at
               ) VALUES(?, ?, ?, ?, '{}', '', '[]', '[]', '[]', ?, NULL)""",
            (cycle_id, cycle_status, triggered_by, reason, ts),
        )
    store.set_flag("sleep_mode", next_mode, now=ts)
    store.set_flag("sleep_requested_at", str(ts), now=ts)
    store.set_flag("sleep_requested_reason", reason, now=ts)
    store.set_flag("sleep_cycle_active_id", cycle_id, now=ts)
    store.set_flag("sleep_cycle_started_at", "0", now=ts)
    return {
        "already_sleeping": False,
        "sleep_mode": next_mode,
        "cycle_id": cycle_id,
        "active_runs": len(active_runs),
    }


def wake_factory(
    store: FactoryStore,
    *,
    reason: str = "manual:morning",
    now: float | None = None,
) -> dict[str, Any]:
    """Wake the Factory back into normal feature dispatch mode."""
    ts = time.time() if now is None else now
    prev_mode = get_sleep_mode(store)
    active_id = store.get_flag("sleep_cycle_active_id", "") or ""
    if active_id:
        with store._conn:
            store._conn.execute(
                "UPDATE sleep_cycles SET status='aborted', finished_at=? "
                "WHERE cycle_id=? AND status IN ('draining', 'pending')",
                (ts, active_id),
            )
    store.set_flag("sleep_mode", "off", now=ts)
    store.set_flag("sleep_cycle_active_id", "", now=ts)
    store.set_flag("sleep_cycle_started_at", "0", now=ts)
    store.set_flag("sleep_last_wake_at", str(ts), now=ts)
    store.set_flag("sleep_last_wake_reason", reason, now=ts)

    latest = get_latest_sleep_cycle(store)
    queued_features = [
        it.item
        for it in store.list_items()
        if it.status == "queued" and it.group_id != SLEEP_GROUP_ID
    ]
    return {
        "previous_mode": prev_mode,
        "sleep_mode": "off",
        "reason": reason,
        "latest_cycle_id": latest["cycle_id"] if latest else None,
        "latest_briefing_md": latest["briefing_md"] if latest else "",
        "next_queued_features": queued_features[:5],
    }


def should_spawn_sleep_cycle(store: FactoryStore, *, now: float | None = None) -> tuple[bool, str]:
    """Return `(True, cycle_id)` when draining finished and a pending sleep cycle is ready to run."""
    ts = time.time() if now is None else now
    mode = get_sleep_mode(store)
    if mode not in {"draining", "sleeping"}:
        return (False, "")
    if store.list_active_runs():
        return (False, "")

    if mode == "draining":
        store.set_flag("sleep_mode", "sleeping", now=ts)
        active_id = store.get_flag("sleep_cycle_active_id", "") or ""
        if active_id:
            with store._conn:
                store._conn.execute(
                    "UPDATE sleep_cycles SET status='pending' WHERE cycle_id=? AND status='draining'",
                    (active_id,),
                )

    started_raw = store.get_flag("sleep_cycle_started_at", "0") or "0"
    try:
        started_at = float(started_raw)
    except ValueError:
        started_at = 0.0
    if started_at > 0 and (ts - started_at) < SLEEP_CYCLE_STALE_SEC:
        return (False, "")

    active_id = store.get_flag("sleep_cycle_active_id", "") or ""
    if not active_id:
        return (False, "")
    row = store._conn.execute(
        "SELECT cycle_id, status FROM sleep_cycles WHERE cycle_id=?",
        (active_id,),
    ).fetchone()
    if row is None or str(row["status"]) != "pending":
        return (False, "")
    return (True, str(row["cycle_id"]))


# --- Phase 1: Memory & Guidance Consolidation ---


def _inventory_shared_memory(shared_memory_dir: Path | None) -> list[dict[str, Any]]:
    if shared_memory_dir is None or not shared_memory_dir.is_dir():
        return []
    entries: list[dict[str, Any]] = []
    for p in sorted(shared_memory_dir.glob("*.md")):
        try:
            st = p.stat()
            first_line = ""
            for ln in p.read_text(encoding="utf-8", errors="replace").splitlines():
                if ln.strip():
                    first_line = ln.strip()[:120]
                    break
            entries.append({"file": p.name, "bytes": st.st_size, "first_line": first_line})
        except OSError:
            continue
    return entries


def _default_consolidator_call(
    config: FactoryConfig,
    store: FactoryStore,
    prompt_text: str,
    *,
    cycle_id: str = "sleep-cycle",
) -> dict[str, Any] | None:
    """Invoke a configured reviewer pool for Phase 1 synthesis; returns None if unavailable."""
    if not config.reviewer_commands:
        return None
    from .dispatcher import Dispatcher
    from .quota import collect_live_quotas
    from .reviewer import _invoke_one_cli_reviewer, select_cross_vendor_reviewer
    from .usage import unwrap_cli_output_and_usage

    dispatcher = Dispatcher(config, store)
    live_quotas = collect_live_quotas(config, store)
    selected = select_cross_vendor_reviewer(
        config,
        None,
        router=dispatcher.router,
        quotas=live_quotas,
        review_stage="diagnosis",
    )
    if selected is None:
        return None
    run_dir = config.effective_runs_dir / cycle_id
    run_dir.mkdir(parents=True, exist_ok=True)
    prompt_path = run_dir / "sleep-consolidator-prompt.md"
    prompt_path.write_text(prompt_text, encoding="utf-8")
    work_dir = config.repo_root if config.repo_root.is_dir() else Path.cwd()
    try:
        pool, model, _effort, raw = _invoke_one_cli_reviewer(
            review_stage="diagnosis",
            selected=selected,
            run_dir=run_dir,
            prompt_path=prompt_path,
            worktree_path=work_dir,
            git_common=str(config.repo_root / ".git"),
            run_id=cycle_id,
            item_id="_sleep",
            suffix="_sleep_consolidator",
            config=config,
            store=store,
            router=dispatcher.router,
            quotas=live_quotas,
            worker_pool=None,
            require_success=False,
        )
        unwrapped, _usage = unwrap_cli_output_and_usage(
            raw, pool=pool, model=model, cards=config.model_cards
        )
        parsed = extract_json_obj(unwrapped)
        return parsed if isinstance(parsed, dict) else None
    except Exception:
        return None


def _phase_consolidate_guidance_and_memory(
    config: FactoryConfig,
    store: FactoryStore,
    *,
    cycle_id: str,
    prompt_audit: dict[str, Any],
    consolidator_fn: Callable[[str], dict[str, Any] | None] | None,
    ts: float,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    changes: list[dict[str, Any]] = []
    active_rules = list_active_guidance(store, limit=50)

    # Deterministic hygiene: retire empty, forbidden, or exact-duplicate rules
    seen_texts: dict[tuple[str, str], str] = {}
    for rule in active_rules:
        key = str(rule["pattern_key"])
        role = str(rule["target_role"])
        text = str(rule["rule_text"] or "").strip()
        norm = " ".join(text.lower().split())
        if not norm or _FORBIDDEN_GUIDANCE_RE.search(text):
            with store._conn:
                store._conn.execute(
                    "UPDATE factory_guidance SET active=0, updated_at=? WHERE pattern_key=?",
                    (ts, key),
                )
            changes.append({"action": "retired_invalid", "pattern_key": key})
            continue
        sig = (role, norm)
        if sig in seen_texts:
            with store._conn:
                store._conn.execute(
                    "UPDATE factory_guidance SET active=0, updated_at=? WHERE pattern_key=?",
                    (ts, key),
                )
            changes.append({"action": "retired_duplicate", "pattern_key": key, "kept": seen_texts[sig]})
        else:
            seen_texts[sig] = key

    active_after_det = list_active_guidance(store, limit=50)
    recent_retros = list_retrospectives(store, limit=15)
    recent_reviews = [r for r in store.list_reviews(limit=25) if r.get("verdict") == "reject"][:10]
    open_events = store.list_inbox_events(unresolved_only=True)[:15]
    mem_inventory = _inventory_shared_memory(config.shared_memory_dir)

    llm_summary = ""
    memory_notes: list[str] = []
    prompt_notes: list[str] = []

    if active_after_det or recent_retros or recent_reviews:
        retros_txt = (
            "\n".join(
                f"- {r['retro_id']} ({r['item']} r{r['round_number']}): class={r['root_cause_class']} "
                f"pattern={r['pattern_key']} disposition={r['disposition']} — {r['disposition_note'][:160]}"
                for r in recent_retros
            )
            or "(none)"
        )
        guidance_txt = (
            "\n".join(
                f"- [{g['target_role']}] {g['pattern_key']} (hits={g['hit_count']}): {g['rule_text']}"
                for g in active_after_det
            )
            or "(none)"
        )
        signals_lines = [
            f"- Review reject on {rv['item']} ({rv['rejection_reason']}): {str(rv['notes'])[:160]}"
            for rv in recent_reviews
        ] + [
            f"- Open inbox ({ev['category']} on {ev['item']}): {str(ev['summary'])[:160]}"
            for ev in open_events
        ]
        signals_txt = "\n".join(signals_lines) or "(none)"
        mem_txt = (
            "\n".join(f"- {m['file']} ({m['bytes']}B): {m['first_line']}" for m in mem_inventory)
            or "(shared_memory_dir not configured)"
        )
        prompt_txt = json.dumps(prompt_audit, sort_keys=True)
        rendered = render_prompt(
            "sleep_consolidator",
            recent_retros_text=retros_txt,
            active_guidance_text=guidance_txt,
            recent_signals_text=signals_txt,
            memory_inventory_text=mem_txt,
            prompt_summary_text=prompt_txt,
        )
        llm_out = (
            consolidator_fn(rendered)
            if consolidator_fn is not None
            else _default_consolidator_call(config, store, rendered, cycle_id=cycle_id)
        )
        if isinstance(llm_out, dict):
            llm_summary = str(llm_out.get("summary") or "").strip()[:600]
            for raw_key in (llm_out.get("retire_guidance_keys") or [])[:5]:
                k = str(raw_key or "").strip()
                if not k:
                    continue
                cur = store._conn.execute(
                    "SELECT pattern_key FROM factory_guidance WHERE pattern_key=? AND active=1",
                    (k,),
                ).fetchone()
                if cur is not None:
                    with store._conn:
                        store._conn.execute(
                            "UPDATE factory_guidance SET active=0, updated_at=? WHERE pattern_key=?",
                            (ts, k),
                        )
                    changes.append({"action": "retired_by_consolidator", "pattern_key": k})
            for entry in (llm_out.get("merge_guidance") or [])[:5]:
                if not isinstance(entry, dict):
                    continue
                pk = str(entry.get("pattern_key") or "").strip()
                role = str(entry.get("target_role") or "").strip()
                rtxt = str(entry.get("rule_text") or "").strip()
                if (
                    not _PATTERN_KEY_RE.match(pk)
                    or role not in VALID_GUIDANCE_ROLES
                    or len(rtxt) < 12
                    or _FORBIDDEN_GUIDANCE_RE.search(rtxt)
                ):
                    continue
                with store._conn:
                    store._conn.execute(
                        """INSERT INTO factory_guidance(
                               pattern_key, target_role, rule_text, evidence_retro_ids_json,
                               hit_count, active, created_at, updated_at
                           ) VALUES(?, ?, ?, '[]', 1, 1, ?, ?)
                           ON CONFLICT(pattern_key) DO UPDATE SET
                               target_role=excluded.target_role,
                               rule_text=excluded.rule_text,
                               active=1,
                               updated_at=excluded.updated_at""",
                        (pk, role, rtxt[:500], ts, ts),
                    )
                changes.append({"action": "merged_guidance", "pattern_key": pk, "target_role": role})
            memory_notes = [str(x).strip()[:240] for x in (llm_out.get("memory_notes") or [])[:5] if str(x).strip()]
            prompt_notes = [str(x).strip()[:240] for x in (llm_out.get("prompt_audit_notes") or [])[:5] if str(x).strip()]

    final_active = list_active_guidance(store, limit=50)
    phase_data = {
        "active_guidance_before": len(active_rules),
        "active_guidance_after": len(final_active),
        "changes": changes,
        "memory_file_count": len(mem_inventory),
        "memory_notes": memory_notes,
        "prompt_notes": prompt_notes,
        "summary": llm_summary,
    }
    return phase_data, changes


# --- Phase 2: Prompt & Routing Hygiene ---


def _phase_prompt_and_routing_hygiene(
    store: FactoryStore,
    *,
    ts: float,
) -> dict[str, Any]:
    files = list_prompt_files()
    total_bytes = 0
    bloated_prompts: list[dict[str, Any]] = []
    for p in files:
        try:
            sz = p.stat().st_size
        except OSError:
            continue
        total_bytes += sz
        if sz > PROMPT_BLOAT_BYTES:
            bloated_prompts.append({"file": p.name, "bytes": sz})

    cutoff = ts - 7 * 86400.0
    rows = store._conn.execute(
        """SELECT arm_key, status, failure_class
           FROM runs
           WHERE started_at >= ? AND ended_at IS NOT NULL""",
        (cutoff,),
    ).fetchall()
    arm_stats: dict[str, dict[str, int]] = {}
    for r in rows:
        ak = str(r["arm_key"] or "unknown")
        st = arm_stats.setdefault(ak, {"total": 0, "succeeded": 0, "failed": 0, "quota_429": 0})
        st["total"] += 1
        status = str(r["status"] or "")
        fcls = str(r["failure_class"] or "")
        if status == "succeeded":
            st["succeeded"] += 1
        elif fcls == "worker_quota_429" or status == "quota_exhausted":
            st["quota_429"] += 1
        elif status == "failed":
            st["failed"] += 1

    routing_alerts: list[str] = []
    for ak, st in sorted(arm_stats.items()):
        gradable = st["succeeded"] + st["failed"]
        if gradable >= 3 and (st["succeeded"] / gradable) < 0.25:
            pct = int(round(100.0 * st["succeeded"] / gradable))
            routing_alerts.append(
                f"Low win-rate arm `{ak}`: {st['succeeded']}/{gradable} ({pct}%) over last 7d — consider pruning from factory.toml."
            )
        if st["quota_429"] >= 3:
            routing_alerts.append(
                f"Repeated quota/429 on `{ak}`: {st['quota_429']} hits in last 7d — check pool quota or cooldown."
            )

    return {
        "prompt_count": len(files),
        "prompt_total_bytes": total_bytes,
        "bloated_prompts": bloated_prompts,
        "arms_evaluated_7d": len(arm_stats),
        "routing_alerts": routing_alerts,
    }


# --- Phase 3: Queue & Spec Pre-Check ---


def _phase_queue_precheck(store: FactoryStore) -> dict[str, Any]:
    all_items = store.list_items()
    by_id = {it.item: it for it in all_items}
    queued = [
        it for it in all_items
        if it.status == "queued" and it.group_id != SLEEP_GROUP_ID
    ][:5]

    warnings: list[dict[str, Any]] = []
    for it in queued:
        item_warns: list[str] = []
        if it.requires_spec and not it.spec_approved_by:
            item_warns.append("Missing approved spec (`spec_approved_by` unset).")
        for dep in it.depends_on:
            dep_row = by_id.get(dep)
            if dep_row is None or dep_row.status in {"cancelled", "abandoned"}:
                item_warns.append(f"Broken dependency `{dep}` ({dep_row.status if dep_row else 'missing'}).")
        spec_len = len(it.spec_text or "")
        owners = extract_referenced_owners(it.spec_text or "")
        if spec_len > SPEC_MONOLITH_CHARS or len(owners) >= SPEC_MONOLITH_OWNERS:
            item_warns.append(
                f"Possible monolith ({spec_len} chars, {len(owners)} referenced owners) — consider pre-splitting."
            )
        if it.round_count >= 2 and it.consecutive_failures >= 1:
            item_warns.append(
                f"Already at round {it.round_count} with {it.consecutive_failures} consecutive failure(s)."
            )
        if item_warns:
            warnings.append({"item": it.item, "title": it.title, "warnings": item_warns})

    return {
        "checked_items": [it.item for it in queued],
        "warnings": warnings,
    }


# --- Phase 4: Bounded Code Cleanup ---


def _default_cleanup_scanner(config: FactoryConfig) -> list[dict[str, Any]]:
    """Run fast, deterministic hygiene scans on the target repo and return bounded cleanup candidates."""
    repo = config.repo_root
    if not repo.is_dir():
        return []
    candidates: list[dict[str, Any]] = []

    quality_script = repo / "scripts" / "check-code-quality.py"
    if quality_script.is_file():
        try:
            proc = subprocess.run(
                ["python3", str(quality_script)],
                cwd=str(repo),
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
            if proc.returncode != 0:
                tail = (proc.stdout + "\n" + proc.stderr).strip()[-600:]
                candidates.append(
                    {
                        "slug": "code-quality",
                        "title": "Fix check-code-quality.py hygiene findings",
                        "allowed_languages": ("rust",),
                        "summary": f"scripts/check-code-quality.py exited {proc.returncode}:\n{tail}",
                    }
                )
        except (OSError, subprocess.TimeoutExpired):
            pass

    return candidates


def _build_cleanup_spec(item_id: str, title: str, allowed_languages: tuple[str, ...], summary: str) -> str:
    langs = ", ".join(allowed_languages)
    safe_summary = " ".join(summary.strip().split())[:280]
    lines = [
        f"item: {item_id}",
        f"allowed_languages: {langs}",
        "melody_class: single_module_rust",
        "",
        "Outcome:",
        f"- Resolve bounded Sleep Mode maintenance finding: {title}.",
        f"- Evidence: {safe_summary}",
        "- Preserve 100% existing runtime behavior, public APIs, and test coverage.",
        "",
        "Non-goals:",
        "- No new features, schema changes, or product behavior changes.",
        "- No skipping, disabling, or weakening of existing tests or quality gates.",
        "- If the fix requires cross-crate redesign or >6 files, stop and exit cleanly for morning review.",
        "",
        "Sketch:",
        "```",
        "1. Reproduce the hygiene finding locally in the worktree.",
        "2. Apply the minimal non-behavioral cleanup fix.",
        "3. Run the relevant unit tests and check-code-quality.py to confirm clean pass.",
        "```",
    ]
    return "\n".join(lines) + "\n"


def _phase_code_cleanup(
    config: FactoryConfig,
    store: FactoryStore,
    *,
    cycle_id: str,
    cleanup_scanner_fn: Callable[[FactoryConfig], list[dict[str, Any]]] | None,
    ts: float,
) -> tuple[dict[str, Any], list[str]]:
    cap = max(0, min(MAX_SLEEP_CLEANUP_ITEMS, int(config.sleep_max_cleanup_items)))
    if cap == 0:
        return {"enabled": False, "enqueued": [], "skipped_reason": "sleep_max_cleanup_items=0"}, []

    existing_active = [
        it for it in store.list_items()
        if it.group_id == SLEEP_GROUP_ID and it.status in {"queued", "running", "ready_to_land"}
    ]
    remaining_slots = max(0, cap - len(existing_active))
    if remaining_slots == 0:
        return {
            "enabled": True,
            "enqueued": [],
            "already_active": [it.item for it in existing_active],
        }, []

    scanner = cleanup_scanner_fn or _default_cleanup_scanner
    raw_candidates = scanner(config) or []
    enqueued: list[str] = []
    short = cycle_id.split("-")[-1]

    for idx, cand in enumerate(raw_candidates[:remaining_slots], start=1):
        if not isinstance(cand, dict):
            continue
        title = str(cand.get("title") or "Bounded Sleep Mode cleanup").strip()[:120]
        raw_langs = cand.get("allowed_languages") or ("rust",)
        langs = tuple(str(x).strip().lower() for x in raw_langs if str(x).strip()) or ("rust",)
        summary = str(cand.get("summary") or title).strip()
        item_id = f"SLEEP-CLEANUP-{short}-{idx}"
        spec_text = _build_cleanup_spec(item_id, title, langs, summary)
        try:
            spec = validate_acceptance_spec(spec_text, approved_by="sleep_mode:autonomous")
        except Exception:
            continue
        store.upsert_item(
            item_id,
            title,
            tier=3,
            task_class="single_module_rust",
            pipeline_stage="build",
            estimated_hours=0.4,
            requires_spec=True,
            on_milestone=False,
            max_rounds=1,  # 1-strike rule: park on first bounce instead of looping overnight
            group_id=SLEEP_GROUP_ID,
            group_title=SLEEP_GROUP_TITLE,
            human_summary=f"Overnight cleanup: {title}",
            now=ts,
        )
        store.attach_spec(spec, now=ts)
        enqueued.append(item_id)

    return {
        "enabled": True,
        "candidates_found": len(raw_candidates),
        "enqueued": enqueued,
        "max_cleanup_items": cap,
    }, enqueued


# --- Phase 5: Workspace & Disk Hygiene + Morning Briefing ---


def _phase_workspace_hygiene(
    config: FactoryConfig,
    store: FactoryStore,
    *,
    ts: float,
) -> dict[str, Any]:
    pruned_worktrees: list[str] = []
    pruned_logs = 0

    all_items = {it.item.lower().replace(".", "-"): it for it in store.list_items()}
    active_locks = {
        str(r["worktree_slug"])
        for r in store._conn.execute("SELECT worktree_slug FROM worktree_locks").fetchall()
    }

    if config.worktrees_root.is_dir():
        for child in sorted(config.worktrees_root.iterdir()):
            if not child.is_dir():
                continue
            slug = child.name
            if slug in active_locks:
                continue
            row = all_items.get(slug)
            if row is not None and row.status not in {"landed", "cancelled", "abandoned"}:
                continue
            if row is None:
                continue
            try:
                if (config.repo_root / ".git").exists():
                    subprocess.run(
                        ["git", "-C", str(config.repo_root), "worktree", "remove", "--force", str(child)],
                        capture_output=True,
                        timeout=30,
                        check=False,
                    )
                if child.exists():
                    shutil.rmtree(child, ignore_errors=True)
                pruned_worktrees.append(slug)
            except Exception:
                continue

    runs_dir = config.effective_runs_dir
    if runs_dir.is_dir():
        cutoff = ts - STALE_LOG_AGE_DAYS * 86400.0
        for log_file in runs_dir.glob("*.log"):
            try:
                if log_file.stat().st_mtime < cutoff:
                    log_file.unlink(missing_ok=True)
                    pruned_logs += 1
            except OSError:
                continue

    disk_free_gb: float | None = None
    try:
        usage = shutil.disk_usage(config.state_db_path.parent)
        disk_free_gb = round(usage.free / (1024 ** 3), 1)
    except OSError:
        disk_free_gb = None

    return {
        "pruned_worktrees": pruned_worktrees,
        "pruned_old_logs": pruned_logs,
        "disk_free_gb": disk_free_gb,
    }


def _render_morning_briefing(
    *,
    cycle_id: str,
    started_at: float,
    finished_at: float,
    phases: dict[str, Any],
    store: FactoryStore,
) -> str:
    dur_sec = max(1, int(round(finished_at - started_at)))
    p1 = phases.get("memory_guidance", {})
    p2 = phases.get("prompt_routing", {})
    p3 = phases.get("queue_precheck", {})
    p4 = phases.get("code_cleanup", {})
    p5 = phases.get("workspace_hygiene", {})

    lines: list[str] = [
        f"# Morning Briefing (`{cycle_id}`)",
        f"- **Completed:** {datetime.fromtimestamp(finished_at).strftime('%Y-%m-%d %H:%M')} ({dur_sec}s)",
        f"- **Disk free:** {p5.get('disk_free_gb', '?')} GB · **Pruned:** {len(p5.get('pruned_worktrees', []))} worktree(s), {p5.get('pruned_old_logs', 0)} old log(s)",
        "",
        "## 1. Memory & Guidance Consolidation",
        f"- Active `factory_guidance` rules: **{p1.get('active_guidance_before', 0)} -> {p1.get('active_guidance_after', 0)}** ({len(p1.get('changes', []))} change(s)).",
    ]
    if p1.get("summary"):
        lines.append(f"- {p1['summary']}")
    for note in p1.get("memory_notes", []):
        lines.append(f"- Memory note: {note}")

    lines.extend([
        "",
        "## 2. Prompt & Routing Hygiene",
        f"- Prompts audited: **{p2.get('prompt_count', 0)}** ({p2.get('prompt_total_bytes', 0):,} bytes total).",
    ])
    for bp in p2.get("bloated_prompts", []):
        lines.append(f"- Bloated prompt: `{bp['file']}` ({bp['bytes']:,} bytes)")
    for pnote in p1.get("prompt_notes", []):
        lines.append(f"- Prompt note: {pnote}")
    for alert in p2.get("routing_alerts", []):
        lines.append(f"- Routing alert: {alert}")
    if not p2.get("bloated_prompts") and not p2.get("routing_alerts"):
        lines.append("- No prompt bloat or routing red flags over the last 7 days.")

    lines.extend([
        "",
        "## 3. Queue & Spec Pre-Check",
        f"- Checked next {len(p3.get('checked_items', []))} queued item(s): {', '.join(f'`{x}`' for x in p3.get('checked_items', [])) or '(none)'}.",
    ])
    for w in p3.get("warnings", []):
        lines.append(f"- `{w['item']}`: " + "; ".join(w["warnings"]))
    if not p3.get("warnings"):
        lines.append("- No missing approvals, broken deps, or monolith flags on the next queued items.")

    lines.extend([
        "",
        "## 4. Bounded Code Cleanup (1-Strike Rule)",
    ])
    enq = p4.get("enqueued", [])
    if enq:
        lines.append("- Enqueued cleanup PR(s) (max 1 round each, full review + push-gate): " + ", ".join(f"`{x}`" for x in enq))
    else:
        lines.append("- No deterministic code-cleanup items needed this cycle.")

    quotas = load_persisted_quotas(store)
    if quotas:
        q_parts = [
            f"`{pid}` {q.get('remaining_pct', '?')}% (5h)"
            + (f" / {q.get('weekly_remaining_pct')}% (wk)" if q.get("weekly_remaining_pct") is not None else "")
            for pid, q in sorted(quotas.items())
        ]
        lines.extend(["", "## 5. Quota Snapshot & Next Up", "- Quotas: " + " · ".join(q_parts)])
    else:
        lines.extend(["", "## 5. Next Up"])

    next_features = [
        it.item for it in store.list_items()
        if it.status == "queued" and it.group_id != SLEEP_GROUP_ID
    ][:3]
    lines.append(
        "- Ready to resume when you wake the Factory: "
        + (", ".join(f"`{x}`" for x in next_features) if next_features else "(queue empty)")
    )
    return "\n".join(lines) + "\n"


def run_sleep_cycle(
    config: FactoryConfig,
    store: FactoryStore,
    *,
    cycle_id: str | None = None,
    consolidator_fn: Callable[[str], dict[str, Any] | None] | None = None,
    cleanup_scanner_fn: Callable[[FactoryConfig], list[dict[str, Any]]] | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Execute one bounded 5-phase Sleep/Consolidation cycle and save the Morning Briefing."""
    ts = time.time() if now is None else now
    active_id = cycle_id or (store.get_flag("sleep_cycle_active_id", "") or "")
    if not active_id:
        req = request_sleep(store, reason="manual:run_sleep_cycle", now=ts)
        active_id = str(req["cycle_id"])

    store.set_flag("sleep_mode", "sleeping", now=ts)
    store.set_flag("sleep_cycle_started_at", str(ts), now=ts)
    with store._conn:
        store._conn.execute(
            "UPDATE sleep_cycles SET status='running' WHERE cycle_id=?",
            (active_id,),
        )

    try:
        phase2 = _phase_prompt_and_routing_hygiene(store, ts=ts)
        phase1, guidance_changes = _phase_consolidate_guidance_and_memory(
            config,
            store,
            cycle_id=active_id,
            prompt_audit=phase2,
            consolidator_fn=consolidator_fn,
            ts=ts,
        )
        phase3 = _phase_queue_precheck(store)
        phase4, cleanup_items = _phase_code_cleanup(
            config,
            store,
            cycle_id=active_id,
            cleanup_scanner_fn=cleanup_scanner_fn,
            ts=ts,
        )
        phase5 = _phase_workspace_hygiene(config, store, ts=ts)

        finished_at = time.time() if now is None else (ts + 1.0)
        phases = {
            "memory_guidance": phase1,
            "prompt_routing": phase2,
            "queue_precheck": phase3,
            "code_cleanup": phase4,
            "workspace_hygiene": phase5,
        }
        briefing_md = _render_morning_briefing(
            cycle_id=active_id,
            started_at=ts,
            finished_at=finished_at,
            phases=phases,
            store=store,
        )
        with store._conn:
            store._conn.execute(
                """UPDATE sleep_cycles
                   SET status='completed',
                       phases_json=?,
                       briefing_md=?,
                       cleanup_items_json=?,
                       guidance_changes_json=?,
                       finished_at=?
                   WHERE cycle_id=?""",
                (
                    json.dumps(phases, sort_keys=True),
                    briefing_md,
                    json.dumps(cleanup_items),
                    json.dumps(guidance_changes, sort_keys=True),
                    finished_at,
                    active_id,
                ),
            )
        store.set_flag("sleep_cycle_started_at", "0", now=finished_at)
        return {
            "cycle_id": active_id,
            "status": "completed",
            "phases": phases,
            "cleanup_items": cleanup_items,
            "guidance_changes": guidance_changes,
            "briefing_md": briefing_md,
        }
    except Exception as exc:
        err_ts = time.time() if now is None else (ts + 1.0)
        with store._conn:
            store._conn.execute(
                "UPDATE sleep_cycles SET status='failed', briefing_md=?, finished_at=? WHERE cycle_id=?",
                (f"# Sleep Cycle Failed (`{active_id}`)\n\nError: `{type(exc).__name__}: {exc}`\n", err_ts, active_id),
            )
        store.set_flag("sleep_cycle_started_at", "0", now=err_ts)
        raise


def build_sleep_status_payload(config: FactoryConfig, store: FactoryStore) -> dict[str, Any]:
    mode = get_sleep_mode(store)
    cycles = list_sleep_cycles(store, limit=10)
    latest = cycles[0] if cycles else None
    cleanup_items = [
        {
            "item": it.item,
            "title": it.title,
            "status": it.status,
            "round_count": it.round_count,
            "park_reason": it.park_reason,
        }
        for it in store.list_items()
        if it.group_id == SLEEP_GROUP_ID
    ]
    return {
        "sleep_mode": mode,
        "requested_at": store.get_flag("sleep_requested_at", ""),
        "requested_reason": store.get_flag("sleep_requested_reason", ""),
        "active_cycle_id": store.get_flag("sleep_cycle_active_id", ""),
        "active_runs": len(store.list_active_runs()),
        "sleep_max_cleanup_items": config.sleep_max_cleanup_items,
        "latest_cycle": latest,
        "recent_cycles": cycles,
        "cleanup_items": cleanup_items,
    }
