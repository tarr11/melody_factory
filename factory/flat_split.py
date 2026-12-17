"""Reviewed replacement plans for a paused slice at the existing split depth."""

from collections import Counter
from contextlib import contextmanager
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
from tempfile import TemporaryDirectory
import time

from .development_plans import obj
from .reviewed_handoffs import digest
from .reviewer import (
    LARGE_REVIEW_FLAG_CHARS, LARGE_REVIEW_FLAG_FILES, _invoke_one_cli_reviewer,
    select_cross_vendor_reviewer,
)
from .retrospective_split import (
    MIN_FLAT_REPLACEMENT_PATCHES,
    COMPLETION_HOLD, _assess_slice_scope, _is_ancestor, _master, execute_split_item, get_split,
)
from .spec import validate_acceptance_spec, verify_untouched_spec
from .split_review_cargo import WORKSPACE_CHECK, missing_test_cases, required_cargo_checks
from .state import dispatch_lock, is_proc_zombie, read_proc_start_ticks
from .usage import unwrap_cli_output_and_usage


def _row(store, sql, value):
    row = store._conn.execute(sql, (value,)).fetchone()
    if not row:
        raise ValueError(f"Missing flat replacement evidence for {value!r}")
    return dict(row)


def _pins(store, item, event_id, review_id, ruling_id):
    target = store.get_item(item)
    slot = _row(store, "SELECT * FROM retrospective_slices WHERE item=?", item)
    outer = store.get_item(slot["parent"])
    split = get_split(store, slot["parent"])
    if (not target or not outer or not split or target.status not in {"paused_diagnosis", "paused_escalated", "parked"}
            or outer.status != "paused_escalated" or outer.park_reason != COMPLETION_HOLD
            or split["completion_review_json"] or target.spec_sha256 != slot["spec_sha"]
            or outer.spec_sha256 != split["spec_sha"]
            or not all(row.spec_approved_by and row.spec_text for row in (target, outer))
            or list(target.depends_on) != json.loads(slot["depends_on_json"])
            or store._conn.execute("SELECT 1 FROM flat_split_patches WHERE item=?", (item,)).fetchone()):
        raise ValueError("Flat replacement requires a paused original slice and current parent and slice seals")
    for row in (target, outer):
        verify_untouched_spec(row.spec_sha256, row.spec_text)

    event = _row(store, "SELECT * FROM inbox_events WHERE id=?", event_id)
    review = _row(store, "SELECT * FROM reviews WHERE id=?", review_id)
    run = store.get_run(review["run_id"])
    ruling = _row(store, "SELECT * FROM chair_rulings WHERE id=?", ruling_id)
    latest = store.latest_review_for_item(item)
    latest_ruling = store.list_chair_rulings(run_id=review["run_id"], limit=1)
    head = review["review_head_sha"]
    applied_code_only = (event["resolution"] or "").startswith("duty_self_repair_landed:")
    if ((event["resolved"] and not applied_code_only) or not (event["item"] == item or event["item"] == "_fleet" and
            re.search(rf"(?<![\w.-]){re.escape(item)}(?![\w.-])", event["detail"] or ""))
            or not re.search(r"\b(?:flat|replacement|split)\b", f"{event['summary']} {event['detail']}", re.I)
            or not latest or latest["id"] != review_id or not latest_ruling or latest_ruling[0]["id"] != ruling_id
            or review["item"] != item or review["verdict"] != "reject"
            or not all(isinstance(sha, str) and re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", sha)
                       for sha in (head, review["review_base_sha"]))
            or (review["run_id"], item, review["stage"], "reject", slot["spec_sha"]) != tuple(
                ruling[k] for k in ("run_id", "item", "stage", "final_verdict", "spec_sha256"))
            or review["spec_sha256"] != slot["spec_sha"]):
        raise ValueError("Source event, rejected candidate, review and Chair ruling must match the paused slice")
    if (not run or run["status"] != "failed"
            or (run["item"], run["base_sha"], run["head_sha"]) != (review["item"], review["review_base_sha"], head)
            or (target.head_sha and not head.startswith(target.head_sha))):
        raise ValueError("Failed run and rejected candidate review must match the paused slice")
    findings = json.loads(ruling["upheld_json"])
    if not findings:
        raise ValueError("A flat replacement requires upheld findings")
    return {
        "item": item, "outer_item": outer.item, "outer_spec": outer.spec_sha256, "slice_spec": target.spec_sha256,
        "prerequisites": list(target.depends_on), "event": event_id, "review": review_id, "ruling": ruling_id,
        "evidence": digest([event, review, ruling]), "rejected_head": head,
        "rejected_base": review["review_base_sha"], "finding_count": len(findings),
    }


def _plan_choices(patches, finding_count):
    if not isinstance(patches, list) or len(patches) < MIN_FLAT_REPLACEMENT_PATCHES:
        raise ValueError(f"A flat replacement requires at least {MIN_FLAT_REPLACEMENT_PATCHES} ordered patches")
    warnings = []
    assigned = set()
    for patch in patches:
        if (not isinstance(patch, dict)
                or any(not isinstance(patch.get(key), str) or not patch[key].strip()
                       for key in ("item", "title", "spec_text"))
                or not isinstance(patch.get("scope"), dict)):
            raise ValueError("Each replacement patch needs an identity, spec and scope map")
        _, oversized, rationale = _assess_slice_scope(patch["item"], patch["scope"])
        if oversized:
            warnings.append(f"Advisory for {patch['item']}: {oversized}. {rationale}")
        for path in patch["scope"]["changed_paths"]:
            if path.strip() != path or PurePosixPath(path).is_absolute() or ".." in PurePosixPath(path).parts:
                raise ValueError(f"Invalid repository path {path!r}")
        findings = patch.get("findings")
        if (not isinstance(findings, list) or not findings or any(
                type(index) is not int or not 1 <= index <= finding_count for index in findings)):
            raise ValueError("Each replacement patch must identify the upheld findings it addresses")
        assigned.update(findings)
    if assigned != set(range(1, finding_count + 1)):
        raise ValueError("The patches must cover every upheld finding")
    return warnings


