"""Establish the worker's comparison range before issuing any review receipts."""

import json
from pathlib import Path
import re
import subprocess

from .retrospective_split import get_slice
from .reviewer import review_diff_sha256, sealed_review_spec_identity
from .spec import validate_acceptance_spec


def _git(path: Path, *args: str) -> str:
    return subprocess.check_output(
        ["git", "--no-replace-objects", "-C", str(path), *args],
        text=True, stderr=subprocess.PIPE, timeout=30,
    ).strip()


def _common(repo, left, right):
    bases = _git(repo, "merge-base", "--all", left, right).splitlines()
    if len(bases) != 1:
        raise ValueError("no unique merge base")
    return bases[0]


def verified_review_base(store, repo: Path, worktree: Path, item: str, base: str, head: str) -> str:
    """Exclude only an independently advanced upstream prefix, never a guessed HEAD~N."""
    if not all(re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", sha) for sha in (base, head)):
        raise ValueError("missing full commit identities")
    common_dir = ("rev-parse", "--path-format=absolute", "--git-common-dir")
    if _git(repo, *common_dir) != _git(worktree, *common_dir) or _common(repo, base, head) != base:
        raise ValueError("candidate does not descend from its assigned base")
    if base == head:
        return base  # Leave empty-diff and prerequisite completion decisions to the reviewer.
    if _git(repo, "rev-list", "--merges", "-1", f"{base}..{head}"):
        raise ValueError("merge in worker history")

    # Never use resolve_base_sha's local HEAD fallback as evidence of upstream work.
    try:
        upstream = _git(repo, "rev-parse", "--verify", "--quiet", "refs/remotes/origin/master^{commit}")
    except subprocess.CalledProcessError as exc:
        if exc.returncode == 1 and "origin" not in _git(repo, "remote").splitlines():
            return base
        raise ValueError("missing origin/master") from exc
    shared = _common(repo, upstream, head)
    if shared == base:
        return base
    # An approved predecessor may still be off master, even after its squash
    # lands. Its reviewed head stays the exact lower bound of the successor.
    predecessor = any(
        (dep := store.get_item(name)) and (
            (dep.status == "ready_to_land" and dep.head_sha == base) or store._conn.execute(
                "SELECT 1 FROM runs WHERE item=? AND head_sha=? AND status IN ('succeeded','plumbing_ready')",
                (name, base)).fetchone())
        for name in store.get_item(item).depends_on
    )
    common = _common(repo, base, shared)
    if predecessor and common == shared:
        return base
    if shared == head or common != base:
        raise ValueError("no distinct candidate above an upstream advancement")
    if predecessor or get_slice(store, item):
        raise ValueError("candidate must retain its assigned predecessor base")
    _verify_adoption(repo, worktree, base, shared, head)
    return shared


def _verify_adoption(repo, worktree, base, shared, head):
    # A fast-forward of master through an item commit also yields a unique
    # merge base. Require evidence in this checkout of adopting the upstream
    # boundary, and refuse to discard any locally created commit in that prefix.
    prefix = set(_git(repo, "rev-list", f"{base}..{shared}").splitlines())
    adopted = False
    log = _git(worktree, "reflog", "show", "--format=%H %gs", "HEAD").splitlines()
    for index, entry in enumerate(log):
        sha, _, action = entry.partition(" ")
        if sha not in prefix:
            continue
        if action.startswith(("commit", "cherry-pick")) or " (pick)" in action or " (continue)" in action:
            raise ValueError("upstream includes a commit made in the worker checkout")
        if sha != shared or adopted:
            continue
        if " (start): checkout " in action:
            # Compare with the completed replay, before any later edits can
            # mask commits left behind by a partial --onto.
            replay = next((line.split()[0] for line in reversed(log[:index]) if " (finish): " in line), None)
            if not replay or index + 1 == len(log):
                raise ValueError("missing pre-rebase or replay tip")
            prior = log[index + 1].split()[0]
            before = int(_git(repo, "rev-list", "--count", f"{shared}..{prior}"))
            after = int(_git(repo, "rev-list", "--count", f"{shared}..{replay}"))
            if before != after or _common(repo, head, replay) != replay:
                raise ValueError("rebase did not retain every item commit")
            adopted = True
        elif action.startswith(("checkout:", "reset:")) or action.endswith("Fast-forward"):
            if index + 1 < len(log):
                prior = log[index + 1].split()[0]
                if _common(repo, prior, shared) != prior:
                    raise ValueError("checkout left worker commits behind")
            adopted = True
    if not adopted:
        raise ValueError("no checkout evidence of the upstream boundary")


def restore_rebased_reviews(dispatcher, *, now=None):
    """Intercept the retrospective's normal requeue before it can launch another worker."""
    from .reviewed_handoffs import admission_allowed
    from .worker import _active_chair_hold, file_claim_held

    store, cfg = dispatcher.store, dispatcher.config
    if dispatcher.is_global_hold() or dispatcher.is_sleep_active():
        return
    sources = store._conn.execute(
        """SELECT r.run_id, r.item, t.retro_id, s.commit_sha FROM retrospectives t
           JOIN self_repairs s ON s.retro_id=t.retro_id AND s.item=t.item
           JOIN runs r ON r.run_id=t.run_id AND r.item=t.item
           JOIN work_items w ON w.item=t.item
           WHERE t.status='concluded' AND t.pattern_key='stale_dispatch_base_after_worker_rebase'
             AND t.disposition='factory_or_harness_fix' AND t.root_cause_class='factory_bug'
             AND s.status='landed' AND s.test_rc=0 AND s.review_verdict='approve'
             AND w.status='queued' AND r.status='failed' AND r.run_id=(
                 SELECT run_id FROM runs WHERE item=w.item ORDER BY started_at DESC, rowid DESC LIMIT 1)
             AND NOT EXISTS (SELECT 1 FROM review_handoffs h WHERE h.run_id=r.run_id)"""
    ).fetchall()
    for source in sources:
        item, run_id = source["item"], source["run_id"]
        with store.review_application():
            row, run = store.get_item(item), store.get_run(run_id)
            if (row.status != "queued" or run["status"] != "failed" or store.recovery_stop(item)
                    or not admission_allowed(store, item, landing=False)):
                continue
            prefix = f"[Self-repaired Factory {source['commit_sha'][:10]} via {source['retro_id']}]"
            if not (row.diagnosis_note or "").startswith(prefix):
                continue
            try:
                if (row.park_reason or _active_chair_hold(store, row, "diff_review")
                        or store._conn.execute("SELECT 1 FROM worktree_locks WHERE item=? OR worktree_slug=?",
                                               (item, run["worktree_slug"])).fetchone()
                        or any(r["item"] == item for r in store.list_active_runs())
                        or file_claim_held(cfg.effective_runs_dir / run_id / "review.lock")):
                    raise ValueError("candidate held or already owned")
                with store.provisional_writes():
                    _restore_candidate(store, cfg, row, run, now)
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                note = f"Reconcile the rejected candidate before review: {exc}"
                store.update_item_state(item, status="paused_diagnosis", diagnosis_note=note,
                                        park_reason=row.park_reason or f"[Factory Plumbing] {note}", now=now)
                store.add_inbox_event(category="factory_plumbing", item=item, summary=note,
                                      detail=f"run={run_id}", now=now)


def _restore_candidate(store, cfg, row, run, now):
    run_id, base, head = run["run_id"], run["base_sha"], run["head_sha"]
    old = store.latest_review_for_item(row.item)
    if (not old or not head or not base or not row.spec_text or not row.spec_approved_by
            or (run["stage"], row.pipeline_stage, run["round_number"]) != ("build", "build", row.round_count)
            or run["failure_class"] != "review_reject:language_violation"
            or (row.review_verdict, row.review_reason) != ("reject", "language_violation")
            or (row.spec_changed_at or 0) > run["started_at"]
            or (old["run_id"], old["stage"], old["spec_sha256"]) != (run_id, "diff_review", row.spec_sha256)
            or (old["verdict"], old["rejection_reason"], old["reviewer_pool"], old["reviewer_model"])
            != ("reject", "language_violation", "mechanical", "sealed-language-gate")
            or old["review_base_sha"] not in (None, base) or old["review_head_sha"] not in (None, head)
            or store.list_chair_rulings(run_id=run_id) or store._conn.execute(
                "SELECT 1 FROM reviews WHERE run_id=? AND id<>?", (run_id, old["id"])).fetchone()):
        raise ValueError("original mechanical rejection or seal changed")
    spec = validate_acceptance_spec(row.spec_text, approved_by=row.spec_approved_by)
    if (spec.item, spec.spec_sha256, spec.allowed_languages) != (row.item, row.spec_sha256, row.allowed_languages):
        raise ValueError("invalid acceptance seal")
    wt = cfg.worktrees_root / run["worktree_slug"]
    effective = verified_review_base(store, cfg.repo_root, wt, row.item, base, head)
    branch = _git(wt, "symbolic-ref", "HEAD")
    exit_record = json.loads((cfg.effective_runs_dir / run_id / "exit.json").read_text())
    if (effective == base or _git(wt, "rev-parse", "HEAD") != head or _git(wt, "status", "--porcelain")
            or not isinstance(exit_record, dict) or exit_record.get("exit_code") != 0
            or review_diff_sha256(wt, base, head) != old["diff_sha256"]):
        raise ValueError("cannot reproduce the original rejection on the clean worker exit")
    diff_sha = review_diff_sha256(wt, effective, head)
    if not diff_sha or diff_sha == old["diff_sha256"]:
        raise ValueError("no corrected review range")

    # Keep the old rejection, worker usage and round. The normal poller owns
    # the new review, including its capacity, Chair and publication checks.
    if not store.acquire_worktree_lock(run["worktree_slug"], item=row.item, run_id=run_id,
            pid=run["pid"], pgid=run["pgid"], proc_start_ticks=run["proc_start_ticks"], now=now):
        raise ValueError("checkout is in use")
    store._conn.execute(
        """UPDATE runs SET status='running',current_phase='adversarial_review',failure_class=NULL,
           exit_code=NULL,ended_at=NULL,changed_files_count=NULL,changed_crates_count=NULL WHERE run_id=?""",
        (run_id,))
    store.bind_review_range_tx(run_id, dispatch_base_sha=base, base_sha=effective, head_sha=head, branch_ref=branch,
                               spec_identity=sealed_review_spec_identity(row), diff_sha256=diff_sha,
                               source_review_id=old["id"])
    store.update_item_state(row.item, status="reviewing", review_verdict=None, review_reason=None, now=now)
