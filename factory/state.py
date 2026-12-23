"""Durable SQLite WAL single source of truth for the Software Factory (#6, #8, #11).

Owns every live and historical fact of the factory:
  - Work items, sealed Approved Acceptance Specs, estimated hours, review verdicts
  - Worktree locks (`worktree_locks` + PID/PGID + /proc starttime liveness)
  - `setsid` session-leader runs (`runs` with model, pool, heartbeats, quota deltas, PC job ID)
  - Fine-grained phase spans (`phase_spans` for wall-clock bottleneck % split)
  - Cold adversarial diff reviews (`reviews` with structured `rejection_reason` enum)
  - Serial batch landings (`landings` with per-step gate timings and LOC deltas)
  - Zero-penalty `SCORE_GAP` receipts, Inbox events, canary epochs, and bandit posteriors
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from contextlib import contextmanager, ExitStack
from dataclasses import dataclass
import fcntl
from itertools import islice
import json
from pathlib import Path
import re
import sqlite3
import time
from typing import Any

from .bandit import STRONGEST, ArmPosterior, ArmSpec, normalize_melody_class
from .metrics import RunMetricRecord
from .pool_slots import SIGN_IN_NOTICE_PREFIX
from .spec import (
    work_level,
    AcceptanceSpec,
    canonicalize_spec_text,
    classify_melody_task,
    compute_spec_sha256,
    validate_acceptance_spec,
)

_UNSET: Any = object()
_LANDING_CAPACITY_NOTICE_PREFIX = "Configure Cargo log archiving for landing capacity incident #"
_LANDING_SPACE_NOTICE_PREFIX = "Free checkout disk space for landing capacity incident #"
_LANDING_CAPACITY_NOTICE_PREFIXES = (_LANDING_CAPACITY_NOTICE_PREFIX, _LANDING_SPACE_NOTICE_PREFIX)


def is_landing_capacity_notice(event: dict[str, Any]) -> bool:
    return event["item"] == "_fleet" and event["summary"].startswith(_LANDING_CAPACITY_NOTICE_PREFIXES)


def _is_notice_for_incident(summary: str, incident_id: int) -> bool:
    return any(summary == f"{prefix}{incident_id}" or summary.startswith(f"{prefix}{incident_id}:")
               for prefix in _LANDING_CAPACITY_NOTICE_PREFIXES)


@contextmanager
def dispatch_lock(db_path: Path, *, legacy_tick: bool = False, blocking: bool = True):
    """Serialize dispatch and result application, including ticks launched without flock."""
    mode = fcntl.LOCK_EX if blocking else fcntl.LOCK_EX | fcntl.LOCK_NB
    with ExitStack() as stack:
        # The deployed launcher already holds tick.lock when entering the CLI tick.
        # External actions take that lock first, then the lock shared by all Python ticks.
        for name in (("tick.lock", "dispatch.lock") if legacy_tick else ("dispatch.lock",)):
            lock = stack.enter_context((db_path.parent / name).open("a"))
            fcntl.flock(lock, mode)
        yield

VALID_REVIEW_VERDICTS: frozenset[str] = frozenset({"approve", "reject"})
# Review-plumbing failure class; also tags (as "[...]") the review rows it produced.
REVIEW_RECEIPT_MISSING = "review_receipt_missing"
MISSING_REVIEW_IDENTITY = "missing review identity"
# A rejection reached without reading every patch part leads its notes with one line saying so.
PARTIAL_COVERAGE = "[partial part coverage]"


def split_partial_coverage(notes: str) -> tuple[str, str]:
    """Return `(coverage line or "", findings)` from a review's notes."""
    if not notes.startswith(PARTIAL_COVERAGE):
        return "", notes
    line, _, findings = notes.partition("\n")
    return line, findings


VALID_REJECTION_REASONS: frozenset[str] = frozenset(
    {"none", "workaround", "overengineering", "stub_or_mock", "language_violation", "unverified_claim", "bug"}
)


def round_cap_park(row) -> bool:
    return bool(row and row.status == "parked" and row.max_rounds > 0
                and row.round_count >= row.max_rounds and row.park_reason
                and row.park_reason.startswith(f"reached {row.max_rounds}-round cap ("))


def cap_notice_identity(row) -> str:
    return f"Reason: {row.park_reason}\nSpec: {row.spec_sha256}\nRound: {row.round_count}\n"


def read_proc_start_ticks(pid: int) -> int | None:
    """Return Linux /proc/<pid>/stat field 22 (starttime ticks) to detect PID/PGID reuse."""
    if pid <= 0:
        return None
    try:
        raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
        rparen = raw.rfind(")")
        if rparen == -1:
            return None
        fields = raw[rparen + 2 :].split()
        return int(fields[19])
    except (OSError, IndexError, ValueError):
        return None


def is_proc_zombie(pid: int) -> bool:
    """Return True if /proc/<pid>/stat reports state 'Z' (zombie session leader)."""
    if pid <= 0:
        return False
    try:
        raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
        rparen = raw.rfind(")")
        if rparen == -1:
            return False
        fields = raw[rparen + 2 :].split()
        return bool(fields and fields[0] == "Z")
    except OSError:
        return False


SCHEMA_SQL = """
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS reviewed_handoffs (
    id TEXT PRIMARY KEY,
    payload_json TEXT NOT NULL,
    payload_sha256 TEXT NOT NULL,
    review_json TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'awaiting_owner',
    progress INTEGER NOT NULL DEFAULT 0,
    applied INTEGER NOT NULL DEFAULT 0,
    approval_json TEXT,
    event_id INTEGER,
    error TEXT,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS handoff_transitions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    handoff_id TEXT NOT NULL REFERENCES reviewed_handoffs(id),
    action TEXT NOT NULL,
    evidence_json TEXT NOT NULL,
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS factory_flags (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS work_items (
    item TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    tier INTEGER NOT NULL DEFAULT 2,
    task_class TEXT NOT NULL DEFAULT 'single_module_rust',
    pipeline_stage TEXT NOT NULL DEFAULT 'build',
    requires_spec INTEGER NOT NULL DEFAULT 1,
    on_milestone INTEGER NOT NULL DEFAULT 0,
    estimated_hours REAL NOT NULL DEFAULT 1.0,
    status TEXT NOT NULL DEFAULT 'queued',
    spec_text TEXT,
    spec_sha256 TEXT,
    allowed_languages TEXT,
    spec_approved_by TEXT,
    spec_approved_at REAL,
    design_text TEXT,
    design_sha256 TEXT,
    design_approved_by TEXT,
    round_count INTEGER NOT NULL DEFAULT 0,
    max_rounds INTEGER NOT NULL DEFAULT 4,
    cap_lifted INTEGER NOT NULL DEFAULT 0,
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    last_failure_sig TEXT,
    diagnosis_note TEXT,
    park_reason TEXT,
    branch_ref TEXT,
    head_sha TEXT,
    review_verdict TEXT,
    review_reason TEXT,
    depends_on_json TEXT NOT NULL DEFAULT '[]',
    atomic_group TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS worktree_locks (
    worktree_slug TEXT PRIMARY KEY,
    item TEXT NOT NULL,
    run_id TEXT NOT NULL,
    pid INTEGER NOT NULL,
    pgid INTEGER NOT NULL,
    proc_start_ticks INTEGER,
    acquired_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    item TEXT NOT NULL,
    worktree_slug TEXT NOT NULL,
    round_number INTEGER NOT NULL,
    stage TEXT NOT NULL DEFAULT 'build',
    task_class TEXT,
    arm_key TEXT NOT NULL,
    model TEXT,
    effort TEXT,
    pool TEXT,
    base_sha TEXT,
    head_sha TEXT,
    pid INTEGER NOT NULL,
    pgid INTEGER NOT NULL,
    proc_start_ticks INTEGER,
    status TEXT NOT NULL,
    exit_code INTEGER,
    current_phase TEXT,
    last_heartbeat_at REAL,
    pc_job_id TEXT,
    log_path TEXT,
    quota_before_pct REAL,
    quota_after_pct REAL,
    quota_delta_pct REAL,
    changed_files_count INTEGER,
    changed_crates_count INTEGER,
    failure_class TEXT,
    started_at REAL NOT NULL,
    ended_at REAL
);

-- runs.base_sha is the comparison base for all downstream accounting. Preserve
-- the assignment and the exact review input separately, including across restarts.
CREATE TABLE IF NOT EXISTS review_handoffs (
    run_id TEXT PRIMARY KEY,
    dispatch_base_sha TEXT NOT NULL,
    base_sha TEXT NOT NULL,
    head_sha TEXT NOT NULL,
    branch_ref TEXT NOT NULL,
    spec_identity TEXT NOT NULL,
    diff_sha256 TEXT NOT NULL,
    source_review_id INTEGER,
    landing_spec_identity TEXT
);

-- Landing can change both the predecessor's status and the head on its item.
CREATE TABLE IF NOT EXISTS dispatch_predecessors (
    run_id TEXT PRIMARY KEY,
    item TEXT NOT NULL,
    spec_identity TEXT NOT NULL,
    dependency TEXT NOT NULL,
    dependency_identity TEXT NOT NULL,
    review_id INTEGER NOT NULL,
    base_sha TEXT NOT NULL,
    head_sha TEXT NOT NULL,
    diff_sha256 TEXT NOT NULL,
    legacy INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS predecessor_reconciliations (
    event_id INTEGER PRIMARY KEY,
    item TEXT NOT NULL,
    source_run_id TEXT NOT NULL UNIQUE,
    base_sha TEXT NOT NULL,
    head_sha TEXT NOT NULL,
    spec_identity TEXT NOT NULL,
    worker_run_id TEXT UNIQUE,
    target_sha TEXT,
    reset_from_sha TEXT,
    replay_base_sha TEXT,
    replay_head_sha TEXT,
    conflict_state TEXT
);

CREATE TABLE IF NOT EXISTS phase_spans (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    item TEXT NOT NULL,
    phase TEXT NOT NULL,
    started_at REAL NOT NULL,
    ended_at REAL NOT NULL,
    duration_sec REAL NOT NULL,
    detail TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS reviews (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    item TEXT NOT NULL,
    stage TEXT NOT NULL DEFAULT 'diff_review',
    reviewer_pool TEXT NOT NULL,
    reviewer_model TEXT NOT NULL,
    reviewer_effort TEXT NOT NULL DEFAULT 'high',
    spec_sha256 TEXT NOT NULL,
    diff_sha256 TEXT NOT NULL,
    review_base_sha TEXT,
    review_head_sha TEXT,
    verdict TEXT NOT NULL,
    rejection_reason TEXT NOT NULL,
    notes TEXT NOT NULL,
    duration_sec REAL NOT NULL,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    cached_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    est_cost_usd REAL NOT NULL DEFAULT 0.0,
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS landing_review_recoveries (
    source_review_id INTEGER PRIMARY KEY,
    attempts INTEGER NOT NULL,
    retry_at REAL NOT NULL,
    final_review_id INTEGER
);

CREATE TABLE IF NOT EXISTS proxy_decisions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    item TEXT NOT NULL,
    target_items_json TEXT,
    run_id TEXT,
    source_role TEXT NOT NULL,
    question TEXT NOT NULL,
    decision_made TEXT NOT NULL,
    why TEXT NOT NULL,
    undo_how TEXT NOT NULL,
    reserved_reason TEXT,
    status TEXT NOT NULL DEFAULT 'proxy_decided',
    doug_override TEXT,
    proxy_pool TEXT NOT NULL,
    proxy_model TEXT NOT NULL,
    proxy_effort TEXT NOT NULL DEFAULT 'high',
    duration_sec REAL NOT NULL,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    cached_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    est_cost_usd REAL NOT NULL DEFAULT 0.0,
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS proxy_resumptions (
    decision_id INTEGER NOT NULL REFERENCES proxy_decisions(id),
    item TEXT NOT NULL,
    run_id TEXT NOT NULL,
    spec_sha256 TEXT,
    alert_id INTEGER NOT NULL,
    plumbing_id INTEGER,
    applied_at REAL NOT NULL,
    PRIMARY KEY (item, decision_id)
);

CREATE TABLE IF NOT EXISTS role_arm_outcomes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    item TEXT NOT NULL,
    melody_class TEXT NOT NULL,
    pool TEXT NOT NULL,
    model TEXT NOT NULL,
    effort TEXT NOT NULL,
    succeeded INTEGER NOT NULL,
    duration_sec REAL NOT NULL,
    quota_delta_pct REAL NOT NULL DEFAULT 0.0,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    cached_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    est_cost_usd REAL NOT NULL DEFAULT 0.0,
    detail TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS steward_actions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    item TEXT NOT NULL,
    run_id TEXT,
    incident_kind TEXT NOT NULL,
    steward_pool TEXT NOT NULL,
    steward_model TEXT NOT NULL,
    steward_effort TEXT NOT NULL DEFAULT 'high',
    action TEXT NOT NULL,
    diagnosis TEXT NOT NULL,
    fix_scope TEXT NOT NULL DEFAULT '',
    duration_sec REAL NOT NULL,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    cached_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    est_cost_usd REAL NOT NULL DEFAULT 0.0,
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS landings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    candidate_sha TEXT,
    landed_sha TEXT,
    items_json TEXT NOT NULL,
    gate_exit_code INTEGER NOT NULL,
    duration_sec REAL NOT NULL,
    step_timings_json TEXT NOT NULL,
    score_loc_delta INTEGER NOT NULL DEFAULT 0,
    rust_loc_delta INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS factory_landing_receipts (
    candidate_sha TEXT PRIMARY KEY,
    tree_sha TEXT NOT NULL,
    base_sha TEXT NOT NULL,
    items_json TEXT NOT NULL,
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS chair_rulings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    item TEXT NOT NULL,
    stage TEXT NOT NULL,
    spec_sha256 TEXT NOT NULL DEFAULT '',
    chair_pool TEXT NOT NULL,
    chair_model TEXT NOT NULL,
    chair_effort TEXT NOT NULL DEFAULT 'high',
    final_verdict TEXT NOT NULL,
    rejection_reason TEXT NOT NULL,
    upheld_json TEXT NOT NULL,
    out_of_bounds_json TEXT NOT NULL,
    supersedes_json TEXT NOT NULL DEFAULT '[]',
    escalate_question TEXT,
    escalate_recommendation TEXT,
    chair_summary TEXT NOT NULL,
    duration_sec REAL NOT NULL,
    created_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS chair_rulings_run_idx ON chair_rulings(run_id);

CREATE TABLE IF NOT EXISTS score_gaps (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    app_item TEXT NOT NULL,
    compiler_item TEXT NOT NULL,
    construct TEXT NOT NULL,
    why TEXT NOT NULL,
    repro TEXT NOT NULL,
    head_sha TEXT NOT NULL,
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS score_gap_resolutions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    gap_id INTEGER NOT NULL REFERENCES score_gaps(id),
    context_json TEXT NOT NULL,
    added_edges_json TEXT NOT NULL DEFAULT '[]',
    spec_sha256 TEXT,
    kind TEXT NOT NULL,
    depends_on_json TEXT NOT NULL DEFAULT '[]',
    evidence TEXT NOT NULL,
    created_at REAL NOT NULL
);


CREATE TABLE IF NOT EXISTS gap_recoveries (
    gap_id INTEGER PRIMARY KEY REFERENCES score_gaps(id),
    repair_item TEXT NOT NULL UNIQUE,
    parent_item TEXT NOT NULL,
    parent_sha TEXT,
    resolution_id INTEGER NOT NULL,
    context_json TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'draft',
    revision INTEGER NOT NULL DEFAULT 0,
    spec_text TEXT,
    spec_sha TEXT,
    authority_item TEXT,
    authority_sha TEXT,
    authority_clause TEXT,
    draft_pool TEXT,
    proxy_receipt TEXT,
    review_receipt TEXT,
    feedback TEXT NOT NULL DEFAULT '',
    lease_token TEXT,
    lease_until REAL NOT NULL DEFAULT 0,
    retry_at REAL NOT NULL DEFAULT 0,
    failures INTEGER NOT NULL DEFAULT 0,
    last_error TEXT NOT NULL DEFAULT '',
    review_rejections INTEGER NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS gap_recovery_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    gap_id INTEGER NOT NULL,
    revision INTEGER NOT NULL,
    stage TEXT NOT NULL,
    payload TEXT NOT NULL,
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS inbox_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    category TEXT NOT NULL,
    item TEXT NOT NULL,
    summary TEXT NOT NULL,
    detail TEXT NOT NULL,
    push_notify INTEGER NOT NULL DEFAULT 0,
    resolved INTEGER NOT NULL DEFAULT 0,
    resolution TEXT,
    created_at REAL NOT NULL,
    resolved_at REAL
);

CREATE TABLE IF NOT EXISTS piql_shares (
    run_id TEXT PRIMARY KEY,
    status TEXT NOT NULL,
    result_id TEXT,
    page_url TEXT,
    error TEXT,
    shared_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS metrics_ledger (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    item TEXT NOT NULL,
    outcome TEXT NOT NULL,
    first_pass INTEGER NOT NULL,
    spec_to_land_min REAL,
    gate_wait_min REAL,
    score_loc_delta INTEGER NOT NULL DEFAULT 0,
    rust_loc_delta INTEGER NOT NULL DEFAULT 0,
    is_score_gap INTEGER NOT NULL DEFAULT 0,
    canary_epoch_sha TEXT,
    recorded_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS canary_epochs (
    epoch_sha TEXT PRIMARY KEY,
    remaining_runs INTEGER NOT NULL,
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS learning_periods (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    reason TEXT NOT NULL,
    started_at REAL NOT NULL UNIQUE
);
INSERT OR IGNORE INTO learning_periods (id, name, reason, started_at)
VALUES (1, 'Earlier methodology', 'Records before the first explicit learning period.', 0.0);

CREATE TABLE IF NOT EXISTS bandit_posteriors (
    arm_key TEXT PRIMARY KEY,
    task_class TEXT NOT NULL,
    model TEXT NOT NULL,
    effort TEXT NOT NULL,
    pool TEXT NOT NULL,
    tier INTEGER NOT NULL,
    alpha REAL NOT NULL,
    beta REAL NOT NULL,
    observations INTEGER NOT NULL,
    ewma_quota_pct REAL NOT NULL,
    ewma_wall_min REAL NOT NULL,
    ewma_cost_usd REAL NOT NULL DEFAULT 0.25,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS host_samples (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    host_id TEXT NOT NULL,
    label TEXT NOT NULL DEFAULT '',
    hostname TEXT NOT NULL,
    sampled_at REAL NOT NULL,
    reachable INTEGER NOT NULL DEFAULT 1,
    cpus INTEGER NOT NULL DEFAULT 1,
    cpu_pct REAL NOT NULL DEFAULT 0.0,
    load_1m REAL NOT NULL DEFAULT 0.0,
    mem_total_gib REAL NOT NULL DEFAULT 0.0,
    mem_used_gib REAL NOT NULL DEFAULT 0.0,
    mem_pct REAL NOT NULL DEFAULT 0.0,
    disk_total_gib REAL NOT NULL DEFAULT 0.0,
    disk_free_gib REAL NOT NULL DEFAULT 0.0,
    disk_pct REAL NOT NULL DEFAULT 0.0
);
CREATE INDEX IF NOT EXISTS idx_host_samples_host_ts ON host_samples (host_id, sampled_at);

CREATE TABLE IF NOT EXISTS plan_releases (
    release_id TEXT PRIMARY KEY,
    rank_order INTEGER NOT NULL,
    title TEXT NOT NULL,
    what_someone_can_do TEXT NOT NULL DEFAULT '',
    status_summary TEXT NOT NULL DEFAULT '',
    section_prose TEXT NOT NULL DEFAULT '',
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS plan_batches (
    batch_id TEXT PRIMARY KEY,
    release_id TEXT NOT NULL,
    outcome TEXT NOT NULL,
    depends_on_json TEXT NOT NULL DEFAULT '[]',
    state TEXT NOT NULL,
    remaining_low INTEGER NOT NULL DEFAULT 0,
    remaining_high INTEGER NOT NULL DEFAULT 0,
    confidence TEXT NOT NULL DEFAULT '',
    raw_row TEXT NOT NULL DEFAULT '',
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS plan_items (
    item_id TEXT PRIMARY KEY,
    batch_id TEXT NOT NULL,
    release_id TEXT NOT NULL,
    change_summary TEXT NOT NULL,
    owner_cell TEXT NOT NULL,
    depends_on_json TEXT NOT NULL DEFAULT '[]',
    done_when TEXT NOT NULL,
    state TEXT NOT NULL,
    remaining_low INTEGER NOT NULL DEFAULT 0,
    remaining_high INTEGER NOT NULL DEFAULT 0,
    confidence TEXT NOT NULL DEFAULT '',
    difficulty TEXT NOT NULL DEFAULT '',
    role TEXT NOT NULL DEFAULT '',
    routing_reason TEXT NOT NULL DEFAULT '',
    plan_review_cell TEXT NOT NULL DEFAULT '',
    blocked_reason TEXT NOT NULL DEFAULT '',
    raw_row TEXT NOT NULL DEFAULT '',
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_plan_items_rel_batch ON plan_items (release_id, batch_id);

CREATE TABLE IF NOT EXISTS debt_items (
    debt_id TEXT PRIMARY KEY,
    kind TEXT NOT NULL DEFAULT 'table',
    area TEXT NOT NULL DEFAULT '',
    evidence TEXT NOT NULL DEFAULT '',
    impact TEXT NOT NULL DEFAULT '',
    status_cell TEXT NOT NULL DEFAULT '',
    closure_note TEXT NOT NULL DEFAULT '',
    is_closed INTEGER NOT NULL DEFAULT 0,
    owner_items_json TEXT NOT NULL DEFAULT '[]',
    raw_entry TEXT NOT NULL DEFAULT '',
    line_no INTEGER NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_debt_items_closed ON debt_items (is_closed, line_no);

CREATE TABLE IF NOT EXISTS plan_obligations (
    obligation_id TEXT PRIMARY KEY,
    release_id TEXT NOT NULL DEFAULT '',
    destination TEXT NOT NULL DEFAULT '',
    payload_json TEXT NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS imported_plan_reviews (
    stem TEXT PRIMARY KEY,
    item_ids_json TEXT NOT NULL DEFAULT '[]',
    reviewer TEXT NOT NULL DEFAULT '',
    base_sha TEXT NOT NULL DEFAULT '',
    verdict TEXT NOT NULL DEFAULT '',
    allowed_languages TEXT NOT NULL DEFAULT '',
    sha256 TEXT NOT NULL,
    markdown_text TEXT NOT NULL,
    imported_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS plan_source_snapshots (
    doc_key TEXT PRIMARY KEY,
    sha256 TEXT NOT NULL,
    line_count INTEGER NOT NULL,
    content_text TEXT NOT NULL,
    imported_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS push_decision_deliveries (
    endpoint TEXT NOT NULL,
    event_id INTEGER NOT NULL,
    failures INTEGER NOT NULL DEFAULT 0,
    completed INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (endpoint, event_id)
);

CREATE TABLE IF NOT EXISTS push_subscriptions (
    endpoint TEXT PRIMARY KEY,
    p256dh TEXT NOT NULL,
    auth TEXT NOT NULL,
    last_landing_id INTEGER NOT NULL,
    last_needs_you_id INTEGER,
    needs_you_failures INTEGER NOT NULL DEFAULT 0,
    failures INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL
);
"""


_MELODY_BATCH_ITEM_RE = re.compile(r"^(R\d+-\d+)\.\d+$")


def derive_item_group(
    item: str,
    group_id: str | None = None,
    group_title: str | None = None,
) -> tuple[str, str]:
    """Resolve `(group_id, group_title)` for hierarchical Epic/Batch views."""
    cleaned_gid = (group_id or "").strip()
    cleaned_title = (group_title or "").strip()
    if cleaned_gid:
        return (cleaned_gid, cleaned_title or cleaned_gid)
    m = _MELODY_BATCH_ITEM_RE.match(item.strip())
    if m:
        batch = m.group(1)
        return (batch, cleaned_title or f"Batch {batch}")
    return ("standalone", "Standalone Items")

