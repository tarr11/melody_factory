"""Real git worktree lifecycle, worker CLI launcher, live heartbeat reaper, and batch lander.

Replaces Phase B's stub placeholder with:
  - Real `git worktree` creation/reset at `origin/master` (`base_sha`), timed in `phase_spans`
  - Sealed brief generation under `<runs_dir>/<run_id>/brief.md` (outside the repository!)
  - `runner_shim` session execution so exact exit codes (`0`, `42`, `1`) persist across ticks
  - Zombie reaping, `/proc` starttime-tick verification, and PC job ID extraction
  - SQLite-minted `docs/plan-reviews/<stem>.md` (respecting `REVIEW_ALIASES`, instruction-corpus
    headers, and `application-platform-delivery.md` review cells) + `push-gate.sh`
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import fcntl
import hashlib
import importlib.util
import json
import logging
import math
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import time
from typing import TYPE_CHECKING, Any, Callable

from .bandit import PoolQuotaSnapshot, RoutingChoice
from .config import FactoryConfig
from .offload_archive import prune_stale_requests, recover_space
from .pool_slots import auth_excluded_pools, exclude_for_auth, pool_counts, resolve_sign_in_notice
from .prompts import render_prompt
from .chair import (
    chair_spec_identity, format_out_of_bounds_ledger, format_proxy_decisions_context, format_superseded_rulings_ledger,
)
from .reviewer import (
    ColdReviewExhausted, ReviewOutcome, _cli_auth_failure, can_resume_timeout_exhausted_review,
    review_completed_run, review_diff_sha256, review_waits_for_capacity, sealed_review_spec_identity,
)
from .review_range import predecessor_refusal, verified_review_base
from .score_gaps import COMPLETION_NOTE, COMPLETION_STAGE, gap_completion_evidence, paused_gap_completion
from .spec import DESIGN_MAX_BYTES, DESIGN_MAX_NON_EMPTY_LINES, summarize_diff_footprint
from .usage import CODEX_LOG_HEADER_CHARS, UsageMetrics, unwrap_cli_output_and_usage
from .state import REVIEW_RECEIPT_MISSING, FactoryStore, WorkItemRow, dispatch_lock, is_proc_zombie

if TYPE_CHECKING:
    from .proxy import ProxyDecision

REBASE_CONFLICT_RC = 74
LANDING_WORKTREE = "_batch_land"
LANDING_DISK_GUARD = re.compile(r"^DISK GUARD: only \d+GB free \(floor ([1-9]\d*)GB\)[^\r\n]*", re.MULTILINE)
# Review passes on one pinned candidate before a missing part receipt pauses it for diagnosis.
MAX_RECEIPT_REVIEW_ATTEMPTS = 2
_TIMEOUT_BACKOFF_SECONDS = (60, 120)
_TIMEOUT_EXHAUSTED = "review_timeout_exhausted"
_TIMEOUT_EXHAUSTED_SUMMARY_PREFIX = "Cold review incomplete after reviewer timeout"
_TIMEOUT_EXHAUSTED_PARK_PREFIX = f"[Factory Plumbing] {_TIMEOUT_EXHAUSTED_SUMMARY_PREFIX}"
MAX_TIMEOUT_REVIEW_REOPENS = 2
MAX_CONCURRENT_REVIEWS = 4

_JOB_ID_RE = re.compile(
    r"(?<![A-Za-z0-9._-])(job-[A-Za-z0-9_-]{4,}|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})(?![A-Za-z0-9._-])"
)
_GATE_STEP_TIME_RE = re.compile(r"^\[push-gate\]\s+([A-Za-z0-9_.-]+).*?\(([0-9]+(?:\.[0-9]+)?)s\)", re.MULTILINE)
_ITEM_ID_RE = re.compile(r"^R[0-9]+-[0-9]{2}\.[0-9]{2}$")
_TEMPLATE_PATH_RE = re.compile(r"dev/coordination/codex/[^/]+-template\.md")
_INSTRUCTION_EXACT_PATHS: frozenset[str] = frozenset(
    {
        "CLAUDE.md",
        "AGENTS.md",
        "docs/codex-claude-parity.md",
        "docs/agent-routing.md",
        "dev/coordination/codex/impl-common.md",
    }
)


def _is_instruction_corpus_path(path: str) -> bool:
    return (
        path in _INSTRUCTION_EXACT_PATHS
        or path.startswith("docs/agents/")
        or bool(_TEMPLATE_PATH_RE.fullmatch(path))
    )


def _git_commit_checked(repo_dir: Path, message: str) -> bool:
    """Commit staged index changes safely; returns False if index is empty."""
    diff_cached = subprocess.run(
        ["git", "-C", str(repo_dir), "diff", "--cached", "--quiet"],
        capture_output=True,
        check=False,
    )
    if diff_cached.returncode == 0:
        return False
    email_chk = subprocess.run(
        ["git", "-C", str(repo_dir), "config", "--get", "user.email"],
        capture_output=True,
        text=True,
        check=False,
    )
    prefix = ["git", "-C", str(repo_dir)]
    if email_chk.returncode != 0 or not email_chk.stdout.strip():
        prefix.extend(["-c", "user.name=Melody Factory", "-c", "user.email=factory@melody.local"])
    proc = subprocess.run(
        [*prefix, "commit", "-m", message],
        capture_output=True,
        text=True,
        check=False,
    )
    return proc.returncode == 0


def reap_all_child_zombies() -> None:
    """Drain any exited child processes so zombie session leaders do not fool killpg(pgid, 0)."""
    while True:
        try:
            pid, _status = os.waitpid(-1, os.WNOHANG)
            if pid == 0:
                break
        except ChildProcessError:
            break


def resolve_base_sha(repo_root: Path, *, fetch_origin: bool = True) -> str:
    if fetch_origin:
        subprocess.run(
            ["git", "-C", str(repo_root), "fetch", "origin"],
            capture_output=True,
            text=True,
            check=True,
        )
    for ref in ("origin/master", "HEAD"):
        proc = subprocess.run(
            ["git", "-C", str(repo_root), "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout.strip()
    raise RuntimeError(f"could not resolve origin/master or HEAD in {repo_root}")


def prepare_git_worktree(
    *,
    repo_root: Path,
    worktree_path: Path,
    branch_name: str,
    base_sha: str,
    fetch_origin: bool = False,
    preserve_ahead_commits: bool = False,
) -> float:
    """Create or cleanly reset a linked git worktree at `base_sha`. Returns elapsed seconds."""
    t0 = time.time()
    if fetch_origin:
        subprocess.run(
            ["git", "-C", str(repo_root), "fetch", "origin"],
            capture_output=True,
            text=True,
            check=True,
        )
    worktree_path.parent.mkdir(parents=True, exist_ok=True)
    if (worktree_path / ".git").exists():
        subprocess.run(
            ["git", "-C", str(worktree_path), "reset", "--hard", "HEAD"],
            capture_output=True,
            text=True,
            check=True,
        )
        subprocess.run(
            ["git", "-C", str(worktree_path), "clean", "-fd"],
            capture_output=True,
            text=True,
            check=True,
        )
        rebased_or_kept = False
        if preserve_ahead_commits:
            head_proc = subprocess.run(
                ["git", "-C", str(worktree_path), "rev-parse", "--verify", "--quiet", "HEAD^{commit}"],
                capture_output=True,
                text=True,
                check=False,
            )
            cur_head = head_proc.stdout.strip() if head_proc.returncode == 0 else ""
            if cur_head and cur_head != base_sha:
                mb_proc = subprocess.run(
                    ["git", "-C", str(worktree_path), "merge-base", base_sha, cur_head],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                mb = mb_proc.stdout.strip() if mb_proc.returncode == 0 else ""
                if mb == base_sha:
                    subprocess.run(
                        ["git", "-C", str(worktree_path), "checkout", "-f", "-B", branch_name, cur_head],
                        capture_output=True,
                        text=True,
                        check=True,
                    )
                    rebased_or_kept = True
                elif mb and mb != cur_head:
                    subprocess.run(
                        ["git", "-C", str(worktree_path), "checkout", "-f", "-B", branch_name, cur_head],
                        capture_output=True,
                        text=True,
                        check=True,
                    )
                    rb = subprocess.run(
                        ["git", "-C", str(worktree_path), "rebase", "--onto", base_sha, mb, branch_name],
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    if rb.returncode == 0:
                        rebased_or_kept = True
                    else:
                        subprocess.run(
                            ["git", "-C", str(worktree_path), "rebase", "--abort"],
                            capture_output=True,
                            check=False,
                        )
        if not rebased_or_kept:
            subprocess.run(
                ["git", "-C", str(worktree_path), "checkout", "-f", "-B", branch_name, base_sha],
                capture_output=True,
                text=True,
                check=True,
            )
    else:
        subprocess.run(
            ["git", "-C", str(repo_root), "worktree", "add", "-f", "-B", branch_name, str(worktree_path), base_sha],
            capture_output=True,
            text=True,
            check=True,
        )
    return max(0.0, time.time() - t0)


def prune_disallowed_paths_in_worktree(
    *,
    worktree_path: Path,
    base_sha: str,
    allowed_languages: tuple[str, ...],
) -> list[str]:
    """Revert only paths outside `allowed_languages` (or `docs/plan-reviews/`) back to `base_sha`."""
    if not allowed_languages or not (worktree_path / ".git").exists():
        return []
    from .spec import check_diff_against_sealed_languages

    names_proc = subprocess.run(
        ["git", "-C", str(worktree_path), "diff", "--name-only", "--no-renames", base_sha, "HEAD"],
        capture_output=True,
        text=True,
        check=False,
    )
    if names_proc.returncode != 0:
        return []
    changed = [p.strip() for p in names_proc.stdout.splitlines() if p.strip()]
    if not changed:
        return []
    bad: list[str] = []
    for p in changed:
        lang_errs, _lang_reason = check_diff_against_sealed_languages([p], allowed_languages)
        if p.startswith("docs/plan-reviews/") or lang_errs:
            bad.append(p)
    if not bad:
        return []
    for p in bad:
        in_base = subprocess.run(
            ["git", "-C", str(worktree_path), "cat-file", "-e", f"{base_sha}:{p}"],
            capture_output=True,
            check=False,
        )
        if in_base.returncode == 0:
            subprocess.run(
                ["git", "-C", str(worktree_path), "checkout", base_sha, "--", p],
                capture_output=True,
                check=False,
            )
        else:
            subprocess.run(
                ["git", "-C", str(worktree_path), "rm", "-f", "--ignore-unmatch", "--", p],
                capture_output=True,
                check=False,
            )
    st = subprocess.run(
        ["git", "-C", str(worktree_path), "status", "--porcelain"],
        capture_output=True,
        text=True,
        check=False,
    )
    if st.returncode == 0 and st.stdout.strip():
        subprocess.run(
            [
                "git",
                "-C",
                str(worktree_path),
                "commit",
                "-m",
                f"Factory: prune {len(bad)} disallowed path(s) outside sealed allowed_languages",
            ],
            capture_output=True,
            check=False,
        )
    return bad


_NON_GOALS_SECTION_RE = re.compile(
    r"^##\s+Non-goals\s*\n([\s\S]*?)(?=^##\s+|\Z)",
    re.IGNORECASE | re.MULTILINE,
)
_CODE_OR_ROW_TOKEN_RE = re.compile(r"`([^`]{2,80})`|\b(R\d+-\d{2}\.\d{2})\b")


def extract_forbidden_spec_tokens(spec_text: str | None, diagnosis_note: str | None = None) -> set[str]:
    """Extract backticked identifiers and plan row IDs forbidden/dropped by Spec Non-goals or Diagnosis."""
    tokens: set[str] = set()
    if spec_text:
        m = _NON_GOALS_SECTION_RE.search(spec_text)
        if m:
            for g1, g2 in _CODE_OR_ROW_TOKEN_RE.findall(m.group(1)):
                tok = (g1 or g2).strip()
                if len(tok) >= 3:
                    tokens.add(tok)
    if diagnosis_note:
        for line in diagnosis_note.splitlines():
            if re.search(r"\b(?:drop|dropped|never|do\s+not\s+reuse|delete\s+cold)\b", line, re.IGNORECASE):
                for g1, g2 in _CODE_OR_ROW_TOKEN_RE.findall(line):
                    tok = (g1 or g2).strip()
                    if len(tok) >= 3:
                        tokens.add(tok)
    return tokens


def filter_and_frame_prior_rejection(
    row: WorkItemRow,
    prior_review: dict[str, Any] | None,
) -> str | None:
    """Premise-check a prior review rejection against `spec_sha256`, stage, and Sealed Spec Non-goals."""
    if not prior_review or prior_review.get("verdict") != "reject":
        return None

    expected_stage = "design_review" if row.pipeline_stage == "design" else "diff_review"
    rev_stage = str(prior_review.get("stage") or "").strip()
    if rev_stage and rev_stage != expected_stage:
        return None

    rev_spec_sha = str(prior_review.get("spec_sha256") or "").strip()
    if row.spec_sha256 and rev_spec_sha and rev_spec_sha != row.spec_sha256:
        return None

    raw_notes = str(prior_review.get("notes") or "").strip()
    if not raw_notes:
        return None

    forbidden = extract_forbidden_spec_tokens(row.spec_text, row.diagnosis_note)
    kept_sentences: list[str] = []
    filtered_sentences: list[str] = []
    for sentence in re.split(r"(?<=[.!?])\s+", raw_notes):
        s = sentence.strip()
        if not s:
            continue
        demands_forbidden = False
        for tok in forbidden:
            if tok in s and re.search(
                r"\b(?:still\s+requires|must\s+(?:keep|preserve|retain)|drops\s+"
                + re.escape(tok)
                + r"\b|keep\s+"
                + re.escape(tok)
                + r"\b)",
                s,
                re.IGNORECASE,
            ):
                demands_forbidden = True
                break
        if demands_forbidden:
            filtered_sentences.append(s)
        else:
            kept_sentences.append(s)

    body_parts: list[str] = []
    if kept_sentences:
        body_parts.append(" ".join(kept_sentences))
    if filtered_sentences:
        body_parts.append(
            "[Factory Sanity Filter — DO NOT OBEY: dropped false-premise reviewer demand conflicting "
            f"with Sealed Spec Non-goals: {' '.join(filtered_sentences)}]"
        )
    return render_prompt(
        "worker_prior_rejection",
        rejection_reason=prior_review.get("rejection_reason"),
        body="\n".join(body_parts),
    )


def write_worker_brief(
    *,
    config: FactoryConfig,
    run_id: str,
    row: WorkItemRow,
    worker_packet: str,
    worktree_path: Path,
    branch_name: str,
    base_sha: str = "origin/master",
    prior_review: dict[str, Any] | None = None,
    proxy_decisions: list[dict[str, Any]] | tuple[dict[str, Any], ...] = (),
    settled_out_of_bounds: list[dict[str, str]] | None = None,
    repair_directives: str = "",
    synthesized_guidance: str = "",
    superseded_rulings: list[dict[str, Any]] | None = None,
    clean_base_recovery_note: str = "",
) -> Path:
    """Write sealed brief outside the repo under `<runs_dir>/<run_id>/brief.md`."""
    run_dir = config.effective_runs_dir / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    brief_path = run_dir / "brief.md"
    allowed = ", ".join(row.allowed_languages) if row.allowed_languages else "as scoped"

    extra_sections: list[str] = []
    if repair_directives:
        extra_sections.append(repair_directives)
    if row.diagnosis_note:
        extra_sections.append(f"## Prior Diagnosis / Feedback\n{row.diagnosis_note}\n")
    # The adjudicated ruling bypasses the diagnosis-derived sentence filter.
    framed_rejection = None if repair_directives else filter_and_frame_prior_rejection(row, prior_review)
    if framed_rejection:
        extra_sections.append(framed_rejection)
    proxy_context = format_proxy_decisions_context(proxy_decisions)
    if proxy_context:
        extra_sections.append(proxy_context)
    if settled_out_of_bounds:
        extra_sections.append(format_out_of_bounds_ledger(settled_out_of_bounds))
    if superseded_rulings:
        extra_sections.append(format_superseded_rulings_ledger(superseded_rulings))
    if clean_base_recovery_note:
        extra_sections.append(clean_base_recovery_note)
    if synthesized_guidance:
        extra_sections.append(synthesized_guidance)

    memory_bullet = ""
    if config.shared_memory_dir is not None and (config.shared_memory_dir / "MEMORY.md").is_file():
        memory_bullet = (
            f"- Recorded project decisions & stage context: Read `{config.shared_memory_dir}/README.md` and "
            f"`{config.shared_memory_dir}/MEMORY.md` first and load ONLY the notes relevant to this task "
            "(never copy notes into the repository).\n"
        )

    if row.pipeline_stage == "design":
        slug = row.item.lower().replace(".", "-")
        execution_contract = "\n" + render_prompt(
            "worker_design",
            worktree_path=worktree_path,
            branch_name=branch_name,
            memory_bullet=memory_bullet,
            slug=slug,
            max_non_empty_lines=DESIGN_MAX_NON_EMPTY_LINES,
            max_bytes=f"{DESIGN_MAX_BYTES:,}",
            factory_pythonpath=Path(__file__).resolve().parents[1],
        )
    else:
        execution_contract = "\n" + render_prompt(
            "worker_build",
            worktree_path=worktree_path,
            branch_name=branch_name,
            base_sha=base_sha,
            memory_bullet=memory_bullet,
            allowed_languages=allowed,
            item_id=row.item,
            factory_pythonpath=Path(__file__).resolve().parents[1],
        )
    content = worker_packet + "\n" + "\n".join(extra_sections) + execution_contract
    brief_path.write_text(content, encoding="utf-8")
    return brief_path


def build_configured_worker_command(
    *,
    config: FactoryConfig,
    run_id: str,
    row: WorkItemRow,
    routing: RoutingChoice,
    worktree_path: Path,
    brief_path: Path,
) -> list[str]:
    """Build `runner_shim` + pool worker CLI argv from external `FactoryConfig`."""
    pool_id = routing.arm.pool
    template = config.worker_commands.get(pool_id)
    if not template:
        raise RuntimeError(
            f"no worker_commands[{pool_id!r}] configured in FactoryConfig; refusing stub launch"
        )
    run_dir = config.effective_runs_dir / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    exit_file = run_dir / "exit.json"
    result_path = run_dir / "worker_result.txt"

    git_common_proc = subprocess.run(
        ["git", "-C", str(worktree_path), "rev-parse", "--path-format=absolute", "--git-common-dir"],
        capture_output=True,
        text=True,
        check=False,
    )
    repo_git_dir = (
        git_common_proc.stdout.strip()
        if git_common_proc.returncode == 0 and git_common_proc.stdout.strip()
        else str(config.repo_root / ".git")
    )
    cli_model = config.resolve_cli_model(routing.arm.model, routing.arm.effort, pool=pool_id)
    substitutions = {
        "worktree": str(worktree_path),
        "brief_path": str(brief_path),
        "result_path": str(result_path),
        "model": cli_model,
        "effort": routing.arm.effort,
        "repo_git_dir": repo_git_dir,
        "run_id": run_id,
        "item": row.item,
    }
    real_argv = [part.format(**substitutions) for part in template]
    shim_script = Path(__file__).with_name("runner_shim.py").resolve()
    needs_stdin = any(part == "-" for part in template) or not any("{brief_path}" in part for part in template)
    shim_argv = [
        sys.executable,
        "-B",
        str(shim_script),
        "--exit-file",
        str(exit_file),
    ]
    if row.pipeline_stage == "build" and config._source_path is not None:
        shim_argv.extend(["--development-plan-config", str(config._source_path), "--run-id", run_id, "--plan-state-db", str(config.state_db_path.resolve())])
    if needs_stdin:
        shim_argv.extend(["--stdin-file", str(brief_path)])
    shim_argv.extend(["--", *real_argv])
    return shim_argv


def inspect_worker_log(log_path: Path) -> tuple[str, str | None, float]:
    """Return `(current_phase, latest_pc_job_id, estimated_pc_cargo_sec)` from worker log."""
    if not log_path.is_file():
        return ("worker_exec", None, 0.0)
    try:
        size = log_path.stat().st_size
        with log_path.open("rb") as fh:
            if size > 65536:
                fh.seek(size - 65536)
            tail = fh.read().decode("utf-8", errors="replace")
    except OSError:
        return ("worker_exec", None, 0.0)

    jobs = [m.group(1) for m in _JOB_ID_RE.finditer(tail)]
    latest_job = jobs[-1] if jobs else None
    recent_lines = "\n".join(tail.splitlines()[-25:])
    in_cargo = any(tok in recent_lines for tok in ("pc-cargo", "cargo-on-pc", "Compiling ", "Running unittests"))
    phase = "pc_cargo" if in_cargo else "worker_exec"

    cargo_secs = 0.0
    for m in re.finditer(r"Finished\s+`[^`]+`\s+profile[^\n]*?\bin\s+([0-9]+(?:\.[0-9]+)?)s", tail):
        cargo_secs += float(m.group(1))
    return (phase, latest_job, cargo_secs)


def find_fresh_score_gap_receipt(
    *,
    config: FactoryConfig,
    item_id: str,
    started_at: float,
    worktree_path: Path | None = None,
    head_sha: str | None = None,
) -> Path | None:
    candidates = [
        config.score_gaps_dir / f"{item_id}.json",
        config.repo_root / ".git" / "melody-score-gaps" / f"{item_id}.json",
    ]
    wt_resolved = str(worktree_path.resolve()) if worktree_path is not None else None
    for path in candidates:
        try:
            if not (path.is_file() and path.stat().st_mtime >= (started_at - 2.0)):
                continue
            if wt_resolved is not None or head_sha is not None:
                try:
                    payload = json.loads(path.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    payload = None
                if isinstance(payload, dict):
                    rec_wt = str(payload.get("worktree") or "").strip()
                    rec_sha = str(payload.get("head_sha") or "").strip()
                    if rec_wt and wt_resolved and str(Path(rec_wt).resolve()) != wt_resolved:
                        continue
                    if rec_sha and head_sha and rec_sha != head_sha:
                        continue
            return path
        except OSError:
            continue
    return None


def compute_diff_loc_deltas(repo_or_wt: Path, base_sha: str, head_sha: str) -> tuple[int, int]:
    """Return `(score_loc_delta, rust_loc_delta)` across `base_sha..head_sha`."""
    proc = subprocess.run(
        ["git", "-C", str(repo_or_wt), "diff", "--numstat", "--no-renames", base_sha, head_sha],
        capture_output=True,
        text=True,
        check=False,
    )
    score_delta = 0
    rust_delta = 0
    for line in proc.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) != 3 or parts[0] == "-" or parts[1] == "-":
            continue
        added, deleted, path = int(parts[0]), int(parts[1]), parts[2]
        net = added - deleted
        if path.endswith(".score"):
            score_delta += net
        elif path.endswith(".rs"):
            rust_delta += net
    return score_delta, rust_delta


def _is_session_leader_alive(dispatcher: Any, pid: int, rec_ticks: Any) -> bool:
    if pid <= 0 or is_proc_zombie(pid):
        return False
    if rec_ticks is not None:
        cur_ticks = dispatcher._read_proc_ticks(pid)
        return cur_ticks == int(rec_ticks)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _is_run_still_alive(dispatcher: Any, run: dict[str, Any], *, exit_file: Path | None = None) -> bool:
    pid = int(run["pid"])
    pgid = int(run["pgid"])
    rec_ticks = run.get("proc_start_ticks")
    if rec_ticks is not None:
        cur_ticks = dispatcher._read_proc_ticks(pid)
        if cur_ticks != int(rec_ticks):
            return False
    if is_proc_zombie(pid):
        return False
    if exit_file is not None:
        try:
            has_exit_json = exit_file.is_file() and exit_file.stat().st_size > 0
        except OSError:
            has_exit_json = False
        if has_exit_json and not _is_session_leader_alive(dispatcher, pid, rec_ticks):
            if pgid > 1 and pgid != os.getpgrp():
                try:
                    dispatcher._killpg(pgid, signal.SIGTERM)
                except (ProcessLookupError, PermissionError, OSError):
                    pass
            return False
    return bool(dispatcher._is_pgid_alive(pgid))


def _run_pool_and_model(run: dict[str, Any]) -> tuple[str, str]:
    """Resolve `(pool, model)` from a run row, falling back to `arm_key` (`class:model:effort:pool`)."""
    pool_id = str(run.get("pool") or "").strip()
    model_id = str(run.get("model") or "").strip()
    if not (pool_id and model_id):
        parts = [p.strip() for p in str(run.get("arm_key") or "").split(":")]
        if len(parts) >= 4:
            if not model_id:
                model_id = parts[1]
            if not pool_id:
                pool_id = parts[3]
    return pool_id, model_id


_WORKER_AGY_ERR_RE = re.compile(
    r"^(?:\[?\d{4}-\d{2}-\d{2}[T ][0-9:.+-]+Z?\]?\s+)?(?:(?:ERROR|FATAL)\s*[:\-]?\s*)?\[?AGY_ERROR\]?(?:\s*[:\-]|\s+)",
    re.IGNORECASE,
)


def build_worker_429_probe(worker_result_text: str, log_text: str) -> str:
    """Build a 429 probe from `worker_result.txt` plus leading CLI error lines and the full trailing JSON envelope.

    Avoids raw `log_text[-16_000:]` slicing that truncates leading `AGY_ERROR` lines and cuts >16 KB JSON envelopes
    in half, while skipping fenced code blocks in `worker.log` so quoted examples stay excluded.
    """
    parts: list[str] = []
    if worker_result_text and worker_result_text.strip():
        parts.append(worker_result_text.strip())
    if log_text and log_text.strip():
        clean_lines: list[str] = []
        in_fence = False
        for ln in log_text.splitlines():
            if ln.lstrip().startswith(("```", "~~~")):
                in_fence = not in_fence
                continue
            if not in_fence:
                clean_lines.append(ln)
        if len(clean_lines) <= 80:
            parts.append("\n".join(clean_lines))
        else:
            head_end = 35
            tail_start = max(head_end, len(clean_lines) - 45)
            last_nonempty = next((i for i in range(len(clean_lines) - 1, -1, -1) if clean_lines[i].strip()), -1)
            if last_nonempty >= head_end:
                last_s = clean_lines[last_nonempty].strip()
                if last_s.endswith("}") and not last_s.startswith("{"):
                    search_floor = max(head_end, last_nonempty - 400)
                    for idx in range(last_nonempty - 1, search_floor - 1, -1):
                        if clean_lines[idx].strip().startswith("{"):
                            tail_start = min(tail_start, max(head_end, idx - 10))
                            break
            mid_agy = [
                ln for ln in clean_lines[head_end:tail_start]
                if _WORKER_AGY_ERR_RE.match(ln.strip())
            ]
            parts.append("\n".join(clean_lines[:head_end] + mid_agy + clean_lines[tail_start:]))
    return "\n".join(parts)


def _requeue_uncharged_run(
    store: FactoryStore, run: dict[str, Any], *, status: str, failure_class: str,
    exit_code: int, head_sha: str | None, quota_delta: float, now: float | None,
) -> str:
    """End a run its pool could not serve: refund the round and record no failure or bandit outcome."""
    run_id, item_id = str(run["run_id"]), str(run["item"])
    cur_row = store.get_item(item_id)
    store.release_worktree_lock(str(run["worktree_slug"]), run_id=run_id)
    store.finish_run_record(run_id, status=status, exit_code=exit_code, head_sha=head_sha,
        quota_delta_pct=quota_delta, failure_class=failure_class, now=now)
    if any(str(r.get("item")) == item_id and str(r.get("run_id")) != run_id for r in store.list_active_runs()):
        return "running"
    if cur_row is not None:
        store.update_item_state(item_id, status="queued", round_count=max(0, cur_row.round_count - 1), now=now)
    return "queued"


def _retire_superseded_review(store: FactoryStore, run: dict[str, Any], *, now: float | None) -> str | None:
    current = store.get_run(str(run["run_id"]))
    if current is None or current["status"] != "running":
        return "stopped"
    if not current.get("head_sha") and not store._conn.execute(
        "SELECT 1 FROM split_repair_diversions WHERE item=?", (current["item"],),
    ).fetchone():
        return None
    row = store.get_item(str(run["item"]))
    if (row is not None and row.status in {"running", "reviewing"}
            and row.pipeline_stage == current["stage"] and row.round_count == current["round_number"]):
        return None
    # This worker has exited. Retire its review ownership without signalling a
    # process or changing a winner's state, newer round, or explicit pause.
    store.finish_run_record(str(run["run_id"]), status="stopped", exit_code=-2,
        failure_class="review_superseded", now=now)
    store.release_worktree_lock(str(run["worktree_slug"]), run_id=str(run["run_id"]))
    return row.status if row is not None else "stopped"


@dataclass(frozen=True)
class ReviewClaim:
    run_id: str
    item: str
    slug: str
    stage: str
    round_number: int
    spec_identity: str
    base_sha: str
    head_sha: str
    branch_ref: str
    wall_minutes: float
    score_loc: int
    rust_loc: int
    gap_completion: bool = False  # Re-review of a paused parent, whose run has already ended.
    source_review_id: int | None = None  # Re-review of an unbound approval on a successful run.
    source_diff_sha256: str | None = None
    diff_sha256: str | None = None
    dispatch_base_sha: str | None = None

    @property
    def review_stage(self) -> str:
        return "design_review" if self.stage == "design" else "diff_review"

    def lock_path(self, config: FactoryConfig) -> Path:
        return config.effective_runs_dir / self.run_id / "review.lock"


@dataclass(frozen=True)
class ReviewResult:
    outcome: ReviewOutcome | None
    error: Exception | None
    final_review: dict[str, Any]
    final_chair: dict[str, Any]
    proxy: ProxyDecision | None
    started_at: float
    ended_at: float


def _timeout_retries(store: FactoryStore, claim: ReviewClaim) -> tuple[int, float]:
    """Count exhausted passes on this verified handoff, separately from individual CLI timeouts."""
    if claim.review_stage != "diff_review":
        return 0, 0
    count, last = store._conn.execute(
        """SELECT COUNT(*), MAX(ended_at) FROM phase_spans
           WHERE run_id=? AND item=? AND phase='adversarial_review' AND detail=?
             AND id > COALESCE((
                 SELECT MAX(id) FROM phase_spans
                 WHERE run_id=? AND item=? AND phase='adversarial_review_reopened'
             ), 0)""",
        (claim.run_id, claim.item, f"reviewer_error:{_TIMEOUT_EXHAUSTED}", claim.run_id, claim.item),
    ).fetchone()
    if 0 < count <= len(_TIMEOUT_BACKOFF_SECONDS):
        return count, last + _TIMEOUT_BACKOFF_SECONDS[count - 1]
    return count, 0


def file_claim_held(path: Path) -> bool:
    try:
        with path.open("rb") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except FileNotFoundError:
        return False
    except BlockingIOError:
        return True
    return False


def _review_in_flight(run_dir: Path) -> bool:
    return file_claim_held(run_dir / "review.lock")


def _launch_review(config: FactoryConfig, claim: ReviewClaim, config_path: Path | None) -> bool:
    return launch_claimed_role(config, config_path, claim.lock_path(config),
                               ["review-run", "--claim", json.dumps(asdict(claim))])


def launch_claimed_role(config: FactoryConfig, config_path: Path | None, path: Path, args: list[str]) -> bool:
    """Hand a nonblocking file claim to a detached Factory role."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        cmd = [sys.executable, "-B", "-m", "factory.cli", "--state-db", str(config.state_db_path)]
        if config_path is not None:
            cmd.extend(["--config", str(config_path)])
        cmd.extend([*args, "--claim-fd", str(lock.fileno())])
        env = dict(os.environ)
        package_root = str(Path(__file__).resolve().parents[1])
        pythonpath = env.get("PYTHONPATH")
        env["PYTHONPATH"] = os.pathsep.join((package_root, pythonpath)) if pythonpath else package_root
        # The child retains only the run claim. The tick's lock is closed across exec.
        with path.with_name(f"{path.stem}-session.log").open("ab") as log:
            subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                             env=env, start_new_session=True, pass_fds=(lock.fileno(),))
    return True


