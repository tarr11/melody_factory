"""Release exactly the specification pause answered by a fleet Product Proxy ruling."""

from __future__ import annotations

from dataclasses import asdict, dataclass
import json
import time

from .chair import chair_spec_identity
from .retrospective import open_pause_alert, pause_detail, retrospective_note
from .reviewed_handoffs import admission_allowed, digest
from .spec import SpecValidationError, validate_acceptance_spec
from .state import FactoryStore, WorkItemRow, proxy_item_ids


@dataclass(frozen=True)
class SpecPause:
    run_id: str
    run_status: str
    round_number: int
    alert_id: int
    plumbing_id: int | None
    fingerprint: str
    description: str


def spec_pause(store: FactoryStore, row: WorkItemRow, *, as_of: float) -> SpecPause | None:
    """Match the current run, retrospective and optional Steward hold to their original notices."""
    if row.status != "paused_diagnosis" or row.updated_at > as_of:
        return None
    query = store._conn.execute
    retro = query("SELECT * FROM retrospectives WHERE item=? ORDER BY created_at DESC, rowid DESC LIMIT 1",
                  (row.item,)).fetchone()
    if not retro or retro["status"] != "concluded" or retro["disposition"] != "spec_conflict":
        return None
    run = query("SELECT * FROM runs WHERE item=? ORDER BY started_at DESC, rowid DESC LIMIT 1",
                (row.item,)).fetchone()
    # The worker refunds immediate sign-in failures. Reclassifying a finished
    # failure later leaves its charged round and the original retrospective intact.
    if (not run or run["run_id"] != retro["run_id"] or run["status"] not in {"failed", "auth_failed"}
            or run["worktree_slug"] != row.item.lower().replace(".", "-") or run["stage"] != row.pipeline_stage
            or run["round_number"] != retro["round_number"] or run["round_number"] < 1
            or not (run["round_number"] == row.round_count
                    or (run["status"] == "auth_failed" and run["round_number"] == row.round_count + 1))
            or run["ended_at"] is None or (row.spec_changed_at or 0) > run["started_at"]
            or not run["started_at"] <= run["ended_at"] <= retro["created_at"] <= row.updated_at):
        return None

    events = query("SELECT * FROM inbox_events WHERE item=? AND resolved=0 "
                   "AND category IN ('needs_you','factory_plumbing') ORDER BY id", (row.item,)).fetchall()
    if (len(events) != (2 if row.park_reason else 1)
            or any(e["proxy_decision_id"] is not None or e["created_at"] > as_of for e in events)):
        return None
    alert = events[0]
    try:
        whys = json.loads(retro["whys_json"])
    except (ValueError, TypeError):
        return None
    if (alert["id"] != open_pause_alert(store, retro) or not isinstance(whys, list)
            or alert["summary"] != f"Retrospective stopped retries (spec_conflict): {retro['pattern_key']}"
            or alert["detail"] != pause_detail(retro["root_cause_class"], retro["disposition_note"], whys)):
        return None

    action = None
    if row.park_reason:
        actions = store.list_steward_actions(item=row.item, limit=1)
        if not actions:
            return None
        action, notice = actions[0], events[1]
        diagnosis, fix = action["diagnosis"], action["fix_scope"]
        note = f"[Steward] {diagnosis}" + (f" | fix: {fix}" if fix else "")
        if (action["action"] != "flag_factory_bug" or action["incident_kind"] != "paused_diagnosis"
                or action["run_id"] != run["run_id"] or row.park_reason != f"[Factory Plumbing] {diagnosis}"
                or row.diagnosis_note != note or notice["category"] != "factory_plumbing"
                or notice["summary"] != f"Factory plumbing issue: {diagnosis}" or notice["detail"] != f"Fix scope: {fix}"
                or not alert["created_at"] <= row.updated_at <= notice["created_at"] <= action["created_at"] <= as_of):
            return None
    elif (row.updated_at > alert["created_at"] or row.diagnosis_note != retrospective_note(
            retro["retro_id"], retro["root_cause_class"], retro["pattern_key"],
            retro["disposition"], retro["disposition_note"])[:4000]):
        return None

    fingerprint = digest([asdict(row), dict(run), dict(retro), action, [dict(e) for e in events]])
    description = "\n".join(f"#{e['id']} {e['summary']}\n{e['detail']}" for e in events)
    return SpecPause(run["run_id"], run["status"], run["round_number"], alert["id"],
                     events[1]["id"] if action else None, fingerprint, description)


