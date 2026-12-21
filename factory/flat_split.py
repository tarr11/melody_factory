"""Reviewed replacement plans and patch revisions at the existing split depth."""

from collections import Counter
from contextlib import contextmanager
from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
from tempfile import TemporaryDirectory
import time

from .development_plans import obj
from .repair_history import RECONSIDERATION_QUESTION, build_repair_history_context
from .reviewed_handoffs import digest
from .reviewer import (
    LARGE_REVIEW_FLAG_CHARS, LARGE_REVIEW_FLAG_FILES, _invoke_one_cli_reviewer,
    review_diff_sha256, select_cross_vendor_reviewer,
)
from .retrospective_split import (
    MIN_FLAT_REPLACEMENT_PATCHES,
    COMPLETION_HOLD, _DISPOSITION_ONLY, _assess_slice_scope, _is_ancestor, _master, _next_slice_position,
    admission_allowed as split_admission_allowed, dispatch_base, execute_split_item, get_slice, get_split, insert_slice,
)
from .spec import compute_spec_sha256, validate_acceptance_spec, verify_untouched_spec
from .split_review_cargo import (
    MAX_EXACT_TESTS_PER_BATCH, MAX_LIBRARY_SUITE_TESTS, MAX_SUITE_REQUIREMENTS, WORKSPACE_CHECK,
    exact_test_batches, missing_cargo_checks, required_cargo_checks, suite_commands,
)
from .state import dispatch_lock, is_proc_zombie, read_proc_start_ticks, round_cap_park
from .usage import unwrap_cli_output_and_usage


_IMPORT_CYCLE_RE = re.compile(
    r"(?i)\b(?:(?:dependency|import|module|crate|package)[- ]cycles?|cyclic (?:dependenc|import)\w*"
    r"|circular (?:dependenc|import)\w*|opaque[- ]ids?|import[- ]edges?|forbidden (?:production )?imports?"
    r"|production imports?)\b"
)


def involves_import_cycle(text: str) -> bool:
    """Whether the evidence names a dependency cycle, opaque-ID cut or forbidden import edge to repair."""
    return bool(_IMPORT_CYCLE_RE.search(text or ""))


def _row(store, sql, value):
    row = store._conn.execute(sql, (value,)).fetchone()
    if not row:
        raise ValueError(f"Missing flat replacement evidence for {value!r}")
    return dict(row)


def _installed_patch_pins(store, target, outer, installed):
    owner = store.get_item(installed["target"])
    held = get_split(store, installed["target"])
    plan, approval = (json.loads(installed[key]) for key in ("payload_json", "review_json"))
    pins = plan["pins"]
    parts = _active_patches(plan, _patch_revisions(store, installed["target"]))
    index = installed["position"]
    order = [part["item"] for part in parts]
    predecessor = order[index - 1:index] if index > 0 else []
    recorded = _active_flat_patch_rows(store, installed["target"])
    if (not owner or not held or held["completion_review_json"] or owner.status != "paused_escalated"
            or owner.park_reason != COMPLETION_HOLD or held["spec_sha"] != pins["slice_spec"]
            or (pins["item"], pins["outer_item"], pins["event"]) != (owner.item, outer.item, installed["source_event"])
            or not seals_current(store, owner.item) or held["source_event"] != pins["event"]
            or held["rejected_head"] != pins["rejected_head"] or approval.get("verdict") != "approve"
            or approval.get("receipt") != digest(plan) or not _normalize_review_notes(approval.get("notes"))
            or [tuple(row) for row in recorded] != list(zip(order, range(len(order))))
            or not 0 <= index < len(parts) or order[index] != target.item
            or compute_spec_sha256(parts[index]["spec_text"]) != target.spec_sha256
            or store._conn.execute("SELECT 1 FROM flat_split_patch_replacements WHERE item=?", (target.item,)).fetchone()
            or target.depends_on != tuple(dict.fromkeys([*pins["prerequisites"], *predecessor]))
            or owner.depends_on != tuple(dict.fromkeys([*pins["prerequisites"], *order]))):
        raise ValueError("Flat patch revision requires its current installed plan receipt, order and held seals")
    from .reviewed_handoffs import admission_allowed
    if (target.pipeline_stage != "build" or target.atomic_group or get_split(store, target.item)
            or not admission_allowed(store, target.item, landing=False)
            or store._conn.execute("SELECT 1 FROM worktree_locks WHERE item=?", (target.item,)).fetchone()
            or store._conn.execute("SELECT 1 FROM runs WHERE item=? AND status IN ('running','reviewing')",
                                   (target.item,)).fetchone()):
        raise ValueError("Flat patch revision requires an idle, admissible patch")
    return {"target": owner.item, "position": index, "receipt": approval["receipt"],
            "target_spec": owner.spec_sha256, "approval": digest(approval), "paused_at": target.updated_at}


def _active_flat_patch_rows(store, target):
    return store._conn.execute(
        "SELECT item, position FROM flat_split_patches WHERE target=? "
        "AND item NOT IN (SELECT item FROM flat_split_patch_replacements) ORDER BY position", (target,),
    ).fetchall()


def _paused_slice(store, item):
    target = store.get_item(item)
    slot = _row(store, "SELECT * FROM retrospective_slices WHERE item=?", item)
    outer = store.get_item(slot["parent"])
    split = get_split(store, slot["parent"])
    if (not target or not outer or not split or target.status not in {"paused_diagnosis", "paused_escalated", "parked"}
            or outer.status != "paused_escalated" or outer.park_reason != COMPLETION_HOLD
            or split["completion_review_json"] or target.spec_sha256 != slot["spec_sha"]
            or outer.spec_sha256 != split["spec_sha"]
            or not all(row.spec_approved_by and row.spec_text for row in (target, outer))
            or list(target.depends_on) != json.loads(slot["depends_on_json"])):
        raise ValueError("Flat replacement requires a paused slice and current parent and slice seals")
    for row in (target, outer):
        verify_untouched_spec(row.spec_sha256, row.spec_text)
    return target, outer, slot


def _pins(store, item, event_id, review_id, ruling_id):
    if store._conn.execute("SELECT 1 FROM flat_split_patch_revisions WHERE event_id=?", (event_id,)).fetchone():
        raise ValueError("This flat patch revision is already installed")
    target, outer, slot = _paused_slice(store, item)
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
    from .authority import effective_ruling_findings, supersessions_digest

    findings = json.loads(ruling["upheld_json"])
    if not findings:
        raise ValueError("A flat replacement requires upheld findings")
    active_sups = store.active_supersessions(item, spec_sha256=slot["spec_sha"])
    open_pairs = effective_ruling_findings(
        store, item, ruling_id, findings, active_supersessions=active_sups,
    )
    if not open_pairs:
        raise ValueError("A flat replacement requires active (non-superseded) upheld findings")
    open_indices = [idx + 1 for idx, _ in open_pairs]
    pins = {
        "item": item, "outer_item": outer.item, "outer_spec": outer.spec_sha256, "slice_spec": target.spec_sha256,
        "prerequisites": list(target.depends_on), "event": event_id, "review": review_id, "ruling": ruling_id,
        "evidence": digest([event, review, ruling]), "rejected_head": head,
        "rejected_base": review["review_base_sha"], "finding_count": len(findings),
    }
    if active_sups:
        pins["active_findings"] = open_indices
        pins["supersessions"] = supersessions_digest(active_sups)
    installed = store._conn.execute(
        "SELECT f.position, f.target, p.* FROM flat_split_patches f JOIN flat_split_plans p ON p.item=f.target "
        "WHERE f.item=?", (item,),
    ).fetchone()
    if installed:
        from .multipart_recovery import checkpoint_authorization

        if store._conn.execute(
            "SELECT 1 FROM flat_split_patch_revisions WHERE item=? AND rejected_head=?", (item, head),
        ).fetchone():
            raise ValueError("A flat patch revision for this rejected head is already installed")
        if (review["stage"] != "diff_review" or event["created_at"] < max(review["created_at"], ruling["created_at"])
                or not re.fullmatch(r"[a-f0-9]{64}", review["diff_sha256"] or "")
                or store._conn.execute("SELECT 1 FROM flat_split_plans WHERE source_event=?", (event_id,)).fetchone()):
            raise ValueError("Flat patch revision requires a current decision for the rejected diff")
        pins["installed_patch"] = _installed_patch_pins(store, target, outer, installed)
        pins["rejected_diff"] = review["diff_sha256"]
        pins["upheld"] = findings
        checkpoint = checkpoint_authorization(store, target, run, event, review, ruling, pins["installed_patch"])
        if not target.on_milestone and target.round_count >= target.max_rounds:
            if checkpoint is None or not round_cap_park(target) or target.round_count != target.max_rounds:
                raise ValueError("Flat patch revision requires a build round or a current Steward checkpoint")
            pins["checkpoint"] = checkpoint
    return pins