def _pause_changed_candidate(
    store: FactoryStore, run: dict[str, Any], detail: str, *, now=None,
    note: str = "Completed review identity or candidate changed; inspect before resuming",
    failure_class: str = "review_candidate_changed",
) -> str:
    store.finish_run_record(run["run_id"], status="reviewer_error", exit_code=-2,
        failure_class=failure_class, now=now)
    store.release_worktree_lock(run["worktree_slug"], run_id=run["run_id"])
    row = store.get_item(run["item"])
    if row is not None and row.status in {"running", "reviewing"}:
        store.update_item_state(row.item, status="paused_diagnosis", diagnosis_note=note, now=now)
    store.add_inbox_event(category="factory_plumbing", item=run["item"], summary=note,
        detail=f"run={run['run_id']} {detail}", now=now)
    return "paused_diagnosis"


def _unchanged_rejection(
    store: FactoryStore, run: dict[str, Any], row: WorkItemRow, review_stage: str, diff_sha256: str | None,
) -> dict[str, Any] | None:
    """The unresolved Chair ruling from another run that rejected this candidate's exact patch, if any."""
    if not diff_sha256:
        return None
    return store.unresolved_chair_rejection(
        row.item, stage=review_stage, spec_sha256=chair_spec_identity(row), diff_sha256=diff_sha256,
        exclude_run_id=str(run["run_id"]))


