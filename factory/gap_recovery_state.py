"""Durable stages for one verified capability-gap repair."""
from __future__ import annotations

import json
import time
import uuid

from .score_gaps import resolve_gap_tx, gap_context, resolution_current
from .spec import validate_acceptance_spec


def binding_directions(store, gap_id):
    """Only verified owner overrides are authority; corrections supersede older text."""
    latest = {}
    for ev in store._conn.execute(
            "SELECT id, payload, created_at FROM gap_recovery_events WHERE gap_id=? "
            "AND stage='direction' ORDER BY id", (gap_id,)):
        data = json.loads(ev["payload"])
        decision_id = data.get("proxy_decision_id")
        if data.get("source") != "doug" or not decision_id:
            continue
        owner = store._conn.execute(
            "SELECT doug_override FROM proxy_decisions WHERE id=? AND status='overridden_by_doug'",
            (decision_id,)).fetchone()
        if owner and owner["doug_override"] == data.get("text"):
            latest[decision_id] = (ev["id"], data["text"])
    return "\n".join(
        f"- Doug's recorded direction (proxy decision #{key}): {text}"
        for key, (_, text) in sorted(latest.items(), key=lambda pair: pair[1][0])
    ) or "(none recorded)"


def rejection_history(store, gap_id):
    """Every cold-review rejection in order, plus the exact spec text the latest one rejected."""
    drafts = {}
    reasons, last_spec = [], ""
    for ev in store._conn.execute(
            "SELECT revision, stage, payload FROM gap_recovery_events WHERE gap_id=? "
            "AND stage IN ('draft','review') ORDER BY id", (gap_id,)):
        data = json.loads(ev["payload"])
        if ev["stage"] == "draft" and isinstance(data.get("draft"), dict):
            drafts[data.get("spec_sha256")] = data["draft"].get("spec", "")
        elif ev["stage"] == "review" and data.get("verdict") == "reject":
            reasons.append(f"- r{ev['revision']}: {data.get('reason', '')}")
            last_spec = drafts.get(data.get("spec_sha256"), last_spec)
    return last_spec, reasons


def rejection_limit(store, gap_id, per_lap):
    """Rejections count over the gap's lifetime; each diagnosed restart grants one more bounded lap."""
    restarts = store._conn.execute(
        "SELECT COUNT(*) FROM gap_recovery_events WHERE gap_id=? AND stage='diagnosed_restart'",
        (gap_id,)).fetchone()[0]
    return per_lap * (1 + restarts)


def contract_descendants(store, parent_item):
    """Find all work whose contract depends on the blocked parent."""
    rows = {r.item: r for r in store.list_items()}
    related = {parent_item}
    while True:
        added = {r.item for r in rows.values() if set(r.depends_on) & related}
        if added <= related:
            break
        related |= added
    return {key: rows[key] for key in related}


def authority_candidates(store, parent_item):
    """Reachability finds candidates; Proxy and cold review must establish scope."""
    rows = contract_descendants(store, parent_item)
    return {key: rows[key] for key in rows if rows[key].spec_approved_by and rows[key].spec_text and rows[key].status != "cancelled"}