def _required_finding_indices(pins_or_count) -> set[int]:
    if isinstance(pins_or_count, dict):
        if "active_findings" in pins_or_count:
            return {int(i) for i in pins_or_count["active_findings"]}
        return set(range(1, int(pins_or_count["finding_count"]) + 1))
    if isinstance(pins_or_count, (set, list, tuple)):
        return {int(i) for i in pins_or_count}
    return set(range(1, int(pins_or_count) + 1))


def _plan_choices(patches, expected_findings):
    if not isinstance(patches, list) or len(patches) < MIN_FLAT_REPLACEMENT_PATCHES:
        raise ValueError(f"A flat replacement requires at least {MIN_FLAT_REPLACEMENT_PATCHES} ordered patches")
    for patch in patches:
        if (not isinstance(patch, dict)
                or any(not isinstance(patch.get(key), str) or not patch[key].strip()
                       for key in ("item", "title", "spec_text"))
                or not isinstance(patch.get("scope"), dict)):
            raise ValueError("Each replacement patch needs an identity, spec and scope map")
    return _scope_choices(((patch["item"], patch) for patch in patches), expected_findings, allow_empty=True)


def _scope_choices(parts, expected_findings, *, allow_empty):
    warnings = []
    required = _required_finding_indices(expected_findings)
    assigned = set()
    for name, part in parts:
        _, oversized, rationale = _assess_slice_scope(name, part.get("scope"))
        if oversized:
            warnings.append(f"Advisory for {name}: {oversized}. {rationale}")
        for path in part["scope"]["changed_paths"]:
            if path.strip() != path or PurePosixPath(path).is_absolute() or ".." in PurePosixPath(path).parts:
                raise ValueError(f"Invalid repository path {path!r}")
        findings = part.get("findings")
        if (not isinstance(findings, list) or (not findings and not allow_empty) or any(
                type(index) is not int or index not in required for index in findings)):
            raise ValueError("Each scope must identify the upheld findings it addresses")
        assigned.update(findings)
    if assigned != required:
        raise ValueError("The patches must cover every upheld finding")
    return warnings


_PATCH_SCOPES = {
    "audit": "Trace the complete production dependency and import audit, including indirect edges, exclusions and negative cases.",
    "ownership": "Verify the sealed ownership and call paths, including affected finalization entry points and their callers.",
    "diagnostics": "Verify failure and diagnostic behavior, including boundary cases and exact regression tests.",
}


def _normalize_draft_acceptance(scopes):
    """Normalize only new drafts, before hashing, persistence or independent review."""
    if isinstance(scopes, list):
        for part in scopes:
            evidence = part.get("acceptance") if isinstance(part, dict) else None
            if isinstance(evidence, list) and evidence and all(isinstance(s, str) and s.strip() for s in evidence):
                part["acceptance"] = "\n".join(evidence)


_AMENDMENT_KEYS = ("retires", "retired_tests", "patch_specs")
SUITE_REQUIREMENT_PROMPT = (
    f"suite_requirements lists 1–{MAX_SUITE_REQUIREMENTS} required suites separately from exact focused tests. "
    "Use package and harness for each complete required integration harness, including siblings without focused cases. "
    f"For harness 'lib', omit module for a complete library with 1–{MAX_LIBRARY_SUITE_TESTS} listed tests. "
    f"For larger libraries, specify module paths with 1–{MAX_LIBRARY_SUITE_TESTS} matching tests each. "
    "Each module filter must match only tests starting with that module path and '::'. Cover the sealed criteria. "
)


def _check_amendment(payload, body="scopes"):
    """Amendment fields exist only on a patch revision that names what it retires."""
    amendment = body == "scopes" and "retires" in payload
    allowed = {"pins", "base", "final_tests", "author", body, *(_AMENDMENT_KEYS if amendment else ())}
    if body == "patches" and "suite_requirements" in payload:
        allowed.add("suite_requirements")
        suite_commands(payload["suite_requirements"])
    if unexpected := sorted(set(payload) - allowed):
        raise ValueError(f"Unexpected flat replacement fields {unexpected}; only a patch revision that retires may amend")
    if not amendment:
        return False
    retires, tests, specs = (payload.get(key, []) for key in _AMENDMENT_KEYS)
    if (not isinstance(retires, list) or not retires
            or any(not isinstance(term, str) or term != term.strip() or len(term) < 4 for term in retires)):
        raise ValueError("retires must list the exact retired tools or requirements")
    if tests != []:
        _focused_commands(tests)
    _check_patch_specs(specs)
    return True


def _check_patch_specs(specs):
    if (not isinstance(specs, list) or any(
            not isinstance(spec, dict) or set(spec) != {"item", "spec_text"}
            or not all(isinstance(value, str) and value.strip() for value in spec.values()) for spec in specs)
            or len({spec["item"] for spec in specs}) != len(specs)):
        raise ValueError("patch_specs needs one complete spec_text per distinct patch item")


_SIBLING_KEYS = {"pins", "base", "author", "replacement_patches", "final_tests", "patch_specs"}
_PAUSED = {"paused_diagnosis", "paused_escalated", "parked"}
_OPEN = _PAUSED | {"queued"}


def _approved_sibling_replacement(payload, review):
    """Require one independent approval of this exact same-depth replacement. It may add guardrails, never retire."""
    if unexpected := sorted(set(payload) - _SIBLING_KEYS):
        raise ValueError(f"Unexpected flat replacement fields {unexpected}; a sibling replacement may only add patch_specs")
    if payload.get("final_tests") != []:
        _focused_commands(payload.get("final_tests"))
    _check_patch_specs(payload.get("patch_specs", []))
    receipt, reviewer = digest(payload), review.get("reviewer")
    if (review.get("verdict") != "approve" or review.get("receipt") != receipt
            or not _normalize_review_notes(review.get("notes")) or not isinstance(reviewer, list)
            or len(reviewer) != 2 or not all(isinstance(value, str) and value.strip() for value in reviewer)):
        raise ValueError("A sibling replacement requires independent approval of its exact receipt")
    return receipt


def _scope_kinds(scopes, amendment):
    kinds = [part.get("kind") for part in scopes if isinstance(part, dict)] if isinstance(scopes, list) else []
    expected = [kind for kind in _PATCH_SCOPES if not amendment or kind in kinds]
    return kinds if kinds and len(kinds) == len(scopes) and kinds == expected else []


def _patch_choices(scopes, finding_count, amendment=False):
    if (not _scope_kinds(scopes, amendment) or any(
            set(part) != {"kind", "scope", "findings", "acceptance"}
            or not isinstance(part["acceptance"], str) or not part["acceptance"].strip() for part in scopes)):
        raise ValueError("A flat patch revision requires ordered audit, ownership and diagnostics scopes with acceptance evidence")
    return _scope_choices(((part["kind"], part) for part in scopes), finding_count, allow_empty=True)


