"""Enforced post-failure retrospectives, Facilitator role, and automatic guidance synthesis.

Grounded in Etsy's Debriefing Facilitation Guide (local rationality, timeline before solutions)
and Google SRE Postmortem Culture (multi-causal 5 Whys, concrete prevention actions, synthesis).
"""

from __future__ import annotations

import html
import json
from pathlib import Path
import re
import subprocess
import time
from typing import Any

from .config import FactoryConfig
from .development_plans import obj as extract_json_obj
from .prompts import render_prompt
from .retrospective_split import execute_split_item
from .reviewer import LARGE_REVIEW_FLAG_CHARS, LARGE_REVIEW_FLAG_FILES
from .score_gaps import prerequisite_supersession, record_supersession, run_superseded
from .state import FactoryStore, WorkItemRow

SCHEMA = """
CREATE TABLE IF NOT EXISTS retrospectives (
    retro_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL UNIQUE,
    item TEXT NOT NULL,
    round_number INTEGER NOT NULL,
    failure_class TEXT NOT NULL,
    root_cause_class TEXT NOT NULL,
    pattern_key TEXT NOT NULL,
    timeline_json TEXT NOT NULL,
    local_rationality TEXT NOT NULL,
    whys_json TEXT NOT NULL,
    recurrence_count INTEGER NOT NULL DEFAULT 0,
    prior_retro_ids_json TEXT NOT NULL DEFAULT '[]',
    disposition TEXT NOT NULL,
    disposition_note TEXT NOT NULL DEFAULT '',
    actions_json TEXT NOT NULL,
    synthesized_guidance_json TEXT NOT NULL DEFAULT '[]',
    facilitator_pool TEXT,
    facilitator_model TEXT,
    status TEXT NOT NULL DEFAULT 'concluded',
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS retrospectives_item_idx ON retrospectives(item, created_at);
CREATE INDEX IF NOT EXISTS retrospectives_pattern_idx ON retrospectives(pattern_key, created_at);

CREATE TABLE IF NOT EXISTS factory_guidance (
    pattern_key TEXT PRIMARY KEY,
    target_role TEXT NOT NULL,
    rule_text TEXT NOT NULL,
    evidence_retro_ids_json TEXT NOT NULL DEFAULT '[]',
    hit_count INTEGER NOT NULL DEFAULT 1,
    active INTEGER NOT NULL DEFAULT 1,
    scope_tags TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS factory_guidance_role_idx ON factory_guidance(target_role, active, updated_at);
"""

_DOMAIN_SCOPE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("html", re.compile(r"\b(?:html5?|libxml2|dom|xpath|iframe|teamnotes|preview_web_journey|markup)\b", re.I)),
    ("sqlite", re.compile(r"\b(?:sqlite3?|rusqlite|b[- ]?tree|wal|pragmas?)\b", re.I)),
    ("jsonfiles", re.compile(r"\b(?:jsonfiles?|filesystem/store)\b", re.I)),
    ("cloudflare", re.compile(r"\b(?:cloudflare|pages|wrangler)\b", re.I)),
    ("systemd", re.compile(r"\b(?:systemd|unit\s+file|service\s+unit)\b", re.I)),
    ("syn", re.compile(r"\b(?:syn|rust[-_ ]?syn[-_ ]?stub|ast\s+analyzer)\b", re.I)),
)


def _ensure_guidance_scope_column(store: FactoryStore) -> None:
    cols = {r[1] for r in store._conn.execute("PRAGMA table_info(factory_guidance)").fetchall()}
    if cols and "scope_tags" not in cols:
        with store._conn:
            store._conn.execute("ALTER TABLE factory_guidance ADD COLUMN scope_tags TEXT NOT NULL DEFAULT ''")


def _extract_domain_tags(text: str) -> set[str]:
    if not text:
        return set()
    return {tag for tag, pat in _DOMAIN_SCOPE_PATTERNS if pat.search(text)}

VALID_ROOT_CAUSE_CLASSES = frozenset({
    "item_code",
    "spec_too_large",
    "factory_bug",
    "harness_or_tooling",
    "spec_conflict",
})
VALID_DISPOSITIONS = frozenset({
    "item_fix",
    "split_item",
    "factory_or_harness_fix",
    "spec_conflict",
})
VALID_ACTION_CATEGORIES = frozenset({"mitigation", "prevention", "detection"})
VALID_GUIDANCE_ROLES = frozenset({"worker", "reviewer", "spec_author", "factory"})
TRANSIENT_FAILURE_CLASSES = frozenset({"worker_quota_429", "worker_infra", "score_gap"})
TRANSIENT_EXIT_CODES = frozenset({-15, 137, 143, 42})
MISCLASSIFIED_QUOTA_429_PATTERN = "provider_quota_429_misclassified_as_worker_exit"

_PATTERN_KEY_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{2,63}$")
_FORBIDDEN_GUIDANCE_RE = re.compile(
    r"\b(skip|disable|bypass|ignore|drop|loosen|weaken)\s+(the\s+)?(push[-_ ]?gate|tests?|code\s+review|security|gate|verification|spec)\b",
    re.IGNORECASE,
)
_SHALLOW_EXCUSE_RE = re.compile(
    r"^\s*(worker\s+should\s+(do\s+better|be\s+more\s+careful)|try\s+again|retry\s+with\s+a\s+stronger\s+model)\s*\.?\s*$",
    re.IGNORECASE,
)


def retrospective_note(
    retro_id: str, root_cause_class: str, pattern_key: str, disposition: str, disposition_note: str,
) -> str:
    return f"[Retrospective {retro_id} · {root_cause_class}/{pattern_key} -> {disposition}] {disposition_note}"


def pause_detail(root_cause_class: str, disposition_note: str, whys: list[str]) -> str:
    return "\n".join([
        f"Root cause ({root_cause_class}): {disposition_note}",
        "5 Whys:",
        *[f"{i}. {w}" for i, w in enumerate(whys, 1)],
    ])


def is_pause_summary(summary: str, disposition: str, pattern_key: str) -> bool:
    """Match the owner alerts published by the three retrospective pause paths."""
    return (
        summary == f"Retrospective stopped retries ({disposition}): {pattern_key}"
        or summary.startswith(f"Retrospective auto-split refused ({pattern_key}): ")
        or (summary.startswith("Factory self-repair did not land (") and summary.endswith(f"): {pattern_key}"))
    )


def open_pause_alert(store: FactoryStore, retro: Any) -> int | None:
    """The one open owner alert raised by this retrospective's own pause, or None when absent or ambiguous.

    An alert raised since the item's next retrospective belongs to that later failure, even for the same pattern.
    """
    matches = [event for event in store._conn.execute(
        "SELECT id, summary, created_at FROM inbox_events WHERE item=? AND category='needs_you' AND resolved=0 "
        "AND created_at>=?", (retro["item"], retro["created_at"])).fetchall()
        if is_pause_summary(event["summary"], retro["disposition"], retro["pattern_key"])]
    if len(matches) != 1 or store._conn.execute(
            "SELECT 1 FROM retrospectives WHERE item=? AND retro_id<>? AND created_at>? AND created_at<=?",
            (retro["item"], retro["retro_id"], retro["created_at"], matches[0]["created_at"])).fetchone():
        return None
    return matches[0]["id"]


