"""Pre-landing mechanical diff gates and cold cross-vendor adversarial reviewer.

Enforces three independent layers before any worker branch can reach `ready_to_land`:
  1. Sealed SQLite `allowed_languages` + `docs/plan-reviews/` tamper check + non-empty diff.
  2. Static production anti-stub scanner on added diff lines (`/bin/true` runner stubs,
     `todo!()`, `unimplemented!()`, `NotImplementedError` in non-test files).
  3. Cold read-only adversarial diff review on a different vendor pool than the worker,
     given ONLY the untouched SQLite Acceptance Spec, `CLAUDE.md`, and `git diff`,
     persisted with structured `rejection_reason` into SQLite `reviews` and `phase_spans`.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import subprocess
import time
from typing import Any, Callable

from .bandit import BanditRouter, PoolQuotaSnapshot
from .config import FactoryConfig
from .spec import check_diff_against_sealed_languages, validate_acceptance_spec
from .state import VALID_REJECTION_REASONS, VALID_REVIEW_VERDICTS, FactoryStore, WorkItemRow

_STUB_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("stub /bin/true or /bin/false runner command", re.compile(r"""['"]/bin/(?:true|false)['"]""")),
    ("production todo!() macro", re.compile(r"\btodo!\s*\(")),
    ("production unimplemented!() macro", re.compile(r"\bunimplemented!\s*\(")),
    ("production raise NotImplementedError", re.compile(r"\braise\s+NotImplementedError\b")),
)
_JSON_OBJECT_RE = re.compile(r"\{[\s\S]*\}")


@dataclass(frozen=True)
class ReviewOutcome:
    verdict: str  # "approve" | "reject"
    rejection_reason: str
    notes: str
    reviewer_pool: str
    reviewer_model: str
    diff_sha256: str
    changed_paths: tuple[str, ...]
    duration_sec: float

    @property
    def approved(self) -> bool:
        return self.verdict == "approve"


def is_test_or_doc_path(path: str) -> bool:
    p = PurePosixPath(path)
    if path.endswith((".md", ".mdx", ".rst", ".txt", ".json", ".toml", ".tsv")):
        return True
    if any(seg in {"tests", "benches", "fixtures"} for seg in p.parts):
        return True
    return p.name.endswith(("_test.py", "_tests.py", "_test.rs", "_tests.rs", "tests.rs"))


def scan_diff_for_production_stubs(unified_diff: str) -> list[str]:
    """Scan added lines (`+...`) in production files for stub/mock escape hatches."""
    findings: list[str] = []
    current_file: str | None = None
    in_rust_cfg_test = False
    rust_test_attr_re = re.compile(r"#\s*\[\s*(?:cfg\s*\(\s*test\s*\)|(?:\w+::)*test)\s*\]")

    for raw_line in unified_diff.splitlines():
        if raw_line.startswith("+++ b/"):
            current_file = raw_line[6:].strip()
            in_rust_cfg_test = False
            continue
        if not current_file or is_test_or_doc_path(current_file):
            continue
        is_rust = current_file.endswith((".rs", ".rs.txt"))
        if raw_line.startswith("@@"):
            in_rust_cfg_test = is_rust and ("#[cfg(test)]" in raw_line or "mod tests" in raw_line)
            continue
        if not raw_line.startswith("+") or raw_line.startswith("+++"):
            continue
        added = raw_line[1:]
        stripped = added.strip()
        if is_rust:
            if stripped.startswith("//"):
                continue
            if rust_test_attr_re.search(stripped):
                in_rust_cfg_test = True
                continue
            if in_rust_cfg_test:
                continue
        else:
            if stripped.startswith(("//", "#", '"""', "'''")):
                continue
        for label, pattern in _STUB_PATTERNS:
            if pattern.search(added):
                findings.append(f"{current_file}: {label} in added line `{stripped[:100]}`")
    return findings


_FALLBACK_VERDICT_RE = re.compile(
    r'\{\s*"verdict"\s*:\s*"(?P<verdict>approve|reject)"\s*,\s*'
    r'"rejection_reason"\s*:\s*"(?P<reason>[A-Za-z0-9_-]+)"\s*,\s*'
    r'"notes"\s*:\s*"(?P<notes>[\s\S]*)"\s*\}\s*$',
    re.IGNORECASE,
)