def _check_revision_tests(payload):
    # An amendment may only retire, so its additions can be empty.
    if "retires" not in payload or payload.get("final_tests") != []:
        _focused_commands(payload.get("final_tests"))


def _scope_receipt(receipt, kind):
    return digest({"revision": receipt, "scope": kind})


def _approved_receipt(payload, review):
    """Require each ordered scope's independent approval of this exact revision."""
    kinds = _scope_kinds(payload.get("scopes"), _check_amendment(payload))
    receipt = digest(payload)
    approvals = review.get("scopes")
    if (not kinds or review.get("verdict") != "approve" or review.get("receipt") != receipt
            or not isinstance(approvals, list) or len(approvals) != len(kinds)
            or any(not isinstance(entry, dict) or entry.get("kind") != kind
                   or _classify_review(entry, _scope_receipt(receipt, kind))[0] != "approve"
                   or not isinstance(entry.get("reviewer"), list) or len(entry["reviewer"]) != 2
                   or not all(isinstance(value, str) and value.strip() for value in entry["reviewer"])
                   for kind, entry in zip(kinds, approvals))):
        raise ValueError("Each ordered patch scope requires independent approval of its exact receipt")
    return receipt


def _approval_recorded(store, pins, receipt, payload_json, review_json):
    return bool(store._conn.execute(
        "SELECT 1 FROM flat_split_revisions WHERE item=? AND event_id=? AND review_id=? AND ruling_id=? "
        "AND plan_digest=? AND verdict='approve' AND payload_json=? AND review_json=?",
        (pins["item"], pins["event"], pins["review"], pins["ruling"], receipt, payload_json, review_json),
    ).fetchone())


def _install_patch_revision(store, repo, payload, review):
    pins = payload["pins"]
    if not pins.get("installed_patch"):
        raise ValueError("Flat patch revision requires installed patch evidence")
    if "replacement_patches" in payload:
        return install_sibling_replacement(store, repo, payload, review)
    item, event = pins["item"], pins["event"]
    receipt = _approved_receipt(payload, review)
    amendment = _check_amendment(payload)
    _patch_choices(payload.get("scopes"), pins, amendment)
    _check_revision_tests(payload)
    ts = time.time()
    payload_json, review_json = (json.dumps(value, sort_keys=True) for value in (payload, review))
    with store.review_application():
        if not _approval_recorded(store, pins, receipt, payload_json, review_json):
            raise ValueError("Flat patch revision approval is missing from the reviewed revision history")
        if (pins != _pins(store, item, event, pins["review"], pins["ruling"])
                or (pins.get("checkpoint") and payload["base"] != pins["rejected_base"])
                or payload["base"] != dispatch_base(store, repo, get_slice(store, item))):
            raise ValueError("Flat patch revision evidence or required base changed during review")
        reseals = _amended_specs(store, payload) if amendment else []
        _protect_recovery(repo, pins["rejected_head"])
        store._conn.execute(
            "INSERT INTO flat_split_patch_revisions VALUES (?,?,?,?,?,?)",
            (event, item, pins["rejected_head"], payload_json, review_json, ts),
        )
        _reseal(store, reseals, pins["installed_patch"]["target"], ts)
        if pins.get("checkpoint"):
            # Consume the Steward's one-attempt decision with the approved revision.
            store._conn.execute("UPDATE work_items SET max_rounds=round_count+1 WHERE item=?", (item,))
        store.update_item_state(item, status="queued", consecutive_failures=0, last_failure_sig=None,
                                diagnosis_note=f"Reviewed flat patch revision {receipt} for inbox #{event}",
                                park_reason=None, branch_ref=None, head_sha=None, review_verdict=None,
                                review_reason=None, now=ts)
        store.resolve_inbox_event(event, f"Reviewed flat patch revision scheduled: {item}", now=ts)
    return [item]


def _reseal(store, specs, target, ts):
    """Only a validated amendment reseals, and only installed child patches. Parent seals never change."""
    for spec in specs:
        for sql, args in (
            ("UPDATE work_items SET spec_text=?, spec_sha256=?, allowed_languages=?, updated_at=? WHERE item=?",
             (spec.raw_text, spec.spec_sha256, ",".join(spec.allowed_languages), ts, spec.item)),
            ("UPDATE retrospective_slices SET spec_sha=? WHERE item=?", (spec.spec_sha256, spec.item)),
        ):
            done = store._conn.execute(sql + " AND item IN (SELECT item FROM flat_split_patches WHERE target=?)",
                                       (*args, target))
            if done.rowcount != 1:
                raise ValueError(f"Amendment may reseal only installed child patches, not {spec.item!r}")


def _idle(store, row, statuses):
    return bool(row and row.status in statuses and row.pipeline_stage == "build" and not row.atomic_group
                and not store._conn.execute("SELECT 1 FROM worktree_locks WHERE item=?", (row.item,)).fetchone()
                and not store._conn.execute("SELECT 1 FROM runs WHERE item=? AND status IN ('running','reviewing')",
                                            (row.item,)).fetchone())


def _sibling_specs(store, owner, outer, split, payload):
    """Seal each replacement exactly as admission will, and check any guardrails on other open idle patches."""
    pins, slugs = payload["pins"], {row.item.lower().replace(".", "-") for row in store.list_items()}
    new = []
    for patch in payload["replacement_patches"]:
        slug = patch["item"].lower().replace(".", "-")
        spec = validate_acceptance_spec(patch["spec_text"], approved_by=f"retro-split:{split['retro_id']}")
        if (slug in slugs or spec.item != patch["item"] or _DISPOSITION_ONLY.search(patch["spec_text"])
                or any(not set(spec.allowed_languages) <= set(row.allowed_languages) for row in (owner, outer))):
            raise ValueError(f"Replacement patch {patch['item']!r} reuses an item slug, changes identity, "
                             "is disposition-only or exceeds the sealed languages")
        slugs.add(slug)
        new.append(spec)
    others = {row[0] for row in _active_flat_patch_rows(store, owner.item)} - {pins["item"]}
    specs = payload.get("patch_specs", [])
    if any(spec["item"] not in others or not _idle(store, store.get_item(spec["item"]), _OPEN)
           or _DISPOSITION_ONLY.search(spec["spec_text"]) for spec in specs):
        raise ValueError("patch_specs may amend only other open, idle, installed patches that deliver a change")
    return new, _validate_patch_specs(owner, specs, pins["event"])