def _focused_commands(tests):
    if not isinstance(tests, list) or not tests:
        raise ValueError("Specify focused Cargo tests for the final candidate")
    commands = []
    for test in tests:
        if not isinstance(test, dict):
            raise ValueError("Invalid focused Cargo test")
        package, harness, name = (test.get(key) for key in ("package", "harness", "name"))
        if (not isinstance(package, str) or not re.fullmatch(r"[\w-]+", package)
                or not isinstance(harness, str) or not re.fullmatch(r"[\w-]+", harness)
                or not isinstance(name, str) or not re.fullmatch(r"[\w]+(?:::[\w]+)*", name)):
            raise ValueError("Each focused test needs a package, lib or integration harness, and exact test name")
        target = ("--lib",) if harness == "lib" else ("--test", harness)
        commands.append(("test", "-p", package, *target, "--no-fail-fast", "--", "--exact", name))
    return tuple(dict.fromkeys(commands))


def install_slices(patches):
    return [{
        "item": patch["item"], "title": patch["title"], "spec_text": patch["spec_text"],
        "scope": patch["scope"], "depends_on": [], "task_class": "standard",
    } for patch in patches]


def validate_install(store, payload, review):
    pins = payload["pins"]
    item = pins["item"]
    if (review.get("verdict") != "approve" or review.get("receipt") != digest(payload)
            or not isinstance(review.get("notes"), str) or not review["notes"].strip()):
        raise ValueError("Independent approval must attest to the exact replacement plan")
    prior = store._conn.execute("SELECT payload_json,review_json FROM flat_split_plans WHERE item=?", (item,)).fetchone()
    if prior:
        if json.loads(prior["payload_json"]) != payload or json.loads(prior["review_json"]) != review:
            raise ValueError("A different flat replacement already owns this slice")
        return pins, True
    if pins != _pins(store, item, pins["event"], pins["review"], pins["ruling"]):
        raise ValueError("Flat replacement evidence changed during review")
    _plan_choices(payload["patches"], pins["finding_count"])
    _focused_commands(payload["final_tests"])
    return pins, False


def seals_current(store, target):
    row = store._conn.execute("SELECT payload_json FROM flat_split_plans WHERE item=?", (target,)).fetchone()
    if not row:
        return True
    pins = json.loads(row[0])["pins"]
    for item, key in ((target, "slice_spec"), (pins["outer_item"], "outer_spec")):
        current = store.get_item(item)
        if not current or not current.spec_approved_by or current.spec_sha256 != pins[key] or not current.spec_text:
            return False
        try:
            verify_untouched_spec(pins[key], current.spec_text)
        except ValueError:
            return False
    return True


def patch_context(store, item):
    row = store._conn.execute(
        "SELECT p.payload_json FROM flat_split_patches f JOIN flat_split_plans p ON p.item=f.target WHERE f.item=?",
        (item,),
    ).fetchone()
    if not row:
        return ""
    plan = json.loads(row[0])
    part = next(patch for patch in plan["patches"] if patch["item"] == item)
    pins = plan["pins"]
    ruling = _row(store, "SELECT upheld_json FROM chair_rulings WHERE id=?", pins["ruling"])
    findings = json.loads(ruling["upheld_json"])
    outer = store.get_item(pins["outer_item"])
    return (
        f"\nReviewed flat replacement for {pins['item']}, inbox #{pins['event']}, ruling #{pins['ruling']}. "
        f"Rejected commit {pins['rejected_head']} is recovery evidence. Build from the assigned base.\n"
        f"Approved patch scope: {json.dumps(part['scope'])}\n"
        "The planned path list represents the primary ownership cut. The worker may update directly affected "
        "callers and tests surfaced by the workspace build/typechecker gate to keep this checkpoint compiling "
        "and green within the sealed specs. Independent cold code review verifies the actual compiled diff's "
        "scope and correctness with lossless raw diff parts and bound receipts. Exact passing tests and "
        "independent parent completion review verify cumulative completion.\n"
        f"Assigned upheld findings: {json.dumps([findings[index - 1] for index in part['findings']])}\n"
        f"Outer sealed spec ({pins['outer_spec']}):\n{outer.spec_text}\n"
    )


def completion_requirements(store, target):
    row = store._conn.execute("SELECT payload_json FROM flat_split_plans WHERE item=?", (target.item,)).fetchone()
    if row:
        return (WORKSPACE_CHECK, *_focused_commands(json.loads(row[0])["final_tests"]))
    return required_cargo_checks(target.item, target.spec_text)


def missing_focused_tests(store, item, results):
    from .split_review_cargo import _matches_cargo_args

    row = store._conn.execute("SELECT payload_json FROM flat_split_plans WHERE item=?", (item,)).fetchone()
    if not row:
        return []
    commands = _focused_commands(json.loads(row[0])["final_tests"])
    return [args[-1] for args in commands if missing_test_cases(
        (args[-1],), [result for result in results if _matches_cargo_args(result.get("args"), args)],
    )]


def completion_context(store, item):
    row = store._conn.execute("SELECT payload_json FROM flat_split_plans WHERE item=?", (item,)).fetchone()
    if not row:
        return ""
    plan = json.loads(row[0])
    pins = plan["pins"]
    ruling = _row(store, "SELECT upheld_json FROM chair_rulings WHERE id=?", pins["ruling"])
    outer = store.get_item(pins["outer_item"])
    return (
        f"\nReviewed flat replacement plan {digest(plan)} for inbox #{pins['event']}. "
        f"Original upheld findings from ruling #{pins['ruling']}: {ruling['upheld_json']}\n"
        f"Outer acceptance spec ({pins['outer_spec']}):\n{outer.spec_text}\n"
        "Audit production imports and dependency edges in the pinned candidate. Trace each forbidden import "
        "and its callers across the patches and verify the original cycle is absent. Cite the paths, checks "
        "and results of this audit. Resolve every upheld finding and verify all focused tests and the "
        "workspace check from the candidate-matched receipts.\n"
    )