_COLUMN_MIGRATIONS: tuple[tuple[str, str, str], ...] = (
    ("inbox_events", "proxy_decision_id", "INTEGER"),
    ("push_subscriptions", "last_needs_you_id", "INTEGER"),
    ("push_subscriptions", "needs_you_start_id", "INTEGER"),
    ("push_subscriptions", "needs_you_failures", "INTEGER NOT NULL DEFAULT 0"),
    ("work_items", "estimated_hours", "REAL NOT NULL DEFAULT 1.0"),
    ("work_items", "review_verdict", "TEXT"),
    ("work_items", "review_reason", "TEXT"),
    ("work_items", "pipeline_stage", "TEXT NOT NULL DEFAULT 'build'"),
    ("work_items", "design_text", "TEXT"),
    ("work_items", "design_sha256", "TEXT"),
    ("work_items", "design_approved_by", "TEXT"),
    ("work_items", "group_id", "TEXT"),
    ("work_items", "group_title", "TEXT"),
    ("work_items", "human_summary", "TEXT"),
    ("work_items", "hold_landing", "INTEGER NOT NULL DEFAULT 0"),
    ("work_items", "requires_landed_dependencies", "INTEGER NOT NULL DEFAULT 0"),
    ("work_items", "depends_on_json", "TEXT NOT NULL DEFAULT '[]'"),
    ("work_items", "atomic_group", "TEXT"),
    ("runs", "stage", "TEXT NOT NULL DEFAULT 'build'"),
    ("runs", "task_class", "TEXT"),
    ("runs", "routing_mode", "TEXT"),
    ("runs", "cli_model", "TEXT"),
    ("runs", "model", "TEXT"),
    ("runs", "effort", "TEXT"),
    ("runs", "pool", "TEXT"),
    ("runs", "base_sha", "TEXT"),
    ("runs", "head_sha", "TEXT"),
    ("runs", "current_phase", "TEXT"),
    ("runs", "last_heartbeat_at", "REAL"),
    ("runs", "pc_job_id", "TEXT"),
    ("runs", "log_path", "TEXT"),
    ("runs", "quota_before_pct", "REAL"),
    ("runs", "quota_after_pct", "REAL"),
    ("runs", "quota_delta_pct", "REAL"),
    ("runs", "changed_files_count", "INTEGER"),
    ("runs", "changed_crates_count", "INTEGER"),
    ("runs", "failure_class", "TEXT"),
    ("reviews", "review_base_sha", "TEXT"),
    ("reviews", "review_head_sha", "TEXT"),
    ("reviews", "stage", "TEXT NOT NULL DEFAULT 'diff_review'"),
    ("reviews", "reviewer_effort", "TEXT NOT NULL DEFAULT 'high'"),
    ("runs", "input_tokens", "INTEGER NOT NULL DEFAULT 0"),
    ("runs", "cached_tokens", "INTEGER NOT NULL DEFAULT 0"),
    ("runs", "cache_write_tokens", "INTEGER NOT NULL DEFAULT 0"),
    ("runs", "output_tokens", "INTEGER NOT NULL DEFAULT 0"),
    ("runs", "est_cost_usd", "REAL NOT NULL DEFAULT 0.0"),
    ("reviews", "input_tokens", "INTEGER NOT NULL DEFAULT 0"),
    ("reviews", "cached_tokens", "INTEGER NOT NULL DEFAULT 0"),
    ("reviews", "output_tokens", "INTEGER NOT NULL DEFAULT 0"),
    ("reviews", "est_cost_usd", "REAL NOT NULL DEFAULT 0.0"),
    ("chair_rulings", "chair_effort", "TEXT NOT NULL DEFAULT 'high'"),
    ("chair_rulings", "supersedes_json", "TEXT NOT NULL DEFAULT '[]'"),
    ("chair_rulings", "input_tokens", "INTEGER NOT NULL DEFAULT 0"),
    ("chair_rulings", "cached_tokens", "INTEGER NOT NULL DEFAULT 0"),
    ("chair_rulings", "output_tokens", "INTEGER NOT NULL DEFAULT 0"),
    ("chair_rulings", "est_cost_usd", "REAL NOT NULL DEFAULT 0.0"),
    # Legacy Codex costs have no invocation provenance.
    ("runs", "cost_reliable", "INTEGER NOT NULL DEFAULT 0"),
    ("reviews", "cost_reliable", "INTEGER NOT NULL DEFAULT 0"),
    ("chair_rulings", "cost_reliable", "INTEGER NOT NULL DEFAULT 0"),
    ("role_arm_outcomes", "cost_reliable", "INTEGER NOT NULL DEFAULT 0"),
    ("steward_actions", "cost_reliable", "INTEGER NOT NULL DEFAULT 0"),
    ("bandit_posteriors", "ewma_cost_usd", "REAL NOT NULL DEFAULT 0.25"),
    # The moment an approved spec last differed from the one approved before it (see _SPEC_CHANGE_TRIGGERS).
    ("work_items", "spec_changed_at", "REAL"),
    ("work_items", "approved_spec_sha256", "TEXT"),
    ("proxy_decisions", "overridden_at", "REAL"),
    ("proxy_decisions", "target_items_json", "TEXT"),
    # NULL identifies decisions recorded before explicit, generation-bound resume instructions.
    ("proxy_decisions", "resume_pauses_json", "TEXT"),
)

# Every writer that seals or reseals a spec (attach_spec, approve_spec, reviewed handoffs, gap recovery and
# flat patch amendments) sets `updated_at` in the same UPDATE, so one trigger stamps them all. A changed
# approved spec is the only spec event that may clear a recovery stop; re-approving the same text, or
# attaching an unapproved draft, is not.
_SPEC_CHANGE_TRIGGERS: tuple[str, ...] = (
    """CREATE TRIGGER IF NOT EXISTS work_items_remember_approved_spec
       AFTER UPDATE OF spec_sha256, spec_approved_by ON work_items
       WHEN NEW.spec_approved_by IS NULL AND OLD.spec_approved_by IS NOT NULL
            AND OLD.approved_spec_sha256 IS NULL AND OLD.spec_sha256 IS NOT NULL
       BEGIN
           UPDATE work_items SET approved_spec_sha256 = OLD.spec_sha256 WHERE item = NEW.item;
       END""",
    """CREATE TRIGGER IF NOT EXISTS work_items_stamp_spec_change
       AFTER UPDATE OF spec_sha256, spec_approved_by ON work_items
       WHEN NEW.spec_approved_by IS NOT NULL AND NEW.spec_sha256 IS NOT NULL
            AND NEW.spec_sha256 IS NOT COALESCE(
                OLD.approved_spec_sha256, CASE WHEN OLD.spec_approved_by IS NOT NULL THEN OLD.spec_sha256 END)
       BEGIN
           UPDATE work_items SET spec_changed_at = NEW.updated_at, approved_spec_sha256 = NEW.spec_sha256
           WHERE item = NEW.item;
       END""",
)

# A recovery stop is recognized from the recorded decision text. It must forbid further repair or retry
# of the current approach; `incremental` repair needs no further qualifier, a bare retry must be scoped to
# the unchanged approach or to a pending amendment/replacement.
_RECOVERY_ACTION_RE = re.compile(
    r"incremental\s+(?:repair|patch|fix)\w*"
    r"|(?:further|more|another|additional|repeated|continued)\s+(?:[\w-]+\s+){0,2}?"
    r"(?:repairs?|patch(?:es|ing)?|fix(?:es|ing)?|retr(?:y|ies|ying)|attempts?|re-?runs?|rounds?|revisions?)"
    r"|\bretr(?:y|ies|ying)\b|\bre-?runs?\b"
)
_RECOVERY_PROHIBITION_RE = re.compile(
    r"\b(?:do not|don't|must not|should not|shall not|may not|cannot|can't|never|stop(?:s|ped|ping)?"
    r"|halt(?:s|ed|ing)?|cease(?:s|d)?|freeze|frozen"
    r"|prohibit(?:s|ed|ing)?|forbid(?:s|den|ding)?|disallow(?:s|ed|ing)?|block(?:s|ed|ing)?|suspend(?:s|ed|ing)?"
    r"|no (?:further|more|another|additional|incremental)|not (?:allowed|authori[sz]ed|permitted|to))\b"
)
_RECOVERY_SCOPE_RE = re.compile(
    r"\b(?:until|unless|before)\b[^.;!?]{0,120}?\b(?:amend\w*|replac\w*|re-?plan\w*|redesign\w*"
    r"|new (?:approved )?(?:spec|plan)|revised (?:spec|plan)|approved (?:spec|plan))"
    r"|\b(?:under|on|with|using) (?:the |this |that )?(?:current|existing|unchanged|same|installed|present|failed)"
    r" (?:flat )?(?:plan|approach|spec|design|strategy)\b"
    r"|\bunchanged (?:flat )?(?:plan|approach|spec)\b"
)


def prohibits_recovery(text: str | None) -> bool:
    """True when a recorded owner/Proxy decision forbids more repair or retry of the current approach."""
    clean = " ".join((text or "").lower().replace("\u2019", "'").split())
    scoped = _RECOVERY_SCOPE_RE.search(clean) is not None
    return any(
        _RECOVERY_ACTION_RE.search(sentence) and _RECOVERY_PROHIBITION_RE.search(sentence)
        and (scoped or "incremental" in sentence)
        for sentence in re.split(r"(?<=[.;!?])\s+", clean)
    )


def _mentions_item(text: str | None, name: str) -> bool:
    return re.search(rf"(?<![\w.-])(?:{re.escape(name)})(?![\w-]|\.\w)", text or "", re.IGNORECASE) is not None


def proxy_item_ids(value: Any) -> tuple[str, ...]:
    """Normalize optional JSON lists without silently accepting a partial instruction."""
    if value is None:
        return ()
    if not isinstance(value, list) or any(not isinstance(t, str) or t.strip() in {"", "_fleet"} for t in value):
        raise ValueError("expected an array of exact work item IDs")
    return tuple(t.strip() for t in value)


@dataclass(frozen=True)
class RecoveryStop:
    """An active prohibition on renewing the unchanged failed approach of one item."""

    kind: str  # "owner_decision" | "retrospective"
    source: str
    since: float
    reason: str

    def __str__(self) -> str:
        return self.reason


_ITEM_ANCESTOR_SCOPES = """WITH RECURSIVE scopes(name) AS (
    VALUES (?)
    UNION SELECT s.parent FROM retrospective_slices s JOIN scopes ON s.item=scopes.name
    UNION SELECT f.target FROM flat_split_patches f JOIN scopes ON f.item=scopes.name
) """


@dataclass(frozen=True)
class LandingReviewCheck:
    run_id: str | None
    review: dict[str, Any] | None
    refusal: str = ""
    missing: tuple[str, ...] = ()

    @property
    def recoverable(self) -> bool:
        return self.refusal == MISSING_REVIEW_IDENTITY

    def detail(self) -> str:
        review_id = self.review["id"] if self.review else None
        fields = ", ".join(self.missing) or "none"
        return f"{self.refusal}, run={self.run_id}, review_id={review_id}, missing={fields}"


@dataclass(frozen=True)
class WorkItemRow:
    item: str
    title: str
    tier: int
    task_class: str
    requires_spec: bool
    on_milestone: bool
    status: str
    spec_text: str | None
    spec_sha256: str | None
    allowed_languages: tuple[str, ...]
    spec_approved_by: str | None
    spec_approved_at: float | None
    round_count: int
    max_rounds: int
    cap_lifted: bool
    consecutive_failures: int
    last_failure_sig: str | None
    diagnosis_note: str | None
    park_reason: str | None
    branch_ref: str | None
    head_sha: str | None
    estimated_hours: float = 1.0
    review_verdict: str | None = None
    review_reason: str | None = None
    pipeline_stage: str = "build"
    design_text: str | None = None
    design_sha256: str | None = None
    design_approved_by: str | None = None
    group_id: str | None = None
    group_title: str | None = None
    human_summary: str | None = None
    hold_landing: bool = False
    requires_landed_dependencies: bool = False
    depends_on: tuple[str, ...] = ()
    atomic_group: str | None = None
    updated_at: float = 0.0
    repeated_split: bool = False
    spec_changed_at: float | None = None

    @property
    def routing_level(self) -> int:
        if self.repeated_split:
            return STRONGEST
        return work_level(self.task_class, title=self.title,
                          spec_text=self.spec_text or "", design_text=self.design_text or "")


# The retrospective recurrence count is fleet-wide. Require an earlier round
# on this exact seal, then a split decision for the same upheld defect.
_ITEM_SELECT = """
SELECT w.*, EXISTS (
    SELECT 1 FROM retrospectives t
    JOIN chair_rulings c ON c.run_id=t.run_id AND c.item=t.item
    WHERE t.item=w.item AND c.spec_sha256=w.spec_sha256
      AND c.stage='diff_review' AND c.final_verdict='reject'
      AND t.failure_class GLOB 'review_reject:*'
      AND t.status='concluded' AND t.root_cause_class IN ('item_code','spec_too_large')
      AND t.disposition IN ('item_fix','split_item')
    GROUP BY t.pattern_key
    HAVING MIN(t.round_number) < MAX(CASE WHEN t.disposition='split_item' THEN t.round_number END)
) AS repeated_split
FROM work_items w
"""


SCHEMA_SQL += """
CREATE TABLE IF NOT EXISTS push_attempts (
 id INTEGER PRIMARY KEY AUTOINCREMENT, stream TEXT NOT NULL, event_id INTEGER NOT NULL,
 subscription_hash TEXT NOT NULL, attempted_at REAL NOT NULL, http_status INTEGER NOT NULL,
 error TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS push_attempts_delivery ON push_attempts(stream,event_id,subscription_hash,id);
"""

SCHEMA_SQL += """
CREATE TABLE IF NOT EXISTS completion_handoffs (
 item TEXT PRIMARY KEY, spec_sha TEXT NOT NULL, head_sha TEXT NOT NULL, design_sha TEXT NOT NULL,
 outcome TEXT NOT NULL, next_item TEXT, next_spec_sha TEXT, event_id INTEGER, evidence TEXT NOT NULL,
 updated_at REAL NOT NULL
);
"""


class _StoreConnection(sqlite3.Connection):
    defer_transaction_exit = False

    def __exit__(self, exc_type, exc_value, traceback):
        # Review publication commits the verdict and the run transition together.
        if self.defer_transaction_exit:
            return False
        return super().__exit__(exc_type, exc_value, traceback)