def pause_in_force(row: WorkItemRow, retro: Any) -> bool:
    """The item still has the pause this retrospective wrote: same status, note not rewritten by another role."""
    note = retrospective_note(retro["retro_id"], retro["root_cause_class"], retro["pattern_key"],
                              retro["disposition"], retro["disposition_note"])
    return row.status == "paused_diagnosis" and (row.diagnosis_note or "").startswith(note[:4000])


def needs_retrospective(store: FactoryStore, item_id: str, *, repo: Path | None = None) -> dict[str, Any] | None:
    """Return the latest real failed run for `item_id` lacking a recovery disposition, or None.

    A concluded retrospective is one. So is a landed prerequisite that resolved that exact run. With `repo`,
    so is an approved patch revision covering it.
    """
    row = store._conn.execute(
        "SELECT * FROM runs WHERE item=? AND status='failed' AND ended_at IS NOT NULL "
        "ORDER BY started_at DESC LIMIT 1",
        (item_id,),
    ).fetchone()
    if row is None:
        return None
    run = dict(row)
    fcls = str(run.get("failure_class") or "").strip()
    if fcls in TRANSIENT_FAILURE_CLASSES:
        return None
    if run.get("exit_code") in TRANSIENT_EXIT_CODES:
        return None
    # If a later run already succeeded, no retrospective is blocking.
    newer_ok = store._conn.execute(
        "SELECT 1 FROM runs WHERE item=? AND status='succeeded' AND started_at > ? LIMIT 1",
        (item_id, float(run.get("started_at") or 0.0)),
    ).fetchone()
    if newer_ok is not None:
        return None
    done = store._conn.execute(
        "SELECT 1 FROM retrospectives WHERE run_id=? AND status='concluded' LIMIT 1",
        (run["run_id"],),
    ).fetchone()
    if done is not None:
        return None
    if run_superseded(store, run):
        return None
    if repo is not None:
        from .patch_recovery import covering_revision

        if covering_revision(store, repo, run):
            return None
    return run


def restore_gap_superseded_pauses(store: FactoryStore, *, now: float | None = None) -> list[str]:
    """Requeue items that a retrospective paused over a failure their landed prerequisite had resolved.

    Only the pause and owner alert written by that run's own retrospective are undone. Spec, dependencies,
    round and failure counts, recovery stops and any other hold stay as they are.
    """
    ts = time.time() if now is None else float(now)
    restored = []
    for (item,) in store._conn.execute(
        "SELECT item FROM work_items WHERE status='paused_diagnosis' "
        "AND item IN (SELECT app_item FROM score_gaps) ORDER BY item"
    ).fetchall():
        with store.review_application():
            if _restore_gap_superseded_pause(store, item, ts):
                restored.append(item)
    return restored


def _restore_gap_superseded_pause(store: FactoryStore, item: str, now: float) -> bool:
    row = store.get_item(item)
    if (row.status != "paused_diagnosis" or row.park_reason or store.recovery_stop(item) is not None
            or not (row.on_milestone or row.round_count < row.max_rounds)):
        return False
    query = store._conn.execute
    if query("SELECT 1 FROM worktree_locks WHERE item=?", (item,)).fetchone():
        return False
    run = query("SELECT * FROM runs WHERE item=? ORDER BY started_at DESC, rowid DESC LIMIT 1", (item,)).fetchone()
    if run is None:
        return False
    evidence = prerequisite_supersession(store, dict(run))
    retro = query("SELECT * FROM retrospectives WHERE run_id=? AND status='concluded'", (run["run_id"],)).fetchone()
    if not evidence or not retro:
        return False
    alert = open_pause_alert(store, retro)
    # An answered alert, a second alert or a rewritten note means someone else now holds the item.
    if not pause_in_force(row, retro) or alert is None or query(
            "SELECT 1 FROM inbox_events WHERE item=? AND category='needs_you' AND resolved=0 AND created_at>=? "
            "AND id<>?", (item, retro["created_at"], alert)).fetchone():
        return False
    if not store.update_item_state(item, status="queued", now=now, diagnosis_note=(
            f"Restored after {retro['retro_id']} paused an already resolved failure "
            f"(inbox #{alert}). {evidence}")):
        return False
    record_supersession(store, run["run_id"], evidence, now=now)
    store.resolve_inbox_event(alert, evidence, now=now)
    return True


_CANDIDATE_429_RUNS_WHERE = """
    FROM runs r
    LEFT JOIN retrospectives t ON t.run_id = r.run_id
    WHERE r.status = 'failed'
      AND r.ended_at IS NOT NULL
      AND r.failure_class LIKE 'worker_exit:%'
      AND (
          t.retro_id IS NULL
          OR (t.status = 'concluded' AND t.disposition = 'factory_or_harness_fix' AND t.pattern_key = ?)
      )
"""


def _ahead_worktree_head_sha(wt_path: Path, base_sha: str | None) -> str | None:
    """Return `wt_path`'s `HEAD` SHA when it exists and is strictly ahead of `base_sha`, else `None`."""
    base = (base_sha or "").strip()
    if not base or not (wt_path / ".git").exists():
        return None
    head_proc = subprocess.run(
        ["git", "-C", str(wt_path), "rev-parse", "--verify", "--quiet", "HEAD^{commit}"],
        capture_output=True, text=True, check=False,
    )
    wt_head = head_proc.stdout.strip() if head_proc.returncode == 0 else ""
    if not wt_head or wt_head == base:
        return None
    anc = subprocess.run(
        ["git", "-C", str(wt_path), "merge-base", "--is-ancestor", base, wt_head],
        capture_output=True, check=False,
    )
    return wt_head if anc.returncode == 0 else None


def _read_run_429_probe(cr: Any, config: FactoryConfig | None) -> str:
    from .worker import build_worker_429_probe

    rid = str(cr["run_id"])
    run_dir = (
        (config.effective_runs_dir / rid)
        if config is not None
        else (Path(str(cr["log_path"])).parent if cr["log_path"] else None)
    )
    res_txt = ""
    if run_dir is not None and (run_dir / "worker_result.txt").is_file():
        try:
            res_txt = (run_dir / "worker_result.txt").read_text(encoding="utf-8", errors="replace")
        except OSError:
            res_txt = ""
    log_txt = ""
    for lp in (
        *( [Path(str(cr["log_path"]))] if cr["log_path"] else [] ),
        *( [run_dir / "worker.log"] if run_dir is not None else [] ),
    ):
        if lp.is_file():
            try:
                log_txt = lp.read_text(encoding="utf-8", errors="replace")
                break
            except OSError:
                continue
    return build_worker_429_probe(res_txt, log_txt)


