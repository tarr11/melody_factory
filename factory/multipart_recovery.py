"""Resume a parked installed patch's terminal multipart review from the Duty audit."""

from dataclasses import asdict
import fcntl
import hashlib
import json
from pathlib import Path
import re
import subprocess
import time

from . import reviewer
from .flat_split import _installed_patch_pins, _paused_slice
from .retrospective_split import dispatch_base, get_slice
from .reviewed_handoffs import digest
from .spec import validate_acceptance_spec
from .state import REVIEW_RECEIPT_MISSING, dispatch_lock, round_cap_park, split_partial_coverage
from .steward import FLAT_PATCH_CHECKPOINT, assess_flat_patch_checkpoint
from .worker import file_claim_held

_ATTEMPT_LIMIT = 3
_RETRY_SECONDS = 60
_REVIEW_SECONDS = 900
_PART_PREFIX = re.compile(
    rf"^(?:\[(?:{REVIEW_RECEIPT_MISSING}|unattested part finding|incomplete part review)\] )?"
    r"Part (\d+) at (\d+): (.*)", re.S,
)
_RECOVERY_ERRORS = (OSError, RuntimeError, ValueError, subprocess.SubprocessError)


def _key(run_id):
    return f"multipart_review_recovery:{run_id}"


def _parked_item_identity(row, *, before_spec_stamp=False):
    fields = asdict(row)
    # A newly published Chair ruling can change this derived routing signal.
    fields.pop("repeated_split")
    # Recoveries recorded before `spec_changed_at` existed pinned the row without it. A row stamped
    # since then has had its approved spec changed, so it keeps the field and cannot match them.
    if before_spec_stamp and fields.get("spec_changed_at") is None:
        fields.pop("spec_changed_at", None)
    return fields


def _review(store, review_id):
    row = store._conn.execute("SELECT * FROM reviews WHERE id=?", (review_id,)).fetchone()
    if not row:
        raise ValueError("Unknown multipart source review")
    return dict(row)


def _git(path, *args):
    return subprocess.check_output(["git", "-C", str(path), *args], text=True, timeout=30)


def _current_run(store, run):
    latest = store._conn.execute(
        "SELECT run_id FROM runs WHERE item=? ORDER BY started_at DESC, rowid DESC LIMIT 1", (run["item"],),
    ).fetchone()
    return latest and latest[0] == run["run_id"]