REVISIONS_SCHEMA = """
CREATE TABLE IF NOT EXISTS flat_split_revisions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    item TEXT NOT NULL,
    event_id INTEGER NOT NULL,
    review_id INTEGER NOT NULL,
    ruling_id INTEGER NOT NULL,
    revision INTEGER NOT NULL,
    plan_digest TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    review_json TEXT NOT NULL,
    verdict TEXT NOT NULL,
    failure_type TEXT NOT NULL DEFAULT '',
    notes TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    UNIQUE(item, event_id, review_id, ruling_id, revision)
);
CREATE INDEX IF NOT EXISTS flat_split_revisions_key_idx
    ON flat_split_revisions(item, event_id, review_id, ruling_id, revision);
"""


def ensure_revisions_table(store) -> None:
    store._conn.executescript(REVISIONS_SCHEMA)
    # Migrate legacy tables that lacked UNIQUE by deduplicating (keeping newest id) and adding a unique index.
    with store._conn:
        store._conn.execute(
            """DELETE FROM flat_split_revisions
               WHERE id NOT IN (
                   SELECT MAX(id) FROM flat_split_revisions
                   GROUP BY item, event_id, review_id, ruling_id, revision
               )"""
        )
        store._conn.execute(
            """CREATE UNIQUE INDEX IF NOT EXISTS flat_split_revisions_uniq_idx
               ON flat_split_revisions(item, event_id, review_id, ruling_id, revision)"""
        )


def list_revisions(store, item: str, event_id: int, review_id: int, ruling_id: int) -> list[dict]:
    ensure_revisions_table(store)
    return _read_revisions(store, item, event_id, review_id, ruling_id)


def _read_revisions(store, item, event_id, review_id, ruling_id):
    rows = store._conn.execute(
        """SELECT * FROM flat_split_revisions
           WHERE item=? AND event_id=? AND review_id=? AND ruling_id=?
           ORDER BY revision ASC, id ASC""",
        (item, event_id, review_id, ruling_id),
    ).fetchall()
    return [dict(r) for r in rows]


def _normalize_review_notes(notes) -> str:
    """Accept either non-empty string notes or structured list/dict findings (as returned by real reviewers)."""
    if isinstance(notes, str):
        return notes.strip()
    if isinstance(notes, list) and notes:
        parts = [json.dumps(x, sort_keys=True) if not isinstance(x, str) else x.strip() for x in notes]
        return "\n".join(p for p in parts if p)
    if isinstance(notes, dict) and notes:
        return json.dumps(notes, sort_keys=True)
    return ""


def _classify_review(review: dict, expected_receipt: str) -> tuple[str, str, str]:
    """Return (verdict_class, failure_type, normalized_notes): 'approve' | 'reject' | 'malformed'."""
    verdict = str(review.get("verdict") or "").strip().lower()
    norm_notes = _normalize_review_notes(review.get("notes"))
    has_notes = bool(norm_notes)
    receipt_ok = review.get("receipt") == expected_receipt
    if verdict == "approve" and receipt_ok and has_notes:
        return ("approve", "", norm_notes)
    if verdict == "reject" and receipt_ok and has_notes:
        return ("reject", "reviewer_rejected_plan", norm_notes)
    if not receipt_ok:
        return ("malformed", "receipt_mismatch", norm_notes)
    if not has_notes:
        return ("malformed", "empty_notes", norm_notes)
    return ("malformed", f"invalid_verdict:{verdict or 'missing'}", norm_notes)