def install_sibling_replacement(store, repo, payload, review):
    """Replace one unlanded installed patch with reviewed same-depth siblings. The caller holds the dispatch lock."""
    pins = payload["pins"]
    item, event = pins["item"], pins["event"]
    receipt = _approved_sibling_replacement(payload, review)
    patches = payload["replacement_patches"]
    ids = [patch["item"] for patch in patches]
    _plan_choices(patches, pins)
    ts = time.time()
    payload_json, review_json = (json.dumps(value, sort_keys=True) for value in (payload, review))
    with store.review_application():
        if not _approval_recorded(store, pins, receipt, payload_json, review_json):
            raise ValueError("Sibling replacement approval is missing from the reviewed revision history")
        if (pins != _pins(store, item, event, pins["review"], pins["ruling"])
                or payload["base"] != dispatch_base(store, repo, get_slice(store, item))
                or store._conn.execute("SELECT 1 FROM flat_split_patch_replacements WHERE item=?", (item,)).fetchone()):
            raise ValueError("Sibling replacement evidence or required base changed during review")
        owner, outer, target = (store.get_item(name) for name in (pins["installed_patch"]["target"],
                                                                  pins["outer_item"], item))
        idx = pins["installed_patch"]["position"]
        order = [row[0] for row in _active_flat_patch_rows(store, owner.item)]
        tail = order[idx + 1:]
        successor = store.get_item(tail[0]) if tail else None
        if (order[idx:idx + 1] != [item] or not seals_current(store, owner.item) or not _idle(store, target, _PAUSED)
                or successor and not _idle(store, successor, {"queued"})):
            raise ValueError("A sibling replacement needs an unlanded idle patch and an unlanded idle successor")
        new, guards = _sibling_specs(store, owner, outer, get_split(store, owner.item), payload)
        prerequisites = _installed_plan(store, owner.item)["pins"]["prerequisites"]
        _protect_recovery(repo, pins["rejected_head"])
        db = store._conn.execute
        db("INSERT INTO flat_split_patch_revisions VALUES (?,?,?,?,?,?)",
            (event, item, pins["rejected_head"], payload_json, review_json, ts))
        db("INSERT INTO flat_split_patch_replacements VALUES (?,?)", (item, event))
        store.update_item_state(
            item, status="cancelled", park_reason=None, now=ts,
            diagnosis_note=f"Replaced at same split depth by {', '.join(ids)} via reviewed revision {receipt} "
                           f"for inbox #{event}")
        # Park the replaced slot below zero and the tail above the plan so UNIQUE(target, position) never trips.
        low = db("SELECT min(position) FROM flat_split_patches WHERE target=?", (owner.item,)).fetchone()[0]
        db("UPDATE flat_split_patches SET position=? WHERE item=?", (min(0, low) - 1, item))
        db("UPDATE flat_split_patches SET position=position+10000 WHERE target=? AND position>?", (owner.item, idx))
        first = _next_slice_position(store, outer.item)
        for j, (patch, spec) in enumerate(zip(patches, new)):
            deps = pins["prerequisites"] if j == 0 else list(dict.fromkeys([*prerequisites, ids[j - 1]]))
            insert_slice(store, owner, outer.item, first + j, dict(patch, task_class="standard"), spec,
                         json.dumps(deps), max(1.0, round(target.estimated_hours / len(ids), 1)), ts)
            db("INSERT INTO flat_split_patches VALUES (?,?,?)", (spec.item, owner.item, idx + j))
        for n, name in enumerate(tail):
            db("UPDATE flat_split_patches SET position=? WHERE item=?", (idx + len(ids) + n, name))
        if successor:
            deps = json.dumps(list(dict.fromkeys(ids[-1] if dep == item else dep for dep in successor.depends_on)))
            db("UPDATE work_items SET depends_on_json=?, updated_at=? WHERE item=?", (deps, ts, successor.item))
            db("UPDATE retrospective_slices SET depends_on_json=? WHERE item=?", (deps, successor.item))
        _reseal(store, guards, owner.item, ts)
        db("UPDATE work_items SET depends_on_json=?, updated_at=? WHERE item=?",
            (json.dumps(list(dict.fromkeys([*prerequisites, *order[:idx], *ids, *tail]))), ts, owner.item))
        store.resolve_inbox_event(event, f"Reviewed same-depth sibling replacement scheduled: {', '.join(ids)}", now=ts)
        if split_admission_allowed(store, item) or not split_admission_allowed(store, ids[0]):
            raise ValueError("The sibling replacement must leave its first sibling admissible and the replaced patch closed")
    return ids


def _protect_recovery(repo, head):
    subprocess.run(["git", "-C", str(repo), "update-ref", f"refs/factory/recovery/{head}", head],
                   check=True, capture_output=True)


def _patch_revisions(store, target):
    return [json.loads(row[0]) for row in store._conn.execute(
        "SELECT r.payload_json FROM flat_split_patch_revisions r JOIN flat_split_patches f ON r.item=f.item "
        "WHERE f.target=? ORDER BY r.installed_at, r.event_id", (target,),
    )]


def _test_key(test):
    return test["package"], test["harness"], test["name"]


def _active_tests(plan, history):
    """Apply each revision's retirements, then its additions, so a later re-added test returns."""
    tests = {_test_key(test): test for test in plan["final_tests"]}
    for revision in history:
        for test in revision.get("retired_tests", ()):
            tests.pop(_test_key(test), None)
        tests.update((_test_key(test), test) for test in revision.get("final_tests", ()))
    return list(tests.values())


def _active_patches(plan, history):
    """The installed patches after each reviewed sibling replacement and spec amendment, in order."""
    patches = list(plan["patches"])
    for revision in history:
        if replacements := revision.get("replacement_patches"):
            at = [part["item"] for part in patches].index(revision["pins"]["item"])
            patches[at:at + 1] = replacements
        for spec in revision.get("patch_specs", ()):
            patches = [dict(part, spec_text=spec["spec_text"]) if part["item"] == spec["item"] else part
                       for part in patches]
    return patches


def _active_spec_text(history, item, spec_text):
    for revision in history:
        spec_text = next((spec["spec_text"] for spec in revision.get("patch_specs", ()) if spec["item"] == item),
                         spec_text)
    return spec_text


def installed_spec_sha(payload):
    """The patch seal an installed revision leaves in place."""
    pins = payload["pins"]
    spec_text = _active_spec_text([payload], pins["item"], None)
    return pins["slice_spec"] if spec_text is None else compute_spec_sha256(spec_text)


def _retired_pattern(retires, test_names):
    terms = [re.escape(term) for term in sorted(retires, key=len, reverse=True)]
    terms += [rf"(?<!\w){re.escape(name)}(?!\w)" for name in sorted(test_names, key=len, reverse=True)]
    return re.compile("|".join(terms)) if terms else None


def _retired_since(plan, history, start=0):
    """Match what amendments from `start` onward retired. A test that is active again is not hidden."""
    later = history[start:]
    active = {test["name"] for test in _active_tests(plan, history)}
    return _retired_pattern(
        {term for revision in later for term in revision.get("retires", ())},
        {test["name"] for revision in later for test in revision.get("retired_tests", ())} - active,
    )


def _scrub(value, retired):
    """Drop retired entries from derived plan content. Never apply this to a sealed parent spec."""
    if retired is None:
        return value
    if isinstance(value, str):
        return retired.sub("[retired]", value)
    if isinstance(value, list):
        return [_scrub(entry, retired) for entry in value
                if not (isinstance(entry, str) and retired.search(entry))]
    if isinstance(value, dict):
        return {key: _scrub(entry, retired) for key, entry in value.items()}
    return value


def _mentions(value, retired):
    if isinstance(value, str):
        return bool(retired.search(value))
    if isinstance(value, dict):
        value = list(value.values())
    return isinstance(value, list) and any(_mentions(entry, retired) for entry in value)


def _installed_plan(store, target):
    return json.loads(_row(store, "SELECT payload_json FROM flat_split_plans WHERE item=?", target)["payload_json"])


def _installed_plan_summary(store, target, payload_json):
    history = _patch_revisions(store, target)
    if not any("retires" in revision or "replacement_patches" in revision for revision in history):
        return payload_json
    plan = json.loads(payload_json)
    retired = _retired_since(plan, history)
    patches = [_scrub(part, retired) for part in _active_patches(plan, history)]
    return json.dumps(dict(plan, patches=patches, final_tests=_active_tests(plan, history)), sort_keys=True)