def _authorized(decision: dict, item: str, pause: SpecPause) -> bool:
    if decision["resume_pauses_json"] is None:
        # One pre-protocol instruction, identified by the incident's immutable IDs. Never infer
        # permission from the wording of a question, recommendation or multi-target amendment.
        return (decision["id"] == 99 and item == "target-foundationdb-score"
                and pause.run_status == "auth_failed" and pause.round_number == 1
                and pause.run_id in {"325ca8c2", f"run-{item}-r1-325ca8c2"}
                and (pause.alert_id, pause.plumbing_id) == (1118, 1119))
    instructions = json.loads(decision["resume_pauses_json"])
    return isinstance(instructions, dict) and instructions.get(item) == pause.fingerprint


def _owner_hold(store: FactoryStore, decision: dict, ruling: dict | None) -> bool:
    # Some publishers park without an inbox event. A later ruling can
    # replace that question, but never resolve a linked open alert.
    resolved, = store._conn.execute(
        "SELECT MIN(resolved) FROM inbox_events WHERE category='needs_you' AND proxy_decision_id=?",
        (decision["id"],)).fetchone()
    if resolved is not None:
        return not resolved
    if not ruling or decision["created_at"] >= ruling["created_at"]:
        return True
    return store._conn.execute(
        "SELECT 1 FROM work_items WHERE item=? AND status='parked_for_doug' AND park_reason=?",
        (decision["item"], decision["decision_made"])).fetchone() is not None


def _current_ruling(store: FactoryStore, item: str, now: float) -> dict | None:
    """Only published rulings compete. An outstanding owner question takes precedence."""
    ruling = None
    for decision, _ in store._applicable_proxy_decisions(item, include_parked=True):
        if decision["status"] == "parked_for_doug":
            if _owner_hold(store, decision, ruling):
                return None
            continue
        if ruling is not None:
            # Proxy rows are ordered by ID, but a slow audit may have started
            # before a concurrently published ruling or an in-place override.
            if (decision["overridden_at"] or decision["created_at"]) >= ruling["created_at"]:
                return None
            continue
        if (decision["item"] != "_fleet" or decision["source_role"] != "duty_officer" or decision["run_id"]
                or decision["status"] != "proxy_decided" or (decision["reserved_reason"] or "").strip()
                or decision["doug_override"] or decision["overridden_at"] is not None
                or not decision["decision_made"].strip() or decision["created_at"] > now
                or item not in proxy_item_ids(json.loads(decision["target_items_json"] or "[]"))):
            return None
        ruling = decision
    return ruling


def _chair_hold(store: FactoryStore, row: WorkItemRow) -> bool:
    stage = "design_review" if row.pipeline_stage == "design" else "diff_review"
    chair = store._conn.execute(
        "SELECT final_verdict FROM chair_rulings WHERE item=? AND stage=? AND spec_sha256=? "
        "ORDER BY id DESC LIMIT 1", (row.item, stage, chair_spec_identity(row))).fetchone()
    return bool(chair and chair[0] == "hold")