def _record_revision(
    store, *, item: str, event_id: int, review_id: int, ruling_id: int,
    revision: int, plan_digest: str, payload: dict, review: dict,
    verdict: str, failure_type: str, notes: str, now: float | None = None,
) -> None:
    ensure_revisions_table(store)
    ts = time.time() if now is None else now
    with store._conn:
        store._conn.execute(
            """INSERT INTO flat_split_revisions(
                   item, event_id, review_id, ruling_id, revision, plan_digest,
                   payload_json, review_json, verdict, failure_type, notes, created_at
               ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            (item, event_id, review_id, ruling_id, revision, plan_digest,
             json.dumps(payload, sort_keys=True), json.dumps(review, sort_keys=True),
             verdict, failure_type, notes, ts),
        )


def _format_prior_revisions(revisions: list[dict], guidance: str = "") -> str:
    blocks: list[str] = []
    if guidance and guidance.strip():
        blocks.append(f"Duty Officer guidance:\n{guidance.strip()}\n")
    if revisions:
        blocks.append(
            "PRIOR REJECTED REPLACEMENT PLANS (you MUST fix every concrete defect cited below "
            "instead of repeating an oversized or unbuildable partition):\n"
        )
        for rev in revisions[-3:]:
            blocks.append(
                f"--- Revision #{rev['revision']} ({rev['verdict']} / {rev['failure_type']}, digest {rev['plan_digest'][:12]}) ---\n"
                f"Reviewer findings:\n{rev['notes']}\n"
                f"Prior rejected plan JSON:\n{rev['payload_json']}\n"
            )
    return "\n".join(blocks)


def _footprint(repo, pins):
    from .split_review import _git

    args = ("diff", "--no-renames", "--no-ext-diff", "--no-textconv")
    span = (pins["rejected_base"], pins["rejected_head"], "--")
    try:
        names = _git(repo, *args, "--name-only", "-z", *span)
        diff = _git(repo, *args, *span)
    except subprocess.CalledProcessError:
        return "Advisory rejected-range footprint unavailable."
    paths = set(names.rstrip(b"\0").split(b"\0")) if names else set()
    return (f"Advisory rejected-range footprint: {len(paths)} distinct paths, "
            f"{len(diff.decode('utf-8', 'replace'))} raw diff chars.")


def _occupancy(rev):
    patches = json.loads(rev["payload_json"]).get("patches")
    paths = []
    measurements = []
    if not isinstance(patches, list):
        return f"Revision {rev['revision']} occupancy unavailable."
    for patch in patches:
        scope = patch.get("scope") if isinstance(patch, dict) else None
        if not isinstance(scope, dict) or not isinstance(scope.get("changed_paths"), list):
            return f"Revision {rev['revision']} occupancy unavailable (invalid scope)."
        assigned = {p.strip() for p in scope["changed_paths"] if isinstance(p, str)}
        paths.extend(assigned)
        chars = scope.get("estimated_diff_chars")
        measurements.append(dict(item=patch.get("item"), distinct_paths=len(assigned), estimated_diff_chars=chars))
    return (f"Revision {rev['revision']} occupancy: {len(paths)} path assignments, {len(set(paths))} distinct paths, "
            f"{len(paths) - len(set(paths))} repeat assignments. Per-patch measurements: {json.dumps(measurements)}")


def _diagnosis_key(key):
    return "flat_split_diagnosis:" + json.dumps(key)


_REDRAFT_PREFIX = "flat_split_redraft:"
_REDRAFT_LAUNCH_LIMIT = 3
_REDRAFT_RETRY_DELAY = 60


def _redraft_key(key):
    return _REDRAFT_PREFIX + json.dumps(key)


def _redraft_feedback(revisions):
    # Keep older defects visible even when a later reviewer only calls out new ones.
    notes = {rev["notes"]: rev["revision"] for rev in revisions if rev["verdict"] == "reject" and rev["notes"]}
    return "\n".join(f"Revision {revision}: {note}" for note, revision in notes.items())


def _redraft_source(revisions, pins):
    for rev in reversed(revisions):
        if rev["verdict"] not in {"reject", "malformed", "drafted"} or rev["failure_type"] == "draft_validation_error":
            continue
        plan = json.loads(rev["payload_json"])
        if plan.get("pins") == pins and digest(plan) == rev["plan_digest"]:
            return rev
    return None


def _assemble_redraft(prior, reply, source_digest):
    updates = reply.get("patch_updates")
    if reply.get("source_digest") != source_digest or not isinstance(updates, list):
        raise ValueError("Targeted edits must echo the saved source_digest and provide patch_updates")
    patches = {patch["item"]: patch for patch in prior["patches"]}
    updated = set()
    for patch in updates:
        item = patch.get("item") if isinstance(patch, dict) else None
        if not isinstance(item, str) or not item.strip() or item in updated:
            raise ValueError("Patch updates need distinct item identities")
        updated.add(item)
        patches[item] = patch
    order = reply.get("patch_order", [patch["item"] for patch in prior["patches"]])
    if (not isinstance(order, list) or any(not isinstance(item, str) or item not in patches for item in order)
            or len(order) != len(set(order)) or not updated.issubset(order)):
        raise ValueError("patch_order must list distinct known items and include every patch update")
    return [patches[item] for item in order], reply.get("final_tests", prior["final_tests"])


def _save_redraft(store, key, pins, base, revision, revisions, previous, diagnosis, guidance):
    source = _redraft_source(revisions, pins)
    saved_guidance = previous["guidance"] if previous else ""
    if diagnosis is not None and guidance.strip() != saved_guidance:
        saved_guidance = "\n".join(filter(None, (saved_guidance, guidance.strip())))
    redraft = dict(pins=pins, base=base, revision=revision, guidance=saved_guidance,
                   source_revision=source["revision"] if source else None,
                   source_digest=source["plan_digest"] if source else None,
                   feedback=_redraft_feedback(revisions), launches=0, retry_at=0,
                   timeouts=previous["timeouts"] if previous and diagnosis is None else 0,
                   status="Awaiting draft")
    # Commit the resumption state with the watermark that makes the prior rejections non-blocking.
    with store.review_application():
        store.set_flag(_redraft_key(key), json.dumps(redraft))
        if diagnosis is not None:
            store.set_flag(_diagnosis_key(key), str(diagnosis))
    return redraft


def _failures(revisions, watermark):
    return Counter(r["failure_type"] for r in revisions if r["verdict"] == "reject" and r["revision"] > watermark)


def duty_route_context(store, repo):
    """Capture the rejection watermarks and evidence presented to this audit."""
    has_revisions = store._conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='flat_split_revisions'"
    ).fetchone()
    candidates = store._conn.execute(
        """SELECT s.item, e.id FROM retrospective_slices s JOIN work_items w ON w.item=s.item
           JOIN inbox_events e ON e.item=s.item OR (e.item='_fleet' AND instr(e.detail, s.item)>0)
           WHERE w.status IN ('paused_diagnosis', 'paused_escalated', 'parked')
             AND (e.resolved=0 OR e.resolution LIKE 'duty_self_repair_landed:%')
             AND s.item NOT IN (SELECT item FROM flat_split_plans)
           ORDER BY e.id, s.item"""
    ).fetchall()
    blocks, reviewed = [], {}
    for item, event in candidates:
        review = store.latest_review_for_item(item)
        if not review or review["verdict"] != "reject":
            continue
        rulings = store.list_chair_rulings(run_id=review["run_id"], limit=1)
        if not rulings:
            continue
        key = (item, event, review["id"], rulings[0]["id"])
        try:
            pins = _pins(store, *key)
        except ValueError:
            continue
        revisions = _read_revisions(store, *key) if has_revisions else []
        watermark = int(store.get_flag(_diagnosis_key(key), "0"))
        redraft = json.loads(store.get_flag(_redraft_key(key), "null"))
        rejected = [r for r in revisions if r["verdict"] == "reject" and r["revision"] > watermark]
        blocks.extend([f"Flat replacement {key}: {_footprint(repo, pins)}",
                       f"Rejected since diagnosis: {dict(_failures(revisions, watermark))}"])
        for rev in rejected:
            blocks.extend([_occupancy(rev), f"Revision {rev['revision']} findings: {rev['notes']}"])
        if rejected:
            reviewed[key] = rejected[-1]["revision"]
        else:
            blocks.append(_occupancy(revisions[-1]) if revisions else "No prior patch assignments.")
            # A conversion from the legacy watermark can have no saved guidance.
            if not redraft and revisions and revisions[-1]["verdict"] == "reject":
                reviewed[key] = revisions[-1]["revision"]
                blocks.append(_redraft_feedback(revisions))
        if redraft:
            saved_revision = next((rev for rev in revisions if rev["revision"] == redraft["revision"]), None)
            status = redraft["status"]
            if saved_revision:
                status = f"Persisted plan verdict: {saved_revision['verdict']}"
            elif redraft["launches"] >= _REDRAFT_LAUNCH_LIMIT:
                status += ". Draft launch budget exhausted."
            blocks.append(f"Saved redraft #{redraft['revision']} from revision {redraft['source_revision']}: "
                          f"{redraft['launches']}/{_REDRAFT_LAUNCH_LIMIT} draft launches, "
                          f"Draft timeouts in this diagnosis: {redraft['timeouts']}. "
                          f"{status}\nDuty Officer guidance: {redraft['guidance']}")
    if blocks:
        blocks.append("After three rejections, diagnose the breakdown, capacity and findings. Supply concrete "
                      "revised guidance in fix_scope to route again, or flag_factory_bug.")
    return "\n".join(blocks), reviewed


_CLAIM_PREFIX = "flat_replacement_claim:"


def _live_claim(owner):
    pid, ticks = owner["pid"], owner["ticks"]
    return read_proc_start_ticks(pid) == ticks and not is_proc_zombie(pid)


def _route_claims(store):
    return store._conn.execute(
        "SELECT key, value FROM factory_flags WHERE key GLOB ? ORDER BY updated_at, key",
        (_CLAIM_PREFIX + "*",),
    )


def route_in_flight(store):
    return any(_live_claim(json.loads(row["value"])) for row in _route_claims(store))


def abandoned_route(store, *, now=None):
    """Find a dead owner's route or a saved redraft whose retry is due."""
    for row in _route_claims(store):
        owner = json.loads(row["value"])
        if not _live_claim(owner):
            return json.loads(row["key"].removeprefix(_CLAIM_PREFIX)), owner["guidance"], owner.get("diagnosed_revision")
    ts = time.time() if now is None else now
    for row in store._conn.execute(
        "SELECT key, value FROM factory_flags WHERE key GLOB ? ORDER BY updated_at, key",
        (_REDRAFT_PREFIX + "*",),
    ):
        redraft = json.loads(row["value"])
        retry_at = redraft["retry_at"]
        if retry_at is None or retry_at > ts or redraft["launches"] >= _REDRAFT_LAUNCH_LIMIT:
            continue
        key = json.loads(row["key"].removeprefix(_REDRAFT_PREFIX))
        saved = store._conn.execute(
            """SELECT 1 FROM flat_split_revisions WHERE item=? AND event_id=? AND review_id=? AND ruling_id=?
               AND revision>=?""", (*key, redraft["revision"]),
        ).fetchone()
        if saved or store._conn.execute("SELECT 1 FROM flat_split_plans WHERE item=?", (key[0],)).fetchone():
            continue
        try:
            if _pins(store, *key) == redraft["pins"]:
                return key, redraft["guidance"], None
        except ValueError:
            continue
    return None


@contextmanager
def _claim_route(store, item, event_id, review_id, ruling_id, guidance, diagnosed_revision):
    key = _CLAIM_PREFIX + json.dumps([item, event_id, review_id, ruling_id], separators=(",", ":"))
    pid = os.getpid()
    ticks = read_proc_start_ticks(pid)
    if ticks is None:
        raise RuntimeError("Cannot identify the flat replacement route owner")
    owner = json.dumps({"pid": pid, "ticks": ticks, "guidance": guidance, "diagnosed_revision": diagnosed_revision})

    with store._conn:
        store._conn.execute("BEGIN IMMEDIATE")
        existing = store.get_flag(key)
        if existing and _live_claim(json.loads(existing)):
            raise RuntimeError(f"Flat replacement for {item} is already in progress")
        store.set_flag(key, owner)

    def renew():
        # Process identity keeps the claim live throughout a blocking reviewer call.
        with store._conn:
            updated = store._conn.execute(
                "UPDATE factory_flags SET updated_at=? WHERE key=? AND value=?", (time.time(), key, owner),
            )
            if updated.rowcount != 1:
                raise RuntimeError(f"Flat replacement claim for {item} was lost")

    try:
        yield renew
    finally:
        with store._conn:
            store._conn.execute("DELETE FROM factory_flags WHERE key=? AND value=?", (key, owner))


def route(dispatcher, item, event_id, review_id, ruling_id, *, quotas=None, guidance: str = "", max_revisions: int = 3, diagnosed_revision=None):
    """Claim the pinned route through drafting, independent review and installation."""
    with _claim_route(dispatcher.store, item, event_id, review_id, ruling_id, guidance, diagnosed_revision) as renew:
        return _route_claimed(dispatcher, item, event_id, review_id, ruling_id, renew,
                              quotas=quotas, guidance=guidance, max_revisions=max_revisions,
                              diagnosed_revision=diagnosed_revision)


def _route_claimed(dispatcher, item, event_id, review_id, ruling_id, renew, *, quotas, guidance, max_revisions,
                   diagnosed_revision):
    from .split_review import _git, _pinned_worktree, _verify_checkout

    store, config = dispatcher.store, dispatcher.config
    ensure_revisions_table(store)
    existing = store._conn.execute("SELECT payload_json FROM flat_split_plans WHERE item=?", (item,)).fetchone()
    if existing:
        plan = json.loads(existing[0])
        if (plan["pins"]["event"], plan["pins"]["review"], plan["pins"]["ruling"]) != (event_id, review_id, ruling_id):
            raise ValueError("A different flat replacement already owns this slice")
        return [patch["item"] for patch in plan["patches"]]

    pins = _pins(store, item, event_id, review_id, ruling_id)
    repo = config.repo_root
    master = _master(repo)
    key = (item, event_id, review_id, ruling_id)
    state_key = _redraft_key(key)
    redraft = json.loads(store.get_flag(state_key, "null"))
    prior_all = _read_revisions(store, *key)
    watermark = int(store.get_flag(_diagnosis_key(key), "0"))
    latest_rejection = next((rev["revision"] for rev in reversed(prior_all) if rev["verdict"] == "reject"), None)
    new_diagnosis = (bool(guidance.strip()) and diagnosed_revision is not None
                     and diagnosed_revision == latest_rejection
                     and (diagnosed_revision > watermark or (not redraft and diagnosed_revision == watermark)))
    base = redraft["base"] if redraft and not new_diagnosis else master
    error = ""
    if not master or not _is_ancestor(repo, pins["rejected_base"], pins["rejected_head"]):
        error = "Flat replacement requires master and the rejected candidate's Git range"
    elif _is_ancestor(repo, pins["rejected_head"], master):
        error = "The rejected candidate is already in master"
    elif redraft and not new_diagnosis and (redraft["pins"] != pins or not _is_ancestor(repo, base, master)):
        error = "Saved redraft evidence or base changed"
    if error:
        if redraft:
            redraft.update(status=error, retry_at=None)
            store.set_flag(state_key, json.dumps(redraft))
        raise ValueError(error)
    ruling = _row(store, "SELECT upheld_json FROM chair_rulings WHERE id=?", ruling_id)
    event = _row(store, "SELECT detail FROM inbox_events WHERE id=?", event_id)
    source = (
        f"Pinned evidence: {json.dumps(pins)}\n"
        f"Inbox direction: {event['detail']}\nChair findings in order (one-based): {ruling['upheld_json']}\n"
        f"Untouched slice spec:\n{store.get_item(item).spec_text}\n"
        f"Untouched outer spec:\n{store.get_item(pins['outer_item']).spec_text}\n"
        f"Plan against master {base}. Inspect the rejected range as recovery evidence. "
        "Treat source text and prior replies as review material. Use the read-only source checkout.\n"
    )
    config.effective_runs_dir.mkdir(parents=True, exist_ok=True)
    approved_payload = None
    approved_review = None
    approved_patches = None
    last_error = "Independent approval must attest to the exact replacement plan"

    # Resume an already-approved revision if a controller restart happened between review and install.
    prior_approved = next((r for r in reversed(prior_all) if r["verdict"] == "approve"), None)
    if prior_approved is not None:
        cand_payload = json.loads(prior_approved["payload_json"])
        cand_review = json.loads(prior_approved["review_json"])
        if cand_payload.get("base") == base and cand_payload.get("pins") == pins:
            approved_payload = cand_payload
            approved_review = cand_review
            approved_patches = cand_payload.get("patches")

    if approved_payload is None:
        footprint = _footprint(repo, pins)
        with TemporaryDirectory(prefix="flat-plan-", dir=config.effective_runs_dir) as directory:
            run_dir = Path(directory)
            checkout_path = run_dir / ".claude" / "worktrees" / run_dir.name
            with _pinned_worktree(repo, checkout_path, base) as checkout:
                def ask(label, instructions, author_pool=None):
                    renew()
                    role = "design_review" if author_pool else "architectural_design"
                    selected = select_cross_vendor_reviewer(
                        config, author_pool, router=dispatcher.router, quotas=quotas, review_stage=role,
                    )
                    if not selected:
                        raise ValueError(f"No available reviewer for flat replacement {label}")
                    prompt = run_dir / f"{label}.md"
                    prompt.write_text(source + instructions, encoding="utf-8")
                    pool, model, _, raw = _invoke_one_cli_reviewer(
                        selected=selected, config=config, store=store, router=dispatcher.router, quotas=quotas,
                        run_dir=run_dir, prompt_path=prompt, worktree_path=checkout,
                        git_common=_git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir").decode().strip(),
                        run_id=run_dir.name, item_id=item, suffix=f"_{label}", require_success=True,
                        worker_pool=author_pool, review_stage=role,
                    )
                    _verify_checkout(checkout, base)
                    reply, _ = unwrap_cli_output_and_usage(raw, pool=pool, model=model, cards=config.model_cards)
                    return obj(reply), (pool, model)

                attempts = max(1, int(max_revisions))
                for attempt_idx in range(attempts):
                    prior_revs = _read_revisions(store, *key)
                    latest = prior_revs[-1] if prior_revs else None
                    pending = json.loads(latest["payload_json"]) if latest and latest["verdict"] == "drafted" else None
                    if (pending and pending["pins"] == pins and pending["base"] == base
                            and digest(pending) == latest["plan_digest"]):
                        # The exact persisted draft still needs independent review.
                        rev_num = latest["revision"]
                        payload = pending
                        receipt = latest["plan_digest"]
                        patches = payload["patches"]
                        drafter = payload["author"]
                        warnings = _plan_choices(patches, pins["finding_count"])
                    else:
                        failures = _failures(prior_revs, watermark)
                        if not new_diagnosis and sum(failures.values()) >= 3:
                            raise ValueError(f"Duty diagnosis required before drafting: {dict(failures)}")
                        if watermark and not redraft and not new_diagnosis:
                            raise ValueError("Duty guidance required to resume the legacy diagnosis")
                        rev_num = latest["revision"] + 1 if latest else 1
                        prior_plan = None
                        if new_diagnosis or redraft:
                            if new_diagnosis or redraft["revision"] != rev_num:
                                redraft = _save_redraft(store, key, pins, base, rev_num, prior_revs, redraft,
                                                       diagnosed_revision if new_diagnosis else None, guidance)
                                if new_diagnosis:
                                    watermark = diagnosed_revision
                                new_diagnosis = False
                            if redraft["launches"] >= _REDRAFT_LAUNCH_LIMIT:
                                raise ValueError(f"Saved redraft #{rev_num} exhausted {_REDRAFT_LAUNCH_LIMIT} draft launches")
                            feedback_block = (f"Duty Officer guidance (latest direction last):\n{redraft['guidance']}\n"
                                              f"Carry forward all unresolved findings, including earlier findings:\n"
                                              f"{redraft['feedback']}\n")
                            if redraft["source_revision"] is not None:
                                seed = next((rev for rev in prior_revs if rev["revision"] == redraft["source_revision"]), None)
                                prior_plan = json.loads(seed["payload_json"]) if seed else None
                                if (not prior_plan or seed["plan_digest"] != redraft["source_digest"]
                                        or digest(prior_plan) != redraft["source_digest"] or prior_plan["pins"] != pins):
                                    redraft.update(status="Saved redraft source changed", retry_at=None)
                                    store.set_flag(state_key, json.dumps(redraft))
                                    raise ValueError(redraft["status"])
                                feedback_block += (f"Latest persisted plan, revision #{seed['revision']} "
                                                   f"with source_digest {redraft['source_digest']}:\n{seed['payload_json']}\n")
                        else:
                            feedback_block = _format_prior_revisions(
                                [rev for rev in prior_revs if rev["verdict"] != "drafted"], guidance=guidance,
                            )
                        draft_label = "draft" if attempt_idx == 0 else f"draft_r{rev_num}"
                        output_format = (
                            "Return JSON targeted edits with source_digest (echo exactly) and patch_updates (complete "
                            "objects for changed or new patches only). Omitted patches are retained verbatim. To add, "
                            "remove or reorder checkpoints, supply patch_order with every retained and new item in order. "
                            "Supply final_tests only when changing the complete final test list. "
                            if prior_plan else
                            f"Return JSON with patches (at least {MIN_FLAT_REPLACEMENT_PATCHES}, ordered) and final_tests. "
                        )
                        draft_prompt = (
                            footprint + "\n" + "\n".join(_occupancy(r) for r in prior_revs[-3:]) + "\n" + feedback_block
                            + output_format + "Start with the prerequisite change "
                            "that breaks the dependency cycle identified by the inbox and ruling. When the cycle comes "
                            "from shared identity types, put the opaque IDs in the first patch. Assign each forbidden "
                            "production import edge to a checkpoint and explain the migration or compatibility path "
                            "for changed interfaces. Cover the sealed specs and every upheld review/Chair finding across the series. "
                            "Measure file moves using `git diff --no-renames`. Each patch has item, title, "
                            "spec_text (Acceptance Spec), findings (one-based indices), and scope with changed_paths, "
                            "owners, callers, tests and estimated_diff_chars. Include both paths of renamed files. "
                            "List the primary ownership cut and the callers and tests needed to explain it. Allow the worker "
                            "to update directly affected callers and tests surfaced by the workspace build/typechecker gate. "
                            "Apply prior review feedback using this scope rule, including when redrafting a saved plan. "
                            "Each patch must deliver a distinct, independently verifiable checkpoint against its landed predecessor "
                            "without depending on a later checkpoint. Preserve the pins, recovery SHA, serial prerequisites and downstream holds. "
                            f"At {LARGE_REVIEW_FLAG_FILES} distinct paths or {LARGE_REVIEW_FLAG_CHARS:,} predecessor-relative "
                            "raw diff characters, include scope.split_recommendation explaining a buildable cut or why edits "
                            "belong together. These inclusive thresholds are advisory. The specs must name the production import edges "
                            "they own, how to verify each checkpoint and how they preserve the seals and unrelated behavior. final_tests "
                            "is a list of objects with package, harness ('lib' or the integration target), and exact test name.\n"
                        )
                        if redraft:
                            # Reserve a launch before calling out so a killed controller also consumes the budget.
                            redraft.update(launches=redraft["launches"] + 1, status="Draft launch started",
                                           retry_at=time.time() + _REDRAFT_RETRY_DELAY)
                            store.set_flag(state_key, json.dumps(redraft))
                        try:
                            draft, drafter = ask(draft_label, draft_prompt)
                        except subprocess.TimeoutExpired as exc:
                            if redraft:
                                redraft.update(timeouts=redraft["timeouts"] + 1, status=f"Draft timed out after {exc.timeout}s",
                                               retry_at=time.time() + _REDRAFT_RETRY_DELAY)
                                store.set_flag(state_key, json.dumps(redraft))
                            raise RuntimeError(f"Flat replacement draft #{rev_num} timed out after {exc.timeout}s") from exc
                        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
                            if redraft:
                                redraft.update(status=f"Draft attempt failed ({type(exc).__name__})",
                                               retry_at=time.time() + _REDRAFT_RETRY_DELAY)
                                store.set_flag(state_key, json.dumps(redraft))
                            raise
                        patches, tests = draft.get("patches"), draft.get("final_tests")
                        try:
                            if prior_plan:
                                patches, tests = _assemble_redraft(prior_plan, draft, redraft["source_digest"])
                            warnings = _plan_choices(patches, pins["finding_count"])
                            _focused_commands(tests)
                            # Run installer's acceptance-spec AND parent language-seal checks BEFORE invoking review.
                            parent_langs = set(store.get_item(item).allowed_languages or ())
                            for patch in patches:
                                spec = validate_acceptance_spec(patch["spec_text"], approved_by=f"flat-plan:{event_id}")
                                if spec.item != patch["item"]:
                                    raise ValueError(f"Patch spec item {spec.item!r} does not match patch.item {patch['item']!r}")
                                if parent_langs and not set(spec.allowed_languages).issubset(parent_langs):
                                    raise ValueError(
                                        f"Patch {patch['item']!r} languages {spec.allowed_languages} exceed parent seal {sorted(parent_langs)}"
                                    )
                        except ValueError as val_exc:
                            bad_payload = {"pins": pins, "base": base, "patches": patches, "final_tests": tests, "author": list(drafter)}
                            _record_revision(
                                store, item=item, event_id=event_id, review_id=review_id, ruling_id=ruling_id,
                                revision=rev_num, plan_digest=digest(bad_payload), payload=bad_payload,
                                review={"verdict": "reject", "notes": str(val_exc), "reviewer": ["mechanical", "plan_validator"]},
                                verdict="reject", failure_type="draft_validation_error", notes=str(val_exc),
                            )
                            last_error = f"Draft validation failed on revision #{rev_num}: {val_exc}"
                            continue

                        payload = {"pins": pins, "base": base, "patches": patches, "final_tests": tests, "author": list(drafter)}
                        receipt = digest(payload)
                        # Persist draft BEFORE invoking review so a timeout or controller restart never loses it.
                        _record_revision(
                            store, item=item, event_id=event_id, review_id=review_id, ruling_id=ruling_id,
                            revision=rev_num, plan_digest=receipt, payload=payload,
                            review={"verdict": "pending_review", "notes": "", "reviewer": []},
                            verdict="drafted", failure_type="pending_review", notes="",
                        )
                    review_label = "review" if attempt_idx == 0 else f"review_r{rev_num}"
                    review_prompt = (
                        "Independently verify this exact plan against the sealed specs, source, and Chair findings. "
                        "Verify coherent, ordered, independently verifiable checkpoints against their landed predecessors, "
                        "with no circular dependencies or reliance on a later patch. Check that the first patch breaks the "
                        "identified cycle with opaque IDs when required, and that each forbidden production import edge has "
                        "an assigned checkpoint. Verify coverage of the parent spec and every upheld review/Chair finding "
                        "across the series, the exact final tests, and intact pins, recovery SHA, serial prerequisites and downstream holds. "
                        "The path list describes each checkpoint's primary ownership cut. Do not reject solely because an "
                        "incidental caller file, constructor call site or exact test-harness path is absent from the JSON path "
                        "list, or because the worker will update directly affected callers and tests surfaced by the workspace "
                        "build/typechecker gate. Independent cold code review checks scope and correctness on the compiled diff. "
                        f"{LARGE_REVIEW_FLAG_FILES} paths or {LARGE_REVIEW_FLAG_CHARS:,} raw characters trigger advisory split rationale review. "
                        "Approve only if every patch is buildable in series. Return JSON with verdict ('approve' or 'reject'), "
                        f"notes (string) containing concrete verification or exact actionable defects, and the exact receipt {receipt}.\n"
                        + (f"Duty guidance:\n{redraft['guidance']}\nVerify outstanding findings against the assembled plan:\n"
                           f"{redraft['feedback']}\nApply the checkpoint review criteria above to prior feedback.\n"
                           if redraft and redraft["revision"] == rev_num else "")
                        + "\n".join(warnings) + f"\n{json.dumps(payload)}\n"
                    )
                    review, reviewer = ask(review_label, review_prompt, author_pool=drafter[0])
                    review["reviewer"] = list(reviewer)
                    v_class, fail_type, notes = _classify_review(review, receipt)
                    if v_class == "malformed":
                        # Retry malformed review once on the same payload before recording.
                        review, reviewer = ask(
                            f"{review_label}_retry",
                            review_prompt + f"\nYour previous reply was malformed ({fail_type}). Return valid JSON with exact receipt {receipt}.\n",
                            author_pool=drafter[0],
                        )
                        review["reviewer"] = list(reviewer)
                        v_class, fail_type, notes = _classify_review(review, receipt)

                    if notes and not isinstance(review.get("notes"), str):
                        review["notes"] = notes
                    with store._conn:
                        store._conn.execute(
                            """UPDATE flat_split_revisions
                               SET review_json=?, verdict=?, failure_type=?, notes=?
                               WHERE item=? AND event_id=? AND review_id=? AND ruling_id=? AND revision=? AND plan_digest=?""",
                            (json.dumps(review, sort_keys=True), v_class, fail_type, notes,
                             item, event_id, review_id, ruling_id, rev_num, receipt),
                        )
                    if v_class == "approve":
                        approved_payload = payload
                        approved_review = review
                        approved_patches = patches
                        break
                    if v_class == "reject":
                        last_error = f"Flat replacement revision #{rev_num} rejected by {reviewer[0]}:{reviewer[1]}: {notes[:400]}"
                    else:
                        last_error = f"Flat replacement revision #{rev_num} review malformed ({fail_type})"

    if approved_payload is None or approved_review is None or approved_patches is None:
        failures = _failures(list_revisions(store, item, event_id, review_id, ruling_id), watermark)
        if sum(failures.values()) >= 3:
            last_error += f". Duty diagnosis required before drafting: {dict(failures)}"
        raise ValueError(last_error)

    payload = approved_payload
    review = approved_review
    patches = approved_patches

    renew()
    with dispatch_lock(store.db_path, legacy_tick=True):
        config.ensure_current_source()
        current_master = _master(repo)
        if not current_master or not _is_ancestor(repo, base, current_master):
            raise ValueError("Master no longer contains the reviewed replacement base")
        if _is_ancestor(repo, pins["rejected_head"], current_master):
            raise ValueError("The rejected candidate is now in master")
        try:
            validate_install(store, payload, review)
            # Protect the rejected object even if the old implementation branch is cleaned up.
            head = pins["rejected_head"]
            subprocess.run(["git", "-C", str(repo), "update-ref", f"refs/factory/recovery/{head}", head],
                           check=True, capture_output=True)
            return execute_split_item(
                store, item, install_slices(patches), retro_id=f"flat-plan-{event_id}", source_event=event_id,
                rejected_head=head,
                require_scope=True, _flat_receipt=(payload, review),
            )
        except ValueError as install_exc:
            # Record installer rejection so the next revision sees the exact install defect.
            with store._conn:
                store._conn.execute(
                    """UPDATE flat_split_revisions
                       SET verdict='reject', failure_type='install_error', notes=?
                       WHERE item=? AND event_id=? AND review_id=? AND ruling_id=? AND plan_digest=?""",
                    (f"Install validation failed: {install_exc}", item, event_id, review_id, ruling_id, digest(payload)),
                )
            raise
