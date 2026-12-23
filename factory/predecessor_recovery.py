"""Recover a clean worker exit paused when its reviewed base was reclassified."""

import hashlib
import json
import subprocess
import uuid

from .recovery_material import RecoveryMaterialError, capture_uncommitted
from .retrospective_split import get_slice
from .review_range import _check_seal, _common, _git, _linear_range, verified_review_base
from .reviewed_handoffs import admission_allowed
from .reviewer import sealed_review_spec_identity

_PAUSE = "Reconcile worker ancestry before review: no distinct candidate above an upstream advancement"


def _source(dispatcher, event, row, pending=None):
    """Match the exact pause to the latest run. Never consume a different hold or a completed review."""
    from .worker import _active_chair_hold, file_claim_held

    store, cfg = dispatcher.store, dispatcher.config
    latest = store._conn.execute(
        "SELECT * FROM runs WHERE item=? ORDER BY started_at DESC, rowid DESC LIMIT 1", (row.item,)).fetchone()
    run = latest
    if pending:
        if not latest or latest["run_id"] != (pending["worker_run_id"] or pending["source_run_id"]):
            raise ValueError("reconciliation superseded")
        run = store.get_run(pending["source_run_id"])
    if (not run or (run["status"], run["failure_class"], run["exit_code"]) !=
            ("reviewer_error", "review_ancestry_unverified", -2)):
        raise ValueError("no ancestry pause")
    run_id, base, head, slug = (run[k] for k in ("run_id", "base_sha", "head_sha", "worktree_slug"))
    if store._conn.execute("SELECT 1 FROM runs WHERE (item=? OR worktree_slug=?) AND status IN ('running','reviewing')",
                           (row.item, slug)).fetchone():
        raise ValueError("active worker")
    locks = store._conn.execute("SELECT worktree_slug FROM worktree_locks WHERE item=? OR worktree_slug=?",
                                (row.item, slug)).fetchall()
    for (locked,) in locks:
        if store.is_worktree_locked(locked, is_pgid_alive=dispatcher._is_pgid_alive,
                                    read_proc_ticks=dispatcher._read_proc_ticks):
            raise ValueError("active worktree lock")
    if (event["detail"] != f"run={run_id} base={base} head={head}" or not base or not head or base == head
            or (run["stage"], row.pipeline_stage, run["round_number"]) != ("build", "build", row.round_count + 1)
            or slug != row.item.lower().replace(".", "-") or (row.spec_changed_at or 0) > run["started_at"]
            or get_slice(store, row.item) or store.recovery_stop(row.item) or store.review_handoff(run_id)
            or not admission_allowed(store, row.item, landing=False) or _active_chair_hold(store, row, "diff_review")
            or store.list_chair_rulings(run_id=run_id)
            or store._conn.execute(
                """SELECT 1 FROM reviews WHERE run_id=? AND (stage!='diff_review_coverage' OR item!=?
                   OR spec_sha256!=? OR review_base_sha IS NOT ? OR review_head_sha IS NOT ?)""",
                (run_id, row.item, row.spec_sha256, base, head)).fetchone()
            or file_claim_held(cfg.effective_runs_dir / run_id / "review.lock")
            or file_claim_held(cfg.effective_runs_dir / latest["run_id"] / "review.lock")):
        raise ValueError("stale or held candidate")
    _check_seal(row)
    wt = cfg.worktrees_root / slug
    exit_record = json.loads((cfg.effective_runs_dir / run_id / "exit.json").read_text())
    if (not isinstance(exit_record, dict) or exit_record.get("exit_code") != 0
            or _git(wt, "symbolic-ref", "HEAD") != f"refs/heads/factory/{slug}"
            or verified_review_base(store, cfg.repo_root, wt, row.item, base, head, run_id=run_id,
                                    require_replacement=True, pin_legacy=pending is None) != base):
        raise ValueError("unverified predecessor or worker exit")
    return run, wt


def _ref(head):
    return f"refs/factory/recovery/{head}"


def _pin(repo, head):
    # A crash after pinning can leave the Git ref without the SQLite row.
    ref = _ref(head)
    try:
        _git(repo, "update-ref", "--no-deref", ref, head, "")
    except subprocess.CalledProcessError:
        if _git(repo, "rev-parse", "--verify", ref) != head:
            raise
    return ref