def _reconcile_item_quota_429_tx(
    store: FactoryStore,
    config: FactoryConfig | None,
    router: Any,
    item_id: str,
    item_sql: str,
    cooldown_by_run: dict[str, float],
    ts: float,
) -> list[str]:
    from .chair import chair_spec_identity
    from .reviewed_handoffs import admission_allowed
    from .worker import _run_pool_and_model

    matched = [
        dict(r)
        for r in store._conn.execute(item_sql, (MISCLASSIFIED_QUOTA_429_PATTERN, item_id)).fetchall()
        if str(r["run_id"]) in cooldown_by_run
    ]
    if not matched:
        return []
    matched_ids = {str(m["run_id"]) for m in matched}
    orig_sig = {str(m["run_id"]): str(m.get("failure_class") or "") for m in matched}
    reconciled: list[str] = []

    # 1. Flip matched runs to quota_exhausted/worker_quota_429 FIRST and record ahead worktree HEAD.
    for m in matched:
        rid = str(m["run_id"])
        ahead_sha: str | None = m.get("head_sha") or None
        slug = str(m.get("worktree_slug") or "")
        if ahead_sha is None and config is not None and slug:
            m_pos = (float(m["started_at"]), int(m["_rowid"]))
            slug_busy = store._conn.execute(
                "SELECT 1 FROM worktree_locks WHERE worktree_slug=?", (slug,),
            ).fetchone() is not None or any(
                (float(sr["started_at"]), int(sr["_rowid"])) > m_pos
                and str(sr["run_id"]) not in matched_ids
                and str(sr["status"] or "") not in {"quota_exhausted", "auth_failed"}
                for sr in store._conn.execute(
                    "SELECT run_id, status, started_at, rowid AS _rowid FROM runs WHERE worktree_slug=?", (slug,),
                ).fetchall()
            )
            if not slug_busy:
                ahead_sha = _ahead_worktree_head_sha(config.worktrees_root / slug, str(m.get("base_sha") or ""))
        updated = store._conn.execute(
            "UPDATE runs SET status='quota_exhausted', failure_class='worker_quota_429', "
            "head_sha=COALESCE(head_sha, ?) WHERE run_id=? AND status='failed'",
            (ahead_sha, rid),
        )
        if not updated.rowcount:
            matched_ids.discard(rid)
            continue
        reconciled.append(rid)
        rem_cd = (float(m["ended_at"] or ts) + cooldown_by_run[rid]) - ts
        if rem_cd > 0:
            pool_id, model_id = _run_pool_and_model(m)
            if pool_id and model_id:
                store.record_model_cooldown(pool_id, model_id, rem_cd, now=ts)
                if router is not None:
                    router.mark_model_cooled_down(pool_id, model_id)

    if not matched_ids:
        return reconciled
    row = store.get_item(item_id)
    if row is None or row.status in {"landed", "cancelled"}:
        return reconciled

    stage_runs = [
        dict(r)
        for r in store._conn.execute(
            "SELECT rowid AS _rowid, * FROM runs WHERE item=? AND stage=? ORDER BY started_at ASC, rowid ASC",
            (item_id, row.pipeline_stage),
        ).fetchall()
    ]
    matched_stage = [r for r in stage_runs if str(r["run_id"]) in matched_ids]
    non_uncharged = [r for r in stage_runs if str(r.get("status") or "") not in {"quota_exhausted", "auth_failed"}]
    pos = lambda r: (float(r["started_at"]), int(r["_rowid"]))

    # 2. Recompute round_count without decrementing past later real runs or shared race rounds.
    new_round = row.round_count
    if matched_stage:
        by_round: dict[int, list[dict[str, Any]]] = {}
        for mr in matched_stage:
            by_round.setdefault(int(mr.get("round_number") or 0), []).append(mr)
        for rnd, grp in sorted(by_round.items(), reverse=True):
            if rnd <= 0:
                continue
            m_first, m_last = grp[0], grp[-1]
            has_later_real = any(pos(r) > pos(m_last) for r in non_uncharged)
            has_shared_race = any(
                int(r.get("round_number") or 0) == rnd
                and (
                    str(r.get("status") or "") not in {"stopped", "score_gap"}
                    or str(r.get("worktree_slug") or "") != str(m_first.get("worktree_slug") or "")
                    or r.get("ended_at") is None
                    or float(r["ended_at"]) > float(m_first["started_at"])
                )
                for r in non_uncharged
            )
            if not has_later_real and not has_shared_race and new_round >= rnd:
                new_round = max(0, new_round - 1)
        charged_floor = max(
            (int(r.get("round_number") or 0) for r in non_uncharged if str(r.get("status") or "") not in {"stopped", "score_gap"}),
            default=0,
        )
        new_round = max(charged_floor, new_round)

    # 3. Recompute consecutive_failures >= trailing later failed runs in (item, stage).
    new_cf, new_sig = row.consecutive_failures, row.last_failure_sig
    if matched_stage:
        last_reset = max((pos(r) for r in stage_runs if str(r.get("status") or "") in {"succeeded", "plumbing_ready"}), default=(-1.0, -1))
        matched_since = [r for r in matched_stage if pos(r) > last_reset]
        if matched_since:
            first_m = min(pos(r) for r in matched_since)
            later_failed = [r for r in stage_runs if str(r.get("status") or "") == "failed" and pos(r) > max(last_reset, first_m)]
            rem_failed = [r for r in stage_runs if str(r.get("status") or "") == "failed" and pos(r) > last_reset]
            streak = 0
            for r in reversed(stage_runs):
                st = str(r.get("status") or "")
                if st in {"quota_exhausted", "auth_failed", "stopped", "score_gap", "running", "reviewing"}:
                    continue
                if st != "failed":
                    break
                streak += 1
            new_cf = min(row.consecutive_failures, max(len(later_failed), streak, row.consecutive_failures - len(matched_since)))
            if new_cf == 0 and str(new_sig or "").startswith("worker_exit:"):
                new_sig = None
            elif new_cf > 0 and rem_failed and str(new_sig or "") in {orig_sig.get(str(m["run_id"]), "") for m in matched_since}:
                new_sig = str(rem_failed[-1].get("failure_class") or "") or None

    # 4. Resolve pause/failed-self-repair alerts solely from this pattern when no other hold applies.
    matched_retros = [
        dict(rt)
        for rt in store._conn.execute(
            "SELECT * FROM retrospectives WHERE item=? AND status='concluded' "
            "AND disposition='factory_or_harness_fix' AND pattern_key=? ORDER BY created_at ASC",
            (item_id, MISCLASSIFIED_QUOTA_429_PATTERN),
        ).fetchall()
        if str(rt["run_id"]) in matched_ids
    ]
    unreconciled_same = store._conn.execute(
        "SELECT 1 FROM retrospectives t JOIN runs r ON r.run_id=t.run_id WHERE t.item=? AND t.pattern_key=? AND r.status='failed' LIMIT 1",
        (item_id, MISCLASSIFIED_QUOTA_429_PATTERN),
    ).fetchone()
    open_needs_you = store._conn.execute(
        "SELECT id, summary FROM inbox_events WHERE item=? AND category='needs_you' AND resolved=0 ORDER BY id ASC",
        (item_id,),
    ).fetchall()
    pattern_alert_ids: list[int] = []
    if matched_retros and unreconciled_same is None:
        latest_rt_at = max(float(rt["created_at"]) for rt in matched_retros)
        later_other_rt = store._conn.execute(
            "SELECT 1 FROM retrospectives WHERE item=? AND (pattern_key<>? OR disposition<>'factory_or_harness_fix') AND created_at>? LIMIT 1",
            (item_id, MISCLASSIFIED_QUOTA_429_PATTERN, latest_rt_at),
        ).fetchone()
        if later_other_rt is None:
            for ev in open_needs_you:
                s = str(ev["summary"] or "")
                if is_pause_summary(s, "factory_or_harness_fix", MISCLASSIFIED_QUOTA_429_PATTERN) or (
                    s.startswith("Duty Officer ") and MISCLASSIFIED_QUOTA_429_PATTERN in s
                ):
                    pattern_alert_ids.append(int(ev["id"]))

    other_alerts = [int(ev["id"]) for ev in open_needs_you if int(ev["id"]) not in set(pattern_alert_ids)]
    rev_stage = "design_review" if row.pipeline_stage == "design" else "diff_review"
    chair_row = store._conn.execute(
        "SELECT final_verdict FROM chair_rulings WHERE item=? AND stage=? AND spec_sha256=? ORDER BY id DESC LIMIT 1",
        (item_id, rev_stage, chair_spec_identity(row)),
    ).fetchone()
    active_run_or_lock = bool(
        store._conn.execute("SELECT 1 FROM worktree_locks WHERE item=?", (item_id,)).fetchone()
        or store._conn.execute("SELECT 1 FROM runs WHERE item=? AND (status IN ('running','reviewing') OR ended_at IS NULL)", (item_id,)).fetchone()
    )
    diag_threshold = config.diagnosis_pause_failures if config is not None else 2
    other_hold = bool(
        row.park_reason
        or store.recovery_stop(item_id) is not None
        or (chair_row and chair_row[0] == "hold")
        or not admission_allowed(store, item_id, landing=False)
        or other_alerts
    )
    no_later_real = bool(matched_stage and not any(pos(r) > pos(matched_stage[-1]) for r in non_uncharged))
    retro_paused = any(pause_in_force(row, rt) for rt in matched_retros)
    pre_retro_paused = not matched_retros and new_cf < diag_threshold and not (row.diagnosis_note or "").strip() and not open_needs_you

    last_rid = str((matched_stage[-1] if matched_stage else matched[-1])["run_id"])
    if (
        row.status == "paused_diagnosis"
        and not other_hold
        and not active_run_or_lock
        and no_later_real
        and (row.on_milestone or new_round < row.max_rounds)
        and (retro_paused or pre_retro_paused)
    ):
        note = f"Reconciled misclassified HTTP 429 worker exit ({last_rid}) as quota_exhausted."
        if store.update_item_state(
            item_id, status="queued", round_count=new_round,
            consecutive_failures=new_cf, last_failure_sig=new_sig, diagnosis_note=note, now=ts,
        ):
            for aid in pattern_alert_ids:
                store.resolve_inbox_event(aid, f"reconciled_worker_quota_429:{last_rid}", now=ts)
    else:
        if (new_round, new_cf, new_sig) != (row.round_count, row.consecutive_failures, row.last_failure_sig):
            store._conn.execute(
                "UPDATE work_items SET round_count=?, consecutive_failures=?, last_failure_sig=?, updated_at=? WHERE item=?",
                (new_round, new_cf, new_sig, ts, item_id),
            )
        if pattern_alert_ids and not other_hold and row.status in {"queued", "running", "reviewing", "ready_to_land"}:
            for aid in pattern_alert_ids:
                store.resolve_inbox_event(aid, f"reconciled_worker_quota_429:{last_rid}", now=ts)
    return reconciled