class FactoryStore:
    """Transactional SQLite store for all factory state."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.db_path), timeout=30.0, factory=_StoreConnection)
        self._conn.row_factory = sqlite3.Row
        from .development_plans import SCHEMA as DEVELOPMENT_PLAN_SCHEMA
        from .retrospective import SCHEMA as RETROSPECTIVE_SCHEMA
        from .retrospective_split import SCHEMA as RETROSPECTIVE_SPLIT_SCHEMA, VIEWS as RETROSPECTIVE_SPLIT_VIEWS
        from .self_repair import SELF_REPAIR_SCHEMA
        from .sleep_mode import SLEEP_SCHEMA
        self._conn.executescript(
            SCHEMA_SQL + DEVELOPMENT_PLAN_SCHEMA + RETROSPECTIVE_SCHEMA + RETROSPECTIVE_SPLIT_SCHEMA
            + SELF_REPAIR_SCHEMA + SLEEP_SCHEMA
        )
        if self._conn.execute(
            "SELECT 1 FROM sqlite_master WHERE name='active_retrospective_slices' "
            "AND sql NOT LIKE '%flat_split_patch_replacements%'"
        ).fetchone():
            # A database from before sibling replacement still has views that keep a replaced patch in the chain.
            self._conn.executescript(
                "BEGIN IMMEDIATE; DROP VIEW IF EXISTS split_completion_slices; "
                "DROP VIEW IF EXISTS active_retrospective_slices;" + RETROSPECTIVE_SPLIT_VIEWS + "COMMIT;"
            )
        self._migrate_columns()
        self._conn.commit()

    @contextmanager
    def _immediate_tx(self):
        """Own a write transaction, or join the one a caller (e.g. `review_application`) already holds."""
        with self._conn:
            if not self._conn.in_transaction:
                self._conn.execute("BEGIN IMMEDIATE")
            yield

    def recovery_stop(self, item: str) -> RecoveryStop | None:
        """Return the active stop forbidding another attempt on `item`'s unchanged failed approach, or None.

        A stop comes from an applicable owner/Proxy decision forbidding repair until an approved change,
        or from the item's newest Retrospective with a `split_item` disposition.
        A stop at time `since` clears only for work recorded strictly after `since`: a changed approved spec
        (`spec_changed_at`), a reviewed flat patch revision, or an installed replacement. A decision also ends
        once its status is no longer active (deferred, superseded) or the owner's override lifts it.
        Callers inside a write transaction see it consistently with their own writes.
        """
        if self._conn.execute("SELECT 1 FROM work_items WHERE item=?", (item,)).fetchone() is None:
            return None
        # Enforce every applicable prohibition, including rulings older than the prompt history limit.
        for decision, matched_scopes in reversed(list(self._applicable_proxy_decisions(item))):
            overridden = decision["status"] == "overridden_by_doug"
            if not prohibits_recovery(decision["doug_override"] if overridden else decision["decision_made"]):
                continue
            since = float((decision["overridden_at"] if overridden else None) or decision["created_at"])
            if self._recovery_cleared_after(item, since, None) or (
                matched_scopes and all(self._recovery_cleared_after(scope, since, scope) for scope in matched_scopes)
            ):
                continue
            who = "Owner override of Proxy" if overridden else "Proxy"
            return RecoveryStop(
                "owner_decision", f"proxy_decision:{decision['id']}", since,
                f"{who} decision #{decision['id']} forbids further incremental repair or retry of the unchanged "
                f"approach until an approved amendment or replacement lands")
        retro = self._conn.execute(
            "SELECT t.retro_id, t.pattern_key, t.disposition, t.created_at, u.head_sha AS run_head, "
            "u.started_at AS run_started FROM retrospectives t LEFT JOIN runs u ON u.run_id=t.run_id "
            "WHERE t.item=? ORDER BY t.created_at DESC, t.rowid DESC LIMIT 1", (item,)).fetchone()
        if retro is None or retro["disposition"] != "split_item":
            return None
        # A late diagnosis of a failure that an installed reviewed revision already answers stays advisory.
        if retro["run_head"] and self._conn.execute(
            "SELECT 1 FROM flat_split_patch_revisions WHERE item=? AND rejected_head=? AND installed_at>?",
            (item, retro["run_head"], float(retro["run_started"] or 0.0)),
        ).fetchone():
            return None
        since = float(retro["created_at"])
        if self._recovery_cleared_after(item, since, None):
            return None
        return RecoveryStop(
            "retrospective", f"retrospective:{retro['retro_id']}", since,
            f"Retrospective {retro['retro_id']} ({retro['pattern_key']}) stopped retries with split_item and no "
            f"reviewed replacement, amendment or approved changed spec has been recorded since")

    def _recovery_cleared_after(self, item: str, since: float, plan_target: str | None) -> bool:
        """Evidence of a changed approach recorded strictly after `since` (never inferred from older state)."""
        run = self._conn.execute
        return any((
            run("SELECT 1 FROM work_items WHERE item=? AND spec_approved_by IS NOT NULL AND spec_changed_at>?",
                (item, since)).fetchone(),
            run("SELECT 1 FROM flat_split_patch_revisions WHERE item=? AND installed_at>?", (item, since)).fetchone(),
            plan_target and run(
                "SELECT 1 FROM flat_split_patch_revisions r JOIN flat_split_patches f ON f.item=r.item "
                "WHERE f.target=? AND r.installed_at>?", (plan_target, since)).fetchone(),
            run("SELECT 1 FROM retrospective_slices s JOIN work_items w ON w.item=s.item WHERE s.parent=? "
                "AND w.created_at>? AND s.item NOT IN (SELECT item FROM split_completion_repairs)",
                (item, since)).fetchone(),
            run("SELECT 1 FROM flat_split_patches f JOIN work_items w ON w.item=f.item "
                "WHERE f.target=? AND w.created_at>?", (item, since)).fetchone(),
        ))

    @contextmanager
    def provisional_writes(self):
        """A savepoint in the caller's write transaction; calling the yielded function discards its writes."""
        def discard() -> None:
            self._conn.execute("ROLLBACK TO provisional_writes")

        self._conn.execute("SAVEPOINT provisional_writes")
        try:
            yield discard
        except BaseException:
            discard()
            raise
        finally:
            self._conn.execute("RELEASE provisional_writes")

    @contextmanager
    def review_application(self):
        """One immediate write transaction that nested store writes join instead of committing."""
        with self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            self._conn.defer_transaction_exit = True
            try:
                yield
            finally:
                self._conn.defer_transaction_exit = False

    def _migrate_columns(self) -> None:
        existing_by_table: dict[str, set[str]] = {}
        for table, col, ddl in _COLUMN_MIGRATIONS:
            cols = existing_by_table.get(table)
            if cols is None:
                rows = self._conn.execute(f"PRAGMA table_info({table})").fetchall()
                cols = {str(r["name"]) for r in rows}
                existing_by_table[table] = cols
            if col not in cols:
                self._conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")
                cols.add(col)
        for trigger in _SPEC_CHANGE_TRIGGERS:
            self._conn.execute(trigger)
        # A subscription without a needs-you cursor (pre-existing at deploy) starts after the newest event,
        # so old unresolved needs-you rows are never pushed.
        self._conn.execute(
            "UPDATE push_subscriptions SET last_needs_you_id = (SELECT COALESCE(MAX(id), 0) FROM inbox_events) "
            "WHERE last_needs_you_id IS NULL"
        )
        if "ewma_cost_usd" in existing_by_table.get("bandit_posteriors", set()):
            self._conn.execute(
                "UPDATE bandit_posteriors SET ewma_cost_usd = COALESCE(ewma_cost_usd, 0.25)"
            )
        self._conn.execute("""INSERT OR IGNORE INTO push_decision_deliveries(endpoint,event_id,failures,completed)
            SELECT endpoint,last_needs_you_id+1,needs_you_failures,0 FROM push_subscriptions
            WHERE needs_you_start_id IS NULL AND needs_you_failures>0""")
        self._conn.execute("UPDATE push_subscriptions SET needs_you_start_id=last_needs_you_id WHERE needs_you_start_id IS NULL")
        # Legacy questions can be linked only when the original pair is unambiguous.
        self._conn.execute("""
            UPDATE inbox_events SET proxy_decision_id = (
                SELECT p.id FROM proxy_decisions p
                WHERE p.item=inbox_events.item AND p.decision_made=inbox_events.summary
                  AND p.created_at=inbox_events.created_at)
            WHERE category='needs_you' AND proxy_decision_id IS NULL
              AND (SELECT COUNT(*) FROM proxy_decisions p
                   WHERE p.item=inbox_events.item AND p.decision_made=inbox_events.summary
                     AND p.created_at=inbox_events.created_at)=1
              AND (SELECT COUNT(*) FROM inbox_events e
                   WHERE e.item=inbox_events.item AND e.summary=inbox_events.summary
                     AND e.created_at=inbox_events.created_at AND e.category='needs_you')=1
        """)
        self._record_gap_directions()
        # Also cover installations that already have the nullable columns.
        for item in self.list_items(status="ready_to_land"):
            self.audit_landing_review_tx(item, now=time.time())

    def _record_gap_directions(self, *, now: float | None = None) -> None:
        """Copy each Doug override of a gap-recovery Proxy decision into that gap's append-only
        'direction' events once (idempotent; also backfills overrides recorded before this existed)."""
        rows = self._conn.execute(
            """SELECT id, run_id, doug_override, created_at FROM proxy_decisions
               WHERE source_role='gap_recovery' AND status='overridden_by_doug'
               AND COALESCE(doug_override,'') != '' ORDER BY id"""
        ).fetchall()
        for row in rows:
            match = re.fullmatch(r"gap-recovery-(\d+)-r(\d+)", str(row["run_id"] or ""))
            if not match:
                continue
            gap_id, revision = int(match.group(1)), int(match.group(2))
            seen = self._conn.execute(
                """SELECT payload FROM gap_recovery_events WHERE gap_id=? AND stage='direction'
                   AND json_extract(payload,'$.proxy_decision_id')=? ORDER BY id DESC LIMIT 1""",
                (gap_id, row["id"]),
            ).fetchone()
            if seen and json.loads(seen["payload"]).get("text") == row["doug_override"]:
                continue
            self._conn.execute(
                "INSERT INTO gap_recovery_events(gap_id,revision,stage,payload,created_at) VALUES(?,?,?,?,?)",
                (gap_id, revision, "direction",
                 json.dumps({"source": "doug", "proxy_decision_id": row["id"], "text": row["doug_override"]}),
                 row["created_at"] if now is None else now),
            )
            self._conn.execute(
                """UPDATE gap_recoveries SET status='draft', feedback=?, proxy_receipt=NULL,
                   review_receipt=NULL, lease_token=NULL, lease_until=0, retry_at=0,
                   revision=revision+1, updated_at=? WHERE gap_id=?
                   AND status NOT IN ('dispatched','superseded','cancelled')""",
                (f"Doug's recorded direction: {row['doug_override']}",
                 time.time() if now is None else now, gap_id))

    def close(self) -> None:
        self._conn.close()

    def set_flag(self, key: str, value: str, *, now: float | None = None) -> None:
        ts = time.time() if now is None else now
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO factory_flags (key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
                """,
                (key, value, ts),
            )

    def get_flag(self, key: str, default: str = "") -> str:
        row = self._conn.execute(
            "SELECT value FROM factory_flags WHERE key = ?",
            (key,),
        ).fetchone()
        return str(row["value"]) if row else default

    def record_model_cooldown(
        self,
        pool: str,
        model: str,
        cooldown_sec: float,
        *,
        now: float | None = None,
    ) -> float:
        """Persist a temporary per-`pool:model` 429 cooldown expiry timestamp in `factory_flags`."""
        ts = time.time() if now is None else float(now)
        raw = self.get_flag("model_cooldowns", "{}")
        try:
            parsed = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            parsed = {}
        active: dict[str, float] = {
            str(k): float(v)
            for k, v in (parsed.items() if isinstance(parsed, dict) else ())
            if isinstance(v, (int, float)) and float(v) > ts
        }
        key = f"{pool}:{model}"
        expires_at = max(float(active.get(key) or 0.0), ts + max(60.0, float(cooldown_sec)))
        active[key] = expires_at
        self.set_flag("model_cooldowns", json.dumps(active, sort_keys=True), now=ts)
        return expires_at

    def active_model_cooldowns(self, *, now: float | None = None) -> set[str]:
        """Return `{pool:model}` entries whose 429 cooldown has not yet expired."""
        ts = time.time() if now is None else float(now)
        raw = self.get_flag("model_cooldowns", "{}")
        try:
            parsed = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            return set()
        if not isinstance(parsed, dict):
            return set()
        return {
            str(k)
            for k, v in parsed.items()
            if isinstance(v, (int, float)) and float(v) > ts
        }

    def prune_refilled_pool_cooldowns(
        self,
        quotas: dict[str, Any],
        *,
        min_remaining_sec: float = 3600.0,
        min_5h_pct: float = 25.0,
        min_weekly_pct: float = 15.0,
        now: float | None = None,
    ) -> list[str]:
        """Clear stale multi-hour quota cooldowns once live pool quota has refilled above reserve."""
        ts = time.time() if now is None else float(now)
        raw = self.get_flag("model_cooldowns", "{}")
        try:
            parsed = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            return []
        if not isinstance(parsed, dict) or not parsed:
            return []
        kept: dict[str, float] = {}
        cleared: list[str] = []
        changed = False
        for k, v in parsed.items():
            if not isinstance(v, (int, float)) or float(v) <= ts:
                changed = True
                continue
            exp = float(v)
            pool = str(k).split(":", 1)[0]
            q = quotas.get(pool)
            rem_5h = getattr(q, "remaining_pct", None) if q is not None else None
            rem_wk = getattr(q, "weekly_remaining_pct", None) if q is not None else None
            if (
                (exp - ts) > min_remaining_sec
                and rem_5h is not None
                and float(rem_5h) >= min_5h_pct
                and (rem_wk is None or float(rem_wk) >= min_weekly_pct)
            ):
                cleared.append(str(k))
                changed = True
                continue
            kept[str(k)] = exp
        if changed:
            self.set_flag("model_cooldowns", json.dumps(kept, sort_keys=True), now=ts)
        return cleared

    def upsert_item(
        self,
        item: str,
        title: str,
        *,
        tier: int = 2,
        task_class: str = "standard",
        pipeline_stage: str = "build",
        requires_spec: bool = True,
        on_milestone: bool = False,
        estimated_hours: float = 1.0,
        max_rounds: int = 4,
        group_id: str | None = None,
        group_title: str | None = None,
        human_summary: str | None = None,
        hold_landing: bool | None = None,
        now: float | None = None,
    ) -> None:
        ts = time.time() if now is None else now
        resolved_class = (
            classify_melody_task(title=title, stage=pipeline_stage)
            if pipeline_stage != "build" and task_class == "standard"
            else task_class
        )
        with self._immediate_tx():
            if hold_landing is False:
                current = self.get_item(item)
                if current and current.hold_landing:
                    self.audit_landing_review_tx(current, now=ts)
            self._conn.execute(
                """
                INSERT INTO work_items (
                    item, title, tier, task_class, pipeline_stage, requires_spec, on_milestone,
                    estimated_hours, group_id, group_title, human_summary, hold_landing, status, max_rounds, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'queued', ?, ?, ?)
                ON CONFLICT(item) DO UPDATE SET
                    title = excluded.title,
                    tier = excluded.tier,
                    task_class = excluded.task_class,
                    pipeline_stage = excluded.pipeline_stage,
                    requires_spec = excluded.requires_spec,
                    on_milestone = excluded.on_milestone,
                    estimated_hours = excluded.estimated_hours,
                    group_id = COALESCE(excluded.group_id, work_items.group_id),
                    group_title = COALESCE(excluded.group_title, work_items.group_title),
                    human_summary = COALESCE(excluded.human_summary, work_items.human_summary),
                    hold_landing = CASE WHEN ? IS NULL THEN work_items.hold_landing ELSE ? END,
                    updated_at = excluded.updated_at
                """,
                (
                    item,
                    title,
                    tier,
                    resolved_class,
                    pipeline_stage,
                    1 if requires_spec else 0,
                    1 if on_milestone else 0,
                    max(0.1, float(estimated_hours)),
                    group_id,
                    group_title,
                    human_summary,
                    1 if hold_landing else 0,
                    max_rounds,
                    ts,
                    ts,
                    None if hold_landing is None else (1 if hold_landing else 0),
                    0 if not hold_landing else 1,
                ),
            )

    def attach_spec(self, spec: AcceptanceSpec, *, now: float | None = None) -> None:
        ts = time.time() if now is None else now
        approved_at = ts if spec.is_approved else None
        existing = self.get_item(spec.item)
        if existing is None:
            raise KeyError(f"work item {spec.item!r} does not exist")
        # Seal Melody task_class before Round 1 (reusing design_text if present); never rewrite after Round 1.
        # Re-classify whenever revising a draft spec at round_count == 0.
        sealed_class = existing.task_class
        explicit_pre_spec = (
            existing.spec_text is None
            and existing.task_class not in {"", "standard", "single_module_rust"}
            and "melody_class:" not in spec.raw_text
        )
        if existing.round_count == 0 and not explicit_pre_spec:
            sealed_class = classify_melody_task(
                spec_text=spec.raw_text,
                design_text=existing.design_text,
                allowed_languages=spec.allowed_languages,
                stage=existing.pipeline_stage,
                title=existing.title,
            )
        with self._conn:
            repair = self._conn.execute(
                """SELECT s.spec_sha FROM split_completion_repairs r
                   JOIN retrospective_slices s ON s.item=r.item WHERE r.item=?""", (spec.item,),
            ).fetchone()
            if repair and spec.spec_sha256 != repair["spec_sha"]:
                raise ValueError(f"Approve the exact pinned split repair spec for {spec.item!r}")
            self._conn.execute(
                """
                UPDATE work_items
                SET spec_text = ?,
                    spec_sha256 = ?,
                    allowed_languages = ?,
                    spec_approved_by = ?,
                    spec_approved_at = COALESCE(spec_approved_at, ?),
                    task_class = ?,
                    updated_at = ?
                WHERE item = ?
                """,
                (
                    spec.raw_text,
                    spec.spec_sha256,
                    ",".join(spec.allowed_languages),
                    spec.approved_by,
                    approved_at,
                    sealed_class,
                    ts,
                    spec.item,
                ),
            )
            if not spec.is_approved and existing.pipeline_stage != "design":
                self._add_inbox_event_tx(
                    category="needs_you",
                    item=spec.item,
                    summary=f"Approve Acceptance Spec for {spec.item}",
                    detail=spec.raw_text,
                    push_notify=True,
                    now=ts,
                )

    def attach_design(
        self,
        item: str,
        raw_design_text: str,
        *,
        approved_by: str | None = None,
        reset_for_build: bool = False,
        now: float | None = None,
    ) -> str:
        """Attach an architectural/implementation design and classify build tier from design + spec.

        Under an active recovery stop a requested build reset only records the design: round, failures, status,
        stage, class and diagnosis note stay as they are.
        """
        ts = time.time() if now is None else now
        canon = canonicalize_spec_text(raw_design_text)
        d_sha = compute_spec_sha256(canon)
        approver = approved_by.strip() if approved_by and approved_by.strip() else None
        with self._immediate_tx():
            existing = self.get_item(item)
            if existing is None:
                raise KeyError(f"work item {item!r} does not exist")
            stopped = reset_for_build and self.recovery_stop(item) is not None
            reset = reset_for_build and not stopped
            effective_approver = approver or existing.design_approved_by
            next_stage = (
                "build"
                if existing.pipeline_stage == "design" and effective_approver and not stopped
                else existing.pipeline_stage
            )
            next_round = 0 if reset else existing.round_count
            next_failures = 0 if reset else existing.consecutive_failures
            next_status = "queued" if reset else existing.status
            sealed_class = existing.task_class
            if next_round == 0 and not stopped:
                sealed_class = classify_melody_task(
                    spec_text=existing.spec_text,
                    design_text=canon,
                    allowed_languages=existing.allowed_languages,
                    stage=next_stage,
                    title=existing.title,
                )
            self._conn.execute(
                """
                UPDATE work_items
                SET design_text = ?,
                    design_sha256 = ?,
                    design_approved_by = COALESCE(?, design_approved_by),
                    pipeline_stage = ?,
                    task_class = ?,
                    status = ?,
                    round_count = ?,
                    consecutive_failures = ?,
                    diagnosis_note = CASE WHEN ? THEN NULL ELSE diagnosis_note END,
                    updated_at = ?
                WHERE item = ?
                """,
                (
                    canon,
                    d_sha,
                    approver,
                    next_stage,
                    sealed_class,
                    next_status,
                    next_round,
                    next_failures,
                    1 if reset else 0,
                    ts,
                    item,
                ),
            )
            if not effective_approver:
                self._add_inbox_event_tx(
                    category="needs_you",
                    item=item,
                    summary=f"Approve Design for {item}",
                    detail=canon,
                    push_notify=True,
                    now=ts,
                )
            elif reset and existing.requires_spec and not existing.spec_approved_by:
                unresolved = self._conn.execute(
                    "SELECT 1 FROM inbox_events WHERE item = ? AND category = 'needs_you' AND resolved = 0 LIMIT 1",
                    (item,),
                ).fetchone()
                if unresolved is None:
                    self._add_inbox_event_tx(
                        category="needs_you",
                        item=item,
                        summary=f"Approve Acceptance Spec for {item}",
                        detail=existing.spec_text or "",
                        push_notify=True,
                        now=ts,
                    )
        return d_sha

    def approve_design(self, item: str, approved_by: str, *, now: float | None = None) -> None:
        if not approved_by.strip():
            raise ValueError("approved_by must be non-empty")
        row = self.get_item(item)
        if row is None or not row.design_text:
            raise KeyError(f"work item {item!r} has no attached design")
        self.attach_design(item, row.design_text, approved_by=approved_by, now=now)
        ts = time.time() if now is None else now
        with self._conn:
            self._conn.execute(
                """
                UPDATE inbox_events
                SET resolved = 1, resolution = ?, resolved_at = ?
                WHERE item = ? AND category = 'needs_you' AND summary LIKE 'Approve Design%' AND resolved = 0
                """,
                (f"approved:{approved_by.strip()}", ts, item),
            )

    def reclassify_items(
        self,
        *,
        classifier_fn: Any = classify_melody_task,
        now: float | None = None,
    ) -> list[dict[str, str]]:
        """Re-label stored items from `(design_text, spec_text, title)` when Melody classes evolve."""
        ts = time.time() if now is None else now
        changes: list[dict[str, str]] = []
        with self._conn:
            for row in self.list_items():
                new_cls = str(
                    classifier_fn(
                        spec_text=row.spec_text,
                        design_text=row.design_text,
                        allowed_languages=row.allowed_languages,
                        stage=row.pipeline_stage,
                        title=row.title,
                    )
                )
                if new_cls != row.task_class:
                    self._conn.execute(
                        "UPDATE work_items SET task_class = ?, updated_at = ? WHERE item = ?",
                        (new_cls, ts, row.item),
                    )
                    changes.append({"item": row.item, "old_class": row.task_class, "new_class": new_cls})
        return changes

    def approve_spec(self, item: str, approved_by: str, *, now: float | None = None) -> AcceptanceSpec:
        if not approved_by.strip():
            raise ValueError("approved_by must be non-empty")
        row = self.get_item(item)
        if row is None or not row.spec_text:
            raise KeyError(f"work item {item!r} has no draft Acceptance Spec")
        ts = time.time() if now is None else now
        if row.design_text and (not row.design_approved_by or str(row.design_approved_by).startswith("pre-screened:")):
            self.approve_design(item, approved_by, now=ts)
            row = self.get_item(item)
            assert row is not None
        spec = validate_acceptance_spec(row.spec_text, approved_by=approved_by, design_text=row.design_text)
        with self._conn:
            self._conn.execute(
                """
                UPDATE work_items
                SET spec_approved_by = ?, spec_approved_at = ?,
                    status = CASE WHEN status = 'paused_spec_feedback' THEN 'queued' ELSE status END,
                    park_reason = CASE WHEN status = 'paused_spec_feedback' THEN NULL ELSE park_reason END,
                    updated_at = ?
                WHERE item = ?
                """,
                (spec.approved_by, ts, ts, item),
            )
            self._conn.execute(
                """
                UPDATE inbox_events
                SET resolved = 1, resolution = ?, resolved_at = ?
                WHERE item = ? AND category = 'needs_you' AND resolved = 0
                """,
                (f"approved:{spec.approved_by}", ts, item),
            )
        return spec

    def mark_latest_succeeded_run_failed(
        self,
        item: str,
        failure_class: str,
        *,
        now: float | None = None,
    ) -> None:
        """Flip an item's latest `succeeded`/`plumbing_ready` run to `failed` when push-gate rejects it."""
        ts = time.time() if now is None else now
        with self._conn:
            row = self._conn.execute(
                """
                SELECT run_id FROM runs
                WHERE item = ? AND status IN ('succeeded', 'plumbing_ready')
                ORDER BY started_at DESC LIMIT 1
                """,
                (item,),
            ).fetchone()
            if row is not None:
                self._conn.execute(
                    """
                    UPDATE runs
                    SET status = 'failed', exit_code = 1, failure_class = ?, ended_at = COALESCE(ended_at, ?)
                    WHERE run_id = ?
                    """,
                    (failure_class, ts, str(row["run_id"])),
                )

    def comment_on_item(
        self,
        item: str,
        author: str,
        feedback: str,
        *,
        event_id: int | None = None,
        now: float | None = None,
    ) -> None:
        cleaned_author = author.strip() or "Doug"
        cleaned_feedback = feedback.strip()
        if not cleaned_feedback:
            raise ValueError("feedback must be non-empty")
        ts = time.time() if now is None else now
        note = f"feedback({cleaned_author}): {cleaned_feedback}"
        row = self.get_item(item)
        if row is None:
            if event_id is not None:
                self.resolve_inbox_event(event_id, note, now=ts)
                return
            raise KeyError(f"unknown work item {item!r}")
        if row.pipeline_stage != "design" and row.requires_spec and not row.spec_approved_by:
            next_status = "paused_spec_feedback"
            next_failures = row.consecutive_failures
            next_park_reason: str | None = note
        elif row.status in {"paused_escalated", "paused_diagnosis", "parked_for_doug"}:
            next_status = "queued"
            next_failures = 0
            next_park_reason = None
        else:
            next_status = row.status
            next_failures = row.consecutive_failures
            next_park_reason = note if row.status.startswith("paused") else row.park_reason
        with self._conn:
            self._conn.execute(
                """
                UPDATE work_items
                SET status = ?,
                    consecutive_failures = ?,
                    diagnosis_note = ?,
                    park_reason = ?,
                    updated_at = ?
                WHERE item = ?
                """,
                (next_status, next_failures, note, next_park_reason, ts, item),
            )
            if event_id is not None:
                self._conn.execute(
                    """
                    UPDATE inbox_events
                    SET resolved = 1, resolution = ?, resolved_at = ?
                    WHERE id = ? AND resolved = 0
                    """,
                    (note, ts, event_id),
                )
            else:
                self._conn.execute(
                    """
                    UPDATE inbox_events
                    SET resolved = 1, resolution = ?, resolved_at = ?
                    WHERE item = ? AND category = 'needs_you' AND resolved = 0
                    """,
                    (note, ts, item),
                )

    def get_item(self, item: str) -> WorkItemRow | None:
        row = self._conn.execute(
            _ITEM_SELECT + " WHERE item = ?",
            (item,),
        ).fetchone()
        return self._decode_item(row) if row else None

    def list_items(self, *, status: str | None = None) -> list[WorkItemRow]:
        if status is None:
            rows = self._conn.execute(
                _ITEM_SELECT + " ORDER BY tier ASC, created_at ASC, item ASC"
            ).fetchall()
        else:
            rows = self._conn.execute(
                _ITEM_SELECT + " WHERE status = ? ORDER BY tier ASC, created_at ASC, item ASC",
                (status,),
            ).fetchall()
        return [self._decode_item(r) for r in rows]

    @staticmethod
    def _decode_item(row: sqlite3.Row) -> WorkItemRow:
        langs = tuple(x for x in (row["allowed_languages"] or "").split(",") if x)
        return WorkItemRow(
            item=str(row["item"]),
            title=str(row["title"]),
            tier=int(row["tier"]),
            task_class=str(row["task_class"]),
            requires_spec=bool(row["requires_spec"]),
            on_milestone=bool(row["on_milestone"]),
            status=str(row["status"]),
            spec_text=row["spec_text"],
            spec_sha256=row["spec_sha256"],
            allowed_languages=langs,
            spec_approved_by=row["spec_approved_by"],
            spec_approved_at=row["spec_approved_at"],
            round_count=int(row["round_count"]),
            max_rounds=int(row["max_rounds"]),
            cap_lifted=bool(row["cap_lifted"]),
            consecutive_failures=int(row["consecutive_failures"]),
            last_failure_sig=row["last_failure_sig"],
            diagnosis_note=row["diagnosis_note"],
            park_reason=row["park_reason"],
            branch_ref=row["branch_ref"],
            head_sha=row["head_sha"],
            estimated_hours=float(row["estimated_hours"] if row["estimated_hours"] is not None else 1.0),
            review_verdict=row["review_verdict"],
            review_reason=row["review_reason"],
            pipeline_stage=str(row["pipeline_stage"] or "build"),
            design_text=row["design_text"],
            design_sha256=row["design_sha256"],
            design_approved_by=row["design_approved_by"],
            group_id=row["group_id"],
            group_title=row["group_title"],
            human_summary=row["human_summary"],
            hold_landing=bool(row["hold_landing"]) if "hold_landing" in row.keys() else False,
            requires_landed_dependencies=bool(row["requires_landed_dependencies"]),
            depends_on=tuple(json.loads(row["depends_on_json"] or "[]")) if "depends_on_json" in row.keys() else (),
            atomic_group=row["atomic_group"] if "atomic_group" in row.keys() else None,
            updated_at=float(row["updated_at"] or 0.0),
            repeated_split=bool(row["repeated_split"]),
            spec_changed_at=row["spec_changed_at"] if "spec_changed_at" in row.keys() else None,
        )

    def acquire_worktree_lock(
        self,
        worktree_slug: str,
        *,
        item: str,
        run_id: str,
        pid: int,
        pgid: int,
        proc_start_ticks: int | None = None,
        is_pgid_alive: Any = None,
        read_proc_ticks: Any = read_proc_start_ticks,
        now: float | None = None,
    ) -> bool:
        ts = time.time() if now is None else now
        with self._conn:
            existing = self._conn.execute(
                "SELECT * FROM worktree_locks WHERE worktree_slug = ?",
                (worktree_slug,),
            ).fetchone()
            if existing is not None:
                alive = True
                rec_ticks = existing["proc_start_ticks"]
                if rec_ticks is not None and read_proc_ticks is not None:
                    cur_ticks = read_proc_ticks(int(existing["pid"]))
                    if cur_ticks != int(rec_ticks):
                        alive = False
                if alive and read_proc_ticks is read_proc_start_ticks and is_proc_zombie(int(existing["pid"])):
                    alive = False
                if alive and is_pgid_alive is not None:
                    alive = bool(is_pgid_alive(int(existing["pgid"])))
                if alive:
                    return False
                self._conn.execute(
                    "DELETE FROM worktree_locks WHERE worktree_slug = ?",
                    (worktree_slug,),
                )
            self._conn.execute(
                """
                INSERT INTO worktree_locks (worktree_slug, item, run_id, pid, pgid, proc_start_ticks, acquired_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (worktree_slug, item, run_id, pid, pgid, proc_start_ticks, ts),
            )
        return True

    def is_worktree_locked(
        self,
        worktree_slug: str,
        *,
        is_pgid_alive: Any = None,
        read_proc_ticks: Any = read_proc_start_ticks,
    ) -> bool:
        with self._conn:
            existing = self._conn.execute(
                "SELECT * FROM worktree_locks WHERE worktree_slug = ?",
                (worktree_slug,),
            ).fetchone()
            if existing is None:
                return False
            alive = True
            rec_ticks = existing["proc_start_ticks"]
            if rec_ticks is not None and read_proc_ticks is not None:
                cur_ticks = read_proc_ticks(int(existing["pid"]))
                # An unreadable start time alone cannot disprove a live process group.
                if cur_ticks is not None and cur_ticks != int(rec_ticks):
                    alive = False
            if alive and read_proc_ticks is read_proc_start_ticks and is_proc_zombie(int(existing["pid"])):
                alive = False
            if alive and is_pgid_alive is not None:
                alive = bool(is_pgid_alive(int(existing["pgid"])))
            if alive:
                return True
            self._conn.execute(
                "DELETE FROM worktree_locks WHERE worktree_slug = ?",
                (worktree_slug,),
            )
            return False

    def release_worktree_lock(self, worktree_slug: str, *, run_id: str | None = None) -> None:
        with self._conn:
            if run_id is None:
                self._conn.execute(
                    "DELETE FROM worktree_locks WHERE worktree_slug = ?",
                    (worktree_slug,),
                )
            else:
                self._conn.execute(
                    "DELETE FROM worktree_locks WHERE worktree_slug = ? AND run_id = ?",
                    (worktree_slug, run_id),
                )

    def record_run_start(
        self,
        *,
        run_id: str,
        item: str,
        worktree_slug: str,
        round_number: int,
        arm_key: str,
        pid: int,
        pgid: int,
        proc_start_ticks: int | None = None,
        stage: str = "build",
        task_class: str | None = None,
        routing_mode: str | None = None,
        cli_model: str | None = None,
        model: str | None = None,
        effort: str | None = None,
        pool: str | None = None,
        base_sha: str | None = None,
        log_path: str | None = None,
        quota_before_pct: float | None = None,
        reconciliation_claim: tuple[int, str | None] | None = None,
        now: float | None = None,
    ) -> None:
        ts = time.time() if now is None else now
        resolved_cls = task_class or (arm_key.split(":")[0] if ":" in arm_key else None)
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO runs (
                    run_id, item, worktree_slug, round_number, stage, task_class, arm_key,
                    model, effort, pool, base_sha,
                    pid, pgid, proc_start_ticks, status, current_phase,
                    last_heartbeat_at, log_path, quota_before_pct, started_at, routing_mode, cli_model
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'running', 'worker_exec', ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    item,
                    worktree_slug,
                    round_number,
                    stage,
                    resolved_cls,
                    arm_key,
                    model,
                    effort,
                    pool,
                    base_sha,
                    pid,
                    pgid,
                    proc_start_ticks,
                    ts,
                    log_path,
                    quota_before_pct,
                    ts,
                    routing_mode,
                    cli_model,
                ),
            )
            from .review_range import record_dispatch_predecessor_tx
            record_dispatch_predecessor_tx(self, run_id, item, base_sha)
            if reconciliation_claim is not None:
                from .predecessor_recovery import claim_reconciliation_tx
                claim_reconciliation_tx(self, reconciliation_claim, item, run_id, base_sha, ts)
            self._conn.execute(
                """
                UPDATE work_items
                SET status = 'running', round_count = ?, updated_at = ?
                WHERE item = ?
                """,
                (round_number, ts, item),
            )

    def update_run_heartbeat(
        self,
        run_id: str,
        *,
        current_phase: str | None = None,
        pc_job_id: str | None = None,
        now: float | None = None,
    ) -> None:
        ts = time.time() if now is None else now
        with self._conn:
            self._conn.execute(
                """
                UPDATE runs
                SET last_heartbeat_at = ?,
                    current_phase = COALESCE(?, current_phase),
                    pc_job_id = COALESCE(?, pc_job_id)
                WHERE run_id = ?
                """,
                (ts, current_phase, pc_job_id, run_id),
            )

    def record_review_handoff(
        self, run_id: str, *, head_sha: str, quota_delta_pct: float,
        input_tokens: int, cached_tokens: int, cache_write_tokens: int,
        output_tokens: int, est_cost_usd: float, cost_reliable: bool = False,
        now: float | None = None,
    ) -> None:
        """Pin the completed candidate and worker accounting once, before review."""
        ts = time.time() if now is None else now
        with self._conn:
            self._conn.execute(
                """UPDATE runs SET head_sha=?, quota_delta_pct=?, input_tokens=?,
                   cached_tokens=?, cache_write_tokens=?, output_tokens=?, est_cost_usd=?,
                   cost_reliable=?,
                   current_phase='adversarial_review', last_heartbeat_at=?
                   WHERE run_id=? AND status='running' AND head_sha IS NULL""",
                (head_sha, quota_delta_pct, input_tokens, cached_tokens, cache_write_tokens,
                 output_tokens, est_cost_usd, cost_reliable, ts, run_id),
            )

    def review_handoff(self, run_id: str) -> sqlite3.Row | None:
        return self._conn.execute("SELECT * FROM review_handoffs WHERE run_id=?", (run_id,)).fetchone()

    def bind_review_range_tx(
        self, run_id: str, *, dispatch_base_sha: str, base_sha: str, head_sha: str,
        branch_ref: str, spec_identity: str, diff_sha256: str, source_review_id: int | None = None,
    ) -> None:
        """Bind once, in the transaction pinning the worker exit or restoring a failed run."""
        updated = self._conn.execute(
            """UPDATE runs SET base_sha=? WHERE run_id=? AND status='running' AND base_sha=? AND head_sha=?""",
            (base_sha, run_id, dispatch_base_sha, head_sha))
        if not updated.rowcount:
            raise ValueError("review handoff lost ownership of the worker exit")
        self._conn.execute(
            """INSERT INTO review_handoffs
               (run_id,dispatch_base_sha,base_sha,head_sha,branch_ref,spec_identity,diff_sha256,source_review_id)
               VALUES (?,?,?,?,?,?,?,?)""",
            (run_id, dispatch_base_sha, base_sha, head_sha, branch_ref, spec_identity, diff_sha256, source_review_id))

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT * FROM runs WHERE run_id = ?",
            (run_id,),
        ).fetchone()
        return dict(row) if row else None

    def list_runs(self, *, item: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        if item is not None:
            rows = self._conn.execute(
                "SELECT * FROM runs WHERE item = ? ORDER BY started_at DESC LIMIT ?",
                (item, limit),
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM runs ORDER BY started_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(r) for r in rows]

    def list_active_runs(self) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM runs WHERE status = 'running' ORDER BY started_at ASC"
        ).fetchall()
        return [dict(r) for r in rows]

    def finish_run_record(
        self,
        run_id: str,
        *,
        status: str,
        exit_code: int,
        head_sha: str | None = None,
        quota_after_pct: float | None = None,
        quota_delta_pct: float | None = None,
        changed_files_count: int | None = None,
        changed_crates_count: int | None = None,
        failure_class: str | None = None,
        input_tokens: int | None = None,
        cached_tokens: int | None = None,
        cache_write_tokens: int | None = None,
        output_tokens: int | None = None,
        est_cost_usd: float | None = None,
        cost_reliable: bool = False,
        now: float | None = None,
    ) -> None:
        ts = time.time() if now is None else now
        with self._conn:
            self._conn.execute(
                """
                UPDATE runs
                SET status = ?,
                    exit_code = ?,
                    head_sha = COALESCE(?, head_sha),
                    quota_after_pct = COALESCE(?, quota_after_pct),
                    quota_delta_pct = COALESCE(?, quota_delta_pct),
                    changed_files_count = COALESCE(?, changed_files_count),
                    changed_crates_count = COALESCE(?, changed_crates_count),
                    failure_class = COALESCE(?, failure_class),
                    input_tokens = COALESCE(?, input_tokens),
                    cached_tokens = COALESCE(?, cached_tokens),
                    cache_write_tokens = COALESCE(?, cache_write_tokens),
                    output_tokens = COALESCE(?, output_tokens),
                    est_cost_usd = COALESCE(?, est_cost_usd),
                    cost_reliable = COALESCE(?, cost_reliable),
                    current_phase = 'done',
                    last_heartbeat_at = ?,
                    ended_at = ?
                WHERE run_id = ?
                """,
                (
                    status,
                    exit_code,
                    head_sha,
                    quota_after_pct,
                    quota_delta_pct,
                    changed_files_count,
                    changed_crates_count,
                    failure_class,
                    input_tokens,
                    cached_tokens,
                    cache_write_tokens,
                    output_tokens,
                    est_cost_usd,
                    cost_reliable if est_cost_usd is not None else None,
                    ts,
                    ts,
                    run_id,
                ),
            )

    def record_phase_span(
        self,
        *,
        run_id: str,
        item: str,
        phase: str,
        started_at: float,
        ended_at: float,
        detail: str = "",
    ) -> int:
        duration_sec = max(0.0, float(ended_at) - float(started_at))
        with self._conn:
            cur = self._conn.execute(
                """
                INSERT INTO phase_spans (run_id, item, phase, started_at, ended_at, duration_sec, detail)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (run_id, item, phase, float(started_at), float(ended_at), duration_sec, detail),
            )
            return int(cur.lastrowid or 0)

    def list_phase_spans(
        self,
        *,
        run_id: str | None = None,
        item: str | None = None,
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        if run_id is not None:
            rows = self._conn.execute(
                "SELECT * FROM phase_spans WHERE run_id = ? ORDER BY id ASC LIMIT ?",
                (run_id, limit),
            ).fetchall()
        elif item is not None:
            rows = self._conn.execute(
                "SELECT * FROM phase_spans WHERE item = ? ORDER BY id DESC LIMIT ?",
                (item, limit),
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM phase_spans ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(r) for r in rows]

    def record_review(
        self,
        *,
        run_id: str,
        item: str,
        reviewer_pool: str,
        reviewer_model: str,
        spec_sha256: str,
        diff_sha256: str,
        verdict: str,
        rejection_reason: str,
        notes: str,
        duration_sec: float,
        review_base_sha: str | None = None,
        review_head_sha: str | None = None,
        stage: str = "diff_review",
        reviewer_effort: str = "high",
        input_tokens: int = 0,
        cached_tokens: int = 0,
        output_tokens: int = 0,
        est_cost_usd: float = 0.0,
        cost_reliable: bool = False,
        update_item_verdict: bool = True,
        now: float | None = None,
    ) -> int:
        if verdict not in VALID_REVIEW_VERDICTS:
            raise ValueError(f"invalid review verdict {verdict!r}; expected {sorted(VALID_REVIEW_VERDICTS)}")
        if rejection_reason not in VALID_REJECTION_REASONS:
            raise ValueError(
                f"invalid rejection_reason {rejection_reason!r}; expected {sorted(VALID_REJECTION_REASONS)}"
            )
        if verdict == "approve" and rejection_reason != "none":
            raise ValueError("approved review must have rejection_reason='none'")
        if verdict == "reject" and rejection_reason == "none":
            raise ValueError("rejected review must specify a non-'none' rejection_reason")
        ts = time.time() if now is None else now
        with self._conn:
            cur = self._conn.execute(
                """
                INSERT INTO reviews (
                    run_id, item, stage, reviewer_pool, reviewer_model, reviewer_effort,
                    spec_sha256, diff_sha256, verdict, rejection_reason, notes,
                    duration_sec, input_tokens, cached_tokens, output_tokens, est_cost_usd, created_at,
                    review_base_sha, review_head_sha, cost_reliable
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    item,
                    stage,
                    reviewer_pool,
                    reviewer_model,
                    reviewer_effort,
                    spec_sha256,
                    diff_sha256,
                    verdict,
                    rejection_reason,
                    notes,
                    max(0.0, float(duration_sec)),
                    int(input_tokens),
                    int(cached_tokens),
                    int(output_tokens),
                    float(est_cost_usd),
                    ts,
                    review_base_sha,
                    review_head_sha,
                    cost_reliable,
                ),
            )
            if update_item_verdict:
                self._conn.execute(
                    """
                    UPDATE work_items
                    SET review_verdict = ?, review_reason = ?, updated_at = ?
                    WHERE item = ?
                    """,
                    (verdict, rejection_reason, ts, item),
                )
            return int(cur.lastrowid or 0)

    def unresolved_chair_rejection(
        self, item: str, *, stage: str, spec_sha256: str, diff_sha256: str, exclude_run_id: str | None = None,
    ) -> dict[str, Any] | None:
        """Newest Chair rejection of this exact patch that still binds, else None.

        A patch is its item, review stage, sealed spec and diff text; commit IDs and runs are not part of it,
        so a restored or recommitted copy of a rejected patch matches. A ruling stops binding once explicit
        supersessions withdraw every upheld finding (a partial withdrawal leaves the rest binding), or when
        a landed prerequisite superseded the failed run it judged. `exclude_run_id` skips the caller's own run.
        """
        rows = self._conn.execute(
            """SELECT c.id, c.run_id, c.upheld_json FROM chair_rulings c
               WHERE c.item = ? AND c.stage = ? AND c.spec_sha256 = ? AND c.final_verdict = 'reject'
                 AND c.upheld_json <> '[]' AND c.run_id <> ?
                 AND EXISTS (SELECT 1 FROM reviews v WHERE v.run_id = c.run_id AND v.item = c.item
                             AND v.stage = c.stage AND v.spec_sha256 = c.spec_sha256
                             AND v.verdict = 'reject' AND v.diff_sha256 = ?)
               ORDER BY c.id DESC""",
            (item, stage, spec_sha256, exclude_run_id or "", diff_sha256),
        ).fetchall()
        if not rows:
            return None
        from .score_gaps import run_superseded

        withdrawn: dict[int, set[int | None]] = {}
        for entry in self.active_supersessions(item, spec_sha256=spec_sha256):
            withdrawn.setdefault(entry["ruling_id"], set()).add(entry["finding_index"])
        for row in rows:
            upheld = json.loads(row["upheld_json"])
            gone = withdrawn.get(row["id"], set())
            remaining = [] if None in gone else [i for i in range(len(upheld)) if i not in gone]
            run = self.get_run(row["run_id"])
            if remaining and not (run and run_superseded(self, run)):
                return {"ruling_id": row["id"], "run_id": row["run_id"], "finding_indices": remaining,
                        "upheld": [upheld[i] for i in remaining]}
        return None

    def check_landing_review(self, item: WorkItemRow) -> LandingReviewCheck:
        """Classify only the winning run's last row. Never search past a refusal."""
        from .chair import chair_spec_identity
        from .reviewer import sealed_review_spec_identity

        row = self._conn.execute("""
            WITH winner AS (
                SELECT * FROM runs WHERE item = ? AND head_sha = ? AND status IN ('succeeded', 'plumbing_ready')
                ORDER BY ended_at DESC, rowid DESC LIMIT 1
            )
            SELECT v.*, r.worktree_slug, r.run_id AS winner_id, r.base_sha AS base_sha, r.stage AS run_stage
            FROM winner r LEFT JOIN reviews v ON v.id = (
                SELECT MAX(last.id) FROM reviews last WHERE last.run_id = r.run_id
            )
        """, (item.item, item.head_sha)).fetchone()
        if not row or not item.head_sha:
            return LandingReviewCheck(None, None, "no successful run for candidate head")
        if not row["id"]:
            return LandingReviewCheck(row["winner_id"], None, "no final review")
        review = dict(row)
        for key in ("winner_id", "base_sha", "run_stage"):
            del review[key]
        pins = {"review_base_sha": row["base_sha"], "review_head_sha": item.head_sha}
        missing = tuple(k for k in pins if row[k] is None)
        mismatched = [k for k, value in pins.items() if row[k] is not None and row[k] != value]
        stage = "design_review" if row["run_stage"] == "design" else "diff_review"
        handoff = self.review_handoff(row["winner_id"])
        reason = ""
        if row["item"] != item.item or row["stage"] != stage:
            reason = "final review item or stage mismatch"
        elif row["verdict"] != "approve":
            reason = "final review did not approve"
        elif row["spec_sha256"] != chair_spec_identity(item):
            reason = "final review seal mismatch"
        elif not row["base_sha"]:
            reason = "winning run missing base_sha"
        elif mismatched:
            reason = "final review mismatch " + ", ".join(mismatched)
        elif handoff and (
            (handoff["base_sha"], handoff["head_sha"], handoff["branch_ref"], handoff["diff_sha256"])
            != (row["base_sha"], item.head_sha, item.branch_ref, row["diff_sha256"])
            or (handoff["landing_spec_identity"] or handoff["spec_identity"]) != sealed_review_spec_identity(item)
            or missing
        ):
            reason = "final review does not match the pinned handoff"
        else:
            chair = self._conn.execute(
                """SELECT id, final_verdict FROM chair_rulings WHERE item=? AND stage=? AND spec_sha256=?
                   ORDER BY id DESC LIMIT 1""", (item.item, stage, row["spec_sha256"]),
            ).fetchone()
            rejection = self.unresolved_chair_rejection(
                item.item, stage=stage, spec_sha256=row["spec_sha256"], diff_sha256=row["diff_sha256"],
                exclude_run_id=None if missing else row["run_id"])
            if chair and chair["final_verdict"] == "hold":
                reason = f"active Chair hold #{chair['id']}"
            elif rejection:
                reason = f"unresolved Chair rejection #{rejection['ruling_id']}"
            elif missing:
                reason = MISSING_REVIEW_IDENTITY
        return LandingReviewCheck(row["run_id"], review, reason, missing)

    def reconciliation_for_run(self, run_id: str) -> sqlite3.Row | None:
        return self._conn.execute(
            "SELECT * FROM predecessor_reconciliations WHERE worker_run_id=?", (run_id,)).fetchone()

    def check_batch_review(self, item: WorkItemRow, repo: Path, batch: set[str]) -> LandingReviewCheck:
        """Admission, patch extraction and the post-gate transaction must agree on provenance."""
        from .review_range import predecessor_refusal

        check = self.check_landing_review(item)
        if not check.refusal:
            reason = predecessor_refusal(self, repo, check.run_id, batch=batch)
            if reason:
                return LandingReviewCheck(check.run_id, check.review, reason)
        return check

    def landing_review(self, item: WorkItemRow) -> dict[str, Any] | None:
        check = self.check_landing_review(item)
        return None if check.refusal else check.review

    def audit_landing_review_tx(self, item: WorkItemRow, *, now: float) -> LandingReviewCheck | None:
        """Report held candidates too, without changing holds, runs or review evidence."""
        if item.status != "ready_to_land":
            return None
        check = self.check_landing_review(item)
        if check.refusal:
            self.record_landing_refusal_tx(item.item, check.detail(), now=now)
        return check

    def record_landing_refusal_tx(self, item: str, detail: str, *, now: float) -> None:
        self._conn.execute(
            """INSERT INTO inbox_events(category,item,summary,detail,push_notify,resolved,created_at)
               SELECT 'factory_plumbing',?,'Landing review refused',?,0,0,?
               WHERE NOT EXISTS (SELECT 1 FROM inbox_events WHERE item=? AND summary='Landing review refused'
                                 AND detail=? AND resolved=0)""", (item, detail, now, item, detail))

    def list_reviews(self, *, item: str | None = None, limit: int = 200) -> list[dict[str, Any]]:
        if item is not None:
            rows = self._conn.execute(
                "SELECT * FROM reviews WHERE item = ? ORDER BY id DESC LIMIT ?",
                (item, limit),
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM reviews ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(r) for r in rows]

    def latest_review_for_item(self, item: str, *, run_id: str | None = None) -> dict[str, Any] | None:
        """Return candidate findings whose run completed review."""
        row = self._conn.execute(
            """SELECT v.* FROM reviews v LEFT JOIN runs r ON r.run_id = v.run_id
               WHERE v.item = ? AND (? IS NULL OR v.run_id = ?)
                 AND v.notes NOT LIKE ? AND v.stage NOT GLOB '*_coverage'
                 AND (r.status IS NULL OR (r.status NOT IN ('stopped', 'reviewer_error')
                      AND (r.status != 'running' OR r.head_sha IS NULL)))
               ORDER BY v.id DESC LIMIT 1""",
            (item, run_id, run_id, f"[{REVIEW_RECEIPT_MISSING}]%"),
        ).fetchone()
        return dict(row) if row else None

    def record_chair_ruling(
        self,
        *,
        run_id: str,
        item: str,
        stage: str,
        spec_sha256: str,
        chair_pool: str,
        chair_model: str,
        chair_effort: str = "high",
        final_verdict: str,
        rejection_reason: str,
        upheld: list[dict[str, str]],
        out_of_bounds: list[dict[str, str]],
        escalate_question: str | None,
        escalate_recommendation: str | None,
        chair_summary: str,
        duration_sec: float,
        supersedes: list[dict[str, Any]] | None = None,
        input_tokens: int = 0,
        cached_tokens: int = 0,
        output_tokens: int = 0,
        est_cost_usd: float = 0.0,
        cost_reliable: bool = False,
        now: float | None = None,
    ) -> int:
        ts = time.time() if now is None else now
        with self._conn:
            cur = self._conn.execute(
                """
                INSERT INTO chair_rulings (
                    run_id, item, stage, spec_sha256, chair_pool, chair_model, chair_effort,
                    final_verdict, rejection_reason, upheld_json, out_of_bounds_json, supersedes_json,
                    escalate_question, escalate_recommendation, chair_summary, duration_sec,
                    input_tokens, cached_tokens, output_tokens, est_cost_usd, created_at, cost_reliable
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    item,
                    stage,
                    spec_sha256,
                    chair_pool,
                    chair_model,
                    chair_effort,
                    final_verdict,
                    rejection_reason,
                    json.dumps(upheld),
                    json.dumps(out_of_bounds),
                    json.dumps(supersedes or []),
                    escalate_question,
                    escalate_recommendation,
                    chair_summary,
                    max(0.0, float(duration_sec)),
                    int(input_tokens),
                    int(cached_tokens),
                    int(output_tokens),
                    float(est_cost_usd),
                    ts,
                    cost_reliable,
                ),
            )
            return int(cur.lastrowid or 0)

    def record_role_arm_outcome(
        self,
        *,
        run_id: str,
        item: str,
        melody_class: str,
        pool: str,
        model: str,
        effort: str,
        succeeded: bool,
        duration_sec: float,
        quota_delta_pct: float = 0.0,
        input_tokens: int = 0,
        cached_tokens: int = 0,
        output_tokens: int = 0,
        est_cost_usd: float = 0.0,
        cost_reliable: bool = False,
        detail: str = "",
        now: float | None = None,
    ) -> int:
        ts = time.time() if now is None else now
        with self._conn:
            cur = self._conn.execute(
                """
                INSERT INTO role_arm_outcomes (
                    run_id, item, melody_class, pool, model, effort,
                    succeeded, duration_sec, quota_delta_pct,
                    input_tokens, cached_tokens, output_tokens, est_cost_usd,
                    detail, created_at, cost_reliable
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    item,
                    melody_class,
                    pool,
                    model,
                    effort,
                    1 if succeeded else 0,
                    max(0.0, float(duration_sec)),
                    max(0.0, float(quota_delta_pct)),
                    int(input_tokens),
                    int(cached_tokens),
                    int(output_tokens),
                    max(0.0, float(est_cost_usd)),
                    detail,
                    ts,
                    cost_reliable,
                ),
            )
            return int(cur.lastrowid or 0)

    def list_chair_rulings(
        self,
        *,
        item: str | None = None,
        run_id: str | None = None,
        ruling_id: int | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        if ruling_id is not None:
            rows = self._conn.execute(
                "SELECT * FROM chair_rulings WHERE id = ? AND (? IS NULL OR item = ?)",
                (ruling_id, item, item),
            ).fetchall()
        elif run_id is not None:
            rows = self._conn.execute(
                "SELECT * FROM chair_rulings WHERE run_id = ? ORDER BY id DESC LIMIT ?",
                (run_id, limit),
            ).fetchall()
        elif item is not None:
            rows = self._conn.execute(
                "SELECT * FROM chair_rulings WHERE item = ? ORDER BY id DESC LIMIT ?",
                (item, limit),
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM chair_rulings ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            d["upheld"] = json.loads(d["upheld_json"])
            d["out_of_bounds"] = json.loads(d["out_of_bounds_json"])
            d["supersedes"] = json.loads(d.get("supersedes_json") or "[]")
            out.append(d)
        return out

    def active_supersessions(self, item: str, *, spec_sha256: str | None = None) -> list[dict[str, Any]]:
        """Read applicable withdrawals and their targets from the same scope snapshot."""
        from .chair import SupersededRuling

        rows = self._conn.execute(_ITEM_ANCESTOR_SCOPES + """
            SELECT r.id, r.stage, r.created_at, r.upheld_json,
                   CASE WHEN r.item = ? THEN
                       CASE WHEN ? IS NULL OR r.spec_sha256 = ? THEN r.supersedes_json END
                   WHEN r.spec_sha256 = w.spec_sha256 THEN r.supersedes_json END AS supersedes_json
            FROM scopes JOIN chair_rulings r ON r.item = scopes.name
            LEFT JOIN work_items w ON w.item = scopes.name
            ORDER BY r.id DESC
            """, (item, item, spec_sha256, spec_sha256)).fetchall()
        targets = {row["id"]: row for row in rows}
        active: list[dict[str, Any]] = []
        for row in rows:
            entries = json.loads(row["supersedes_json"] or "[]")
            if not isinstance(entries, list):
                continue
            for entry in entries:
                try:
                    withdrawal = SupersededRuling.from_dict(entry)
                except ValueError:
                    continue
                target = targets.get(withdrawal.ruling_id)
                if target is None or target["id"] == row["id"] or target["created_at"] > row["created_at"]:
                    continue
                upheld = json.loads(target["upheld_json"])
                if not upheld or (withdrawal.finding_index is not None and withdrawal.finding_index >= len(upheld)):
                    continue
                active.append({**withdrawal.to_dict(), "stage": row["stage"], "created_at": row["created_at"],
                               "superseding_ruling_id": row["id"]})
        return active

    def settled_out_of_bounds_topics(
        self,
        item: str,
        *,
        spec_sha256: str | None = None,
    ) -> list[dict[str, str]]:
        """Return deduplicated out-of-bounds rulings for `item` matching current `spec_sha256`."""
        rows = self.list_chair_rulings(item=item, limit=30)
        seen: set[str] = set()
        topics: list[dict[str, str]] = []
        for r in reversed(rows):
            if spec_sha256 and r.get("spec_sha256") and str(r["spec_sha256"]) != spec_sha256:
                continue
            for oob in r.get("out_of_bounds") or []:
                key = str(oob.get("topic") or "").strip().lower()
                if key and key not in seen:
                    seen.add(key)
                    topics.append(
                        {
                            "topic": str(oob.get("topic") or "").strip(),
                            "why_out_of_bounds": str(oob.get("why_out_of_bounds") or "").strip(),
                        }
                    )
        return topics

    def record_landing(
        self,
        *,
        candidate_sha: str | None,
        landed_sha: str | None,
        items: list[str] | tuple[str, ...],
        gate_exit_code: int,
        duration_sec: float,
        step_timings: dict[str, float] | None = None,
        score_loc_delta: int = 0,
        rust_loc_delta: int = 0,
        capacity_refusal: str | None = None,
        now: float | None = None,
    ) -> int:
        ts = time.time() if now is None else now
        with self._conn:
            cur = self._conn.execute(
                """
                INSERT INTO landings (
                    candidate_sha, landed_sha, items_json, gate_exit_code,
                    duration_sec, step_timings_json, score_loc_delta, rust_loc_delta, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    candidate_sha,
                    landed_sha,
                    json.dumps(list(items)),
                    int(gate_exit_code),
                    max(0.0, float(duration_sec)),
                    json.dumps(step_timings or {}, sort_keys=True),
                    int(score_loc_delta),
                    int(rust_loc_delta),
                    ts,
                ),
            )
            if capacity_refusal is not None:
                updated = self._conn.execute(
                    "UPDATE inbox_events SET detail = ? WHERE category = 'landing_capacity' AND resolved = 0",
                    (capacity_refusal,),
                )
                if not updated.rowcount:
                    self._add_inbox_event_tx(
                        category="landing_capacity", item=items[0],
                        summary="Landing paused for checkout disk capacity", detail=capacity_refusal,
                        push_notify=False, now=ts,
                    )
            elif landed_sha and gate_exit_code == 0:
                self._resolve_landing_capacity_tx(f"Checkout disk floor met; landed {landed_sha}", ts)
            return int(cur.lastrowid or 0)

    def set_item_edges(
        self,
        item: str,
        *,
        depends_on: list[str] | tuple[str, ...] | None = None,
        atomic_group: str | None = _UNSET,  # type: ignore[assignment]
        now: float | None = None,
    ) -> None:
        ts = time.time() if now is None else now
        row = self.get_item(item)
        if row is None:
            raise KeyError(f"unknown work item: {item}")
        new_deps = json.dumps(list(row.depends_on if depends_on is None else depends_on))
        new_grp = row.atomic_group if atomic_group is _UNSET else atomic_group
        with self._conn:
            self._conn.execute(
                "UPDATE work_items SET depends_on_json = ?, atomic_group = ?, updated_at = ? WHERE item = ?",
                (new_deps, new_grp, ts, item),
            )

    def record_steward_action(
        self,
        *,
        item: str,
        run_id: str | None,
        incident_kind: str,
        steward_pool: str,
        steward_model: str,
        steward_effort: str,
        action: str,
        diagnosis: str,
        fix_scope: str = "",
        duration_sec: float = 0.0,
        input_tokens: int = 0,
        cached_tokens: int = 0,
        output_tokens: int = 0,
        est_cost_usd: float = 0.0,
        cost_reliable: bool = False,
        now: float | None = None,
    ) -> int:
        ts = time.time() if now is None else now
        with self._conn:
            cur = self._conn.execute(
                """
                INSERT INTO steward_actions (
                    item, run_id, incident_kind, steward_pool, steward_model, steward_effort,
                    action, diagnosis, fix_scope, duration_sec,
                    input_tokens, cached_tokens, output_tokens, est_cost_usd, created_at, cost_reliable
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    item,
                    run_id,
                    incident_kind,
                    steward_pool,
                    steward_model,
                    steward_effort,
                    action,
                    diagnosis,
                    fix_scope,
                    max(0.0, float(duration_sec)),
                    int(input_tokens),
                    int(cached_tokens),
                    int(output_tokens),
                    max(0.0, float(est_cost_usd)),
                    ts,
                    cost_reliable,
                ),
            )
            return int(cur.lastrowid or 0)

    def list_steward_actions(self, *, item: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        if item is not None:
            rows = self._conn.execute(
                "SELECT * FROM steward_actions WHERE item = ? ORDER BY id DESC LIMIT ?",
                (item, limit),
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM steward_actions ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(r) for r in rows]

    def record_proxy_decision(
        self,
        *,
        item: str,
        run_id: str | None,
        source_role: str,
        question: str,
        decision_made: str,
        why: str,
        undo_how: str,
        reserved_reason: str | None = None,
        status: str = "proxy_decided",
        proxy_pool: str = "injected-proxy",
        proxy_model: str = "proxy",
        proxy_effort: str = "high",
        duration_sec: float = 0.0,
        input_tokens: int = 0,
        cached_tokens: int = 0,
        output_tokens: int = 0,
        est_cost_usd: float = 0.0,
        target_items: Iterable[str] | None = None,
        now: float | None = None,
    ) -> int:
        ts = time.time() if now is None else now
        targets = sorted({t.strip() for t in target_items or () if t and t.strip() not in {"", "_fleet"}})
        with self._conn:
            cur = self._conn.execute(
                """
                INSERT INTO proxy_decisions (
                    item, run_id, source_role, question, decision_made, why, undo_how,
                    reserved_reason, status, proxy_pool, proxy_model, proxy_effort,
                    duration_sec, input_tokens, cached_tokens, output_tokens, est_cost_usd, created_at,
                    target_items_json, resume_pauses_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '{}')
                """,
                (
                    item.strip(),
                    run_id,
                    source_role,
                    question,
                    decision_made,
                    why,
                    undo_how,
                    (reserved_reason or "").strip() or None,
                    status,
                    proxy_pool,
                    proxy_model,
                    proxy_effort,
                    max(0.0, float(duration_sec)),
                    int(input_tokens),
                    int(cached_tokens),
                    int(output_tokens),
                    max(0.0, float(est_cost_usd)),
                    ts,
                    json.dumps(targets) if targets else None,
                ),
            )
            return int(cur.lastrowid or 0)

    def list_proxy_decisions(self, *, item: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        if item is not None:
            rows = self._conn.execute(
                "SELECT * FROM proxy_decisions WHERE item = ? ORDER BY id DESC LIMIT ?",
                (item, limit),
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM proxy_decisions ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(r) for r in rows]

    def _applicable_proxy_decisions(
        self, item: str, *, include_inactive: bool = False, include_parked: bool = False,
    ) -> Iterator[tuple[dict[str, Any], set[str]]]:
        """Yield each ruling with the ancestor scopes it matches."""
        # Flat patches are physical siblings of their targets. Follow both links and deduplicate shared ancestors.
        scopes = {r[0] for r in self._conn.execute(_ITEM_ANCESTOR_SCOPES + "SELECT name FROM scopes", (item,))}
        placeholders = ",".join("?" for _ in scopes)
        if include_inactive:
            status_filter = ""
        elif include_parked:
            status_filter = "AND status IN ('proxy_decided','overridden_by_doug','parked_for_doug')"
        else:
            status_filter = "AND status IN ('proxy_decided','overridden_by_doug')"
        rows = self._conn.execute(
            f"""SELECT * FROM proxy_decisions
                WHERE (item IN ({placeholders}, '_fleet') OR target_items_json IS NOT NULL)
                {status_filter} ORDER BY id DESC""", tuple(scopes),
        )
        for row in rows:
            # Keep valid historical scopes binding even if another entry is
            # malformed. Granting a resumption separately validates the full list.
            targets = json.loads(row["target_items_json"] or "[]") or ()
            matched = scopes.intersection(t.strip() for t in targets if isinstance(t, str))
            if row["item"] in scopes:
                matched.add(row["item"])
            if row["item"] == "_fleet" and not targets:
                text = f"{row['question']} {row['decision_made']} {row['doug_override'] or ''}"
                matched.update(scope for scope in scopes if _mentions_item(text, scope))
            if matched:
                yield dict(row), matched - {item}

    def effective_proxy_decisions(
        self, item: str, *, include_inactive: bool = False, limit: int = 50,
    ) -> list[dict[str, Any]]:
        """Return the newest applicable owner/Proxy rulings, limited after scope and status filtering."""
        decisions = (row for row, _ in self._applicable_proxy_decisions(item, include_inactive=include_inactive))
        return list(islice(decisions, limit) if limit >= 0 else decisions)

    def override_proxy_decision(
        self,
        decision_id: int,
        doug_direction: str,
        *,
        now: float | None = None,
    ) -> dict[str, Any]:
        ts = time.time() if now is None else now
        row = self._conn.execute("SELECT * FROM proxy_decisions WHERE id = ?", (decision_id,)).fetchone()
        if row is None:
            raise KeyError(f"unknown proxy_decision id={decision_id}")
        rec = dict(row)
        with self._conn:
            self._conn.execute(
                "UPDATE proxy_decisions SET status = 'overridden_by_doug', doug_override = ?, overridden_at = ? "
                "WHERE id = ?",
                (doug_direction.strip(), ts, decision_id),
            )
            # Resolve only the question tied to this exact decision.
            self._conn.execute(
                """UPDATE inbox_events SET resolved = 1, resolution = ?, resolved_at = ?
                   WHERE category = 'needs_you' AND resolved = 0 AND proxy_decision_id = ?""",
                (f"doug_override:proxy#{decision_id}", ts, decision_id),
            )
            if rec["source_role"] == "gap_recovery":
                self._record_gap_directions(now=ts)
        # Penalize the product_proxy arm that guessed wrong so the bandit learns empirically
        if rec["proxy_pool"] not in {"injected-proxy", "mechanical"}:
            self.record_role_arm_outcome(
                run_id=rec.get("run_id") or f"proxy-override-{decision_id}",
                item=str(rec["item"]),
                melody_class="product_proxy",
                pool=str(rec["proxy_pool"]),
                model=str(rec["proxy_model"]),
                effort=str(rec["proxy_effort"]),
                succeeded=False,
                duration_sec=float(rec.get("duration_sec") or 1.0),
                detail="overridden_by_doug",
                now=ts,
            )
        # A fleet override changes binding scope guidance and revokes pending resumptions.
        # There is no single work item to requeue here.
        if rec["source_role"] == "gap_recovery" or rec["item"] == "_fleet":
            return rec
        note = f"[Doug Override of Proxy #{decision_id}]: {doug_direction.strip()}"
        if not self.update_item_state(
            str(rec["item"]), status="queued", consecutive_failures=0, park_reason=None, diagnosis_note=note, now=ts,
        ):
            # An active recovery stop keeps the item where it is; the direction is still recorded.
            held = self.get_item(str(rec["item"]))
            if held is not None:
                self.update_item_state(held.item, status=held.status, diagnosis_note=note, now=ts)
        return rec

    def list_runs_for_item(self, item: str, *, limit: int = 20) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM runs WHERE item = ? ORDER BY started_at DESC LIMIT ?",
            (item, limit),
        ).fetchall()
        return [dict(r) for r in rows]

    def set_item_hold_landing(self, item: str, hold: bool, *, now: float | None = None) -> None:
        ts = time.time() if now is None else now
        with self._immediate_tx():
            current = self.get_item(item)
            if current is None:
                raise KeyError(f"unknown item {item!r}")
            if not hold and current.hold_landing:
                self.audit_landing_review_tx(current, now=ts)
            self._conn.execute(
                "UPDATE work_items SET hold_landing = ?, updated_at = ? WHERE item = ?",
                (1 if hold else 0, ts, item),
            )

    def record_landing_receipt(
        self,
        *,
        candidate_sha: str,
        tree_sha: str,
        base_sha: str,
        items: list[str] | tuple[str, ...],
        now: float | None = None,
    ) -> None:
        ts = time.time() if now is None else now
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO factory_landing_receipts (candidate_sha, tree_sha, base_sha, items_json, created_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(candidate_sha) DO UPDATE SET
                    tree_sha = excluded.tree_sha,
                    base_sha = excluded.base_sha,
                    items_json = excluded.items_json,
                    created_at = excluded.created_at
                """,
                (candidate_sha, tree_sha, base_sha, json.dumps(list(items)), ts),
            )

    def issue_landing_receipt(
        self,
        *,
        candidate_sha: str,
        tree_sha: str,
        base_sha: str,
        approvals: list[tuple[WorkItemRow, int]],
        repo: Path,
        now: float | None = None,
    ) -> str | None:
        """Revalidate every item and record the receipt in one write transaction.

        `approvals` pairs each row as selected for the batch with the review its patch was taken from.
        Returns why the receipt was refused, having written nothing, or None once it is recorded.
        """
        from .reviewed_handoffs import admission_allowed
        from .review_range import predecessor_refusal

        batch = {selected.item for selected, _ in approvals}
        with self.review_application():
            for selected, review_id in approvals:
                current = self.get_item(selected.item)
                if current is None:
                    refusal = "no longer exists"
                elif current.status != "ready_to_land":
                    refusal = f"status is now {current.status}"
                elif current.hold_landing:
                    refusal = "landing is held"
                elif (current.spec_sha256, current.head_sha) != (selected.spec_sha256, selected.head_sha):
                    refusal = "spec or head changed"
                elif (current.depends_on, current.atomic_group, current.requires_landed_dependencies) != (
                        selected.depends_on, selected.atomic_group, selected.requires_landed_dependencies):
                    refusal = "dependencies changed"
                elif not admission_allowed(self, current.item, landing=True):
                    refusal = "landing admission withdrawn"
                elif (review := self.landing_review(current)) is None or review["id"] != review_id:
                    refusal = "winning approval changed or an unresolved Chair ruling rejects this patch"
                else:
                    refusal = predecessor_refusal(self, repo, review["run_id"], batch=batch)
                    if not refusal:
                        continue
                return f"{selected.item}: {refusal}"
            self.record_landing_receipt(
                candidate_sha=candidate_sha, tree_sha=tree_sha, base_sha=base_sha,
                items=[selected.item for selected, _ in approvals], now=now)
        return None

    def has_landing_receipt(
        self,
        *,
        candidate_sha: str,
        tree_sha: str,
        base_sha: str | None = None,
    ) -> bool:
        if base_sha is not None:
            row = self._conn.execute(
                "SELECT 1 FROM factory_landing_receipts WHERE candidate_sha = ? AND tree_sha = ? AND base_sha = ?",
                (candidate_sha, tree_sha, base_sha),
            ).fetchone()
        else:
            row = self._conn.execute(
                "SELECT 1 FROM factory_landing_receipts WHERE candidate_sha = ? AND tree_sha = ?",
                (candidate_sha, tree_sha),
            ).fetchone()
        return row is not None

    def list_landings(self, *, limit: int = 50) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM landings ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            d["items"] = json.loads(d["items_json"])
            d["step_timings"] = json.loads(d["step_timings_json"])
            out.append(d)
        return out

    def _successful_landings(self, where: str, order: str, params: tuple[int, ...]) -> list[dict[str, Any]]:
        """Landings that reached master (gate passed, landed sha recorded): what the push and the feed report."""
        rows = self._conn.execute(
            "SELECT id, landed_sha, items_json, created_at FROM landings "
            f"WHERE {where} AND gate_exit_code = 0 AND landed_sha IS NOT NULL AND landed_sha != '' "
            f"ORDER BY id {order} LIMIT ?",
            params,
        ).fetchall()
        return [
            {
                "id": int(r["id"]),
                "landed_sha": str(r["landed_sha"]),
                "items": json.loads(r["items_json"]),
                "created_at": float(r["created_at"]),
            }
            for r in rows
        ]

    def list_successful_landings_after(self, landing_id: int, *, limit: int) -> list[dict[str, Any]]:
        return self._successful_landings("id > ?", "ASC", (int(landing_id), int(limit)))

    def list_recent_successful_landings(self, *, limit: int) -> list[dict[str, Any]]:
        """Newest first."""
        return self._successful_landings("1 = 1", "DESC", (int(limit),))

    def upsert_push_subscription(self, *, endpoint: str, p256dh: str, auth: str, max_subscriptions: int, now: float | None = None) -> bool:
        """Store one Web Push subscription; a new one starts after the newest landing and inbox event so history is never replayed.

        Returns False (storing nothing) when the endpoint is new and the table is already full.
        """
        ts = time.time() if now is None else now
        with self._conn:
            known = self._conn.execute("SELECT 1 FROM push_subscriptions WHERE endpoint = ?", (endpoint,)).fetchone()
            count = self._conn.execute("SELECT COUNT(*) AS n FROM push_subscriptions").fetchone()["n"]
            if known is None and int(count) >= int(max_subscriptions):
                return False
            self._conn.execute(
                """
                INSERT INTO push_subscriptions (endpoint, p256dh, auth, last_landing_id, last_needs_you_id, needs_you_start_id, failures, created_at)
                VALUES (?, ?, ?, (SELECT COALESCE(MAX(id), 0) FROM landings), (SELECT COALESCE(MAX(id), 0) FROM inbox_events), (SELECT COALESCE(MAX(id), 0) FROM inbox_events), 0, ?)
                ON CONFLICT(endpoint) DO UPDATE SET p256dh = excluded.p256dh, auth = excluded.auth
                """,
                (endpoint, p256dh, auth, ts),
            )
        return True

    def delete_push_subscription(self, endpoint: str) -> None:
        with self._conn:
            self._conn.execute("DELETE FROM push_decision_deliveries WHERE endpoint = ?", (endpoint,))
            self._conn.execute("DELETE FROM push_subscriptions WHERE endpoint = ?", (endpoint,))

    def list_push_subscriptions(self) -> list[dict[str, Any]]:
        rows = self._conn.execute("SELECT * FROM push_subscriptions ORDER BY created_at ASC, endpoint ASC").fetchall()
        return [dict(r) for r in rows]

    # Each notification stream's (cursor column, failure-count column) on push_subscriptions.
    PUSH_STREAM_COLUMNS = {
        "landing": ("last_landing_id", "failures"),
        "needs_you": ("last_needs_you_id", "needs_you_failures"),
    }

    def set_push_progress(self, endpoint: str, *, stream: str, last_id: int, failures: int) -> None:
        """Advance one subscription's cursor and failure count for one stream (`landing` or `needs_you`)."""
        cursor, failures_col = self.PUSH_STREAM_COLUMNS[stream]
        with self._conn:
            self._conn.execute(
                f"UPDATE push_subscriptions SET {cursor} = MAX({cursor}, ?), {failures_col} = ? WHERE endpoint = ?",
                (int(last_id), int(failures), endpoint),
            )

    def _decision_is_blocking(self, event: dict[str, Any]) -> bool:
        """An old inbox label is not proof that the current work needs its owner."""
        current = self._conn.execute("SELECT resolved FROM inbox_events WHERE id=?", (event["id"],)).fetchone()
        if not current or current["resolved"]:
            return False
        if is_landing_capacity_notice(event):
            incident = self.open_landing_capacity_incident()
            return incident is not None and _is_notice_for_incident(event["summary"], incident["id"])
        from .idle_health import decision_is_current as idle_decision_is_current
        idle_current = idle_decision_is_current(self, event["id"])
        if idle_current is not None:
            return idle_current
        from .reviewed_handoffs import decision_is_current
        handoff_current = decision_is_current(self, event["id"])
        if handoff_current is not None:
            return handoff_current
        from .completion_handoffs import decision_is_current as completion_decision_is_current
        completion_current = completion_decision_is_current(self, event["id"])
        if completion_current is not None:
            return completion_current
        if event.get("category") == "budget_trip" and str(event.get("item")) == "master":
            return self.get_flag("master_deferred_failed") == "1"
        if str(event.get("item")) == "_fleet" and str(event.get("summary") or "").startswith(
                ("Duty Officer ", SIGN_IN_NOTICE_PREFIX)):
            return True
        row = self.get_item(str(event["item"]))
        if row is None or row.status in {"landed", "cancelled", "abandoned", "running", "reviewing"}:
            return False
        if self._conn.execute("SELECT 1 FROM runs WHERE item=? AND status='running' LIMIT 1", (row.item,)).fetchone():
            return False
        if row.status == "parked":
            if (round_cap_park(row) and event['summary'].startswith('Attempt limit reached: ')
                    and event['detail'].startswith(cap_notice_identity(row))):
                return True
            blocking = row.on_milestone or any(
                row.item in child.depends_on and child.status in {"queued", "running", "reviewing", "parked_score_gap"}
                for child in self.list_items())
            return bool(blocking and row.park_reason
                       and event["summary"].startswith(f"Milestone/blocker item parked: {row.item}")
                       and event["detail"].startswith(f"Reason: {row.park_reason}\n"))
        decision_id = event.get("proxy_decision_id")
        if decision_id is not None:
            decision = self._conn.execute("SELECT * FROM proxy_decisions WHERE id=?", (decision_id,)).fetchone()
            if (not decision or decision["item"] != row.item
                    or decision["status"] != "parked_for_doug" or not decision["reserved_reason"]):
                return False
            if decision["source_role"] == "gap_recovery":
                from .score_gaps import gap_context

                gap = self.latest_score_gap(row.item)
                resolution = self.score_gap_resolution(gap["id"]) if gap else None
                if row.status != "parked_score_gap" or not resolution or resolution["kind"] != "needs_spec":
                    return False
                return bool(self._conn.execute(
                    "SELECT 1 FROM gap_recoveries WHERE parent_item=? AND gap_id=? "
                    "AND parent_sha IS ? AND resolution_id=? AND context_json=? AND status='parked_for_doug' "
                    "AND ('gap-recovery-' || gap_id || '-r' || revision)=?",
                    (row.item, gap["id"], row.spec_sha256, resolution["id"],
                     gap_context(self, row.item, "needs_spec"), decision["run_id"])).fetchone())
            latest = self._conn.execute(
                "SELECT id FROM proxy_decisions WHERE item=? AND status!='deferred' ORDER BY id DESC LIMIT 1",
                (row.item,)).fetchone()
            return (row.status == "parked_for_doug" and row.park_reason == decision["decision_made"]
                    and latest is not None and latest["id"] == decision_id)
        if row.status in {"parked_for_doug", "paused_escalated"}:
            if row.park_reason and row.park_reason == event["summary"]:
                return True
            if row.status == "paused_escalated":
                from .retrospective_split import COMPLETION_HOLD, COMPLETION_REPAIR, COMPLETION_SCOPE_DECISION
                from .split_review import cargo_recovery_notice_is_current
                if row.park_reason == COMPLETION_HOLD:
                    return (str(event.get("summary") or "").startswith((COMPLETION_REPAIR, COMPLETION_SCOPE_DECISION))
                            or cargo_recovery_notice_is_current(self, row, event))
            return False
        if row.status == "paused_diagnosis":
            return bool(row.park_reason and event.get("push_notify"))
        if row.status != "queued":
            return False
        # Request spec approval only when it is the outstanding dispatch prerequisite.
        for dep in row.depends_on:
            prerequisite = self.get_item(dep)
            if prerequisite is None or (prerequisite.status != "landed" and not (
                    not row.requires_landed_dependencies and prerequisite.status == "ready_to_land"
                    and prerequisite.head_sha)):
                return False
        return bool(row.pipeline_stage == "build" and row.requires_spec and not row.spec_approved_by
                    and ((event["summary"] == f"Approve Acceptance Spec for {row.item}"
                          and event["detail"] == row.spec_text)
                         or (event["summary"] == f"Approve Design for {row.item}"
                             and row.spec_text and event["detail"] == row.design_text)))

    def list_open_needs_you(self, *, after_id: int = 0, notify_only: bool = False, limit: int = 100) -> list[dict[str, Any]]:
        """Current owner decisions blocking work, shared by the feed, snapshot and push delivery."""
        extra = " AND push_notify = 1" if notify_only else ""
        rows = self._conn.execute(
            "SELECT * FROM inbox_events "
            f"WHERE id > ? AND category = 'needs_you' AND resolved = 0{extra} ORDER BY id ASC",
            (int(after_id),),
        ).fetchall()
        result = []
        for raw in rows:
            event = dict(raw)
            if self._decision_is_blocking(event):
                result.append(event)
                if len(result) >= limit:
                    break
        return result

    def list_pending_decision_pushes(self, endpoint: str, *, limit: int | None = 3) -> list[dict[str, Any]]:
        # Eligibility can change out of event order. A delivery receipt, not an append cursor,
        # prevents repeats while allowing a previously waiting question to become actionable.
        rows = self._conn.execute(
            """SELECT e.*, COALESCE(d.failures,0) AS delivery_failures FROM inbox_events e
               JOIN push_subscriptions s ON s.endpoint=?
               LEFT JOIN push_decision_deliveries d ON d.endpoint=s.endpoint AND d.event_id=e.id
               WHERE e.id>s.needs_you_start_id
                 AND (e.category='needs_you' OR (e.category='budget_trip' AND e.item='master'))
                 AND e.resolved=0
                 AND e.push_notify=1 AND COALESCE(d.completed,0)=0 ORDER BY e.id""", (endpoint,)).fetchall()
        result = []
        for row in rows:
            event = dict(row)
            if self._decision_is_blocking(event):
                result.append(event)
                if limit is not None and len(result) >= limit:
                    break
        return result

    def record_decision_push(self, endpoint: str, event_id: int, *, failures: int, completed: bool) -> None:
        with self._conn:
            self._conn.execute(
                """INSERT INTO push_decision_deliveries(endpoint,event_id,failures,completed) VALUES(?,?,?,?)
                   ON CONFLICT(endpoint,event_id) DO UPDATE SET failures=excluded.failures,completed=excluded.completed""",
                (endpoint,event_id,failures,int(completed)))
            self._conn.execute(
                "UPDATE push_subscriptions SET last_needs_you_id=MAX(last_needs_you_id,?),needs_you_failures=? WHERE endpoint=?",
                (event_id if completed else event_id-1,failures,endpoint))

    @staticmethod
    def _renews_attempt(current: WorkItemRow, status: str, round_count: int | None,
                        consecutive_failures: int | None) -> bool:
        """Does this transition authorize another attempt (queue the item, or reset its attempt counters)?"""
        return status == "queued" and (
            current.status != "queued" or round_count is not None or consecutive_failures is not None)

    def update_item_state(
        self,
        item: str,
        *,
        status: str,
        round_count: int | None = None,
        consecutive_failures: int | None = None,
        last_failure_sig: Any = _UNSET,
        diagnosis_note: Any = _UNSET,
        park_reason: Any = _UNSET,
        branch_ref: Any = _UNSET,
        head_sha: Any = _UNSET,
        review_verdict: Any = _UNSET,
        review_reason: Any = _UNSET,
        now: float | None = None,
    ) -> bool:
        """Apply a state transition. Returns False when an active recovery stop refused it.

        A refused renewal changes nothing, except that an item whose worker has just ended (running, reviewing
        or ready_to_land) is held in paused_diagnosis with its failure evidence so it cannot be left in flight.
        """
        ts = time.time() if now is None else now
        with self._immediate_tx():
            current = self.get_item(item)
            if current is None:
                raise KeyError(f"unknown item {item!r}")
            stop = (self.recovery_stop(item)
                    if self._renews_attempt(current, status, round_count, consecutive_failures) else None)
            if stop is not None:
                if current.status in {"running", "reviewing", "ready_to_land"}:
                    requested = None if diagnosis_note is _UNSET else diagnosis_note
                    note = requested or current.diagnosis_note or ""
                    if "[Recovery stop]" not in note:
                        note = f"{note}\n[Recovery stop] {stop.reason}".strip()
                    self._conn.execute(
                        "UPDATE work_items SET status='paused_diagnosis', consecutive_failures=?, "
                        "last_failure_sig=?, diagnosis_note=?, updated_at=? WHERE item=?",
                        (max(current.consecutive_failures, consecutive_failures or 0),
                         current.last_failure_sig if last_failure_sig is _UNSET else last_failure_sig,
                         note[:4000], ts, item))
                return False
            self._conn.execute(
                """
                UPDATE work_items
                SET status = ?,
                    round_count = ?,
                    consecutive_failures = ?,
                    last_failure_sig = ?,
                    diagnosis_note = ?,
                    park_reason = ?,
                    branch_ref = ?,
                    head_sha = ?,
                    review_verdict = ?,
                    review_reason = ?,
                    updated_at = ?
                WHERE item = ?
                """,
                (
                    status,
                    current.round_count if round_count is None else round_count,
                    current.consecutive_failures
                    if consecutive_failures is None
                    else consecutive_failures,
                    current.last_failure_sig if last_failure_sig is _UNSET else last_failure_sig,
                    current.diagnosis_note if diagnosis_note is _UNSET else diagnosis_note,
                    current.park_reason if park_reason is _UNSET else park_reason,
                    current.branch_ref if branch_ref is _UNSET else branch_ref,
                    current.head_sha if head_sha is _UNSET else head_sha,
                    current.review_verdict if review_verdict is _UNSET else review_verdict,
                    current.review_reason if review_reason is _UNSET else review_reason,
                    ts,
                    item,
                ),
            )
            if status == "parked":
                self._notify_round_cap_tx(item, now=ts)
        return True

    def _notify_round_cap_tx(self, item: str, *, now: float) -> int | None:
        row = self.get_item(item)
        if not round_cap_park(row):
            return None
        prefix = cap_notice_identity(row)
        for event in self._conn.execute("SELECT * FROM inbox_events WHERE item=? AND category='needs_you' AND resolved=0", (item,)):
            if event['summary'].startswith('Attempt limit reached: ') and event['detail'].startswith(prefix):
                return event['id']
        review = self._conn.execute("SELECT notes FROM reviews WHERE item=? AND spec_sha256 IS ? ORDER BY id DESC LIMIT 1",
                                    (item, row.spec_sha256)).fetchone()
        findings = review['notes'] if review else (row.diagnosis_note or 'See the latest run for its failure evidence.')
        return self._add_inbox_event_tx(category='needs_you', item=item,
            summary=f"Attempt limit reached: {row.human_summary or row.title}. Stopped after {row.round_count} attempts; approval is needed to continue.",
            detail=prefix + "Review the remaining corrections and authorize another attempt, or defer this work.\n\n" + findings,
            push_notify=True, now=now)

    def notify_round_cap(self, item: str, *, now: float | None = None) -> int | None:
        """Reconcile a pre-existing cap stop without changing work or retry authority."""
        ts = time.time() if now is None else now
        with self._conn:
            self._conn.execute('BEGIN IMMEDIATE')
            return self._notify_round_cap_tx(item, now=ts)

    def expire_progress_checkpoint(self, expected: WorkItemRow, *, now: float) -> bool:
        """A checkpoint without an autonomous recovery gets a bounded owner alert."""
        with self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            row = self.get_item(expected.item)
            if (row != expected or row.status != "paused_diagnosis" or row.on_milestone
                    or row.round_count < row.max_rounds or now - row.updated_at < 900):
                return False
            if self._conn.execute("SELECT 1 FROM runs WHERE item=? AND status='running'", (row.item,)).fetchone():
                return False
            # A stopped item already waits for its replacement; parking it would overwrite why and re-alert.
            if self.recovery_stop(row.item) is not None:
                return False
            self._conn.execute("UPDATE work_items SET status='parked', park_reason=?, updated_at=? WHERE item=?",
                (f"reached {row.max_rounds}-round cap (progress assessment or autonomous repair unavailable after 15 minutes)", now, row.item))
            self._notify_round_cap_tx(row.item, now=now)
            return True

    def continue_after_checkpoint(self, expected: WorkItemRow, *, evidence: str, fix_scope: str, now: float | None = None) -> None:
        """Authorize one attempt after a current Steward convergence assessment."""
        if not evidence.strip() or not fix_scope.strip():
            raise ValueError("checkpoint requires progress evidence and a concrete next approach")
        ts = time.time() if now is None else now
        with self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            row = self.get_item(expected.item)
            if row != expected or row.status != "paused_diagnosis":
                raise ValueError("stale checkpoint assessment")
            if self._conn.execute("SELECT 1 FROM runs WHERE item=? AND status='running'", (row.item,)).fetchone():
                raise ValueError("checkpoint has an active worker")
            stop = self.recovery_stop(row.item)
            if stop is not None:
                raise ValueError(f"checkpoint cannot renew a stopped approach: {stop.reason}")
            self._conn.execute(
                "UPDATE work_items SET status='queued', max_rounds=?, consecutive_failures=0, "
                "diagnosis_note=?, park_reason=NULL, updated_at=? WHERE item=?",
                (max(row.max_rounds, row.round_count + 1),
                 "[Steward checkpoint] " + evidence + " | fix: " + fix_scope, ts, row.item))
            self._add_inbox_event_tx(category="audit", item=row.item,
                summary=f"Progress checkpoint: authorized attempt {row.round_count + 1}",
                detail=evidence + "\nNext approach: " + fix_scope, push_notify=False, now=ts)

    def lift_cap_once(self, item: str, *, extra_rounds: int = 2, now: float | None = None) -> None:
        ts = time.time() if now is None else now
        with self._immediate_tx():
            current = self.get_item(item)
            if current is None:
                raise KeyError(f"unknown item {item!r}")
            if current.cap_lifted:
                raise ValueError(f"cap was already lifted once for {item}")
            stop = self.recovery_stop(item)
            if stop is not None:
                raise ValueError(f"cap cannot be lifted for a stopped approach: {stop.reason}")
            self._conn.execute(
                """
                UPDATE work_items
                SET cap_lifted = 1,
                    max_rounds = max_rounds + ?,
                    status = CASE WHEN status = 'parked' THEN 'queued' ELSE status END,
                    park_reason = NULL,
                    updated_at = ?
                WHERE item = ?
                """,
                (extra_rounds, ts, item),
            )

    def latest_score_gap(self, item: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT * FROM score_gaps WHERE app_item = ? ORDER BY id DESC LIMIT 1", (item,)
        ).fetchone()
        return dict(row) if row else None

    def score_gap_resolution(self, gap_id: int) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT * FROM score_gap_resolutions WHERE gap_id = ? ORDER BY id DESC LIMIT 1", (gap_id,)
        ).fetchone()
        return dict(row) if row else None

    def record_score_gap(
        self,
        *,
        app_item: str,
        compiler_item: str,
        construct: str,
        why: str,
        repro: str,
        head_sha: str,
        now: float | None = None,
    ) -> str:
        ts = time.time() if now is None else now
        with self._conn:
            return self._record_score_gap_tx(app_item=app_item, compiler_item=compiler_item,
                construct=construct, why=why, repro=repro, head_sha=head_sha, ts=ts)

    def _record_score_gap_tx(self, *, app_item: str, compiler_item: str, construct: str,
                             why: str, repro: str, head_sha: str, ts: float) -> str:
        receipt = self._conn.execute(
            """
            INSERT INTO score_gaps (app_item, compiler_item, construct, why, repro, head_sha, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (app_item, compiler_item, construct, why, repro, head_sha, ts),
        )
        compiler_item = f"{compiler_item}-{receipt.lastrowid}"
        self._conn.execute("UPDATE score_gaps SET compiler_item = ? WHERE id = ?",
                           (compiler_item, receipt.lastrowid))
        self._conn.execute(
            """
            INSERT INTO work_items (
                item, title, tier, task_class, requires_spec, on_milestone,
                status, max_rounds, created_at, updated_at
            ) VALUES (?, ?, 1, 'compiler_k3_core', 1, 1, 'queued', 4, ?, ?)
            ON CONFLICT(item) DO NOTHING
            """,
            (
                compiler_item,
                f"Score gap for {app_item}: {construct}",
                ts,
                ts,
            ),
        )
        return compiler_item

    def park_steward_gap(self, expected: WorkItemRow, *, construct: str, evidence: str,
                         diagnosis: str, now: float | None = None) -> str:
        """Atomically submit an unverified compiler claim without approving work."""
        ts = time.time() if now is None else now
        with self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            if expected.status not in {"paused_diagnosis", "paused_escalated", "queued", "parked"} or self.get_item(expected.item) != expected:
                raise ValueError("stale Steward compiler claim")
            if self._conn.execute("SELECT 1 FROM runs WHERE item=? AND status='running' LIMIT 1", (expected.item,)).fetchone():
                raise ValueError("active worker owns Steward compiler claim")
            compiler_item = self._record_score_gap_tx(app_item=expected.item,
                compiler_item=f"GAP-{expected.item}", construct=construct, why=diagnosis,
                repro=evidence, head_sha=expected.head_sha or "unknown", ts=ts)
            self._conn.execute("UPDATE work_items SET status='parked_score_gap', park_reason=?, diagnosis_note=?, updated_at=? WHERE item=?",
                (f"SCORE_GAP ({compiler_item}): {construct}", diagnosis, ts, expected.item))
        return compiler_item

    def _add_inbox_event_tx(
        self,
        *,
        category: str,
        item: str,
        summary: str,
        detail: str,
        push_notify: bool,
        now: float,
        proxy_decision_id: int | None = None,
    ) -> int:
        cur = self._conn.execute(
            """
            INSERT INTO inbox_events (category, item, summary, detail, push_notify, resolved, created_at, proxy_decision_id)
            VALUES (?, ?, ?, ?, ?, 0, ?, ?)
            """,
            (category, item, summary, detail, 1 if push_notify else 0, now, proxy_decision_id),
        )
        return int(cur.lastrowid or 0)

    def add_inbox_event(
        self,
        *,
        category: str,
        item: str,
        summary: str,
        detail: str,
        push_notify: bool = False,
        now: float | None = None,
        proxy_decision_id: int | None = None,
    ) -> int:
        ts = time.time() if now is None else now
        with self._conn:
            return self._add_inbox_event_tx(
                category=category,
                item=item,
                summary=summary,
                detail=detail,
                push_notify=push_notify,
                now=ts,
                proxy_decision_id=proxy_decision_id,
            )

    def resolve_inbox_event(self, event_id: int, resolution: str, *, now: float | None = None) -> None:
        ts = time.time() if now is None else now
        with self._conn:
            self._conn.execute(
                """
                UPDATE inbox_events
                SET resolved = 1, resolution = ?, resolved_at = ?
                WHERE id = ? AND resolved = 0
                """,
                (resolution, ts, event_id),
            )

    def resolve_budget_trips(self, item: str, resolution: str, *, now: float | None = None) -> None:
        ts = time.time() if now is None else now
        with self._conn:
            self._conn.execute(
                """
                UPDATE inbox_events
                SET resolved = 1, resolution = ?, resolved_at = ?
                WHERE item = ? AND category = 'budget_trip' AND resolved = 0
                """,
                (resolution, ts, item),
            )

    def open_landing_capacity_incident(self) -> sqlite3.Row | None:
        return self._conn.execute(
            "SELECT id, detail FROM inbox_events WHERE category = 'landing_capacity' AND resolved = 0"
        ).fetchone()

    def _landing_capacity_notice(self, incident_id: int) -> sqlite3.Row | None:
        """The incident's owner notification, including one the owner has already resolved."""
        rows = self._conn.execute(
            "SELECT id, summary, detail FROM inbox_events WHERE category = 'needs_you' AND item = '_fleet' ORDER BY id"
        )
        return next((row for row in rows if _is_notice_for_incident(row["summary"], incident_id)), None)

    def record_landing_capacity_shortfall(
        self, *, refusal: str, ask: str, request: str, now: float | None = None,
    ) -> None:
        """Persist one open capacity incident and one owner notification for a preflight shortfall."""
        ts = time.time() if now is None else now
        with self._conn:
            if not self._conn.in_transaction:
                self._conn.execute("BEGIN IMMEDIATE")
            incident = self.open_landing_capacity_incident()
            incident_id = incident["id"] if incident else self._add_inbox_event_tx(
                category="landing_capacity", item="_fleet", summary="Landing paused for checkout disk capacity",
                detail=refusal, push_notify=False, now=ts,
            )
            if self._landing_capacity_notice(incident_id) is None:
                self._add_inbox_event_tx(
                    category="needs_you", item="_fleet",
                    summary=f"{_LANDING_SPACE_NOTICE_PREFIX}{incident_id}: {ask}",
                    detail=request, push_notify=True, now=ts,
                )

    def notify_landing_capacity_host(self, incident_id: int, *, detail: str, now: float) -> int | None:
        """Publish one owner notification per capacity incident, while that incident is open."""
        with self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            incident = self.open_landing_capacity_incident()
            if incident is None or incident["id"] != incident_id:
                return None
            existing = self._landing_capacity_notice(incident_id)
            if existing is None:
                return self._add_inbox_event_tx(
                    category="needs_you", item="_fleet", summary=f"{_LANDING_CAPACITY_NOTICE_PREFIX}{incident_id}",
                    detail=detail, push_notify=True, now=now,
                )
            # Show the archive setup beside the preflight's space request without notifying twice.
            if (existing["summary"].startswith(_LANDING_SPACE_NOTICE_PREFIX)
                    and "cargo_log_archive_dir" not in existing["detail"]):
                self._conn.execute("UPDATE inbox_events SET detail = ? WHERE id = ?",
                                   (f"{existing['detail']}\n\n{detail}", existing["id"]))
            return existing["id"]

    def _resolve_landing_capacity_tx(self, resolution: str, ts: float) -> None:
        self._conn.execute(
            """UPDATE inbox_events SET resolved = 1, resolution = ?, resolved_at = ?
               WHERE resolved = 0 AND (category = 'landing_capacity' OR (
                   category = 'needs_you' AND item = '_fleet' AND (summary LIKE ? OR summary LIKE ?)))""",
            (resolution, ts, *(f"{prefix}%" for prefix in _LANDING_CAPACITY_NOTICE_PREFIXES)),
        )

    def resolve_landing_capacity(self, resolution: str, *, now: float | None = None) -> None:
        """Close the capacity incident and its owner notification."""
        with self._conn:
            self._resolve_landing_capacity_tx(resolution, time.time() if now is None else now)

    def list_inbox_events(self, *, unresolved_only: bool = False) -> list[dict[str, Any]]:
        if unresolved_only:
            rows = self._conn.execute(
                "SELECT * FROM inbox_events WHERE resolved = 0 ORDER BY id ASC"
            ).fetchall()
        else:
            rows = self._conn.execute("SELECT * FROM inbox_events ORDER BY id DESC").fetchall()
        return [dict(r) for r in rows]

    def register_canary_epoch(
        self,
        epoch_sha: str,
        *,
        runs: int = 10,
        now: float | None = None,
    ) -> None:
        ts = time.time() if now is None else now
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO canary_epochs (epoch_sha, remaining_runs, created_at)
                VALUES (?, ?, ?)
                ON CONFLICT(epoch_sha) DO UPDATE SET remaining_runs = excluded.remaining_runs
                """,
                (epoch_sha, runs, ts),
            )

    def _consume_active_canary_tx(self) -> str | None:
        row = self._conn.execute(
            """
            SELECT epoch_sha, remaining_runs FROM canary_epochs
            WHERE remaining_runs > 0
            ORDER BY created_at DESC LIMIT 1
            """
        ).fetchone()
        if row is None:
            return None
        epoch = str(row["epoch_sha"])
        self._conn.execute(
            "UPDATE canary_epochs SET remaining_runs = remaining_runs - 1 WHERE epoch_sha = ?",
            (epoch,),
        )
        return epoch

    def record_metric(
        self,
        record: RunMetricRecord,
        *,
        now: float | None = None,
    ) -> RunMetricRecord:
        ts = time.time() if now is None else now
        with self._conn:
            epoch = record.canary_epoch_sha or self._consume_active_canary_tx()
            tagged = RunMetricRecord(
                run_id=record.run_id,
                item=record.item,
                outcome=record.outcome,
                first_pass=record.first_pass,
                spec_to_land_min=record.spec_to_land_min,
                gate_wait_min=record.gate_wait_min,
                score_loc_delta=record.score_loc_delta,
                rust_loc_delta=record.rust_loc_delta,
                is_score_gap=record.is_score_gap,
                canary_epoch_sha=epoch,
            )
            self._conn.execute(
                """
                INSERT INTO metrics_ledger (
                    run_id, item, outcome, first_pass, spec_to_land_min, gate_wait_min,
                    score_loc_delta, rust_loc_delta, is_score_gap, canary_epoch_sha, recorded_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    tagged.run_id,
                    tagged.item,
                    tagged.outcome,
                    1 if tagged.first_pass else 0,
                    tagged.spec_to_land_min,
                    tagged.gate_wait_min,
                    tagged.score_loc_delta,
                    tagged.rust_loc_delta,
                    1 if tagged.is_score_gap else 0,
                    tagged.canary_epoch_sha,
                    ts,
                ),
            )
            return tagged

    def list_metrics(self) -> list[RunMetricRecord]:
        rows = self._conn.execute("SELECT * FROM metrics_ledger ORDER BY id ASC").fetchall()
        return [
            RunMetricRecord(
                run_id=str(r["run_id"]),
                item=str(r["item"]),
                outcome=str(r["outcome"]),
                first_pass=bool(r["first_pass"]),
                spec_to_land_min=r["spec_to_land_min"],
                gate_wait_min=r["gate_wait_min"],
                score_loc_delta=int(r["score_loc_delta"]),
                rust_loc_delta=int(r["rust_loc_delta"]),
                is_score_gap=bool(r["is_score_gap"]),
                canary_epoch_sha=r["canary_epoch_sha"],
            )
            for r in rows
        ]

    def compute_item_clock_estimates(self, *, now: float | None = None) -> dict[str, dict[str, float]]:
        """Compute per-item `(first_pass_hours, scaled_hours, elapsed_hours, remaining_scaled_hours)` from SQLite.

        Follows `milestone-done-means-product-checked.md`: always provide two numbers:
          1. `first_pass_hours`: single clean attempt (worker + cold review + Chair), calibrated by `melody_class`
          2. `scaled_hours`: scaled by measured failure rate (`1 / effective_pass_rate`) + batch `push_gate` wait
        """
        ts = time.time() if now is None else now
        class_priors_hr: dict[str, float] = {
            "scoped_spec_draft": 0.25,
            "mechanical_sync": 0.25,
            "single_module_rust": 0.35,
            "score_ui": 0.40,
            "score_workflow": 0.45,
            "architectural_design": 0.55,
            "cross_crate_plumbing": 0.65,
            "compiler_k3_core": 0.80,
        }

        cls_rows = self._conn.execute(
            """
            SELECT
                COALESCE(NULLIF(w.task_class, ''), NULLIF(r.task_class, ''), 'single_module_rust') AS raw_cls,
                SUM(
                    CASE
                        WHEN r.status IN ('succeeded', 'plumbing_ready')
                             AND EXISTS (
                                 SELECT 1 FROM runs prev
                                 WHERE prev.item = r.item
                                   AND prev.run_id != r.run_id
                                   AND prev.arm_key != r.arm_key
                                   AND prev.started_at < r.started_at
                                   AND prev.status IN ('stopped', 'failed')
                                   AND COALESCE(prev.exit_code, -1) NOT IN (42, 137, -2)
                             )
                        THEN 0.5
                        WHEN r.status IN ('succeeded', 'plumbing_ready') THEN 1.0
                        ELSE 0.0
                    END
                ) AS passes,
                SUM(CASE WHEN r.status = 'failed' THEN 1 ELSE 0 END) AS failures,
                AVG(CASE WHEN r.ended_at IS NOT NULL AND r.ended_at > r.started_at THEN (r.ended_at - r.started_at) / 3600.0 END) AS avg_worker_hr,
                COUNT(CASE WHEN r.ended_at IS NOT NULL AND r.ended_at > r.started_at THEN 1 END) AS dur_cnt
            FROM runs r
            LEFT JOIN work_items w ON w.item = r.item
            WHERE COALESCE(r.stage, 'build') IN ('build', 'design')
              AND COALESCE(r.exit_code, -1) NOT IN (42, 137, -15, -2)
            GROUP BY raw_cls
            """
        ).fetchall()

        cls_agg: dict[str, dict[str, float]] = {}
        total_passes = 0
        total_failures = 0
        for cr in cls_rows:
            c = normalize_melody_class(str(cr["raw_cls"]))
            p = int(cr["passes"] or 0)
            f = int(cr["failures"] or 0)
            dcnt = int(cr["dur_cnt"] or 0)
            whr = float(cr["avg_worker_hr"] or 0.0)
            total_passes += p
            total_failures += f
            cur = cls_agg.setdefault(c, {"passes": 0.0, "failures": 0.0, "dur_sum": 0.0, "dur_cnt": 0.0})
            cur["passes"] += p
            cur["failures"] += f
            cur["dur_sum"] += whr * dcnt
            cur["dur_cnt"] += dcnt

        rev_row = self._conn.execute(
            "SELECT AVG(duration_sec) / 3600.0 AS avg_rev_hr FROM phase_spans WHERE phase IN ('adversarial_review', 'review_chair') AND duration_sec > 0"
        ).fetchone()
        avg_rev_hr = float(rev_row["avg_rev_hr"] or 0.08) if rev_row else 0.08
        avg_rev_hr = min(0.30, max(0.04, avg_rev_hr))

        gate_rows = self._conn.execute(
            "SELECT duration_sec / 3600.0 AS g_hr FROM landings WHERE gate_exit_code = 0 AND duration_sec > 0 ORDER BY id DESC LIMIT 20"
        ).fetchall()
        if gate_rows:
            g_vals = sorted(float(r["g_hr"]) for r in gate_rows)
            med_gate_hr = g_vals[len(g_vals) // 2]
            gate_share_hr = max(0.03, min(0.25, med_gate_hr / 2.0))
        else:
            gate_share_hr = 0.08

        global_pass_rate = (
            max(0.25, min(1.0, (total_passes + 2.0) / (total_passes + total_failures + 3.0)))
            if (total_passes + total_failures) > 0
            else 0.70
        )

        run_elapsed_rows = self._conn.execute(
            """
            SELECT item,
                   SUM(
                       CASE
                           WHEN status = 'running' THEN MAX(0.0, ? - started_at)
                           WHEN ended_at IS NOT NULL AND ended_at > started_at THEN (ended_at - started_at)
                           ELSE 0.0
                       END
                   ) / 3600.0 AS worker_hr,
                   SUM(CASE WHEN status = 'running' THEN MAX(0.0, ? - started_at) ELSE 0.0 END) / 3600.0 AS active_hr
            FROM runs
            GROUP BY item
            """,
            (ts, ts),
        ).fetchall()
        worker_hr_by_item = {str(r["item"]): (float(r["worker_hr"] or 0.0), float(r["active_hr"] or 0.0)) for r in run_elapsed_rows}

        span_extra_rows = self._conn.execute(
            """
            SELECT item, SUM(MAX(0.0, duration_sec)) / 3600.0 AS extra_hr
            FROM phase_spans
            WHERE phase IN ('adversarial_review', 'review_chair', 'push_gate')
            GROUP BY item
            """
        ).fetchall()
        extra_hr_by_item = {str(r["item"]): float(r["extra_hr"] or 0.0) for r in span_extra_rows}

        out: dict[str, dict[str, float]] = {}
        for row in self.list_items():
            cls_name = normalize_melody_class(row.task_class)
            prior_hr = class_priors_hr.get(cls_name, 0.40)
            c_stat = cls_agg.get(cls_name)
            if abs(float(row.estimated_hours) - 1.0) > 1e-6:
                first_pass_hr = max(0.10, float(row.estimated_hours))
            elif c_stat and c_stat["dur_cnt"] >= 2:
                meas_attempt_hr = (c_stat["dur_sum"] / c_stat["dur_cnt"]) + avg_rev_hr
                first_pass_hr = max(0.15, min(2.5, 0.5 * prior_hr + 0.5 * meas_attempt_hr))
            else:
                first_pass_hr = prior_hr

            if c_stat and (c_stat["passes"] + c_stat["failures"]) >= 2:
                cls_rate = (c_stat["passes"] + 2.0) / (c_stat["passes"] + c_stat["failures"] + 3.0)
                eff_rate = max(0.25, min(1.0, 0.6 * cls_rate + 0.4 * global_pass_rate))
            else:
                eff_rate = global_pass_rate

            scaled_hr = first_pass_hr / eff_rate + gate_share_hr
            w_hr, act_hr = worker_hr_by_item.get(row.item, (0.0, 0.0))
            elapsed_hr = w_hr + extra_hr_by_item.get(row.item, 0.0)

            if row.status == "landed":
                rem_hr = 0.0
            elif row.status == "ready_to_land":
                rem_hr = gate_share_hr
            elif row.status == "running":
                rem_hr = max(0.08, scaled_hr - min(act_hr, scaled_hr * 0.85))
            else:
                rem_hr = scaled_hr

            out[row.item] = {
                "first_pass_hours": round(first_pass_hr, 2),
                "scaled_hours": round(scaled_hr, 2),
                "elapsed_hours": round(elapsed_hr, 2),
                "remaining_scaled_hours": round(rem_hr, 2),
                "effective_class_pass_rate": round(eff_rate, 3),
            }
        return out

    def export_mobile_snapshot(self, *, now: float | None = None) -> dict[str, Any]:
        """Export live state from SQLite for the mobile Tailscale web UI and status CLI."""
        ts = time.time() if now is None else now
        needs_you = self.list_open_needs_you()
        all_items = [it for it in self.list_items() if it.status not in {"cancelled", "abandoned"}]
        groups: dict[str, dict[str, Any]] = {}
        for r_it in all_items:
            gid, gtitle = derive_item_group(r_it.item, r_it.group_id, r_it.group_title)
            g = groups.setdefault(
                gid,
                {"group_id": gid, "group_title": gtitle, "total": 0, "landed": 0, "running": 0, "queued": 0},
            )
            g["total"] += 1
            if r_it.status == "landed":
                g["landed"] += 1
            elif r_it.status == "running":
                g["running"] += 1
            else:
                g["queued"] += 1

        est_by_item = self.compute_item_clock_estimates(now=ts)
        active_by_item = {str(r["item"]): r for r in self.list_active_runs()}
        moving = []
        for row in all_items:
            gid, gtitle = derive_item_group(row.item, row.group_id, row.group_title)
            if row.status in {"running", "ready_to_land"}:
                run = active_by_item.get(row.item)
                age_min = (
                    round(max(0.0, ts - float(run["started_at"])) / 60.0, 1)
                    if run and run.get("started_at")
                    else 0.0
                )
                hb_sec = (
                    round(max(0.0, ts - float(run["last_heartbeat_at"])), 0)
                    if run and run.get("last_heartbeat_at")
                    else None
                )
                moving.append(
                    {
                        "item": row.item,
                        "group_id": gid,
                        "group_title": gtitle,
                        "run_id": run.get("run_id") if run else None,
                        "log_path": run.get("log_path") if run else None,
                        "base_sha": run.get("base_sha") if run else None,
                        "title": row.title,
                        "task_class": normalize_melody_class(row.task_class),
                        "status": row.status,
                        "round": row.round_count,
                        "max_rounds": row.max_rounds,
                        "model": run.get("model") if run else None,
                        "effort": run.get("effort") if run else None,
                        "pool": run.get("pool") if run else None,
                        "phase": run.get("current_phase") if run else row.status,
                        "pc_job_id": run.get("pc_job_id") if run else None,
                        "age_min": age_min,
                        "heartbeat_age_sec": hb_sec,
                        **est_by_item.get(row.item, {}),
                    }
                )
        by_item_map = {it.item: it for it in all_items}
        queued_or_paused = []
        for row in all_items:
            if row.status not in {"running", "ready_to_land", "landed"}:
                gid, gtitle = derive_item_group(row.item, row.group_id, row.group_title)
                waiting_on = [
                    dep for dep in row.depends_on
                    if by_item_map.get(dep) is None
                    or (
                        by_item_map[dep].status != "landed"
                        and not (not row.requires_landed_dependencies
                                 and by_item_map[dep].status == "ready_to_land" and bool(by_item_map[dep].head_sha))
                    )
                ] if row.status == "queued" and row.depends_on else []
                queued_or_paused.append(
                    {
                        "item": row.item,
                        "group_id": gid,
                        "group_title": gtitle,
                        "title": row.title,
                        "task_class": normalize_melody_class(row.task_class),
                        "status": row.status,
                        "round": row.round_count,
                        "max_rounds": row.max_rounds,
                        "last_failure_sig": row.last_failure_sig,
                        "waiting_on": waiting_on,
                        **est_by_item.get(row.item, {}),
                    }
                )
        landed = [
            {
                "item": row.item,
                "title": row.title,
                "head_sha": row.head_sha,
                "review_verdict": row.review_verdict,
                **est_by_item.get(row.item, {}),
            }
            for row in all_items
            if row.status == "landed"
        ]
        left_to_milestone = []
        for row in all_items:
            if row.on_milestone and row.status != "landed":
                gid, gtitle = derive_item_group(row.item, row.group_id, row.group_title)
                est_info = est_by_item.get(row.item, {})
                left_to_milestone.append(
                    {
                        "item": row.item,
                        "group_id": gid,
                        "group_title": gtitle,
                        "title": row.title,
                        "status": row.status,
                        "tier": row.tier,
                        "estimated_hours": est_info.get("first_pass_hours", row.estimated_hours),
                        **est_info,
                    }
                )
        return {
            "needs_you": needs_you,
            "groups": groups,
            "moving": moving,
            "queued_or_paused": queued_or_paused,
            "landed": landed,
            "left_to_milestone": left_to_milestone,
            "push_required": bool(any(e["push_notify"] for e in needs_you)),
        }

    def enqueue_compiler_item_if_absent(
        self,
        compiler_item: str,
        title: str,
        *,
        now: float | None = None,
    ) -> None:
        ts = time.time() if now is None else now
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO work_items (
                    item, title, tier, task_class, requires_spec, on_milestone,
                    status, max_rounds, created_at, updated_at
                ) VALUES (?, ?, 1, 'compiler_k3_core', 1, 1, 'queued', 4, ?, ?)
                ON CONFLICT(item) DO NOTHING
                """,
                (compiler_item, title, ts, ts),
            )

    def save_bandit_posterior(self, post: ArmPosterior, *, now: float | None = None) -> None:
        ts = time.time() if now is None else now
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO bandit_posteriors (
                    arm_key, task_class, model, effort, pool, tier,
                    alpha, beta, observations, ewma_quota_pct, ewma_wall_min, ewma_cost_usd, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(arm_key) DO UPDATE SET
                    alpha = excluded.alpha,
                    beta = excluded.beta,
                    observations = excluded.observations,
                    ewma_quota_pct = excluded.ewma_quota_pct,
                    ewma_wall_min = excluded.ewma_wall_min,
                    ewma_cost_usd = excluded.ewma_cost_usd,
                    updated_at = excluded.updated_at
                """,
                (
                    post.arm.arm_key,
                    post.arm.task_class,
                    post.arm.model,
                    post.arm.effort,
                    post.arm.pool,
                    post.arm.tier,
                    post.alpha,
                    post.beta,
                    post.observations,
                    post.ewma_quota_pct,
                    post.ewma_wall_min,
                    max(0.005, float(post.ewma_cost_usd)),
                    ts,
                ),
            )

    def load_bandit_posteriors(self) -> list[tuple[ArmSpec, dict[str, Any]]]:
        rows = self._conn.execute("SELECT * FROM bandit_posteriors ORDER BY arm_key ASC").fetchall()
        out: list[tuple[ArmSpec, dict[str, Any]]] = []
        for r in rows:
            arm = ArmSpec(
                task_class=str(r["task_class"]),
                model=str(r["model"]),
                effort=str(r["effort"]),
                pool=str(r["pool"]),
                tier=int(r["tier"]),
            )
            out.append(
                (
                    arm,
                    {
                        "alpha": float(r["alpha"]),
                        "beta": float(r["beta"]),
                        "observations": int(r["observations"]),
                        "ewma_quota_pct": float(r["ewma_quota_pct"]),
                        "ewma_wall_min": float(r["ewma_wall_min"]),
                    },
                )
            )
        return out

    def list_learning_periods(self) -> list[dict[str, Any]]:
        return [dict(row) for row in self._conn.execute("""
            SELECT *, LEAD(started_at) OVER (ORDER BY started_at) AS ended_at
            FROM learning_periods ORDER BY started_at DESC
        """)]

    def learning_period(self, period_id: int | None = None) -> dict[str, Any]:
        periods = self.list_learning_periods()
        if period_id is None:
            return periods[0]
        for period in periods:
            if period['id'] == period_id:
                return period
        raise ValueError(f"Unknown learning period: {period_id}")

    def start_learning_period(self, name: str, reason: str, *, now: float | None = None) -> dict[str, Any]:
        if not name.strip() or not reason.strip():
            raise ValueError("A learning period needs a name and a methodology-change reason")
        stamp = time.time() if now is None else now
        with self._conn:
            cursor = self._conn.execute("""
                INSERT INTO learning_periods (name, reason, started_at)
                SELECT ?, ?, ? WHERE ? > (SELECT MAX(started_at) FROM learning_periods)
            """, (name.strip(), reason.strip(), stamp, stamp))
            if cursor.rowcount != 1:
                raise ValueError("A new learning period must start after the current period")
            period_id = cursor.lastrowid
        return self.learning_period(period_id)

    def run_in_active_learning_period(self, run_id: str | None) -> bool:
        run = self.get_run(run_id) if run_id else None
        return run is None or run['started_at'] >= self.learning_period()['started_at']

    def list_learning_runs(self, period_id: int | None = None, *, limit: int = 8) -> list[dict[str, Any]]:
        period = self.learning_period(period_id)
        rows = self._conn.execute("""
            SELECT * FROM runs WHERE started_at >= ? AND started_at < ?
            ORDER BY started_at DESC LIMIT ?
        """, (period['started_at'], period['ended_at'] or float('inf'), limit))
        return [dict(row) for row in rows]

    def _learning_sources(self, period_id: int | None) -> tuple[str, tuple[float, float]]:
        """Keep a run and its later assessments in the period where it started.

        Roles without a worker run use their own recorded decision timestamp.
        Later outcomes can still grade a decision within its original period.
        """
        period = self.learning_period(period_id)
        ctes = [
            "learning_bounds AS (SELECT ? AS lo, ? AS hi)",
            """learning_runs AS (
                SELECT *, CASE WHEN est_cost_usd > 0 AND (pool != 'codex' OR cost_reliable = 1)
                               THEN est_cost_usd END AS learning_cost_usd
                FROM runs WHERE started_at >= (SELECT lo FROM learning_bounds)
                  AND started_at < (SELECT hi FROM learning_bounds)
            )""",
        ]
        for table, pool_column in (("reviews", "reviewer_pool"), ("role_arm_outcomes", "pool"),
                                   ("chair_rulings", "chair_pool"), ("steward_actions", "steward_pool")):
            ctes.append(f"""learning_{table} AS (
                SELECT v.*, CASE WHEN v.est_cost_usd > 0 AND (v.{pool_column} != 'codex' OR v.cost_reliable = 1)
                                 THEN v.est_cost_usd END AS learning_cost_usd
                FROM {table} v LEFT JOIN runs r ON r.run_id = v.run_id
                WHERE COALESCE(r.started_at, v.created_at) >= (SELECT lo FROM learning_bounds)
                  AND COALESCE(r.started_at, v.created_at) < (SELECT hi FROM learning_bounds)
            )""")
        return "WITH " + ",\n".join(ctes) + "\n", (period['started_at'], period['ended_at'] or float('inf'))

    def query_arm_trial_items(self, period_id: int | None = None) -> dict[str, set[str]]:
        """Exposure counts distinct tasks, including in-flight worker attempts."""
        sources, bounds = self._learning_sources(period_id)
        rows = self._conn.execute(sources + """
            SELECT CASE WHEN COALESCE(r.stage, 'build') = 'build'
                        THEN COALESCE(NULLIF(w.task_class, ''), r.task_class)
                        ELSE COALESCE(NULLIF(r.task_class, ''), r.stage) END AS cls,
                   r.pool, r.model, COALESCE(NULLIF(r.effort, ''), 'high') AS effort, r.item
            FROM learning_runs r LEFT JOIN work_items w ON w.item = r.item
            UNION
            SELECT stage, reviewer_pool, reviewer_model, reviewer_effort, item FROM learning_reviews
            UNION
            SELECT melody_class, pool, model, effort, item FROM learning_role_arm_outcomes
            UNION
            SELECT 'review_chair', chair_pool, chair_model, chair_effort, item FROM learning_chair_rulings
            UNION
            SELECT 'diagnosis', steward_pool, steward_model, steward_effort, item FROM learning_steward_actions
        """, bounds).fetchall()
        trials: dict[str, set[str]] = {}
        for row in rows:
            if row['cls'] and row['model'] and row['pool']:
                key = f"{normalize_melody_class(row['cls'])}:{row['model']}:{row['effort'] or 'high'}:{row['pool']}"
                trials.setdefault(key, set()).add(row['item'])
        return trials

    def query_live_arm_stats(self, period_id: int | None = None) -> list[dict[str, Any]]:
        """Live `<1ms` SQLite aggregation over `runs` + `reviews` grouped by `(melody_class, pool, model, effort)`.

        Excludes zero-penalty `SCORE_GAP` (`exit 42`) and host signal aborts (`137`, `-15`).
        Because `build` runs join `work_items.task_class`, re-labeling items via `reclassify_items()`
        immediately regroups historical stats without any posterior cache rebuild.
        """
        sources, bounds = self._learning_sources(period_id)
        run_rows = self._conn.execute(
            sources + """
            SELECT
                CASE
                    WHEN COALESCE(r.stage, 'build') = 'build'
                        THEN COALESCE(NULLIF(w.task_class, ''), NULLIF(r.task_class, ''), 'single_module_rust')
                    ELSE COALESCE(NULLIF(r.task_class, ''), r.stage, 'single_module_rust')
                END AS melody_class,
                r.pool AS pool,
                r.model AS model,
                NULLIF(r.effort, '') AS raw_effort,
                SUM(
                    CASE
                        WHEN r.status IN ('succeeded', 'plumbing_ready')
                             AND EXISTS (
                                 SELECT 1 FROM runs prev
                                 WHERE prev.item = r.item
                                   AND prev.run_id != r.run_id
                                   AND prev.arm_key != r.arm_key
                                   AND prev.started_at < r.started_at
                                   AND prev.status IN ('stopped', 'failed')
                                   AND COALESCE(prev.exit_code, -1) NOT IN (42, 137, -2)
                             )
                        THEN 0.5
                        WHEN r.status IN ('succeeded', 'plumbing_ready') THEN 1.0
                        ELSE 0.0
                    END
                ) AS passes,
                SUM(
                    CASE
                        WHEN r.status = 'failed' THEN 1
                        WHEN r.status = 'stopped'
                             AND EXISTS (
                                 SELECT 1 FROM steward_actions sa
                                 WHERE sa.run_id = r.run_id
                                   AND sa.incident_kind = 'runaway_lane'
                             )
                        THEN 1
                        ELSE 0
                    END
                ) AS failures,
                SUM(CASE WHEN r.quota_delta_pct IS NOT NULL AND r.quota_delta_pct > 0 THEN r.quota_delta_pct ELSE 0.0 END) AS quota_sum,
                SUM(CASE WHEN r.quota_delta_pct IS NOT NULL AND r.quota_delta_pct > 0 THEN 1 ELSE 0 END) AS quota_cnt,
                SUM(CASE WHEN r.ended_at IS NOT NULL AND r.ended_at > r.started_at THEN (r.ended_at - r.started_at) / 60.0 ELSE 0.0 END) AS wall_sum,
                SUM(CASE WHEN r.ended_at IS NOT NULL AND r.ended_at > r.started_at THEN 1 ELSE 0 END) AS wall_cnt,
                SUM(r.learning_cost_usd) AS cost_sum, COUNT(r.learning_cost_usd) AS cost_cnt
            FROM learning_runs r
            LEFT JOIN work_items w ON w.item = r.item
            WHERE (
                (r.status IN ('succeeded', 'plumbing_ready', 'failed')
                 AND COALESCE(r.exit_code, -1) NOT IN (42, 137, -15, -2))
                OR (r.status = 'stopped'
                    AND EXISTS (
                        SELECT 1 FROM steward_actions sa
                        WHERE sa.run_id = r.run_id
                          AND sa.incident_kind = 'runaway_lane'
                    ))
            )
              AND r.pool IS NOT NULL AND r.model IS NOT NULL
            GROUP BY melody_class, r.pool, r.model, raw_effort
            """, bounds
        ).fetchall()

        rev_rows = self._conn.execute(
            sources + """
            SELECT
                COALESCE(NULLIF(rv.stage, ''), 'diff_review') AS melody_class,
                rv.reviewer_pool AS pool,
                rv.reviewer_model AS model,
                NULLIF(rv.reviewer_effort, '') AS raw_effort,
                SUM(
                    CASE
                        WHEN rv.verdict = 'approve'
                             AND COALESCE(NULLIF(rv.stage, ''), 'diff_review') = 'diff_review'
                             AND rn.status IN ('succeeded', 'plumbing_ready')
                             AND w.status = 'landed'
                        THEN 1
                        WHEN rv.verdict = 'approve'
                             AND rv.stage = 'design_review'
                             AND (
                                 (w.status = 'landed' AND rn.status IN ('succeeded', 'plumbing_ready'))
                                 OR EXISTS (
                                     SELECT 1 FROM inbox_events ie
                                     WHERE ie.item = rv.item
                                       AND ie.category = 'needs_you'
                                       AND ie.created_at >= rv.created_at - 5.0
                                       AND ie.created_at <= rv.created_at + 60.0
                                       AND ie.resolution LIKE 'approved:%'
                                 )
                             )
                        THEN 1
                        ELSE 0
                    END
                ) AS passes,
                SUM(
                    CASE
                        WHEN rv.verdict = 'approve'
                             AND COALESCE(NULLIF(rv.stage, ''), 'diff_review') = 'diff_review'
                             AND (
                                 rn.status = 'failed'
                                 OR COALESCE(rn.failure_class, '') LIKE 'gate_%'
                                 OR EXISTS (
                                     SELECT 1 FROM inbox_events ie
                                     WHERE ie.item = rv.item
                                       AND ie.created_at >= rv.created_at - 5.0
                                       AND (ie.resolution LIKE 'superseded%' OR ie.resolution LIKE 'feedback(%')
                                 )
                             )
                        THEN 1
                        WHEN rv.verdict = 'approve'
                             AND rv.stage = 'design_review'
                             AND EXISTS (
                                 SELECT 1 FROM inbox_events ie
                                 WHERE ie.item = rv.item
                                   AND ie.category = 'needs_you'
                                   AND ie.created_at >= rv.created_at - 5.0
                                   AND ie.created_at <= rv.created_at + 60.0
                                   AND (ie.resolution LIKE 'superseded%' OR ie.resolution LIKE 'feedback(%')
                             )
                        THEN 1
                        ELSE 0
                    END
                ) AS failures,
                0.0 AS quota_sum,
                0 AS quota_cnt,
                SUM(CASE WHEN rv.duration_sec > 0 THEN rv.duration_sec / 60.0 ELSE 0.0 END) AS wall_sum,
                SUM(CASE WHEN rv.duration_sec > 0 THEN 1 ELSE 0 END) AS wall_cnt,
                SUM(rv.learning_cost_usd) AS cost_sum, COUNT(rv.learning_cost_usd) AS cost_cnt
            FROM learning_reviews rv
            LEFT JOIN runs rn ON rn.run_id = rv.run_id
            LEFT JOIN work_items w ON w.item = rv.item
            WHERE rv.reviewer_pool NOT IN ('mechanical', 'injected')
              AND INSTR(rv.reviewer_pool, '+') = 0
            GROUP BY melody_class, rv.reviewer_pool, rv.reviewer_model, raw_effort
            """, bounds
        ).fetchall()

        role_rows = self._conn.execute(
            sources + """
            SELECT
                melody_class,
                pool,
                model,
                NULLIF(effort, '') AS raw_effort,
                SUM(CASE WHEN succeeded = 1 THEN 1 ELSE 0 END) AS passes,
                SUM(CASE WHEN succeeded = 0 THEN 1 ELSE 0 END) AS failures,
                SUM(CASE WHEN quota_delta_pct > 0 THEN quota_delta_pct ELSE 0.0 END) AS quota_sum,
                SUM(CASE WHEN quota_delta_pct > 0 THEN 1 ELSE 0 END) AS quota_cnt,
                SUM(CASE WHEN duration_sec > 0 THEN duration_sec / 60.0 ELSE 0.0 END) AS wall_sum,
                SUM(CASE WHEN duration_sec > 0 THEN 1 ELSE 0 END) AS wall_cnt,
                SUM(learning_cost_usd) AS cost_sum, COUNT(learning_cost_usd) AS cost_cnt
            FROM learning_role_arm_outcomes
            WHERE pool NOT IN ('mechanical', 'injected', 'injected-chair')
              AND melody_class != 'diagnosis'
            GROUP BY melody_class, pool, model, raw_effort
            """, bounds
        ).fetchall()

        # Repeated diagnoses cannot all claim the same recovery. Legacy role
        # rewards are ignored; only the next run after a rerun action is evidence.
        diagnosis_rows = self._conn.execute(
            sources + """
            , evidence AS (
                SELECT sa.*, (
                    SELECT r.run_id FROM runs r
                    WHERE r.item = sa.item AND r.started_at > sa.created_at
                    ORDER BY r.started_at, r.run_id LIMIT 1
                ) AS successor
                FROM learning_steward_actions sa
                WHERE sa.steward_pool NOT IN ('mechanical', 'injected-steward')
            ), graded AS (
                SELECT e.*, r.status AS result_status, r.exit_code AS result_exit,
                    (e.action = 'rerun' AND NOT EXISTS (
                        SELECT 1 FROM steward_actions later
                        WHERE later.item = e.item AND later.id > e.id
                          AND later.created_at < r.started_at
                    )) AS attributable
                FROM evidence e LEFT JOIN runs r ON r.run_id = e.successor
            )
            SELECT 'diagnosis' AS melody_class, steward_pool AS pool,
                steward_model AS model, steward_effort AS raw_effort,
                SUM(CASE WHEN attributable AND result_status IN ('succeeded', 'plumbing_ready') THEN 1 ELSE 0 END) AS passes,
                SUM(CASE WHEN attributable AND result_status = 'failed'
                    AND COALESCE(result_exit, -1) NOT IN (42, 137, -15, -2) THEN 1 ELSE 0 END) AS failures,
                0.0 AS quota_sum, 0 AS quota_cnt,
                SUM(duration_sec / 60.0) AS wall_sum, COUNT(*) AS wall_cnt,
                SUM(learning_cost_usd) AS cost_sum, COUNT(learning_cost_usd) AS cost_cnt
            FROM graded GROUP BY steward_pool, steward_model, steward_effort
            """, bounds
        ).fetchall()

        chair_rows = self._conn.execute(
            sources + """
            SELECT
                'review_chair' AS melody_class,
                cr.chair_pool AS pool,
                cr.chair_model AS model,
                NULLIF(cr.chair_effort, '') AS raw_effort,
                SUM(
                    CASE
                        WHEN cr.final_verdict = 'approve'
                             AND w.status = 'landed'
                             AND COALESCE(rn.failure_class, '') NOT LIKE 'gate_%'
                        THEN 1
                        WHEN cr.final_verdict = 'reject'
                             AND w.status IN ('ready_to_land', 'landed')
                        THEN 1
                        ELSE 0
                    END
                ) AS passes,
                SUM(
                    CASE
                        WHEN cr.final_verdict = 'approve'
                             AND (COALESCE(rn.failure_class, '') LIKE 'gate_%' OR rn.status = 'failed')
                        THEN 1
                        WHEN cr.final_verdict = 'reject'
                             AND w.status = 'parked'
                        THEN 1
                        ELSE 0
                    END
                ) AS failures,
                0.0 AS quota_sum,
                0 AS quota_cnt,
                SUM(CASE WHEN cr.duration_sec > 0 THEN cr.duration_sec / 60.0 ELSE 0.0 END) AS wall_sum,
                SUM(CASE WHEN cr.duration_sec > 0 THEN 1 ELSE 0 END) AS wall_cnt,
                SUM(cr.learning_cost_usd) AS cost_sum, COUNT(cr.learning_cost_usd) AS cost_cnt
            FROM learning_chair_rulings cr
            LEFT JOIN runs rn ON rn.run_id = cr.run_id
            LEFT JOIN work_items w ON w.item = cr.item
            WHERE cr.chair_pool NOT IN ('mechanical', 'injected', 'injected-chair')
            GROUP BY cr.chair_pool, cr.chair_model, raw_effort
            """, bounds
        ).fetchall()

        alias_models: dict[str, tuple[str, str | None]] = {
            "gpt-6.2-astra": ("astra", None),
            "gpt-6.3-astra": ("astra", None),
            "gpt-6.2-sol": ("sol", None),
            "gpt-6.1-terra": ("terra", None),
            "gemini-4-hydrogen-high": ("hydrogen", "high"),
            "gemini-4-hydrogen-xhigh": ("hydrogen", "xhigh"),
            "gemini-4-neon-medium": ("neon", "medium"),
            "gemini-4-neon-high": ("neon", "high"),
            "gemini-4-neon-xhigh": ("neon", "xhigh"),
            "gemini-4-carbon-medium": ("carbon", "medium"),
            "gemini-4-carbon-high": ("carbon", "high"),
        }
        merged: dict[tuple[str, str, str, str], dict[str, Any]] = {}
        for raw in [*run_rows, *rev_rows, *role_rows, *chair_rows, *diagnosis_rows]:
            cls_name = normalize_melody_class(str(raw["melody_class"]))
            pool = str(raw["pool"])
            raw_m = str(raw["model"])
            model, implied_effort = alias_models.get(raw_m, (raw_m, None))
            effort = str(raw["raw_effort"] or implied_effort or "high")
            key = (cls_name, pool, model, effort)
            passes = float(raw["passes"] or 0.0)
            failures = float(raw["failures"] or 0.0)
            c_sum = float(raw["cost_sum"] or 0.0)
            c_cnt = int(raw["cost_cnt"] or 0)
            if passes + failures <= 0 and c_cnt <= 0:
                continue
            q_sum = float(raw["quota_sum"] or 0.0)
            q_cnt = int(raw["quota_cnt"] or 0)
            w_sum = float(raw["wall_sum"] or 0.0)
            w_cnt = int(raw["wall_cnt"] or 0)
            cur = merged.get(key)
            if cur is None:
                merged[key] = {
                    "melody_class": cls_name,
                    "pool": pool,
                    "model": model,
                    "effort": effort,
                    "passes": passes,
                    "failures": failures,
                    "q_sum": q_sum,
                    "q_cnt": q_cnt,
                    "w_sum": w_sum,
                    "w_cnt": w_cnt,
                    "c_sum": c_sum,
                    "c_cnt": c_cnt,
                }
            else:
                cur["passes"] += passes
                cur["failures"] += failures
                cur["q_sum"] += q_sum
                cur["q_cnt"] += q_cnt
                cur["w_sum"] += w_sum
                cur["w_cnt"] += w_cnt
                cur["c_sum"] += c_sum
                cur["c_cnt"] += c_cnt

        out: list[dict[str, Any]] = []
        for entry in merged.values():
            out.append(
                {
                    "melody_class": entry["melody_class"],
                    "pool": entry["pool"],
                    "model": entry["model"],
                    "effort": entry["effort"],
                    "passes": entry["passes"],
                    "failures": entry["failures"],
                    "avg_quota_pct": (entry["q_sum"] / entry["q_cnt"]) if entry["q_cnt"] > 0 else None,
                    "avg_wall_min": (entry["w_sum"] / entry["w_cnt"]) if entry["w_cnt"] > 0 else None,
                    "avg_cost_usd": (entry["c_sum"] / entry["c_cnt"]) if entry["c_cnt"] > 0 else None,
                }
            )
        return out

    def learning_progress_records(self) -> dict[str, list[dict[str, Any]]]:
        """Raw durable observations for descriptive, cross-period task cohorts."""
        return {
            "runs": [dict(r) for r in self._conn.execute(
                "SELECT r.*, w.status AS item_status FROM runs r "
                "LEFT JOIN work_items w ON w.item = r.item "
                "WHERE COALESCE(r.stage, 'build') = 'build' ORDER BY r.started_at, r.run_id"
            )],
            "landings": [dict(r) for r in self._conn.execute(
                "SELECT items_json, created_at FROM landings "
                "WHERE gate_exit_code = 0 AND landed_sha IS NOT NULL ORDER BY created_at"
            )],
        }

    def query_class_diff_calibration(self) -> list[dict[str, Any]]:
        """Compare pre-run sealed `melody_class` against actual post-run diff files/crates."""
        rows = self._conn.execute(
            """
            SELECT
                COALESCE(NULLIF(w.task_class, ''), NULLIF(r.task_class, ''), 'single_module_rust') AS melody_class,
                COUNT(*) AS runs_with_diff,
                AVG(r.changed_files_count) AS avg_files,
                AVG(r.changed_crates_count) AS avg_crates,
                MAX(r.changed_crates_count) AS max_crates,
                SUM(CASE WHEN r.changed_crates_count >= 2 THEN 1 ELSE 0 END) AS multi_crate_runs
            FROM runs r
            LEFT JOIN work_items w ON w.item = r.item
            WHERE COALESCE(r.stage, 'build') = 'build'
              AND r.changed_files_count IS NOT NULL
            GROUP BY melody_class
            ORDER BY melody_class ASC
            """
        ).fetchall()
        grouped: dict[str, dict[str, float]] = {}
        for r in rows:
            cls_name = normalize_melody_class(str(r["melody_class"]))
            total = int(r["runs_with_diff"] or 0)
            if total <= 0:
                continue
            files_sum = float(r["avg_files"] or 0.0) * total
            crates_sum = float(r["avg_crates"] or 0.0) * total
            max_c = int(r["max_crates"] or 0)
            multi = int(r["multi_crate_runs"] or 0)
            cur = grouped.get(cls_name)
            if cur is None:
                grouped[cls_name] = {
                    "total": float(total),
                    "files_sum": files_sum,
                    "crates_sum": crates_sum,
                    "max_crates": float(max_c),
                    "multi": float(multi),
                }
            else:
                cur["total"] += total
                cur["files_sum"] += files_sum
                cur["crates_sum"] += crates_sum
                cur["max_crates"] = max(cur["max_crates"], float(max_c))
                cur["multi"] += multi
        out: list[dict[str, Any]] = []
        for cls_name in sorted(grouped):
            g = grouped[cls_name]
            tot = int(g["total"])
            multi_cnt = int(g["multi"])
            drift = cls_name in {"mechanical_sync", "single_module_rust"} and multi_cnt > 0
            out.append(
                {
                    "melody_class": cls_name,
                    "runs_with_diff": tot,
                    "avg_files": round(g["files_sum"] / tot, 1),
                    "avg_crates": round(g["crates_sum"] / tot, 1),
                    "max_crates": int(g["max_crates"]),
                    "multi_crate_runs": multi_cnt,
                    "scope_drift_flagged": drift,
                }
            )
        return out

    def record_host_samples(
        self,
        samples: list[dict[str, Any]],
        *,
        retention_days: float = 7.0,
        now: float | None = None,
    ) -> None:
        if not samples:
            return
        ts = time.time() if now is None else now
        cutoff = ts - (retention_days * 86400.0)
        with self._conn:
            for s in samples:
                self._conn.execute(
                    """
                    INSERT INTO host_samples (
                        host_id, label, hostname, sampled_at, reachable, cpus,
                        cpu_pct, load_1m, mem_total_gib, mem_used_gib, mem_pct,
                        disk_total_gib, disk_free_gib, disk_pct
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        str(s.get("host_id") or "local"),
                        str(s.get("label") or ""),
                        str(s.get("hostname") or "unknown"),
                        float(s.get("sampled_at") or ts),
                        1 if s.get("reachable", True) else 0,
                        max(1, int(s.get("cpus") or 1)),
                        float(s.get("cpu_pct") or 0.0),
                        float(s.get("load_1m") or 0.0),
                        float(s.get("mem_total_gib") or 0.0),
                        float(s.get("mem_used_gib") or 0.0),
                        float(s.get("mem_pct") or 0.0),
                        float(s.get("disk_total_gib") or 0.0),
                        float(s.get("disk_free_gib") or 0.0),
                        float(s.get("disk_pct") or 0.0),
                    ),
                )
            self._conn.execute("DELETE FROM host_samples WHERE sampled_at < ?", (cutoff,))

    def list_host_samples(
        self,
        *,
        since_ts: float,
        host_id: str | None = None,
    ) -> list[dict[str, Any]]:
        if host_id is not None:
            rows = self._conn.execute(
                "SELECT * FROM host_samples WHERE host_id = ? AND sampled_at >= ? ORDER BY sampled_at ASC",
                (host_id, float(since_ts)),
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM host_samples WHERE sampled_at >= ? ORDER BY sampled_at ASC",
                (float(since_ts),),
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            d["reachable"] = bool(d.get("reachable"))
            out.append(d)
        return out

    def latest_host_samples(self) -> dict[str, dict[str, Any]]:
        rows = self._conn.execute(
            """
            SELECT hs.*
            FROM host_samples hs
            INNER JOIN (
                SELECT host_id, MAX(sampled_at) AS max_ts
                FROM host_samples
                GROUP BY host_id
            ) latest ON hs.host_id = latest.host_id AND hs.sampled_at = latest.max_ts
            """
        ).fetchall()
        out: dict[str, dict[str, Any]] = {}
        for r in rows:
            d = dict(r)
            d["reachable"] = bool(d.get("reachable"))
            out[str(d["host_id"])] = d
        return out


    # --- Release Plan, Debt Register & Source Snapshots ---

    def replace_plan_registry(
        self,
        *,
        releases: list[dict[str, Any]],
        batches: list[dict[str, Any]],
        items: list[dict[str, Any]],
        debts: list[dict[str, Any]],
        obligations: list[dict[str, Any]],
        reviews: list[dict[str, Any]],
        snapshots: list[tuple[str, str, int, str]],
        now: float | None = None,
    ) -> None:
        ts = time.time() if now is None else now
        with self._conn:
            self._conn.execute("DELETE FROM plan_releases")
            self._conn.execute("DELETE FROM plan_batches")
            self._conn.execute("DELETE FROM plan_items")
            self._conn.execute("DELETE FROM debt_items")
            self._conn.execute("DELETE FROM plan_obligations")
            self._conn.execute("DELETE FROM imported_plan_reviews")
            self._conn.execute("DELETE FROM plan_source_snapshots")

            self._conn.executemany(
                """
                INSERT INTO plan_releases (
                    release_id, rank_order, title, what_someone_can_do, status_summary, section_prose, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        r["release_id"],
                        int(r["rank_order"]),
                        r["title"],
                        r.get("what_someone_can_do", ""),
                        r.get("status_summary", ""),
                        r.get("section_prose", ""),
                        ts,
                    )
                    for r in releases
                ],
            )
            self._conn.executemany(
                """
                INSERT INTO plan_batches (
                    batch_id, release_id, outcome, depends_on_json, state,
                    remaining_low, remaining_high, confidence, raw_row, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        b["batch_id"],
                        b["release_id"],
                        b["outcome"],
                        json.dumps(list(b.get("depends_on", []))),
                        b["state"],
                        int(b.get("remaining_low", 0)),
                        int(b.get("remaining_high", 0)),
                        b.get("confidence", ""),
                        b.get("raw_row", ""),
                        ts,
                    )
                    for b in batches
                ],
            )
            self._conn.executemany(
                """
                INSERT INTO plan_items (
                    item_id, batch_id, release_id, change_summary, owner_cell, depends_on_json,
                    done_when, state, remaining_low, remaining_high, confidence, difficulty,
                    role, routing_reason, plan_review_cell, blocked_reason, raw_row, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        it["item_id"],
                        it["batch_id"],
                        it["release_id"],
                        it["change_summary"],
                        it["owner_cell"],
                        json.dumps(list(it.get("depends_on", []))),
                        it["done_when"],
                        it["state"],
                        int(it.get("remaining_low", 0)),
                        int(it.get("remaining_high", 0)),
                        it.get("confidence", ""),
                        it.get("difficulty", ""),
                        it.get("role", ""),
                        it.get("routing_reason", ""),
                        it.get("plan_review_cell", ""),
                        it.get("blocked_reason", ""),
                        it.get("raw_row", ""),
                        ts,
                    )
                    for it in items
                ],
            )
            self._conn.executemany(
                """
                INSERT INTO debt_items (
                    debt_id, kind, area, evidence, impact, status_cell, closure_note,
                    is_closed, owner_items_json, raw_entry, line_no, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        d["debt_id"],
                        d.get("kind", "table"),
                        d.get("area", ""),
                        d.get("evidence", ""),
                        d.get("impact", ""),
                        d.get("status_cell", ""),
                        d.get("closure_note", ""),
                        1 if d.get("is_closed") else 0,
                        json.dumps(list(d.get("owner_items", []))),
                        d.get("raw_entry", ""),
                        int(d.get("line_no", 0)),
                        ts,
                    )
                    for d in debts
                ],
            )
            self._conn.executemany(
                """
                INSERT INTO plan_obligations (obligation_id, release_id, destination, payload_json, updated_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                [
                    (
                        ob["obligation_id"],
                        ob.get("release_id", ""),
                        ob.get("destination", ""),
                        ob["payload_json"],
                        ts,
                    )
                    for ob in obligations
                ],
            )
            self._conn.executemany(
                """
                INSERT INTO imported_plan_reviews (
                    stem, item_ids_json, reviewer, base_sha, verdict, allowed_languages, sha256, markdown_text, imported_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        rv["stem"],
                        json.dumps(list(rv.get("item_ids", []))),
                        rv.get("reviewer", ""),
                        rv.get("base_sha", ""),
                        rv.get("verdict", ""),
                        rv.get("allowed_languages", ""),
                        rv["sha256"],
                        rv["markdown_text"],
                        ts,
                    )
                    for rv in reviews
                ],
            )
            self._conn.executemany(
                """
                INSERT INTO plan_source_snapshots (doc_key, sha256, line_count, content_text, imported_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                [(doc_key, sha, int(lc), txt, ts) for doc_key, sha, lc, txt in snapshots],
            )

    def list_plan_releases(self) -> list[dict[str, Any]]:
        rows = self._conn.execute("SELECT * FROM plan_releases ORDER BY rank_order ASC").fetchall()
        return [dict(r) for r in rows]

    def list_plan_batches(self, *, release_id: str | None = None) -> list[dict[str, Any]]:
        if release_id:
            rows = self._conn.execute(
                "SELECT * FROM plan_batches WHERE release_id = ? ORDER BY rowid ASC",
                (release_id,),
            ).fetchall()
        else:
            rows = self._conn.execute("SELECT * FROM plan_batches ORDER BY rowid ASC").fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            d["depends_on"] = json.loads(d.pop("depends_on_json", "[]") or "[]")
            out.append(d)
        return out

    def list_plan_items(self, *, release_id: str | None = None, batch_id: str | None = None) -> list[dict[str, Any]]:
        if batch_id:
            rows = self._conn.execute(
                "SELECT * FROM plan_items WHERE batch_id = ? ORDER BY rowid ASC",
                (batch_id,),
            ).fetchall()
        elif release_id:
            rows = self._conn.execute(
                "SELECT * FROM plan_items WHERE release_id = ? ORDER BY rowid ASC",
                (release_id,),
            ).fetchall()
        else:
            rows = self._conn.execute("SELECT * FROM plan_items ORDER BY rowid ASC").fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            d["depends_on"] = json.loads(d.pop("depends_on_json", "[]") or "[]")
            out.append(d)
        return out

    def list_debt_items(self) -> list[dict[str, Any]]:
        rows = self._conn.execute("SELECT * FROM debt_items ORDER BY is_closed ASC, line_no ASC, debt_id ASC").fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            d["is_closed"] = bool(d.get("is_closed"))
            d["owner_items"] = json.loads(d.pop("owner_items_json", "[]") or "[]")
            out.append(d)
        return out

    def list_plan_source_snapshots(self) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT doc_key, sha256, line_count, imported_at FROM plan_source_snapshots ORDER BY doc_key ASC"
        ).fetchall()
        return [dict(r) for r in rows]

    def mark_plan_items_done(
        self,
        items: list[str] | tuple[str, ...],
        *,
        landed_sha: str | None = None,
        now: float | None = None,
    ) -> int:
        if not items:
            return 0
        ts = time.time() if now is None else now
        with self._conn:
            return self._mark_plan_items_done_tx(items, landed_sha=landed_sha, now=ts)

    def _mark_plan_items_done_tx(
        self, items: list[str] | tuple[str, ...], *, landed_sha: str | None, now: float,
    ) -> int:
        note = f"landed {landed_sha[:10]}" if landed_sha else "landed"
        updated = 0
        for item_id in items:
            cur = self._conn.execute(
                """
                UPDATE plan_items
                SET state = 'done',
                    remaining_low = 0,
                    remaining_high = 0,
                    plan_review_cell = CASE WHEN plan_review_cell = '' THEN ? ELSE plan_review_cell END,
                    updated_at = ?
                WHERE item_id = ?
                """,
                (note, now, item_id),
            )
            updated += int(cur.rowcount or 0)
        return updated

    def plan_registry_counts(self) -> dict[str, int]:
        p_tot = int(self._conn.execute("SELECT COUNT(*) FROM plan_items").fetchone()[0])
        p_open = int(self._conn.execute("SELECT COUNT(*) FROM plan_items WHERE state != 'done'").fetchone()[0])
        d_open = int(self._conn.execute("SELECT COUNT(*) FROM debt_items WHERE is_closed = 0").fetchone()[0])
        d_tot = int(self._conn.execute("SELECT COUNT(*) FROM debt_items").fetchone()[0])
        return {
            "plan_total": p_tot,
            "plan_open": p_open,
            "debt_open": d_open,
            "debt_total": d_tot,
        }

    def record_piql_share(
        self,
        run_id: str,
        *,
        status: str,
        result_id: str | None = None,
        page_url: str | None = None,
        error: str | None = None,
        now: float | None = None,
    ) -> None:
        ts = time.time() if now is None else now
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO piql_shares(run_id, status, result_id, page_url, error, shared_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(run_id) DO UPDATE SET
                    status = excluded.status,
                    result_id = excluded.result_id,
                    page_url = excluded.page_url,
                    error = excluded.error,
                    shared_at = excluded.shared_at
                """,
                (run_id, status, result_id, page_url, error, ts),
            )

    def list_unshared_terminal_runs(
        self,
        *,
        limit: int = 10,
        min_ended_at: float | None = None,
    ) -> list[dict[str, Any]]:
        params: list[Any] = []
        where_extra = ""
        if min_ended_at is not None:
            where_extra = " AND r.ended_at >= ?"
            params.append(float(min_ended_at))
        params.append(max(1, int(limit)))
        rows = self._conn.execute(
            f"""
            SELECT r.*
            FROM runs r
            LEFT JOIN piql_shares p ON p.run_id = r.run_id
            WHERE p.run_id IS NULL
              AND r.ended_at IS NOT NULL
              AND r.status IN ('succeeded', 'failed')
              AND (COALESCE(r.input_tokens, 0) + COALESCE(r.output_tokens, 0)) > 0
              {where_extra}
            ORDER BY r.ended_at DESC
            LIMIT ?
            """,
            params,
        ).fetchall()
        return [dict(r) for r in rows]

    def export_json(self) -> str:
        return json.dumps(self.export_mobile_snapshot(), indent=2, sort_keys=True)
