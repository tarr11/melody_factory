"""Hand an installed flat patch revision to dispatch ahead of late diagnosis of the failure it repairs."""

import json
import time

from .flat_split import (
    _approval_recorded, _approved_receipt, _installed_patch_pins, _paused_slice, _row, installed_spec_sha,
    seals_current,
)
from .retrospective import is_pause_summary, retrospective_note
from .retrospective_split import dispatch_base, get_slice
from .reviewed_handoffs import digest
from .self_repair import ensure_recovery_table
from .spec import verify_untouched_spec

_RESTORED_PREFIX = "flat_patch_recovery_restored:"


def _installed(store, item):
    return store._conn.execute(
        "SELECT f.position, f.target, p.* FROM flat_split_patches f JOIN flat_split_plans p ON p.item=f.target "
        "WHERE f.item=?", (item,),
    ).fetchone()


def covering_revision(store, repo, run):
    """Return (payload, receipt) for the approved revision that still answers this exact failed run.

    That failure then has its recovery disposition. Holds and idleness matter only when restoring the queue.
    """
    row = store._conn.execute(
        "SELECT * FROM flat_split_patch_revisions WHERE item=? AND rejected_head=?", (run["item"], run["head_sha"]),
    ).fetchone()
    if not row:
        return None
    try:
        payload, review = (json.loads(row[key]) for key in ("payload_json", "review_json"))
        receipt = _approved_receipt(payload, review)
        pins = payload["pins"]
        item, plan = pins["item"], pins["installed_patch"]
        source = _row(store, "SELECT * FROM reviews WHERE id=?", pins["review"])
        ruling = _row(store, "SELECT * FROM chair_rulings WHERE id=?", pins["ruling"])
        event = _row(store, "SELECT * FROM inbox_events WHERE id=?", pins["event"])
        # Installation resolves an open decision event. A code-only resolution was already part of the pins.
        unresolved = dict(event, resolved=0, resolution=None, resolved_at=None)
        latest = store.latest_review_for_item(item)
        rulings = store.list_chair_rulings(run_id=run["run_id"], limit=1)
        installed = _installed(store, item)
        sealed = ((item, installed_spec_sha(payload)), (pins["outer_item"], pins["outer_spec"]),
                  (plan["target"], plan["target_spec"]))
        for name, spec_sha in sealed:
            current = store.get_item(name)
            if not current or not current.spec_approved_by or current.spec_sha256 != spec_sha:
                return None
            verify_untouched_spec(spec_sha, current.spec_text or "")
        if (
            (row["event_id"], item) != (pins["event"], run["item"])
            or not _approval_recorded(store, pins, receipt, row["payload_json"], row["review_json"])
            or (run["status"], run["base_sha"], run["head_sha"])
            != ("failed", pins["rejected_base"], pins["rejected_head"])
            or source["run_id"] != run["run_id"] or source["diff_sha256"] != pins["rejected_diff"]
            or not latest or latest["id"] != source["id"]
            or not rulings or rulings[0]["id"] != ruling["id"]
            or pins["evidence"] not in {digest([seen, source, ruling]) for seen in (event, unresolved)}
            or list(store.get_item(item).depends_on) != pins["prerequisites"]
            or not installed or not seals_current(store, plan["target"])
            or (installed["target"], installed["position"], digest(json.loads(installed["review_json"])))
            != (plan["target"], plan["position"], plan["approval"])
            or payload["base"] != dispatch_base(store, repo, get_slice(store, item))
        ):
            return None
    except (KeyError, TypeError, ValueError):
        return None
    return payload, receipt