def reconcile_worker_quota_429_runs(
    store: FactoryStore,
    config: FactoryConfig | None = None,
    *,
    router: Any = None,
    now: float | None = None,
) -> list[str]:
    """Reconcile `status='failed'` `worker_exit:*` runs caused by HTTP 429 / provider quota exhaustion."""
    from .bandit import parse_429_cooldown_seconds

    ts = time.time() if now is None else float(now)
    cand_items = [
        str(r[0])
        for r in store._conn.execute(
            f"SELECT DISTINCT r.item {_CANDIDATE_429_RUNS_WHERE} ORDER BY r.item ASC",
            (MISCLASSIFIED_QUOTA_429_PATTERN,),
        ).fetchall()
    ]
    if not cand_items:
        return []
    item_sql = f"SELECT r.rowid AS _rowid, r.* {_CANDIDATE_429_RUNS_WHERE} AND r.item = ? ORDER BY r.started_at ASC, r.rowid ASC"
    reconciled_run_ids: list[str] = []
    for item_id in cand_items:
        cooldown_by_run: dict[str, float] = {}
        for cr in store._conn.execute(item_sql, (MISCLASSIFIED_QUOTA_429_PATTERN, item_id)).fetchall():
            probe = _read_run_429_probe(cr, config)
            if probe.strip():
                cd = parse_429_cooldown_seconds(probe, now=float(cr["ended_at"] or ts))
                if cd is not None:
                    cooldown_by_run[str(cr["run_id"])] = cd
        if cooldown_by_run:
            with store.review_application():
                reconciled_run_ids.extend(
                    _reconcile_item_quota_429_tx(store, config, router, item_id, item_sql, cooldown_by_run, ts)
                )
    return reconciled_run_ids


