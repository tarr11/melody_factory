"""Ordered retrospective slices and the review that closes their parent."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import sqlite3
import subprocess
import time
from typing import TYPE_CHECKING, Any

from .reviewer import LARGE_REVIEW_FLAG_CHARS, LARGE_REVIEW_FLAG_FILES
from .spec import classify_melody_task, validate_acceptance_spec, verify_untouched_spec
from .state import FactoryStore, WorkItemRow

if TYPE_CHECKING:
    from .config import FactoryConfig


# Views survive CREATE ... IF NOT EXISTS, so the store rebuilds them when this text changes.
VIEWS = """
CREATE VIEW IF NOT EXISTS active_retrospective_slices AS
SELECT s.* FROM retrospective_slices s
WHERE NOT EXISTS (SELECT 1 FROM split_repair_diversions d WHERE d.item=s.item)
  AND NOT EXISTS (SELECT 1 FROM flat_split_patch_replacements r WHERE r.item=s.item);
-- Replacement patches are physical siblings of the held slice. Attribute them
-- to its completion review and leave the original position and dependency edges intact.
CREATE VIEW IF NOT EXISTS split_completion_slices AS
SELECT s.item, coalesce(f.target, s.parent) AS parent,
       coalesce(f.position, s.position) AS position, s.spec_sha, s.depends_on_json