def restore_predecessor_pauses(dispatcher, *, now=None):
    """Pin before requeue. The pause already returned the round and recorded no engineering failure."""
    store, cfg = dispatcher.store, dispatcher.config
    if dispatcher.is_global_hold() or dispatcher.is_sleep_active():
        return
    events = store._conn.execute(
        """SELECT e.id FROM inbox_events e JOIN work_items w ON w.item=e.item
           WHERE e.resolved=0 AND e.category='factory_plumbing' AND e.summary=? AND w.status='paused_diagnosis'
             AND NOT EXISTS (SELECT 1 FROM predecessor_reconciliations p WHERE p.event_id=e.id)""",
        (_PAUSE,)).fetchall()
    for (event_id,) in events:
        try:
            with store.review_application():
                event = store._conn.execute("SELECT * FROM inbox_events WHERE id=? AND resolved=0", (event_id,)).fetchone()
                row = event and store.get_item(event["item"])
                if (not row or row.status != "paused_diagnosis" or row.diagnosis_note != _PAUSE
                        or row.park_reason != f"[Factory Plumbing] {_PAUSE}"):
                    continue
                run, wt = _source(dispatcher, event, row)
                head = run["head_sha"]
                if _git(wt, "rev-parse", "HEAD") != head or _git(wt, "status", "--porcelain"):
                    raise ValueError("worker checkout changed")
                ref = _pin(cfg.repo_root, head)
                store._conn.execute(
                    """INSERT INTO predecessor_reconciliations
                       (event_id,item,source_run_id,base_sha,head_sha,spec_identity) VALUES (?,?,?,?,?,?)""",
                    (event_id, row.item, run["run_id"], run["base_sha"], head, sealed_review_spec_identity(row)))
                store.update_item_state(row.item, status="queued", park_reason=None, last_failure_sig="rebase_conflict",
                    branch_ref=None, head_sha=None, review_verdict=None, review_reason=None, now=now,
                    diagnosis_note=f"Reconcile the unreviewed candidate at {ref} from inbox #{event_id} on origin/master.")
        except (OSError, ValueError, subprocess.SubprocessError):
            # Keep the original pause and its evidence intact.
            continue


def claim_reconciliation_tx(store, claim, item, run_id, master, now):
    """Only transfer ownership from the exact interrupted attempt this dispatch resumed."""
    event_id, prior = claim
    claimed = store._conn.execute(
        """UPDATE predecessor_reconciliations SET worker_run_id=?
           WHERE event_id=? AND item=? AND worker_run_id IS ? AND target_sha=?""",
        (run_id, event_id, item, prior, master))
    if not claimed.rowcount:
        raise ValueError("reconciliation already claimed")
    if not prior:
        resolved = store._conn.execute(
            """UPDATE inbox_events SET resolved=1, resolution=?, resolved_at=?
               WHERE id=? AND item=? AND resolved=0""",
            (f"Reconciliation dispatched as {run_id} on {master}", now, event_id, item))
        if not resolved.rowcount:
            raise ValueError("reconciliation pause changed")


def _conflict_state(wt):
    # A pristine interrupted apply can be repeated on a newer master. Replaying
    # its conflict markers as staged content instead would lose the unmerged index.
    if not _git(wt, "ls-files", "-u") or _git(wt, "ls-files", "--others", "--exclude-standard"):
        return None
    diff = subprocess.check_output(["git", "--no-replace-objects", "-C", str(wt), "diff", "--binary",
                                    "--no-ext-diff", "--no-textconv", "HEAD", "--"], stderr=subprocess.PIPE)
    return hashlib.sha256(_git(wt, "ls-files", "--stage", "-z").encode() + diff).hexdigest()


