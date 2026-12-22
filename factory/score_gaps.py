"""Verified gap resolutions and restart-safe prerequisite reconciliation."""
from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import subprocess
import time
from typing import TYPE_CHECKING

from .spec import compute_spec_sha256
from .state import FactoryStore, WorkItemRow

if TYPE_CHECKING:
    from .config import FactoryConfig

_SUPERSEDED_RUN_FLAG = "gap_superseded_run:"
# Steward actions that route a failed run's remaining defect through a score gap.
_GAP_ROUTING_ACTIONS = ("park", "request_gap_spec", "wait_for_prerequisites")
# A completion verdict has its own stage, so it can never serve as a landing approval.
COMPLETION_STAGE = "gap_completion_review"
COMPLETION_NOTE = "[Gap completion review #"


def gap_context(store: FactoryStore, item: str, kind: str, dependencies=()) -> str:
    row = store.get_item(item)
    gap = store.latest_score_gap(item)
    deps = dependencies if kind == "wait" else ([gap["compiler_item"]] if gap else [])
    context = {"spec": row.spec_sha256 if row else None,
               "edges": sorted(row.depends_on) if row else [], "prerequisites": {}}
    for dep in sorted(set(deps)):
        target = store.get_item(dep)
        context["prerequisites"][dep] = None if target is None else {
            "spec": target.spec_sha256, "approved": bool(target.spec_approved_by),
            "cancelled": target.status == "cancelled"}
    return json.dumps(context, sort_keys=True)


def resolution_current(store: FactoryStore, item: str, resolution: dict) -> bool:
    return resolution["context_json"] == gap_context(
        store, item, resolution["kind"], json.loads(resolution["depends_on_json"]))


def resolve_gap(store: FactoryStore, item: str, **kwargs) -> None:
    with store._conn:
        store._conn.execute("BEGIN IMMEDIATE")
        resolve_gap_tx(store, item, **kwargs)


