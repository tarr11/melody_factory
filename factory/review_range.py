"""Establish the worker's comparison range before issuing any review receipts."""

from dataclasses import replace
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


def record_dispatch_predecessor_tx(store, run_id, item, base):
    """Snapshot the exact winning approval in the transaction recording the assignment."""
    row = store.get_item(item)
    if not row or not base:
        return
    for name in row.depends_on:
        dep = store.get_item(name)
        if not dep or dep.status != "ready_to_land" or dep.head_sha != base:
            continue
        review = store.landing_review(dep)
        if review and review["reviewer_pool"] != "mechanical":
            _pin_predecessor(store, run_id, row, dep, review, review["review_base_sha"], base)
            return


def _pin_predecessor(store, run_id, row, dep, review, base, head):
    store._conn.execute(
        """INSERT INTO dispatch_predecessors
           (run_id,item,spec_identity,dependency,dependency_identity,review_id,base_sha,head_sha,diff_sha256,legacy)
           VALUES (?,?,?,?,?,?,?,?,?,?)""",
        (run_id, row.item, sealed_review_spec_identity(row), dep.item, sealed_review_spec_identity(dep),
         review["id"], base, head, review["diff_sha256"], review["review_base_sha"] is None))


def _check_seal(row):
    if not row.spec_text or not (row.spec_approved_by or "").strip():
        raise ValueError("missing acceptance seal")
    spec = validate_acceptance_spec(row.spec_text, approved_by=row.spec_approved_by)
    if (spec.item, spec.spec_sha256, spec.allowed_languages) != (row.item, row.spec_sha256, row.allowed_languages):
        raise ValueError("invalid acceptance seal")