def _candidate(store, source, state):
    """Check the parked generation using only DB evidence on the scheduling path."""
    row = store.get_item(source["item"])
    run = store.get_run(source["run_id"])
    latest = store.latest_review_for_item(source["item"])
    base, head = source["review_base_sha"], source["review_head_sha"]
    if (
        not round_cap_park(row) or row.on_milestone or row.round_count != row.max_rounds
        or not run or not latest or not _current_run(store, run)
        or latest["id"] != state.get("review_id", source["id"])
        or state.get("source_review_id", source["id"]) != source["id"]
        or (run["status"], run["stage"], row.pipeline_stage) != ("failed", "build", "build")
        or not (run["failure_class"] or "").startswith("review_reject:")
        or (run["item"], run["round_number"], run["base_sha"], run["head_sha"]) != (row.item, row.round_count, base, head)
        or not all(re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", sha or "") for sha in (base, head))
        or (row.head_sha and not head.startswith(row.head_sha))
        or (source["stage"], source["verdict"], source["spec_sha256"]) != ("diff_review", "reject", row.spec_sha256)
        or source["reviewer_pool"] == "mechanical" or not re.fullmatch(r"[a-f0-9]{64}", source["diff_sha256"] or "")
        or store._conn.execute("SELECT 1 FROM worktree_locks WHERE item=? OR worktree_slug=?",
                              (row.item, run["worktree_slug"])).fetchone()
        or store._conn.execute("SELECT 1 FROM flat_split_patch_revisions WHERE item=? AND rejected_head=?",
                              (row.item, head)).fetchone()
    ):
        raise ValueError("Multipart recovery requires the current failed candidate of a round-cap-parked patch")
    ruling = store._conn.execute(
        "SELECT * FROM chair_rulings WHERE run_id=? AND item=? AND stage=? AND spec_sha256=? ORDER BY id DESC LIMIT 1",
        (run["run_id"], row.item, source["stage"], row.spec_sha256),
    ).fetchone()
    if (ruling["id"] if ruling else None) != state.get("ruling_id"):
        raise ValueError("The current failed candidate already has a Chair ruling")
    installed = store._conn.execute(
        "SELECT f.position, f.target, p.* FROM flat_split_patches f JOIN flat_split_plans p ON p.item=f.target "
        "WHERE f.item=?", (row.item,),
    ).fetchone()
    if not installed:
        raise ValueError("Multipart recovery requires an installed flat patch")
    _, outer, slot = _paused_slice(store, row.item)
    patch = _installed_patch_pins(store, row, outer, installed)
    generation, unstamped = (
        digest([source, run, *(_parked_item_identity(held, before_spec_stamp=old) for held in (row, outer)),
                slot, patch])
        for old in (False, True)
    )
    if state.get("generation") == unstamped:
        generation = unstamped
    if state.get("generation", generation) != generation:
        raise ValueError("Multipart recovery candidate or held seals changed")
    if state.get("review_id") is not None and state["reviewed"] != digest([latest, dict(ruling) if ruling else None]):
        raise ValueError("Fresh multipart review or Chair ruling changed")
    return row, run, patch, generation


def _historical_rows(store, source):
    return store._conn.execute(
        """SELECT * FROM reviews WHERE run_id=? AND item=? AND spec_sha256=? AND id<?
           AND reviewer_pool<>'mechanical'
           AND ((stage='diff_review' AND review_base_sha IS NULL AND review_head_sha IS NULL)
             OR (stage='diff_review_coverage' AND review_base_sha=? AND review_head_sha=?))
           ORDER BY id""",
        (source["run_id"], source["item"], source["spec_sha256"], source["id"],
         source["review_base_sha"], source["review_head_sha"]),
    )


def _approved(review, ruling):
    return review["verdict"] == "approve" and (not ruling or ruling["final_verdict"] == "approve")


def _due(store, state, now):
    if not state or state["status"] == "reviewed":
        return True
    if state["status"] == "reviewing":
        return state["attempts"] < _ATTEMPT_LIMIT and state["retry_at"] <= now
    # A closed approval still has to reach landing. A refused promotion retries a bounded number of times.
    return (
        state["status"] == "review_closed" and state.get("promotion_attempts", 0) < _ATTEMPT_LIMIT
        and state["retry_at"] <= now
        and _approved(*_review_and_ruling(store, state["review_id"], state["ruling_id"]))
    )


def due_recovery(config, store, *, now):
    """Return one eligible source and generation for the detached Duty audit."""
    if config is None or not config.reviewer_commands:
        return None
    for (item,) in store._conn.execute(
        """SELECT w.item FROM work_items w JOIN flat_split_patches f ON w.item=f.item
           WHERE w.status='parked' AND w.round_count=w.max_rounds ORDER BY w.updated_at, w.item"""
    ):
        latest = store.latest_review_for_item(item)
        if not latest:
            continue
        run_id = latest["run_id"]
        state = json.loads(store.get_flag(_key(run_id), "{}"))
        if file_claim_held(config.effective_runs_dir / run_id / "review.lock"):
            continue
        try:
            if not _due(store, state, now):
                continue
            source = _review(store, state["source_review_id"]) if state else latest
            _, run, _, generation = _candidate(store, source, state)
        except ValueError:
            continue
        if state.get("status") == "review_closed" and store.recovery_stop(item):
            continue
        if state or any(_PART_PREFIX.match(part["notes"]) for part in _historical_rows(store, source)):
            # Starting a review below the disk floor would spend one of its bounded attempts.
            if state.get("status") not in {"reviewed", "review_closed"} and reviewer.review_waits_for_capacity(
                    config, store, config.worktrees_root / run["worktree_slug"], "diff_review"):
                continue
            return source["id"], generation
    return None


def _snapshot(dispatcher, source, state):
    """Revalidate the clean Git range and held seals before publication."""
    cfg, store = dispatcher.config, dispatcher.store
    row, run, patch, generation = _candidate(store, source, state)
    head, base = run["head_sha"], run["base_sha"]
    if dispatch_base(store, cfg.repo_root, get_slice(store, row.item)) != base:
        raise ValueError("Multipart recovery base no longer matches the installed patch's predecessor")
    spec = validate_acceptance_spec(row.spec_text, approved_by=row.spec_approved_by)
    if (spec.item, spec.spec_sha256, spec.allowed_languages) != (row.item, row.spec_sha256, row.allowed_languages):
        raise ValueError("Multipart recovery requires an intact sealed spec")

    root = cfg.worktrees_root.resolve()
    worktree = (root / run["worktree_slug"]).resolve()
    if (
        not worktree.is_relative_to(root) or not worktree.is_dir()
        or Path(_git(worktree, "rev-parse", "--show-toplevel").strip()) != worktree
        or _git(worktree, "rev-parse", "--path-format=absolute", "--git-common-dir")
        != _git(cfg.repo_root, "rev-parse", "--path-format=absolute", "--git-common-dir")
        or _git(worktree, "rev-parse", "HEAD^{commit}", f"{base}^{{commit}}").splitlines() != [head, base]
        or _git(worktree, "status", "--porcelain", "--untracked-files=all")
        or subprocess.run(["git", "-C", str(worktree), "merge-base", "--is-ancestor", base, head],
                          capture_output=True, timeout=30).returncode
    ):
        raise ValueError("Multipart recovery worktree no longer matches the clean recorded Git range")
    diff = _git(worktree, "diff", "--no-renames", "--no-ext-diff", "--no-textconv", "--no-color", base, head, "--")
    if not diff or hashlib.sha256(diff.encode()).hexdigest() != source["diff_sha256"]:
        raise ValueError("Multipart recovery full diff differs from the recorded review")
    checkout = _git(worktree, "rev-parse", "--path-format=absolute", "--absolute-git-dir", "--symbolic-full-name", "HEAD")
    candidate = digest([generation, str(worktree), checkout])
    if state.get("candidate", candidate) != candidate:
        raise ValueError("Multipart recovery checkout changed")
    return row, run, worktree, diff, patch, candidate


def _incomplete(notes):
    part = _PART_PREFIX.match(notes)
    if part:
        notes = part[3]
    return notes.removeprefix(f"[{REVIEW_RECEIPT_MISSING}] ").removeprefix(
        "[gate rewrote reviewer approve -> reject] "
    ).startswith("Incomplete independent review")


def _prior_findings(store, source, worktree, diff):
    """Carry findings forward without treating old part rows as fresh coverage."""
    base, head = source["review_base_sha"], source["review_head_sha"]
    compacted = reviewer._compact_versioned_chord_diff(worktree, base, head, diff)
    if len(compacted) > reviewer.MAX_REVIEW_DIFF_CHARS:
        compacted = reviewer._compact_exact_renames(worktree, base, head, compacted)
    receipts = {
        (index, offset, hashlib.sha256(f"{base}:{head}:{offset}:".encode() + body.encode()).hexdigest())
        for patch in {diff, compacted}
        for index, (offset, _, body) in enumerate(
            reviewer._review_parts(patch, min(reviewer.REVIEW_PART_CHARS, reviewer.MAX_REVIEW_DIFF_CHARS)), 1
        )
    }
    reports, seen = [], set()
    multipart = False
    for part in _historical_rows(store, source):
        match = _PART_PREFIX.match(part["notes"])
        if part["stage"] == "diff_review" and (
            not match or (int(match[1]), int(match[2]), part["diff_sha256"]) not in receipts
        ):
            continue
        multipart |= match is not None
        finding = match[3] if match else part["notes"]
        seen.update((finding, part["notes"]))
        if part["verdict"] == "reject" and not _incomplete(finding):
            reports.append(tuple(part[key] for key in ("reviewer_pool", "reviewer_model", "rejection_reason", "notes")))
    if not multipart:
        raise ValueError("Source review has no verifiable multipart evidence")
    # The terminal review can repeat the covered parts, but may add other findings.
    findings = split_partial_coverage(source["notes"])[1]
    if findings not in seen:
        reports.extend(
            (source["reviewer_pool"], source["reviewer_model"], source["rejection_reason"], note)
            for note in findings.split(" || ") if note not in seen and not _incomplete(note)
        )
    return tuple(reports)


def checkpoint_authorization(store, row, run, event, review, ruling, patch):
    """Require the exact checkpoint event for a recovered review and any extra round."""
    state = json.loads(store.get_flag(_key(run["run_id"]), "null"))
    if not state or state.get("review_id") != review["id"]:
        return None
    if (
        not _current_run(store, run) or state["status"] != "authorized"
        or state.get("event_id") != event["id"] or state["ruling_id"] != ruling["id"]
        or state["authorization"] != digest([_parked_item_identity(row), run, event, review, ruling, patch])
    ):
        raise ValueError("Recovered flat patch requires its fresh matching Steward decision event")
    return state["authorization"]


def recover_multipart_review(dispatcher, review_id, generation, *, quotas=None, now=None):
    """Run one bounded review attempt or claim its one-shot checkpoint."""
    cfg, store = dispatcher.config, dispatcher.store
    now = time.time() if now is None else now
    source = _review(store, review_id)
    run_id = source["run_id"]
    run_dir = cfg.effective_runs_dir / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    key = _key(run_id)
    with (run_dir / "review.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {"status": "in_progress"}
        with dispatch_lock(cfg.state_db_path, legacy_tick=True), store.review_application():
            state = json.loads(store.get_flag(key, "{}"))
            if not _due(store, state, now) or store.get_flag("sleep_mode").strip().lower() in {"draining", "sleeping"}:
                return {"status": "not_due"}
            # Recheck under the same locks that guard publication and the normal review.
            try:
                if _candidate(store, source, state)[3] != generation:
                    raise ValueError("Multipart recovery candidate changed after selection")
            except ValueError as error:
                return {"status": "stale", "detail": str(error)}

            if state.get("status") == "review_closed":
                # Already adjudicated: publish the recorded approval without asking any reviewer again.
                state.update(promotion_attempts=state.get("promotion_attempts", 0) + 1,
                             retry_at=now + _RETRY_SECONDS)
                store.set_flag(key, json.dumps(state))
                return _promote_approved_recovery(dispatcher, source, state, state["review_id"],
                                                  state["ruling_id"], published=time.time())
            if state.get("status") == "reviewed":
                state["status"] = "assessing"
            else:
                state.update(source_review_id=review_id, generation=generation, status="reviewing",
                             attempts=state.get("attempts", 0) + 1, retry_at=now + _RETRY_SECONDS)
            store.set_flag(key, json.dumps(state))

        try:
            if state["status"] == "reviewing":
                return _resume_review(dispatcher, source, state, quotas)
            return _checkpoint(dispatcher, source, state, quotas)
        except _RECOVERY_ERRORS as error:
            # An interrupted review may reuse its bound receipts. A claimed assessment is single-use.
            status = "checkpoint_exhausted" if state["status"] == "assessing" else "review_incomplete"
            return {"status": status, "detail": str(error)}


def _resume_review(dispatcher, source, state, quotas):
    cfg, store = dispatcher.config, dispatcher.store
    key = _key(source["run_id"])
    with dispatch_lock(cfg.state_db_path, legacy_tick=True), store.review_application():
        try:
            row, run, worktree, diff, _, candidate = _snapshot(dispatcher, source, state)
            findings = _prior_findings(store, source, worktree, diff)
        except _RECOVERY_ERRORS as error:
            state["status"] = "stale"
            store.set_flag(key, json.dumps(state))
            return {"status": "stale", "detail": str(error)}
        state["candidate"] = candidate
        store.set_flag(key, json.dumps(state))

    review, ruling = {}, {}
    outcome = reviewer.review_completed_run(
        config=cfg, store=store, router=dispatcher.router, quotas=quotas, run_id=run["run_id"], item=row,
        base_sha=run["base_sha"], head_sha=run["head_sha"], worktree_path=worktree,
        round_number=run["round_number"], worker_pool=run["pool"], recovery_identity=candidate,
        prior_findings=findings, deadline=time.monotonic() + _REVIEW_SECONDS,
        record_final_review=lambda **record: review.update(record),
        record_final_chair=lambda **record: ruling.update(record),
    )
    blocked = (
        outcome.plumbing_failure or review.get("review_head_sha") != run["head_sha"]
        or review.get("diff_sha256") != source["diff_sha256"] or review.get("review_base_sha") != run["base_sha"]
        or review.get("spec_sha256") != row.spec_sha256 or (not outcome.approved and not ruling)
    )
    with dispatch_lock(cfg.state_db_path, legacy_tick=True), store.review_application():
        try:
            _snapshot(dispatcher, source, state)
        except _RECOVERY_ERRORS as error:
            state["status"] = "stale"
            store.set_flag(key, json.dumps(state))
            return {"status": "stale", "detail": str(error)}
        if blocked:
            state["status"] = "review_blocked"
            store.set_flag(key, json.dumps(state))
            return {"status": "review_blocked", "detail": outcome.notes}
        published = time.time()
        ruling_id = store.record_chair_ruling(**(ruling | {"now": published})) if ruling else None
        review_id = store.record_review(**(review | {"update_item_verdict": False, "now": published}))
        awaiting_checkpoint = ruling.get("final_verdict") == "reject" and ruling.get("upheld")
        status = "reviewed" if awaiting_checkpoint else "review_closed"
        state.update(review_id=review_id, ruling_id=ruling_id, status=status,
                     reviewed=digest(_review_and_ruling(store, review_id, ruling_id)))
        store.set_flag(key, json.dumps(state))
        if outcome.approved:
            return _promote_approved_recovery(dispatcher, source, state, review_id, ruling_id, published=published)
    return {"status": status, "review_id": review_id, "ruling_id": ruling_id}


def _candidate_branch(worktree, run):
    """Return the local branch holding the approved head: the attached one, else the run's Factory branch."""
    attached = subprocess.run(["git", "-C", str(worktree), "symbolic-ref", "-q", "HEAD"],
                              capture_output=True, text=True, timeout=30)
    ref = attached.stdout.strip() if attached.returncode == 0 else f"refs/heads/factory/{run['worktree_slug']}"
    tip = subprocess.run(["git", "-C", str(worktree), "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"],
                         capture_output=True, text=True, timeout=30)
    if tip.stdout.strip() != run["head_sha"]:
        raise ValueError("No local branch holds the approved multipart candidate")
    return ref


def _promote_approved_recovery(dispatcher, source, state, review_id, ruling_id, *, published):
    """Queue an independently approved candidate for the normal landing gate.

    The caller holds dispatch_lock and store.review_application(). A refusal leaves
    the parked item, its failed run and the closed recovery unchanged.
    """
    store = dispatcher.store
    result = {"status": state["status"], "review_id": review_id, "ruling_id": ruling_id}
    try:
        row, run, worktree, _, _, _ = _snapshot(dispatcher, source, state)
        branch_ref = _candidate_branch(worktree, run)
        review, ruling = _review_and_ruling(store, review_id, ruling_id)
    except _RECOVERY_ERRORS as error:
        return result | {"detail": str(error)}
    stop = store.recovery_stop(row.item)
    if stop:
        return result | {"detail": stop.reason}
    expected = (run["run_id"], row.item, "diff_review", row.spec_sha256,
                run["base_sha"], run["head_sha"], source["diff_sha256"])
    actual = tuple(review[key] for key in (
        "run_id", "item", "stage", "spec_sha256", "review_base_sha", "review_head_sha", "diff_sha256"))
    if actual != expected or review["reviewer_pool"] == "mechanical" or not _approved(review, ruling):
        return result | {"detail": "Recorded review does not approve the exact parked candidate"}

    store._conn.execute("SAVEPOINT promote_recovery")
    store.update_item_state(
        row.item, status="ready_to_land", consecutive_failures=0, park_reason=None, diagnosis_note=None,
        branch_ref=branch_ref, head_sha=run["head_sha"], review_verdict="approve", review_reason="none",
        now=published,
    )
    # finish_run_record cannot clear failure_class. The run keeps its recorded usage and cost.
    store._conn.execute("UPDATE runs SET status='succeeded', exit_code=0, failure_class=NULL WHERE run_id=?",
                        (run["run_id"],))
    landing = store.landing_review(store.get_item(row.item))
    if not landing or landing["id"] != review_id:
        store._conn.execute("ROLLBACK TO promote_recovery")
        store._conn.execute("RELEASE promote_recovery")
        return result | {"detail": "The landing gate would not select the approved review"}
    store._conn.execute("RELEASE promote_recovery")
    state["status"] = "promoted"
    store.set_flag(_key(run["run_id"]), json.dumps(state))
    return result | {"status": "promoted"}


def _review_and_ruling(store, review_id, ruling_id):
    ruling = store._conn.execute("SELECT * FROM chair_rulings WHERE id=?", (ruling_id,)).fetchone()
    return _review(store, review_id), dict(ruling) if ruling else None


def _checkpoint(dispatcher, source, state, quotas):
    cfg, store = dispatcher.config, dispatcher.store
    run_id = source["run_id"]
    key = _key(run_id)
    with dispatch_lock(cfg.state_db_path, legacy_tick=True), store.review_application():
        row, run, worktree, _, patch, candidate = _snapshot(dispatcher, source, state)
        review, ruling = _review_and_ruling(store, state["review_id"], state["ruling_id"])

    receipt = digest([candidate, review, ruling])
    started = time.monotonic()
    decision, usage, error = None, None, ""
    try:
        decision, usage = assess_flat_patch_checkpoint(
            dispatcher, row, run, worktree, review=review, ruling=ruling, receipt=receipt, quotas=quotas,
        )
    except _RECOVERY_ERRORS as exc:
        error = f"{type(exc).__name__}: {exc}"

    with dispatch_lock(cfg.state_db_path, legacy_tick=True), store.review_application():
        _snapshot(dispatcher, source, state)
        action_id = store.record_steward_action(
            item=row.item, run_id=run_id, incident_kind=FLAT_PATCH_CHECKPOINT,
            action=decision.action if decision else "steward_error",
            diagnosis=(decision.evidence or decision.diagnosis) if decision else error,
            fix_scope=decision.fix_scope if decision else "",
            steward_pool=decision.steward_pool if decision else "steward",
            steward_model=decision.steward_model if decision else "steward",
            steward_effort=decision.steward_effort if decision else "high",
            duration_sec=time.monotonic() - started,
            input_tokens=usage.uncached_input_tokens if usage else 0,
            cached_tokens=usage.cached_tokens if usage else 0,
            output_tokens=usage.output_tokens if usage else 0,
            est_cost_usd=usage.est_cost_usd if usage else 0,
        )
        state.update(status="checkpoint_exhausted", detail=error or decision.diagnosis)
        if decision and decision.action == "route_flat_patch":
            event_id = store.add_inbox_event(
                category="audit", item=row.item, summary="Steward checkpoint authorized flat patch recovery",
                detail=(f"Steward action #{action_id} authorized one reviewed flat patch revision.\n"
                        f"Run {run_id}, review #{review['id']}, Chair ruling #{ruling['id']}.\n"
                        f"Spec {row.spec_sha256}, base {run['base_sha']}, head {run['head_sha']}, diff {review['diff_sha256']}.\n"
                        f"Checkpoint receipt {receipt}\n"
                        f"Progress evidence: {decision.evidence}\nRepair scope: {decision.fix_scope}"),
            )
            event = dict(store._conn.execute("SELECT * FROM inbox_events WHERE id=?", (event_id,)).fetchone())
            state.update(status="authorized", event_id=event_id,
                         authorization=digest([_parked_item_identity(row), run, event, review, ruling, patch]))
            store.set_flag("last_duty_audit_at", "0")
        store.set_flag(key, json.dumps(state))
    return {key: state[key] for key in ("status", "detail", "event_id", "review_id", "ruling_id") if key in state}