def discover(store, now):
    with store._conn:
        store._conn.execute("BEGIN IMMEDIATE")
        for parent in store.list_items(status="parked_score_gap"):
            gap = store.latest_score_gap(parent.item)
            resolution = store.score_gap_resolution(gap["id"]) if gap else None
            if not resolution or resolution["kind"] != "needs_spec" or not resolution_current(store, parent.item, resolution):
                continue
            repair_item = f"GAP-{parent.item}-{gap['id']}"
            store._conn.execute(
                """INSERT OR IGNORE INTO gap_recoveries
                   (gap_id, repair_item, parent_item, parent_sha, resolution_id, context_json, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (gap["id"], repair_item, parent.item, parent.spec_sha256, resolution["id"],
                 gap_context(store, parent.item, "needs_spec"), now))
            existing = store._conn.execute("SELECT * FROM gap_recoveries WHERE gap_id=?", (gap["id"],)).fetchone()
            authority = store.get_item(existing["authority_item"]) if existing["authority_item"] else None
            reopen = existing["status"] == "superseded" or (
                existing["status"] == "parked_for_doug" and
                (parent.spec_sha256 != existing["parent_sha"] or
                 (authority and authority.spec_approved_by and authority.spec_sha256 != existing["authority_sha"])))
            if reopen:
                store._conn.execute(
                    """UPDATE gap_recoveries SET status='draft', parent_sha=?, resolution_id=?, context_json=?,
                       spec_text=NULL, spec_sha=NULL, proxy_receipt=NULL, review_receipt=NULL,
                       lease_token=NULL, lease_until=0, retry_at=0, updated_at=? WHERE gap_id=?""",
                    (parent.spec_sha256, resolution["id"], gap_context(store, parent.item, "needs_spec"), now, gap["id"]))
            # Contract repair chains must not start on a predecessor that can still change.
            for key in contract_descendants(store, parent.item):
                store._conn.execute(
                    "UPDATE work_items SET requires_landed_dependencies = 1 WHERE item = ?", (key,))


def claim(store, now):
    with store._conn:
        store._conn.execute("BEGIN IMMEDIATE")
        rows = store._conn.execute(
            """SELECT * FROM gap_recoveries
               WHERE status IN ('draft','proxy','review','materialize')
               AND retry_at <= ? AND lease_until <= ? ORDER BY updated_at, gap_id""",
            (now, now)).fetchall()
        for raw in rows:
            row = dict(raw)
            parent = store.get_item(row["parent_item"])
            gap = store.latest_score_gap(row["parent_item"])
            if not parent or not gap or gap["id"] != row["gap_id"] or parent.status != "parked_score_gap":
                store._conn.execute("UPDATE gap_recoveries SET status='superseded' WHERE gap_id=?", (row["gap_id"],))
                continue
            resolution = store.score_gap_resolution(row["gap_id"])
            if (not resolution or resolution["kind"] != "needs_spec" or
                resolution["id"] != row["resolution_id"] or
                gap_context(store, parent.item, "needs_spec") != row["context_json"]):
                store._conn.execute("UPDATE gap_recoveries SET status='superseded' WHERE gap_id=?", (row["gap_id"],))
                continue
            if row["parent_sha"] != parent.spec_sha256:
                store._conn.execute(
                    """UPDATE gap_recoveries SET status='draft', parent_sha=?, spec_text=NULL,
                    spec_sha=NULL, proxy_receipt=NULL, review_receipt=NULL,
                    feedback='Parent spec changed; redraft and reauthorize.', revision=revision+1
                    WHERE gap_id=?""", (parent.spec_sha256, row["gap_id"]))
                row = dict(store._conn.execute("SELECT * FROM gap_recoveries WHERE gap_id=?", (row["gap_id"],)).fetchone())
            if row["status"] in {"proxy", "review", "materialize"}:
                authority = authority_candidates(store, row["parent_item"]).get(row["authority_item"])
                if not authority or authority.spec_sha256 != row["authority_sha"]:
                    store._conn.execute(
                        """UPDATE gap_recoveries SET status='draft', proxy_receipt=NULL,
                        review_receipt=NULL, feedback='Authority changed; redraft and reauthorize.',
                        revision=revision+1 WHERE gap_id=?""", (row["gap_id"],))
                    row = dict(store._conn.execute("SELECT * FROM gap_recoveries WHERE gap_id=?", (row["gap_id"],)).fetchone())
            existing = store.get_item(row["repair_item"])
            if existing and (existing.spec_approved_by or existing.status == "cancelled"):
                store._conn.execute("UPDATE gap_recoveries SET status='cancelled' WHERE gap_id=?", (row["gap_id"],))
                store._add_inbox_event_tx(category="factory_plumbing", item=parent.item,
                    summary="Repair identity is already approved or cancelled; explicit reconciliation required",
                    detail=row["repair_item"], push_notify=False, now=now)
                continue
            token = uuid.uuid4().hex
            store._conn.execute(
                "UPDATE gap_recoveries SET lease_token=?, lease_until=?, updated_at=? WHERE gap_id=?",
                (token, now + 3600, now, row["gap_id"]))
            row["lease_token"] = token
            return row
    return None


def _current(store, expected):
    current = store._conn.execute("SELECT * FROM gap_recoveries WHERE gap_id=?", (expected["gap_id"],)).fetchone()
    if not current or current["lease_token"] != expected["lease_token"]:
        raise ValueError("recovery stage lease changed")
    parent = store.get_item(expected["parent_item"])
    gap = store.latest_score_gap(expected["parent_item"])
    if not parent or parent.status != "parked_score_gap" or parent.spec_sha256 != expected["parent_sha"]:
        raise ValueError("parent changed while recovery was running")
    if not gap or gap["id"] != expected["gap_id"]:
        raise ValueError("gap receipt changed while recovery was running")
    resolution = store.score_gap_resolution(expected["gap_id"])
    if (not resolution or resolution["kind"] != "needs_spec" or
        resolution["id"] != expected["resolution_id"] or
        gap_context(store, parent.item, "needs_spec") != expected["context_json"]):
        raise ValueError("gap resolution or dependency context changed")
    return parent


def finish(store, expected, updates, event, now):
    with store._conn:
        store._conn.execute("BEGIN IMMEDIATE")
        _current(store, expected)
        if expected["status"] in {"proxy", "review"}:
            authority = authority_candidates(store, expected["parent_item"]).get(expected["authority_item"])
            if not authority or authority.spec_sha256 != expected["authority_sha"]:
                updates = dict(status="draft", proxy_receipt=None, review_receipt=None,
                               feedback="Authority changed during decision; redraft and reauthorize.")
        store._conn.execute(
            "INSERT INTO gap_recovery_events(gap_id,revision,stage,payload,created_at) VALUES(?,?,?,?,?)",
            (expected["gap_id"], expected["revision"], expected["status"], json.dumps(event), now))
        updates.update(lease_token=None, lease_until=0, retry_at=0, failures=0, last_error="", updated_at=now)
        columns = ", ".join(f"{key}=?" for key in updates)
        store._conn.execute(f"UPDATE gap_recoveries SET {columns} WHERE gap_id=?",
                            (*updates.values(), expected["gap_id"]))


def retry(store, expected, error, now):
    with store._conn:
        store._conn.execute("BEGIN IMMEDIATE")
        row = store._conn.execute("SELECT * FROM gap_recoveries WHERE gap_id=?", (expected["gap_id"],)).fetchone()
        if not row or row["lease_token"] != expected["lease_token"]:
            return
        failures = row["failures"] + 1
        delay = min(900, 30 * 2 ** min(failures, 5))
        store._conn.execute(
            """UPDATE gap_recoveries SET lease_token=NULL, lease_until=0, failures=?,
               retry_at=?, last_error=?, updated_at=? WHERE gap_id=?""",
            (failures, now + delay, str(error), now, expected["gap_id"]))
        store._conn.execute(
            "INSERT INTO gap_recovery_events(gap_id,revision,stage,payload,created_at) VALUES(?,?,?,?,?)",
            (expected["gap_id"], expected["revision"], expected["status"], json.dumps({"error": str(error)}), now))
        if failures == 3:
            store._add_inbox_event_tx(category="factory_plumbing", item=expected["parent_item"],
                summary="Repair preparation has failed three times; retrying with backoff",
                detail=str(error), push_notify=False, now=now)


def materialize(store, expected, now):
    """One transaction binds scope, approvals, runnable work and the waiting parent."""
    with store._conn:
        store._conn.execute("BEGIN IMMEDIATE")
        parent = _current(store, expected)
        authority = authority_candidates(store, parent.item).get(expected["authority_item"])
        if not authority or authority.spec_sha256 != expected["authority_sha"]:
            raise ValueError("repair authority changed; approvals are stale")
        spec = validate_acceptance_spec(expected["spec_text"])
        if spec.spec_sha256 != expected["spec_sha"] or spec.item != expected["repair_item"]:
            raise ValueError("repair spec changed")
        if not set(spec.allowed_languages) <= set(authority.allowed_languages):
            raise ValueError("repair languages exceed approved authority")
        if expected["authority_clause"] not in authority.spec_text:
            raise ValueError("repair no longer matches its authority clause")
        proxy = json.loads(expected["proxy_receipt"] or "{}")
        review = json.loads(expected["review_receipt"] or "{}")
        for receipt in (proxy, review):
            if receipt.get("spec_sha256") != spec.spec_sha256 or receipt.get("authority_sha256") != authority.spec_sha256:
                raise ValueError("approval does not bind exact spec and authority")
        if proxy.get("action") != "decide_and_continue" or review.get("verdict") != "approve":
            raise ValueError("both Proxy authorization and cold approval are required")
        if not review.get("reviewer_pool") or (
            review["reviewer_pool"] == expected["draft_pool"] and not review.get("same_vendor_fallback")
        ):
            raise ValueError("repair spec requires independent cross-vendor review")
        existing = store.get_item(spec.item)
        if existing and (existing.spec_approved_by or existing.status != "queued"):
            raise ValueError("repair item identity cannot be reused")
        approver = f"factory-proxy:{proxy['proxy_pool']};cold-review:{review['reviewer_pool']};gap:{expected['gap_id']};authority:{authority.item}@{authority.spec_sha256}"
        store._conn.execute(
            """INSERT OR IGNORE INTO work_items
               (item,title,tier,task_class,status,requires_spec,on_milestone,max_rounds,created_at,updated_at)
               VALUES(?,?,1,?,'queued',1,1,4,?,?)""",
            (spec.item, f"Verified prerequisite for {parent.item}", spec.melody_class, now, now))
        store._conn.execute(
            """UPDATE work_items SET spec_text=?, spec_sha256=?, allowed_languages=?,
               spec_approved_by=?, spec_approved_at=?, task_class=?, requires_landed_dependencies=1,
               diagnosis_note=?, updated_at=? WHERE item=?""",
            (spec.raw_text, spec.spec_sha256, ",".join(spec.allowed_languages), approver, now,
             spec.melody_class, expected["feedback"], now, spec.item))
        resolve_gap_tx(store, parent.item, gap_id=expected["gap_id"], spec_sha256=parent.spec_sha256,
            kind="wait", dependencies=(spec.item,), allow_pending=True,
            evidence=f"Reviewed repair {spec.item}; {approver}; spec {spec.spec_sha256}", now=now)
        store._conn.execute(
            "UPDATE gap_recoveries SET status='dispatched', lease_token=NULL, lease_until=0, updated_at=? WHERE gap_id=?",
            (now, expected["gap_id"]))
        store._conn.execute(
            "INSERT INTO gap_recovery_events(gap_id,revision,stage,payload,created_at) VALUES(?,?,?,?,?)",
            (expected["gap_id"], expected["revision"], "materialized", json.dumps({"item": spec.item, "spec_sha256": spec.spec_sha256}), now))
        store._conn.execute(
            """UPDATE inbox_events SET resolved=1, resolution=?, resolved_at=?
               WHERE item=? AND resolved=0 AND summary LIKE '%compiler prerequisite scope%'""",
            (f"reviewed repair:{spec.item}", now, parent.item))


def restart(store, gap_id, note, now=None, *, source="human", authority_item=None):
    """Explicit diagnosed restart; never approve scope or revive a cancelled work item.

    Keeps the lifetime rejection count. The Duty Officer may restart a gap once; a further
    restart needs a human (or a factory fix). authority_item re-pins the authority."""
    if not note.strip():
        raise ValueError("a diagnosed restart requires a note")
    ts = time.time() if now is None else now
    with store._conn:
        store._conn.execute("BEGIN IMMEDIATE")
        raw = store._conn.execute("SELECT * FROM gap_recoveries WHERE gap_id=?", (gap_id,)).fetchone()
        if not raw:
            raise KeyError("unknown gap recovery")
        row = dict(raw)
        parent = store.get_item(row["parent_item"])
        gap = store.latest_score_gap(row["parent_item"])
        if not parent or parent.status != "parked_score_gap" or not gap or gap["id"] != gap_id:
            raise ValueError("recovery no longer owns the current parked gap")
        if row["lease_until"] > ts:
            raise ValueError("recovery inference is still in flight")
        if source == "duty_officer":
            last = store._conn.execute(
                "SELECT payload FROM gap_recovery_events WHERE gap_id=? AND stage='diagnosed_restart' "
                "ORDER BY id DESC LIMIT 1", (gap_id,)).fetchone()
            if last and json.loads(last["payload"]).get("source") == "duty_officer":
                raise ValueError("Duty Officer already restarted this gap; a human restart must clear it")
        if authority_item and authority_item not in authority_candidates(store, row["parent_item"]):
            raise ValueError(f"{authority_item} is not an approved authority candidate for this gap")
        child = store.get_item(row["repair_item"])
        if child and child.spec_approved_by and child.status != "cancelled":
            raise ValueError("approved repair is still active; cannot replace it")
        resolution = store.score_gap_resolution(gap_id)
        if resolution and resolution["kind"] == "wait":
            if set(json.loads(resolution["depends_on_json"])) != {row["repair_item"]}:
                raise ValueError("a different resolution owns this gap")
            if not child or child.status != "cancelled":
                raise ValueError("waiting prerequisite has not been cancelled")
            resolve_gap_tx(store, parent.item, gap_id=gap_id, spec_sha256=parent.spec_sha256,
                           kind="needs_spec", evidence=note, now=ts)
            resolution = store.score_gap_resolution(gap_id)
        if not resolution or resolution["kind"] != "needs_spec":
            raise ValueError("gap needs a fresh Steward diagnosis")
        repair_item = row["repair_item"] if not child or child.status != "cancelled" else f"GAP-{parent.item}-{gap_id}-r{row['revision'] + 1}"
        store._conn.execute(
            """UPDATE gap_recoveries SET status='draft', repair_item=?, parent_sha=?, resolution_id=?,
               context_json=?, spec_text=NULL, spec_sha=NULL, proxy_receipt=NULL, review_receipt=NULL,
               feedback=?, last_error='', failures=0, retry_at=0, lease_token=NULL,
               authority_item=COALESCE(?, authority_item),
               lease_until=0, revision=revision+1, updated_at=? WHERE gap_id=?""",
            (repair_item, parent.spec_sha256, resolution["id"], gap_context(store, parent.item, "needs_spec"),
             note, authority_item, ts, gap_id))
        store._conn.execute(
            "INSERT INTO gap_recovery_events(gap_id,revision,stage,payload,created_at) VALUES(?,?,?,?,?)",
            (gap_id, row["revision"], "diagnosed_restart", json.dumps({"note": note, "source": source}), ts))
