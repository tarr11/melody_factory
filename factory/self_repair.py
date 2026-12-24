"""Bounded autonomous Factory self-repair with independent review and full test.py gate.

When a concluded Retrospective identifies `factory_or_harness_fix`, this module executes a
strictly scoped repair in an isolated Factory worktree, runs a mechanical
safety guard, obtains an independent cold code review, runs the full `test.py`
suite, and merges only if every check passes. Escalates to the owner on 2 failures or any
reserved gate/security boundary violation.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from .bandit import ArmSpec, parse_429_cooldown_seconds
from .config import FactoryConfig
from .pool_slots import reserve_slot
from .development_plans import obj as extract_json_obj
from .state import FactoryStore

SELF_REPAIR_SCHEMA = """
CREATE TABLE IF NOT EXISTS self_repairs (
    repair_id TEXT PRIMARY KEY,
    retro_id TEXT NOT NULL,
    item TEXT NOT NULL,
    attempt INTEGER NOT NULL,
    status TEXT NOT NULL,
    worker_pool TEXT,
    worker_model TEXT,
    reviewer_pool TEXT,
    reviewer_model TEXT,
    commit_sha TEXT,
    review_verdict TEXT,
    review_notes TEXT NOT NULL DEFAULT '',
    test_rc INTEGER,
    error TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    finished_at REAL
);
CREATE INDEX IF NOT EXISTS self_repairs_retro_idx ON self_repairs(retro_id, created_at);
CREATE TABLE IF NOT EXISTS self_repair_recoveries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    repair_id TEXT NOT NULL,
    event_id INTEGER,
    item TEXT NOT NULL,
    baseline_status TEXT NOT NULL,
    commit_sha TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'awaiting_recovery',
    requires_flat_patches INTEGER NOT NULL DEFAULT 0,
    expected_base_sha TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    resolved_at REAL
);
CREATE INDEX IF NOT EXISTS self_repair_recoveries_status_idx ON self_repair_recoveries(status, created_at);
"""

RECOVERY_TIMEOUT_SEC = 1800.0
SELF_REPAIR_WORKER_TIMEOUT_SEC = 2700


def ensure_recovery_table(store: FactoryStore) -> None:
    store._conn.executescript(SELF_REPAIR_SCHEMA)
    cols = {r[1] for r in store._conn.execute("PRAGMA table_info(self_repair_recoveries)").fetchall()}
    if "requires_flat_patches" not in cols:
        store._conn.execute("ALTER TABLE self_repair_recoveries ADD COLUMN requires_flat_patches INTEGER NOT NULL DEFAULT 0")
    if "expected_base_sha" not in cols:
        store._conn.execute("ALTER TABLE self_repair_recoveries ADD COLUMN expected_base_sha TEXT NOT NULL DEFAULT ''")


def record_pending_recovery(
    store: FactoryStore,
    *,
    repair_id: str,
    event_id: int | None,
    item: str,
    baseline_status: str,
    commit_sha: str,
    requires_flat_patches: bool = False,
    expected_base_sha: str = "",
    now: float | None = None,
) -> int:
    """Record a promoted self-repair that still needs live-tick recovery proof before closing its incident."""
    ensure_recovery_table(store)
    ts = time.time() if now is None else now
    with store._conn:
        cur = store._conn.execute(
            """INSERT INTO self_repair_recoveries(
                   repair_id, event_id, item, baseline_status, commit_sha, status,
                   requires_flat_patches, expected_base_sha, created_at
               ) VALUES (?,?,?,?,?,'awaiting_recovery',?,?,?)""",
            (repair_id, event_id, item, baseline_status, commit_sha,
             1 if requires_flat_patches else 0, expected_base_sha or "", ts),
        )
    return int(cur.lastrowid or 0)


def reconcile_self_repair_recoveries(
    store: FactoryStore,
    *,
    now: float | None = None,
    timeout_sec: float = RECOVERY_TIMEOUT_SEC,
) -> list[dict[str, Any]]:
    """Verify whether promoted self-repairs actually unblocked their target item on live state."""
    ensure_recovery_table(store)
    ts = time.time() if now is None else now
    pending = store._conn.execute(
        "SELECT * FROM self_repair_recoveries WHERE status='awaiting_recovery' ORDER BY id ASC"
    ).fetchall()
    outcomes: list[dict[str, Any]] = []
    for rec in pending:
        item = str(rec["item"])
        row = store.get_item(item)
        recovered = False
        req_flat = bool(rec["requires_flat_patches"])
        exp_base = str(rec["expected_base_sha"] or "")
        if row is not None:
            if not req_flat and str(rec["baseline_status"]) == "paused_diagnosis":
                from .retrospective_split import get_slice
                if get_slice(store, item) is not None:
                    req_flat = True
            has_patches_tbl = store._conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='flat_split_patches'"
            ).fetchone()
            first_patch = None
            plan_base = exp_base
            if has_patches_tbl:
                first_patch = store._conn.execute(
                    """SELECT f.item, p.payload_json FROM flat_split_patches f
                       JOIN retrospective_slices s ON s.item = f.item
                       LEFT JOIN flat_split_plans p ON p.item = f.target
                       WHERE f.target = ? ORDER BY s.position ASC LIMIT 1""",
                    (item,),
                ).fetchone()
                if first_patch is not None and not plan_base and first_patch["payload_json"]:
                    try:
                        plan_base = str(json.loads(first_patch["payload_json"]).get("base") or "")
                    except ValueError:
                        plan_base = ""
            if row.status == "landed":
                recovered = True
            elif req_flat or first_patch is not None:
                # For flat-replacement recoveries, require a post-promotion P1 run at the exact reviewed base.
                if first_patch is not None and plan_base:
                    if store._conn.execute(
                        "SELECT 1 FROM runs WHERE item=? AND base_sha=? AND started_at > ? LIMIT 1",
                        (str(first_patch["item"]), plan_base, float(rec["created_at"])),
                    ).fetchone():
                        recovered = True
            elif store._conn.execute(
                "SELECT 1 FROM runs WHERE item=? AND started_at > ? LIMIT 1",
                (item, float(rec["created_at"])),
            ).fetchone():
                recovered = True
        if recovered:
            with store._conn:
                store._conn.execute(
                    "UPDATE self_repair_recoveries SET status='recovered', resolved_at=? WHERE id=?",
                    (ts, rec["id"]),
                )
                if rec["event_id"] is not None:
                    store._conn.execute(
                        "UPDATE inbox_events SET resolved=1, resolution=?, resolved_at=? WHERE id=? AND resolved=0",
                        (f"duty_self_repair_recovered:{str(rec['commit_sha'])[:12]}", ts, int(rec["event_id"])),
                    )
            outcomes.append({"id": rec["id"], "item": item, "status": "recovered"})
        elif ts - float(rec["created_at"]) >= timeout_sec:
            with store._conn:
                store._conn.execute(
                    "UPDATE self_repair_recoveries SET status='recovery_failed', resolved_at=? WHERE id=?",
                    (ts, rec["id"]),
                )
            outcomes.append({"id": rec["id"], "item": item, "status": "recovery_failed"})
    return outcomes

MAX_SELF_REPAIR_FILES = 12
MAX_SELF_REPAIR_DIFF_CHARS = 80_000
MAX_SELF_REPAIR_ATTEMPTS = 2
REPAIR_WORKER_POOLS = frozenset({"codex", "claude", "agy"})

_FORBIDDEN_ADDED_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("unittest skip decorator", re.compile(r"^\+.*@unittest\.skip", re.MULTILINE)),
    ("no-verify git bypass", re.compile(r"^\+.*--no-verify\b", re.MULTILINE)),
    ("disabling push_gate", re.compile(r"^\+.*\bskip_push_gate\b", re.MULTILINE)),
    ("weakening forbidden guidance regex", re.compile(r"^\+.*_FORBIDDEN_GUIDANCE_RE\s*=\s*re\.compile\(\s*r?['\"]\^?\$?['\"]", re.MULTILINE)),
    ("hardcoded private host path", re.compile(r"^\+(?!\+\+ ).*/home/[a-z0-9_.-]+/", re.MULTILINE)),
    ("hardcoded target-project work item", re.compile(r"^\+(?!\+\+ ).*\b(?:debt-[a-z0-9]+-split|stage2-checked-rows)\b", re.MULTILINE)),
)

_PROTECTED_FILES = frozenset({
    "factory/self_repair.py",
    "factory/security.py",
})


def check_self_repair_diff_safety(changed_files: list[str], diff_text: str) -> str | None:
    """Return an error message if a self-repair diff violates bounded safety rules, else None."""
    if not changed_files:
        return "Self-repair produced an empty diff"
    if len(changed_files) > MAX_SELF_REPAIR_FILES:
        return f"Self-repair touched {len(changed_files)} files (max {MAX_SELF_REPAIR_FILES})"
    if len(diff_text) > MAX_SELF_REPAIR_DIFF_CHARS:
        return f"Self-repair diff is {len(diff_text)} chars (max {MAX_SELF_REPAIR_DIFF_CHARS})"
    for path in changed_files:
        if path in _PROTECTED_FILES:
            return f"Self-repair cannot modify protected governance file {path!r}"
        if path.startswith("..") or path.startswith("/"):
            return f"Unsafe path in self-repair diff: {path!r}"
    for label, pat in _FORBIDDEN_ADDED_PATTERNS:
        if pat.search(diff_text):
            return f"Self-repair diff contains forbidden pattern: {label}"
    has_test_change = any(p.startswith("factory/tests/") or p.endswith("_test.py") for p in changed_files)
    has_code_change = any(p.startswith("factory/") and not p.startswith("factory/tests/") for p in changed_files)
    if has_code_change and not has_test_change:
        return "Self-repair modified factory/ code without adding or updating a regression test"
    return None


def _factory_repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


def _run_factory_test_suite(worktree: Path) -> tuple[int, str]:
    proc = subprocess.run(
        [sys.executable, "-B", str(worktree / "test.py")],
        cwd=str(worktree),
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    tail = (proc.stdout + "\n" + proc.stderr).strip()[-3000:]
    return proc.returncode, tail


def _build_self_repair_bwrap_prefix(
    config: FactoryConfig,
    *,
    worktree: Path,
    factory_git_dir: Path,
    pool: str,
) -> list[str]:
    """Build a fail-closed bwrap sandbox prefix that isolates live Factory state/DB from repair workers."""
    bwrap_bin = shutil.which("bwrap")
    if not bwrap_bin:
        raise RuntimeError("bwrap is required to sandbox Factory self-repair workers")
    home = Path.home()
    wt = worktree.resolve()
    git_dir = factory_git_dir.resolve()
    state_dir = config.state_db_path.resolve().parent
    tmp_root = Path("/tmp").resolve()
    if state_dir in {wt, git_dir}:
        raise RuntimeError(f"Refusing self-repair sandbox: state_dir {state_dir} overlaps worktree/git dir")
    prefix: list[str] = [
        bwrap_bin,
        "--ro-bind", "/", "/",
        "--dev", "/dev",
        "--proc", "/proc",
        "--unshare-pid",
        "--unshare-ipc",
        "--die-with-parent",
        "--bind", "/tmp", "/tmp",
    ]
    wt_inside_state = state_dir in wt.parents or state_dir in git_dir.parents
    if wt_inside_state and state_dir != tmp_root:
        prefix.extend(["--tmpfs", str(state_dir)])
    prefix.extend([
        "--bind", str(wt), str(wt),
        "--bind", str(git_dir), str(git_dir),
    ])
    pool_auth_dir = {
        "codex": ".codex",
        "claude": ".claude",
        "agy": ".gemini",
    }.get(pool)
    extra_binds = [home / ".cache"]
    if pool_auth_dir:
        extra_binds.append(home / pool_auth_dir)
    for extra in extra_binds:
        if extra.exists():
            prefix.extend(["--bind", str(extra), str(extra)])
    if not wt_inside_state:
        if state_dir != tmp_root:
            # Mount empty tmpfs over live state_dir LAST so later mount overrides / or /tmp bindings.
            prefix.extend(["--tmpfs", str(state_dir)])
        else:
            db_path = config.state_db_path.resolve()
            for suffix in ("", "-wal", "-shm"):
                target = Path(f"{db_path}{suffix}")
                if target.exists():
                    prefix.extend(["--ro-bind", "/dev/null", str(target)])
    prefix.extend(["--chdir", str(wt), "--"])
    return prefix


def _default_run_repair_worker(
    config: FactoryConfig,
    store: FactoryStore,
    worktree: Path,
    prompt_path: Path,
    *,
    quotas: dict[str, Any] | None = None,
) -> tuple[str, str]:
    """Run a single bounded, bwrap-sandboxed repair worker inside the isolated factory worktree."""
    from .dispatcher import Dispatcher
    from .quota import collect_live_quotas

    dispatcher = Dispatcher(config, store)
    live_quotas = quotas if quotas is not None else collect_live_quotas(config, store)
    base = subprocess.check_output(["git", "-C", str(worktree), "rev-parse", "HEAD"], text=True)
    allowed = set(REPAIR_WORKER_POOLS)
    while True:
        arm = dispatcher.router.select_arm(
            "factory_repair", live_quotas, allowed_pools=allowed,
        ).arm
        try:
            with reserve_slot(config, arm.pool) as acquired:
                if not acquired:
                    allowed.discard(arm.pool)
                    continue
                _launch_repair_worker(config, worktree, prompt_path, arm)
                return arm.pool, arm.model
        except subprocess.CalledProcessError as exc:
            cooldown = parse_429_cooldown_seconds(f"{exc.stdout}\n{exc.stderr}")
            if cooldown is None:
                raise
            store.record_model_cooldown(arm.pool, arm.model, cooldown)
            dispatcher.router.mark_model_cooled_down(arm.pool, arm.model)
            # A partial edit or commit belongs to the existing bounded attempt.
            # Only reroute a clean, untouched checkout.
            if (subprocess.check_output(["git", "-C", str(worktree), "rev-parse", "HEAD"], text=True) != base
                    or subprocess.check_output(["git", "-C", str(worktree), "status", "--porcelain"])):
                raise


def _launch_repair_worker(config: FactoryConfig, worktree: Path, prompt_path: Path, arm: ArmSpec) -> None:
    pool, model, effort = arm.pool, arm.model, arm.effort
    cli_model = config.resolve_cli_model(model, effort=effort, pool=pool)

    git_common_raw = subprocess.check_output(
        ["git", "-C", str(worktree), "rev-parse", "--git-common-dir"],
        text=True,
    ).strip()
    factory_git_dir = (worktree / git_common_raw).resolve()
    bwrap_prefix = _build_self_repair_bwrap_prefix(
        config,
        worktree=worktree.resolve(),
        factory_git_dir=factory_git_dir,
        pool=pool,
    )
    clean_env = {
        k: v for k, v in os.environ.items()
        if k not in {"MELODY_FACTORY_CONFIG", "MELODY_FACTORY_STATE_DIR"}
    }

    if pool == "codex":
        codex_bin = shutil.which("codex") or "codex"
        cmd = bwrap_prefix + [
            codex_bin, "exec",
            "--dangerously-bypass-approvals-and-sandbox",
            "-C", str(worktree),
            "-m", cli_model,
            "-c", f"model_reasoning_effort={effort}",
            "-c", "shell_environment_policy.inherit=all",
            "-",
        ]
        stdin_text = prompt_path.read_text(encoding="utf-8")
        subprocess.run(cmd, input=stdin_text, env=clean_env, text=True, capture_output=True, timeout=SELF_REPAIR_WORKER_TIMEOUT_SEC, check=True)
    elif pool == "claude":
        claude_bin = shutil.which("claude") or "claude"
        cmd = bwrap_prefix + [
            claude_bin, "-p",
            f"Read and execute the bounded Factory self-repair brief at {prompt_path} inside {worktree}. Commit your fix to HEAD without pushing.",
            "--output-format", "json",
            "--disallowedTools", "Agent",
            "--dangerously-skip-permissions",
            "--model", cli_model,
            "--effort", effort,
            "--add-dir", str(factory_git_dir),
        ]
        subprocess.run(cmd, cwd=str(worktree), env=clean_env, text=True, capture_output=True, timeout=SELF_REPAIR_WORKER_TIMEOUT_SEC, check=True)
    elif pool == "agy":
        agy_bin = shutil.which("agy") or str(Path.home() / ".local" / "bin" / "agy")
        cmd = bwrap_prefix + [
            agy_bin, "-p",
            f"Read and execute the bounded Factory self-repair brief at {prompt_path} inside {worktree}. Commit your fix to HEAD without pushing.",
            "--output-format", "json",
            "--dangerously-skip-permissions",
            "--model", cli_model,
            "--add-dir", str(worktree),
            "--add-dir", str(factory_git_dir),
            "--add-dir", str(prompt_path.parent),
            "--print-timeout", "0s",
        ]
        subprocess.run(cmd, cwd=str(worktree), env=clean_env, text=True, capture_output=True, timeout=SELF_REPAIR_WORKER_TIMEOUT_SEC, check=True)
    else:
        raise RuntimeError(f"Unsupported pool for self-repair worker: {pool}")


def _default_review_repair_diff(
    config: FactoryConfig,
    store: FactoryStore,
    worktree: Path,
    review_prompt_path: Path,
    *,
    worker_pool: str,
    run_id: str,
    item_id: str,
    quotas: dict[str, Any] | None = None,
) -> tuple[str, str, str, str]:
    """Run an independent cold code review on the Factory self-repair diff."""
    from .dispatcher import Dispatcher
    from .quota import collect_live_quotas
    from .reviewer import select_cross_vendor_reviewer, _invoke_one_cli_reviewer
    from .usage import unwrap_cli_output_and_usage

    dispatcher = Dispatcher(config, store)
    live_quotas = quotas if quotas is not None else collect_live_quotas(config, store)
    selected = select_cross_vendor_reviewer(
        config,
        worker_pool,
        router=dispatcher.router,
        quotas=live_quotas,
        review_stage="diff_review",
    )
    if selected is None:
        raise RuntimeError("No cold reviewer available for Factory self-repair")
    run_dir = review_prompt_path.parent
    pool, model, _effort, raw = _invoke_one_cli_reviewer(
        selected=selected,
        run_dir=run_dir,
        prompt_path=review_prompt_path,
        worktree_path=worktree,
        git_common=str(_factory_repo_root() / ".git"),
        run_id=run_id,
        item_id=item_id,
        suffix="_self_repair_review",
        config=config,
        store=store,
        router=dispatcher.router,
        quotas=live_quotas,
        worker_pool=worker_pool,
        require_success=True,
    )
    text, _ = unwrap_cli_output_and_usage(raw, pool=pool, model=model, cards=config.model_cards)
    parsed = extract_json_obj(text)
    verdict = str(parsed.get("verdict") or "").strip().lower()
    notes = str(parsed.get("notes") or "").strip()
    if verdict not in {"approve", "reject"}:
        raise ValueError(f"Self-repair reviewer returned invalid verdict: {verdict!r}")
    return verdict, notes, pool, model


def execute_factory_self_repair(
    config: FactoryConfig,
    store: FactoryStore,
    retro_record: dict[str, Any],
    *,
    factory_repo: Path | None = None,
    quotas: dict[str, Any] | None = None,
    worker_fn: Any = None,
    reviewer_fn: Any = None,
    test_fn: Any = None,
    merge_enabled: bool | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Execute one bounded Factory self-repair attempt from a concluded retrospective."""
    ts = time.time() if now is None else float(now)
    should_merge = bool(config.self_repair_auto_merge) if merge_enabled is None else bool(merge_enabled)
    retro_id = str(retro_record["retro_id"])
    item_id = str(retro_record["item"])
    repo = (factory_repo or _factory_repo_root()).resolve()

    prior_attempts = store._conn.execute(
        "SELECT COUNT(*) FROM self_repairs WHERE retro_id=?",
        (retro_id,),
    ).fetchone()[0]
    attempt = int(prior_attempts) + 1
    repair_id = f"sr-{retro_id}-a{attempt}"

    def _record(status: str, **kw: Any) -> dict[str, Any]:
        with store._conn:
            store._conn.execute(
                "INSERT OR REPLACE INTO self_repairs("
                "repair_id,retro_id,item,attempt,status,worker_pool,worker_model,"
                "reviewer_pool,reviewer_model,commit_sha,review_verdict,review_notes,"
                "test_rc,error,created_at,finished_at"
                ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    repair_id, retro_id, item_id, attempt, status,
                    kw.get("worker_pool"), kw.get("worker_model"),
                    kw.get("reviewer_pool"), kw.get("reviewer_model"),
                    kw.get("commit_sha"), kw.get("review_verdict"),
                    str(kw.get("review_notes") or "")[:4000],
                    kw.get("test_rc"), str(kw.get("error") or "")[:2000],
                    ts, time.time(),
                ),
            )
        row = store._conn.execute("SELECT * FROM self_repairs WHERE repair_id=?", (repair_id,)).fetchone()
        return dict(row)

    if attempt > MAX_SELF_REPAIR_ATTEMPTS:
        return _record("escalated", error=f"Exceeded max self-repair attempts ({MAX_SELF_REPAIR_ATTEMPTS})")

    base_sha = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
    tmp_dir = Path(tempfile.mkdtemp(prefix=f"factory-self-repair-a{attempt}-"))
    wt_dir = tmp_dir / "wt"
    branch_name = f"self-repair/{retro_id}-a{attempt}"
    keep_staged_branch = False
    try:
        subprocess.run(
            ["git", "-C", str(repo), "worktree", "add", "-b", branch_name, str(wt_dir), base_sha],
            check=True,
            capture_output=True,
            text=True,
        )
        whys = json.loads(retro_record.get("whys_json") or "[]")
        actions = [
            a for a in json.loads(retro_record.get("actions_json") or "[]")
            if isinstance(a, dict) and str(a.get("category") or "").lower() != "mitigation"
        ]
        prompt_path = tmp_dir / "repair-brief.md"
        prompt_path.write_text(
            "# Bounded Factory Self-Repair Brief (CODE-ONLY)\n"
            f"- Retrospective: `{retro_id}` (item `{item_id}`, pattern `{retro_record.get('pattern_key')}`)\n"
            f"- Fix Scope: {retro_record.get('disposition_note')}\n"
            "- 5 Whys:\n" + "\n".join(f"  {i}. {w}" for i, w in enumerate(whys, 1)) + "\n"
            "- Code Prevention/Detection Actions:\n" + "\n".join(f"  - [{a.get('category')}] {a.get('description')}" for a in actions) + "\n"
            "- Hard Constraints:\n"
            "  - CODE-ONLY: Edit ONLY source/test files inside this isolated Factory worktree.\n"
            "  - NEVER touch, query, migrate, or mutate any live Factory SQLite DB, config, or work items (tests must use tempfile DBs only).\n"
            "  - Keep the diff surgical (<= 12 files), add a focused regression test in `factory/tests/`.\n"
            "  - NEVER weaken gates, review rules, security checks, or skip tests.\n"
            "  - NEVER edit `factory/self_repair.py` or `factory/security.py`.\n"
            "  - Commit all changes to HEAD on the current branch without pushing.\n",
            encoding="utf-8",
        )

        w_fn = worker_fn if worker_fn is not None else _default_run_repair_worker
        w_pool, w_model = w_fn(config, store, wt_dir, prompt_path, quotas=quotas)

        head_sha = subprocess.check_output(["git", "-C", str(wt_dir), "rev-parse", "HEAD"], text=True).strip()
        if head_sha == base_sha:
            return _record("failed", worker_pool=w_pool, worker_model=w_model, error="Worker made no commits")

        changed_files = [
            f.strip()
            for f in subprocess.check_output(
                ["git", "-C", str(wt_dir), "diff", "--name-only", f"{base_sha}..{head_sha}"],
                text=True,
            ).splitlines()
            if f.strip()
        ]
        diff_text = subprocess.check_output(
            ["git", "-C", str(wt_dir), "diff", f"{base_sha}..{head_sha}"],
            text=True,
        )
        safety_err = check_self_repair_diff_safety(changed_files, diff_text)
        if safety_err is not None:
            return _record(
                "rejected_safety",
                worker_pool=w_pool,
                worker_model=w_model,
                commit_sha=head_sha,
                error=safety_err,
            )

        t_fn = test_fn if test_fn is not None else _run_factory_test_suite
        test_rc, test_tail = t_fn(wt_dir)
        if test_rc != 0:
            return _record(
                "failed_tests",
                worker_pool=w_pool,
                worker_model=w_model,
                commit_sha=head_sha,
                test_rc=test_rc,
                error=f"Factory test.py failed (rc={test_rc}): {test_tail[-400:]}",
            )

        review_prompt_path = tmp_dir / "review-prompt.md"
        review_prompt_path.write_text(
            "You are the independent cold code reviewer for a bounded Factory self-repair.\n"
            "Verify: (1) the diff fixes the 5-Whys root cause, (2) a focused regression test covers it, "
            "(3) NO gate, review requirement, or security boundary is weakened, and (4) no private paths/secrets appear.\n"
            'Respond with ONLY JSON: {"verdict": "approve" | "reject", "notes": "..."}\n\n'
            f"Root cause ({retro_record.get('pattern_key')}): {retro_record.get('disposition_note')}\n\n"
            f"Changed files: {', '.join(changed_files)}\n\n"
            f"```diff\n{diff_text}\n```\n",
            encoding="utf-8",
        )
        r_fn = reviewer_fn if reviewer_fn is not None else _default_review_repair_diff
        verdict, notes, r_pool, r_model = r_fn(
            config,
            store,
            wt_dir,
            review_prompt_path,
            worker_pool=w_pool,
            run_id=repair_id,
            item_id=item_id,
            quotas=quotas,
        )
        if verdict != "approve":
            return _record(
                "rejected_review",
                worker_pool=w_pool,
                worker_model=w_model,
                reviewer_pool=r_pool,
                reviewer_model=r_model,
                commit_sha=head_sha,
                review_verdict=verdict,
                review_notes=notes,
                test_rc=test_rc,
                error=f"Cross-vendor review rejected self-repair: {notes[:300]}",
            )

        if should_merge:
            subprocess.run(
                ["git", "-C", str(repo), "merge", "--ff-only", head_sha],
                check=True,
                capture_output=True,
                text=True,
            )
            subprocess.run(
                ["git", "-C", str(repo), "push", "origin", "HEAD"],
                check=False,
                capture_output=True,
                text=True,
            )
            if any("web" in p or "_view.py" in p for p in changed_files):
                subprocess.run(
                    ["systemctl", "--user", "restart", "melody-factory-web.service"],
                    check=False,
                    capture_output=True,
                    text=True,
                )
            return _record(
                "landed",
                worker_pool=w_pool,
                worker_model=w_model,
                reviewer_pool=r_pool,
                reviewer_model=r_model,
                commit_sha=head_sha,
                review_verdict=verdict,
                review_notes=notes,
                test_rc=test_rc,
            )

        keep_staged_branch = True
        return _record(
            "staged",
            worker_pool=w_pool,
            worker_model=w_model,
            reviewer_pool=r_pool,
            reviewer_model=r_model,
            commit_sha=head_sha,
            review_verdict=verdict,
            review_notes=notes,
            test_rc=test_rc,
            error=f"Staged on branch {branch_name} ({head_sha[:12]}) awaiting operator promotion (self_repair_auto_merge=false)",
        )
    except Exception as exc:
        return _record("failed", error=str(exc))
    finally:
        subprocess.run(
            ["git", "-C", str(repo), "worktree", "remove", "--force", str(wt_dir)],
            check=False,
            capture_output=True,
        )
        if not keep_staged_branch:
            subprocess.run(
                ["git", "-C", str(repo), "branch", "-D", branch_name],
                check=False,
                capture_output=True,
            )
        shutil.rmtree(tmp_dir, ignore_errors=True)
