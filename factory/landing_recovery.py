"""Obtain a fresh cold review of a successful run without reopening worker accounting."""

from contextlib import nullcontext
import re
import subprocess
import tempfile
import time
from pathlib import Path

from .reviewed_handoffs import admission_allowed
from .reviewer import review_completed_run, review_diff_sha256, sealed_review_spec_identity
from .spec import validate_acceptance_spec
from .split_review import _pinned_worktree
from .state import dispatch_lock
from .worker import (
    MAX_RECEIPT_REVIEW_ATTEMPTS, ReviewClaim, _launch_review, file_claim_held, landing_capacity_blocked,
)

_RETRY_SECONDS = 60
_REVIEW_SECONDS = 900


def current_claim(dispatcher, item) -> ReviewClaim | None:
    """Recheck the winning run, original approval and all holds before and after cold review."""
    store = dispatcher.store
    row = store.get_item(item)
    if not row or row.status != "ready_to_land" or row.hold_landing or row.review_verdict != "approve":
        return None
    check = store.check_landing_review(row)
    if (not check.recoverable or dispatcher.is_global_hold() or dispatcher.is_sleep_active()
            or not admission_allowed(store, item, landing=True)):
        return None
    source, run = check.review, store.get_run(check.run_id)
    if (not run or not row.spec_approved_by or not row.spec_sha256 or not row.spec_text
            or run["stage"] not in ("design", "build")
            or (run["item"], run["head_sha"]) != (item, row.head_sha)
            or source["reviewer_pool"] == "mechanical" or source["rejection_reason"] != "none"
            or not all(re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", sha or "")
                       for sha in (run["base_sha"], run["head_sha"]))
            or store._conn.execute("SELECT 1 FROM runs WHERE item=? AND status='running'", (item,)).fetchone()):
        return None
    try:
        spec = validate_acceptance_spec(row.spec_text, approved_by=row.spec_approved_by)
    except ValueError:
        return None
    if (spec.item, spec.spec_sha256, spec.allowed_languages) != (item, row.spec_sha256, row.allowed_languages):
        return None
    # A docs-only design may already have advanced the item's pipeline_stage to build.
    return ReviewClaim(run["run_id"], item, run["worktree_slug"], run["stage"], run["round_number"],
                       sealed_review_spec_identity(row), run["base_sha"], run["head_sha"], row.branch_ref or "",
                       0, 0, 0, source_review_id=source["id"], source_diff_sha256=source["diff_sha256"])


def recover_landing_reviews(dispatcher, *, quotas, reviewer_fn=None, background_reviews=False,
                            config_path=None, now=None):
    """Reserve at most one bounded attempt per tick, including across process restarts."""
    cfg, store = dispatcher.config, dispatcher.store
    ts = time.time() if now is None else now
    if not (reviewer_fn or cfg.reviewer_commands):
        return []
    for row in store.list_items(status="ready_to_land"):
        if row.hold_landing:
            continue
        claim = current_claim(dispatcher, row.item)
        if not claim or file_claim_held(claim.lock_path(cfg)):
            continue
        prior = store._conn.execute(
            "SELECT * FROM landing_review_recoveries WHERE source_review_id=?", (claim.source_review_id,)).fetchone()
        if prior and (prior["final_review_id"] or prior["attempts"] >= MAX_RECEIPT_REVIEW_ATTEMPTS
                      or prior["retry_at"] > ts):
            continue
        if review_diff_sha256(cfg.repo_root, claim.base_sha, claim.head_sha) != claim.source_diff_sha256:
            with store._conn:
                check = store.check_landing_review(row)
                store.record_landing_refusal_tx(row.item, f"{check.detail()}, diff_sha256 mismatch or unavailable",
                                                now=ts)
            continue
        if landing_capacity_blocked(cfg, store):
            return []
        with store.review_application():
            if current_claim(dispatcher, row.item) != claim:
                continue
            check = store.audit_landing_review_tx(row, now=ts)
            reserved = store._conn.execute(
                """INSERT INTO landing_review_recoveries(source_review_id,attempts,retry_at) VALUES (?,1,?)
                   ON CONFLICT(source_review_id) DO UPDATE SET attempts=attempts+1,retry_at=excluded.retry_at
                   WHERE final_review_id IS NULL AND attempts<? AND retry_at<=?""",
                (claim.source_review_id, ts + _RETRY_SECONDS, MAX_RECEIPT_REVIEW_ATTEMPTS, ts))
            if not reserved.rowcount:
                continue
        if background_reviews and reviewer_fn is None:
            try:
                if _launch_review(cfg, claim, config_path):
                    return [dict(item=row.item, run_id=claim.run_id, state=row.status, landing_review="started")]
            except OSError as exc:
                with store._conn:
                    store.record_landing_refusal_tx(row.item, f"{check.detail()}, launch failed: {exc}", now=ts)
            return []
        return [review_candidate(dispatcher, claim, quotas=quotas, reviewer_fn=reviewer_fn, now=now)]
    return []