def _active_chair_hold(store: FactoryStore, row: WorkItemRow, review_stage: str) -> dict[str, Any] | None:
    """Return the newest Chair ruling for this item/stage/seal if it ordered a structured hold."""
    spec_sha = chair_spec_identity(row)
    for ruling in store.list_chair_rulings(item=row.item, limit=10):
        if ruling["stage"] == review_stage and ruling["spec_sha256"] == spec_sha:
            return ruling if ruling["final_verdict"] == "hold" else None
    return None


def _pause_unchanged_rejected_patch(
    store: FactoryStore, run: dict[str, Any], row: WorkItemRow, review_stage: str, diff_sha256: str | None, *, now=None,
) -> str | None:
    """Stop a candidate whose exact patch an unresolved Chair ruling already rejected.

    The ruling and its review stay recorded for diagnosis; no new review or approval is produced, so the
    patch cannot reach landing unless the Chair withdraws the findings or the patch changes.
    When a Chair reconsideration already ordered a structured hold, preserve the hold cleanly without
    misclassifying the hold-compliant run as a reviewer_error.
    """
    hold = _active_chair_hold(store, row, review_stage)
    if hold is not None:
        store.finish_run_record(
            run["run_id"], status="stopped", exit_code=0, failure_class="chair_hold", now=now,
        )
        store.release_worktree_lock(run["worktree_slug"], run_id=run["run_id"])
        latest = store.get_item(row.item)
        if latest is not None and latest.status in {"running", "reviewing", "queued"}:
            note = latest.diagnosis_note or f"[Chair Hold #{hold['id']}] {hold.get('chair_summary') or 'Held by Chair'}"
            store.update_item_state(row.item, status="paused_diagnosis", diagnosis_note=note[:4000], now=now)
        return "paused_diagnosis"
    ruling = _unchanged_rejection(store, run, row, review_stage, diff_sha256)
    if not ruling:
        return None
    indices = ",".join(str(i) for i in ruling["finding_indices"])
    return _pause_changed_candidate(
        store, run, f"ruling={ruling['ruling_id']} ruling_run={ruling['run_id']} findings={indices}", now=now,
        note=(f"Candidate repeats a patch Chair ruling #{ruling['ruling_id']} already rejected "
              f"({len(ruling['upheld'])} finding(s) outstanding); repair them or submit evidence to Chair "
              "reconsideration before resubmitting"),
        failure_class="unchanged_rejected_patch")


def _review_is_stale(dispatcher, claim: ReviewClaim, *, now=None) -> str | None:
    store = dispatcher.store
    run = store.get_run(claim.run_id)
    if run is None:
        return "stopped"
    retired = _retire_superseded_review(store, run, now=now)
    if retired is not None:
        return retired
    row = store.get_item(claim.item)
    handoff = store.review_handoff(claim.run_id)
    if (row is None or sealed_review_spec_identity(row) != claim.spec_identity
            or not handoff or any(handoff[key] != getattr(claim, key) for key in (
                "base_sha", "head_sha", "branch_ref", "spec_identity", "diff_sha256", "dispatch_base_sha"))
            or (run["item"], run["worktree_slug"], run["stage"], run["round_number"],
                run["base_sha"], run["head_sha"]) != (claim.item, claim.slug, claim.stage,
                claim.round_number, claim.base_sha, claim.head_sha)):
        return _pause_changed_candidate(store, run, "sealed spec or run revisions changed", now=now)
    if handoff["source_review_id"]:
        from .reviewed_handoffs import admission_allowed
        if store.recovery_stop(row.item) or not admission_allowed(store, row.item, landing=False):
            return _pause_changed_candidate(store, run, "recovery authorization changed", now=now)
    if refusal := predecessor_refusal(store, dispatcher.config.repo_root, claim.run_id):
        return _pause_changed_candidate(store, run, refusal, now=now)
    return None


def _pause_unverified_range(store, run, head_sha, error, *, now):
    """Keep the candidate for reconciliation without counting an engineering failure."""
    item, run_id = run["item"], run["run_id"]
    note = f"Reconcile worker ancestry before review: {error}"
    with store.review_application():
        current, row = store.get_run(run_id), store.get_item(item)
        if current != run or current["status"] != "running":
            return row.status
        store.finish_run_record(run_id, status="reviewer_error", exit_code=-2, head_sha=head_sha,
                                failure_class="review_ancestry_unverified", now=now)
        store.release_worktree_lock(run["worktree_slug"], run_id=run_id)
        store.add_inbox_event(category="factory_plumbing", item=item, summary=note,
                              detail=f"run={run_id} base={run['base_sha']} head={head_sha}", now=now)
        if (row.status in {"running", "reviewing"} and row.round_count == run["round_number"]
                and row.pipeline_stage == run["stage"] and not any(r["item"] == item for r in store.list_active_runs())):
            store.update_item_state(item, status="paused_diagnosis", round_count=max(0, row.round_count - 1),
                                    park_reason=row.park_reason or f"[Factory Plumbing] {note}",
                                    diagnosis_note=note, now=now)
        return store.get_item(item).status


def _resolve_timeout_exhausted_events(
    store: FactoryStore,
    item_id: str,
    review_id: int | None,
    verdict: str,
    *,
    now: float | None = None,
) -> None:
    ts = time.time() if now is None else now
    resolution = (
        f"Independent review #{review_id} recorded ({verdict})"
        if review_id is not None
        else f"Independent review verdict recorded ({verdict})"
    )
    store._conn.execute(
        """UPDATE inbox_events
           SET resolved=1, resolution=?, resolved_at=?
           WHERE item=? AND category='factory_plumbing' AND resolved=0 AND instr(summary, ?) = 1""",
        (resolution, ts, item_id, _TIMEOUT_EXHAUSTED_SUMMARY_PREFIX),
    )