def _linear_range(repo, base, head):
    if (not all(re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", sha or "") for sha in (base, head))
            or base == head or _common(repo, base, head) != base
            or _git(repo, "rev-list", "--merges", "-1", f"{base}..{head}")):
        raise ValueError("invalid predecessor patch range")


def _patch_digest(repo, base, head):
    _linear_range(repo, base, head)
    digest = review_diff_sha256(repo, base, head)
    if not digest or not _git(repo, "diff-tree", "--no-commit-id", "--name-only", "-r", base, head):
        raise ValueError("predecessor patch unavailable")
    return digest


def _landed_digest(repo, receipt, item):
    base, head = receipt["base_sha"], receipt["candidate_sha"]
    items = json.loads(receipt["items_json"])
    if not isinstance(items, list) or items.count(item) != 1:
        raise ValueError("predecessor missing from landing receipt")
    # A batch has one squash per item and can include separate plan commits.
    # Bind the item's patch to the ordered Work-Item trailers inside the gated range.
    _linear_range(repo, base, head)
    lines = _git(repo, "log", "--reverse", "--format=%H %P %(trailers:key=Work-Item,valueonly,separator=%x2C)",
                 f"{base}..{head}").splitlines()
    patches = [fields for line in lines if len(fields := line.split()) > 2]
    if items == [item] and len(lines) == 1 and not patches:
        return _patch_digest(repo, base, head)
    if [p[2:] for p in patches] != [[name] for name in items]:
        raise ValueError("ambiguous predecessor landing")
    commit, parent, _ = patches[items.index(item)]
    return _patch_digest(repo, parent, commit)


def _replacement_approval(store, repo, dep, digest):
    review = store.landing_review(dep)
    if (not review or review["reviewer_pool"] == "mechanical" or review["rejection_reason"] != "none"
            or review["diff_sha256"] != digest
            or _patch_digest(repo, review["review_base_sha"], review["review_head_sha"]) != digest):
        raise ValueError("no equivalent reviewed predecessor replacement")
    return review


def _verify_replacement(store, repo, dep, digest):
    """The landed item points at the squash, while its winning run points at the reviewed commit."""
    landed = dep.head_sha
    receipt = store._conn.execute(
        """SELECT f.* FROM factory_landing_receipts f JOIN landings l ON l.candidate_sha=f.candidate_sha
           WHERE l.landed_sha=f.candidate_sha AND l.gate_exit_code=0 AND f.candidate_sha=?
             AND l.items_json=f.items_json AND l.created_at>=f.created_at""", (landed,)).fetchone()
    upstream = _git(repo, "rev-parse", "--verify", "refs/remotes/origin/master^{commit}")
    if (not receipt or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", landed)
            or _git(repo, "rev-parse", f"{landed}^{{tree}}") != receipt["tree_sha"]
            or _common(repo, landed, upstream) != landed or _landed_digest(repo, receipt, dep.item) != digest):
        raise ValueError("no exact predecessor landing receipt on origin/master")
    winner = store._conn.execute(
        """SELECT head_sha, ended_at FROM runs WHERE item=? AND status IN ('succeeded','plumbing_ready')
           ORDER BY ended_at DESC, rowid DESC LIMIT 1""", (dep.item,)).fetchone()
    if not winner or winner["ended_at"] is None or winner["ended_at"] > receipt["created_at"]:
        raise ValueError("missing successful predecessor replacement")
    review = _replacement_approval(store, repo, replace(dep, head_sha=winner["head_sha"]), digest)
    if review["created_at"] > receipt["created_at"]:
        raise ValueError("missing predecessor approval before landing")


def _assigned_dependency(store, row, run, pin):
    base = run["base_sha"]
    if pin:
        if pin["item"] != row.item or pin["head_sha"] != base or pin["dependency"] not in row.depends_on:
            raise ValueError("assigned predecessor changed")
        # A docs-only design approval attaches the reviewed design to the item.
        # Require the same run's handoff to bind both sides of that transition.
        seal = pin["spec_identity"]
        handoff = store.review_handoff(run["run_id"])
        if handoff and handoff["landing_spec_identity"] is not None:
            if (run["stage"] != "design" or row.allowed_languages != ("docs",) or handoff["spec_identity"] != seal
                    or (handoff["dispatch_base_sha"], handoff["head_sha"]) != (base, run["head_sha"])):
                raise ValueError("invalid design approval")
            seal = handoff["landing_spec_identity"]
        if seal != sealed_review_spec_identity(row):
            raise ValueError("successor seal changed")
        return pin["dependency"]
    # Older runs predate the dispatch snapshot. Do not pick one of several possible owners.
    matches = [name for name in row.depends_on if store._conn.execute(
        "SELECT 1 FROM runs WHERE item=? AND head_sha=?", (name, base)).fetchone()]
    if len(matches) > 1:
        raise ValueError("ambiguous predecessor assignment")
    return matches[0] if matches else None


def _verified_predecessor(store, repo, run, *, require_landed=False, batch=None, pin_legacy=False):
    """Verify the assignment and the current winner independently of the old run's status."""
    from .chair import chair_spec_identity

    row, base = store.get_item(run["item"]), run["base_sha"]
    pin = store._conn.execute("SELECT * FROM dispatch_predecessors WHERE run_id=?", (run["run_id"],)).fetchone()
    name = _assigned_dependency(store, row, run, pin)
    if not name:
        return False
    dep = store.get_item(name)
    if not dep or (pin and pin["dependency_identity"] != sealed_review_spec_identity(dep)):
        raise ValueError("predecessor removed or resealed")
    if dep.requires_spec or not pin or dep.head_sha != base or require_landed:
        _check_seal(dep)
    if row.requires_spec:
        _check_seal(row)
    if any((it.spec_changed_at or 0) > run["started_at"] or (it.spec_approved_at or 0) > run["started_at"]
           for it in (row, dep)):
        raise ValueError("seal changed after dispatch")

    review_id = pin["review_id"] if pin else None
    original = store._conn.execute(
        """SELECT r.*, v.id, v.verdict, v.rejection_reason, v.reviewer_pool, v.spec_sha256, v.diff_sha256,
                  v.review_base_sha, v.review_head_sha, v.stage AS review_stage, v.item AS review_item
           FROM runs r JOIN reviews v ON v.id=(SELECT MAX(id) FROM reviews WHERE run_id=r.run_id)
           WHERE r.item=? AND r.head_sha=? AND r.ended_at<=? AND v.created_at<=? AND (? IS NULL OR v.id=?)
           ORDER BY r.ended_at DESC, r.rowid DESC LIMIT 1""",
        (name, base, run["started_at"], run["started_at"], review_id, review_id)).fetchone()
    if not original or not (original["status"] in ("succeeded", "plumbing_ready") or
            original["status"] == "failed" and re.fullmatch(r"gate_rc:[1-9]\d*", original["failure_class"] or "")):
        raise ValueError("missing approved predecessor run")
    digest = _patch_digest(repo, original["base_sha"], base)
    stage = "design_review" if original["stage"] == "design" else "diff_review"
    # Pre-identity approval is only corroboration for a separately verified landing.
    revisions = (original["review_base_sha"], original["review_head_sha"])
    legacy = (not pin or pin["legacy"]) and dep.status == "landed" and revisions == (None, None)
    if (original["review_item"] != name or original["review_stage"] != stage
            or (original["verdict"], original["rejection_reason"]) != ("approve", "none")
            or original["reviewer_pool"] == "mechanical"
            or original["spec_sha256"] != chair_spec_identity(dep) or original["diff_sha256"] != digest
            or not legacy and revisions != (original["base_sha"], base)
            or pin and (pin["base_sha"], pin["diff_sha256"]) != (original["base_sha"], digest)):
        raise ValueError("predecessor approval or seal changed")

    if dep.status == "landed":
        _verify_replacement(store, repo, dep, digest)
        if pin_legacy and not pin:
            _pin_predecessor(store, run["run_id"], row, dep, original, original["base_sha"], base)
    elif require_landed:
        raise ValueError("missing predecessor landing")
    elif dep.status == "ready_to_land":
        _replacement_approval(store, repo, dep, digest)
        if batch is not None and (name not in batch or dep.head_sha != base):
            raise ValueError("replacement needs a verified landing before its successor")
    elif batch is not None or not pin or dep.head_sha not in (None, base):
        raise ValueError("predecessor no longer verifiable")
    # A pinned worker may finish review while its original dependency awaits a rerun.
    return True


def predecessor_refusal(store, repo, run_id, *, batch=None):
    """Recheck before review publication, batch admission and receipt issuance, including legacy runs."""
    run = store.get_run(run_id)
    recovery = store.reconciliation_for_run(run_id)
    try:
        if recovery:
            source = store.get_run(recovery["source_run_id"])
            if (not source or (source["item"], source["base_sha"], source["head_sha"]) !=
                    (run["item"], recovery["base_sha"], recovery["head_sha"])
                    or sealed_review_spec_identity(store.get_item(run["item"])) != recovery["spec_identity"]
                    or run["base_sha"] != recovery["target_sha"]
                    or not _verified_predecessor(store, repo, source, require_landed=True)):
                raise ValueError("reconciliation assignment changed")
        elif not _verified_predecessor(store, repo, run, batch=batch):
            # A legacy approval cannot authorize an unexplained off-master prefix,
            # even when the dependency edge or its old run has since disappeared.
            # Split slices have a separate plan-pinned base and landing chain.
            if (batch is not None and not get_slice(store, run["item"]) and (repo / ".git").exists()
                    and "origin" in _git(repo, "remote").splitlines()):
                if _common(repo, run["base_sha"], "refs/remotes/origin/master") != run["base_sha"]:
                    raise ValueError("missing predecessor assignment")
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return f"assigned predecessor changed: {exc}"
    return None


def verified_review_base(store, repo: Path, worktree: Path, item: str, base: str, head: str,
                         *, run_id: str | None = None, require_replacement=False, pin_legacy=False) -> str:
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
        if not require_replacement and exc.returncode == 1 and "origin" not in _git(repo, "remote").splitlines():
            return base
        raise ValueError("missing origin/master") from exc
    shared = _common(repo, upstream, head)
    if shared == base and not require_replacement:
        return base
    # An approved predecessor may still be off master, even after its squash
    # lands. Its reviewed head stays the exact lower bound of the successor.
    common = _common(repo, base, shared)
    if common == shared:
        if run_id is None:
            matches = store._conn.execute(
                """SELECT run_id FROM runs WHERE item=? AND base_sha=? AND (head_sha IS NULL OR head_sha=?)
                   AND status IN ('running','reviewer_error') LIMIT 2""", (item, base, head)).fetchall()
            if len(matches) != 1:
                raise ValueError("no unique predecessor assignment")
            run_id = matches[0]["run_id"]
        run = store.get_run(run_id)
        if (run and (run["item"], run["base_sha"]) == (item, base)
                and _verified_predecessor(store, repo, run, require_landed=require_replacement,
                                          pin_legacy=pin_legacy)):
            return base
        raise ValueError("no verified assigned predecessor")
    if shared == head or common != base:
        raise ValueError("no distinct candidate above an upstream advancement")
    predecessor = store._conn.execute("SELECT 1 FROM dispatch_predecessors WHERE run_id=?", (run_id,)).fetchone() or any(
        (dep := store.get_item(name)) and (
            (dep.status == "ready_to_land" and dep.head_sha == base) or store._conn.execute(
                "SELECT 1 FROM runs WHERE item=? AND head_sha=?", (name, base)).fetchone())
        for name in store.get_item(item).depends_on
    )
    if require_replacement or predecessor or get_slice(store, item):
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
    _check_seal(row)
    wt = cfg.worktrees_root / run["worktree_slug"]
    effective = verified_review_base(store, cfg.repo_root, wt, row.item, base, head, run_id=run_id)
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