def _amended_specs(store, payload):
    """Check an amendment against current seals and return the open patch specs it reseals."""
    pins = payload["pins"]
    target = pins["installed_patch"]["target"]
    plan, history = _installed_plan(store, target), _patch_revisions(store, target)
    current = {_test_key(test) for test in _active_tests(plan, history)}
    retired_tests = {_test_key(test) for test in payload.get("retired_tests", ())}
    if not retired_tests <= current or retired_tests & {_test_key(test) for test in payload["final_tests"]}:
        raise ValueError("An amendment retires only currently active exact tests and cannot also add them")
    active = _active_tests(plan, [*history, payload])
    if not active:
        raise ValueError("An amendment must leave at least one exact test")
    held, outer = store.get_item(target), store.get_item(pins["outer_item"])
    children = [row[0] for row in _active_flat_patch_rows(store, target)]
    names = {key[2] for key in retired_tests}
    protected = _retired_pattern(payload["retires"], names)
    if any(protected.search(text) for text in (held.spec_text, outer.spec_text, *children)):
        raise ValueError("An amendment cannot retire anything named by a sealed parent spec or patch identity")
    retired = _retired_pattern(payload["retires"], names - {test["name"] for test in active})
    if _mentions([payload["scopes"], active], retired):
        raise ValueError("Amendment scopes and remaining tests must not name what the amendment retires")
    specs = payload.get("patch_specs", [])
    replacements = {spec["item"]: spec["spec_text"] for spec in specs}
    if not set(replacements) <= set(children):
        raise ValueError("patch_specs may amend only installed child patches of this plan")
    for item in children:
        row = store.get_item(item)
        if item in replacements and (not _idle(store, row, _OPEN) or _DISPOSITION_ONLY.search(replacements[item])):
            raise ValueError(f"Patch {item!r} must be open and idle, and its replacement spec must deliver a change")
        if row.status not in {"landed", "cancelled"} and retired.search(replacements.get(item, row.spec_text)):
            raise ValueError(f"The amendment must replace the open spec of {item!r}, which names a retired mechanism")
    return _validate_patch_specs(held, specs, pins["event"])


def _focused_commands(tests):
    if not isinstance(tests, list) or not tests:
        raise ValueError("Specify focused Cargo tests for the final candidate")
    tests_by_target = {}
    for test in tests:
        if not isinstance(test, dict):
            raise ValueError("Invalid focused Cargo test")
        package, harness, name = (test.get(key) for key in ("package", "harness", "name"))
        if (not isinstance(package, str) or not re.fullmatch(r"[\w-]+", package)
                or not isinstance(harness, str) or not re.fullmatch(r"[\w-]+", harness)
                or not isinstance(name, str) or not re.fullmatch(r"[\w]+(?:::[\w]+)*", name)):
            raise ValueError("Each focused test needs a package, lib or integration harness, and exact test name")
        target = ("--lib",) if harness == "lib" else ("--test", harness)
        tests_by_target.setdefault(("-p", package, *target), []).append(name)
    return tuple(exact_test_batches(tests_by_target))


def install_slices(patches):
    return [{
        "item": patch["item"], "title": patch["title"], "spec_text": patch["spec_text"],
        "scope": patch["scope"], "depends_on": [], "task_class": "standard",
    } for patch in patches]


def _validate_patch_specs(parent, patches, event_id):
    parent_langs = set(parent.allowed_languages or ())
    specs = []
    for patch in patches:
        spec = validate_acceptance_spec(patch["spec_text"], approved_by=f"flat-plan:{event_id}")
        if spec.item != patch["item"]:
            raise ValueError(f"Patch spec item {spec.item!r} does not match patch.item {patch['item']!r}")
        if parent_langs and not set(spec.allowed_languages).issubset(parent_langs):
            raise ValueError(f"Patch {patch['item']!r} languages {spec.allowed_languages} exceed parent seal {sorted(parent_langs)}")
        specs.append(spec)
    return specs


def validate_install(store, payload, review):
    pins = payload["pins"]
    item = pins["item"]
    if store._conn.execute("SELECT 1 FROM flat_split_patches WHERE item=?", (item,)).fetchone():
        raise ValueError("An installed flat patch cannot be replaced; use a reviewed patch revision")
    _check_amendment(payload, "patches")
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
    _plan_choices(payload["patches"], pins)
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


def _live_finding_list(store, item_id, ruling_id, raw_findings, indices=None):
    """Filter ruling findings against active supersessions at render time."""
    from .authority import effective_ruling_findings

    row = store.get_item(item_id)
    spec_sha = row.spec_sha256 if row else None
    open_map = {idx + 1: finding for idx, finding in effective_ruling_findings(
        store, item_id, ruling_id, raw_findings, spec_sha256=spec_sha,
    )}
    if indices is None:
        return [finding for _, finding in sorted(open_map.items())]
    return [open_map[i] for i in indices if i in open_map]


def patch_context(store, item):
    row = store._conn.execute(
        "SELECT p.payload_json FROM flat_split_patches f JOIN flat_split_plans p ON p.item=f.target WHERE f.item=?",
        (item,),
    ).fetchone()
    if not row:
        return ""
    plan = json.loads(row[0])
    pins = plan["pins"]
    history = _patch_revisions(store, pins["item"])
    part = next(patch for patch in _active_patches(plan, history) if patch["item"] == item)
    # A sibling's finding indices refer to the replacing revision's Chair ruling, not the plan's.
    made = next((rev for rev in history if any(p["item"] == item for p in rev.get("replacement_patches", ()))), None)
    source = made["pins"] if made else pins
    raw_findings = source["upheld"] if made else json.loads(
        _row(store, "SELECT upheld_json FROM chair_rulings WHERE id=?", pins["ruling"])["upheld_json"])
    live_assigned = _live_finding_list(store, item, source["ruling"], raw_findings, part["findings"])
    outer = store.get_item(pins["outer_item"])
    retired = _retired_since(plan, history)
    return (
        f"\nReviewed flat replacement for {pins['item']}, inbox #{source['event']}, ruling #{source['ruling']}. "
        f"Rejected commit {source['rejected_head']} is recovery evidence"
        + (f" (refs/factory/recovery/{source['rejected_head']})" if made else "") + ". Build from the assigned base.\n"
        f"Approved patch scope: {json.dumps(_scrub(part['scope'], retired))}\n"
        "The planned path list represents the primary ownership cut. The worker may update directly affected "
        "callers and tests surfaced by the workspace build/typechecker gate to keep this checkpoint compiling "
        "and green within the sealed specs. Independent cold code review verifies the actual compiled diff's "
        "scope and correctness with lossless raw diff parts and bound receipts. Exact passing tests and "
        "independent parent completion review verify cumulative completion.\n"
        f"Batch exact tests for this patch by package and harness, up to {MAX_EXACT_TESTS_PER_BATCH} names per job. "
        "Use the bounded Cargo offload wrapper with `test -p PACKAGE --lib --no-fail-fast -- --exact NAME1 NAME2` "
        "or replace `--lib` with `--test HARNESS`. Each requested name must show an explicit passing result.\n"
        f"Assigned upheld findings: {json.dumps(_scrub(live_assigned, retired))}\n"
        f"Outer sealed spec ({pins['outer_spec']}):\n{outer.spec_text}\n"
        + (f"Exact tests required on the final candidate: {json.dumps(_scrub(_active_tests(plan, history), retired))}\n"
           if made else "")
        + _revision_context(store, pins["item"], item)
    )