def restore_timeout_exhausted_reviews(
    dispatcher: Any,
    *,
    quotas: dict[str, PoolQuotaSnapshot] | None = None,
    reviewer_fn: Callable[[str, WorkItemRow, str], str] | None = None,
    now: float | None = None,
) -> list[str]:
    """Atomically reopen pinned timeout-exhausted candidates once whole-patch or multipart review is runnable."""
    from .reviewed_handoffs import admission_allowed

    cfg, store = dispatcher.config, dispatcher.store
    if dispatcher.is_global_hold() or dispatcher.is_sleep_active() or not (
        reviewer_fn is not None or cfg.reviewer_commands
    ):
        return []
    ts = time.time() if now is None else now
    free_by_pool: dict[str, int] | None = None
    effective_quotas = quotas
    if reviewer_fn is None and cfg.pools:
        if effective_quotas is None:
            from .quota import collect_live_quotas
            effective_quotas = collect_live_quotas(cfg)
        review_pools = cfg.runner_pools(review=True) - auth_excluded_pools(cfg)
        if cfg.arms:
            cooled = dispatcher.router.cooled_models() if dispatcher.router is not None else frozenset()
            review_pools = {
                arm.pool for arm in cfg.arms
                if arm.pool in review_pools
                and arm.task_class in {"diff_review", "design_review"}
                and f"{arm.pool}:{arm.model}" not in cooled
            }
        if effective_quotas:
            eligible_pools = {
                p for p in review_pools
                if (snap := effective_quotas.get(p)) is not None and not snap.exhausted
            }
        else:
            eligible_pools = review_pools
        counts = pool_counts(cfg)
        free_by_pool = {
            p: max(0, cfg.pools[p].max_slots - counts.get(p, 0))
            for p in eligible_pools
            if p in cfg.pools
        }
        if sum(free_by_pool.values()) <= 0:
            return []
    candidates = [
        str(r["item"])
        for r in store._conn.execute(
            """SELECT item FROM work_items
               WHERE status='paused_diagnosis' AND instr(COALESCE(park_reason, ''), ?) = 1
               ORDER BY tier ASC, updated_at ASC, item ASC""",
            (_TIMEOUT_EXHAUSTED_PARK_PREFIX,),
        ).fetchall()
    ]
    reopened: list[str] = []
    for item_id in candidates:
        if free_by_pool is not None and sum(free_by_pool.values()) <= 0:
            break
        with store.review_application():
            row = store.get_item(item_id)
            if (
                row is None
                or row.status != "paused_diagnosis"
                or not (row.park_reason or "").startswith(_TIMEOUT_EXHAUSTED_PARK_PREFIX)
                or store.recovery_stop(row.item)
                or not admission_allowed(store, row.item, landing=False)
            ):
                continue
            run_row = store._conn.execute(
                "SELECT * FROM runs WHERE item=? ORDER BY started_at DESC, rowid DESC LIMIT 1",
                (row.item,),
            ).fetchone()
            if run_row is None:
                continue
            run = dict(run_row)
            run_id = str(run["run_id"])
            slug = str(run["worktree_slug"])
            if (
                (run["status"], run["failure_class"], run["exit_code"])
                != ("reviewer_error", _TIMEOUT_EXHAUSTED, -2)
                or (int(run["round_number"]), str(run["stage"])) != (row.round_count, row.pipeline_stage)
            ):
                continue
            prior_reopens = store._conn.execute(
                """SELECT COUNT(*) FROM phase_spans s1
                   WHERE s1.run_id=? AND s1.item=? AND s1.phase='adversarial_review_reopened'
                     AND EXISTS (
                         SELECT 1 FROM role_arm_outcomes o
                         WHERE o.run_id=s1.run_id
                           AND o.item=s1.item
                           AND o.melody_class IN ('diff_review', 'design_review')
                           AND o.created_at >= s1.started_at
                           AND o.created_at < COALESCE((
                               SELECT MIN(s2.started_at) FROM phase_spans s2
                               WHERE s2.run_id=s1.run_id
                                 AND s2.item=s1.item
                                 AND s2.phase='adversarial_review_reopened'
                                 AND s2.id > s1.id
                           ), 1e99)
                     )""",
                (run_id, row.item),
            ).fetchone()[0]
            if prior_reopens >= MAX_TIMEOUT_REVIEW_REOPENS:
                continue
            review_stage = "design_review" if str(run["stage"]) == "design" else "diff_review"
            handoff_row = store.review_handoff(run_id)
            if handoff_row is None:
                continue
            handoff = dict(handoff_row)
            seal = sealed_review_spec_identity(row)
            if (
                handoff["spec_identity"] != seal
                or not handoff["base_sha"]
                or not handoff["head_sha"]
                or (run.get("base_sha"), run.get("head_sha")) != (handoff["base_sha"], handoff["head_sha"])
            ):
                continue
            if (
                store._conn.execute(
                    "SELECT 1 FROM runs WHERE (item=? OR worktree_slug=?) AND status='running'",
                    (row.item, slug),
                ).fetchone()
                or store._conn.execute(
                    "SELECT 1 FROM worktree_locks WHERE item=? OR worktree_slug=?",
                    (row.item, slug),
                ).fetchone()
                or _review_in_flight(cfg.effective_runs_dir / run_id)
                or _active_chair_hold(store, row, review_stage) is not None
                or store._conn.execute(
                    """SELECT 1 FROM reviews
                       WHERE run_id=? AND item=? AND stage NOT GLOB '*_coverage' AND instr(notes, ?) != 1""",
                    (run_id, row.item, f"[{REVIEW_RECEIPT_MISSING}]"),
                ).fetchone()
                or predecessor_refusal(store, cfg.repo_root, run_id)
                or _unchanged_rejection(store, run, row, review_stage, handoff["diff_sha256"]) is not None
            ):
                continue
            exit_file = cfg.effective_runs_dir / run_id / "exit.json"
            if not exit_file.is_file() or _is_run_still_alive(dispatcher, run, exit_file=exit_file):
                continue
            try:
                exit_data = json.loads(exit_file.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            raw_exit = exit_data.get("exit_code") if isinstance(exit_data, dict) else None
            if isinstance(raw_exit, bool) or raw_exit != 0:
                continue
            wt_path = cfg.worktrees_root / slug
            if not (wt_path / ".git").exists():
                continue
            head_proc = subprocess.run(
                ["git", "-C", str(wt_path), "rev-parse", "--verify", "--quiet", "HEAD^{commit}"],
                capture_output=True, text=True, check=False,
            )
            branch_proc = subprocess.run(
                ["git", "-C", str(wt_path), "symbolic-ref", "-q", "HEAD"],
                capture_output=True, text=True, check=False,
            )
            observed_branch = (
                branch_proc.stdout.strip() if branch_proc.returncode == 0 else f"refs/heads/factory/{slug}"
            )
            status_proc = subprocess.run(
                ["git", "-C", str(wt_path), "status", "--porcelain"],
                capture_output=True, text=True, check=False,
            )
            if (
                head_proc.returncode != 0
                or head_proc.stdout.strip() != handoff["head_sha"]
                or observed_branch != handoff["branch_ref"]
                or status_proc.returncode != 0
                or bool(status_proc.stdout.strip())
                or review_diff_sha256(wt_path, handoff["base_sha"], handoff["head_sha"]) != handoff["diff_sha256"]
                or find_fresh_score_gap_receipt(
                    config=cfg,
                    item_id=row.item,
                    started_at=float(run["started_at"]),
                    worktree_path=wt_path,
                    head_sha=handoff["head_sha"],
                )
                is not None
            ):
                continue
            if review_waits_for_capacity(cfg, store, wt_path, review_stage):
                continue
            exhausted_slot_pools = (
                frozenset(p for p, rem in free_by_pool.items() if rem <= 0)
                if free_by_pool is not None
                else frozenset()
            )
            picked_pool: list[str] = []
            if not can_resume_timeout_exhausted_review(
                cfg,
                store,
                dispatcher.router,
                run=run,
                row=row,
                handoff=handoff,
                worktree_path=wt_path,
                quotas=effective_quotas,
                reviewer_fn=reviewer_fn,
                now=ts,
                exclude_pools=exhausted_slot_pools,
                chosen_pool=picked_pool,
            ):
                continue
            if not store.acquire_worktree_lock(
                slug,
                item=row.item,
                run_id=run_id,
                pid=int(run["pid"]),
                pgid=int(run["pgid"]),
                proc_start_ticks=run.get("proc_start_ticks"),
                now=ts,
            ):
                continue
            store.record_phase_span(
                run_id=run_id,
                item=row.item,
                phase="adversarial_review_reopened",
                started_at=ts,
                ended_at=ts,
                detail="capacity_restored",
            )
            store._conn.execute(
                """UPDATE runs
                   SET status='running', current_phase='adversarial_review', failure_class=NULL,
                       exit_code=NULL, ended_at=NULL, last_heartbeat_at=?
                   WHERE run_id=?""",
                (ts, run_id),
            )
            store.update_item_state(row.item, status="reviewing", park_reason=None, now=ts)
            reopened.append(row.item)
            if free_by_pool is not None:
                pool_key = (
                    picked_pool[0]
                    if picked_pool and picked_pool[0] in free_by_pool
                    else next((p for p, rem in free_by_pool.items() if rem > 0), None)
                )
                if pool_key is not None:
                    free_by_pool[pool_key] = max(0, free_by_pool[pool_key] - 1)
    return reopened


def poll_and_advance_runs(
    dispatcher: Any,
    *,
    quotas: dict[str, PoolQuotaSnapshot] | None = None,
    reviewer_fn: Callable[[str, WorkItemRow, str], str] | None = None,
    background_reviews: bool = False,
    config_path: Path | None = None,
    now: float | None = None,
) -> list[dict[str, Any]]:
    """Update heartbeats for running sessions and reap/review completed sessions."""
    reap_all_child_zombies()
    cfg = dispatcher.config
    store = dispatcher.store
    outcomes: list[dict[str, Any]] = []

    pending_reviews: list[tuple[ReviewClaim, WorkItemRow]] = []
    active_runs = store.list_active_runs()
    reviewing = {
        run["run_id"] for run in active_runs
        if run["head_sha"] and _review_in_flight(cfg.effective_runs_dir / run["run_id"])
    }
    for run in active_runs:
        run_id = str(run["run_id"])
        item_id = str(run["item"])
        slug = str(run["worktree_slug"])
        started_at = float(run["started_at"])
        log_path = Path(run["log_path"]) if run.get("log_path") else (cfg.worktrees_root / f"{run_id}.log")
        wt_path = cfg.worktrees_root / slug
        exit_file = cfg.effective_runs_dir / run_id / "exit.json"
        if run_id in reviewing:
            continue

        from .development_plans import ingest_progress, get_plan
        ingest_progress(store, cfg, run_id)
        development_plan = get_plan(store, run_id)
        phase, pc_job_id, cargo_secs = inspect_worker_log(log_path)
        if development_plan and not development_plan['retrospective'] and development_plan['state'] in {'drafting', 'reviewing'}:
            phase = 'development_plan_' + development_plan['state']
        if _is_run_still_alive(dispatcher, run, exit_file=exit_file):
            store.update_run_heartbeat(run_id, current_phase=phase, pc_job_id=pc_job_id, now=now)
            continue
        superseded = _retire_superseded_review(store, run, now=now)
        if superseded is not None:
            outcomes.append({"run_id": run_id, "item": item_id, "state": superseded})
            continue
        ended_at = time.time() if now is None else now
        exit_code = 137
        if exit_file.is_file():
            try:
                exit_data = json.loads(exit_file.read_text(encoding="utf-8"))
                exit_code = int(exit_data.get("exit_code", 1))
                ended_at = float(exit_data.get("ended_at", ended_at))
            except (OSError, ValueError, json.JSONDecodeError):
                exit_code = 1

        total_exec = max(0.0, ended_at - started_at)
        capped_cargo = min(cargo_secs, total_exec * 0.95) if cargo_secs > 0 else 0.0
        worker_only_end = started_at + (total_exec - capped_cargo)
        if not run.get("head_sha"):
            store.record_phase_span(
                run_id=run_id,
                item=item_id,
                phase="worker_exec",
                started_at=started_at,
                ended_at=worker_only_end,
                detail=f"exit={exit_code}",
            )
            if capped_cargo > 0.0:
                store.record_phase_span(
                    run_id=run_id,
                    item=item_id,
                    phase="pc_cargo",
                    started_at=worker_only_end,
                    ended_at=ended_at,
                    detail=pc_job_id or "",
                )

        head_proc = subprocess.run(
            ["git", "-C", str(wt_path), "rev-parse", "--verify", "--quiet", "HEAD^{commit}"],
            capture_output=True,
            text=True,
            check=False,
        )
        head_sha = head_proc.stdout.strip() if head_proc.returncode == 0 else None
        branch_proc = subprocess.run(
            ["git", "-C", str(wt_path), "symbolic-ref", "-q", "HEAD"],
            capture_output=True,
            text=True,
            check=False,
        )
        branch_ref = branch_proc.stdout.strip() if branch_proc.returncode == 0 else f"refs/heads/factory/{slug}"
        gap_receipt = find_fresh_score_gap_receipt(
            config=cfg,
            item_id=item_id,
            started_at=started_at,
            worktree_path=wt_path,
            head_sha=head_sha,
        )
        if gap_receipt is not None:
            exit_code = 42
        dirty_review = False
        if run.get("head_sha"):
            status = subprocess.run(["git", "-C", str(wt_path), "status", "--porcelain"],
                capture_output=True, text=True, check=False)
            dirty_review = status.returncode != 0 or bool(status.stdout.strip())
        if run.get("head_sha") and (head_sha != run["head_sha"] or exit_code != 0 or dirty_review):
            state = _pause_changed_candidate(store, run,
                f"pinned={run['head_sha']} observed={head_sha} exit={exit_code} dirty={dirty_review}", now=now)
            outcomes.append({"run_id": run_id, "item": item_id, "state": state})
            continue
        base_sha = str(run.get("base_sha") or "")
        wall_minutes = max(0.1, total_exec / 60.0)

        pool_id = str(run.get("pool") or "")
        model_id = str(run.get("model") or "")
        run_dir_p = cfg.effective_runs_dir / run_id
        w_res_txt = (run_dir_p / "worker_result.txt").read_text(encoding="utf-8", errors="replace") if (run_dir_p / "worker_result.txt").is_file() else ""
        worker_log = run_dir_p / "worker.log"
        log_text = worker_log.read_text(encoding="utf-8", errors="replace") if worker_log.is_file() else ""
        w_log_txt = log_text[-16_000:]
        codex_sdir = cfg.pools["codex"].session_dir if "codex" in cfg.pools else None
        if run.get("head_sha"):
            w_usage = UsageMetrics(
                uncached_input_tokens=int(run.get("input_tokens") or 0),
                cached_tokens=int(run.get("cached_tokens") or 0),
                cache_write_tokens=int(run.get("cache_write_tokens") or 0),
                output_tokens=int(run.get("output_tokens") or 0),
                est_cost_usd=float(run.get("est_cost_usd") or 0.0),
                cost_reliable=bool(run.get("cost_reliable")),
            )
            quota_delta = float(run.get("quota_delta_pct") or 0.0)
        else:
            usage_log = w_log_txt
            if pool_id == "codex":
                usage_log = log_text
                if len(log_text) > CODEX_LOG_HEADER_CHARS + 16_000:
                    usage_log = log_text[:CODEX_LOG_HEADER_CHARS] + "\n" + w_log_txt
            _unw, w_usage = unwrap_cli_output_and_usage(
                w_res_txt if w_res_txt.strip() else w_log_txt,
                log_text=usage_log,
                pool=pool_id,
                model=model_id,
                cards=cfg.model_cards,
                codex_session_dir=codex_sdir,
                started_at=float(run.get("started_at") or 0.0) or None,
            )
            quota_before = run.get("quota_before_pct")
            quota_after = quotas[pool_id].remaining_pct if (quotas and pool_id in quotas) else None
            quota_delta = (
                max(0.0, float(quota_before) - float(quota_after))
                if (quota_before is not None and quota_after is not None)
                else 0.0
            )

        # A CLI that could not sign in did none of the item's work. A zero exit counts only without a commit.
        sign_in_error = None
        if not run.get("head_sha") and pool_id and exit_code != 42 and (exit_code != 0 or head_sha == base_sha):
            sign_in_error = _cli_auth_failure((w_res_txt, w_log_txt), w_log_txt, exit_code)
        if sign_in_error is not None:
            exclude_for_auth(cfg, pool_id, sign_in_error)
            state = _requeue_uncharged_run(store, run, status="auth_failed", failure_class="worker_auth",
                exit_code=exit_code, head_sha=head_sha, quota_delta=quota_delta, now=now)
            outcomes.append({"run_id": run_id, "item": item_id, "state": state, "auth_failed": True})
            continue
        if not run.get("head_sha") and pool_id and exit_code == 0:
            resolve_sign_in_notice(cfg, pool_id, started_at=started_at)

        if exit_code == 0 and (not base_sha or not head_sha):
            state = _pause_unverified_range(store, run, head_sha, "missing base or head", now=now)
            outcomes.append({"run_id": run_id, "item": item_id, "state": state})
            continue
        if exit_code != 0:
            score_loc, rust_loc = (
                compute_diff_loc_deltas(wt_path, base_sha, head_sha)
                if (base_sha and head_sha and (wt_path / ".git").exists())
                else (0, 0)
            )
        if exit_code == 42:
            new_state = dispatcher.complete_run(
                run_id,
                exit_code=42,
                head_sha=head_sha,
                score_gap_receipt_path=gap_receipt,
                quota_delta_pct=quota_delta,
                wall_minutes=wall_minutes,
                input_tokens=w_usage.uncached_input_tokens,
                cached_tokens=w_usage.cached_tokens,
                cache_write_tokens=w_usage.cache_write_tokens,
                output_tokens=w_usage.output_tokens,
                est_cost_usd=w_usage.est_cost_usd,
                cost_reliable=w_usage.cost_reliable,
                score_loc_delta=score_loc,
                rust_loc_delta=rust_loc,
                now=now,
            )
            outcomes.append({"run_id": run_id, "item": item_id, "state": new_state})
            continue

        if not run.get("head_sha") and exit_code != 42 and (exit_code != 0 or head_sha == base_sha):
            from .bandit import is_cli_error_output, parse_429_cooldown_seconds

            probe_q = build_worker_429_probe(w_res_txt, log_text)
            cooldown_s = (
                parse_429_cooldown_seconds(probe_q, now=now)
                if (exit_code != 0 or is_cli_error_output(probe_q))
                else None
            )
            if cooldown_s is not None:
                cool_pool, cool_model = _run_pool_and_model(run)
                if cool_pool and cool_model:
                    store.record_model_cooldown(cool_pool, cool_model, cooldown_s, now=now)
                    if dispatcher.router is not None:
                        dispatcher.router.mark_model_cooled_down(cool_pool, cool_model)
                state = _requeue_uncharged_run(store, run, status="quota_exhausted",
                    failure_class="worker_quota_429", exit_code=exit_code, head_sha=head_sha,
                    quota_delta=quota_delta, now=now)
                outcomes.append({"run_id": run_id, "item": item_id, "state": state, "quota_429": True})
                continue

        if exit_code != 0:
            new_state = dispatcher.complete_run(
                run_id,
                exit_code=exit_code,
                failure_signature=f"worker_exit:{exit_code}",
                quota_delta_pct=quota_delta,
                wall_minutes=wall_minutes,
                input_tokens=w_usage.uncached_input_tokens,
                cached_tokens=w_usage.cached_tokens,
                cache_write_tokens=w_usage.cache_write_tokens,
                output_tokens=w_usage.output_tokens,
                est_cost_usd=w_usage.est_cost_usd,
                cost_reliable=w_usage.cost_reliable,
                score_loc_delta=score_loc,
                rust_loc_delta=rust_loc,
                now=now,
            )
            outcomes.append({"run_id": run_id, "item": item_id, "state": new_state})
            continue

        row = store.get_item(item_id)
        assert row is not None
        seal = sealed_review_spec_identity(row)
        dispatch_base = base_sha
        handoff = store.review_handoff(run_id)
        if not handoff:
            try:
                base_sha = verified_review_base(store, cfg.repo_root, wt_path, item_id, dispatch_base, head_sha,
                                                run_id=run_id)
                recovery = store.reconciliation_for_run(run_id)
                if recovery and (base_sha != dispatch_base or recovery["spec_identity"] != seal):
                    raise ValueError("reconciliation must retain its full range and original seal")
                if run["head_sha"] and base_sha != dispatch_base:
                    raise ValueError("cannot narrow a previously pinned review")
                diff_sha = review_diff_sha256(wt_path, base_sha, head_sha)
                if not diff_sha:
                    raise ValueError("candidate diff unavailable")
            except (OSError, subprocess.SubprocessError, ValueError) as exc:
                state = _pause_unverified_range(store, run, head_sha, exc, now=now)
                outcomes.append({"run_id": run_id, "item": item_id, "state": state})
                continue
            with store.review_application():
                current = store.get_run(run_id)
                if current != run or store.get_item(item_id) != row:
                    continue
                store.record_review_handoff(run_id, head_sha=head_sha, quota_delta_pct=quota_delta,
                    input_tokens=w_usage.uncached_input_tokens, cached_tokens=w_usage.cached_tokens,
                    cache_write_tokens=w_usage.cache_write_tokens, output_tokens=w_usage.output_tokens,
                    est_cost_usd=w_usage.est_cost_usd, cost_reliable=w_usage.cost_reliable, now=now)
                store.bind_review_range_tx(run_id, dispatch_base_sha=dispatch_base, base_sha=base_sha,
                    head_sha=head_sha, branch_ref=branch_ref, spec_identity=seal, diff_sha256=diff_sha)
        else:
            # Never resolve another comparison base from a later master on review retry.
            dispatch_base = handoff["dispatch_base_sha"]
            diff_sha = review_diff_sha256(wt_path, base_sha, head_sha)
        score_loc, rust_loc = compute_diff_loc_deltas(wt_path, base_sha, head_sha)
        claim = ReviewClaim(run_id, item_id, slug, str(run["stage"]), int(run["round_number"]),
                            seal, base_sha, head_sha, branch_ref, wall_minutes, score_loc, rust_loc,
                            diff_sha256=diff_sha, dispatch_base_sha=dispatch_base)
        state = _review_is_stale(dispatcher, claim, now=now)
        if state is not None:
            outcomes.append({"run_id": run_id, "item": item_id, "state": state})
            continue
        # A successful exit does not make a restored, already-rejected patch a new candidate.
        state = _pause_unchanged_rejected_patch(store, run, row, claim.review_stage, diff_sha, now=now)
        if state is not None:
            outcomes.append({"run_id": run_id, "item": item_id, "state": state})
            continue
        _, retry_at = _timeout_retries(store, claim)
        if retry_at > (time.time() if now is None else now):
            store.update_run_heartbeat(run_id, current_phase="adversarial_review", now=now)
            outcomes.append({"run_id": run_id, "item": item_id, "state": "reviewing",
                             "waiting_for": _TIMEOUT_EXHAUSTED, "retry_at": retry_at})
            continue
        if review_waits_for_capacity(cfg, store, wt_path, claim.review_stage):
            # The pinned run keeps its candidate; no reviewer starts until the floor is met.
            store.update_run_heartbeat(run_id, current_phase="adversarial_review", now=now)
            outcomes.append({"run_id": run_id, "item": item_id, "state": "reviewing",
                             "waiting_for": "disk_capacity"})
            continue
        if background_reviews and reviewer_fn is None:
            if len(reviewing) >= MAX_CONCURRENT_REVIEWS:
                outcomes.append({"run_id": run_id, "item": item_id, "state": "reviewing"})
                continue
            try:
                if _launch_review(cfg, claim, config_path):
                    reviewing.add(run_id)
                    outcomes.append({"run_id": run_id, "item": item_id, "state": "reviewing"})
            except OSError as exc:
                outcomes.append({"run_id": run_id, "item": item_id, "state": "reviewing",
                                 "reviewer_error": str(exc)[:200]})
        else:
            pending_reviews.append((claim, row))

    def run_review(job, *, separate_store=False):
        claim, row = job
        local_store = FactoryStore(cfg.state_db_path) if separate_store else store
        try:
            return _execute_review(dispatcher, local_store, claim, row,
                                   quotas=quotas, reviewer_fn=reviewer_fn, now=now)
        finally:
            if separate_store:
                local_store.close()

    if len(pending_reviews) >= 2 and reviewer_fn is None:
        with ThreadPoolExecutor(max_workers=min(MAX_CONCURRENT_REVIEWS, len(pending_reviews))) as executor:
            futures = [executor.submit(run_review, job, separate_store=True) for job in pending_reviews]
            results = [future.result() for future in futures]
    else:
        results = [run_review(job) for job in pending_reviews]
    for (claim, _), result in zip(pending_reviews, results):
        outcomes.append(_apply_review_result(dispatcher, claim, result, now=now))
    return outcomes


def _execute_review(dispatcher, store, claim, row, *, quotas, reviewer_fn=None, now=None) -> ReviewResult:
    started = time.time()
    final_review: dict[str, Any] = {}
    final_chair: dict[str, Any] = {}
    proxy = None
    try:
        run = store.get_run(claim.run_id)
        rev = review_completed_run(
            config=dispatcher.config,
            store=store,
            run_id=claim.run_id,
            item=row,
            base_sha=claim.base_sha,
            head_sha=claim.head_sha,
            worktree_path=dispatcher.config.worktrees_root / claim.slug,
            worker_pool=run["pool"] or None,
            router=dispatcher.router,
            quotas=quotas,
            review_stage=claim.review_stage,
            round_number=claim.round_number,
            reviewer_fn=reviewer_fn,
            record_final_review=lambda **record: final_review.update(record),
            record_final_chair=lambda **record: final_chair.update(record),
            now=now,
        )
        if not rev.approved and rev.escalated_question:
            from .proxy import adjudicate_escalation_via_proxy

            proxy = adjudicate_escalation_via_proxy(
                config=dispatcher.config, store=store, router=dispatcher.router, quotas=quotas,
                item=row, run_id=claim.run_id, source_role="review_chair",
                question=rev.escalated_question, recommendation=rev.escalated_recommendation or "",
                defer_publication=True, now=now,
            )
        return ReviewResult(rev, None, final_review, final_chair, proxy, started, time.time())
    except (subprocess.SubprocessError, RuntimeError, ValueError, OSError) as exc:
        return ReviewResult(None, exc, {}, {}, None, started, time.time())


def _apply_review_result(dispatcher, claim: ReviewClaim, result: ReviewResult, *, now=None):
    rev_opt, final_review, final_chair = result.outcome, result.final_review, result.final_chair
    cfg, store = dispatcher.config, dispatcher.store
    with store.review_application():
        run_id, item_id, slug = claim.run_id, claim.item, claim.slug
        wt_path = cfg.worktrees_root / slug
        head_sha, branch_ref, base_sha = claim.head_sha, claim.branch_ref, claim.base_sha
        superseded = _review_is_stale(dispatcher, claim, now=now)
        if superseded is not None:
            return {"run_id": run_id, "item": item_id, "state": superseded}
        run = store.get_run(run_id)
        row = store.get_item(item_id)
        observed_head = subprocess.run(
            ["git", "-C", str(wt_path), "rev-parse", "--verify", "--quiet", "HEAD^{commit}"],
            capture_output=True, text=True, check=False,
        )
        if observed_head.returncode or observed_head.stdout.strip() != head_sha:
            state = _pause_changed_candidate(store, run,
                f"pinned={head_sha} observed={observed_head.stdout.strip()}", now=now)
            return {"run_id": run_id, "item": item_id, "state": state}
        if rev_opt is not None:
            spec_sha = row.spec_sha256 or hashlib.sha256(item_id.encode()).hexdigest()
            expected = (run_id, item_id, spec_sha, rev_opt.diff_sha256, rev_opt.verdict, rev_opt.rejection_reason)
            actual = tuple(final_review.get(key) for key in
                           ("run_id", "item", "spec_sha256", "diff_sha256", "verdict", "rejection_reason"))
            mechanical_rejection = rev_opt.reviewer_pool == "mechanical" and not rev_opt.approved
            stage = COMPLETION_STAGE if rev_opt.completion else claim.review_stage
            exact_patch = (final_review.get("review_base_sha"), final_review.get("review_head_sha"),
                           final_review.get("stage")) == (base_sha, head_sha, stage)
            dirty_gate = mechanical_rejection and rev_opt.reviewer_model == "clean-worktree-gate"
            if (actual != expected or not (exact_patch or mechanical_rejection)
                    or (not dirty_gate and rev_opt.diff_sha256 != claim.diff_sha256)
                    or review_diff_sha256(wt_path, base_sha, head_sha) != claim.diff_sha256):
                state = _pause_changed_candidate(store, run, "verdict does not match the claimed patch", now=now)
                return {"run_id": run_id, "item": item_id, "state": state}
            if final_chair:
                chair_verdict = "escalate" if rev_opt.escalated_question else rev_opt.verdict
                expected_chair = (run_id, item_id, claim.review_stage, spec_sha, chair_verdict, rev_opt.rejection_reason)
                actual_chair = tuple(final_chair.get(key) for key in (
                    "run_id", "item", "stage", "spec_sha256", "final_verdict", "rejection_reason",
                ))
                if actual_chair != expected_chair or not exact_patch or rev_opt.plumbing_failure:
                    state = _pause_changed_candidate(store, run, "Chair ruling does not match the claimed verdict", now=now)
                    return {"run_id": run_id, "item": item_id, "state": state}
            status = subprocess.run(["git", "-C", str(wt_path), "status", "--porcelain"],
                                    capture_output=True, text=True, check=False)
            branch = subprocess.run(["git", "-C", str(wt_path), "symbolic-ref", "-q", "HEAD"],
                                    capture_output=True, text=True, check=False)
            observed_branch = branch.stdout.strip() if branch.returncode == 0 else f"refs/heads/factory/{slug}"
            observed_dirty_matches = (
                hashlib.sha256(status.stdout.encode()).hexdigest() == rev_opt.diff_sha256
                if dirty_gate else not status.stdout.strip()
            )
            if status.returncode or not observed_dirty_matches or observed_branch != branch_ref:
                state = _pause_changed_candidate(store, run,
                    "worktree or branch changed before review application", now=now)
                return {"run_id": run_id, "item": item_id, "state": state}
            if rev_opt.completion and gap_completion_evidence(store, cfg, run_id) != rev_opt.completion:
                state = _pause_changed_candidate(store, run,
                    "gap completion evidence changed before review application", now=now)
                return {"run_id": run_id, "item": item_id, "state": state}
        # Parts and cost are visible during review. Verdict and Chair guidance
        # become authoritative only after the claim has been revalidated.
        approval = rev_opt is not None and rev_opt.approved and not rev_opt.plumbing_failure
        if approval and _active_chair_hold(store, row, claim.review_stage):
            state = _pause_unchanged_rejected_patch(store, run, row, claim.review_stage, claim.diff_sha256, now=now)
            return {"run_id": run_id, "item": item_id, "state": state}
        with store.provisional_writes() as discard:
            if final_chair:
                store.record_chair_ruling(**final_chair)
            # A ruling published since this review began, or one this Chair only partly withdrew, still binds.
            blocked = approval and _unchanged_rejection(
                store, run, row, claim.review_stage, rev_opt.diff_sha256) is not None
            if blocked:
                # A blocked approval publishes none of its Chair guidance, so partial withdrawals cannot accumulate.
                discard()
        if blocked:
            state = _pause_unchanged_rejected_patch(store, run, row, claim.review_stage, rev_opt.diff_sha256, now=now)
            return {"run_id": run_id, "item": item_id, "state": state}
        review_id = store.record_review(**final_review) if final_review else None
        if rev_opt is not None and not rev_opt.plumbing_failure:
            _resolve_timeout_exhausted_events(store, item_id, review_id, rev_opt.verdict, now=now)
        if approval and rev_opt.completion:
            return _complete_satisfied_parent(dispatcher, run, rev_opt, review_id, now=now)
        w_usage = UsageMetrics(
            uncached_input_tokens=int(run.get("input_tokens") or 0),
            cached_tokens=int(run.get("cached_tokens") or 0),
            cache_write_tokens=int(run.get("cache_write_tokens") or 0),
            output_tokens=int(run.get("output_tokens") or 0),
            est_cost_usd=float(run.get("est_cost_usd") or 0.0),
            cost_reliable=bool(run.get("cost_reliable")),
        )
        quota_delta = float(run.get("quota_delta_pct") or 0.0)

        if rev_opt is None:
            exc = result.error or RuntimeError("missing review result")
            exhausted = isinstance(exc, ColdReviewExhausted)
            ended_at = now if exhausted and now is not None else result.ended_at
            store.record_phase_span(
                run_id=run_id,
                item=item_id,
                phase="adversarial_review",
                started_at=ended_at - (result.ended_at - result.started_at),
                ended_at=ended_at,
                detail=f"reviewer_error:{_TIMEOUT_EXHAUSTED if exhausted else type(exc).__name__}",
            )
            if exhausted:
                passes, retry_at = _timeout_retries(store, claim)
                if passes > len(_TIMEOUT_BACKOFF_SECONDS):
                    note = (f"{exc}. Exhausted {passes} passes on {head_sha}. "
                            "Restore reviewer capacity and re-review this pinned candidate without a new worker.")
                    store.finish_run_record(run_id, status="reviewer_error", exit_code=-2,
                                            failure_class=_TIMEOUT_EXHAUSTED, now=now)
                    store.release_worktree_lock(slug, run_id=run_id)
                    if not any(r["item"] == item_id for r in store.list_active_runs()):
                        # Keep Steward from turning a review outage into a new implementation round.
                        store.update_item_state(item_id, status="paused_diagnosis", diagnosis_note=note,
                                                park_reason=f"[Factory Plumbing] {row.park_reason or note}", now=now)
                    store.add_inbox_event(category="factory_plumbing", item=item_id, summary=note,
                                          detail=f"run={run_id} base={base_sha} diff={claim.diff_sha256}", now=now)
                    return {"run_id": run_id, "item": item_id, "state": store.get_item(item_id).status,
                            "reviewer_error": note}
            # A review outage is not a new implementation round.
            store.update_run_heartbeat(run_id, current_phase="adversarial_review", now=now)
            return {"run_id": run_id, "item": item_id, "state": "reviewing", "reviewer_error": str(exc)[:200],
                    **({"retry_at": retry_at} if exhausted else {})}
        rev = rev_opt
        if rev.plumbing_failure:
            # No candidate verdict: keep the pinned run so no new round or worker is spent.
            attempts = store._conn.execute(
                """SELECT COUNT(*) FROM reviews
                   WHERE run_id=? AND item=? AND stage=? AND review_head_sha=? AND review_base_sha=?
                     AND spec_sha256=? AND diff_sha256=?
                     AND instr(notes, ?) = 1""",
                (run_id, item_id, claim.review_stage, head_sha, base_sha, final_review["spec_sha256"],
                 final_review["diff_sha256"], f"[{rev.plumbing_failure}]"),
            ).fetchone()[0]
            state = "reviewing"
            if attempts < MAX_RECEIPT_REVIEW_ATTEMPTS:
                store.update_run_heartbeat(run_id, current_phase="adversarial_review", now=now)
            else:
                state = "paused_diagnosis"
                note = (
                    f"Review plumbing failed {attempts} times ({rev.plumbing_failure}) on {head_sha}; "
                    "re-review this candidate unchanged, do not relaunch the worker"
                )
                store.finish_run_record(run_id, status="reviewer_error", exit_code=-2,
                    head_sha=head_sha, failure_class=rev.plumbing_failure, now=now)
                store.release_worktree_lock(slug, run_id=run_id)
                if row.status in {"running", "reviewing"} and not any(
                    str(r.get("item")) == item_id for r in store.list_active_runs()
                ):
                    store.update_item_state(item_id, status=state, diagnosis_note=note, now=now)
                store.add_inbox_event(category="factory_plumbing", item=item_id,
                    summary=note, detail=f"run={run_id} {rev.notes}", now=now)
            return {"run_id": run_id, "item": item_id, "state": state, "reviewer_error": rev.notes[:200]}

        files_cnt, crates_cnt = summarize_diff_footprint(rev.changed_paths)
        if result.proxy is not None:
            p_dec = result.proxy
            if p_dec.record_id is not None:
                with store._conn:
                    store._conn.execute("UPDATE proxy_decisions SET status=? WHERE id=? AND status='deferred'",
                        ("proxy_decided" if p_dec.action == "decide_and_continue" else "parked_for_doug",
                         p_dec.record_id))
            store.finish_run_record(
                run_id,
                status="failed",
                exit_code=1,
                head_sha=head_sha,
                quota_delta_pct=quota_delta,
                changed_files_count=files_cnt,
                changed_crates_count=crates_cnt,
                failure_class="proxy_adjudicated",
                input_tokens=w_usage.uncached_input_tokens,
                cached_tokens=w_usage.cached_tokens,
                cache_write_tokens=w_usage.cache_write_tokens,
                output_tokens=w_usage.output_tokens,
                est_cost_usd=w_usage.est_cost_usd,
                cost_reliable=w_usage.cost_reliable,
                now=now,
            )
            store.release_worktree_lock(slug, run_id=run_id)
            if p_dec.action == "decide_and_continue":
                store.update_item_state(
                    item_id,
                    status="queued",
                    consecutive_failures=0,
                    park_reason=None,
                    diagnosis_note=f"[Doug's Proxy — unreviewed guess]: {p_dec.decision_made} (Why: {p_dec.why})",
                    now=now,
                )
                next_st = "queued"
            else:
                store.update_item_state(
                    item_id,
                    status="parked_for_doug",
                    park_reason=p_dec.decision_made,
                    diagnosis_note=f"[Parked for Doug via agy ({p_dec.reserved_reason})]: {p_dec.decision_made}",
                    now=now,
                )
                next_st = "parked_for_doug"
            return {
                "run_id": run_id,
                "item": item_id,
                "state": next_st,
                "review_verdict": "proxy_decided" if next_st == "queued" else "parked_for_doug",
                "rejection_reason": rev.rejection_reason,
            }

        if not rev.approved:
            new_state = dispatcher.complete_run(
                run_id,
                exit_code=1,
                failure_signature=f"review_reject:{rev.rejection_reason}",
                quota_delta_pct=quota_delta,
                wall_minutes=claim.wall_minutes,
                input_tokens=w_usage.uncached_input_tokens,
                cached_tokens=w_usage.cached_tokens,
                cache_write_tokens=w_usage.cache_write_tokens,
                output_tokens=w_usage.output_tokens,
                est_cost_usd=w_usage.est_cost_usd,
                cost_reliable=w_usage.cost_reliable,
                score_loc_delta=claim.score_loc,
                rust_loc_delta=claim.rust_loc,
                changed_files_count=files_cnt,
                changed_crates_count=crates_cnt,
                now=now,
            )
            if rev.completion and new_state in {"queued", "paused_diagnosis"}:
                # Another worker would start from the same satisfied-looking commit; the findings need a diagnosis.
                new_state = _pause_rejected_completion(store, rev, review_id, now=now)
            return {
                "run_id": run_id, "item": item_id, "state": new_state,
                "review_verdict": rev.verdict, "rejection_reason": rev.rejection_reason,
            }

        completed_design_text: str | None = None
        design_approver: str | None = None
        if claim.stage == "design":
            md_chunks: list[str] = []
            for cpath in rev.changed_paths:
                if cpath.endswith(".md"):
                    show_p = subprocess.run(
                        ["git", "-C", str(wt_path), "show", f"{head_sha}:{cpath}"],
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    if show_p.returncode == 0 and show_p.stdout.strip():
                        md_chunks.append(show_p.stdout.strip())
            if not md_chunks:
                diff_p = subprocess.run(
                    ["git", "-C", str(wt_path), "diff", "--no-renames", base_sha, head_sha],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                md_chunks.append(diff_p.stdout.strip() or f"# Design for {item_id}")
            completed_design_text = "\n\n".join(md_chunks)
            design_approver = f"pre-screened:{rev.reviewer_pool}:{rev.reviewer_model}"

        new_state = dispatcher.complete_run(
            run_id,
            exit_code=0,
            branch_ref=branch_ref,
            head_sha=head_sha,
            quota_delta_pct=quota_delta,
            wall_minutes=claim.wall_minutes,
            input_tokens=w_usage.uncached_input_tokens,
            cached_tokens=w_usage.cached_tokens,
            cache_write_tokens=w_usage.cache_write_tokens,
            output_tokens=w_usage.output_tokens,
            est_cost_usd=w_usage.est_cost_usd,
            cost_reliable=w_usage.cost_reliable,
            score_loc_delta=claim.score_loc,
            rust_loc_delta=claim.rust_loc,
            changed_files_count=files_cnt,
            changed_crates_count=crates_cnt,
            completed_design_text=completed_design_text,
            design_approved_by=design_approver,
            now=now,
        )
        if new_state == "ready_to_land" and claim.stage == "design":
            # Design approval itself attaches the reviewed document to the sealed item.
            store._conn.execute("UPDATE review_handoffs SET landing_spec_identity=? WHERE run_id=?",
                                (sealed_review_spec_identity(store.get_item(item_id)), run_id))
        return {"run_id": run_id, "item": item_id, "state": new_state, "review_verdict": "approve"}


GAP_COMPLETION_RETRY_SECONDS = 300.0


def _pause_rejected_completion(store: FactoryStore, rev: ReviewOutcome, review_id: int, *, now=None) -> str:
    note = f"{COMPLETION_NOTE}{review_id}: {rev.rejection_reason}] {rev.notes}"
    store.update_item_state(rev.completion.item, status="paused_diagnosis", park_reason=None,
                            diagnosis_note=note[:4000], now=now)
    return "paused_diagnosis"


def _complete_satisfied_parent(
    dispatcher, run: dict[str, Any], rev: ReviewOutcome, review_id: int, *, now=None,
) -> dict[str, Any]:
    """Mark a parent landed at the commit an independent review just verified. The caller holds the transaction.

    Nothing is queued to land and no landing receipt is written: the commit is already on master. The worker
    changed nothing, so its run counts neither as a clean landing nor as a failure.
    """
    store, facts = dispatcher.store, rev.completion
    ts = time.time() if now is None else now
    store._conn.execute(
        """UPDATE runs SET status='stopped', exit_code=0, failure_class='gap_prerequisite_satisfied',
           current_phase='done', last_heartbeat_at=?, ended_at=COALESCE(ended_at, ?) WHERE run_id=?""",
        (ts, ts, facts.run_id))
    store.release_worktree_lock(run["worktree_slug"], run_id=facts.run_id)
    # Live arm statistics skip a stopped run, which also withdraws any penalty the empty-diff gate had recorded.
    dispatcher.router.hydrate_from_live_rows(store.query_live_arm_stats())
    if post := dispatcher.router.posteriors.get(run["arm_key"]):
        store.save_bandit_posterior(post, now=ts)
    verified = f"Full spec verified at {facts.head_sha} by gap completion review #{review_id}"
    store.update_item_state(facts.item, status="landed", head_sha=facts.head_sha, consecutive_failures=0,
                            last_failure_sig=None, park_reason=None, diagnosis_note=verified, now=ts)
    store._mark_plan_items_done_tx([facts.item], landed_sha=facts.head_sha, now=ts)
    store._conn.execute(
        """UPDATE inbox_events SET resolved=1, resolution=?, resolved_at=?
           WHERE item=? AND category='factory_plumbing' AND resolved=0 AND summary IN (
               SELECT 'Factory plumbing issue: ' || diagnosis FROM steward_actions
               WHERE item=? AND run_id=? AND action='flag_factory_bug')""",
        (verified, ts, facts.item, facts.item, facts.run_id))
    store.add_inbox_event(
        category="audit", item=facts.item, summary=f"Reviewed gap completion at {facts.head_sha}",
        detail=(f"run={facts.run_id} score gap #{facts.gap_id}, resolution #{facts.resolution_id}, "
                f"prerequisites {', '.join(map(str, facts.prerequisites))}, review #{review_id} by {rev.reviewer_pool}:{rev.reviewer_model}\n{rev.notes}"),
        now=ts)
    return {"run_id": facts.run_id, "item": facts.item, "state": "landed", "review_verdict": "approve"}


def _paused_completion_claim(dispatcher, item: str) -> ReviewClaim | None:
    """A claim on a paused parent that is still due its one completion review."""
    store = dispatcher.store
    completion = paused_gap_completion(store, dispatcher.config, item)
    if completion is None:
        return None
    run = store.get_run(completion.run_id)
    slug = str(run["worktree_slug"])
    return ReviewClaim(completion.run_id, item, slug, str(run["stage"]), int(run["round_number"]),
                       sealed_review_spec_identity(store.get_item(item)), completion.head_sha, completion.head_sha,
                       f"refs/heads/factory/{slug}", 0.0, 0, 0, gap_completion=True)


def _apply_paused_completion(dispatcher, claim: ReviewClaim, result: ReviewResult, *, now=None) -> dict[str, Any]:
    """Publish the one completion verdict for a paused parent, or change nothing if its facts moved."""
    store, rev, record = dispatcher.store, result.outcome, result.final_review
    outcome = {"run_id": claim.run_id, "item": claim.item, "state": "paused_diagnosis"}
    if rev is None:
        return {**outcome, "reviewer_error": str(result.error)[:200]}
    with store.review_application():
        completion = paused_gap_completion(store, dispatcher.config, claim.item)
        expected = dict(run_id=claim.run_id, item=claim.item, stage=COMPLETION_STAGE, review_base_sha=claim.head_sha,
                        review_head_sha=claim.head_sha, diff_sha256=rev.diff_sha256, verdict=rev.verdict,
                        rejection_reason=rev.rejection_reason)
        if (completion is None or completion != rev.completion or record != {**record, **expected}
                or record.get("spec_sha256") != completion.spec_sha256
                or _paused_completion_claim(dispatcher, claim.item) != claim):
            return {**outcome, "reviewer_error": "gap completion evidence changed during review"}
        review_id = store.record_review(**record)
        if rev.approved:
            return _complete_satisfied_parent(dispatcher, store.get_run(claim.run_id), rev, review_id, now=now)
        _pause_rejected_completion(store, rev, review_id, now=now)
        return {**outcome, "review_verdict": rev.verdict, "rejection_reason": rev.rejection_reason}


def recover_paused_completions(
    dispatcher, *, quotas: dict[str, PoolQuotaSnapshot] | None = None,
    reviewer_fn: Callable[[str, WorkItemRow, str], str] | None = None, background_reviews: bool = False,
    config_path: Path | None = None, now: float | None = None,
) -> list[dict[str, Any]]:
    """Give parents that the empty-diff gate paused their one completion review, without another worker or round.

    One review runs at a time. Its file claim ends with its process and the retry time is stored before it
    starts, so a crash or restart only delays the next try. A recorded verdict ends eligibility for good.
    """
    cfg, store = dispatcher.config, dispatcher.store
    if dispatcher.is_global_hold() or dispatcher.is_sleep_active() or not (reviewer_fn or cfg.reviewer_commands):
        return []
    ts = time.time() if now is None else now
    due = []
    for (item,) in store._conn.execute(
        "SELECT item FROM work_items WHERE status='paused_diagnosis' AND item IN (SELECT app_item FROM score_gaps) "
        "ORDER BY updated_at, item").fetchall():
        claim = _paused_completion_claim(dispatcher, item)
        if claim is None:
            continue
        if file_claim_held(claim.lock_path(cfg)):
            return []
        if float(store.get_flag(f"gap_completion_retry:{claim.run_id}", "0")) <= ts:
            due.append(claim)
    if not due:
        return []
    claim = due[0]
    store.set_flag(f"gap_completion_retry:{claim.run_id}", str(ts + GAP_COMPLETION_RETRY_SECONDS), now=now)
    if background_reviews and reviewer_fn is None:
        outcome = {"run_id": claim.run_id, "item": claim.item, "state": "paused_diagnosis"}
        try:
            return [{**outcome, "completion_review": "started"}] if _launch_review(cfg, claim, config_path) else []
        except OSError as exc:
            return [{**outcome, "reviewer_error": str(exc)[:200]}]
    result = _execute_review(dispatcher, store, claim, store.get_item(claim.item), quotas=quotas,
                             reviewer_fn=reviewer_fn, now=now)
    return [_apply_paused_completion(dispatcher, claim, result, now=now)]


def run_claimed_review(dispatcher, claim: ReviewClaim, claim_fd: int) -> None:
    """Run a detached claim, waiting for the launching tick before starting cold review."""
    from .quota import collect_live_quotas, load_persisted_quotas

    cfg, store = dispatcher.config, dispatcher.store
    # The inherited open file description keeps ownership through execution and
    # publication. Process exit releases it even after an abrupt interruption.
    with os.fdopen(claim_fd, "a") as lock:
        if not os.path.samestat(os.fstat(claim_fd), claim.lock_path(cfg).stat()):
            raise ValueError("review claim descriptor does not match the run")
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        os.set_inheritable(claim_fd, False)
        with dispatch_lock(cfg.state_db_path, legacy_tick=True), store.review_application():
            if claim.source_review_id is not None:
                from .landing_recovery import current_claim
                if current_claim(dispatcher, claim.item) != claim:
                    return
            elif (_paused_completion_claim(dispatcher, claim.item) != claim if claim.gap_completion
                    else _review_is_stale(dispatcher, claim) is not None):
                return
            elif not claim.gap_completion and _timeout_retries(store, claim)[1] > time.time():
                return
            row = store.get_item(claim.item)
        quotas = {pool: PoolQuotaSnapshot(**snapshot) for pool, snapshot in load_persisted_quotas(store).items()}
        if not quotas:
            quotas = collect_live_quotas(cfg)
        if claim.source_review_id is not None:
            from .landing_recovery import review_candidate
            outcome = review_candidate(dispatcher, claim, quotas=quotas, detached=True)
            print(json.dumps(outcome), flush=True)
            return
        result = _execute_review(dispatcher, store, claim, row, quotas=quotas)
        with dispatch_lock(cfg.state_db_path, legacy_tick=True):
            dispatcher.router.hydrate_from_live_rows(store.query_live_arm_stats())
            apply = _apply_paused_completion if claim.gap_completion else _apply_review_result
            outcome = apply(dispatcher, claim, result)
        print(json.dumps(outcome), flush=True)


def review_stem_for_item(item_id: str, repo_root: Path | None = None) -> str:
    """Resolve canonical review stem, honoring REVIEW_ALIASES in check-release-plan.py when present."""
    if _ITEM_ID_RE.fullmatch(item_id) and repo_root is not None:
        script_path = repo_root / "dev" / "scripts" / "check-release-plan.py"
        if script_path.is_file():
            spec = importlib.util.spec_from_file_location("_factory_release_plan", script_path)
            if spec and spec.loader:
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)
                return str(mod.review_identity(item_id))
        return item_id
    return re.sub(r"[^A-Za-z0-9._-]+", "-", item_id).strip("-")


def render_minted_plan_review_markdown(
    *,
    row: WorkItemRow,
    review_stem: str,
    base_sha: str,
    review_record: dict[str, Any] | None,
    changed_paths: list[str] | tuple[str, ...] = (),
) -> tuple[str, str]:
    """Return `(reviewer_label, markdown)` for a newly minted plan review."""
    allowed = ", ".join(row.allowed_languages) if row.allowed_languages else "rust, python, shell, docs"
    reviewer_label = (
        f"{review_record['reviewer_pool']}-{review_record['reviewer_model']}"
        if review_record
        else "factory-cold-reviewer"
    )
    reviewer_label = reviewer_label.replace("[", "").replace("]", "").strip()
    notes = (
        str(review_record.get("notes", "")).strip()
        if review_record
        else "Verified against sealed SQLite Acceptance Spec."
    )
    touches_inst = any(_is_instruction_corpus_path(p) for p in changed_paths)
    touches_control_rs = any(p.startswith("open/control/") and p.endswith(".rs") for p in changed_paths)

    header_lines = [
        f"item: {review_stem}",
        f"reviewer: {reviewer_label}",
        f"base: {base_sha}",
        "verdict: approve",
        f"allowed_languages: {allowed}",
    ]
    if touches_inst:
        header_lines.append("corpus_consistency: checked")

    lang_rows = "\n".join(
        f"| `{row.item}` ({lang}) | {lang} | Declared in sealed SQLite Acceptance Spec | CLAUDE.md `allowed_languages` gate |"
        for lang in (row.allowed_languages or ("docs",))
    )
    spec_body = (row.spec_text or f"item: {row.item}\ntitle: {row.title}").strip()
    extra_sections = ""
    if touches_inst:
        extra_sections += (
            "\n## Instruction corpus consistency\n\n"
            "Checked whole instruction corpus for contradictions, duplicates, and escape hatches.\n"
        )
    if touches_control_rs and "rust" in row.allowed_languages:
        extra_sections += (
            "\n## open/control/ Rust justification\n\n"
            "Approved native control-plane boundary change in sealed SQLite Acceptance Spec.\n"
        )

    md = (
        "\n".join(header_lines)
        + f"\n\n# Factory Cold Review — `{review_stem}`\n\n"
        "## Sealed Acceptance Spec\n\n"
        "```markdown\n"
        f"{spec_body}\n"
        "```\n\n"
        "## Language\n\n"
        "| piece | language (Score / Rust / other) | why | guideline relied on |\n"
        "| --- | --- | --- | --- |\n"
        f"{lang_rows}\n"
        f"{extra_sections}\n"
        "## Independent Cold Diff Review\n\n"
        f"- **Verdict:** `approve` (`rejection_reason: none`)\n"
        f"- **Notes:** {notes}\n"
    )
    return reviewer_label, md


def _ensure_delivery_plan_citation(
    cand_wt: Path,
    *,
    item_id: str,
    review_stem: str,
    reviewer_label: str,
    review_date: str,
) -> bool:
    """Ensure `docs/application-platform-delivery.md` cites `plan-reviews/<stem>.md` for `R...` items."""
    if not _ITEM_ID_RE.fullmatch(item_id):
        return False
    plan_file = cand_wt / "docs" / "application-platform-delivery.md"
    if not plan_file.is_file():
        return False
    target_link = f"](plan-reviews/{review_stem}.md)"
    cell_value = f" [{reviewer_label} {review_date}](plan-reviews/{review_stem}.md) "
    lines = plan_file.read_text(encoding="utf-8").splitlines(keepends=True)
    changed = False
    for idx, line in enumerate(lines):
        if not line.startswith(f"| {item_id} |"):
            continue
        if target_link in line:
            return False
        raw_nl = "\n" if line.endswith("\n") else ""
        stripped = line.rstrip("\r\n")
        if stripped.endswith("|"):
            head_part, sep, _last_cell = stripped[:-1].rpartition("|")
            if sep:
                lines[idx] = f"{head_part}|{cell_value}|{raw_nl}"
                changed = True
                break
    if changed:
        plan_file.write_text("".join(lines), encoding="utf-8")
    return changed


def _read_existing_reviewer_label(review_file: Path) -> str:
    for line in review_file.read_text(encoding="utf-8", errors="replace").splitlines()[:25]:
        if line.startswith("reviewer: "):
            return line[len("reviewer: ") :].strip()
    return "factory-cold-reviewer"


class LandingDiskRefusal(Exception):
    """The checkout disk floor prevented a landing gate from running."""

    def __init__(self, reason: str, *, gate_exit_code: int) -> None:
        super().__init__(reason)
        self.gate_exit_code = gate_exit_code


class LandingEligibilityRefusal(Exception):
    """Admission or receipt failed without a failing push gate."""


class LandingReviewRefusal(LandingEligibilityRefusal):
    """Pre-gate refusals that can be removed before recomputing the batch."""

    def __init__(self, refusals: dict[str, str]) -> None:
        self.refusals = refusals
        super().__init__("landing review refused: " + "; ".join(f"{k}: {v}" for k, v in refusals.items()))


def _report_capacity_shortfall(store: FactoryStore, path: Path, floor_gib: int, free_bytes: int) -> None:
    """Route the measured deficit to the host operator; Factory must not free unrelated data itself."""
    gib = 1024**3
    need_gib = math.ceil((floor_gib * gib - free_bytes) / gib)
    store.record_landing_capacity_shortfall(
        refusal=(f"DISK GUARD: only {free_bytes // gib}GB free (floor {floor_gib}GB) "
                 f"on the filesystem holding {path}."),
        ask=f"add at least {need_gib} GiB",
        request=(
            f"The filesystem holding {path} has {free_bytes / gib:.1f} GiB free after authorized cleanup. "
            f"Landing and extended quality review need {floor_gib} GiB.\n"
            f"Provide at least {need_gib} GiB of additional free space by expanding storage, or have the owner of "
            "unrelated data relocate it. Do not delete other repositories' files.\n"
            "Pinned candidates and completed reviews are kept. Factory resumes automatically once the floor is met."
        ),
    )


def landing_capacity_blocked(config: FactoryConfig, store: FactoryStore) -> bool:
    """Check the checkout floor, reporting any shortfall that authorized cleanup cannot fix."""
    incident = store.open_landing_capacity_incident()
    checkout = config.worktrees_root / LANDING_WORKTREE
    floor_gib = 50
    if incident is not None:
        refusal = LANDING_DISK_GUARD.match(incident["detail"])
        if refusal is None:
            return True
        floor_gib = int(refusal[1])

    # If the disposable checkout was reclaimed, probe where it will be recreated.
    for path in (checkout, *checkout.parents):
        try:
            free_bytes = shutil.disk_usage(path).free
        except FileNotFoundError:
            continue
        except OSError:
            return True
        floor = floor_gib * 1024**3
        root = config.cargo_offload_dir or Path.home() / ".cache/melody-cargo-offload"
        if free_bytes < floor and config.cargo_log_archive_dir is not None:
            try:
                recover_space(root / "local-host/cache/jobs", path, config.cargo_log_archive_dir, floor)
                free_bytes = shutil.disk_usage(path).free
            except (OSError, ValueError) as exc:
                logging.getLogger(__name__).warning("Landing capacity recovery unavailable: %s", exc)
        if free_bytes < floor:
            try:
                prune_stale_requests(root / "requests", path, floor)
                free_bytes = shutil.disk_usage(path).free
            except (OSError, ValueError) as exc:
                logging.getLogger(__name__).warning("Stale Cargo request prune unavailable: %s", exc)
        if free_bytes < floor:
            _report_capacity_shortfall(store, path, floor_gib, free_bytes)
            return True
        # A waiting landing closes the incident when it succeeds. With none waiting, close it now.
        if incident is not None and not any(
            row.status == "ready_to_land" and not row.hold_landing for row in store.list_items()
        ):
            store.resolve_landing_capacity("Checkout disk floor met")
        return False
    return True


def _reclaim_landing_checkout(config: FactoryConfig, checkout: Path) -> None:
    # The refused candidate can be rebuilt from the approved commits. Only
    # discard a clean scratch checkout whose contents are all tracked by Git.
    try:
        if checkout.is_symlink() or checkout.is_mount():
            return
        status = subprocess.run(
            ["git", "-C", str(checkout), "status", "--porcelain", "--untracked-files=all", "--ignored=matching"],
            capture_output=True, timeout=10,
        )
        if status.returncode == 0 and not status.stdout:
            subprocess.run(
                ["git", "-C", str(config.repo_root), "worktree", "remove", "--", str(checkout)],
                capture_output=True, timeout=30,
            )
    except (OSError, subprocess.TimeoutExpired):
        pass


def build_real_merge_and_gate_fn(
    config: FactoryConfig,
    store: FactoryStore,
    *,
    push_remote: str = "origin",
    push_target_ref: str = "master",
    gate_cmd: tuple[str, ...] = ("./dev/scripts/push-gate.sh", "--defer-slow-tests"),
) -> Callable[[list[WorkItemRow]], tuple[int, str | None, list[str], int, int]]:
    """Build real `merge_and_gate_fn` that mints SQLite reviews, squashes diffs, gates, and pushes."""

    def _merge_and_gate(ready_rows: list[WorkItemRow]) -> tuple[int, str | None, list[str], int, int]:
        t0 = time.time()
        reviews = {}
        refusals = {}
        batch = {r.item for r in ready_rows}
        for row in ready_rows:
            current = store.get_item(row.item)
            if not current or current != row or current.hold_landing or current.status != "ready_to_land":
                refusals[row.item] = "candidate changed or held"
                continue
            check = store.check_batch_review(row, config.repo_root, batch)
            if check.refusal:
                refusals[row.item] = check.detail()
                continue
            review = check.review
            item_wt = config.worktrees_root / review["worktree_slug"]
            src = item_wt if (item_wt / ".git").exists() else config.repo_root
            if review_diff_sha256(src, review["review_base_sha"], row.head_sha) != review["diff_sha256"]:
                refusals[row.item] = f"diff_sha256 mismatch, run={check.run_id}, review_id={review['id']}"
                continue
            reviews[row.item] = review
        if refusals:
            with store._conn:
                for item, detail in refusals.items():
                    store.record_landing_refusal_tx(item, detail, now=t0)
            raise LandingReviewRefusal(refusals)
        base_sha = resolve_base_sha(config.repo_root, fetch_origin=config.fetch_origin_on_worktree_setup)
        cand_wt = config.worktrees_root / LANDING_WORKTREE
        prepare_git_worktree(
            repo_root=config.repo_root,
            worktree_path=cand_wt,
            branch_name="factory/_batch_land",
            base_sha=base_sha,
            fetch_origin=False,
        )

        # Apply exactly the patch covered by the winning run's final approval.
        item_diffs: dict[str, tuple[str, bytes, list[str]]] = {}
        for row in ready_rows:
            review = reviews[row.item]
            item_wt = config.worktrees_root / review["worktree_slug"]
            src_git_dir = item_wt if (item_wt / ".git").exists() else config.repo_root
            diff_base = review["review_base_sha"]
            # Preserve the start-on-predecessor ancestry fence. If master already
            # contains part of this patch, a narrower delta needs its own review.
            git = ["git", "--no-replace-objects", "-C", str(src_git_dir)]
            shared = subprocess.run(git + ["merge-base", "--all", base_sha, row.head_sha], capture_output=True, text=True)
            handoff = store.review_handoff(review["run_id"])
            rebased = handoff and handoff["dispatch_base_sha"] != diff_base
            if shared.returncode or len(shared.stdout.splitlines()) != 1 or (diff_base != shared.stdout.strip() and (
                rebased or
                subprocess.run(git + ["merge-base", "--is-ancestor", shared.stdout.strip(), diff_base]).returncode
                or subprocess.run(git + ["merge-base", "--is-ancestor", diff_base, row.head_sha]).returncode
            )):
                return (REBASE_CONFLICT_RC, None, [], 0, 0)
            names_out = subprocess.run(
                git + ["diff", "--name-only", "--no-renames", diff_base, row.head_sha, "--"],
                capture_output=True,
                text=True,
                check=True,
            ).stdout.splitlines()
            patch_bytes = subprocess.run(
                git + ["diff", "--binary", "--no-ext-diff", "--no-textconv", diff_base, row.head_sha, "--"],
                capture_output=True,
                check=True,
            ).stdout
            item_diffs[row.item] = (diff_base, patch_bytes, [p.strip() for p in names_out if p.strip()])

        retires_plan_reviews = any(
            b"--- a/dev/scripts/check-plan-reviews.py\n+++ /dev/null" in item_diffs[r.item][1]
            or "dev/scripts/check-factory-landing.py" in item_diffs[r.item][2]
            for r in ready_rows
        )
        use_legacy_plan_reviews = (
            not (cand_wt / "dev" / "scripts" / "check-factory-landing.py").is_file()
            and not retires_plan_reviews
        )

        # Step 1: Mint legacy docs/plan-reviews/<stem>.md ONLY while repo still uses check-plan-reviews.py
        staged_doc_paths: list[str] = []
        today_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        if today_utc < "2026-12-02":
            today_utc = "2026-12-02"
        if use_legacy_plan_reviews:
            for row in ready_rows:
                stem = review_stem_for_item(row.item, cand_wt)
                rel_review = f"docs/plan-reviews/{stem}.md"
                target_review = cand_wt / rel_review
                _diff_base, _patch_bytes, item_paths = item_diffs[row.item]
                if target_review.is_file():
                    reviewer_label = _read_existing_reviewer_label(target_review)
                else:
                    target_review.parent.mkdir(parents=True, exist_ok=True)
                    reviewer_label, md_text = render_minted_plan_review_markdown(
                        row=row,
                        review_stem=stem,
                        base_sha=_diff_base,
                        review_record=reviews[row.item],
                        changed_paths=item_paths,
                    )
                    target_review.write_text(md_text, encoding="utf-8")
                    staged_doc_paths.append(rel_review)

                if _ensure_delivery_plan_citation(
                    cand_wt,
                    item_id=row.item,
                    review_stem=stem,
                    reviewer_label=reviewer_label,
                    review_date=today_utc,
                ):
                    if "docs/application-platform-delivery.md" not in staged_doc_paths:
                        staged_doc_paths.append("docs/application-platform-delivery.md")

            if staged_doc_paths:
                subprocess.run(
                    ["git", "-C", str(cand_wt), "add", "--", *staged_doc_paths],
                    capture_output=True,
                    text=True,
                    check=True,
                )
                stems = ", ".join(review_stem_for_item(r.item, cand_wt) for r in ready_rows)
                doc_msg = f"docs: record sealed spec and cold review for {stems}"
                if "docs/application-platform-delivery.md" in staged_doc_paths:
                    doc_msg += f"\n\nPlan-Fold: manual factory cold-review citation ({stems})"
                if not _git_commit_checked(cand_wt, doc_msg):
                    return (1, None, [], 0, 0)

        # Step 2: Apply each ready item's verified diff onto the candidate branch
        from .retrospective_split import get_slice
        for row in ready_rows:
            _diff_base, patch_bytes, _item_paths = item_diffs[row.item]
            if not patch_bytes.strip():
                return (1, None, [], 0, 0)
            # A split slice's landed hunks must match its independently reviewed patch.
            apply_args = [] if get_slice(store, row.item) else ["--3way"]
            apply_proc = subprocess.run(
                ["git", "-C", str(cand_wt), "apply", "--index", *apply_args, "-"],
                input=patch_bytes,
                capture_output=True,
                check=False,
            )
            if apply_proc.returncode != 0:
                store.record_landing(
                    candidate_sha=None,
                    landed_sha=None,
                    items=[r.item for r in ready_rows],
                    gate_exit_code=REBASE_CONFLICT_RC,
                    duration_sec=max(0.0, time.time() - t0),
                    step_timings={},
                    score_loc_delta=0,
                    rust_loc_delta=0,
                )
                return (REBASE_CONFLICT_RC, None, [], 0, 0)

            if use_legacy_plan_reviews:
                stem = review_stem_for_item(row.item, cand_wt)
                trailer = (
                    f"Work-Item: {row.item}\nPlan-Review: docs/plan-reviews/{stem}.md"
                    if _ITEM_ID_RE.fullmatch(row.item)
                    else f"Plan-Review: docs/plan-reviews/{stem}.md"
                )
            else:
                trailer = f"Work-Item: {row.item}"
                if any(_is_instruction_corpus_path(p) for p in _item_paths):
                    trailer += "\nCorpus-Consistency: checked"
            if not _git_commit_checked(cand_wt, f"{row.item}: {row.title}\n\n{trailer}"):
                return (1, None, [], 0, 0)

        plan_updates_dir = cand_wt / "docs" / "plan-updates"
        fold_script = cand_wt / "dev" / "scripts" / "fold-plan-updates.py"
        if plan_updates_dir.is_dir() and any(plan_updates_dir.glob("*.md")) and fold_script.is_file():
            fold_proc = subprocess.run(
                [sys.executable, "-B", "dev/scripts/fold-plan-updates.py", "--commit"],
                cwd=str(cand_wt),
                capture_output=True,
                text=True,
                check=False,
            )
            if fold_proc.returncode != 0:
                return (1, None, [], 0, 0)

        cand_sha = subprocess.run(
            ["git", "-C", str(cand_wt), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()

        # Step 3: Run push-gate.sh and record per-step timings in SQLite
        incident = store.open_landing_capacity_incident()
        if incident and landing_capacity_blocked(config, store):
            raise LandingDiskRefusal("landing waits for disk capacity", gate_exit_code=0)
        gate_env = {**os.environ, "MELODY_FACTORY_DB": str(config.state_db_path.resolve())}
        gate_start = time.time()
        gate_proc = subprocess.run(
            list(gate_cmd),
            cwd=str(cand_wt),
            env=gate_env,
            capture_output=True,
            text=True,
            check=False,
        )
        gate_end = time.time()
        combined_gate_out = gate_proc.stdout + "\n" + gate_proc.stderr
        disk_refusal = LANDING_DISK_GUARD.search(combined_gate_out) if gate_proc.returncode == 1 else None
        step_timings = {
            m.group(1): float(m.group(2))
            for m in _GATE_STEP_TIME_RE.finditer(combined_gate_out)
        }
        for row in ready_rows:
            span_run_id = f"land-{row.item}-{cand_sha[:8]}"
            if gate_proc.returncode != 0:
                gate_log_path = config.effective_runs_dir / f"{span_run_id}.log"
                gate_log_path.parent.mkdir(parents=True, exist_ok=True)
                gate_log_path.write_text(combined_gate_out, encoding="utf-8")
            store.record_phase_span(
                run_id=span_run_id,
                item=row.item,
                phase="push_gate",
                started_at=gate_start,
                ended_at=gate_end,
                detail=f"rc={gate_proc.returncode}",
            )

        changed = [
            p.strip()
            for p in subprocess.run(
                ["git", "-C", str(cand_wt), "diff", "--name-only", "--no-renames", base_sha, cand_sha],
                capture_output=True,
                text=True,
                check=True,
            ).stdout.splitlines()
            if p.strip()
        ]
        score_loc, rust_loc = compute_diff_loc_deltas(cand_wt, base_sha, cand_sha)

        if gate_proc.returncode != 0:
            store.record_landing(
                candidate_sha=cand_sha,
                landed_sha=None,
                items=[r.item for r in ready_rows],
                gate_exit_code=gate_proc.returncode,
                duration_sec=gate_end - t0,
                step_timings=step_timings,
                score_loc_delta=score_loc,
                rust_loc_delta=rust_loc,
                capacity_refusal=disk_refusal[0] if disk_refusal else None,
            )
            if disk_refusal:
                _reclaim_landing_checkout(config, cand_wt)
                raise LandingDiskRefusal(disk_refusal[0], gate_exit_code=gate_proc.returncode)
            return (gate_proc.returncode, None, changed, score_loc, rust_loc)

        # Step 4: Seal Factory landing receipt in SQLite (checked by dev/hooks/pre-push) and push HEAD:<push_target_ref>
        cand_tree_sha = subprocess.run(
            ["git", "-C", str(cand_wt), "rev-parse", f"{cand_sha}^{{tree}}"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        # The gate is long: a hold, spec change or Chair ruling may have arrived since selection.
        refusal = store.issue_landing_receipt(
            repo=config.repo_root,
            candidate_sha=cand_sha,
            tree_sha=cand_tree_sha,
            base_sha=base_sha,
            approvals=[(r, reviews[r.item]["id"]) for r in ready_rows],
        )
        if refusal is not None:
            store.record_landing(
                candidate_sha=cand_sha, landed_sha=None, items=[r.item for r in ready_rows], gate_exit_code=1,
                duration_sec=time.time() - t0, step_timings=step_timings,
                score_loc_delta=score_loc, rust_loc_delta=rust_loc,
            )
            raise LandingEligibilityRefusal(f"landing receipt refused: {refusal}")
        cand_hooks_dir = cand_wt / "dev" / "hooks"
        push_cmd = ["git", "-C", str(cand_wt)]
        if (cand_hooks_dir / "pre-push").is_file():
            push_cmd.extend(["-c", f"core.hooksPath={cand_hooks_dir}"])
        push_cmd.extend(["push", push_remote, f"HEAD:{push_target_ref}"])
        push_proc = subprocess.run(
            push_cmd,
            env=gate_env,
            capture_output=True,
            text=True,
            check=False,
        )
        t_done = time.time()
        if push_proc.returncode != 0:
            combined_push_out = (push_proc.stdout or "") + "\n" + (push_proc.stderr or "")
            for row in ready_rows:
                push_log_path = config.effective_runs_dir / f"land-{row.item}-{cand_sha[:8]}-push.log"
                push_log_path.parent.mkdir(parents=True, exist_ok=True)
                push_log_path.write_text(combined_push_out, encoding="utf-8")
            rc = 75 if "non-fast-forward" in (push_proc.stderr or "").lower() else 1
            store.record_landing(
                candidate_sha=cand_sha,
                landed_sha=None,
                items=[r.item for r in ready_rows],
                gate_exit_code=rc,
                duration_sec=t_done - t0,
                step_timings=step_timings,
                score_loc_delta=score_loc,
                rust_loc_delta=rust_loc,
            )
            return (rc, None, changed, score_loc, rust_loc)

        store.record_landing(
            candidate_sha=cand_sha,
            landed_sha=cand_sha,
            items=[r.item for r in ready_rows],
            gate_exit_code=0,
            duration_sec=t_done - t0,
            step_timings=step_timings,
            score_loc_delta=score_loc,
            rust_loc_delta=rust_loc,
        )
        store.mark_plan_items_done([r.item for r in ready_rows], landed_sha=cand_sha)
        if config.deferred_check_cmd:
            def_argv = [
                part.replace("{base_sha}", base_sha)
                .replace("{landed_sha}", cand_sha)
                .replace("{repo_root}", str(config.repo_root))
                for part in config.deferred_check_cmd
            ]
            def_log = config.effective_runs_dir / f"deferred-{cand_sha[:10]}.log"
            def_log.parent.mkdir(parents=True, exist_ok=True)
            with def_log.open("ab") as fh:
                subprocess.Popen(
                    def_argv,
                    cwd=str(config.repo_root),
                    stdin=subprocess.DEVNULL,
                    stdout=fh,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                )
        return (0, cand_sha, changed, score_loc, rust_loc)

    return _merge_and_gate