def _resume(store: FactoryStore, item: str, now: float) -> bool:
    row = store.get_item(item)
    if (not row or row.status != "paused_diagnosis" or row.review_verdict == "approve" or row.hold_landing
            or (not row.on_milestone and row.round_count >= row.max_rounds)
            or store.get_flag("global_hold") == "1" or not admission_allowed(store, item, landing=False)):
        return False
    if row.requires_spec:
        try:
            spec = validate_acceptance_spec(row.spec_text or "", approved_by=row.spec_approved_by,
                                            design_text=row.design_text)
        except SpecValidationError:
            return False
        if (not spec.approved_by or spec.item != item or spec.spec_sha256 != row.spec_sha256
                or spec.allowed_languages != row.allowed_languages):
            return False
    query = store._conn.execute
    slug = item.lower().replace(".", "-")
    if (_chair_hold(store, row)
            or query("SELECT 1 FROM worktree_locks WHERE item=? OR worktree_slug=?", (item, slug)).fetchone()
            or query("SELECT 1 FROM runs WHERE (item=? OR worktree_slug=?) AND "
                     "(status IN ('running','reviewing') OR ended_at IS NULL)", (item, slug)).fetchone()):
        return False

    try:
        decision = _current_ruling(store, item, now)
        if (not decision or store.recovery_stop(item) is not None
                or query("SELECT 1 FROM proxy_resumptions WHERE decision_id=? AND item=?",
                         (decision["id"], item)).fetchone()):
            return False
        pause = spec_pause(store, row, as_of=decision["created_at"])
        if not pause or not _authorized(decision, item, pause):
            return False
    except (ValueError, TypeError):
        return False  # Malformed stored scopes or instructions grant no authority.

    note = f"[Fleet Proxy #{decision['id']}] Resumed after {pause.run_id} under the binding scope ruling."
    if not store.update_item_state(item, status="queued", park_reason=None, diagnosis_note=note, now=now):
        return False
    for event_id in (pause.alert_id, pause.plumbing_id):
        if event_id is not None:
            store.resolve_inbox_event(event_id, f"fleet_proxy_resume:{decision['id']}", now=now)
    query("INSERT INTO proxy_resumptions(decision_id,item,run_id,spec_sha256,alert_id,plumbing_id,applied_at) "
          "VALUES (?,?,?,?,?,?,?)", (decision["id"], item, pause.run_id, row.spec_sha256, pause.alert_id,
                                      pause.plumbing_id, now))
    return True


def reconcile_fleet_resumptions(store: FactoryStore, *, now: float | None = None) -> list[str]:
    """Retry published instructions at dispatch, rechecking all evidence under the write lock."""
    ts = time.time() if now is None else now
    candidates = store._conn.execute(
        "SELECT item FROM work_items WHERE status='paused_diagnosis' AND item IN "
        "(SELECT item FROM inbox_events WHERE category='needs_you' AND resolved=0 "
        "AND summary LIKE 'Retrospective stopped retries (spec_conflict): %') ORDER BY item"
    ).fetchall()
    resumed = []
    for (item,) in candidates:
        with store.review_application():
            if _resume(store, item, ts):
                resumed.append(item)
    return resumed


class ResumptionHeld(ValueError):
    """Dispatch lost authorization while waiting for capacity or retrying setup."""


def recovery_source(store: FactoryStore, row: WorkItemRow, slug: str) -> str | None:
    """Keep the original ref until a worker reaches a substantive outcome on this generation."""
    source = store._conn.execute(
        """SELECT r.run_id, p.decision_id, p.applied_at
           FROM proxy_resumptions p JOIN runs r ON r.run_id=p.run_id AND r.item=p.item
           WHERE p.item=? AND p.spec_sha256 IS ? AND r.stage=? AND r.worktree_slug=?
             AND NOT EXISTS (SELECT 1 FROM runs later WHERE later.item=p.item
                AND (later.started_at, later.rowid) > (r.started_at, r.rowid)
                AND later.status NOT IN ('auth_failed','quota_exhausted','stopped')
                AND COALESCE(later.failure_class,'') NOT IN ('worker_quota_429','worker_infra'))
           ORDER BY p.decision_id DESC LIMIT 1""", (row.item, row.spec_sha256, row.pipeline_stage, slug),
    ).fetchone()
    if not source:
        return None
    # A receipt protects the edits across restarts. It cannot overrule an
    # intervening owner question or authorize a launch under a different ruling.
    try:
        decision = _current_ruling(store, row.item, source["applied_at"])
    except (ValueError, TypeError) as exc:
        raise ResumptionHeld(f"Invalid Proxy scope for {row.item}") from exc
    if (not decision or decision["id"] != source["decision_id"] or row.hold_landing or row.park_reason
            or store.get_flag("global_hold") == "1" or not admission_allowed(store, row.item, landing=False)
            or _chair_hold(store, row) or store._conn.execute(
                "SELECT 1 FROM inbox_events WHERE item=? AND category='needs_you' AND resolved=0",
                (row.item,)).fetchone()):
        raise ResumptionHeld(f"Fleet resumption of {row.item} is no longer authorized")
    return source["run_id"]