def _revision_context(store, target, item=None):
    history = _patch_revisions(store, target)
    plan = _installed_plan(store, target)
    amendments = [(index, rev["pins"]["item"]) for index, rev in enumerate(history) if "retires" in rev]
    blocks, revised = [], False
    for index, revision in enumerate(history):
        pins = revision["pins"]
        if item is not None and item not in {pins["item"], *(p["item"] for p in revision.get("replacement_patches", ()))}:
            continue
        retired = _retired_since(plan, history, index)
        live_upheld = _live_finding_list(store, pins["item"], pins["ruling"], pins["upheld"])
        block = (
            f"Reviewed patch revision {digest(revision)} for {pins['item']}, inbox #{pins['event']}. "
            f"Recover valid work from refs/factory/recovery/{pins['rejected_head']} against the assigned base.\n"
            f"Chair ruling #{pins['ruling']} findings (one-based): {json.dumps(_scrub(live_upheld, retired))}\n"
        )
        if "replacement_patches" in revision:
            summary = [{key: part[key] for key in ("item", "scope", "findings")} for part in revision["replacement_patches"]]
            block += f"Replaced at the same split depth by ordered siblings: {json.dumps(_scrub(summary, retired))}\n"
        elif any(later > index and amended == pins["item"] for later, amended in amendments):
            block += "A later reviewed amendment supersedes this revision's verification scopes.\n"
        else:
            label = "amendment" if "retires" in revision else "audit, ownership and diagnostics"
            block += f"Ordered {label} scopes: {json.dumps(_scrub(revision['scopes'], retired))}\n"
        if not amendments:
            block += f"Additional exact tests: {json.dumps(revision['final_tests'])}\n"
        blocks.append(block)
        revised |= "scopes" in revision
    if amendments:
        blocks.append("Exact tests carried by this plan after reviewed retirements, required on the final "
                      f"candidate: {json.dumps(_active_tests(plan, history))}\n")
    if revised:
        blocks.append("Verify each scope in order on the same buildable candidate. Verify the full diff, "
                      "all applicable sealed acceptance criteria and every upheld finding.\n")
    return "\n".join(blocks)


def _completion_tests(store, item, plan):
    return _focused_commands(_active_tests(plan, _patch_revisions(store, item)))


def completion_requirements(store, target):
    row = store._conn.execute("SELECT payload_json FROM flat_split_plans WHERE item=?", (target.item,)).fetchone()
    if row:
        return (WORKSPACE_CHECK, *_completion_tests(store, target.item, json.loads(row[0])))
    return required_cargo_checks(target.item, target.spec_text)


def completion_suite_inputs(store, item):
    plan = _installed_plan(store, item)
    history = _patch_revisions(store, item)
    outer = store.get_item(plan["pins"]["outer_item"])
    retired = _retired_since(plan, history)
    specs = [outer.spec_text, *(_scrub(patch["spec_text"], retired) for patch in _active_patches(plan, history))]
    return plan.get("suite_requirements"), specs


def completion_approved_head(store, repo, target, chain):
    """Recover the final installed patch's approved head before the landing rewrote it."""
    plan = _installed_plan(store, target)
    final = _active_patches(plan, _patch_revisions(store, target))[-1]
    item = store.get_item(final["item"])
    landed = dict(chain).get(final["item"])
    if not item or not landed or item.spec_sha256 != compute_spec_sha256(final["spec_text"]):
        return None
    row = store._conn.execute(
        """SELECT r.run_id, r.head_sha, l.created_at FROM factory_landing_receipts l
           JOIN json_each(l.items_json) i JOIN runs r ON r.item=i.value
           WHERE l.candidate_sha=? AND i.value=? AND r.stage='build'
             AND r.status IN ('succeeded','plumbing_ready') AND r.ended_at<=l.created_at
           ORDER BY r.ended_at DESC, r.rowid DESC LIMIT 1""",
        (landed, item.item),
    ).fetchone()
    if not row or not re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", row["head_sha"] or ""):
        return None
    review = store.landing_review(replace(item, head_sha=row["head_sha"]))
    if (review and review["run_id"] == row["run_id"] and review["created_at"] <= row["created_at"]
            and re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", review["review_base_sha"] or "")
            and review_diff_sha256(repo, review["review_base_sha"], row["head_sha"]) == review["diff_sha256"]
            and review["diff_sha256"]):
        return row["head_sha"]
    return None


def missing_focused_tests(store, item, results):
    row = store._conn.execute("SELECT payload_json FROM flat_split_plans WHERE item=?", (item,)).fetchone()
    if not row:
        return []
    commands = _completion_tests(store, item, json.loads(row[0]))
    return [name for args in missing_cargo_checks(commands, results) for name in args[args.index("--exact") + 1:]]