def _replay(store, wt, pending, master):
    """Persist the range before each reset. A crash may leave either side checked out."""
    target = pending["target_sha"]
    base = pending["replay_base_sha"] or pending["base_sha"]
    head = pending["replay_head_sha"] or pending["head_sha"]
    current = _git(wt, "rev-parse", "HEAD")
    # The new target was recorded but reset never ran. Recheck the old
    # conflicts and capture any intervening edits relative to their real base.
    if current == pending["reset_from_sha"]:
        target = current
    dirty = bool(_git(wt, "status", "--porcelain"))
    snapshot = None
    if target and _common(wt, target, current) == target:
        if current != target or dirty:
            if target == master == pending["target_sha"]:
                return "Inspect the interrupted replay and finish resolving any conflicts."
            # A newer master requires a fresh replay. Save the entire in-progress
            # implementation, including committed work, conflicts and untracked edits.
            if current != target:
                _linear_range(wt, target, current)
            pristine = (current == target and pending["conflict_state"]
                        and _conflict_state(wt) == pending["conflict_state"])
            if not pristine:
                snapshot = capture_uncommitted(wt, wt, f"reconcile-{uuid.uuid4().hex}") if dirty else None
                base, head = target, snapshot[1] if snapshot else current
                _pin(wt, head)
    elif current != head or dirty:
        raise ValueError("worker checkout changed")

    git = ["git", "--no-replace-objects", "-C", str(wt)]
    patch = subprocess.check_output(git + ["diff", "--binary", "--full-index", "--no-renames",
        "--no-ext-diff", "--no-textconv", "--no-color", base, head, "--"], stderr=subprocess.PIPE)
    if not patch or _git(wt, "rev-parse", "--verify", _ref(head)) != head:
        raise ValueError("empty or unpinned worker delta")
    with store._conn:
        changed = store._conn.execute(
            """UPDATE predecessor_reconciliations SET target_sha=?, reset_from_sha=?, replay_base_sha=?, replay_head_sha=?
               WHERE event_id=? AND worker_run_id IS ? AND target_sha IS ?""",
            (master, target if current == target and not snapshot else None, base, head,
             pending["event_id"], pending["worker_run_id"], pending["target_sha"]))
        if not changed.rowcount:
            raise ValueError("reconciliation changed")
        if snapshot:
            # Switch to the pinned tree before committing the new target. After
            # a crash this tree is valid on either side of the transaction.
            _git(wt, "reset", "--hard", head)
    _git(wt, "reset", "--hard", master)
    replay = subprocess.run(git + ["apply", "--3way", "--index", "-"], input=patch, capture_output=True)
    with store._conn:
        store._conn.execute(
            "UPDATE predecessor_reconciliations SET reset_from_sha=NULL, conflict_state=? WHERE event_id=?",
            (_conflict_state(wt) if replay.returncode else None, pending["event_id"]))
    result = ("The implementation is staged for verification." if not replay.returncode else
              "Automatic replay failed. Resolve conflicts and port any unapplied edits from the pinned range. "
              + replay.stderr.decode(errors="replace")[-1500:])
    return result


def prepare_reconciliation(dispatcher, row, slug, master):
    """Resume only the refunded round. Never pass its worktree through normal reset/clean."""
    store, cfg = dispatcher.store, dispatcher.config
    pending = store._conn.execute(
        """SELECT p.*, r.status AS worker_status FROM predecessor_reconciliations p
           LEFT JOIN runs r ON r.run_id=p.worker_run_id
           WHERE p.item=? ORDER BY p.event_id DESC LIMIT 1""", (row.item,)).fetchone()
    if not pending:
        return None, ""
    prior = pending["worker_run_id"]
    if prior and pending["worker_status"] not in ("auth_failed", "quota_exhausted", "stopped", "running"):
        if pending["worker_status"] != "succeeded" or row.last_failure_sig != "rebase_conflict":
            return None, ""
    event = store._conn.execute(
        "SELECT * FROM inbox_events WHERE id=? AND item=? AND category='factory_plumbing' AND summary=? AND resolved=?",
        (pending["event_id"], row.item, _PAUSE, int(bool(prior)))).fetchone()
    try:
        if (not event or row.status != "queued" or row.park_reason or dispatcher.is_sleep_active()
                or dispatcher.is_global_hold() or store.get_item(row.item) != row):
            raise ValueError("reconciliation no longer authorized")
        if cfg.fetch_origin_on_worktree_setup:
            _git(cfg.repo_root, "fetch", "origin")
        with store.review_application():
            run, wt = _source(dispatcher, event, row, pending)
        base, head = pending["base_sha"], pending["head_sha"]
        ref = _ref(head)
        if (run["run_id"] != pending["source_run_id"] or (run["base_sha"], run["head_sha"]) != (base, head)
                or sealed_review_spec_identity(row) != pending["spec_identity"] or slug != run["worktree_slug"]
                or _git(wt, "rev-parse", "--verify", ref) != head
                or _git(wt, "rev-parse", "--verify", "refs/remotes/origin/master^{commit}") != master):
            raise ValueError("reconciliation pins changed")
        result = _replay(store, wt, pending, master)
        saved = store._conn.execute(
            "SELECT replay_base_sha, replay_head_sha FROM predecessor_reconciliations WHERE event_id=?",
            (pending["event_id"],)).fetchone()
        if saved["replay_head_sha"] != head:
            result += f" Prior progress: git diff {saved['replay_base_sha']} {_ref(saved['replay_head_sha'])}."
        return (pending["event_id"], prior), (
            f"\n## Unreviewed implementation from {run['run_id']}\n"
            f"Reconcile only `git diff {base} {ref}` on {master}. Do not replay the predecessor.\n"
            f"{result}\nCheck every change and remove all conflict markers. Preserve upstream edits, run the sealed tests and commit "
            "the resolved result. The entire diff requires fresh independent review and normal landing gates.\n")
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise RecoveryMaterialError(f"Cannot reconcile inbox #{pending['event_id']}: {exc}") from exc