def parse_reviewer_json(raw_output: str) -> tuple[str, str, str]:
    """Extract and validate `(verdict, rejection_reason, notes)` from reviewer output."""
    text = raw_output.strip()
    candidates: list[str] = [text]
    fenced = re.findall(r"```(?:json)?\s*(\{[\s\S]*?\})\s*```", text)
    candidates.extend(reversed(fenced))
    m = _JSON_OBJECT_RE.search(text)
    if m:
        candidates.append(m.group(0))

    decoder = json.JSONDecoder(strict=False)
    parsed = None
    for cand in candidates:
        try:
            obj = json.loads(cand, strict=False)
            if isinstance(obj, dict) and "verdict" in obj:
                parsed = obj
                break
        except json.JSONDecodeError:
            continue

    if parsed is None:
        brace_positions = [idx for idx, ch in enumerate(text) if ch == "{"]
        for idx in reversed(brace_positions):
            try:
                obj, _end = decoder.raw_decode(text, idx)
                if isinstance(obj, dict) and "verdict" in obj:
                    parsed = obj
                    break
            except json.JSONDecodeError:
                continue

    if parsed is None:
        fb = _FALLBACK_VERDICT_RE.search(text)
        if fb:
            parsed = {
                "verdict": fb.group("verdict"),
                "rejection_reason": fb.group("reason"),
                "notes": fb.group("notes").replace('\"', '"').strip(),
            }

    if parsed is None:
        raise ValueError(f"reviewer output did not contain valid verdict JSON: {text[:240]!r}")

    verdict = str(parsed.get("verdict", "")).strip().lower()
    reason = str(parsed.get("rejection_reason", "none")).strip().lower()
    notes = str(parsed.get("notes", "")).strip()
    if verdict not in VALID_REVIEW_VERDICTS:
        raise ValueError(f"invalid reviewer verdict {verdict!r}")
    if verdict == "approve":
        reason = "none"
    elif reason == "none" or reason not in VALID_REJECTION_REASONS:
        reason = "bug"
    if not notes:
        notes = "Approved by cold diff review." if verdict == "approve" else f"Rejected ({reason})."
    return verdict, reason, notes


def select_cross_vendor_reviewer(
    config: FactoryConfig,
    worker_pool: str | None,
    *,
    router: BanditRouter | None = None,
    quotas: dict[str, PoolQuotaSnapshot] | None = None,
    review_stage: str = "diff_review",
    round_number: int = 1,
) -> tuple[str, str, str, str, tuple[str, ...]] | None:
    """Pick `(reviewer_pool, canonical_model, cli_model, effort, argv_template)` cross-vendor from worker."""
    if not config.reviewer_commands:
        return None
    avail_pools = set(config.reviewer_commands.keys())
    blocked = {worker_pool} if (worker_pool and len(avail_pools - {worker_pool}) > 0) else set()

    if router is not None:
        try:
            choice = router.select_arm(
                review_stage,
                quotas or {},
                round_number=max(1, int(round_number)),
                exclude_pools=blocked,
                allowed_pools=avail_pools,
            )
            chosen_pool = choice.arm.pool
            canonical_model = choice.arm.model
            effort = choice.arm.effort
            cli_model = config.resolve_cli_model(canonical_model, effort)
            return chosen_pool, canonical_model, cli_model, effort, config.reviewer_commands[chosen_pool]
        except RuntimeError:
            pass

    preferred_pools = [p for p in config.reviewer_commands if p != worker_pool]
    chosen_pool = preferred_pools[0] if preferred_pools else next(iter(config.reviewer_commands))
    template = config.reviewer_commands[chosen_pool]
    if chosen_pool in config.reviewer_models:
        canonical_model, effort = config.reviewer_models[chosen_pool]
    else:
        canonical_model, effort = ("default-reviewer", "high")
    cli_model = config.resolve_cli_model(canonical_model, effort)
    return chosen_pool, canonical_model, cli_model, effort, template


def should_pipe_prompt_on_stdin(argv_template: tuple[str, ...] | list[str]) -> bool:
    """Return False when CLI argv already reads `{prompt_path}` directly (avoids 2x prompt injection)."""
    has_prompt_path = any("{prompt_path}" in part for part in argv_template)
    reads_stdin_dash = any(part == "-" for part in argv_template)
    return reads_stdin_dash or not has_prompt_path