def resolve_gap_tx(store: FactoryStore, item: str, *, gap_id: int,
                spec_sha256: str | None, kind: str, dependencies: tuple[str, ...] = (),
                evidence: str, expected_context: str | None = None,
                expected_prerequisites: dict[str, str | None] | None = None, allow_pending: bool = False, now: float | None = None) -> None:
    """Persist one diagnosis without granting scope or bypassing landing gates."""
    if kind not in {"wait", "false_gap", "needs_spec"} or not evidence.strip():
        raise ValueError("gap resolution requires a valid kind and evidence")
    ts = time.time() if now is None else now
    row = store.get_item(item)
    gap = store.latest_score_gap(item)
    if (row is None or row.status != "parked_score_gap" or not gap
            or gap["id"] != gap_id or row.spec_sha256 != spec_sha256):
        raise ValueError("stale gap diagnosis")
    previous = store.score_gap_resolution(gap_id)
    current_context = gap_context(store, item, previous["kind"] if previous else "needs_spec",
                                  json.loads(previous["depends_on_json"]) if previous else ())
    if expected_context is not None and current_context != expected_context:
        raise ValueError("gap context changed during diagnosis")
    if previous and resolution_current(store, item, previous) and not (allow_pending and previous["kind"] == "needs_spec"):
        raise ValueError("gap already diagnosed; material state is unchanged")
    deps = tuple(dict.fromkeys(dependencies))
    prior_added = set(json.loads(previous["added_edges_json"])) if previous else set()
    base_deps = tuple(dep for dep in row.depends_on if dep not in prior_added)
    if kind == "wait":
        if not deps:
            raise ValueError("a prerequisite resolution needs dependencies")
        all_items = {r.item: r for r in store.list_items()}
        for dep in deps:
            target = all_items.get(dep)
            if target is None or target.status == "cancelled":
                raise ValueError(f"missing or cancelled prerequisite: {dep}")
            if expected_prerequisites is not None and expected_prerequisites.get(dep) != target.spec_sha256:
                raise ValueError("prerequisite changed during diagnosis")
            if not target.spec_sha256 or not target.spec_approved_by:
                raise ValueError(f"prerequisite needs an approved spec: {dep}")
            pending, seen = [dep], set()
            while pending:
                cursor = pending.pop()
                if cursor == item:
                    raise ValueError("cyclic gap prerequisite")
                if cursor in seen:
                    continue
                seen.add(cursor)
                ancestor = all_items.get(cursor)
                if ancestor:
                    pending.extend(ancestor.depends_on)
    merged = tuple(dict.fromkeys((*base_deps, *(deps if kind == "wait" else ()))))
    added = [dep for dep in merged if dep not in base_deps]
    store._conn.execute("UPDATE work_items SET depends_on_json = ?, updated_at = ? WHERE item = ?",
                        (json.dumps(merged), ts, item))
    store._conn.execute(
        "INSERT INTO score_gap_resolutions (gap_id, context_json, added_edges_json, spec_sha256, kind, depends_on_json, evidence, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (gap_id, gap_context(store, item, kind, deps), json.dumps(added), spec_sha256, kind, json.dumps(deps), evidence, ts))
    store._conn.execute(
        "UPDATE work_items SET status = ?, diagnosis_note = ?, park_reason = ?, updated_at = ? WHERE item = ?",
        ("queued" if kind == "false_gap" else "parked_score_gap", evidence,
         None if kind == "false_gap" else row.park_reason, ts, item))
    if kind == "false_gap":
        gap_row = store._conn.execute(
            "SELECT compiler_item FROM score_gaps WHERE id = ?",
            (gap_id,),
        ).fetchone()
        c_item = str(gap_row["compiler_item"] or "").strip() if gap_row else ""
        if c_item:
            store._conn.execute(
                """
                UPDATE work_items
                SET status = 'cancelled', park_reason = 'false_gap_placeholder', updated_at = ?
                WHERE item = ? AND status = 'queued' AND spec_sha256 IS NULL AND spec_approved_by IS NULL
                """,
                (ts, c_item),
            )
    if kind == "needs_spec":
        store._add_inbox_event_tx(category="factory_plumbing", item=item,
            summary=f"Preparing reviewed compiler prerequisite scope for {item}", detail=evidence,
            push_notify=False, now=ts)


def _landed_wait(store: FactoryStore, row: WorkItemRow) -> tuple[dict, dict, list[str]] | None:
    """Return (gap, resolution, waited items) once a current recorded wait has fully landed."""
    gap = store.latest_score_gap(row.item)
    resolution = store.score_gap_resolution(gap["id"]) if gap else None
    if not resolution or resolution["kind"] != "wait" or not resolution_current(store, row.item, resolution):
        return None
    deps = json.loads(resolution["depends_on_json"])
    if not deps or not set(deps).issubset(row.depends_on):
        return None
    prerequisites = [store.get_item(dep) for dep in row.depends_on]
    if not all(p and p.status == "landed" and p.spec_approved_by for p in prerequisites):
        return None
    return gap, resolution, deps


def _landing_receipt(store: FactoryStore, item: str, sha: str | None, *, after: float = 0.0):
    """The newest successful landing recorded for `item` at exactly `sha`."""
    return store._conn.execute(
        "SELECT id, created_at FROM landings WHERE gate_exit_code=0 AND landed_sha=? AND created_at>=? "
        "AND EXISTS (SELECT 1 FROM json_each(landings.items_json) WHERE value=?) ORDER BY id DESC LIMIT 1",
        (sha, after, item)).fetchone()


def prerequisite_supersession(store: FactoryStore, run: dict) -> str | None:
    """Current evidence that a verified, landed prerequisite resolved this exact failed run, or None.

    The score gap must have been routed from this run (no other attempt in between), and a prerequisite it
    waits on must have a successful landing receipt recorded after the run ended.
    """
    item, run_id, ended = run.get("item"), run.get("run_id"), run.get("ended_at")
    row = store.get_item(item)
    if row is None or run.get("status") != "failed" or ended is None:
        return None
    waited = _landed_wait(store, row)
    if waited is None:
        return None
    gap, resolution, deps = waited
    query = store._conn.execute
    if gap["created_at"] < ended or query(
            "SELECT 1 FROM runs WHERE item=? AND run_id<>? AND started_at>=? AND started_at<=?",
            (item, run_id, run.get("started_at") or 0.0, gap["created_at"])).fetchone():
        return None
    if not query(
            "SELECT 1 FROM steward_actions WHERE item=? AND run_id=? AND action IN (?,?,?) AND created_at>=?",
            (item, run_id, *_GAP_ROUTING_ACTIONS, gap["created_at"])).fetchone():
        return None
    for dep in deps:
        sha = query("SELECT head_sha FROM work_items WHERE item=?", (dep,)).fetchone()["head_sha"]
        landing = _landing_receipt(store, dep, sha, after=ended)
        if landing:
            return (f"superseded_by_landed_prerequisite: run {run_id}, score gap #{gap['id']}, "
                    f"resolution #{resolution['id']}, prerequisite {dep}@{sha}, landing #{landing['id']}")
    return None


def run_superseded(store: FactoryStore, run: dict) -> str | None:
    """A recorded supersession is permanent for its run; otherwise require current evidence."""
    return store.get_flag(_SUPERSEDED_RUN_FLAG + str(run.get("run_id"))) or prerequisite_supersession(store, run)


def record_supersession(store: FactoryStore, run_id: str, evidence: str, *, now: float | None = None) -> None:
    store.set_flag(_SUPERSEDED_RUN_FLAG + run_id, evidence, now=now)


def latest_failed_run(store: FactoryStore, item: str) -> dict | None:
    """The item's newest failed attempt that was not a quota or infrastructure interruption."""
    row = store._conn.execute(
        "SELECT * FROM runs WHERE item=? AND status='failed' AND ended_at IS NOT NULL "
        "AND COALESCE(failure_class,'') NOT IN ('worker_quota_429','worker_infra') "
        "ORDER BY started_at DESC, rowid DESC LIMIT 1", (item,)).fetchone()
    return dict(row) if row else None


def superseded_run_awaiting_worker(store: FactoryStore, item: str) -> dict | None:
    """The superseded failed run whose leftover edits no later worker has taken to an outcome yet."""
    run = latest_failed_run(store, item)
    if not run or not run_superseded(store, run):
        return None
    concluded = store._conn.execute(
        "SELECT 1 FROM runs WHERE item=? AND started_at>? "
        "AND status NOT IN ('stopped','quota_exhausted','auth_failed') "
        "AND COALESCE(failure_class,'') NOT IN ('worker_quota_429','worker_infra')",
        (item, run["started_at"])).fetchone()
    return None if concluded else run


@dataclass(frozen=True)
class LandedPrerequisite:
    item: str
    spec_sha256: str
    head_sha: str
    landing_id: int | None  # None when only another waited-on prerequisite has its own landing receipt

    def __str__(self) -> str:
        landing = f"landing #{self.landing_id}" if self.landing_id else "no landing receipt of its own"
        return f"{self.item}@{self.head_sha} ({landing})"


@dataclass(frozen=True)
class GapCompletion:
    """Pinned facts: this parent's no-change run began at a commit that already held its landed gap repair."""

    item: str
    spec_sha256: str
    run_id: str
    head_sha: str
    gap_id: int
    resolution_id: int
    prerequisites: tuple[LandedPrerequisite, ...]


def _git(repo: Path, *args: str) -> str | None:
    try:
        result = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout.strip() if result.returncode == 0 else None


def _latest_run(store: FactoryStore, item: str) -> dict | None:
    row = store._conn.execute(
        "SELECT * FROM runs WHERE item=? ORDER BY started_at DESC, rowid DESC LIMIT 1", (item,)).fetchone()
    return dict(row) if row else None


def _completion_blocked(store: FactoryStore, row: WorkItemRow, run_id: str) -> bool:
    """Any hold, stop, owner question, other attempt or separate completion path that owns this parent."""
    from .retrospective_split import get_slice
    from .reviewed_handoffs import admission_allowed

    query = store._conn.execute
    chair = next((r for r in store.list_chair_rulings(item=row.item)
                  if r["stage"] == "diff_review" and r["spec_sha256"] == row.spec_sha256), None)
    return bool(
        row.hold_landing
        or get_slice(store, row.item)  # split slices and flat-plan patches
        or not admission_allowed(store, row.item, landing=True)  # split parents and undecided handoffs
        or store.recovery_stop(row.item)
        or (chair and chair["final_verdict"] == "hold")
        or query("SELECT 1 FROM inbox_events WHERE item=? AND category='needs_you' AND resolved=0",
                 (row.item,)).fetchone()
        or query("SELECT 1 FROM runs WHERE item=? AND run_id<>? AND status IN ('running','reviewing')",
                 (row.item, run_id)).fetchone()
        or query("SELECT 1 FROM worktree_locks WHERE item=? AND run_id<>?", (row.item, run_id)).fetchone()
    )


def _worker_exited_cleanly(config: FactoryConfig, run: dict) -> bool:
    """The recorded worker exit was 0 and its checkout still holds exactly the run's commit."""
    try:
        exit_record = json.loads((config.effective_runs_dir / run["run_id"] / "exit.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    worktree = config.worktrees_root / run["worktree_slug"]
    return (isinstance(exit_record, dict) and exit_record.get("exit_code") == 0
            and _git(worktree, "rev-parse", "HEAD^{commit}") == run["head_sha"]
            and _git(worktree, "status", "--porcelain", "--untracked-files=all") == "")


def gap_completion_evidence(store: FactoryStore, config: FactoryConfig, run_id: str) -> GapCompletion | None:
    """Read-only proof that a landed gap prerequisite may already satisfy this run's parent, or None.

    It makes the parent eligible for one independent completion review. It never shows that the spec is met.
    """
    run = store.get_run(run_id)
    row = store.get_item(run["item"]) if run else None
    if (row is None or row.status not in {"running", "reviewing", "paused_diagnosis"}
            or (_latest_run(store, row.item) or {}).get("run_id") != run_id
            or (run["stage"], row.pipeline_stage) != ("build", "build")
            or not run["head_sha"] or run["base_sha"] != run["head_sha"]
            or not row.spec_text or not row.spec_approved_by or compute_spec_sha256(row.spec_text) != row.spec_sha256
            or (row.spec_changed_at or 0.0) > run["started_at"]
            or _completion_blocked(store, row, run_id)):
        return None
    waited = _landed_wait(store, row)
    if waited is None or waited[1]["created_at"] > run["started_at"]:
        return None
    gap, resolution, deps = waited
    head, prerequisites = run["head_sha"], []
    for dep in sorted(set(deps)):
        target = store.get_item(dep)
        landing = _landing_receipt(store, dep, target.head_sha)
        if (not target.head_sha or (landing and landing["created_at"] >= run["started_at"])
                or _git(config.repo_root, "merge-base", "--is-ancestor", target.head_sha, head) is None):
            return None
        prerequisites.append(LandedPrerequisite(dep, target.spec_sha256, target.head_sha,
                                                landing["id"] if landing else None))
    if (not any(p.landing_id for p in prerequisites)
            or _git(config.repo_root, "merge-base", "--is-ancestor", head, "refs/remotes/origin/master") is None
            or not _worker_exited_cleanly(config, run)):
        return None
    return GapCompletion(row.item, row.spec_sha256, run_id, head, gap["id"], resolution["id"], tuple(prerequisites))


def recorded_completion_review(store: FactoryStore, completion: GapCompletion) -> dict | None:
    """The verdict already given for this exact item, spec and commit. There is only ever one."""
    row = store._conn.execute(
        "SELECT * FROM reviews WHERE item=? AND stage=? AND spec_sha256=? AND review_head_sha=? ORDER BY id DESC LIMIT 1",
        (completion.item, COMPLETION_STAGE, completion.spec_sha256, completion.head_sha)).fetchone()
    return dict(row) if row else None


def paused_gap_completion(store: FactoryStore, config: FactoryConfig, item: str) -> GapCompletion | None:
    """Evidence for an unreviewed parent that only the empty-diff gate, or the Steward's report of it, paused."""
    row, run = store.get_item(item), _latest_run(store, item)
    if (row is None or run is None or row.status != "paused_diagnosis"
            or (run["status"], run["failure_class"]) != ("failed", "review_reject:stub_or_mock")):
        return None
    reviews = store._conn.execute("SELECT * FROM reviews WHERE run_id=?", (run["run_id"],)).fetchall()
    if not reviews or any((r["reviewer_pool"], r["reviewer_model"], r["verdict"])
                          != ("mechanical", "sealed-diff-gate", "reject") for r in reviews):
        return None
    if row.park_reason or row.diagnosis_note:
        flagged = store._conn.execute(
            "SELECT 1 FROM steward_actions WHERE item=? AND run_id=? AND action='flag_factory_bug' "
            "AND '[Factory Plumbing] ' || diagnosis = ?", (item, run["run_id"], row.park_reason)).fetchone()
        if not flagged or not (row.diagnosis_note or "").startswith("[Steward] "):
            return None
    completion = gap_completion_evidence(store, config, run["run_id"])
    return completion if completion and not recorded_completion_review(store, completion) else None


def _close_superseded_pause_alerts(store: FactoryStore, now: float) -> None:
    """Close the alert a retrospective raised over a run whose recorded supersession has since answered it.

    Only the alert changes. `restore_gap_superseded_pauses` owns a pause that is still in force, and needs its
    alert open to undo it.
    """
    from .retrospective import open_pause_alert, pause_in_force

    for retro in store._conn.execute(
        "SELECT t.*, f.value AS evidence FROM retrospectives t JOIN runs r ON r.run_id=t.run_id AND r.item=t.item "
        "JOIN factory_flags f ON f.key=?||t.run_id AND f.value<>'' WHERE t.status='concluded' AND t.item IN "
        "(SELECT item FROM inbox_events WHERE category='needs_you' AND resolved=0) ORDER BY t.created_at DESC",
        (_SUPERSEDED_RUN_FLAG,)).fetchall():
        row = store.get_item(retro["item"])
        if row is None or pause_in_force(row, retro) or store.recovery_stop(row.item) is not None:
            continue
        alert = open_pause_alert(store, retro)
        if alert is not None:
            store.resolve_inbox_event(alert, retro["evidence"], now=now)


def reconcile_gap_prerequisites(store: FactoryStore, *, now: float | None = None) -> list[str]:
    """Only recorded, unchanged resolutions whose prerequisites landed can wake.

    Every call also closes the pause alerts that a supersession recorded now or earlier has answered.
    """
    ts = time.time() if now is None else now
    resumed = []
    with store.review_application():
        for row in store.list_items(status="parked_score_gap"):
            if _landed_wait(store, row) is None:
                continue
            store._conn.execute(
                "UPDATE work_items SET status = 'queued', park_reason = NULL, updated_at = ? WHERE item = ?",
                (ts, row.item))
            failed = latest_failed_run(store, row.item)
            evidence = failed and prerequisite_supersession(store, failed)
            if evidence:
                record_supersession(store, failed["run_id"], evidence, now=ts)
            resumed.append(row.item)
        _close_superseded_pause_alerts(store, ts)
    return resumed
