"""Whole-Factory Duty Officer — periodic open-ended shipping & health audit.

Unlike per-item Steward triggers that only fire on pre-programmed `if` conditions,
the Duty Officer wakes periodically (or when landings stall / master goes red with
no repair) on a frontier reasoning model with read-only investigation access and
asks the open-ended question: "Are we actually shipping cleanly, and if not, why?"
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import re
import subprocess
import time
from typing import Any, Callable

from .bandit import BanditRouter, PoolQuotaSnapshot
from .config import FactoryConfig, StaleConfigurationError
from . import duty_owner
from .fleet_resumption import spec_pause
from .flat_split import abandoned_route, duty_route_context, route_in_flight
from .multipart_recovery import due_recovery, recover_multipart_review
from .reviewer import _invoke_one_cli_reviewer
from .spec import validate_acceptance_spec
from .state import FactoryStore, _mentions_item, dispatch_lock, proxy_item_ids
from .usage import UsageMetrics, unwrap_cli_output_and_usage

PROMPT_PATH = Path(__file__).resolve().parent.parent / "prompts" / "duty_officer.md"
FACTORY_REPO_ROOT = Path(__file__).resolve().parent.parent

VALID_DUTY_ACTIONS: frozenset[str] = frozenset(
    {
        "healthy",
        "enqueue_master_fix",
        "pause_and_flag_item",
        "retry_gap_recovery",
        "route_flat_replacement",
        "flag_factory_bug",
        "escalate_to_doug",
    }
)

PERIODIC_INTERVAL_SEC: float = 5400.0        # 90 minutes
PERIODIC_MIN_WEEKLY_QUOTA_PCT: float = 25.0  # Reserve last 25% weekly quota for shipping & stall/red-master audits
STALL_LANDING_WINDOW_SEC: float = 10800.0    # 3 hours with 0 landings
STALL_MIN_RECHECK_SEC: float = 2700.0        # 45 minutes between stall audits
RED_MASTER_RECHECK_SEC: float = 900.0        # 15 minutes when master is red with no repair
IN_FLIGHT_GUARD_SEC: float = duty_owner.IN_FLIGHT_GUARD_SEC  # launch/dead-owner retry spacing, not a cap on a live audit
FLAT_REPLACEMENT_RECOVERY = "flat_replacement_owner_exited"
MULTIPART_REVIEW_RECOVERY = "terminal_multipart_review"
SELF_REPAIR_WAKEUP = "factory_self_repair_promoted"
SELF_REPAIR_DEFERRED = "factory_self_repair_deferred"
CONFIG_RELOAD_DEFERRED = "config_reload_deferred"


@dataclass(frozen=True)
class DutyDecision:
    action: str
    diagnosis: str
    evidence: str
    fix_scope: str = ""
    item: str = ""
    gap_id: int | None = None
    flat_replacement: tuple[int, int, int] | None = None
    title: str = ""
    task_class: str = "single_module_rust"
    spec_text: str = ""
    question_for_doug: str = ""
    recommendation: str = ""
    duty_pool: str = "injected-duty"
    duty_model: str = "duty"
    duty_effort: str = "high"
    target_items: tuple[str, ...] = ()


def select_frontier_duty_arm(
    config: FactoryConfig,
    *,
    store: FactoryStore,
    quotas: dict[str, PoolQuotaSnapshot] | None = None,
    exclude_pools: set[str] | None = None,
    now: float | None = None,
) -> tuple[str, str, str, str, tuple[str, ...]] | None:
    from .dispatcher import Dispatcher
    from .reviewer import select_cross_vendor_reviewer

    router = Dispatcher(config, store).router
    router.set_model_cooldowns(store.active_model_cooldowns(now=now))
    return select_cross_vendor_reviewer(
        config, None, router=router, quotas=quotas, review_stage="diagnosis",
        exclude_pools=exclude_pools or set(),
    )


def should_run_duty_audit(
    config: FactoryConfig,
    store: FactoryStore,
    *,
    now: float | None = None,
) -> tuple[bool, str]:
    """Decide whether a whole-factory Duty Officer audit should run on this tick."""
    ts = time.time() if now is None else now

    if (store.get_flag("sleep_mode") or "").strip().lower() in {"draining", "sleeping"}:
        return (False, "sleep_mode")

    if route_in_flight(store):
        return (False, "flat_replacement_in_progress")

    last_raw = store.get_flag("last_duty_audit_at")
    wakeup = last_raw == "0"
    last_audit = json.loads(store.get_flag("last_duty_audit_json") or "{}") if wakeup else {}
    started_raw = store.get_flag("last_duty_audit_started_at")
    # A live owner keeps the slot however long it runs; a dead one frees it at once (bounded retries).
    if duty_owner.blocked(store, now=ts):
        return (False, "in_flight_guard")
    if started_raw and not duty_owner.reclaimable(store):
        try:
            # A promotion resets the cooldown, but a later audit reservation still owns the slot.
            completed = float(last_audit.get("at", 0) if wakeup else last_raw or 0)
            if float(started_raw) > completed and (ts - float(started_raw)) < IN_FLIGHT_GUARD_SEC:
                return (False, "in_flight_guard")
        except ValueError:
            pass

    if abandoned_route(store, now=ts):
        return (True, FLAT_REPLACEMENT_RECOVERY)

    if wakeup:
        if last_audit.get("action") == SELF_REPAIR_DEFERRED:
            from .split_review import split_review_in_flight

            if split_review_in_flight(store):
                return False, "split_review_in_progress"
            return True, last_audit.get("trigger") or SELF_REPAIR_DEFERRED
        if last_audit.get("action") == CONFIG_RELOAD_DEFERRED:
            try:
                config.ensure_current_source()
            except StaleConfigurationError:
                return False, "config_reload_pending"
            return True, last_audit.get("trigger") or CONFIG_RELOAD_DEFERRED
        # Keep the original trigger identity for the Duty repair's item-scoped attempt budget.
        if (last_audit.get("self_repair") or {}).get("status") == "landed":
            return True, last_audit.get("trigger") or SELF_REPAIR_WAKEUP
        return True, SELF_REPAIR_WAKEUP

    if due_recovery(config, store, now=ts):
        return True, MULTIPART_REVIEW_RECOVERY

    since_last = float("inf")
    if last_raw:
        try:
            since_last = max(0.0, ts - float(last_raw))
        except ValueError:
            since_last = float("inf")

    items = store.list_items()
    active_items = [
        it for it in items if it.status in {"queued", "running", "reviewing", "ready_to_land"}
    ]

    from .idle_health import audit_due
    idle_due, idle_reason = audit_due(store, now=ts)
    if idle_due:
        return True, idle_reason

    # 1. Master is red and no MASTER-* repair item is active
    # Throttle 15m re-audits back to 90m when an unresolved Duty Officer factory_plumbing bug is already open
    # so a latched plumbing bug never drains frontier quota every 15m overnight.
    open_bug_summaries = [
        str(ev.get("summary") or "")
        for ev in store.list_inbox_events(unresolved_only=True)
        if str(ev.get("category") or "") in {"factory_plumbing", "needs_you"}
        and str(ev.get("item") or "") == "_fleet"
        and str(ev.get("summary") or "").startswith("Duty Officer flagged Factory bug")
    ]
    open_factory_bug = bool(open_bug_summaries)
    red_recheck_sec = PERIODIC_INTERVAL_SEC if open_factory_bug else RED_MASTER_RECHECK_SEC
    master_failed = store.get_flag("master_deferred_failed") == "1"
    if master_failed:
        has_master_repair = any(
            it.item.upper().startswith("MASTER-")
            for it in active_items
        )
        if not has_master_repair and since_last >= red_recheck_sec:
            return (True, "master_deferred_failed_without_repair")

    # 1b. A Score gap recovery hit paused_diagnosis (risk of silent fleet deadlock).
    # A paused gap that already has an open Duty Officer factory-bug flag waits for that fix, not another audit.
    try:
        paused_ids = [r[0] for r in store._conn.execute(
            "SELECT gap_id FROM gap_recoveries WHERE status='paused_diagnosis' ORDER BY gap_id"
        ).fetchall()]
    except Exception:
        paused_ids = []
    unflagged = [
        gid for gid in paused_ids
        if not any(f"gap_recovery_paused_diagnosis:gap_id={gid})" in s for s in open_bug_summaries)
    ]
    if unflagged and since_last >= RED_MASTER_RECHECK_SEC:
        return (True, f"gap_recovery_paused_diagnosis:gap_id={unflagged[0]}")

    paused = [it for it in items if it.status == "paused_diagnosis"]
    if paused and since_last >= PERIODIC_INTERVAL_SEC:
        return (True, "paused_items_without_progress")
    if not active_items:
        return (False, "no_active_work")

    # 2. Zero landings in the last 3 hours while work is active
    # Always count real product landings from `landings` (never work_items.updated_at).
    landed_recently = (
        store._conn.execute(
            "SELECT 1 FROM landings WHERE gate_exit_code = 0 AND landed_sha IS NOT NULL AND created_at > ? LIMIT 1",
            (ts - STALL_LANDING_WINDOW_SEC,),
        ).fetchone()
        is not None
    )
    if not landed_recently and since_last >= STALL_MIN_RECHECK_SEC:
        return (True, "zero_landings_in_3h")

    # 3. Regular periodic audit (every 90 minutes)
    if since_last >= PERIODIC_INTERVAL_SEC:
        return (True, "periodic_90m_audit")

    return (False, "not_due")


def build_duty_prompt(config: FactoryConfig, *, trigger_reason: str) -> str:
    template = PROMPT_PATH.read_text(encoding="utf-8")
    template += (
        "\nFor an inbox decision that calls for a flat replacement of a paused split slice, "
        "use action=route_flat_replacement with item, event_id, review_id and ruling_id. "
        "Use the decision event, the slice's current rejected candidate review, and the matching Chair "
        "ruling with upheld findings. Factory drafts and independently reviews the flat plan before "
        "queuing patches at the same split depth. Use the same action for a paused patch in an installed flat plan. "
        "Factory reviews the audit, ownership and diagnostics scopes in order and resumes that patch as one candidate. "
        "Include inbox decisions resolved by duty_self_repair_landed when recovery is still outstanding. "
        "Keep the existing pause if those pins are unavailable.\n"
        "For a fleet escalate_to_doug, set item to _fleet and include target_items, a JSON array "
        "of exact affected item IDs. The Product Proxy must separately authorize any resumption.\n"
    )
    deferred = str(config.deferred_failed_file) if config.deferred_failed_file else "(none)"
    return (
        template.replace("{{state_db_path}}", str(config.state_db_path))
        .replace("{{repo_root}}", str(config.repo_root))
        .replace("{{runs_dir}}", str(config.effective_runs_dir))
        .replace("{{deferred_failed_file}}", deferred)
        .replace("{{factory_repo_root}}", str(FACTORY_REPO_ROOT))
        .replace("{{trigger_reason}}", trigger_reason)
    )


def parse_duty_json(
    raw_text: str,
    *,
    duty_pool: str = "injected-duty",
    duty_model: str = "duty",
    duty_effort: str = "high",
) -> DutyDecision:
    text = raw_text.strip()
    decoder = json.JSONDecoder(strict=False)
    parsed: dict[str, Any] | None = None
    for idx in range(len(text) - 1, -1, -1):
        if text[idx] == "{":
            try:
                obj, _ = decoder.raw_decode(text, idx)
                if isinstance(obj, dict) and "action" in obj:
                    parsed = obj
                    break
            except json.JSONDecodeError:
                continue
    if parsed is None:
        raise ValueError(f"Duty Officer output did not contain valid JSON action: {text[:240]!r}")

    action = str(parsed.get("action") or "").strip()
    if action not in VALID_DUTY_ACTIONS:
        raise ValueError(f"invalid Duty Officer action {action!r}; expected {sorted(VALID_DUTY_ACTIONS)}")

    diagnosis = str(parsed.get("diagnosis") or "").strip()
    evidence = str(parsed.get("evidence") or "").strip()
    fix_scope = str(parsed.get("fix_scope") or "").strip()
    item = str(parsed.get("item") or "").strip()
    raw_gap_id = parsed.get("gap_id")
    gap_id: int | None = None
    if raw_gap_id is not None and str(raw_gap_id).strip() != "":
        try:
            gap_id = int(raw_gap_id)
        except (TypeError, ValueError):
            raise ValueError(f"invalid gap_id {raw_gap_id!r}")
    title = str(parsed.get("title") or "").strip()
    task_class = str(parsed.get("task_class") or "single_module_rust").strip()
    spec_text = str(parsed.get("spec_text") or "").strip()
    q_doug = str(parsed.get("question_for_doug") or "").strip()
    rec = str(parsed.get("recommendation") or "").strip()

    if action == "pause_and_flag_item" and not item:
        raise ValueError("pause_and_flag_item requires non-empty 'item'")
    if action == "retry_gap_recovery" and gap_id is None:
        raise ValueError("retry_gap_recovery requires integer 'gap_id'")
    if action == "enqueue_master_fix" and (not item or not spec_text):
        raise ValueError("enqueue_master_fix requires 'item' and 'spec_text'")
    if action == "escalate_to_doug" and not q_doug:
        q_doug = diagnosis or "Factory Duty Officer escalation"
    targets = ()
    if action == "escalate_to_doug" and item in {"", "_fleet"}:
        targets = proxy_item_ids(parsed.get("target_items"))
    flat_replacement = None
    if action == "route_flat_replacement":
        event_id, review_id, ruling_id = (parsed.get(key) for key in ("event_id", "review_id", "ruling_id"))
        if not item or any(type(value) is not int or value <= 0 for value in (event_id, review_id, ruling_id)):
            raise ValueError("route_flat_replacement requires item and positive event_id, review_id and ruling_id")
        flat_replacement = (event_id, review_id, ruling_id)

    return DutyDecision(
        action=action,
        diagnosis=diagnosis or action,
        evidence=evidence,
        fix_scope=fix_scope,
        item=item,
        gap_id=gap_id,
        flat_replacement=flat_replacement,
        title=title,
        task_class=task_class,
        spec_text=spec_text,
        question_for_doug=q_doug,
        recommendation=rec,
        duty_pool=duty_pool,
        duty_model=duty_model,
        duty_effort=duty_effort,
        target_items=targets,
    )


def _pause_audited_item(dispatcher, decision, items_before, runs_before, *, now=None) -> tuple[bool, str]:
    """Apply only to the item/run generation inspected before the slow audit."""
    store = dispatcher.store
    try:
        with dispatch_lock(dispatcher.config.state_db_path, legacy_tick=True, blocking=False):
            target = store.get_item(decision.item)
            active = [r for r in store.list_active_runs() if r["item"] == decision.item]
            active_ids = {r["run_id"] for r in active}
            if target is None or target != items_before.get(decision.item) or active_ids != runs_before.get(decision.item, set()):
                return False, f"Skipped pause of {decision.item}: item or active runs changed during audit"
            if target.status == "parked_score_gap":
                return False, f"Kept {decision.item} in parked_score_gap (avoided superseding active gap recovery)"
            if target.status not in {"queued", "running", "reviewing", "ready_to_land", "paused_diagnosis"}:
                return False, f"Skipped pause of {decision.item}: status is {target.status}"
            workers = [run for run in active if not run["head_sha"]]
            if any((dispatcher.config.effective_runs_dir / r["run_id"] / "exit.json").is_file() for r in workers):
                return False, f"Deferred pause of {decision.item}: worker exit has not been collected"
            # Pinned runs have exited. Their review process retains the worktree
            # until it can discard its verdict against this paused generation.
            for run in workers:
                if not dispatcher.stop_run_by_session_id(run["run_id"], now=now):
                    return False, f"Deferred pause of {decision.item}: worker completed before stop"
            store.update_item_state(decision.item, status="paused_diagnosis",
                diagnosis_note=f"[Duty Officer] {decision.diagnosis} | evidence: {decision.evidence}", now=now)
            return True, f"Paused {decision.item} for intervention"
    except BlockingIOError:
        return False, f"Deferred pause of {decision.item}: dispatcher tick is busy"


def _apply_audited_escalation(dispatcher, decision, proxy, items_before, runs_before, *,
                              pauses_before=None, audit_token=None, now=None):
    store = dispatcher.store
    continuing = proxy.action == "decide_and_continue"

    def publish(targets: list[str], instructions=None) -> None:
        if proxy.record_id is not None:
            store._conn.execute(
                "UPDATE proxy_decisions SET status=?, target_items_json=?, resume_pauses_json=? "
                "WHERE id=? AND status='deferred'",
                ("proxy_decided" if continuing else "parked_for_doug",
                 json.dumps(targets) if targets else None, json.dumps(instructions or {}), proxy.record_id),
            )

    if not decision.item or decision.item == "_fleet":
        text = " ".join((decision.question_for_doug, decision.diagnosis, decision.evidence, proxy.decision_made))
        with store._immediate_tx():
            if audit_token and not duty_owner.is_current(store, audit_token):
                return False, "Fleet escalation superseded during Proxy deliberation"
            targets = sorted(row.item for row in store.list_items() if row.item and row.item != "_fleet"
                             and (row.item in decision.target_items or _mentions_item(text, row.item)))
            # Scope includes every affected item. Only explicit orders for pauses shown to
            # the Proxy carry authority to requeue, bound to the snapshot before the audit.
            instructions = {}
            if continuing and not proxy.reserved_reason and pauses_before:
                instructions = {item: pauses_before[item].fingerprint for item in proxy.resume_items
                                if item in pauses_before and item in targets}
            publish(targets, instructions)
        return True, f"Fleet Proxy decision: {proxy.decision_made}"
    try:
        with dispatch_lock(dispatcher.config.state_db_path, legacy_tick=True, blocking=False):
            target = store.get_item(decision.item)
            active = [r for r in store.list_active_runs() if r["item"] == decision.item]
            if (target is None or target != items_before.get(decision.item)
                    or {r["run_id"] for r in active} != runs_before.get(decision.item, set())
                    or target.status not in {"queued", "paused_diagnosis", "parked_for_doug"}
                    or active):
                return False, f"Deferred escalation of {decision.item}: item or active runs changed or remain active"
            with store._conn:
                store._conn.execute("BEGIN IMMEDIATE")
                if store.get_item(decision.item) != target:
                    return False, "Deferred escalation: item changed before commit"
                store._conn.execute(
                    """UPDATE work_items SET status=?, consecutive_failures=?, park_reason=?,
                       diagnosis_note=?, updated_at=? WHERE item=?""",
                    ("queued" if continuing else "parked_for_doug",
                     0 if continuing else target.consecutive_failures,
                     None if continuing else proxy.decision_made,
                     f"[Duty Officer -> Proxy]: {proxy.decision_made}",
                     time.time() if now is None else now, decision.item))
                publish([decision.item])
            return True, f"Proxy {'continued' if continuing else 'parked'} {decision.item}: {proxy.decision_made}"
    except BlockingIOError:
        return False, "Deferred escalation: dispatcher tick is busy"


def _duty_bug_key(
    diagnosis: str,
    fix_scope: str,
    *,
    item: str = "",
    trigger: str = "",
    item_round: int | None = None,
    evidence_id: int | None = None,
) -> str:
    """Stable deduplication key for a Duty Officer Factory bug report.

    When tied to a concrete work item, key off (item, trigger_kind, round, evidence_id)
    rather than free-form LLM prose so rewording the same diagnosis does not reset the
    attempt budget, while a distinct review/round gets its own fresh budget.
    """
    clean_item = (item or "").strip()
    if clean_item and clean_item != "_fleet":
        trig_base = (trigger or "audit").split(":", 1)[0].strip().lower() or "audit"
        rnd = f"|r{item_round}" if item_round is not None else ""
        ev = f"|ev{evidence_id}" if evidence_id is not None else ""
        raw = f"item:{clean_item}|trigger:{trig_base}{rnd}{ev}"
    else:
        raw = " ".join((fix_scope or diagnosis).lower().split())[:240]
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]
    return f"duty-bug-{digest}"


_EXTERNAL_HOST_PATH_RE = re.compile(
    r"(?:/[A-Za-z0-9_.-]+/[^ \n]+?\.(?:sh|service|timer|toml))\b"
)


def _is_external_to_factory_repo(fix_scope: str) -> bool:
    """Return True if fix_scope clearly points only to an external host script/config outside factory/."""
    text = fix_scope or ""
    if "factory/" in text or "prompts/" in text:
        return False
    return bool(_EXTERNAL_HOST_PATH_RE.search(text))


def run_duty_audit(
    dispatcher: Any,
    *,
    force: bool = False,
    trigger_reason_override: str | None = None,
    quotas: dict[str, PoolQuotaSnapshot] | None = None,
    audit_fn: Callable[[str, str], str] | None = None,
    self_repair_fn: Callable[[FactoryConfig, FactoryStore, dict[str, Any]], dict[str, Any]] | None = None,
    now: float | None = None,
) -> dict[str, Any] | None:
    """Run a whole-factory Duty Officer audit if due (or forced), and apply its typed action.

    The audit slot is owned from here until the result is published, however long the
    diagnosis, repair, tests and independent review take (see `duty_owner`).
    """
    cfg: FactoryConfig = dispatcher.config
    store: FactoryStore = dispatcher.store
    wall_start = time.time()
    ts = wall_start if now is None else now

    if audit_fn is None and not cfg.reviewer_commands:
        return None

    seen_result = None
    if force:
        trigger_reason = (trigger_reason_override or "").strip() or "manual_force"
    else:
        seen_result = store.get_flag("last_duty_audit_json")
        due, trigger_reason = should_run_duty_audit(cfg, store, now=ts)
        if not due:
            return None
        if trigger_reason == "periodic_90m_audit" and quotas:
            has_weekly_budget = any(
                (cfg.pools.get(pid) is None or cfg.pools[pid].max_slots > 0)
                and not q.cancelling
                and (q.weekly_remaining_pct if q.weekly_remaining_pct is not None else 100.0) >= PERIODIC_MIN_WEEKLY_QUOTA_PCT
                for pid, q in quotas.items()
            )
            if not has_weekly_budget:
                return None

    token = duty_owner.claim(store, now=ts, expected_result=seen_result)
    if token is None:
        return None
    try:
        return _run_owned_audit(
            dispatcher, token, force=force, trigger_reason=trigger_reason, quotas=quotas,
            audit_fn=audit_fn, self_repair_fn=self_repair_fn, now=now, ts=ts, wall_start=wall_start,
        )
    finally:
        duty_owner.release(store, token)


def _run_owned_audit(
    dispatcher: Any,
    token: str,
    *,
    force: bool,
    trigger_reason: str,
    quotas: dict[str, PoolQuotaSnapshot] | None,
    audit_fn: Callable[[str, str], str] | None,
    self_repair_fn: Callable[[FactoryConfig, FactoryStore, dict[str, Any]], dict[str, Any]] | None,
    now: float | None,
    ts: float,
    wall_start: float,
) -> dict[str, Any] | None:
    cfg: FactoryConfig = dispatcher.config
    store: FactoryStore = dispatcher.store
    router: BanditRouter = dispatcher.router

    if force and route_in_flight(store):
        return None

    recovery = multipart = None
    if trigger_reason == FLAT_REPLACEMENT_RECOVERY:
        recovery = abandoned_route(store, now=ts)
        if recovery is None:
            return None
    elif trigger_reason == MULTIPART_REVIEW_RECOVERY:
        multipart = due_recovery(cfg, store, now=ts)
        if multipart is None:
            return None

    store.set_flag("last_duty_audit_started_at", str(ts))
    capacity_incident = store.open_landing_capacity_incident()
    items_before = {item.item: item for item in store.list_items()}
    pauses_before = {row.item: pause for row in items_before.values()
                     if (pause := spec_pause(store, row, as_of=ts)) is not None}
    runs_before: dict[str, set[str]] = {}
    for run in store.list_active_runs():
        runs_before.setdefault(run["item"], set()).add(run["run_id"])
    reviewed_revisions = {}
    if recovery is None and multipart is None:
        context, reviewed_revisions = duty_route_context(store, cfg.repo_root)
        prompt = build_duty_prompt(cfg, trigger_reason=trigger_reason) + "\n" + context
    t0 = time.time()
    usage = UsageMetrics()

    def finish(payload, *, promoted=False):
        with store.review_application():
            wakeup = store._conn.execute(
                "SELECT 1 FROM factory_flags WHERE key='last_duty_audit_at' AND value='0' AND updated_at>=?",
                (wall_start,),
            ).fetchone()
            # A completion delayed past a newer claim must not overwrite the newer result.
            current = duty_owner.is_current(store, token)
            if current:
                store.set_flag("last_duty_audit_json", json.dumps(payload, sort_keys=True))
            if promoted:
                # A landed repair always wakes Duty again, even when its result is stale.
                store.set_flag("last_duty_audit_at", "0")
            elif current and payload.get("action") in {SELF_REPAIR_DEFERRED, CONFIG_RELOAD_DEFERRED}:
                store.set_flag("last_duty_audit_at", "0")
            elif current and not wakeup:
                store.set_flag("last_duty_audit_at", str(ts))
            duty_owner.release_tx(store, token)

    try:
        if multipart is not None:
            result = recover_multipart_review(dispatcher, *multipart, quotas=quotas, now=ts)
            payload = {
                "at": ts, "trigger": trigger_reason, "action": "recover_multipart_review",
                "multipart_recovery": result,
            }
            finish(payload)
            return payload
        elif recovery is not None:
            (item, event_id, review_id, ruling_id), guidance, diagnosed_revision = recovery
            reviewed_revisions[(item, event_id, review_id, ruling_id)] = diagnosed_revision
            decision = DutyDecision(
                action="route_flat_replacement",
                diagnosis=f"Resuming the saved flat replacement route for {item}.",
                evidence=f"Inbox #{event_id}, review #{review_id}, Chair ruling #{ruling_id}",
                fix_scope=guidance,
                item=item,
                flat_replacement=(event_id, review_id, ruling_id),
                duty_pool="factory",
                duty_model="route-recovery",
            )
        elif audit_fn is not None:
            raw_out = audit_fn(trigger_reason, prompt)
            unwrapped, usage = unwrap_cli_output_and_usage(
                raw_out,
                pool="injected-duty",
                model="duty",
                cards=cfg.model_cards,
            )
            decision = parse_duty_json(unwrapped)
        else:
            sel = select_frontier_duty_arm(cfg, store=store, quotas=quotas, now=ts)
            if sel is None:
                raise RuntimeError("No available frontier model can diagnose the idle Factory")
            d_dir = cfg.effective_runs_dir / f"duty-audit-{int(ts)}"
            d_dir.mkdir(parents=True, exist_ok=True)
            p_path = d_dir / "duty_prompt.md"
            p_path.write_text(prompt, encoding="utf-8")
            git_common = str(cfg.repo_root / ".git")
            codex_log: list[str] = []
            d_pool, d_model, d_eff, raw_out = _invoke_one_cli_reviewer(
                review_stage="diagnosis",
                selected=sel,
                run_dir=d_dir,
                prompt_path=p_path,
                worktree_path=cfg.repo_root,
                git_common=git_common,
                run_id=f"duty-audit-{int(ts)}",
                item_id="_fleet",
                suffix="_duty",
                config=cfg,
                store=store,
                router=router,
                quotas=quotas,
                now=ts,
                codex_log=codex_log,
            )
            codex_sdir = cfg.pools["codex"].session_dir if "codex" in cfg.pools else None
            unwrapped, usage = unwrap_cli_output_and_usage(
                raw_out,
                log_text="".join(codex_log),
                pool=d_pool,
                model=d_model,
                cards=cfg.model_cards,
                codex_session_dir=codex_sdir,
                started_at=t0,
            )
            decision = parse_duty_json(
                unwrapped,
                duty_pool=d_pool,
                duty_model=d_model,
                duty_effort=d_eff,
            )
    except StaleConfigurationError as exc:
        err_payload = {
            "at": ts,
            "trigger": trigger_reason,
            "action": CONFIG_RELOAD_DEFERRED,
            "diagnosis": f"Duty Officer deferred until configuration reload: {exc}",
            "evidence": "",
        }
        finish(err_payload)
        return err_payload
    except Exception as exc:
        err_payload = {
            "at": ts,
            "trigger": trigger_reason,
            "action": "audit_error",
            "diagnosis": f"Duty Officer audit failed: {exc}",
            "evidence": "",
        }
        finish(err_payload)
        return err_payload

    dur = max(0.1, time.time() - t0)
    applied_note = ""
    applied_action = decision.action
    external_host_bug = decision.action == "flag_factory_bug" and _is_external_to_factory_repo(decision.fix_scope)

    self_repair_result: dict[str, Any] | None = None
    if not duty_owner.is_current(store, token):
        # A newer audit took the slot during this diagnosis; applying it could act on stale evidence.
        applied_action = "audit_superseded"
        applied_note = "A newer Duty audit owns the slot; this diagnosis was discarded"
    elif decision.action == "enqueue_master_fix":
        existing = store.get_item(decision.item)
        if existing is None:
            try:
                spec = validate_acceptance_spec(decision.spec_text, approved_by="duty-officer")
            except Exception as spec_exc:
                applied_action = "audit_error"
                applied_note = f"Invalid enqueue_master_fix spec for {decision.item}: {spec_exc}"
            else:
                store.upsert_item(
                    decision.item,
                    decision.title or f"Master repair: {decision.item}",
                    tier=1,
                    task_class=decision.task_class,
                    pipeline_stage="build",
                    requires_spec=True,
                    on_milestone=False,
                    max_rounds=cfg.max_rounds_off_milestone,
                    now=ts,
                )
                store.attach_spec(spec, now=ts)
                applied_note = f"Enqueued Tier-1 repair {decision.item}"
        else:
            applied_note = f"Repair item {decision.item} already exists (status={existing.status})"

    elif decision.action == "route_flat_replacement":
        from .flat_split import route

        try:
            patches = route(
                dispatcher,
                decision.item,
                *decision.flat_replacement,
                quotas=quotas,
                diagnosed_revision=(reviewed_revisions.get((decision.item, *decision.flat_replacement))
                                   if decision.fix_scope.strip() else None),
                guidance=(decision.fix_scope if recovery is not None else decision.fix_scope or decision.diagnosis).strip(),
            )
            applied_note = f"Reviewed flat replacement queued: {', '.join(patches)}"
        except StaleConfigurationError as exc:
            applied_action = CONFIG_RELOAD_DEFERRED
            applied_note = f"Flat replacement for {decision.item} deferred until configuration reload: {exc}"
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
            applied_action = "flat_replacement_deferred"
            applied_note = f"Flat replacement for {decision.item} deferred: {exc}"

    elif decision.action == "pause_and_flag_item":
        paused, applied_note = _pause_audited_item(dispatcher, decision, items_before, runs_before, now=now)
        if not paused:
            applied_action = "pause_deferred"

    elif decision.action == "retry_gap_recovery" and decision.gap_id is not None:
        from . import gap_recovery_state

        note = (decision.fix_scope or decision.diagnosis or "Duty Officer diagnosed restart").strip()
        try:
            gap_recovery_state.restart(store, decision.gap_id, note, now=ts, source="duty_officer")
            applied_note = f"Restarted gap_id={decision.gap_id} recovery into drafting"
        except (KeyError, ValueError) as exc:
            applied_note = f"Refused restart of gap_id={decision.gap_id}: {exc}"
            store.add_inbox_event(category="factory_plumbing", item="_fleet",
                summary=f"Duty Officer restart of gap {decision.gap_id} refused: {exc}",
                detail=note, push_notify=False, now=ts)

    elif external_host_bug and capacity_incident is not None and "cargo_log_archive_dir" in decision.fix_scope:
        incident_id = capacity_incident["id"]
        notice_id = store.notify_landing_capacity_host(incident_id, detail=decision.fix_scope, now=ts)
        applied_note = (f"Landing capacity incident #{incident_id} routed to Needs You (#{notice_id})"
                        if notice_id is not None else f"Landing capacity incident #{incident_id} already closed")

    elif decision.action == "flag_factory_bug":
        applied_note = f"[Factory Bug] {decision.diagnosis}"
        summary_txt = f"Duty Officer flagged Factory bug ({trigger_reason}): {decision.diagnosis[:140]}"
        detail_txt = f"{decision.diagnosis}\n\nFix scope: {decision.fix_scope}\n\nEvidence: {decision.evidence}".strip()
        recent_events = store.list_inbox_events(unresolved_only=True)
        existing_ev = next(
            (
                ev for ev in recent_events
                if str(ev.get("category") or "") in {"factory_plumbing", "needs_you"}
                and str(ev.get("item") or "") == "_fleet"
                and str(ev.get("summary") or "") == summary_txt
                and str(ev.get("detail") or "") == detail_txt
            ),
            None,
        )
        event_id: int | None = int(existing_ev["id"]) if existing_ev is not None else None
        if existing_ev is None:
            # Internal repair evidence belongs to Factory plumbing, not owner approval.
            event_id = store.add_inbox_event(
                category="factory_plumbing",
                item="_fleet",
                summary=summary_txt,
                detail=detail_txt,
                push_notify=False,
                now=ts,
            )

        # Autonomously attempt bounded Factory self-repair (up to MAX_SELF_REPAIR_ATTEMPTS)
        # when the bug is inside the Factory repo and an execution path is available.
        _target_for_key = store.get_item(decision.item) if decision.item and decision.item != "_fleet" else None
        _latest_rev = store.latest_review_for_item(decision.item) if _target_for_key is not None else None
        bug_key = _duty_bug_key(
            decision.diagnosis,
            decision.fix_scope,
            item=decision.item,
            trigger=trigger_reason,
            item_round=_target_for_key.round_count if _target_for_key is not None else None,
            evidence_id=int(_latest_rev["id"]) if _latest_rev is not None else None,
        )
        exception_summary = f"Duty Officer automatic repair cannot continue ({bug_key})"

        def resolve_exception_notices(resolution="Factory repair successfully promoted"):
            for notice in store.list_inbox_events(unresolved_only=True):
                if notice["summary"] == exception_summary:
                    store.resolve_inbox_event(notice["id"], resolution)

        if external_host_bug:
            applied_note = f"[External Host Bug — outside factory repo] {decision.diagnosis}"
        elif self_repair_fn is not None or (audit_fn is None and bool(cfg.reviewer_commands)):
            from .self_repair import MAX_SELF_REPAIR_ATTEMPTS, execute_factory_self_repair

            prior_rows = store._conn.execute(
                "SELECT status, commit_sha, review_notes, error FROM self_repairs WHERE retro_id=? ORDER BY attempt ASC",
                (bug_key,),
            ).fetchall()
            already_handled = any(str(r["status"]) in {"landed", "staged"} for r in prior_rows)
            attempts_so_far = len(prior_rows)
            if already_handled:
                if any(r["status"] == "landed" for r in prior_rows):
                    resolve_exception_notices()
                applied_note = f"[Factory Bug already self-repaired or staged ({bug_key})] {decision.diagnosis}"
            elif attempts_so_far < MAX_SELF_REPAIR_ATTEMPTS:
                from .split_review import factory_promotion_claim
                from .split_review_handoff import track_incident

                retro_record = {
                    "retro_id": bug_key,
                    "item": decision.item or "_fleet",
                    "pattern_key": bug_key,
                    "disposition_note": decision.fix_scope or decision.diagnosis,
                    "whys_json": json.dumps([decision.diagnosis, decision.evidence or f"Trigger: {trigger_reason}"]),
                    "actions_json": json.dumps([
                        {"category": "prevention", "description": decision.fix_scope or decision.diagnosis}
                    ]),
                }
                attempts_used = attempts_so_far
                repair_target = _target_for_key
                named_target = bool(decision.item and decision.item != "_fleet")
                repair_pin = (repair_target.spec_sha256, repair_target.round_count) if repair_target else None
                feedback = [f"Prior attempt {i}: {r['status']}; review: {r['review_notes']}; error: {r['error']}"
                            for i, r in enumerate(prior_rows, 1)]
                try:
                    with factory_promotion_claim(
                        dispatcher, enabled=cfg.self_repair_auto_merge or self_repair_fn is not None,
                        target_item=decision.item,
                    ) as (allowed, review_target):
                        if allowed:
                            # Retry within the existing owner and promotion claim. No new audit,
                            # trigger identity, or cooldown separates the bounded attempts.
                            while attempts_used < MAX_SELF_REPAIR_ATTEMPTS:
                                cfg.ensure_current_source()
                                current = store.get_item(decision.item) if named_target else None
                                current_pin = (current.spec_sha256, current.round_count) if current else None
                                if not duty_owner.is_current(store, token):
                                    raise RuntimeError("Repair owner was superseded before the next attempt")
                                if current_pin != repair_pin:
                                    raise RuntimeError("Repair target spec or round changed before the next attempt")
                                if dispatcher.is_sleep_active():
                                    raise RuntimeError("Repair continuation stopped by deliberate sleep")
                                brief = dict(retro_record)
                                if feedback:
                                    brief["disposition_note"] += "\nAddress prior attempt findings:\n" + "\n".join(feedback)
                                attempts_used += 1
                                if self_repair_fn is not None:
                                    self_repair_result = self_repair_fn(cfg, store, brief)
                                else:
                                    self_repair_result = execute_factory_self_repair(
                                        cfg, store, brief,
                                        quotas=quotas if attempts_used == attempts_so_far + 1 else None,
                                        now=ts if attempts_used == attempts_so_far + 1 else time.time(),
                                    )
                                status = str((self_repair_result or {}).get("status") or "failed")
                                if status in {"landed", "staged", "escalated"}:
                                    break
                                feedback.append(
                                    f"Prior attempt {attempts_used}: {status}; review: "
                                    f"{(self_repair_result or {}).get('review_notes', '')}; error: "
                                    f"{(self_repair_result or {}).get('error', '')}")
                            if (review_target is not None and event_id is not None
                                    and (self_repair_result or {}).get("status") == "landed"):
                                track_incident(store, review_target, event_id=event_id)
                except Exception as exc:
                    if duty_owner.is_current(store, token) and not any(
                            e["summary"] == exception_summary for e in store.list_inbox_events(unresolved_only=True)):
                        store.add_inbox_event(category="needs_you", item="_fleet", summary=exception_summary,
                                              detail=f"{detail_txt}\n\n{exc}", push_notify=True, now=time.time())
                    raise
                r_status = str((self_repair_result or {}).get("status") or "failed")
                r_sha = str((self_repair_result or {}).get("commit_sha") or "")[:12]
                r_err = str((self_repair_result or {}).get("error") or "")[:240]
                if not allowed:
                    applied_action = SELF_REPAIR_DEFERRED
                    applied_note = "Factory self-repair deferred until split review releases its claim"
                elif r_status == "landed":
                    resolve_exception_notices()
                    target_row = store.get_item(decision.item) if decision.item and decision.item != "_fleet" else None
                    if review_target is not None:
                        applied_note = f"[Factory Bug -> Self-Repair Promoted {r_sha}, awaiting review handoff] {decision.diagnosis}"
                    elif target_row is not None and target_row.status not in {"landed", "running", "reviewing"}:
                        from .retrospective_split import get_slice
                        from .self_repair import record_pending_recovery

                        needs_flat = bool(
                            get_slice(store, target_row.item) is not None
                            and target_row.status == "paused_diagnosis"
                        )
                        applied_note = f"[Factory Bug -> Self-Repair Promoted {r_sha}, awaiting live recovery of {target_row.item}] {decision.diagnosis}"
                        record_pending_recovery(
                            store,
                            repair_id=str((self_repair_result or {}).get("repair_id") or bug_key),
                            event_id=event_id,
                            item=target_row.item,
                            baseline_status=target_row.status,
                            commit_sha=r_sha or bug_key,
                            requires_flat_patches=needs_flat,
                            now=time.time(),
                        )
                    else:
                        applied_note = f"[Factory Bug -> Self-Repair Landed {r_sha}] {decision.diagnosis}"
                        if event_id is not None:
                            store.resolve_inbox_event(event_id, f"duty_self_repair_landed:{r_sha or bug_key}", now=time.time())
                elif r_status == "staged":
                    applied_note = f"[Factory Bug -> Self-Repair Staged {r_sha} for promotion] {decision.diagnosis}"
                    with store.review_application():
                        resolve_exception_notices("Superseded by staged repair awaiting promotion")
                        store.add_inbox_event(
                            category="needs_you",
                            item="_fleet",
                            summary=f"Duty Officer staged Factory self-repair ({r_sha}) for promotion: {decision.diagnosis[:110]}",
                            detail=f"{detail_txt}\n\nSelf-repair staged (not auto-merged).\n{r_err}",
                            push_notify=True,
                            now=ts,
                        )
                else:
                    new_attempts = attempts_used
                    if new_attempts >= MAX_SELF_REPAIR_ATTEMPTS or r_status == "escalated":
                        applied_note = f"[Factory Bug -> Self-Repair Escalated ({new_attempts} attempts)] {decision.diagnosis}"
                        with store.review_application():
                            resolve_exception_notices("Superseded by exhausted automatic repair")
                            store.add_inbox_event(
                                category="needs_you",
                                item="_fleet",
                                summary=f"Duty Officer Factory self-repair failed ({new_attempts} attempts): {decision.diagnosis[:120]}",
                                detail=f"{detail_txt}\n\nSelf-repair status: {r_status}\nError: {r_err}",
                                push_notify=True,
                                now=ts,
                            )
                    else:
                        applied_note = f"[Factory Bug -> Self-Repair Attempt {new_attempts} failed ({r_status}): {r_err}] {decision.diagnosis}"

    elif decision.action == "escalate_to_doug":
        from .proxy import adjudicate_escalation_via_proxy
        from .state import WorkItemRow

        target_row = store.get_item(decision.item) if decision.item else None
        if target_row is None:
            target_row = WorkItemRow(
                item="_fleet",
                title="Factory Duty Officer Audit",
                tier=1,
                task_class="diagnosis",
                requires_spec=False,
                on_milestone=False,
                status="running",
                spec_text="Whole-factory shipping and health audit.",
                spec_sha256=None,
                allowed_languages=(),
                spec_approved_by="system",
                spec_approved_at=None,
                round_count=1,
                max_rounds=4,
                cap_lifted=False,
                consecutive_failures=1,
                last_failure_sig="duty_audit",
                diagnosis_note=decision.diagnosis,
                park_reason=None,
                branch_ref=None,
                head_sha=None,
            )
        candidates = {item: pause for item, pause in pauses_before.items() if item in decision.target_items}
        p_dec = adjudicate_escalation_via_proxy(
            config=cfg,
            store=store,
            router=router,
            quotas=quotas,
            item=target_row,
            run_id=None,
            source_role="duty_officer",
            defer_publication=True,
            resume_candidates={item: pause.description for item, pause in candidates.items()},
            question=decision.question_for_doug,
            recommendation=decision.recommendation or decision.diagnosis,
            now=ts,
        )
        applied, applied_note = _apply_audited_escalation(
            dispatcher, decision, p_dec, items_before, runs_before,
            pauses_before=candidates, audit_token=token, now=now)
        if not applied:
            applied_action = "escalation_deferred"

    else:
        applied_note = "Factory healthy"

    store.record_steward_action(
        item=decision.item if decision.action == "pause_and_flag_item" and decision.item else "_fleet",
        run_id=None,
        incident_kind="duty_audit",
        steward_pool=decision.duty_pool,
        steward_model=decision.duty_model,
        steward_effort=decision.duty_effort,
        action=applied_action,
        diagnosis=(f"{applied_note}. {decision.diagnosis}"
                   if decision.action == "pause_and_flag_item" else decision.diagnosis),
        fix_scope=decision.fix_scope or decision.recommendation or applied_note,
        duration_sec=dur,
        input_tokens=usage.uncached_input_tokens,
        cached_tokens=usage.cached_tokens,
        output_tokens=usage.output_tokens,
        est_cost_usd=usage.est_cost_usd,
        cost_reliable=usage.cost_reliable,
        now=ts,
    )

    result_payload = {
        "at": ts,
        "trigger": trigger_reason,
        "action": applied_action,
        "model": f"{decision.duty_pool}:{decision.duty_model}",
        "diagnosis": decision.diagnosis,
        "evidence": decision.evidence,
        "fix_scope": decision.fix_scope,
        "item": decision.item,
        "question_for_doug": decision.question_for_doug,
        "recommendation": decision.recommendation,
        "applied_note": applied_note,
        "self_repair": self_repair_result,
    }
    finish(result_payload, promoted=(self_repair_result or {}).get("status") == "landed")
    return result_payload