def review_candidate(dispatcher, claim, *, quotas, reviewer_fn=None, detached=False, now=None):
    """Review a detached checkout of the recorded head. Publish only against the same unbound approval."""
    cfg, store = dispatcher.config, dispatcher.store
    outcome = dict(item=claim.item, run_id=claim.run_id, state="ready_to_land")
    parts, review, chair = [], {}, {}
    try:
        if current_claim(dispatcher, claim.item) != claim:
            raise ValueError("candidate or hold changed before review")
        row, run = store.get_item(claim.item), store.get_run(claim.run_id)
        if review_diff_sha256(cfg.repo_root, claim.base_sha, claim.head_sha) != claim.source_diff_sha256:
            raise ValueError("original diff_sha256 mismatch or unavailable")
        subprocess.run(["git", "-C", str(cfg.repo_root), "merge-base", "--is-ancestor",
                        claim.base_sha, claim.head_sha], check=True, capture_output=True)
        cfg.worktrees_root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=cfg.worktrees_root) as scratch, _pinned_worktree(
                cfg.repo_root, Path(scratch) / "review", claim.head_sha) as checkout:
            verdict = review_completed_run(
                config=cfg, store=store, router=dispatcher.router, quotas=quotas, run_id=claim.run_id,
                item=row, base_sha=claim.base_sha, head_sha=claim.head_sha, worktree_path=checkout,
                worker_pool=run["pool"], round_number=claim.round_number, review_stage=claim.review_stage,
                reviewer_fn=reviewer_fn, record_final_review=lambda **r: review.update(r),
                record_final_chair=lambda **r: chair.update(r), fresh_review_parts=parts,
                deadline=time.monotonic() + _REVIEW_SECONDS, now=now)
        if verdict.plumbing_failure:
            raise ValueError(verdict.plumbing_failure)
        expected = dict(run_id=claim.run_id, item=row.item, stage=claim.review_stage, spec_sha256=row.spec_sha256,
                        diff_sha256=claim.source_diff_sha256, review_base_sha=claim.base_sha,
                        review_head_sha=claim.head_sha, verdict=verdict.verdict, rejection_reason=verdict.rejection_reason)
        if (verdict.diff_sha256 != claim.source_diff_sha256 or review != {**review, **expected}
                or verdict.completion or verdict.reviewer_pool == "mechanical"):
            raise ValueError(f"no exact independent verdict: {verdict.notes[:300]}")
        if chair and (any(chair.get(k) != expected[k] for k in ("run_id", "item", "stage", "spec_sha256"))
                      or (chair["final_verdict"] == "approve") != verdict.approved):
            raise ValueError("Chair ruling does not match the review")
        lock = dispatch_lock(cfg.state_db_path, legacy_tick=True) if detached else nullcontext()
        with lock, store.review_application():
            if current_claim(dispatcher, claim.item) != claim or store.get_item(row.item) != row:
                raise ValueError("candidate, hold or ruling changed during review")
            for part in parts:
                store.record_review(**part)
            if chair:
                store.record_chair_ruling(**chair)
            final_id = store.record_review(**review)
            linked = store._conn.execute(
                """UPDATE landing_review_recoveries SET final_review_id=?
                   WHERE source_review_id=? AND final_review_id IS NULL""", (final_id, claim.source_review_id))
            if not linked.rowcount:
                raise ValueError("no outstanding review reservation")
            if verdict.approved:
                if ((store.landing_review(row) or {}).get("id") != final_id
                        or not admission_allowed(store, row.item, landing=True)):
                    raise ValueError("new approval failed landing admission")
                store._conn.execute(
                    """UPDATE inbox_events SET resolved=1,resolution=?,resolved_at=?
                       WHERE item=? AND summary='Landing review refused' AND resolved=0 AND instr(detail, ?) > 0""",
                    (f"Exact approval #{final_id}", time.time() if now is None else now, row.item,
                     f"review_id={claim.source_review_id},"))
            else:
                store.audit_landing_review_tx(row, now=time.time() if now is None else now)
        return {**outcome, "review_verdict": verdict.verdict, "review_id": final_id}
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        detail = f"run={claim.run_id}, review_id={claim.source_review_id}, recovery refused: {str(exc)[:400]}"
        with store._conn:
            store.record_landing_refusal_tx(claim.item, detail, now=time.time() if now is None else now)
        return {**outcome, "reviewer_error": detail}