def build_cold_review_prompt(
    *,
    item: WorkItemRow,
    claude_md_text: str,
    diff_stat: str,
    unified_diff: str,
    review_stage: str = "diff_review",
    max_diff_chars: int = 180_000,
    shared_memory_dir: Path | None = None,
    memory_index_text: str = "",
    worktree_path: Path | None = None,
    changed_paths: tuple[str, ...] = (),
) -> str:
    spec_block = item.spec_text or f"item: {item.item}\ntitle: {item.title}\n"
    design_section = ""
    if item.design_text and item.design_text.strip():
        design_section = (
            "--- BEGIN APPROVED DESIGN ---\n"
            f"{item.design_text.strip()}\n"
            "--- END APPROVED DESIGN ---\n\n"
        )
    memory_section = ""
    if memory_index_text.strip():
        dir_hint = (
            f"Read relevant note files under `{shared_memory_dir}/` when checking recorded project decisions.\n"
            if shared_memory_dir is not None
            else ""
        )
        memory_section = (
            "--- BEGIN SHARED MEMORY INDEX (MEMORY.MD) ---\n"
            f"{dir_hint}"
            f"{memory_index_text.strip()[:16_000]}\n"
            "--- END SHARED MEMORY INDEX ---\n\n"
        )
    wt_header = ""
    if worktree_path is not None:
        paths_str = ", ".join(changed_paths[:30]) if changed_paths else "(see diff stat)"
        wt_header = f"Worktree path (read-only): {worktree_path}\nChanged files: {paths_str}\n"
    if len(unified_diff) <= max_diff_chars:
        clipped_diff = unified_diff
    else:
        wt_notice = (
            f" — YOU MUST READ THE FULL CHANGED FILES DIRECTLY IN {worktree_path} BEFORE ISSUING A VERDICT"
            if worktree_path is not None
            else ""
        )
        clipped_diff = (
            unified_diff[:max_diff_chars]
            + f"\n... [diff truncated at {max_diff_chars} chars{wt_notice}] ...\n"
        )
    allowed = ", ".join(item.allowed_languages) if item.allowed_languages else "unrestricted"
    reason_enum = (
        '"none" | "workaround" | "overengineering" | "stub_or_mock" | '
        '"language_violation" | "unverified_claim" | "bug"'
    )

    if review_stage == "design_review":
        header = (
            "You are a cold, skeptical Principal Architectural Reviewer for the Melody Software Factory.\n"
            "You did NOT author this design. Evaluate it strictly against the Sealed Acceptance Spec and\n"
            "CLAUDE.md invariants below using these architectural review laws:\n"
            "  1. Sealed Acceptance Spec outranks superseded plan rows: When the Sealed Acceptance Spec\n"
            "     replaces, supersedes, or deletes an older plan row or legacy subsystem, NEVER force the\n"
            "     design to preserve that superseded row or keep legacy machinery alive; verify instead\n"
            "     that the design cleanly names what it supersedes or deletes.\n"
            "  2. Read cited 'reuse/adapt' files against Non-goals: Do not merely check that a linked path\n"
            "     exists on disk. Read the actual declarations/imports of any existing file proposed as a\n"
            "     reused root or owner and REJECT (`workaround` or `bug`) if reusing it smuggles in banned\n"
            "     dependencies, hardcoded integrations, or violations of the Spec's Non-goals.\n"
            "  3. Reject gold-plating & pre-launch legacy state migrations (`overengineering`): Unless the\n"
            "     Sealed Acceptance Spec explicitly asks to migrate pre-existing live production data,\n"
            "     assume zero legacy stores exist to migrate pre-launch. REJECT (`overengineering`) any\n"
            "     invented legacy data-migration bridge, dual-stack compatibility shim, or throwaway work\n"
            "     built for a subsystem slated for deletion.\n"
            "  4. Verify mechanical repository & language invariants: Every cited path, anchor, and symbol\n"
            "     must resolve (unless explicitly marked new), and every proposed implementation path must\n"
            "     obey CLAUDE.md's `allowed_languages` and directory ratchets.\n"
        )
    else:
        header = (
            "You are a cold, skeptical independent code reviewer for the Melody Software Factory.\n"
            "You did NOT author this artifact. Grade strictly against the sealed Acceptance Spec,\n"
            "Approved Design (if present), and CLAUDE.md invariants below. Reject any workaround,\n"
            "overengineered compatibility shim (`overengineering`), stub/mock (such as /bin/true),\n"
            "unapproved language file, swallowed error, or unverified claim.\n"
        )

    return (
        f"{header}"
        "Note: Workers are mechanically forbidden from creating docs/plan-reviews/*.md; the factory\n"
        "mints docs/plan-reviews/<item>.md from SQLite at landing AFTER your review approves, so a\n"
        "commit trailer citing docs/plan-reviews/<item>.md before landing is expected.\n\n"
        "Respond with ONLY a single JSON object matching this exact schema:\n"
        '{"verdict": "approve" | "reject", '
        f'"rejection_reason": {reason_enum}, '
        '"notes": "<concise specific evidence citing file paths>"}\n\n'
        f"Review stage: {review_stage}\n"
        f"Sealed SQLite allowed_languages: {allowed}\n"
        f"Sealed spec_sha256: {item.spec_sha256 or 'none'}\n"
        "--- BEGIN SEALED ACCEPTANCE SPEC ---\n"
        f"{spec_block.strip()}\n"
        "--- END SEALED ACCEPTANCE SPEC ---\n\n"
        f"{design_section}"
        "--- BEGIN CLAUDE.MD ---\n"
        f"{claude_md_text.strip()}\n"
        "--- END CLAUDE.MD ---\n\n"
        f"{memory_section}"
        f"{wt_header}"
        "--- BEGIN GIT DIFF STAT ---\n"
        f"{diff_stat.strip()}\n"
        "--- END GIT DIFF STAT ---\n\n"
        "--- BEGIN GIT DIFF ---\n"
        f"{clipped_diff.strip()}\n"
        "--- END GIT DIFF ---\n"
    )