def completion_context(store, item):
    row = store._conn.execute("SELECT payload_json FROM flat_split_plans WHERE item=?", (item,)).fetchone()
    if not row:
        return ""
    plan = json.loads(row[0])
    pins = plan["pins"]
    ruling = _row(store, "SELECT upheld_json FROM chair_rulings WHERE id=?", pins["ruling"])
    outer = store.get_item(pins["outer_item"])
    live_findings = _live_finding_list(store, item, pins["ruling"], json.loads(ruling["upheld_json"]))
    retired = _retired_since(plan, _patch_revisions(store, item))
    findings_json = json.dumps(_scrub(live_findings, retired)) if retired else json.dumps(live_findings)
    needs_cycle_audit = involves_import_cycle(f"{outer.spec_text or ''}\n{findings_json}")
    audit_sentence = (
        "Audit production imports and dependency edges in the pinned candidate. Trace each forbidden import "
        "and its callers across the patches and verify the original cycle is absent. Cite the paths, checks "
        "and results of this audit. "
        if needs_cycle_audit else ""
    )
    return (
        f"\nReviewed flat replacement plan {digest(plan)} for inbox #{pins['event']}. "
        f"Original upheld findings from ruling #{pins['ruling']}: {findings_json}\n"
        f"Outer acceptance spec ({pins['outer_spec']}):\n{outer.spec_text}\n"
        f"{audit_sentence}Resolve every upheld finding and verify all focused tests and the "
        "workspace check from the candidate-matched receipts.\n"
        + (f"Reviewed suite requirements: {json.dumps(plan['suite_requirements'])}\n" if "suite_requirements" in plan else "")
        + _revision_context(store, item)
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


def _ask_for_approval(ask, label, prompt, receipt, author_pool):
    review, reviewer = ask(label, prompt, author_pool=author_pool)
    verdict, failure, notes = _classify_review(review, receipt)
    if verdict == "malformed":
        review, reviewer = ask(
            f"{label}_retry", prompt + f"\nPrevious reply was malformed ({failure}). Return JSON with exact receipt {receipt}.\n",
            author_pool=author_pool,
        )
        verdict, failure, notes = _classify_review(review, receipt)
    review["reviewer"] = list(reviewer)
    if notes and not isinstance(review.get("notes"), str):
        review["notes"] = notes
    return review, verdict, failure, notes


def _review_patch_scopes(ask, label, payload, receipt, feedback):
    approvals = []
    amendment = "retires" in payload
    for kind in _scope_kinds(payload["scopes"], amendment):
        criteria = _PATCH_SCOPES[kind]
        expected = _scope_receipt(receipt, kind)
        fit, tests = "all three scopes", "the additive exact tests"
        if amendment:
            fit, tests = "the listed scopes", "the added, retained and retired exact tests"
            criteria += (
                " This amendment retires derived verification. Approve only if nothing retired belongs to a sealed "
                "parent acceptance; the listed scopes, patch_specs and remaining tests still verify every sealed "
                "criterion, upheld finding and unretired requirement of the installed plan and earlier revisions; "
                "and each replacement spec changes only what the retirement requires."
            )
        prompt = (
            f"Independently verify the {kind} scope of this exact patch revision. {criteria} "
            "Inspect the sealed specs, installed plan and rejected Git range. Verify the cited paths, callers, tests "
            f"and findings against source. Check that {fit} fit one buildable patch at its existing "
            "position, preserve the original acceptance, and require no changes from a later patch. Verify the "
            f"recovery commit, serial prerequisites, downstream holds and {tests}. "
            "Return JSON with verdict ('approve' or 'reject'), concrete verification or actionable defects in notes, "
            f"and the exact receipt {expected}.\n{feedback}\n{json.dumps(payload)}\n"
        )
        entry, verdict, failure, notes = _ask_for_approval(ask, f"{label}_{kind}", prompt, expected, payload["author"][0])
        approvals.append({**entry, "kind": kind})
        if verdict != "approve":
            notes = f"{kind}: {notes or failure}"
            break
    return {"verdict": verdict, "receipt": receipt, "scopes": approvals, "reviewer": entry["reviewer"]}, verdict, failure, notes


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
    payload = json.loads(rev["payload_json"])
    patches = payload.get("scopes", payload.get("replacement_patches", payload.get("patches")))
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
        measurements.append(dict(item=patch.get("item", patch.get("kind")), distinct_paths=len(assigned),
                                 estimated_diff_chars=chars))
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
        if pins.get("checkpoint") and dispatch_base(store, repo, get_slice(store, item)) != pins["rejected_base"]:
            continue
        revisions = _read_revisions(store, *key) if has_revisions else []
        watermark = int(store.get_flag(_diagnosis_key(key), "0"))
        redraft = json.loads(store.get_flag(_redraft_key(key), "null"))
        rejected = [r for r in revisions if r["verdict"] == "reject" and r["revision"] > watermark]
        label = (f"Flat patch revision against installed plan {pins['installed_patch']['receipt']}"
                 if "installed_patch" in pins else "Flat replacement")
        blocks.extend([f"{label} {key}: {_footprint(repo, pins)}",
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
    existing = store._conn.execute(
        "SELECT payload_json, review_json FROM flat_split_plans WHERE item=?", (item,),
    ).fetchone()
    if existing:
        plan = json.loads(existing["payload_json"])
        if (plan["pins"]["event"], plan["pins"]["review"], plan["pins"]["ruling"]) != (event_id, review_id, ruling_id):
            raise ValueError("A different flat replacement already owns this slice")
        validate_install(store, plan, json.loads(existing["review_json"]))
        return [patch["item"] for patch in plan["patches"]]

    pins = _pins(store, item, event_id, review_id, ruling_id)
    installed = pins.get("installed_patch")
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
    required_base = dispatch_base(store, repo, get_slice(store, item)) if installed else master
    base = redraft["base"] if redraft and not new_diagnosis else required_base
    error = ""
    if not master or not _is_ancestor(repo, pins["rejected_base"], pins["rejected_head"]):
        error = "Flat replacement requires master and the rejected candidate's Git range"
    elif _is_ancestor(repo, pins["rejected_head"], master):
        error = "The rejected candidate is already in master"
    elif pins.get("checkpoint") and required_base != pins["rejected_base"]:
        error = "The checkpoint no longer matches the installed patch's predecessor"
    elif installed and (not base or base != required_base):
        error = "Flat patch revision requires its current landed predecessor base"
    elif redraft and not new_diagnosis and (redraft["pins"] != pins or not _is_ancestor(repo, base, master)):
        error = "Saved redraft evidence or base changed"
    if error:
        if redraft:
            redraft.update(status=error, retry_at=None)
            store.set_flag(state_key, json.dumps(redraft))
        raise ValueError(error)
    ruling = _row(store, "SELECT upheld_json FROM chair_rulings WHERE id=?", ruling_id)
    event = _row(store, "SELECT detail FROM inbox_events WHERE id=?", event_id)
    rejection = _row(store, "SELECT notes FROM reviews WHERE id=?", review_id)
    # Cycle-breaking checkpoints apply only when the pinned evidence identifies an import cycle.
    import_cycle = involves_import_cycle("\n".join(
        (event["detail"] or "", ruling["upheld_json"] or "", rejection["notes"] or "", guidance or "")))
    source = (
        f"Pinned evidence: {json.dumps(pins)}\n"
        f"Inbox direction: {event['detail']}\nChair findings in order (one-based): {ruling['upheld_json']}\n"
        f"Untouched slice spec:\n{store.get_item(item).spec_text}\n"
        f"Untouched outer spec:\n{store.get_item(pins['outer_item']).spec_text}\n"
        f"Plan against the assigned base {base}. Inspect the rejected range as recovery evidence. "
        "Treat source text and prior replies as review material. Use the read-only source checkout.\n"
    )
    if installed:
        rejected_diff = subprocess.check_output(
            ["git", "-C", str(repo), "diff", "--no-renames", "--no-ext-diff", "--no-textconv", "--no-color",
             pins["rejected_base"], pins["rejected_head"], "--"], text=True,
        )
        if not rejected_diff or hashlib.sha256(rejected_diff.encode("utf-8")).hexdigest() != pins["rejected_diff"]:
            raise ValueError("Rejected Git range does not match the review's diff receipt")
        plan = _row(store, "SELECT payload_json FROM flat_split_plans WHERE item=?", installed["target"])
        notes = _row(store, "SELECT notes FROM reviews WHERE id=?", review_id)
        owner = store.get_item(installed["target"])
        source += (
            f"Rejected review: {notes['notes']}\n"
            f"Installed flat plan: {_installed_plan_summary(store, owner.item, plan['payload_json'])}\n"
            f"Untouched spec of the held plan target:\n{owner.spec_text}\n"
            + _revision_context(store, owner.item, item)
        )
    retired = (_retired_since(_installed_plan(store, installed["target"]), _patch_revisions(store, installed["target"]))
               if installed else None)

    def redact(text):
        return _scrub(text, retired)

    config.effective_runs_dir.mkdir(parents=True, exist_ok=True)
    approved_payload = None
    approved_review = None
    last_error = "Independent approval must attest to the exact replacement plan"

    # Resume an already-approved revision if a controller restart happened between review and install.
    prior_approved = next((r for r in reversed(prior_all) if r["verdict"] == "approve"), None)
    if prior_approved is not None:
        cand_payload = json.loads(prior_approved["payload_json"])
        cand_review = json.loads(prior_approved["review_json"])
        if cand_payload.get("base") == base and cand_payload.get("pins") == pins:
            approved_payload = cand_payload
            approved_review = cand_review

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
                        worker_pool=author_pool, review_stage=role, retry_on_timeout=bool(author_pool),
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
                        drafter = payload["author"]
                        warnings = (_patch_choices(payload["scopes"], pins, "retires" in payload)
                                    if installed else _plan_choices(payload["patches"], pins))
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
                            "Supply final_tests or suite_requirements only when changing their complete lists. "
                            if prior_plan else
                            f"Return JSON with patches (at least {MIN_FLAT_REPLACEMENT_PATCHES}, ordered), final_tests and suite_requirements. "
                        )
                        draft_prompt = footprint + "\n" + "\n".join(_occupancy(r) for r in prior_revs[-3:]) + "\n" + feedback_block
                        draft_prompt += (
                            "\n" + build_repair_history_context(repo, store, store.get_item(item), redact=redact)
                            + "Preserve the rejected commits as recovery evidence without inheriting their architecture. "
                            "Before partitioning, answer: " + RECONSIDERATION_QUESTION + "\n"
                        )
                        if installed:
                            draft_prompt += (
                                "Revise the existing patch in place as one buildable candidate. Preserve its sealed spec, "
                                "identity, split depth, prerequisites, completion holds and unaffected behavior. "
                                "Return JSON with scopes and final_tests. Supply scopes in order: audit, ownership, diagnostics. "
                                "Each entry has kind, scope (changed_paths, owners, callers, tests, estimated_diff_chars and "
                                f"split_recommendation at {LARGE_REVIEW_FLAG_FILES} paths or {LARGE_REVIEW_FLAG_CHARS:,} chars), "
                                "findings (an array of one-based indices), and acceptance "
                                "(a nonempty string describing concrete evidence the candidate must produce). "
                                "Assign every upheld finding. "
                                "Provide additive exact final_tests with package, harness and name. The installed plan's "
                                "existing exact tests and full acceptance still apply.\n"
                                "Only if a derived verification mechanism itself failed and no sealed parent spec "
                                "requires it, propose an amendment: add retires (exact strings naming the retired tools "
                                "or requirements), retired_tests (package, harness and name of each dropped test) and "
                                "patch_specs (item and complete replacement spec_text for every unlanded patch that names "
                                "them). An amendment may keep an ordered subset of the three scopes and add no tests. Its "
                                "scopes, specs and remaining tests must not name what it retires. Otherwise omit all "
                                "three fields.\n"
                                + "\n".join(f"{kind}: {criteria}" for kind, criteria in _PATCH_SCOPES.items()) + "\n"
                            )
                        else:
                            draft_prompt += output_format + (
                                "Start with the prerequisite change "
                                "that breaks the dependency cycle identified by the inbox and ruling. When the cycle comes "
                                "from shared identity types, put the opaque IDs in the first patch. Assign each forbidden "
                                "production import edge to a checkpoint and explain the migration or compatibility path "
                                "for changed interfaces. "
                                if import_cycle else
                                "Order the patches as clean, independently verifiable checkpoints that together deliver "
                                "the sealed specs and upheld findings, and explain the migration or compatibility path "
                                "for changed interfaces. "
                            ) + (
                                "Cover the sealed specs and every upheld review/Chair finding across the series. "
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
                                "belong together. These inclusive thresholds are advisory. The specs must name "
                                + ("the production import edges they own, " if import_cycle else "")
                                + "how to verify each checkpoint and how they preserve the seals and unrelated behavior. final_tests "
                                "is a list of objects with package, harness ('lib' or the integration target), and exact test name.\n"
                                + SUITE_REQUIREMENT_PROMPT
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
                        tests = draft.get("final_tests")
                        payload = {"pins": pins, "base": base, "final_tests": tests, "author": list(drafter),
                                   **({"scopes": draft.get("scopes")} if installed else {"patches": draft.get("patches")})}
                        try:
                            if installed:
                                amended = _AMENDMENT_KEYS if "retires" in draft else ()
                                if not {"scopes", "final_tests"} <= set(draft) <= {"scopes", "final_tests", *amended}:
                                    raise ValueError("A flat patch revision may propose only review scopes and additive tests")
                                payload.update({key: draft[key] for key in amended if key in draft})
                                amendment = _check_amendment(payload)
                                _normalize_draft_acceptance(payload["scopes"])
                                warnings = _patch_choices(payload["scopes"], pins, amendment)
                            else:
                                if prior_plan:
                                    patches, tests = _assemble_redraft(prior_plan, draft, redraft["source_digest"])
                                    payload.update(patches=patches, final_tests=tests)
                                suites = draft if "suite_requirements" in draft else prior_plan or {}
                                if "suite_requirements" in suites:
                                    payload["suite_requirements"] = suites["suite_requirements"]
                                    suite_commands(payload["suite_requirements"])
                                warnings = _plan_choices(payload["patches"], pins)
                                _validate_patch_specs(store.get_item(item), payload["patches"], event_id)
                            _check_revision_tests(payload)
                            if "retires" in payload:
                                _amended_specs(store, payload)
                        except ValueError as val_exc:
                            _record_revision(
                                store, item=item, event_id=event_id, review_id=review_id, ruling_id=ruling_id,
                                revision=rev_num, plan_digest=digest(payload), payload=payload,
                                review={"verdict": "reject", "notes": str(val_exc), "reviewer": ["mechanical", "plan_validator"]},
                                verdict="reject", failure_type="draft_validation_error", notes=str(val_exc),
                            )
                            last_error = f"Draft validation failed on revision #{rev_num}: {val_exc}"
                            continue

                        receipt = digest(payload)
                        # Persist draft BEFORE invoking review so a timeout or controller restart never loses it.
                        _record_revision(
                            store, item=item, event_id=event_id, review_id=review_id, ruling_id=ruling_id,
                            revision=rev_num, plan_digest=receipt, payload=payload,
                            review={"verdict": "pending_review", "notes": "", "reviewer": []},
                            verdict="drafted", failure_type="pending_review", notes="",
                        )
                    review_label = "review" if attempt_idx == 0 else f"review_r{rev_num}"
                    feedback = (f"Duty guidance:\n{redraft['guidance']}\nVerify outstanding findings against the assembled plan:\n"
                                f"{redraft['feedback']}\nApply the checkpoint review criteria above to prior feedback.\n"
                                if redraft and redraft["revision"] == rev_num else "") + "\n".join(warnings)
                    review_prompt = (
                        "Independently verify this exact plan against the sealed specs, source, and Chair findings. "
                        "Verify coherent, ordered, independently verifiable checkpoints against their landed predecessors, "
                        "with no circular dependencies or reliance on a later patch. "
                        + ("Check that the first patch breaks the identified cycle with opaque IDs when required, and "
                           "that each forbidden production import edge has an assigned checkpoint. "
                           if import_cycle else
                           "Check that the patches deliver clean, independently verifiable checkpoints covering the "
                           "sealed specs and upheld findings. ")
                        + "Verify coverage of the parent spec and every upheld review/Chair finding "
                        "across the series, the exact final tests, and intact pins, recovery SHA, serial prerequisites and downstream holds. "
                        "Verify suite_requirements against the sealed criteria, including every required sibling harness "
                        "and the limits on complete libraries and library modules. "
                        "The path list describes each checkpoint's primary ownership cut. Do not reject solely because an "
                        "incidental caller file, constructor call site or exact test-harness path is absent from the JSON path "
                        "list, or because the worker will update directly affected callers and tests surfaced by the workspace "
                        "build/typechecker gate. Independent cold code review checks scope and correctness on the compiled diff. "
                        f"{LARGE_REVIEW_FLAG_FILES} paths or {LARGE_REVIEW_FLAG_CHARS:,} raw characters trigger advisory split rationale review. "
                        "Approve only if every patch is buildable in series. Return JSON with verdict ('approve' or 'reject'), "
                        f"notes (string) containing concrete verification or exact actionable defects, and the exact receipt {receipt}.\n"
                        + feedback + f"\n{json.dumps(payload)}\n"
                    )
                    if installed:
                        review, v_class, fail_type, notes = _review_patch_scopes(ask, review_label, payload, receipt, feedback)
                    else:
                        review, v_class, fail_type, notes = _ask_for_approval(
                            ask, review_label, review_prompt, receipt, drafter[0],
                        )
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
                        break
                    if v_class == "reject":
                        reviewer = review["reviewer"]
                        last_error = f"Flat replacement revision #{rev_num} rejected by {reviewer[0]}:{reviewer[1]}: {notes[:400]}"
                    else:
                        last_error = f"Flat replacement revision #{rev_num} review malformed ({fail_type})"

    if approved_payload is None or approved_review is None:
        failures = _failures(list_revisions(store, item, event_id, review_id, ruling_id), watermark)
        if sum(failures.values()) >= 3:
            last_error += f". Duty diagnosis required before drafting: {dict(failures)}"
        raise ValueError(last_error)

    payload = approved_payload
    review = approved_review

    renew()
    with dispatch_lock(store.db_path, legacy_tick=True):
        config.ensure_current_source()
        current_master = _master(repo)
        if not current_master or not _is_ancestor(repo, base, current_master):
            raise ValueError("Master no longer contains the reviewed replacement base")
        if _is_ancestor(repo, pins["rejected_head"], current_master):
            raise ValueError("The rejected candidate is now in master")
        try:
            if installed:
                return _install_patch_revision(store, repo, payload, review)
            validate_install(store, payload, review)
            # Protect the rejected object even if the old implementation branch is cleaned up.
            head = pins["rejected_head"]
            _protect_recovery(repo, head)
            return execute_split_item(
                store, item, install_slices(payload["patches"]), retro_id=f"flat-plan-{event_id}", source_event=event_id,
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