FROM active_retrospective_slices s LEFT JOIN flat_split_patches f ON s.item=f.item;
"""

SCHEMA = """
CREATE TABLE IF NOT EXISTS retrospective_splits (
    parent TEXT PRIMARY KEY REFERENCES work_items(item),
    retro_id TEXT NOT NULL,
    spec_sha TEXT NOT NULL,
    rejected_head TEXT,
    rejected_branch TEXT,
    source_event INTEGER,
    completion_review_json TEXT
);
CREATE TABLE IF NOT EXISTS retrospective_slices (
    item TEXT PRIMARY KEY REFERENCES work_items(item),
    parent TEXT NOT NULL REFERENCES retrospective_splits(parent),
    position INTEGER NOT NULL,
    spec_sha TEXT NOT NULL,
    depends_on_json TEXT NOT NULL,
    UNIQUE(parent, position)
);
CREATE TABLE IF NOT EXISTS split_evidence_rejections (
    receipt TEXT PRIMARY KEY,
    review_id INTEGER NOT NULL REFERENCES reviews(id),
    decision_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS split_review_findings (
    review_id INTEGER PRIMARY KEY REFERENCES reviews(id),
    findings_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS split_completion_repairs (
    parent TEXT NOT NULL REFERENCES retrospective_splits(parent),
    spec_sha TEXT NOT NULL,
    rejected_head TEXT NOT NULL,
    item TEXT NOT NULL UNIQUE REFERENCES retrospective_slices(item),
    review_id INTEGER NOT NULL REFERENCES reviews(id),
    event_id INTEGER NOT NULL REFERENCES inbox_events(id),
    PRIMARY KEY(parent, spec_sha, rejected_head)
);
CREATE TABLE IF NOT EXISTS split_repair_followups (
    item TEXT NOT NULL REFERENCES split_completion_repairs(item),
    review_id INTEGER PRIMARY KEY REFERENCES reviews(id),
    event_id INTEGER NOT NULL REFERENCES inbox_events(id)
);
CREATE VIEW IF NOT EXISTS current_split_repairs AS
SELECT p.parent, p.spec_sha, p.rejected_head, p.item,
       coalesce(f.review_id, p.review_id) AS review_id,
       coalesce(f.event_id, p.event_id) AS event_id
FROM split_completion_repairs p LEFT JOIN split_repair_followups f
ON f.review_id=(SELECT max(review_id) FROM split_repair_followups WHERE item=p.item);
CREATE TABLE IF NOT EXISTS split_repair_diversions (
    item TEXT PRIMARY KEY REFERENCES split_completion_repairs(item)
);
CREATE TABLE IF NOT EXISTS flat_split_plans (
    item TEXT PRIMARY KEY REFERENCES retrospective_slices(item),
    source_event INTEGER NOT NULL UNIQUE REFERENCES inbox_events(id),
    payload_json TEXT NOT NULL,
    review_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS flat_split_patches (
    item TEXT PRIMARY KEY REFERENCES retrospective_slices(item),
    target TEXT NOT NULL REFERENCES flat_split_plans(item),
    position INTEGER NOT NULL,
    UNIQUE(target, position)
);
CREATE TABLE IF NOT EXISTS flat_split_patch_revisions (
    event_id INTEGER PRIMARY KEY REFERENCES inbox_events(id),
    item TEXT NOT NULL REFERENCES flat_split_patches(item),
    rejected_head TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    review_json TEXT NOT NULL,
    installed_at REAL NOT NULL,
    UNIQUE(item, rejected_head)
);
-- A patch replaced by same-depth siblings keeps its row as evidence and leaves the completion chain.
CREATE TABLE IF NOT EXISTS flat_split_patch_replacements (
    item TEXT PRIMARY KEY REFERENCES flat_split_patches(item),
    event_id INTEGER NOT NULL REFERENCES flat_split_patch_revisions(event_id)
);
""" + VIEWS

COMPLETION_HOLD = "Retrospective split awaits a reviewed decision on the full parent spec"
COMPLETION_REPAIR = "Repair required by split completion review at"
COMPLETION_SCOPE_DECISION = "Owner scope decision required by split completion review at"
MAX_AUTO_SPLIT_DEPTH = 1
_DISPOSITION_ONLY = re.compile(r"\b(disposition[- ]only|zero[- ]diff|empty[- ]diff)\b", re.IGNORECASE)


def get_slice(store: FactoryStore, item: str) -> sqlite3.Row | None:
    return store._conn.execute(
        """SELECT s.item, coalesce(f.target, s.parent) AS parent,
                  coalesce(f.position, s.position) AS position, s.spec_sha, s.depends_on_json
           FROM retrospective_slices s LEFT JOIN flat_split_patches f ON s.item=f.item WHERE s.item=?""",
        (item,),
    ).fetchone()


def split_depth(store: FactoryStore, item: str) -> int:
    """Return nesting depth of `item` in `retrospective_slices` (0 = top-level item)."""
    depth = 0
    seen: set[str] = set()
    cur = item
    while cur and cur not in seen:
        seen.add(cur)
        row = store._conn.execute("SELECT parent FROM retrospective_slices WHERE item=?", (cur,)).fetchone()
        if row is None:
            break
        depth += 1
        cur = str(row["parent"])
    return depth


def get_split(store: FactoryStore, parent: str) -> sqlite3.Row | None:
    return store._conn.execute(
        "SELECT * FROM retrospective_splits WHERE parent=?", (parent,)
    ).fetchone()


def evidence_cases(store, review_id):
    row = store._conn.execute(
        "SELECT findings_json FROM split_review_findings WHERE review_id=?", (review_id,),
    ).fetchone()
    findings = json.loads(row[0]) if row else []
    if not findings or any(f["requires"] != "execution_evidence" for f in findings):
        return ()
    return tuple(sorted({case for finding in findings for case in finding["cases"]}))


def reconcile_repair_tx(store, item, *, now):
    """Hold a persisted unlanded repair for classification or evidence collection."""
    repair = store._conn.execute(
        "SELECT * FROM current_split_repairs WHERE item=?", (item,),
    ).fetchone()
    if not repair:
        return False
    classified = store._conn.execute(
        "SELECT 1 FROM split_review_findings WHERE review_id=?", (repair["review_id"],),
    ).fetchone()
    if classified and not evidence_cases(store, repair["review_id"]):
        return False
    store._conn.execute("INSERT OR IGNORE INTO split_repair_diversions VALUES (?)", (item,))
    reason = f"Independent disposition of review #{repair['review_id']}"
    row = store.get_item(item)
    if row.status != "paused_escalated" or row.park_reason != reason:
        store.update_item_state(item, status="paused_escalated", park_reason=reason, now=now)
    return True


def reconcile_persisted_repairs(store, now, *, item=None):
    # An older tick may have requeued its slice and already claimed the next round.
    rows = store._conn.execute(
        """SELECT p.item FROM current_split_repairs p JOIN work_items w ON w.item=p.item
           WHERE w.status IN ('queued','running','reviewing') AND (? IS NULL OR p.item=?) AND EXISTS
           (SELECT 1 FROM self_repairs sr WHERE sr.item=p.item AND sr.status='landed')""", (item, item),
    ).fetchall()
    if rows:
        with store.review_application():
            for row in rows:
                if store.get_item(row["item"]).status in {"queued", "running", "reviewing"}:
                    reconcile_repair_tx(store, row["item"], now=now)


def queue_completion_repair_tx(store, repo, review, event_id, *, now):
    """Append one auto-approved bounded repair to the current, fully landed slice chain."""
    identity = (review["item"], review["spec_sha256"], review["review_head_sha"])
    prior = store._conn.execute(
        "SELECT item FROM split_completion_repairs WHERE parent=? AND spec_sha=? AND rejected_head=?",
        identity,
    ).fetchone()
    if prior:
        return prior["item"]
    parent_id, spec_sha, head = identity
    parent = store.get_item(parent_id)
    split = get_split(store, parent_id)
    if (not split or split["completion_review_json"] or split["spec_sha"] != spec_sha
            or not parent or parent.status != "paused_escalated" or parent.park_reason != COMPLETION_HOLD
            or parent.spec_sha256 != spec_sha or not parent.spec_approved_by or not parent.spec_text
            or review["verdict"] != "reject"):
        return None
    verify_untouched_spec(spec_sha, parent.spec_text)
    chain = landed_chain(store, repo, parent_id)
    if not chain or chain[-1][1] != head:
        return None

    if evidence_cases(store, review["id"]):
        return head
    if store._conn.execute("SELECT 1 FROM flat_split_plans WHERE item=?", (parent_id,)).fetchone():
        from .flat_split import seals_current

        findings = store._conn.execute(
            "SELECT findings_json FROM split_review_findings WHERE review_id=?", (review["id"],),
        ).fetchone()
        # An unclassified historical rejection stays on its open inbox event.
        if not findings or not json.loads(findings[0]):
            return head
        if not seals_current(store, parent_id):
            return None

    suffix = hashlib.sha256(json.dumps(identity).encode()).hexdigest()[:16]
    item = f"{parent_id}-repair-{suffix}"
    if any(row.item.lower().replace(".", "-") == item.lower().replace(".", "-")
           for row in store.list_items()):
        raise ValueError(f"Repair item {item!r} reuses an existing item or worktree slug")
    title = f"Repair split completion findings for {parent_id}"
    spec = validate_acceptance_spec(
        f"item: {item}\nallowed_languages: {', '.join(parent.allowed_languages)}\n"
        f"Outcome: Resolve the split completion rejection in review #{review['id']} at {head}.\n"
        f"Source: Inbox #{event_id}, parent {parent_id}, sealed spec {spec_sha}.\n"
        "Non-goals: Preserve the sealed parent scope and all unaffected behavior.\n"
        "Sketch: Fix only the cited findings within the sealed parent scope; reviewed decomposition "
        "is allowed if the repair cannot be reviewed whole. Outside parent scope, "
        "restore only the changes identified as scope violations to their pre-split state.\n"
        "Acceptance: Cite evidence for each finding and applicable parent criterion. "
        "Verify named tests actually ran and compare affected dependencies with the pre-split base.\n"
        "Independent review of the repair and its evidence precedes the full parent review.\n",
        approved_by=f"split-repair:{split['retro_id']}",
    )
    store.upsert_item(item, title, tier=parent.tier, on_milestone=parent.on_milestone,
                      max_rounds=parent.max_rounds, group_id=parent.group_id, group_title=parent.group_title,
                      hold_landing=parent.hold_landing, now=now)
    store.attach_spec(spec, now=now)
    deps = list(dict.fromkeys([*parent.depends_on, chain[-1][0]]))
    deps_json = json.dumps(deps)
    store._conn.execute(
        "UPDATE work_items SET requires_landed_dependencies=1, depends_on_json=? WHERE item=?",
        (deps_json, item),
    )
    store._conn.execute(
        "INSERT INTO retrospective_slices(item,parent,position,spec_sha,depends_on_json) VALUES (?,?,?,?,?)",
        (item, parent_id, _repair_position(store, parent_id), spec.spec_sha256, deps_json),
    )
    store._conn.execute(
        "INSERT INTO split_completion_repairs(parent,spec_sha,rejected_head,item,review_id,event_id) VALUES (?,?,?,?,?,?)",
        (*identity, item, review["id"], event_id),
    )
    store._conn.execute(
        "UPDATE work_items SET depends_on_json=?, updated_at=? WHERE item=?",
        (json.dumps([*deps, item]), now, parent_id),
    )
    store.resolve_inbox_event(event_id, f"Tracked by repair proposal {item}", now=now)
    return item


def repair_findings_context(store, item):
    repair = store._conn.execute(
        """SELECT p.event_id, r.id, r.review_head_sha, r.review_base_sha, r.notes, f.findings_json
           FROM current_split_repairs p JOIN reviews r ON r.id=p.review_id
           LEFT JOIN split_review_findings f ON f.review_id=r.id WHERE p.item=?""",
        (item,),
    ).fetchone()
    if not repair:
        return ""
    return (
        f"\nSplit completion rejection in review #{repair['id']} (inbox #{repair['event_id']}) "
        f"at {repair['review_head_sha']}, against pre-split base {repair['review_base_sha']}.\n"
        "Verify these findings against the pinned source and the sealed parent spec.\n"
        f"--- BEGIN REVIEW FINDINGS ---\n{repair['notes']}\n{repair['findings_json'] or ''}\n--- END REVIEW FINDINGS ---\n"
    )


def slice_scope_context(store, item):
    pin = get_slice(store, item)
    if not pin:
        return ""
    parent = store.get_item(pin["parent"])
    split = get_split(store, pin["parent"])
    if not parent or not split or not parent.spec_text or parent.spec_sha256 != split["spec_sha"]:
        raise ValueError(f"Missing current sealed parent spec for split slice {item}")
    verify_untouched_spec(split["spec_sha"], parent.spec_text)
    from .flat_split import patch_context
    return (
        f"\nThe sealed parent spec for {parent.item} ({split['spec_sha']}) governs this slice. "
        "Apply its scope, non-goals and relevant acceptance criteria to the slice's changes. "
        "A repair may restore a cited out-of-scope path to its pre-split state.\n"
        f"--- BEGIN SEALED PARENT SPEC ---\n{parent.spec_text}--- END SEALED PARENT SPEC ---\n"
        + repair_findings_context(store, item)
        + patch_context(store, item)
    )


def _assess_slice_scope(item: str, scope: Any) -> tuple[str, str | None, str]:
    if not isinstance(scope, dict):
        raise ValueError(f"Slice {item!r} requires a scope map")
    fields = {}
    for key in ("changed_paths", "owners", "callers", "tests"):
        values = scope.get(key)
        if (not isinstance(values, list) or (not values and key != "callers")
                or any(not isinstance(value, str) or not value.strip() for value in values)):
            raise ValueError(f"Slice {item!r} requires a valid scope.{key} list")
        fields[key] = list(dict.fromkeys(value.strip() for value in values))
    chars = scope.get("estimated_diff_chars")
    if type(chars) is not int or chars <= 0:
        raise ValueError(f"Slice {item!r} requires a positive scope.estimated_diff_chars")
    files = len(fields["changed_paths"])
    size = f"{files} files, {chars:,} raw diff characters"
    scope_note = f"- {item} ({size}): {json.dumps(fields)}"
    if files < LARGE_REVIEW_FLAG_FILES and chars < LARGE_REVIEW_FLAG_CHARS:
        return scope_note, None, ""
    recommendation = scope.get("split_recommendation")
    if not isinstance(recommendation, str) or not recommendation.strip():
        raise ValueError(f"Slice {item!r} is oversized ({size}) and requires a smaller buildable slice "
                         "recommendation or a reason the changes must land together")
    return scope_note, f"Large retrospective slice estimate ({size})", recommendation.strip()


def _next_slice_position(store, parent):
    return store._conn.execute(
        "SELECT coalesce(max(position) + 1, 0) FROM retrospective_slices WHERE parent=?", (parent,),
    ).fetchone()[0]


def _repair_position(store, parent):
    # Flat patches are stored under the outer item, so the parent's own rows do not show where its chain ends.
    last = store._conn.execute(
        "SELECT coalesce(max(position) + 1, 0) FROM split_completion_slices WHERE parent=?", (parent,),
    ).fetchone()[0]
    return max(last, _next_slice_position(store, parent))


def insert_slice(store, parent, physical_parent, position, sl, spec, deps_json, hours, ts):
    """Install one validated child with the tier, group and landing policy of the slice it divides."""
    # As in attach_spec, preserve deliberate task classes and classify the generic default.
    task_class = sl["task_class"]
    if task_class in {"standard", "single_module_rust"} or "melody_class:" in spec.raw_text:
        task_class = classify_melody_task(
            spec_text=spec.raw_text, allowed_languages=spec.allowed_languages, title=sl["title"],
        )
    store._conn.execute(
        """INSERT INTO work_items(
               item,title,tier,task_class,on_milestone,estimated_hours,max_rounds,group_id,group_title,
               spec_text,spec_sha256,allowed_languages,spec_approved_by,spec_approved_at,depends_on_json,
               requires_landed_dependencies,hold_landing,created_at,updated_at
           ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,1,?,?,?)""",
        (spec.item, sl["title"], parent.tier, task_class, parent.on_milestone, hours, parent.max_rounds,
         parent.group_id, parent.group_title, spec.raw_text, spec.spec_sha256, ",".join(spec.allowed_languages),
         spec.approved_by, ts, deps_json, parent.hold_landing, ts, ts),
    )
    store._conn.execute(
        "INSERT INTO retrospective_slices(item,parent,position,spec_sha,depends_on_json) VALUES (?,?,?,?,?)",
        (spec.item, physical_parent, position, spec.spec_sha256, deps_json),
    )


def _hold_parent_tx(store, parent, retro_id, ids, ts):
    store._conn.execute(
        """UPDATE work_items SET status='paused_escalated', park_reason=?, diagnosis_note=?,
           depends_on_json=?, updated_at=? WHERE item=?""",
        (COMPLETION_HOLD, f"[Retrospective split {retro_id}] Ordered slices: {', '.join(ids)}.",
         json.dumps(list(dict.fromkeys([*parent.depends_on, *ids]))), ts, parent.item),
    )


def _add_hold_event_tx(store, parent, retro_id, ids, ts, *, origin="", scope_detail=""):
    store._add_inbox_event_tx(
        category="needs_you", item=parent.item, summary=COMPLETION_HOLD,
        detail=f"{origin}Retrospective {retro_id}. Factory will schedule independent review of the entire sealed "
               f"parent spec ({parent.spec_sha256}) after {ids[-1]} lands."
               + scope_detail,
        push_notify=False, now=ts,
    )


MIN_FLAT_REPLACEMENT_PATCHES = 2


def execute_split_item(
    store: FactoryStore, parent_item_id: str, slices: list[dict[str, Any]], *, retro_id: str,
    expected_parent: WorkItemRow | None = None, source_event: int | None = None,
    rejected_head: str | None = None, require_scope: bool = False,
    max_depth: int | None = None,
    _flat_receipt: tuple[dict, dict] | None = None,
) -> list[str]:
    """Validate and install the entire split before exposing any child to dispatch."""
    if _flat_receipt is not None:
        if len(slices) < MIN_FLAT_REPLACEMENT_PATCHES:
            raise ValueError(f"A flat replacement requires at least {MIN_FLAT_REPLACEMENT_PATCHES} slices")
    elif not 2 <= len(slices) <= 5:
        raise ValueError("A split requires 2–5 slices")
    if max_depth is not None and split_depth(store, parent_item_id) >= max_depth:
        raise ValueError(
            f"Automatic split depth limit ({max_depth}) reached for {parent_item_id!r}; "
            "use a direct repair or a reviewed flat plan against the original spec"
        )
    ts = time.time()
    with store.review_application():
        parent = store.get_item(parent_item_id)
        flat_pins = None
        if _flat_receipt is not None:
            from .flat_split import install_slices, validate_install
            flat_pins, existing = validate_install(store, *_flat_receipt)
            if (flat_pins["item"], flat_pins["event"], flat_pins["rejected_head"]) != (
                parent_item_id, source_event, rejected_head,
            ) or slices != install_slices(_flat_receipt[0]["patches"]):
                raise ValueError("Queued patches must match the approved replacement plan")
            if existing:
                return [sl["item"] for sl in slices]
        prior = get_split(store, parent_item_id)
        if prior:
            pins = store._conn.execute(
                """SELECT s.item, s.spec_sha FROM retrospective_slices s
                   LEFT JOIN flat_split_patches f ON f.item=s.item
                   WHERE s.parent=? AND f.item IS NULL ORDER BY s.position""",
                (parent_item_id,),
            ).fetchall()
            supplied = [(sl["item"], validate_acceptance_spec(sl["spec_text"]).spec_sha256) for sl in slices]
            if prior["retro_id"] == retro_id and supplied == [(p["item"], p["spec_sha"]) for p in pins]:
                store._conn.execute("UPDATE retrospectives SET status='concluded' WHERE retro_id=?", (retro_id,))
                return [p["item"] for p in pins]
            raise ValueError("Parent already has a recorded split")
        if (not parent or parent.status not in {"queued", "paused_diagnosis", "paused_escalated", "parked"}
                or parent.pipeline_stage != "build" or parent.atomic_group
                or (expected_parent is not None and parent != expected_parent)
                or store._conn.execute("SELECT 1 FROM worktree_locks WHERE item=?", (parent_item_id,)).fetchone()
                or store._conn.execute(
                    "SELECT 1 FROM runs WHERE item=? AND status IN ('running','reviewing')", (parent_item_id,),
                ).fetchone()):
            raise ValueError("Split requires an idle, current build parent outside an atomic landing group")
        if not parent.spec_approved_by or not parent.spec_sha256 or not parent.spec_text:
            raise ValueError("Split requires the approved parent spec")
        from .reviewed_handoffs import admission_allowed as handoff_allows
        if not handoff_allows(store, parent_item_id, landing=False):
            raise ValueError("A reviewed handoff still controls this parent")
        verify_untouched_spec(parent.spec_sha256, parent.spec_text)
        if source_event is not None and not flat_pins:
            event = store._conn.execute("SELECT * FROM inbox_events WHERE id=?", (source_event,)).fetchone()
            if (not event or not (event["item"] == parent_item_id
                                  or (event["item"] == "_fleet" and parent_item_id in event["detail"]))
                    or not re.search(r"\bsplit\b", f"{event['summary']} {event['detail']}", re.IGNORECASE)
                    or parent.status not in {"paused_diagnosis", "paused_escalated", "parked"}
                    or not rejected_head or (parent.head_sha and not parent.head_sha.startswith(rejected_head))):
                raise ValueError("Recovery requires the recorded split decision and rejected parent")

        known = {row.item: row for row in store.list_items()}
        occupied_slugs = {item.lower().replace(".", "-") for item in known}
        ids = [sl["item"] for sl in slices]
        validated = []
        scope_notes = []
        scope_flags = []
        for position, sl in enumerate(slices):
            item = ids[position]
            slug = item.lower().replace(".", "-")
            if slug in occupied_slugs:
                raise ValueError(f"Slice {item!r} reuses an existing item or worktree slug")
            occupied_slugs.add(slug)
            if _DISPOSITION_ONLY.search(sl["spec_text"]):
                raise ValueError(f"Slice {item!r} appears to be disposition-only")
            spec = validate_acceptance_spec(sl["spec_text"], approved_by=f"retro-split:{retro_id}")
            if spec.item != item or not set(spec.allowed_languages).issubset(parent.allowed_languages):
                raise ValueError(f"Slice {item!r} changed its item identity or exceeds the parent languages")
            preceding = [ids[position - 1]] if position else []
            deps = list(dict.fromkeys([*parent.depends_on, *sl["depends_on"], *preceding]))
            frontier = list(deps)
            visited: set[str] = set()
            while frontier:
                dep = frontier.pop()
                if dep in visited or dep in ids[:position]:
                    continue
                if dep == parent_item_id or dep not in known:
                    raise ValueError(f"Slice {item!r} has a missing or circular prerequisite {dep!r}")
                visited.add(dep)
                frontier.extend(known[dep].depends_on)
            if require_scope or sl.get("scope") is not None:
                scope_note, warning, recommendation = _assess_slice_scope(item, sl.get("scope"))
                scope_notes.append(scope_note)
                if warning:
                    scope_flags.append((item, warning, recommendation))
            validated.append((sl, spec, json.dumps(deps)))

        source_head = flat_pins["rejected_head"] if flat_pins else (parent.head_sha or rejected_head)
        store._conn.execute(
            """INSERT INTO retrospective_splits(parent, retro_id, spec_sha, rejected_head, rejected_branch, source_event)
               VALUES(?,?,?,?,?,?)""",
            (parent_item_id, retro_id, parent.spec_sha256, source_head, parent.branch_ref, source_event),
        )
        physical_parent = flat_pins["outer_item"] if flat_pins else parent_item_id
        first_position = _next_slice_position(store, physical_parent)
        if flat_pins:
            payload, review = _flat_receipt
            store._conn.execute(
                "INSERT INTO flat_split_plans VALUES (?,?,?,?)",
                (parent_item_id, source_event, json.dumps(payload, sort_keys=True), json.dumps(review, sort_keys=True)),
            )
        for position, (sl, spec, deps_json) in enumerate(validated):
            insert_slice(store, parent, physical_parent, first_position + position, sl, spec, deps_json,
                         max(1.0, round(parent.estimated_hours / len(slices), 1)), ts)
            if flat_pins:
                store._conn.execute("INSERT INTO flat_split_patches VALUES (?,?,?)",
                                    (spec.item, parent_item_id, position))

        _hold_parent_tx(store, parent, retro_id, ids, ts)
        store._conn.execute("UPDATE retrospectives SET status='concluded' WHERE retro_id=?", (retro_id,))
        if flat_pins:
            store.resolve_inbox_event(source_event, f"Reviewed flat replacement scheduled: {', '.join(ids)}", now=ts)
        for item, warning, recommendation in scope_flags:
            store._add_inbox_event_tx(
                category="factory_plumbing", item=item, summary=warning,
                detail=f"Retrospective {retro_id} for {parent_item_id}. Split assessment: {recommendation}",
                push_notify=False, now=ts,
            )
        scope_detail = "\n\nPlanned slice footprints:\n" + "\n".join(scope_notes) if scope_notes else ""
        origin = f"Reviewed flat replacement for inbox #{source_event}. " if flat_pins else ""
        _add_hold_event_tx(store, parent, retro_id, ids, ts, origin=origin, scope_detail=scope_detail)
    return ids


def admission_allowed(store: FactoryStore, item: str) -> bool:
    # The rejected parent can only be closed via the completion path.
    if get_split(store, item) or store._conn.execute(
            "SELECT 1 FROM flat_split_patch_replacements WHERE item=?", (item,)).fetchone():
        return False
    slice_pin = get_slice(store, item)
    if not slice_pin:
        return True
    row = store.get_item(item)
    parent = store.get_item(slice_pin["parent"])
    split = get_split(store, slice_pin["parent"])
    if not row or not parent or not split:
        return False
    from .flat_split import seals_current
    if not seals_current(store, parent.item):
        return False
    repair = store._conn.execute("SELECT 1 FROM split_completion_repairs WHERE item=?", (item,)).fetchone()
    if repair and store._conn.execute("SELECT 1 FROM split_repair_diversions WHERE item=?", (item,)).fetchone():
        return False
    approved = (row.requires_spec and row.spec_approved_by if repair
                else row.spec_approved_by == f"retro-split:{split['retro_id']}")
    return bool(
        approved
        and row.spec_sha256 == slice_pin["spec_sha"] and row.requires_landed_dependencies
        and list(row.depends_on) == json.loads(slice_pin["depends_on_json"])
        and parent.status == "paused_escalated" and parent.park_reason == COMPLETION_HOLD
        and parent.spec_sha256 == split["spec_sha"] and parent.spec_approved_by
    )


def _master(repo: Path) -> str | None:
    result = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "--verify", "refs/remotes/origin/master^{commit}"],
        capture_output=True, text=True,
    )
    return result.stdout.strip() if result.returncode == 0 else None


def _is_ancestor(repo: Path, ancestor: str, tip: str) -> bool:
    return subprocess.run(
        ["git", "-C", str(repo), "merge-base", "--is-ancestor", ancestor, tip],
        capture_output=True,
    ).returncode == 0


def _landed_sha(store: FactoryStore, pin: sqlite3.Row) -> str | None:
    child = store.get_item(pin["item"])
    if not child or child.status != "landed" or child.spec_sha256 != pin["spec_sha"] or not child.head_sha:
        return None
    nested = get_split(store, child.item)
    if nested and nested["completion_review_json"]:
        review = json.loads(nested["completion_review_json"])
        if review["landed_sha"] == child.head_sha and review["spec_sha256"] == child.spec_sha256:
            return child.head_sha
    receipt = store._conn.execute(
        """SELECT 1 FROM landings AS l, json_each(l.items_json) AS i
           WHERE l.gate_exit_code=0 AND l.landed_sha=? AND i.value=? LIMIT 1""",
        (child.head_sha, child.item),
    ).fetchone()
    return child.head_sha if receipt else None


def dispatch_base(store: FactoryStore, repo: Path, slice_pin: sqlite3.Row) -> str | None:
    master = _master(repo)
    if master is None:
        return None
    if slice_pin["position"] == 0:
        plan = store._conn.execute(
            "SELECT payload_json FROM flat_split_plans WHERE item=?", (slice_pin["parent"],),
        ).fetchone()
        landed = json.loads(plan["payload_json"])["base"] if plan else master
    else:
        predecessor = store._conn.execute(
            "SELECT * FROM split_completion_slices WHERE parent=? AND position<? ORDER BY position DESC LIMIT 1",
            (slice_pin["parent"], slice_pin["position"]),
        ).fetchone()
        landed = _landed_sha(store, predecessor) if predecessor else None
    if landed == master:
        return master
    if not (landed and _is_ancestor(repo, landed, master)):
        return None
    had_conflict = store._conn.execute(
        """SELECT 1 FROM landings AS l, json_each(l.items_json) AS i
           WHERE l.gate_exit_code = 74 AND i.value = ? LIMIT 1""",
        (slice_pin["item"],),
    ).fetchone()
    return master if had_conflict else landed


def landed_chain(store: FactoryStore, repo: Path, parent_id: str) -> tuple[tuple[str, str], ...]:
    pins = store._conn.execute(
        "SELECT * FROM split_completion_slices WHERE parent=? ORDER BY position", (parent_id,),
    ).fetchall()
    chain = []
    for pin in pins:
        if not (sha := _landed_sha(store, pin)):
            return ()
        chain.append((pin["item"], sha))
    if not chain:
        return ()
    shas = [sha for _, sha in chain]
    master = _master(repo)
    if (not master or not _is_ancestor(repo, shas[-1], master)
            or any(a == b or not _is_ancestor(repo, a, b) for a, b in zip(shas, shas[1:]))):
        return ()
    return tuple(chain)


# Idle queued items whose newest retrospective chose split_item and that have no split record.
_UNRECORDED_SPLITS = """
SELECT w.item, t.retro_id, t.run_id, t.status, u.head_sha AS run_head
FROM work_items w JOIN retrospectives t ON t.rowid=(
    SELECT n.rowid FROM retrospectives n WHERE n.item=w.item ORDER BY n.created_at DESC, n.rowid DESC LIMIT 1)
LEFT JOIN runs u ON u.run_id=t.run_id
WHERE w.status='queued' AND t.disposition='split_item'
  AND NOT EXISTS (SELECT 1 FROM retrospective_splits s WHERE s.parent=w.item)
  AND NOT EXISTS (SELECT 1 FROM worktree_locks l WHERE l.item=w.item)
  AND NOT EXISTS (SELECT 1 FROM runs r WHERE r.item=w.item AND r.status IN ('running','reviewing'))
ORDER BY w.rowid
"""


def _single_chain(slices: list[WorkItemRow]) -> list[WorkItemRow]:
    """Order slices that each depend directly on the one before, or return [] if any other order is possible."""
    order, left = [], {row.item: row for row in slices}
    while left:
        ready = [item for item, row in left.items() if left.keys().isdisjoint(row.depends_on)]
        if len(ready) != 1:
            return []
        order.append(left.pop(ready[0]))
    return order


def _register_split_tx(store, repo, parent, slices, retro, ts) -> str | None:
    """Record a split made before split records existed, or return why it is unclear and write nothing."""
    from .reviewed_handoffs import admission_allowed as handoff_allows

    retro_id = retro["retro_id"]
    if (parent.pipeline_stage != "build" or parent.atomic_group
            or not handoff_allows(store, parent.item, landing=False)):
        return "the parent is not a build item outside atomic groups and reviewed handoffs"
    review_rows = store._conn.execute(
        "SELECT spec_sha256, review_head_sha FROM reviews WHERE run_id=? AND item=? AND stage='diff_review'",
        (retro["run_id"], parent.item),
    ).fetchall()
    reviewed = {row["spec_sha256"] for row in review_rows}
    if not parent.spec_approved_by or reviewed != {parent.spec_sha256}:
        return "the approved parent seal is not the one reviewed in the retrospective's run"
    review_heads = {
        str(row["review_head_sha"]).strip()
        for row in review_rows
        if str(row["review_head_sha"] or "").strip()
    }
    run_head = str(retro["run_head"] or "").strip()
    proven_heads = review_heads | ({run_head} if run_head else set())
    if len(proven_heads) != 1:
        return "the retrospective run and review do not identify one rejected head"
    rejected_head = next(iter(proven_heads))
    for row in (parent, *slices):
        try:
            verify_untouched_spec(row.spec_sha256 or "", row.spec_text or "")
        except ValueError:
            return f"the stored spec of {row.item} does not match its seal"
    # A slice approved again under another name would otherwise be missing from the reviewed chain.
    for event in store._conn.execute(
        "SELECT summary FROM inbox_events WHERE item=? AND category='audit' AND instr(detail, ?)=1",
        (parent.item, f"Retrospective {retro_id} automatically decomposed"),
    ):
        if set(event["summary"].partition("bounded slices: ")[2].split(", ")) != {row.item for row in slices}:
            return "its slices differ from the ones recorded when it was split"
    chain = _single_chain(slices)
    if len(chain) < 2:
        return "its slices do not form a single dependency chain"
    with store.provisional_writes() as discard:
        store._conn.execute(
            "INSERT INTO retrospective_splits(parent, retro_id, spec_sha, rejected_head, rejected_branch) "
            "VALUES (?,?,?,?,?)",
            (parent.item, retro_id, parent.spec_sha256, rejected_head, parent.branch_ref),
        )
        store._conn.executemany(
            "INSERT INTO retrospective_slices(item,parent,position,spec_sha,depends_on_json) VALUES (?,?,?,?,?)",
            [(row.item, parent.item, position, row.spec_sha256, json.dumps(row.depends_on))
             for position, row in enumerate(chain)],
        )
        if not landed_chain(store, repo, parent.item):
            discard()
            return "its slices have no verified chain of landings on master"
        ids = [row.item for row in chain]
        _hold_parent_tx(store, parent, retro_id, ids, ts)
        _add_hold_event_tx(store, parent, retro_id, ids, ts)
    return None


def reconcile_unrecorded_splits(store: FactoryStore, repo: Path, *, now: float | None = None) -> None:
    """Send parents split before split records existed to completion review, and report any other stopped item once.

    Dispatch skips these queued items and the completion review cannot see them, so neither would act or say so.
    """
    if not store._conn.execute(_UNRECORDED_SPLITS).fetchone():
        return
    ts = time.time() if now is None else now
    with store.review_application():
        for retro in store._conn.execute(_UNRECORDED_SPLITS).fetchall():
            parent = store.get_item(retro["item"])
            deps = [store.get_item(dep) for dep in dict.fromkeys(parent.depends_on)]
            if any(dep is None or dep.status != "landed" for dep in deps):
                continue
            retro_id = retro["retro_id"]
            slices = [dep for dep in deps if dep.spec_approved_by == f"retro-split:{retro_id}"]
            refused = f"Split {retro_id} was not registered for completion review: "
            if (retro["status"] == "concluded" and len(slices) >= 2
                    and not any(get_slice(store, row.item) for row in slices)):
                reason = _register_split_tx(store, repo, parent, slices, retro, ts)
                if reason is None:
                    store._conn.execute(
                        "UPDATE inbox_events SET resolved=1, resolution='Split registered', resolved_at=? "
                        "WHERE item=? AND category='factory_plumbing' AND resolved=0 AND instr(summary, ?)=1",
                        (ts, parent.item, refused),
                    )
                    continue
                summary = refused + reason
            else:
                stop = store.recovery_stop(parent.item)
                if stop is None or stop.kind != "retrospective":
                    continue
                summary = f"Queued item cannot run: {retro_id} stopped it with split_item and no split is recorded"
            if store._conn.execute(
                "SELECT 1 FROM inbox_events WHERE item=? AND category='factory_plumbing' AND summary=?",
                (parent.item, summary),
            ).fetchone():
                continue
            store._add_inbox_event_tx(
                category="factory_plumbing", item=parent.item, summary=summary,
                detail=f"All dependencies of {parent.item} have landed. Its status and recovery stop are unchanged. "
                       f"Dependencies approved by this split: {', '.join(row.item for row in slices) or 'none'}.",
                push_notify=False, now=ts,
            )


def complete_split(
    store: FactoryStore, config: FactoryConfig, parent_id: str, review: dict[str, Any], *, now: float | None = None,
) -> str:
    """Record a validated independent review of the full spec at the final landing."""
    from .split_review import validate_split_approval
    from .flat_split import completion_context, completion_requirements, seals_current

    if (not isinstance(review, dict) or review.get("verdict") != "approve"
            or review.get("full_spec_verified") is not True
            or any(not isinstance(review.get(key), str) or not review[key].strip()
                   for key in ("reviewer", "verification_evidence"))):
        raise ValueError("An independent approval with full-spec verification evidence is required")
    ts = time.time() if now is None else now
    with store.review_application():
        split = get_split(store, parent_id)
        parent = store.get_item(parent_id)
        if not split or not parent or split["spec_sha"] != review.get("spec_sha256") or not seals_current(store, parent_id):
            raise ValueError("Review must cover this split's sealed parent spec")
        completed = split["completion_review_json"]
        if completed and review != json.loads(completed):
            raise ValueError("Completion decision already recorded")
        if (parent.spec_sha256 != split["spec_sha"] or not parent.spec_text or not parent.spec_approved_by
                or (not completed and (parent.status != "paused_escalated"
                                       or parent.park_reason != COMPLETION_HOLD or parent.hold_landing))):
            raise ValueError("Parent hold or sealed spec changed")
        verify_untouched_spec(split["spec_sha"], parent.spec_text)
        chain = landed_chain(store, config.repo_root, parent_id)
        if not chain or chain[-1][1] != review.get("landed_sha"):
            raise ValueError("Review must cover the final landed SHA of the complete slice chain")
        final = chain[-1][1]
        if (not completed and store.get_flag("master_deferred_failed") == "1"
                and completion_context(store, parent_id)):
            raise ValueError("Flat replacement completion requires green deferred checks")
        required = completion_requirements(store, parent) if not completed else ()
        validate_split_approval(store, config, parent_id, split["spec_sha"], chain, review, required_checks=required,
                                already_recorded=bool(completed))
        if completed:
            return final
        store._conn.execute(
            "UPDATE retrospective_splits SET completion_review_json=? WHERE parent=?",
            (json.dumps(review, sort_keys=True), parent_id),
        )
        diversion = store._conn.execute(
            "SELECT p.item FROM split_completion_repairs p JOIN split_repair_diversions d ON d.item=p.item "
            "WHERE p.parent=? AND p.spec_sha=? AND p.rejected_head=?", (parent_id, split["spec_sha"], final),
        ).fetchone()
        if diversion:
            item = diversion["item"]
            store.update_item_state(item, status="cancelled", park_reason=None,
                                    diagnosis_note=f"Execution evidence accepted in full parent review at {final}", now=ts)
            store._conn.execute("UPDATE work_items SET depends_on_json=? WHERE item=?",
                                (json.dumps([dep for dep in parent.depends_on if dep != item]), parent_id))
        store._conn.execute(
            """UPDATE work_items SET status='landed', head_sha=?, park_reason=NULL,
               diagnosis_note=?, updated_at=? WHERE item=?""",
            (final, f"Full parent spec verified at {final} by {review['reviewer']}.", ts, parent_id),
        )
        store._mark_plan_items_done_tx([parent_id], landed_sha=final, now=ts)
        store._conn.execute(
            "UPDATE inbox_events SET resolved=1, resolution=?, resolved_at=? "
            "WHERE item=? AND summary IN (?,?,?) AND resolved=0",
            (f"Verified at {final}", ts, parent_id, COMPLETION_HOLD, f"{COMPLETION_REPAIR} {final}",
             f"{COMPLETION_SCOPE_DECISION} {final}"),
        )
        store._add_inbox_event_tx(
            category="audit", item=parent_id, summary=f"Reviewed split completion at {final}",
            detail=review["verification_evidence"], push_notify=False, now=ts,
        )
    return final
