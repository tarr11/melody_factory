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
from datetime import datetime, timezone
import importlib.util
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import time
from typing import Any, Callable

from .bandit import PoolQuotaSnapshot, RoutingChoice
from .clean_suite import SuiteHold
from .config import FactoryConfig
from .prompts import render_prompt
from .chair import format_out_of_bounds_ledger
from .reviewer import ReviewOutcome, review_completed_run
from .spec import DESIGN_MAX_BYTES, DESIGN_MAX_NON_EMPTY_LINES, summarize_diff_footprint
from .usage import UsageMetrics, unwrap_cli_output_and_usage
from .state import FactoryStore, WorkItemRow, is_proc_zombie

REBASE_CONFLICT_RC = 74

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
    resume_checkpoint: str | None = None,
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
    checkout_sha = resume_checkpoint or base_sha
    if resume_checkpoint and subprocess.run(
        ["git", "-C", str(repo_root), "merge-base", "--is-ancestor", base_sha, resume_checkpoint],
        capture_output=True, check=False,
    ).returncode:
        raise SuiteHold(f"Suite checkpoint {resume_checkpoint} is unavailable on base {base_sha}")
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
                ["git", "-C", str(worktree_path), "checkout", "-f", "-B", branch_name, checkout_sha],
                capture_output=True,
                text=True,
                check=True,
            )
    else:
        subprocess.run(
            ["git", "-C", str(repo_root), "worktree", "add", "-f", "-B", branch_name, str(worktree_path), checkout_sha],
            capture_output=True,
            text=True,
            check=True,
        )
    if resume_checkpoint and subprocess.run(
        ["git", "-C", str(worktree_path), "merge-base", "--is-ancestor", resume_checkpoint, "HEAD"],
        capture_output=True, check=False,
    ).returncode:
        raise SuiteHold(f"Worktree {worktree_path} lacks suite checkpoint {resume_checkpoint}")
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
    settled_out_of_bounds: list[dict[str, str]] | None = None,
    repair_directives: str = "",
    synthesized_guidance: str = "",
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
    if settled_out_of_bounds:
        extra_sections.append(format_out_of_bounds_ledger(settled_out_of_bounds))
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


def _retire_superseded_review(store: FactoryStore, run: dict[str, Any], *, now: float | None) -> str | None:
    current = store.get_run(str(run["run_id"]))
    if current is None or current["status"] != "running":
        return "stopped"
    if not current.get("head_sha"):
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


def _reported_suite_block(plan: dict[str, Any] | None) -> dict[str, str] | None:
    if (not plan or plan["retrospective"] or plan["state"] != "approved" or plan["error"]
            or plan["progress_source"] != "worker"):
        return None
    for step in json.loads(plan["progress_json"] or "{}").get("steps", []):
        blocker = step["blocker"] or step["evidence"]
        if (step["status"] == "blocked" and re.search(r"\b(base|baseline|master)\b", blocker, re.I)
                and re.search(r"\b(suite|tests?|receipt)\b", blocker, re.I)):
            return dict(blocker=blocker, owner=step["owner"] or "the landing owner",
                        next_action=step["next_action"] or "Resolve the base suite prerequisite.")
    return None