def _restore_attempt(store, repo, item, now):
    """Validate and requeue inside the caller's write transaction. Raise ValueError to leave the pause."""
    run = store._conn.execute(
        "SELECT * FROM runs WHERE item=? ORDER BY started_at DESC, rowid DESC LIMIT 1", (item,),
    ).fetchone()
    covered = run and covering_revision(store, repo, dict(run))
    if not covered:
        raise ValueError("No current revision covers the latest run")
    payload, receipt = covered
    pins = payload["pins"]
    target, outer, _ = _paused_slice(store, item)
    # Rechecks the held plan target, admission, and the absence of a lock or active run.
    held = _installed_patch_pins(store, target, outer, _installed(store, item))
    if {**held, "paused_at": None} != {**pins["installed_patch"], "paused_at": None}:
        raise ValueError("The installed patch's holds changed")
    if store._conn.execute("SELECT 1 FROM worktree_locks WHERE worktree_slug=?", (run["worktree_slug"],)).fetchone():
        raise ValueError("The patch worktree is locked")
    # Installation cleared these fields and left the next attempt unused.
    cleared = (target.consecutive_failures, target.park_reason, target.branch_ref, target.head_sha,
               target.review_verdict)
    if (cleared != (0, None, None, None, None) or target.round_count != run["round_number"]
            or not (target.on_milestone or target.round_count < target.max_rounds)
            or (pins.get("checkpoint") and target.max_rounds != target.round_count + 1)):
        raise ValueError("The revision's authorized attempt is not unused")
    retro = store._conn.execute(
        "SELECT * FROM retrospectives WHERE run_id=? AND status='concluded'", (run["run_id"],),
    ).fetchone()
    if not retro or not (target.diagnosis_note or "").startswith(retrospective_note(
            retro["retro_id"], retro["root_cause_class"], retro["pattern_key"], retro["disposition"],
            retro["disposition_note"])):
        raise ValueError("The current pause does not come from this run's retrospective")
    questions = store._conn.execute(
        """SELECT e.id, e.summary FROM inbox_events e JOIN flat_split_patch_revisions r ON r.item=e.item
           WHERE r.event_id=? AND e.category='needs_you' AND e.resolved=0 AND e.created_at>=r.installed_at""",
        (pins["event"],),
    ).fetchall()
    if len(questions) != 1 or not is_pause_summary(
            questions[0]["summary"], retro["disposition"], retro["pattern_key"]):
        raise ValueError("The retrospective pause was answered or another hold intervened")
    key = f"{_RESTORED_PREFIX}{pins['event']}"
    if store.get_flag(key):
        raise ValueError("This revision was already restored once")
    evidence = (f"superseded_by_flat_patch_revision: inbox #{pins['event']}, receipt {receipt}, run {run['run_id']}, "
                f"review #{pins['review']}, ruling #{pins['ruling']}, base {payload['base']}, "
                f"head {pins['rejected_head']}")
    store.update_item_state(item, status="queued", now=now, diagnosis_note=(
        f"Reviewed flat patch revision {receipt} for inbox #{pins['event']}. "
        f"Restored after {retro['retro_id']} paused its unused attempt (inbox #{questions[0]['id']})."))
    store.resolve_inbox_event(questions[0]["id"], evidence, now=now)
    store.set_flag(key, evidence, now=now)


def restore_superseded_recoveries(store, repo, *, now=None):
    """Requeue the unused attempt of an installed revision that a late retrospective paused."""
    ts = time.time() if now is None else now
    restored = []
    for (item,) in store._conn.execute(
        """SELECT item FROM work_items WHERE status='paused_diagnosis'
           AND item IN (SELECT item FROM flat_split_patch_revisions) ORDER BY item"""
    ).fetchall():
        try:
            with store.review_application():
                _restore_attempt(store, repo, item, ts)
        except ValueError:
            continue
        restored.append(item)
    return restored


def reconcile_patch_recoveries(store, repo, *, now=None):
    """Prove a self-repair recovery for an installed patch by its own new run at the reviewed base.

    The generic tracker waits for child patches of a paused slice. An installed patch keeps its identity.
    """
    ensure_recovery_table(store)
    ts = time.time() if now is None else now
    for rec in store._conn.execute(
        """SELECT * FROM self_repair_recoveries WHERE status='awaiting_recovery'
           AND item IN (SELECT item FROM flat_split_patches) ORDER BY id"""
    ).fetchall():
        revision = store._conn.execute(
            "SELECT payload_json FROM flat_split_patch_revisions WHERE item=? "
            "ORDER BY installed_at DESC, event_id DESC LIMIT 1", (rec["item"],),
        ).fetchone()
        base = rec["expected_base_sha"] or (
            json.loads(revision["payload_json"])["base"] if revision
            else dispatch_base(store, repo, get_slice(store, rec["item"])))
        if not store._conn.execute(
            "SELECT 1 FROM runs WHERE item=? AND base_sha=? AND started_at>? LIMIT 1",
            (rec["item"], base, rec["created_at"]),
        ).fetchone():
            continue
        with store._conn:
            store._conn.execute(
                "UPDATE self_repair_recoveries SET status='recovered', resolved_at=? WHERE id=?", (ts, rec["id"]),
            )
            if rec["event_id"] is not None:
                store.resolve_inbox_event(
                    rec["event_id"], f"duty_self_repair_recovered:{rec['commit_sha'][:12]}", now=ts)