def list_retrospectives(
    store: FactoryStore,
    *,
    item: str | None = None,
    pattern_key: str | None = None,
    limit: int = 30,
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if item:
        clauses.append("item=?")
        params.append(item)
    if pattern_key:
        clauses.append("pattern_key=?")
        params.append(pattern_key)
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    params.append(int(limit))
    rows = store._conn.execute(
        f"SELECT * FROM retrospectives {where} ORDER BY created_at DESC LIMIT ?",
        tuple(params),
    ).fetchall()
    return [dict(r) for r in rows]


def list_active_guidance(
    store: FactoryStore,
    *,
    target_role: str | None = None,
    limit: int = 15,
) -> list[dict[str, Any]]:
    if target_role:
        rows = store._conn.execute(
            "SELECT * FROM factory_guidance WHERE active=1 AND target_role=? "
            "ORDER BY hit_count DESC, updated_at DESC LIMIT ?",
            (target_role, int(limit)),
        ).fetchall()
    else:
        rows = store._conn.execute(
            "SELECT * FROM factory_guidance WHERE active=1 "
            "ORDER BY target_role, hit_count DESC, updated_at DESC LIMIT ?",
            (int(limit),),
        ).fetchall()
    return [dict(r) for r in rows]


def _guidance_backed_only_by_cancelled_items(store: FactoryStore, evidence_json: str | None) -> bool:
    """True when every recorded retrospective for a rule belongs to a cancelled item."""
    try:
        retro_ids = [str(r) for r in json.loads(evidence_json or "[]") if str(r)]
    except (TypeError, ValueError):
        return False
    if not retro_ids:
        return False
    marks = ",".join("?" * len(retro_ids))
    rows = store._conn.execute(
        f"SELECT w.status FROM retrospectives r JOIN work_items w ON w.item=r.item WHERE r.retro_id IN ({marks})",
        tuple(retro_ids),
    ).fetchall()
    return bool(rows) and all(str(r["status"]) == "cancelled" for r in rows)


def _guidance_applies_to_item(rule: dict[str, Any], item_row: Any) -> bool:
    """Keep narrow subsystem guidance from polluting unrelated worker briefs."""
    if item_row is None:
        return True
    stored_tags = {t.strip().lower() for t in str(rule.get("scope_tags") or "").split(",") if t.strip()}
    inferred_tags = _extract_domain_tags(f"{rule.get('pattern_key') or ''} {rule.get('rule_text') or ''}")
    rule_domains = stored_tags | inferred_tags
    if not rule_domains:
        return True
    item_blob = " ".join(
        str(getattr(item_row, attr, "") or "")
        for attr in ("item", "title", "task_class", "spec_text", "design_text")
    )
    item_domains = _extract_domain_tags(item_blob)
    return bool(rule_domains & item_domains)


def format_active_guidance(
    store: FactoryStore,
    target_role: str,
    *,
    item_row: Any = None,
    limit: int = 15,
) -> str:
    """Format applicable synthesized active guidance rules for injection into worker/reviewer prompts."""
    _ensure_guidance_scope_column(store)
    rules = list_active_guidance(store, target_role=target_role, limit=max(limit * 3, 30))
    selected = [
        r for r in rules
        if not _guidance_backed_only_by_cancelled_items(store, r.get("evidence_retro_ids_json"))
        and _guidance_applies_to_item(r, item_row)
    ][:limit]
    if not selected:
        return ""
    lines = ["## Synthesized Factory Guidance (from Recorded Retrospectives)"]
    for r in selected:
        lines.append(f"- [{r['pattern_key']}] {r['rule_text']}")
    return "\n".join(lines) + "\n"


def _normalize_pattern_key(raw: Any) -> str:
    s = re.sub(r"[^a-z0-9_-]+", "_", str(raw or "").strip().lower()).strip("_-")
    if len(s) < 3:
        raise ValueError("pattern_key must be at least 3 slug characters")
    s = s[:64]
    if not _PATTERN_KEY_RE.match(s):
        raise ValueError(f"Invalid pattern_key: {raw!r}")
    return s


def validate_retrospective_payload(
    raw_text: str,
    *,
    prior_same_pattern_count: int = 0,
    allow_first_round_review_fix: bool = False,
) -> dict[str, Any]:
    """Parse and mechanically validate a Facilitator retrospective JSON response."""
    data = extract_json_obj(raw_text)

    timeline = data.get("timeline")
    if not isinstance(timeline, list) or not (1 <= len(timeline) <= 15) or any(not isinstance(x, str) or not x.strip() for x in timeline):
        raise ValueError("timeline must be a non-empty list of factual event strings (1-15)")

    local_rat = str(data.get("local_rationality") or "").strip()
    if len(local_rat) < 12 or _SHALLOW_EXCUSE_RE.match(local_rat):
        raise ValueError("local_rationality must explain concrete system/prompt/tool conditions")

    whys = data.get("whys")
    if not isinstance(whys, list) or not (3 <= len(whys) <= 7) or any(not isinstance(x, str) or not x.strip() for x in whys):
        raise ValueError("whys must contain 3-7 non-empty causal steps")

    root_cause_class = str(data.get("root_cause_class") or "").strip()
    if root_cause_class not in VALID_ROOT_CAUSE_CLASSES:
        raise ValueError(f"Invalid root_cause_class: {root_cause_class!r}")

    pattern_key = _normalize_pattern_key(data.get("pattern_key"))

    disposition = str(data.get("disposition") or "").strip()
    if disposition not in VALID_DISPOSITIONS:
        raise ValueError(f"Invalid disposition: {disposition!r}")

    if prior_same_pattern_count >= 2 and disposition == "item_fix" and not allow_first_round_review_fix:
        raise ValueError(
            f"Recurrence ratchet: pattern_key {pattern_key!r} already occurred {prior_same_pattern_count} times; "
            "item_fix is disallowed — must escalate to split_item, factory_or_harness_fix, or spec_conflict"
        )

    disposition_note = str(data.get("disposition_note") or "").strip()
    if len(disposition_note) < 10 or _SHALLOW_EXCUSE_RE.match(disposition_note):
        raise ValueError("disposition_note must state a concrete actionable next step")

    raw_actions = data.get("actions")
    if not isinstance(raw_actions, list) or len(raw_actions) < 1:
        raise ValueError("actions must contain 1-8 concrete action items")
    actions: list[dict[str, str]] = []
    for act in raw_actions[:8]:
        if not isinstance(act, dict):
            raise ValueError("each action must be an object")
        cat = str(act.get("category") or "").strip().lower()
        owner = str(act.get("owner") or "").strip()
        desc = str(act.get("description") or "").strip()
        if cat not in VALID_ACTION_CATEGORIES or not owner or len(desc) < 8 or _SHALLOW_EXCUSE_RE.match(desc):
            raise ValueError(f"invalid action entry: {act!r}")
        actions.append({"category": cat, "owner": owner[:40], "description": desc[:1000]})

    raw_guidance = data.get("guidance_synthesis") or []
    if not isinstance(raw_guidance, list) or len(raw_guidance) > 5:
        raise ValueError("guidance_synthesis must be a list of at most 5 rules")
    guidance: list[dict[str, str]] = []
    for g in raw_guidance:
        if not isinstance(g, dict):
            raise ValueError("each guidance_synthesis item must be an object")
        g_key = _normalize_pattern_key(g.get("pattern_key"))
        g_role = str(g.get("target_role") or "").strip().lower()
        g_text = str(g.get("rule_text") or "").strip()
        if g_role not in VALID_GUIDANCE_ROLES or len(g_text) < 12:
            raise ValueError(f"invalid guidance_synthesis entry: {g!r}")
        if _FORBIDDEN_GUIDANCE_RE.search(g_text):
            raise ValueError(f"guidance rule cannot weaken gates/tests/security: {g_text!r}")
        guidance.append({"pattern_key": g_key, "target_role": g_role, "rule_text": g_text[:600].rstrip()})

    raw_slices = data.get("split_slices") or []
    if not isinstance(raw_slices, list) or len(raw_slices) > 5:
        raise ValueError("split_slices must be a list of at most 5 slice objects")
    split_slices: list[dict[str, Any]] = []
    for sl in raw_slices:
        if not isinstance(sl, dict):
            raise ValueError("each split_slices entry must be an object")
        s_item = str(sl.get("item") or "").strip()
        s_title = str(sl.get("title") or "").strip()
        s_class = str(sl.get("task_class") or "single_module_rust").strip()
        s_spec = str(sl.get("spec_text") or "").strip()
        s_deps = sl.get("depends_on") or []
        if not s_item or not s_title or not s_spec or not isinstance(s_deps, list):
            raise ValueError(f"invalid split_slice entry: {sl!r}")
        split_slices.append({
            "item": s_item[:80],
            "title": s_title[:240],
            "task_class": s_class[:40],
            "spec_text": s_spec,
            "depends_on": [str(d).strip() for d in s_deps if str(d).strip()],
            "scope": sl.get("scope"),
        })

    return {
        "timeline": [x.strip()[:500] for x in timeline],
        "local_rationality": local_rat[:2000],
        "whys": [x.strip()[:500] for x in whys],
        "root_cause_class": root_cause_class,
        "pattern_key": pattern_key,
        "disposition": disposition,
        "disposition_note": disposition_note[:2000],
        "actions": actions,
        "guidance_synthesis": guidance,
        "split_slices": split_slices,
    }


def upsert_synthesized_guidance(
    store: FactoryStore,
    entries: list[dict[str, str]],
    *,
    retro_id: str,
    scope_tags: str = "",
    now: float | None = None,
    max_active_per_role: int = 15,
) -> list[str]:
    """Deduplicate and persist synthesized guidance patterns into `factory_guidance`."""
    _ensure_guidance_scope_column(store)
    ts = time.time() if now is None else float(now)
    saved_keys: list[str] = []
    with store._conn:
        for entry in entries:
            key = entry["pattern_key"]
            role = entry["target_role"]
            rule = entry["rule_text"]
            inferred = _extract_domain_tags(f"{key} {rule}")
            explicit = {t.strip().lower() for t in scope_tags.split(",") if t.strip()}
            merged_tags = ",".join(sorted(inferred | explicit))
            existing = store._conn.execute(
                "SELECT evidence_retro_ids_json, hit_count, scope_tags FROM factory_guidance WHERE pattern_key=?",
                (key,),
            ).fetchone()
            if existing is not None:
                ids = json.loads(existing["evidence_retro_ids_json"] or "[]")
                if retro_id not in ids:
                    ids.append(retro_id)
                old_tags = {t.strip().lower() for t in str(existing["scope_tags"] or "").split(",") if t.strip()}
                all_tags = ",".join(sorted(old_tags | inferred | explicit))
                store._conn.execute(
                    "UPDATE factory_guidance SET target_role=?, rule_text=?, evidence_retro_ids_json=?, "
                    "hit_count=?, active=1, scope_tags=?, updated_at=? WHERE pattern_key=?",
                    (role, rule, json.dumps(ids[-20:]), int(existing["hit_count"]) + 1, all_tags, ts, key),
                )
            else:
                store._conn.execute(
                    "INSERT INTO factory_guidance(pattern_key,target_role,rule_text,evidence_retro_ids_json,hit_count,active,scope_tags,created_at,updated_at) "
                    "VALUES(?,?,?,?,1,1,?,?,?)",
                    (key, role, rule, json.dumps([retro_id]), merged_tags, ts, ts),
                )
            saved_keys.append(key)
            # Enforce bounded active guidance cap per role (retire oldest low-hit rules past cap)
            active_rows = store._conn.execute(
                "SELECT pattern_key FROM factory_guidance WHERE active=1 AND target_role=? "
                "ORDER BY hit_count DESC, updated_at DESC",
                (role,),
            ).fetchall()
            if len(active_rows) > max_active_per_role:
                for stale in active_rows[max_active_per_role:]:
                    store._conn.execute(
                        "UPDATE factory_guidance SET active=0 WHERE pattern_key=?",
                        (stale["pattern_key"],),
                    )
    return saved_keys


def _default_invoke_facilitator(
    config: FactoryConfig,
    store: FactoryStore,
    prompt: str,
    run: dict[str, Any],
    *,
    quotas: dict[str, Any] | None = None,
) -> tuple[str, str, str]:
    from .dispatcher import Dispatcher
    from .quota import collect_live_quotas
    from .reviewer import select_cross_vendor_reviewer, _invoke_one_cli_reviewer
    from .usage import unwrap_cli_output_and_usage

    dispatcher = Dispatcher(config, store)
    live_quotas = quotas if quotas is not None else collect_live_quotas(config, store)
    selected = select_cross_vendor_reviewer(
        config,
        None,
        router=dispatcher.router,
        quotas=live_quotas,
        review_stage="diagnosis",
    )
    if selected is None:
        raise RuntimeError("No facilitator pool available for retrospective")
    run_dir = config.effective_runs_dir / str(run["run_id"])
    run_dir.mkdir(parents=True, exist_ok=True)
    prompt_path = run_dir / "retrospective-facilitator-prompt.md"
    prompt_path.write_text(prompt, encoding="utf-8")
    wt = config.worktrees_root / str(run["worktree_slug"])
    work_dir = wt if wt.is_dir() else config.repo_root
    before = time.time()
    pool, model, effort, raw = _invoke_one_cli_reviewer(
        review_stage="diagnosis",
        selected=selected,
        run_dir=run_dir,
        prompt_path=prompt_path,
        worktree_path=work_dir,
        git_common=str(config.repo_root / ".git"),
        run_id=str(run["run_id"]),
        item_id=str(run["item"]),
        suffix="_retrospective_facilitator",
        config=config,
        store=store,
        router=dispatcher.router,
        quotas=live_quotas,
        worker_pool=None,
        require_success=True,
    )
    result, usage = unwrap_cli_output_and_usage(raw, pool=pool, model=model, cards=config.model_cards)
    store.record_role_arm_outcome(
        run_id=str(run["run_id"]),
        item=str(run["item"]),
        melody_class="diagnosis",
        pool=pool,
        model=model,
        effort=effort,
        succeeded=True,
        duration_sec=time.time() - before,
        input_tokens=usage.uncached_input_tokens,
        cached_tokens=usage.cached_tokens,
        output_tokens=usage.output_tokens,
        est_cost_usd=usage.est_cost_usd,
        detail="retrospective_facilitator",
    )
    return result, pool, model


def _failed_patch_context(repo: Path, run: dict[str, Any]) -> str:
    """Measure the recorded candidate against its own base, even if master has moved."""
    base, head = (str(run.get(key) or "") for key in ("base_sha", "head_sha"))
    unavailable = "Failed run's patch footprint is unavailable"
    if not all(re.fullmatch(r"(?:[a-f0-9]{40}|[a-f0-9]{64})", sha) for sha in (base, head)):
        return f"{unavailable} (no pinned base and head)."
    git_diff = ["git", "-C", str(repo), "diff", "--no-renames", "--no-ext-diff", "--no-textconv"]
    revisions = [f"{base}^{{commit}}", f"{head}^{{commit}}", "--"]
    try:
        names = subprocess.check_output(git_diff + ["--name-only", "-z"] + revisions,
                                        stderr=subprocess.PIPE, timeout=10)
        patch = subprocess.check_output(git_diff + revisions, stderr=subprocess.PIPE, timeout=10,
                                        encoding="utf-8", errors="replace")
    except (OSError, subprocess.SubprocessError):
        return f"{unavailable} (could not diff {base} to {head})."
    paths = names.decode("utf-8", errors="surrogateescape").split("\0")[:-1]
    return (f"Failed run's patch ({base} to {head}): {len(paths)} files, {len(patch):,} raw diff characters.\n"
            f"Changed paths (JSON): {json.dumps(paths)}")


def run_retrospective_for_run(
    config: FactoryConfig,
    store: FactoryStore,
    run: dict[str, Any],
    *,
    quotas: dict[str, Any] | None = None,
    invoke: Any = None,
    self_repair_fn: Any = None,
    enable_self_repair: bool = False,
    max_split_depth: int = 1,
    now: float | None = None,
) -> dict[str, Any]:
    """Run the Facilitator on a failed run, record the retrospective, synthesize guidance, and apply disposition."""
    ts = time.time() if now is None else float(now)
    item_id = str(run["item"])
    run_id = str(run["run_id"])
    row = store.get_item(item_id)
    if row is None:
        raise ValueError(f"Unknown item for retrospective: {item_id}")

    reviews = store._conn.execute(
        "SELECT reviewer_pool, reviewer_model, verdict, rejection_reason, notes FROM reviews WHERE run_id=? ORDER BY id",
        (run_id,),
    ).fetchall()
    reviews_text = "\n".join(
        f"- [{r['reviewer_pool']}:{r['reviewer_model']}] {r['verdict']} ({r['rejection_reason']}): {(r['notes'] or '')[:800]}"
        for r in reviews
    ) or "(no review rows)"

    prior_retros = list_retrospectives(store, limit=12)
    prior_text = "\n".join(
        f"- {r['retro_id']} ({r['item']} r{r['round_number']}): class={r['root_cause_class']} key={r['pattern_key']} -> {r['disposition']}: {r['disposition_note'][:180]}"
        for r in prior_retros
    ) or "(none yet)"

    active_g = list_active_guidance(store, limit=25)
    guidance_text = "\n".join(
        f"- [{g['target_role']}:{g['pattern_key']}] (hits={g['hit_count']}) {g['rule_text']}"
        for g in active_g
    ) or "(none yet)"

    dp = store._conn.execute(
        "SELECT state, error, review_notes FROM development_plans WHERE run_id=?",
        (run_id,),
    ).fetchone()
    evidence_bits = []
    if row.diagnosis_note:
        evidence_bits.append(f"Item diagnosis_note: {row.diagnosis_note[:600]}")
    if dp:
        evidence_bits.append(f"Development plan: state={dp['state']} err={(dp['error'] or '')[:300]}")
    evidence_bits.append(_failed_patch_context(config.repo_root, run))
    from .repair_history import build_repair_history_context

    evidence_bits.append(build_repair_history_context(config.repo_root, store, row))
    evidence_text = "\n".join(evidence_bits)

    from .retrospective_split import split_depth

    current_split_depth = split_depth(store, item_id)
    run_round = int(run.get("round_number") or 0)
    failure_cls = str(run.get("failure_class") or "")
    first_item_occurrence_allows_fix = (
        (run_round <= 1 and failure_cls.startswith("review_reject:"))
        or current_split_depth >= max_split_depth
    )
    if first_item_occurrence_allows_fix:
        recurrence_rule_text = (
            "Check the prior retrospectives below. The ratchet counts concluded retrospectives with the same "
            "`pattern_key` across the fleet. On the first occurrence of a `pattern_key` for THIS item "
            f"(round={run_round}, split_depth={current_split_depth}/{max_split_depth}), `item_fix` IS permitted "
            "when the reviewer cited concrete code/test defects. Once that `pattern_key` already has a concluded "
            "retrospective on this item AND has occurred `>= 2` times fleet-wide, `item_fix` is forbidden — escalate "
            "to `split_item`, `factory_or_harness_fix`, or `spec_conflict`."
        )
    else:
        recurrence_rule_text = (
            "Check the prior retrospectives below. If the same `pattern_key` has already occurred `>= 2` times "
            "fleet-wide in concluded retrospectives, you are mechanically forbidden from choosing `item_fix` — "
            "you MUST escalate to `split_item`, `factory_or_harness_fix`, or `spec_conflict`."
        )
    recurrence_rule_text += (
        " `pattern_key` names the reusable failure diagnosis only. Track the originating acceptance obligation "
        "separately, through the parent acceptance text and the Chair ruling and finding references in the "
        "Repair History: different pattern keys can serve the same unmet obligation."
    )

    prompt = render_prompt(
        "retrospective_facilitator",
        item_id=item_id,
        item_title=row.title,
        run_id=run_id,
        round_number=run_round,
        pool=run.get("pool") or "",
        model=run.get("model") or "",
        effort=run.get("effort") or "",
        failure_class=failure_cls,
        exit_code=run.get("exit_code"),
        repo_root=str(config.repo_root),
        factory_repo_root=str(config.repo_root.parent / "factory"),
        spec_text=(row.spec_text or "")[:3000],
        reviews_text=reviews_text,
        evidence_text=evidence_text,
        prior_retros_text=prior_text,
        active_guidance_text=guidance_text,
        recurrence_rule_text=recurrence_rule_text,
    )

    prompt += (
        "\nFor a split_item, provide 2–5 ordered, independently reviewable code slices in split_slices "
        "when the evidence supports a bounded plan. Inspect the failed patch's changed paths and size "
        "above and trace the affected definitions, their callers, and relevant tests in the repository. "
        "Add a scope object to each slice with changed_paths (all repo-relative paths expected to change, "
        "including caller and test edits), owners (source paths and modules or symbols that own the behavior), "
        "callers (paths and entry points that rely on it, or [] after verifying there are none), "
        "tests (focused test paths or commands), and estimated_diff_chars (positive integer for the raw patch). "
        "Reflect the mapped ownership boundaries and test coverage in each child spec. "
        "Count both paths of a rename as in the raw review diff. "
        f"At {LARGE_REVIEW_FLAG_FILES} or more files or {LARGE_REVIEW_FLAG_CHARS:,} or more characters, "
        "prefer a smaller slice that builds and passes tests on its assigned base. For any remaining "
        "oversized proposal, add scope.split_recommendation with a concrete smaller independently buildable "
        "slice or explain why its changes must land together. Leave split_slices empty if the evidence "
        "cannot support the scope map. Factory dispatches each slice after its predecessor lands and "
        "holds the rejected parent and its dependents for full-spec verification at the final landing. "
        "Use depends_on for additional prerequisites and preserve all existing holds.\n"
    )
    if current_split_depth >= max_split_depth:
        if run_round >= 4:
            prompt += (
                f"\nNOTE: {item_id} is already at retrospective split depth {current_split_depth} "
                f"(max automatic split depth is {max_split_depth}) and has failed round {run_round}. "
                "Do NOT emit nested automatic split_slices. Unless only 1–2 isolated, shrinking defects remain, "
                "prefer disposition='split_item' with empty split_slices: [] so a reviewed flat replacement plan "
                "can split the remaining work instead of grinding through further retries.\n"
            )
        else:
            prompt += (
                f"\nNOTE: {item_id} is already at retrospective split depth {current_split_depth} "
                f"(max automatic split depth is {max_split_depth}). Do NOT emit nested automatic split_slices. "
                "On early rounds with concrete, shrinking code/test defects, prefer disposition='item_fix' with a "
                "bounded repair plan; if the diff is already oversized/truncated or findings are rebounding, "
                "prefer disposition='split_item' with empty split_slices: [] so a reviewed flat plan can be created.\n"
            )
    caller = invoke if invoke is not None else _default_invoke_facilitator
    raw_reply, fac_pool, fac_model = caller(config, store, prompt, run, quotas=quotas)

    # First parse to determine pattern_key for exact recurrence count
    prelim = extract_json_obj(raw_reply)
    pkey = _normalize_pattern_key(prelim.get("pattern_key"))
    prior_same = store._conn.execute(
        "SELECT retro_id, item FROM retrospectives WHERE pattern_key=? AND status='concluded' ORDER BY created_at DESC",
        (pkey,),
    ).fetchall()
    prior_same_ids = [str(r["retro_id"]) for r in prior_same]
    prior_same_for_item = sum(1 for r in prior_same if str(r["item"]) == item_id)
    allow_first_round_review_fix = prior_same_for_item == 0 and first_item_occurrence_allows_fix
    parsed = validate_retrospective_payload(
        raw_reply,
        prior_same_pattern_count=len(prior_same_ids),
        allow_first_round_review_fix=allow_first_round_review_fix,
    )

    retro_id = f"retro-{run_id}"
    with store._conn:
        store._conn.execute(
            "INSERT OR REPLACE INTO retrospectives("
            "retro_id,run_id,item,round_number,failure_class,root_cause_class,pattern_key,"
            "timeline_json,local_rationality,whys_json,recurrence_count,prior_retro_ids_json,"
            "disposition,disposition_note,actions_json,synthesized_guidance_json,"
            "facilitator_pool,facilitator_model,status,created_at"
            ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                retro_id,
                run_id,
                item_id,
                int(run.get("round_number") or 0),
                str(run.get("failure_class") or ""),
                parsed["root_cause_class"],
                parsed["pattern_key"],
                json.dumps(parsed["timeline"]),
                parsed["local_rationality"],
                json.dumps(parsed["whys"]),
                len(prior_same_ids),
                json.dumps(prior_same_ids[:20]),
                parsed["disposition"],
                parsed["disposition_note"],
                json.dumps(parsed["actions"]),
                json.dumps(parsed["guidance_synthesis"]),
                fac_pool,
                fac_model,
                "pending_split" if parsed["disposition"] == "split_item" and parsed["split_slices"] else "concluded",
                ts,
            ),
        )

    if parsed["guidance_synthesis"]:
        upsert_synthesized_guidance(store, parsed["guidance_synthesis"], retro_id=retro_id, now=ts)

    # Apply mechanical disposition
    from .patch_recovery import covering_revision

    def recovered() -> bool:
        return bool(run_superseded(store, run)) or covering_revision(store, config.repo_root, run) is not None

    disp = parsed["disposition"]
    note = retrospective_note(
        retro_id, parsed["root_cause_class"], parsed["pattern_key"], disp, parsed["disposition_note"],
    )
    splitting = disp == "split_item" and bool(parsed.get("split_slices"))
    repairing = disp == "factory_or_harness_fix" and (enable_self_repair or self_repair_fn is not None)
    # An approved revision of this exact failure is its recovery disposition; a late diagnosis stays advisory.
    with store.review_application():
        superseded = recovered()
        if superseded:
            store._conn.execute("UPDATE retrospectives SET status='concluded' WHERE retro_id=?", (retro_id,))
        elif disp == "item_fix":
            merged_note = f"{row.diagnosis_note}\n{note}".strip() if row.diagnosis_note else note
            store.update_item_state(item_id, status=row.status, diagnosis_note=merged_note[:4000], now=ts)
        elif not splitting and not repairing:
            store.update_item_state(item_id, status="paused_diagnosis", diagnosis_note=note[:4000], now=ts)
            store.add_inbox_event(
                category="needs_you",
                item=item_id,
                summary=f"Retrospective stopped retries ({disp}): {parsed['pattern_key']}",
                detail=pause_detail(parsed["root_cause_class"], parsed["disposition_note"], parsed["whys"]),
                push_notify=True,
                now=ts,
            )
    if splitting and not superseded:
        try:
            created = execute_split_item(
                store, item_id, parsed["split_slices"], retro_id=retro_id, expected_parent=row,
                rejected_head=run.get("head_sha"), require_scope=True, max_depth=max_split_depth,
            )
            rec = store._conn.execute("SELECT * FROM retrospectives WHERE retro_id=?", (retro_id,)).fetchone()
            out = dict(rec)
            out["created_slices"] = created
            return out
        except ValueError as exc:
            with store._conn:
                store._conn.execute("BEGIN IMMEDIATE")
                if store.get_item(item_id) != row:
                    raise
                store._conn.execute(
                    "UPDATE work_items SET status='paused_diagnosis', diagnosis_note=?, updated_at=? WHERE item=?",
                    (f"{note} (auto-split refused: {exc})"[:4000], ts, item_id),
                )
                store._conn.execute("UPDATE retrospectives SET status='concluded' WHERE retro_id=?", (retro_id,))
                store._add_inbox_event_tx(
                    category="needs_you", item=item_id,
                    summary=f"Retrospective auto-split refused ({parsed['pattern_key']}): {exc}",
                    detail=note, push_notify=True, now=ts,
                )
    elif repairing and not superseded:
        from .self_repair import execute_factory_self_repair
        sr_caller = self_repair_fn if self_repair_fn is not None else execute_factory_self_repair
        retro_row = dict(store._conn.execute("SELECT * FROM retrospectives WHERE retro_id=?", (retro_id,)).fetchone())
        sr = sr_caller(config, store, retro_row, quotas=quotas, now=ts)
        if sr.get("status") == "landed":
            store.set_flag("last_duty_audit_at", "0")
            from .retrospective_split import reconcile_repair_tx

            with store.review_application():
                diverted = reconcile_repair_tx(store, item_id, now=ts)
                # A revision installed while the repair ran keeps its own queue state.
                kept = not diverted and recovered()
                if not diverted and not kept:
                    store.update_item_state(
                        item_id,
                        status="queued",
                        consecutive_failures=0,
                        diagnosis_note=f"[Self-repaired Factory {str(sr.get('commit_sha') or '')[:10]} via {retro_id}] {parsed['disposition_note']}"[:4000],
                    )
                outcome = "held for split review" if diverted else "kept revision for" if kept else "resumed"
                store.add_inbox_event(
                    category="audit",
                    item=item_id,
                    summary=f"Factory self-repaired ({str(sr.get('commit_sha') or '')[:10]}) for {parsed['pattern_key']}; {outcome} {item_id}",
                    detail=f"Reviewed by {sr.get('reviewer_pool')}:{sr.get('reviewer_model')}; test.py passed.",
                    push_notify=False,
                )
            out = dict(retro_row)
            out["self_repair"] = sr
            return out
        with store.review_application():
            if not recovered():
                store.update_item_state(
                    item_id,
                    status="paused_diagnosis",
                    diagnosis_note=f"{note} (self-repair {sr.get('status')}: {sr.get('error')})"[:4000],
                    now=ts,
                )
                store.add_inbox_event(
                    category="needs_you",
                    item=item_id,
                    summary=f"Factory self-repair did not land ({sr.get('status')}): {parsed['pattern_key']}",
                    detail=f"{sr.get('error')}\n\n{note}",
                    push_notify=True,
                    now=ts,
                )

    rec = store._conn.execute("SELECT * FROM retrospectives WHERE retro_id=?", (retro_id,)).fetchone()
    return dict(rec)