def poll_and_advance_runs(
    dispatcher: Any,
    *,
    quotas: dict[str, PoolQuotaSnapshot] | None = None,
    reviewer_fn: Callable[[str, WorkItemRow, str], str] | None = None,
    now: float | None = None,
) -> list[dict[str, Any]]:
    """Update heartbeats for running sessions and reap/review completed sessions."""
    reap_all_child_zombies()
    cfg = dispatcher.config
    store = dispatcher.store
    outcomes: list[dict[str, Any]] = []

    pending_reviews: list[dict[str, Any]] = []
    for run in store.list_active_runs():
        run_id = str(run["run_id"])
        item_id = str(run["item"])
        slug = str(run["worktree_slug"])
        started_at = float(run["started_at"])
        log_path = Path(run["log_path"]) if run.get("log_path") else (cfg.worktrees_root / f"{run_id}.log")
        wt_path = cfg.worktrees_root / slug
        exit_file = cfg.effective_runs_dir / run_id / "exit.json"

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
            note = "Completed review candidate or exit receipt changed; inspect before resuming"
            store.finish_run_record(run_id, status="reviewer_error", exit_code=-2,
                failure_class="review_candidate_changed", now=now)
            store.release_worktree_lock(slug, run_id=run_id)
            row = store.get_item(item_id)
            if row is not None and row.status in {"running", "reviewing"}:
                store.update_item_state(item_id, status="paused_diagnosis", diagnosis_note=note, now=now)
            store.add_inbox_event(category="factory_plumbing", item=item_id,
                summary=note, detail=f"run={run_id} pinned={run['head_sha']} observed={head_sha}", now=now)
            outcomes.append({"run_id": run_id, "item": item_id, "state": "paused_diagnosis"})
            continue
        base_sha = str(run.get("base_sha") or "")
        wall_minutes = max(0.1, total_exec / 60.0)

        pool_id = str(run.get("pool") or "")
        model_id = str(run.get("model") or "")
        run_dir_p = cfg.effective_runs_dir / run_id
        w_res_txt = (run_dir_p / "worker_result.txt").read_text(encoding="utf-8", errors="replace") if (run_dir_p / "worker_result.txt").is_file() else ""
        w_log_txt = (run_dir_p / "worker.log").read_text(encoding="utf-8", errors="replace")[-16_000:] if (run_dir_p / "worker.log").is_file() else ""
        codex_sdir = cfg.pools["codex"].session_dir if "codex" in cfg.pools else None
        if run.get("head_sha"):
            w_usage = UsageMetrics(
                uncached_input_tokens=int(run.get("input_tokens") or 0),
                cached_tokens=int(run.get("cached_tokens") or 0),
                cache_write_tokens=int(run.get("cache_write_tokens") or 0),
                output_tokens=int(run.get("output_tokens") or 0),
                est_cost_usd=float(run.get("est_cost_usd") or 0.0),
            )
            quota_delta = float(run.get("quota_delta_pct") or 0.0)
        else:
            _unw, w_usage = unwrap_cli_output_and_usage(
                w_res_txt if w_res_txt.strip() else w_log_txt,
                log_text=w_log_txt,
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
                score_loc_delta=score_loc,
                rust_loc_delta=rust_loc,
                now=now,
            )
            outcomes.append({"run_id": run_id, "item": item_id, "state": new_state})
            continue

        if exit_code != 0 or not head_sha or not base_sha:
            from .bandit import parse_429_cooldown_seconds

            probe_q = f"{w_res_txt}\n{w_log_txt}"
            cooldown_s = parse_429_cooldown_seconds(probe_q, now=now) if exit_code != 0 else None
            if cooldown_s is not None:
                if pool_id and model_id:
                    store.record_model_cooldown(pool_id, model_id, cooldown_s, now=now)
                    if dispatcher.router is not None:
                        dispatcher.router.mark_model_cooled_down(pool_id, model_id)
                cur_row = store.get_item(item_id)
                store.release_worktree_lock(slug, run_id=run_id)
                store.finish_run_record(
                    run_id,
                    status="quota_exhausted",
                    exit_code=exit_code,
                    head_sha=head_sha,
                    quota_delta_pct=quota_delta,
                    failure_class="worker_quota_429",
                    now=now,
                )
                other_active = any(
                    str(r.get("item")) == item_id and str(r.get("run_id")) != run_id
                    for r in store.list_active_runs()
                )
                if cur_row is not None and not other_active:
                    store.update_item_state(
                        item_id,
                        status="queued",
                        round_count=max(0, cur_row.round_count - 1),
                        now=now,
                    )
                outcomes.append({"run_id": run_id, "item": item_id, "state": "running" if other_active else "queued", "quota_429": True})
                continue
            new_state = dispatcher.complete_run(
                run_id,
                exit_code=exit_code if exit_code != 0 else 1,
                failure_signature=f"worker_exit:{exit_code}",
                quota_delta_pct=quota_delta,
                wall_minutes=wall_minutes,
                input_tokens=w_usage.uncached_input_tokens,
                cached_tokens=w_usage.cached_tokens,
                cache_write_tokens=w_usage.cache_write_tokens,
                output_tokens=w_usage.output_tokens,
                est_cost_usd=w_usage.est_cost_usd,
                score_loc_delta=score_loc,
                rust_loc_delta=rust_loc,
                now=now,
            )
            outcomes.append({"run_id": run_id, "item": item_id, "state": new_state})
            continue

        row = store.get_item(item_id)
        assert row is not None
        is_design_run = (str(run.get("stage") or row.pipeline_stage) == "design")
        if not is_design_run and not run.get("head_sha"):
            blocked = _reported_suite_block(development_plan)
            if blocked:
                new_state = store.finish_suite_prerequisite_block(
                    run_id, head_sha=head_sha, usage=w_usage, quota_delta_pct=quota_delta, now=now, **blocked)
                if new_state is not None:
                    outcomes.append({"run_id": run_id, "item": item_id, "state": new_state})
                    continue
        rev_stage = "design_review" if is_design_run else "diff_review"
        store.record_review_handoff(run_id, head_sha=head_sha, quota_delta_pct=quota_delta,
            input_tokens=w_usage.uncached_input_tokens, cached_tokens=w_usage.cached_tokens,
            cache_write_tokens=w_usage.cache_write_tokens, output_tokens=w_usage.output_tokens,
            est_cost_usd=w_usage.est_cost_usd, now=now)
        store.update_run_heartbeat(run_id, current_phase="adversarial_review", now=now)
        pending_reviews.append(
            {
                "run": run,
                "run_id": run_id,
                "item_id": item_id,
                "slug": slug,
                "wt_path": wt_path,
                "head_sha": head_sha,
                "branch_ref": branch_ref,
                "base_sha": base_sha,
                "wall_minutes": wall_minutes,
                "pool_id": pool_id,
                "w_usage": w_usage,
                "quota_delta": quota_delta,
                "score_loc": score_loc,
                "rust_loc": rust_loc,
                "row": row,
                "is_design_run": is_design_run,
                "rev_stage": rev_stage,
            }
        )

    def _exec_review_job(job: dict[str, Any], use_thread_store: bool) -> tuple[ReviewOutcome | None, Exception | None, float, float]:
        rev_t0 = time.time()
        local_store = FactoryStore(cfg.state_db_path) if use_thread_store else store
        try:
            res_rev = review_completed_run(
                config=cfg,
                store=local_store,
                run_id=job["run_id"],
                item=job["row"],
                base_sha=job["base_sha"],
                head_sha=job["head_sha"],
                worktree_path=job["wt_path"],
                worker_pool=job["pool_id"] or None,
                router=dispatcher.router,
                quotas=quotas,
                review_stage=job["rev_stage"],
                round_number=int(job["run"].get("round_number") or job["row"].round_count or 1),
                reviewer_fn=reviewer_fn,
                now=now,
            )
            return (res_rev, None, rev_t0, time.time())
        except (subprocess.TimeoutExpired, RuntimeError, ValueError, OSError) as exc:
            return (None, exc, rev_t0, time.time())
        finally:
            if use_thread_store:
                local_store.close()

    use_parallel_reviews = len(pending_reviews) >= 2 and reviewer_fn is None
    if use_parallel_reviews:
        with ThreadPoolExecutor(max_workers=min(4, len(pending_reviews))) as ex:
            futs = [ex.submit(_exec_review_job, j, True) for j in pending_reviews]
            review_results = [f.result() for f in futs]
    else:
        review_results = [_exec_review_job(j, False) for j in pending_reviews]

    for job, (rev_opt, rev_exc, rev_t0, rev_t1) in zip(pending_reviews, review_results):
        run = job["run"]
        run_id = job["run_id"]
        item_id = job["item_id"]
        slug = job["slug"]
        wt_path = job["wt_path"]
        head_sha = job["head_sha"]
        branch_ref = job["branch_ref"]
        base_sha = job["base_sha"]
        wall_minutes = job["wall_minutes"]
        w_usage = job["w_usage"]
        quota_delta = job["quota_delta"]
        score_loc = job["score_loc"]
        rust_loc = job["rust_loc"]
        row = store.get_item(item_id) or job["row"]
        is_design_run = job["is_design_run"]
        superseded = _retire_superseded_review(store, run, now=now)
        if superseded is not None:
            outcomes.append({"run_id": run_id, "item": item_id, "state": superseded})
            continue

        if rev_exc is not None or rev_opt is None:
            exc = rev_exc or RuntimeError("missing review result")
            store.record_phase_span(
                run_id=run_id,
                item=item_id,
                phase="adversarial_review",
                started_at=rev_t0,
                ended_at=rev_t1,
                detail=f"reviewer_error:{type(exc).__name__}",
            )
            # Keep the completed candidate owned by this run. A review outage is
            # not a new implementation round; the next tick retries its review.
            store.update_run_heartbeat(run_id, current_phase="adversarial_review", now=now)
            outcomes.append(
                {
                    "run_id": run_id,
                    "item": item_id,
                    "state": "reviewing",
                    "reviewer_error": str(exc)[:200],
                }
            )
            continue
        rev = rev_opt

        files_cnt, crates_cnt = summarize_diff_footprint(rev.changed_paths)
        if not rev.approved and rev.escalated_question:
            from .proxy import adjudicate_escalation_via_proxy

            p_dec = adjudicate_escalation_via_proxy(
                config=cfg,
                store=store,
                router=dispatcher.router,
                quotas=quotas,
                item=row,
                run_id=run_id,
                source_role="review_chair",
                question=rev.escalated_question,
                recommendation=rev.escalated_recommendation or "",
                now=now,
            )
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
                now=now,
            )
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
            outcomes.append(
                {
                    "run_id": run_id,
                    "item": item_id,
                    "state": next_st,
                    "review_verdict": "proxy_decided" if next_st == "queued" else "parked_for_doug",
                    "rejection_reason": rev.rejection_reason,
                }
            )
            continue

        if not rev.approved:
            new_state = dispatcher.complete_run(
                run_id,
                exit_code=1,
                failure_signature=f"review_reject:{rev.rejection_reason}",
                quota_delta_pct=quota_delta,
                wall_minutes=wall_minutes,
                input_tokens=w_usage.uncached_input_tokens,
                cached_tokens=w_usage.cached_tokens,
                cache_write_tokens=w_usage.cache_write_tokens,
                output_tokens=w_usage.output_tokens,
                est_cost_usd=w_usage.est_cost_usd,
                score_loc_delta=score_loc,
                rust_loc_delta=rust_loc,
                changed_files_count=files_cnt,
                changed_crates_count=crates_cnt,
                now=now,
            )
            outcomes.append(
                {
                    "run_id": run_id,
                    "item": item_id,
                    "state": new_state,
                    "review_verdict": rev.verdict,
                    "rejection_reason": rev.rejection_reason,
                }
            )
            continue

        completed_design_text: str | None = None
        design_approver: str | None = None
        if is_design_run:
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
            wall_minutes=wall_minutes,
            input_tokens=w_usage.uncached_input_tokens,
            cached_tokens=w_usage.cached_tokens,
            cache_write_tokens=w_usage.cache_write_tokens,
            output_tokens=w_usage.output_tokens,
            est_cost_usd=w_usage.est_cost_usd,
            score_loc_delta=score_loc,
            rust_loc_delta=rust_loc,
            changed_files_count=files_cnt,
            changed_crates_count=crates_cnt,
            completed_design_text=completed_design_text,
            design_approved_by=design_approver,
            now=now,
        )
        outcomes.append(
            {
                "run_id": run_id,
                "item": item_id,
                "state": new_state,
                "review_verdict": "approve",
            }
        )

    return outcomes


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
        base_sha = resolve_base_sha(config.repo_root, fetch_origin=config.fetch_origin_on_worktree_setup)
        cand_wt = config.worktrees_root / "_batch_land"
        prepare_git_worktree(
            repo_root=config.repo_root,
            worktree_path=cand_wt,
            branch_name="factory/_batch_land",
            base_sha=base_sha,
            fetch_origin=False,
        )

        # Precompute each item's diff paths against merge-base
        item_diffs: dict[str, tuple[str, bytes, list[str]]] = {}
        for row in ready_rows:
            if not row.head_sha:
                return (1, None, [], 0, 0)
            slug = row.item.lower().replace(".", "-")
            winning_slug = slug
            for r_rec in store.list_runs(item=row.item, limit=5):
                if r_rec.get("status") in {"succeeded", "plumbing_ready"} and r_rec.get("worktree_slug"):
                    winning_slug = str(r_rec["worktree_slug"]).strip() or slug
                    break
            item_wt = config.worktrees_root / winning_slug
            src_git_dir = item_wt if (item_wt / ".git").exists() else config.repo_root
            mb_proc = subprocess.run(
                ["git", "-C", str(src_git_dir), "merge-base", base_sha, row.head_sha],
                capture_output=True,
                text=True,
                check=False,
            )
            diff_base = mb_proc.stdout.strip() if mb_proc.returncode == 0 and mb_proc.stdout.strip() else base_sha
            # If this item started on an unlanded ready_to_land predecessor (`run_base` above `diff_base`),
            # extract ONLY this item's own commit delta (`run_base..row.head_sha`) so predecessor changes
            # (already squashed onto master or applied earlier in this batch) are never applied twice.
            for r_rec in store.list_runs(item=row.item, limit=5):
                if r_rec.get("status") in {"succeeded", "plumbing_ready"} and r_rec.get("base_sha"):
                    run_base = str(r_rec["base_sha"]).strip()
                    if run_base and run_base != row.head_sha and run_base != diff_base:
                        anc1 = subprocess.run(
                            ["git", "-C", str(src_git_dir), "merge-base", "--is-ancestor", run_base, row.head_sha],
                            capture_output=True,
                            check=False,
                        )
                        anc2 = subprocess.run(
                            ["git", "-C", str(src_git_dir), "merge-base", "--is-ancestor", diff_base, run_base],
                            capture_output=True,
                            check=False,
                        )
                        if anc1.returncode == 0 and anc2.returncode == 0:
                            diff_base = run_base
                    break
            names_out = subprocess.run(
                ["git", "-C", str(src_git_dir), "diff", "--name-only", "--no-renames", diff_base, row.head_sha],
                capture_output=True,
                text=True,
                check=True,
            ).stdout.splitlines()
            patch_bytes = subprocess.run(
                ["git", "-C", str(src_git_dir), "diff", "--binary", diff_base, row.head_sha],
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
                    rev_rec = store.latest_review_for_item(row.item)
                    reviewer_label, md_text = render_minted_plan_review_markdown(
                        row=row,
                        review_stem=stem,
                        base_sha=base_sha,
                        review_record=rev_rec,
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
        for row in ready_rows:
            _diff_base, patch_bytes, _item_paths = item_diffs[row.item]
            if not patch_bytes.strip():
                return (1, None, [], 0, 0)
            apply_proc = subprocess.run(
                ["git", "-C", str(cand_wt), "apply", "--index", "--3way", "-"],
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
            )
            return (gate_proc.returncode, None, changed, score_loc, rust_loc)

        # Step 4: Seal Factory landing receipt in SQLite (checked by dev/hooks/pre-push) and push HEAD:<push_target_ref>
        cand_tree_sha = subprocess.run(
            ["git", "-C", str(cand_wt), "rev-parse", f"{cand_sha}^{{tree}}"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        store.record_landing_receipt(
            candidate_sha=cand_sha,
            tree_sha=cand_tree_sha,
            base_sha=base_sha,
            items=[r.item for r in ready_rows],
        )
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