def review_completed_run(
    *,
    config: FactoryConfig,
    store: FactoryStore,
    run_id: str,
    item: WorkItemRow,
    base_sha: str,
    head_sha: str,
    worktree_path: Path,
    worker_pool: str | None,
    router: BanditRouter | None = None,
    quotas: dict[str, PoolQuotaSnapshot] | None = None,
    review_stage: str = "diff_review",
    round_number: int = 1,
    reviewer_fn: Callable[[str, WorkItemRow, str], str] | None = None,
    now: float | None = None,
) -> ReviewOutcome:
    """Run mechanical diff checks + cold adversarial diff review and persist to SQLite."""
    t0 = time.time()
    spec_sha = item.spec_sha256 or hashlib.sha256(item.item.encode("utf-8")).hexdigest()

    # Check clean worktree porcelain first so uncommitted/untracked worker files fail explicitly
    status_proc = subprocess.run(
        ["git", "-C", str(worktree_path), "status", "--porcelain"],
        capture_output=True,
        text=True,
        check=True,
    )
    dirty_lines = [ln.strip() for ln in status_proc.stdout.splitlines() if ln.strip()]
    if dirty_lines:
        t_dirty = time.time()
        store.record_phase_span(
            run_id=run_id,
            item=item.item,
            phase="sealed_diff_check",
            started_at=t0,
            ended_at=t_dirty,
            detail="rejected:dirty_worktree",
        )
        notes = "Worker left uncommitted/untracked files in worktree: " + ", ".join(dirty_lines[:8])
        store.record_review(
            run_id=run_id,
            item=item.item,
            reviewer_pool="mechanical",
            reviewer_model="clean-worktree-gate",
            spec_sha256=spec_sha,
            diff_sha256=hashlib.sha256(status_proc.stdout.encode("utf-8")).hexdigest(),
            verdict="reject",
            rejection_reason="unverified_claim",
            notes=notes,
            duration_sec=t_dirty - t0,
            now=now,
        )
        return ReviewOutcome(
            verdict="reject",
            rejection_reason="unverified_claim",
            notes=notes,
            reviewer_pool="mechanical",
            reviewer_model="clean-worktree-gate",
            diff_sha256=hashlib.sha256(status_proc.stdout.encode("utf-8")).hexdigest(),
            changed_paths=(),
            duration_sec=t_dirty - t0,
        )

    names_proc = subprocess.run(
        ["git", "-C", str(worktree_path), "diff", "--name-only", "--no-renames", base_sha, head_sha],
        capture_output=True,
        text=True,
        check=True,
    )
    changed_paths = tuple(p.strip() for p in names_proc.stdout.splitlines() if p.strip())
    diff_proc = subprocess.run(
        ["git", "-C", str(worktree_path), "diff", "--no-renames", base_sha, head_sha],
        capture_output=True,
        text=True,
        check=True,
    )
    unified_diff = diff_proc.stdout
    diff_sha256 = hashlib.sha256(unified_diff.encode("utf-8")).hexdigest()

    # Re-verify SQLite spec integrity if present
    if item.requires_spec and item.spec_text:
        validated = validate_acceptance_spec(item.spec_text, approved_by=item.spec_approved_by)
        if item.spec_sha256 and validated.spec_sha256 != item.spec_sha256:
            raise ValueError(f"SQLite spec_sha256 mismatch on {item.item}")

    # Layer 1: Non-empty diff + Sealed SQLite allowed_languages + docs/plan-reviews tamper check
    if not changed_paths:
        t1 = time.time()
        store.record_phase_span(
            run_id=run_id,
            item=item.item,
            phase="sealed_diff_check",
            started_at=t0,
            ended_at=t1,
            detail="rejected:empty_diff",
        )
        notes = "Worker produced zero file changes between base_sha and head_sha."
        store.record_review(
            run_id=run_id,
            item=item.item,
            reviewer_pool="mechanical",
            reviewer_model="sealed-diff-gate",
            spec_sha256=spec_sha,
            diff_sha256=diff_sha256,
            verdict="reject",
            rejection_reason="stub_or_mock",
            notes=notes,
            duration_sec=t1 - t0,
            now=now,
        )
        return ReviewOutcome(
            verdict="reject",
            rejection_reason="stub_or_mock",
            notes=notes,
            reviewer_pool="mechanical",
            reviewer_model="sealed-diff-gate",
            diff_sha256=diff_sha256,
            changed_paths=changed_paths,
            duration_sec=t1 - t0,
        )

    effective_langs = (
        tuple(sorted({*item.allowed_languages, "docs"}))
        if review_stage == "design_review" and item.allowed_languages
        else item.allowed_languages
    )
    lang_reason, lang_errors = check_diff_against_sealed_languages(
        changed_paths,
        effective_langs,
    )
    if lang_reason is not None:
        t1 = time.time()
        store.record_phase_span(
            run_id=run_id,
            item=item.item,
            phase="sealed_diff_check",
            started_at=t0,
            ended_at=t1,
            detail=f"rejected:{lang_reason}",
        )
        notes = "; ".join(lang_errors)
        store.record_review(
            run_id=run_id,
            item=item.item,
            reviewer_pool="mechanical",
            reviewer_model="sealed-language-gate",
            spec_sha256=spec_sha,
            diff_sha256=diff_sha256,
            verdict="reject",
            rejection_reason=lang_reason,
            notes=notes,
            duration_sec=t1 - t0,
            now=now,
        )
        return ReviewOutcome(
            verdict="reject",
            rejection_reason=lang_reason,
            notes=notes,
            reviewer_pool="mechanical",
            reviewer_model="sealed-language-gate",
            diff_sha256=diff_sha256,
            changed_paths=changed_paths,
            duration_sec=t1 - t0,
        )

    # Layer 2: Static production stub/mock check
    stub_hits = scan_diff_for_production_stubs(unified_diff)
    t_check = time.time()
    store.record_phase_span(
        run_id=run_id,
        item=item.item,
        phase="sealed_diff_check",
        started_at=t0,
        ended_at=t_check,
        detail="rejected:stub_or_mock" if stub_hits else "pass",
    )
    if stub_hits:
        notes = "Static anti-stub gate refused diff: " + "; ".join(stub_hits[:5])
        store.record_review(
            run_id=run_id,
            item=item.item,
            reviewer_pool="mechanical",
            reviewer_model="static-stub-gate",
            spec_sha256=spec_sha,
            diff_sha256=diff_sha256,
            verdict="reject",
            rejection_reason="stub_or_mock",
            notes=notes,
            duration_sec=t_check - t0,
            now=now,
        )
        return ReviewOutcome(
            verdict="reject",
            rejection_reason="stub_or_mock",
            notes=notes,
            reviewer_pool="mechanical",
            reviewer_model="static-stub-gate",
            diff_sha256=diff_sha256,
            changed_paths=changed_paths,
            duration_sec=t_check - t0,
        )

    # Layer 3: Cold cross-vendor adversarial diff review
    rev_start = time.time()
    stat_proc = subprocess.run(
        ["git", "-C", str(worktree_path), "diff", "--stat", "--no-renames", base_sha, head_sha],
        capture_output=True,
        text=True,
        check=True,
    )
    claude_path = worktree_path / "CLAUDE.md"
    claude_text = claude_path.read_text(encoding="utf-8") if claude_path.is_file() else ""
    mem_index_text = ""
    if config.shared_memory_dir is not None:
        mem_idx = config.shared_memory_dir / "MEMORY.md"
        if mem_idx.is_file():
            mem_index_text = mem_idx.read_text(encoding="utf-8", errors="replace")
    prompt = build_cold_review_prompt(
        item=item,
        claude_md_text=claude_text,
        diff_stat=stat_proc.stdout,
        unified_diff=unified_diff,
        review_stage=review_stage,
        shared_memory_dir=config.shared_memory_dir,
        memory_index_text=mem_index_text,
        worktree_path=worktree_path,
        changed_paths=changed_paths,
    )

    reviewer_effort = "high"
    if reviewer_fn is not None:
        reviewer_pool = "injected"
        reviewer_model = "injected-cold-reviewer"
        raw_reply = reviewer_fn(prompt, item, unified_diff)
    else:
        selected = select_cross_vendor_reviewer(
            config,
            worker_pool,
            router=router,
            quotas=quotas,
            review_stage=review_stage,
            round_number=round_number,
        )
        if selected is None:
            raise RuntimeError(
                "no cold adversarial reviewer configured (set reviewer_commands in factory config)"
            )
        reviewer_pool, reviewer_model, cli_model, reviewer_effort, argv_template = selected
        run_dir = config.effective_runs_dir / run_id
        run_dir.mkdir(parents=True, exist_ok=True)
        prompt_path = run_dir / "review_prompt.md"
        result_path = run_dir / "review_result.txt"
        prompt_path.write_text(prompt, encoding="utf-8")
        git_common = subprocess.run(
            ["git", "-C", str(worktree_path), "rev-parse", "--path-format=absolute", "--git-common-dir"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        substitutions = {
            "worktree": str(worktree_path),
            "prompt_path": str(prompt_path),
            "result_path": str(result_path),
            "model": cli_model,
            "effort": reviewer_effort,
            "repo_git_dir": git_common,
            "run_id": run_id,
            "item": item.item,
        }
        argv = [part.format(**substitutions) for part in argv_template]
        if should_pipe_prompt_on_stdin(argv_template):
            with prompt_path.open("rb") as stdin_fh:
                proc = subprocess.run(
                    argv,
                    cwd=str(run_dir),
                    stdin=stdin_fh,
                    capture_output=True,
                    timeout=900,
                    check=False,
                )
        else:
            proc = subprocess.run(
                argv,
                cwd=str(run_dir),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=900,
                check=False,
            )
        post_head = subprocess.run(
            ["git", "-C", str(worktree_path), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        post_dirty = subprocess.run(
            ["git", "-C", str(worktree_path), "status", "--porcelain"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        if post_head != head_sha or post_dirty:
            raise RuntimeError("cold reviewer unexpectedly mutated worker worktree; aborting review")
        if result_path.is_file() and result_path.stat().st_size > 0:
            raw_reply = result_path.read_text(encoding="utf-8", errors="replace")
        else:
            raw_reply = proc.stdout.decode("utf-8", errors="replace")
            if raw_reply:
                result_path.write_text(raw_reply, encoding="utf-8")
        if proc.stderr:
            (run_dir / "review_stderr.txt").write_bytes(proc.stderr)
        if proc.returncode != 0 and not raw_reply.strip():
            stderr_tail = proc.stderr.decode("utf-8", errors="replace")[-300:]
            raise RuntimeError(
                f"cold adversarial reviewer ({reviewer_pool}:{reviewer_model}) failed rc={proc.returncode}: {stderr_tail}"
            )

    verdict, reason, notes = parse_reviewer_json(raw_reply)
    rev_end = time.time()
    store.record_phase_span(
        run_id=run_id,
        item=item.item,
        phase="adversarial_review",
        started_at=rev_start,
        ended_at=rev_end,
        detail=f"{reviewer_pool}:{reviewer_model}:{verdict}:{reason}",
    )
    store.record_review(
        run_id=run_id,
        item=item.item,
        stage=review_stage,
        reviewer_pool=reviewer_pool,
        reviewer_model=reviewer_model,
        reviewer_effort=reviewer_effort,
        spec_sha256=spec_sha,
        diff_sha256=diff_sha256,
        verdict=verdict,
        rejection_reason=reason,
        notes=notes,
        duration_sec=rev_end - rev_start,
        now=now,
    )
    return ReviewOutcome(
        verdict=verdict,
        rejection_reason=reason,
        notes=notes,
        reviewer_pool=reviewer_pool,
        reviewer_model=reviewer_model,
        diff_sha256=diff_sha256,
        changed_paths=changed_paths,
        duration_sec=rev_end - t0,
    )