def render_item_retrospectives_card(retros: list[dict[str, Any]]) -> str:
    """Render recorded retrospectives for an item on `/item/<id>`."""
    if not retros:
        return ""
    blocks: list[str] = []
    for r in retros[:5]:
        whys = json.loads(r.get("whys_json") or "[]")
        actions = json.loads(r.get("actions_json") or "[]")
        synth = json.loads(r.get("synthesized_guidance_json") or "[]")
        why_html = "".join(f"<li>{html.escape(str(w))}</li>" for w in whys)
        act_html = "".join(
            f"<li><strong>{html.escape(a.get('category',''))}</strong> ({html.escape(a.get('owner',''))}): {html.escape(a.get('description',''))}</li>"
            for a in actions
        )
        synth_html = (
            "<p><strong>Synthesized guidance:</strong> "
            + "; ".join(f"<code>{html.escape(g['pattern_key'])}</code> ({html.escape(g['target_role'])}): {html.escape(g['rule_text'])}" for g in synth)
            + "</p>"
            if synth
            else ""
        )
        blocks.append(
            f'<details class="fold"><summary><strong>Round {int(r["round_number"])} &middot; {html.escape(r["pattern_key"])}</strong> '
            f'&rarr; <span class="badge badge-warn">{html.escape(r["disposition"])}</span></summary>'
            f'<p><strong>Local rationality:</strong> {html.escape(r["local_rationality"])}</p>'
            f'<p><strong>5 Whys:</strong></p><ol>{why_html}</ol>'
            f'<p><strong>Actions:</strong></p><ul>{act_html}</ul>'
            f'{synth_html}</details>'
        )
    return f'<div class="card"><h2>Retrospectives ({len(retros)})</h2>' + "".join(blocks) + "</div>"
