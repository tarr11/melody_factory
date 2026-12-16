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

from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import subprocess
import sys
import time
from typing import Any, Callable

from .bandit import BanditRouter, PoolQuotaSnapshot, parse_429_cooldown_seconds
from .chair import (
    ChairDecision,
    build_chair_prompt,
    format_atomic_group_context,
    format_downstream_dag_context,
    format_out_of_bounds_ledger,
    format_proxy_decisions_context,
    parse_chair_json,
    select_chair_reviewer,
)
from .config import FactoryConfig
from .prompts import MAX_REVIEW_DIFF_CHARS, REVIEW_PART_CHARS, render_prompt, review_diff_context
from .usage import UsageMetrics, unwrap_cli_output_and_usage
from .spec import (
    DESIGN_MAX_BYTES,
    DESIGN_MAX_NON_EMPTY_LINES,
    check_diff_against_sealed_languages,
    validate_acceptance_spec,
)
from .state import (
    REVIEW_RECEIPT_MISSING,
    VALID_REJECTION_REASONS,
    VALID_REVIEW_VERDICTS,
    FactoryStore,
    WorkItemRow,
)

_STUB_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("stub /bin/true or /bin/false runner command", re.compile(r"""['"]/bin/(?:true|false)['"]""")),
    ("production todo!() macro", re.compile(r"\btodo!\s*\(")),
    ("production unimplemented!() macro", re.compile(r"\bunimplemented!\s*\(")),
    ("production raise NotImplementedError", re.compile(r"\braise\s+NotImplementedError\b")),
)
_JSON_OBJECT_RE = re.compile(r"\{[\s\S]*\}")
LARGE_REVIEW_FLAG_CHARS: int = 200_000
LARGE_REVIEW_FLAG_FILES: int = 25
_SPOT_CHECK_RE = re.compile(r"\bspot[- ]check(?:ed|ing|s)?\b", re.I)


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
    escalated_question: str | None = None
    escalated_recommendation: str | None = None
    # Set when the gate refused only because review plumbing failed; not a candidate finding.
    plumbing_failure: str | None = None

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


_MD_FENCE_RE = re.compile(r"^\s*(?:```|~~~)")
_MD_HEADING_RE = re.compile(r"^#{1,6}\s+(.+?)\s*#*\s*$")
_MD_LINK_RE = re.compile(r'(?<!!)\[([^\]]+)\]\(([^)\s]+)(?:\s+"[^"]*")?\)')
_LINE_ANCHOR_RE = re.compile(r"^L(\d+)(?:-L?(\d+))?$")
_PROSE_REPO_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_./:-])((?:open|demos|dev|docs)/[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+\.[A-Za-z0-9]+)"
)
_NEW_OR_RETIRED_LINE_RE = re.compile(
    r"\b(?:new|proposed|add|adding|adds|create|creating|author|planned|delete|deleting|deleted|"
    r"declare|declares|implement|implements|retire|retired|remove|removing|removed|drop|dropped|formerly|replaces|superseded)\b",
    re.IGNORECASE,
)
_EMPTY_FINDING_STRINGS: frozenset[str] = frozenset({"", "none", "n/a", "nil", "null", "[]"})


def _github_heading_slugs(raw_heading: str) -> tuple[str, str]:
    """Return `(exact_github_slug, collapsed_slug)` for a Markdown heading."""
    cleaned = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", raw_heading)
    cleaned = cleaned.replace("`", "").replace("**", "").replace("*", "")
    cleaned = re.sub(r"<[^>]+>", "", cleaned).strip().lower()
    # Keep letters, digits, underscores, spaces, and hyphens
    kept = re.sub(r"[^\w\s-]", "", cleaned)
    exact = kept.replace(" ", "-")
    collapsed = re.sub(r"[\s-]+", "-", kept).strip("-")
    return exact, collapsed


def _markdown_anchor_set(md_path: Path, cache: dict[Path, set[str]]) -> set[str]:
    if md_path in cache:
        return cache[md_path]
    anchors: set[str] = set()
    counts: dict[str, int] = {}
    in_fence = False
    for line in md_path.read_text(encoding="utf-8", errors="replace").splitlines():
        if _MD_FENCE_RE.match(line):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        m = _MD_HEADING_RE.match(line)
        if not m:
            continue
        exact, collapsed = _github_heading_slugs(m.group(1))
        for slug in {exact, collapsed}:
            if not slug:
                continue
            anchors.add(slug)
            idx = counts.get(slug, 0)
            if idx > 0:
                anchors.add(f"{slug}-{idx}")
            counts[slug] = idx + 1
    cache[md_path] = anchors
    return anchors


def verify_design_conciseness(
    worktree_path: Path,
    changed_paths: tuple[str, ...] | list[str],
    *,
    max_non_empty_lines: int = DESIGN_MAX_NON_EMPTY_LINES,
    max_bytes: int = DESIGN_MAX_BYTES,
) -> list[str]:
    """Refuse bloated wall-of-prose `docs/designs/*.md` drafts so concurrency/latency bugs cannot hide."""
    errors: list[str] = []
    root = worktree_path.resolve()
    for rel_path in changed_paths:
        if not (rel_path.startswith("docs/designs/") and rel_path.endswith(".md")):
            continue
        doc_file = (root / rel_path).resolve()
        if not doc_file.is_file():
            continue
        raw = doc_file.read_bytes()
        text = raw.decode("utf-8", errors="replace")
        non_empty = sum(1 for ln in text.splitlines() if ln.strip())
        if len(raw) > max_bytes or non_empty > max_non_empty_lines:
            errors.append(
                f"{rel_path}: {non_empty} non-empty lines / {len(raw)} bytes exceeds conciseness ceiling "
                f"({max_non_empty_lines} non-empty lines / {max_bytes} bytes); replace lawyerly prose paragraphs "
                "with compact tables, exact signatures, and explicit numbers"
            )
    return errors


def verify_changed_markdown_citations(
    worktree_path: Path,
    changed_paths: tuple[str, ...] | list[str],
) -> list[str]:
    """Deterministically verify Markdown relative links, `#L` line ranges, `#heading` anchors, and cited paths (<0.1s)."""
    errors: list[str] = []
    anchor_cache: dict[Path, set[str]] = {}
    line_count_cache: dict[Path, int] = {}
    root = worktree_path.resolve()

    for rel_path in changed_paths:
        if not rel_path.endswith((".md", ".mdx")):
            continue
        doc_file = (root / rel_path).resolve()
        if not doc_file.is_file():
            continue
        lines = doc_file.read_text(encoding="utf-8", errors="replace").splitlines()
        in_fence = False
        check_prose_paths = rel_path.startswith("docs/designs/")
        declared_planned_paths: set[str] = set()
        declared_planned_dirs: set[str] = set()
        if check_prose_paths:
            scan_fence = False
            for s_ln in lines:
                if _MD_FENCE_RE.match(s_ln):
                    scan_fence = not scan_fence
                    continue
                if scan_fence or not _NEW_OR_RETIRED_LINE_RE.search(s_ln):
                    continue
                for pm_pre in _PROSE_REPO_PATH_RE.finditer(s_ln):
                    declared_planned_paths.add(pm_pre.group(1))
                for dm_pre in re.finditer(r"(?<![A-Za-z0-9_./:-])((?:open|demos|dev|docs)/[A-Za-z0-9_/-]+)", s_ln):
                    d_cand = dm_pre.group(1).rstrip("/")
                    if d_cand and not (root / d_cand).exists():
                        declared_planned_dirs.add(d_cand + "/")

        for line_no, raw_line in enumerate(lines, 1):
            if _MD_FENCE_RE.match(raw_line):
                in_fence = not in_fence
                continue
            if in_fence:
                continue

            # Strip inline code spans before parsing Markdown links so `[x](y)` inside backticks is ignored
            line_no_code = re.sub(r"`[^`]*`", "", raw_line)
            for match in _MD_LINK_RE.finditer(line_no_code):
                raw_target = match.group(2).strip()
                if not raw_target or raw_target.startswith(("http://", "https://", "mailto:", "conversation://", "file://")):
                    continue
                if any(ch in raw_target for ch in ("*", "{", "}", "<", ">")):
                    continue
                path_part, sep, frag = raw_target.partition("#")
                target_file = doc_file if not path_part else (doc_file.parent / path_part).resolve()
                try:
                    target_file.relative_to(root)
                except ValueError:
                    errors.append(f"{rel_path}:{line_no}: link `{raw_target}` escapes repository root")
                    continue
                if not target_file.exists():
                    errors.append(f"{rel_path}:{line_no}: broken relative link `{raw_target}` (missing file)")
                    continue
                if sep and frag and target_file.is_file():
                    lm = _LINE_ANCHOR_RE.fullmatch(frag)
                    if lm:
                        total_lines = line_count_cache.get(target_file)
                        if total_lines is None:
                            total_lines = len(
                                target_file.read_text(encoding="utf-8", errors="replace").splitlines()
                            )
                            line_count_cache[target_file] = total_lines
                        start_l = int(lm.group(1))
                        end_l = int(lm.group(2) or start_l)
                        if start_l < 1 or end_l < start_l or end_l > max(1, total_lines):
                            errors.append(
                                f"{rel_path}:{line_no}: out-of-range line anchor `{raw_target}` "
                                f"(file has {total_lines} lines)"
                            )
                    elif target_file.suffix.lower() in {".md", ".mdx"}:
                        valid_anchors = _markdown_anchor_set(target_file, anchor_cache)
                        if frag.lower() not in valid_anchors:
                            errors.append(
                                f"{rel_path}:{line_no}: broken heading anchor `{raw_target}`"
                            )

            if check_prose_paths and not _NEW_OR_RETIRED_LINE_RE.search(raw_line):
                for pm in _PROSE_REPO_PATH_RE.finditer(raw_line):
                    cand_rel = pm.group(1)
                    if (
                        cand_rel.startswith("docs/plan-reviews/")
                        or cand_rel in declared_planned_paths
                        or any(cand_rel.startswith(dp) for dp in declared_planned_dirs)
                    ):
                        continue
                    if not (root / cand_rel).exists():
                        errors.append(
                            f"{rel_path}:{line_no}: cited existing path `{cand_rel}` does not exist "
                            "(mark explicitly as `new` if proposed)"
                        )
    return errors


def _clean_critique_items(raw_val: Any) -> list[str]:
    if not isinstance(raw_val, list):
        return []
    out: list[str] = []
    for entry in raw_val:
        s = str(entry).strip()
        if s and s.lower() not in _EMPTY_FINDING_STRINGS:
            out.append(s)
    return out


_FALLBACK_VERDICT_RE = re.compile(
    r'\{\s*"verdict"\s*:\s*"(?P<verdict>approve|reject)"\s*,\s*'
    r'"rejection_reason"\s*:\s*"(?P<reason>[A-Za-z0-9_-]+)"\s*,\s*'
    r'"notes"\s*:\s*"(?P<notes>[\s\S]*)"\s*\}\s*$',
    re.IGNORECASE,
)
_FENCED_REVIEW_JSON_RE = re.compile(r"```(?:json)?\s*(\{[\s\S]*?\})\s*```")


def decode_reviewer_json(raw_output: str, *, strict: bool = False) -> dict[str, Any]:
    """Read a reviewer object. Bound receipts require a complete JSON reply."""
    text = raw_output.strip()
    if strict:
        fence = _FENCED_REVIEW_JSON_RE.fullmatch(text)
        obj = json.loads(fence.group(1) if fence else text)
        if not isinstance(obj, dict):
            raise ValueError("Reviewer reply must be a JSON object")
        return obj

    candidates: list[str] = [text]
    fenced = _FENCED_REVIEW_JSON_RE.findall(text)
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
    return parsed


def parse_reviewer_json(raw_output: str, *, require_split_rationale: bool = False) -> tuple[str, str, str]:
    """Extract and validate `(verdict, rejection_reason, notes)` from reviewer output."""
    parsed = decode_reviewer_json(raw_output)
    verdict, reason, notes = validate_reviewer_verdict(parsed)
    if require_split_rationale:
        rationale = parsed.get("split_recommendation")
        if not isinstance(rationale, str) or not rationale.strip():
            raise ValueError("Large review requires split_recommendation")
        notes += f"\nSplit recommendation: {rationale.strip()}"
    return verdict, reason, notes


def validate_reviewer_verdict(parsed: dict[str, Any]) -> tuple[str, str, str]:
    verdict = str(parsed.get("verdict", "")).strip().lower()
    reason = str(parsed.get("rejection_reason", "none")).strip().lower()
    notes = str(parsed.get("notes", "")).strip()
    if verdict not in VALID_REVIEW_VERDICTS:
        raise ValueError(f"invalid reviewer verdict {verdict!r}")

    math_flaws = _clean_critique_items(parsed.get("multiply_n_and_rtt_flaws"))
    conc_bugs = _clean_critique_items(parsed.get("concurrency_and_crash_bugs"))
    redundant = [
        *_clean_critique_items(parsed.get("redundant_layers_or_stepping_stones")),
        *_clean_critique_items(parsed.get("cuttable_machinery")),
    ]
    traps = [*conc_bugs, *_clean_critique_items(parsed.get("runtime_or_latency_traps"))]
    conflicts = [
        *_clean_critique_items(parsed.get("spec_or_thesis_conflicts")),
        *_clean_critique_items(parsed.get("thesis_or_spec_conflicts")),
    ]
    subtractive_findings = [*math_flaws, *traps, *redundant, *conflicts]

    # Mechanical anti-rubber-stamp + holistic finding preservation:
    # NEVER drop structured finding arrays when `verdict == 'reject'` and `notes` is a 1-line summary!
    if subtractive_findings:
        if verdict == "approve":
            verdict = "reject"
            if redundant or math_flaws:
                reason = "overengineering" if redundant else "bug"
            elif conflicts:
                reason = "workaround"
            else:
                reason = "bug"
        extra_findings = [f for f in subtractive_findings if f not in notes]
        if extra_findings:
            joined = "; ".join(f"({idx}) {f}" for idx, f in enumerate(extra_findings, 1))
            notes = f"{notes} | Structured findings: {joined}".strip(" |") if notes else joined

    if verdict == "approve":
        reason = "none"
    elif reason == "none" or reason not in VALID_REJECTION_REASONS:
        reason = "bug"
    if not notes:
        notes = "Pre-screen passed (zero subtractive/runtime findings)." if verdict == "approve" else f"Rejected ({reason})."
    return verdict, reason, notes


def _vendor_family_pools(pool: str | None) -> set[str]:
    """Pools backed by the same underlying model vendor (kept distinct in cross-vendor review)."""
    if not pool:
        return set()
    if pool in {"agy", "pi"}:
        return {"agy", "pi"}
    return {pool}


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
    same_vendor = _vendor_family_pools(worker_pool)
    blocked = same_vendor if (same_vendor and len(avail_pools - same_vendor) > 0) else (
        {worker_pool} if (worker_pool and len(avail_pools - {worker_pool}) > 0) else set()
    )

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
            cli_model = config.resolve_cli_model(canonical_model, effort, pool=chosen_pool)
            return chosen_pool, canonical_model, cli_model, effort, config.reviewer_commands[chosen_pool]
        except RuntimeError:
            # For single-turn read-only reviews, relax the multi-turn worker reserve_pct floor
            # (allowing pools with >0% remaining 5h & weekly quota) to preserve vendor independence.
            if quotas:
                from dataclasses import replace

                relaxed = {
                    pid: (
                        replace(q, reserve_pct=0.0)
                        if q.remaining_pct > 0.0
                        and (q.weekly_remaining_pct is None or q.weekly_remaining_pct > 0.0)
                        else q
                    )
                    for pid, q in quotas.items()
                }
                try:
                    choice = router.select_arm(
                        review_stage,
                        relaxed,
                        round_number=max(1, int(round_number)),
                        exclude_pools=blocked,
                        allowed_pools=avail_pools,
                    )
                    chosen_pool = choice.arm.pool
                    canonical_model = choice.arm.model
                    effort = choice.arm.effort
                    cli_model = config.resolve_cli_model(canonical_model, effort, pool=chosen_pool)
                    return chosen_pool, canonical_model, cli_model, effort, config.reviewer_commands[chosen_pool]
                except RuntimeError:
                    pass
            # Cross-vendor is preferred, never required: fall back to any configured pool with quota.
            if blocked:
                try:
                    choice = router.select_arm(
                        review_stage,
                        quotas or {},
                        round_number=max(1, int(round_number)),
                        exclude_pools=set(),
                        allowed_pools=avail_pools,
                    )
                    chosen_pool = choice.arm.pool
                    canonical_model = choice.arm.model
                    effort = choice.arm.effort
                    cli_model = config.resolve_cli_model(canonical_model, effort, pool=chosen_pool)
                    return chosen_pool, canonical_model, cli_model, effort, config.reviewer_commands[chosen_pool]
                except RuntimeError:
                    pass

    non_exhausted = [
        p for p in config.reviewer_commands
        if not (quotas and p in quotas and quotas[p].exhausted)
    ]
    if worker_pool and not any(p not in blocked for p in non_exhausted) and quotas:
        non_exhausted = [
            p for p in config.reviewer_commands
            if p not in quotas
            or (
                quotas[p].remaining_pct > 0.0
                and (quotas[p].weekly_remaining_pct is None or quotas[p].weekly_remaining_pct > 0.0)
            )
        ]
    pool_source = non_exhausted if non_exhausted else list(config.reviewer_commands)
    preferred_pools = [p for p in pool_source if p not in blocked]
    chosen_pool = preferred_pools[0] if preferred_pools else pool_source[0]
    template = config.reviewer_commands[chosen_pool]
    if chosen_pool in config.reviewer_models:
        canonical_model, effort = config.reviewer_models[chosen_pool]
    else:
        canonical_model, effort = ("default-reviewer", "high")
    cli_model = config.resolve_cli_model(canonical_model, effort, pool=chosen_pool)
    return chosen_pool, canonical_model, cli_model, effort, template


def select_dual_red_team_reviewers(
    config: FactoryConfig,
    worker_pool: str | None,
    *,
    router: BanditRouter | None = None,
    quotas: dict[str, PoolQuotaSnapshot] | None = None,
    review_stage: str = "design_review",
    round_number: int = 1,
) -> list[tuple[str, str, str, str, tuple[str, ...]]]:
    """Select up to 2 independent reviewer pools using learned routing on every round."""
    first = select_cross_vendor_reviewer(
        config,
        worker_pool,
        router=router,
        quotas=quotas,
        review_stage=review_stage,
        round_number=max(1, round_number),
    )
    if first is None:
        return []
    chosen = [first]
    first_pool = first[0]
    remaining_pools = {
        p for p in config.reviewer_commands.keys()
        if p != first_pool and not (quotas and p in quotas and quotas[p].exhausted)
    }
    if remaining_pools - {worker_pool}:
        remaining_pools.discard(worker_pool)
    if not remaining_pools:
        return chosen
    # First reviewer is already strictly cross-vendor from `worker_pool`; second red-teamer
    # routes via BanditRouter across all remaining configured pools (penalizing slow/timing-out arms empirically).
    if router is not None:
        try:
            choice2 = router.select_arm(
                review_stage,
                quotas or {},
                round_number=max(1, round_number),
                exclude_pools={first_pool},
                allowed_pools=remaining_pools,
            )
            p2 = choice2.arm.pool
            m2 = choice2.arm.model
            e2 = choice2.arm.effort
            cli2 = config.resolve_cli_model(m2, e2, pool=p2)
            chosen.append((p2, m2, cli2, e2, config.reviewer_commands[p2]))
            return chosen
        except RuntimeError:
            pass

    p2 = sorted(remaining_pools)[0]
    m2, e2 = config.reviewer_models.get(p2, ("default-reviewer", "high"))
    chosen.append((p2, m2, config.resolve_cli_model(m2, e2, pool=p2), e2, config.reviewer_commands[p2]))
    return chosen


def _next_429_failover_reviewer(
    *,
    config: FactoryConfig | None,
    router: BanditRouter | None,
    quotas: dict[str, PoolQuotaSnapshot] | None,
    worker_pool: str | None,
    effort: str,
    tried: set[str],
) -> tuple[str, str, str, str, tuple[str, ...]] | None:
    """Pick the best non-cooled, non-exhausted fallback `(pool, model, cli_model, effort, argv)` on 429."""
    if config is None or not config.reviewer_commands:
        return None
    cooled = set(router.cooled_models()) if router is not None else set()
    non_ex = [
        p for p in config.reviewer_commands
        if not (quotas and p in quotas and quotas[p].exhausted)
    ]
    if not non_ex:
        return None
    ordered_pools = [p for p in non_ex if p != worker_pool] + [p for p in non_ex if p == worker_pool]

    cards_by_pool: dict[str, list[Any]] = {}
    for card in sorted(config.model_cards, key=lambda c: (-c.ceiling_tier, c.input_usd_per_mtok)):
        if card.ceiling_tier >= 2:
            cards_by_pool.setdefault(card.pool, []).append(card)

    for p in ordered_pools:
        def_m, def_e = config.reviewer_models.get(p, ("default-reviewer", effort))
        cand_models: list[tuple[str, str]] = [(def_m, effort if effort else def_e)]
        for c in cards_by_pool.get(p, ()):
            eff_use = effort if effort in c.supported_efforts else c.supported_efforts[-1]
            cand_models.append((c.model, eff_use))
        for m, eff_use in cand_models:
            key = f"{p}:{m}"
            if key in tried or key in cooled:
                continue
            return p, m, config.resolve_cli_model(m, eff_use, pool=p), eff_use, config.reviewer_commands[p]
    return None


def _invoke_one_cli_reviewer(
    *,
    selected: tuple[str, str, str, str, tuple[str, ...]],
    run_dir: Path,
    prompt_path: Path,
    worktree_path: Path,
    git_common: str,
    run_id: str,
    item_id: str,
    suffix: str = "",
    config: FactoryConfig | None = None,
    store: FactoryStore | None = None,
    router: BanditRouter | None = None,
    quotas: dict[str, PoolQuotaSnapshot] | None = None,
    worker_pool: str | None = None,
    now: float | None = None,
    _tried: set[str] | None = None,
    require_success: bool = False,
) -> tuple[str, str, str, str]:
    reviewer_pool, reviewer_model, cli_model, reviewer_effort, argv_template = selected
    tried = set(_tried) if _tried is not None else set()
    tried.add(f"{reviewer_pool}:{reviewer_model}")
    tag = f"_{reviewer_pool}{suffix}" if suffix or len(reviewer_pool) else ""
    result_path = run_dir / (f"review_result{tag}.txt" if tag else "review_result.txt")
    result_path.unlink(missing_ok=True)
    substitutions = {
        "worktree": str(worktree_path),
        "prompt_path": str(prompt_path),
        "result_path": str(result_path),
        "model": cli_model,
        "effort": reviewer_effort,
        "repo_git_dir": git_common,
        "run_id": run_id,
        "item": item_id,
    }
    # Legacy configured launchers called every read-only role a cold reviewer.
    # The task file owns its schema (plan, diagnosis, progress, or verdict).
    legacy_instruction = "Read the cold diff review prompt at {prompt_path} and respond with ONLY the single JSON verdict object."
    task_instruction = "Read the task prompt at {prompt_path} and follow its instructions. Return ONLY the JSON object matching the schema specified in that file."
    argv = [(task_instruction if part == legacy_instruction else part).format(**substitutions)
            for part in argv_template]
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
    if result_path.is_file() and result_path.stat().st_size > 0:
        raw_reply = result_path.read_text(encoding="utf-8", errors="replace")
    else:
        raw_reply = proc.stdout.decode("utf-8", errors="replace")
        if raw_reply:
            result_path.write_text(raw_reply, encoding="utf-8")
    if proc.stderr:
        (run_dir / f"review_stderr{tag}.txt").write_bytes(proc.stderr)
    stderr_text = proc.stderr.decode("utf-8", errors="replace") if proc.stderr else ""
    valid_json_reply = False
    if proc.returncode == 0 and raw_reply.strip():
        try:
            unwrapped_probe, _ = unwrap_cli_output_and_usage(
                raw_reply, pool=reviewer_pool, model=reviewer_model, cards=config.model_cards,
            )
            probe_text = unwrapped_probe.strip()
            try:
                parsed_probe = json.loads(probe_text)
            except ValueError:
                m_probe = _JSON_OBJECT_RE.search(probe_text)
                parsed_probe = json.loads(m_probe.group(0)) if m_probe else None
            valid_json_reply = isinstance(parsed_probe, dict) and bool(parsed_probe)
        except Exception:
            valid_json_reply = False
    combined_probe = f"{raw_reply}\n{stderr_text}"
    cooldown_s = None if valid_json_reply else parse_429_cooldown_seconds(combined_probe, now=now)
    if cooldown_s is not None:
        if store is not None:
            store.record_model_cooldown(reviewer_pool, reviewer_model, cooldown_s, now=now)
        if router is not None:
            router.mark_model_cooled_down(reviewer_pool, reviewer_model)
        result_path.unlink(missing_ok=True)
        nxt = _next_429_failover_reviewer(
            config=config,
            router=router,
            quotas=quotas,
            worker_pool=worker_pool,
            effort=reviewer_effort,
            tried=tried,
        )
        if nxt is not None:
            return _invoke_one_cli_reviewer(
                selected=nxt,
                run_dir=run_dir,
                prompt_path=prompt_path,
                worktree_path=worktree_path,
                git_common=git_common,
                run_id=run_id,
                item_id=item_id,
                suffix=suffix,
                config=config,
                store=store,
                router=router,
                quotas=quotas,
                worker_pool=worker_pool,
                now=now,
                _tried=tried,
                require_success=require_success,
            )
        if reviewer_pool == "claude" and reviewer_model != "opus" and "claude:opus" not in tried:
            return _invoke_one_cli_reviewer(
                selected=(reviewer_pool, "opus", "opus", reviewer_effort, argv_template),
                run_dir=run_dir,
                prompt_path=prompt_path,
                worktree_path=worktree_path,
                git_common=git_common,
                run_id=run_id,
                item_id=item_id,
                suffix=suffix,
                config=config,
                store=store,
                router=router,
                quotas=quotas,
                worker_pool=worker_pool,
                now=now,
                _tried=tried,
                require_success=require_success,
            )
        raise RuntimeError(
            f"cold adversarial reviewer ({reviewer_pool}:{reviewer_model}) hit model quota limit (429 usage_limit_reached)"
        )
    if require_success and proc.returncode != 0:
        raise RuntimeError(f"recovery role process failed with exit {proc.returncode}")
    if proc.returncode != 0 and not raw_reply.strip():
        stderr_tail = stderr_text[-300:]
        raise RuntimeError(
            f"cold adversarial reviewer ({reviewer_pool}:{reviewer_model}) failed rc={proc.returncode}: {stderr_tail}"
        )
    return reviewer_pool, reviewer_model, reviewer_effort, raw_reply


def should_pipe_prompt_on_stdin(argv_template: tuple[str, ...] | list[str]) -> bool:
    """Return False when CLI argv already reads `{prompt_path}` directly (avoids 2x prompt injection)."""
    has_prompt_path = any("{prompt_path}" in part for part in argv_template)
    reads_stdin_dash = any(part == "-" for part in argv_template)
    return reads_stdin_dash or not has_prompt_path


_VERSIONED_DIR_RE = re.compile(r"^(?P<prefix>.+)-v(?P<maj>\d+)-(?P<min>\d+)/(?P<rel>.+)$")
_WHOLE_FILE_DELETE_COMPACT_MIN_LINES = 40


def _compact_exact_renames(
    worktree_path: Path,
    base_sha: str,
    head_sha: str,
    unified_diff: str,
) -> str:
    """Replace 100%-identical file moves (R100, identical git blob SHA) with a 1-line move summary."""
    if not unified_diff or not base_sha or not head_sha:
        return unified_diff
    raw = subprocess.run(
        ["git", "-C", str(worktree_path), "diff", "--raw", "-z", "--find-renames=100%", "--no-abbrev", base_sha, head_sha],
        capture_output=True,
        check=False,
    )
    if raw.returncode != 0 or not raw.stdout:
        return unified_diff
    tokens = raw.stdout.split(b"\x00")
    exact_old: dict[str, tuple[str, str]] = {}
    exact_new: set[str] = set()
    i = 0
    while i < len(tokens):
        meta_b = tokens[i]
        i += 1
        if not meta_b.startswith(b":"):
            continue
        parts = meta_b[1:].decode("utf-8", errors="replace").split()
        if len(parts) < 5:
            continue
        old_blob, new_blob, status = parts[2], parts[3], parts[4]
        if status.startswith(("R", "C")):
            if i + 1 >= len(tokens):
                break
            old_p = tokens[i].decode("utf-8", errors="replace")
            new_p = tokens[i + 1].decode("utf-8", errors="replace")
            i += 2
            if status == "R100" and old_blob == new_blob and old_blob != "0" * len(old_blob):
                exact_old[old_p] = (new_p, old_blob)
                exact_new.add(new_p)
        else:
            i += 1
    if not exact_old:
        return unified_diff

    sections = re.split(r"(?m)(?=^diff --git )", unified_diff)
    out: list[str] = []
    emitted_moves: set[str] = set()
    for sec in sections:
        if not sec:
            continue
        m_hdr = re.match(r"^diff --git a/(\S+) b/(\S+)", sec)
        if not m_hdr:
            out.append(sec)
            continue
        old_p, new_p = m_hdr.group(1), m_hdr.group(2)
        head_probe = sec[:800]
        if old_p in exact_old and "deleted file mode " in head_probe:
            dst_p, blob = exact_old[old_p]
            if dst_p not in emitted_moves:
                emitted_moves.add(dst_p)
                out.append(
                    f"diff --git a/{old_p} b/{dst_p}\n"
                    f"similarity index 100%\n"
                    f"rename from {old_p}\n"
                    f"rename to {dst_p}\n"
                    f"[exact byte-identical move (R100, blob {blob[:12]}): 0 lines changed]\n"
                )
            continue
        if new_p in exact_new and "new file mode " in head_probe:
            if new_p not in emitted_moves:
                # Emit summary if addition appeared before deletion in diff order
                src_match = next(((o, b) for o, (d, b) in exact_old.items() if d == new_p), None)
                if src_match is not None:
                    src_p, blob = src_match
                    emitted_moves.add(new_p)
                    out.append(
                        f"diff --git a/{src_p} b/{new_p}\n"
                        f"similarity index 100%\n"
                        f"rename from {src_p}\n"
                        f"rename to {new_p}\n"
                        f"[exact byte-identical move (R100, blob {blob[:12]}): 0 lines changed]\n"
                    )
            continue
        out.append(sec)
    return "".join(out)


def _compact_whole_file_deletions(base_sha: str, unified_diff: str) -> str:
    """Summarize large whole-file deletions so raw '-' lines don't truncate modified caller files."""
    if not unified_diff or "deleted file mode " not in unified_diff:
        return unified_diff
    sections = re.split(r"(?m)(?=^diff --git )", unified_diff)
    out: list[str] = []
    short_base = (base_sha or "HEAD")[:12]
    for sec in sections:
        if not sec:
            continue
        head_probe = sec[:800]
        if "deleted file mode " not in head_probe or "\n+++ /dev/null\n" not in head_probe:
            out.append(sec)
            continue
        lines = sec.splitlines(keepends=True)
        del_count = sum(1 for ln in lines if ln.startswith("-") and not ln.startswith("---"))
        if del_count <= _WHOLE_FILE_DELETE_COMPACT_MIN_LINES:
            out.append(sec)
            continue
        m_hdr = re.match(r"^diff --git a/(\S+) b/\S+", sec)
        del_path = m_hdr.group(1) if m_hdr else "(unknown)"
        hdr_lines: list[str] = []
        for ln in lines:
            hdr_lines.append(ln)
            if ln.startswith("+++ /dev/null"):
                break
        hdr_lines.append(
            f"[whole file deleted: {del_count} lines omitted so modified caller files stay untruncated; "
            f"inspect original via `git show {short_base}:{del_path}`]\n"
        )
        out.append("".join(hdr_lines))
    return "".join(out)


def _compact_versioned_chord_diff(
    worktree_path: Path,
    base_sha: str,
    head_sha: str,
    unified_diff: str,
) -> str:
    """Replace raw '+' dumps of newly added versioned sibling copies (*-vX-Y/*) with delta vs predecessor."""
    if not unified_diff or "new file mode" not in unified_diff:
        return unified_diff
    import difflib

    sections = re.split(r"(?m)(?=^diff --git )", unified_diff)
    out: list[str] = []
    for sec in sections:
        if not sec:
            continue
        if "new file mode " not in sec[:400]:
            out.append(sec)
            continue
        m_hdr = re.match(r"^diff --git a/\S+ b/(\S+)", sec)
        if not m_hdr:
            out.append(sec)
            continue
        new_path = m_hdr.group(1)
        m_ver = _VERSIONED_DIR_RE.match(new_path)
        if not m_ver:
            out.append(sec)
            continue
        prefix = m_ver.group("prefix")
        maj = int(m_ver.group("maj"))
        minor = int(m_ver.group("min"))
        rel = m_ver.group("rel")
        candidates: list[str] = []
        if minor > 1:
            candidates.append(f"{prefix}-v{maj}-{minor - 1}/{rel}")
        candidates.append(f"{prefix}/{rel}")

        pred_path: str | None = None
        pred_text: str | None = None
        for cand in candidates:
            p = subprocess.run(
                ["git", "-C", str(worktree_path), "show", f"{base_sha}:{cand}"],
                capture_output=True,
                text=True,
                check=False,
            )
            if p.returncode == 0:
                pred_path = cand
                pred_text = p.stdout
                break
        if pred_path is None or pred_text is None:
            out.append(sec)
            continue

        new_proc = subprocess.run(
            ["git", "-C", str(worktree_path), "show", f"{head_sha}:{new_path}"],
            capture_output=True,
            text=True,
            check=False,
        )
        if new_proc.returncode != 0:
            out.append(sec)
            continue

        delta_lines = list(
            difflib.unified_diff(
                pred_text.splitlines(keepends=True),
                new_proc.stdout.splitlines(keepends=True),
                fromfile=f"a/{pred_path}",
                tofile=f"b/{new_path}",
                n=3,
            )
        )
        header = (
            f"diff --git a/{pred_path} b/{new_path}\n"
            f"# [Factory versioned-copy delta: new file {new_path} diffed against {pred_path} at {base_sha[:10]}]\n"
        )
        if not delta_lines:
            out.append(header + "# (byte-identical copy of predecessor)\n")
        else:
            out.append(header + "".join(delta_lines))
    return "".join(out)


def _review_parts(diff: str, limit: int) -> Iterator[tuple[int, str, str]]:
    """Partition raw patch text losslessly, retaining location across file/hunk splits."""
    start = 0
    file_header = hunk_header = ""
    while start < len(diff):
        end = min(start + limit, len(diff))
        if end < len(diff):
            newline = diff.rfind("\n", start, end)
            if newline >= start:
                end = newline + 1
        body = diff[start:end]
        yield start, file_header + "\n" + hunk_header, body
        for match in re.finditer(r"^(diff --git [^\n]*|@@ [^\n]*)", body, re.MULTILINE):
            header = match.group()
            if header.startswith("diff --git "):
                file_header, hunk_header = header, ""
            else:
                hunk_header = header
        start = end


def _large_review(files: int, raw_chars: int, review_chars: int) -> bool:
    return files >= LARGE_REVIEW_FLAG_FILES or max(raw_chars, review_chars) >= LARGE_REVIEW_FLAG_CHARS


def warn_large_review_diff(
    store: FactoryStore, item: str, run_id: str, stage: str, diff_sha256: str, *,
    files: int, raw_chars: int, review_chars: int, cap: int, truncated: bool, now: float | None = None,
) -> None:
    if not _large_review(files, raw_chars, review_chars):
        return
    tag = f"large_diff:{item}:{diff_sha256[:12]}"
    if any(tag in str(ev.get("detail") or "") for ev in store.list_inbox_events(unresolved_only=True)):
        return
    store.add_inbox_event(
        category="factory_plumbing",
        item=item,
        summary=(
            f"Large review diff ({files} files, {raw_chars:,} raw / {review_chars:,} review chars"
            + (", TRUNCATED" if truncated else "")
            + ") — risk of missed defects; consider splitting"
        ),
        detail=(
            f"{tag} run={run_id} stage={stage} files={files} "
            f"diff_chars={review_chars} raw_chars={raw_chars} cap={cap} truncated={truncated}"
        ),
        push_notify=False,
        now=now,
    )


def _part_receipt_state(reply: str, receipt: str) -> str:
    """Classify an approving part reply's attestation.

    "empty" means the reviewer sent the key but declined to attest; "missing" means
    the key is absent or malformed, so the reviewer can be asked once more.
    """
    evidence = None
    try:
        evidence = json.loads(reply)
    except ValueError:
        try:
            evidence = decode_reviewer_json(reply)
        except ValueError:
            evidence = None
    if not isinstance(evidence, dict):
        return "empty" if re.search(r'"reviewed_part"\s*:\s*(?:"\s*"|null\b|false\b)', reply) else "missing"
    if "reviewed_part" in evidence:
        value = evidence["reviewed_part"]
        if not value or (isinstance(value, str) and not value.strip()):
            return "empty"
    if evidence.get("verdict") == "approve" and evidence.get("reviewed_part") == receipt:
        return "ok"
    return "missing"


def build_cold_review_prompt(
    *,
    item: WorkItemRow,
    claude_md_text: str,
    diff_stat: str,
    unified_diff: str,
    review_stage: str = "diff_review",
    max_diff_chars: int = MAX_REVIEW_DIFF_CHARS,
    shared_memory_dir: Path | None = None,
    memory_index_text: str = "",
    worktree_path: Path | None = None,
    changed_paths: tuple[str, ...] = (),
    base_sha: str = "",
    head_sha: str = "",
    settled_out_of_bounds: list[dict[str, str]] | None = None,
    atomic_siblings: list[WorkItemRow] | tuple[WorkItemRow, ...] = (),
    downstream_slices: list[WorkItemRow] | tuple[WorkItemRow, ...] = (),
    proxy_decisions: list[dict[str, Any]] | tuple[dict[str, Any], ...] = (),
    receipt: str = "",
    require_split_rationale: bool = False,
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
    wt_header, clipped_diff = review_diff_context(
        unified_diff, worktree_path=worktree_path, changed_paths=changed_paths,
        base_sha=base_sha, head_sha=head_sha, max_diff_chars=max_diff_chars,
    )
    allowed = ", ".join(item.allowed_languages) if item.allowed_languages else "unrestricted"
    reason_enum = (
        '"none" | "workaround" | "overengineering" | "stub_or_mock" | '
        '"language_violation" | "unverified_claim" | "bug"'
    )

    template_name = "reviewer_design" if review_stage == "design_review" else "reviewer_diff"
    additional_fields = f', "reviewed_part": "{receipt}"' if receipt else ""
    if require_split_rationale:
        additional_fields += ', "split_recommendation": "<buildable cut or why the edits belong together>"'
        wt_header += "Advisory size warning. Explain the split recommendation for this review.\n"
    return render_prompt(
        template_name,
        reason_enum=reason_enum,
        receipt_field=additional_fields,
        review_stage=review_stage,
        allowed_languages=allowed,
        spec_sha256=item.spec_sha256 or "none",
        spec_block=spec_block.strip(),
        atomic_group_context=format_atomic_group_context(item, atomic_siblings)
        + format_downstream_dag_context(item, downstream_slices),
        out_of_bounds_ledger=format_proxy_decisions_context(proxy_decisions) + format_out_of_bounds_ledger(settled_out_of_bounds or []),
        design_section=design_section,
        claude_md_text=claude_md_text.strip(),
        memory_section=memory_section,
        worktree_header=wt_header,
        diff_stat=diff_stat.strip(),
        clipped_diff=clipped_diff,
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
    chair_fn: Callable[[str, WorkItemRow], str] | None = None,
    now: float | None = None,
    record_final_review: Callable[..., None] | None = None,
    record_final_chair: Callable[..., None] | None = None,
) -> ReviewOutcome:
    """Run mechanical diff checks + cold adversarial diff review and persist to SQLite."""
    if store.db_path.resolve() != config.state_db_path.resolve():
        raise RuntimeError(
            f"Factory bypass blocked: store.db_path ({store.db_path}) != canonical config.state_db_path "
            f"({config.state_db_path}). Run reviews exclusively via Dispatcher.tick()."
        )
    run = store.get_run(run_id)
    if reviewer_fn is None and config.reviewer_commands and run is None:
        raise RuntimeError(
            f"Factory bypass blocked: run_id {run_id!r} is not a Dispatcher-recorded run in {store.db_path}. "
            "Never invoke review_completed_run from ad-hoc scripts outside Dispatcher."
        )
    finish_review = record_final_review or store.record_review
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
        finish_review(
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

    base_sha, head_sha = subprocess.check_output(
        ["git", "-C", str(worktree_path), "rev-parse", f"{base_sha}^{{commit}}", f"{head_sha}^{{commit}}"],
        text=True,
    ).splitlines()
    if run and (run["item"] != item.item or run["base_sha"] not in (None, base_sha)
                or run["head_sha"] not in (None, head_sha)):
        raise RuntimeError("requested review revisions do not match the recorded run")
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
    if not changed_paths or not unified_diff:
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
        finish_review(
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
    del_proc = subprocess.run(
        ["git", "-C", str(worktree_path), "diff", "--name-only", "--diff-filter=D", "--no-renames", base_sha, head_sha],
        capture_output=True,
        text=True,
        check=False,
    )
    deleted_set = {p.strip() for p in del_proc.stdout.splitlines() if p.strip()} if del_proc.returncode == 0 else set()
    lang_reason, lang_errors = check_diff_against_sealed_languages(
        changed_paths,
        effective_langs,
        deleted_paths=deleted_set,
        spec_text=item.spec_text,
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
        finish_review(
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
        finish_review(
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

    # Layer 2b: Deterministic Python conciseness + Markdown link, anchor, line-range, and cited-path gate (<0.1s)
    t_cit0 = time.time()
    concise_errors = verify_design_conciseness(worktree_path, changed_paths) if review_stage == "design_review" else []
    if concise_errors:
        t_cit1 = time.time()
        notes = "Design conciseness gate refused wall-of-prose draft: " + "; ".join(concise_errors)
        store.record_phase_span(
            run_id=run_id,
            item=item.item,
            phase="citation_link_check",
            started_at=t_cit0,
            ended_at=t_cit1,
            detail="rejected:overengineering",
        )
        finish_review(
            run_id=run_id,
            item=item.item,
            stage=review_stage,
            reviewer_pool="mechanical",
            reviewer_model="design-conciseness-gate",
            spec_sha256=spec_sha,
            diff_sha256=diff_sha256,
            verdict="reject",
            rejection_reason="overengineering",
            notes=notes,
            duration_sec=t_cit1 - t0,
            now=now,
        )
        return ReviewOutcome(
            verdict="reject",
            rejection_reason="overengineering",
            notes=notes,
            reviewer_pool="mechanical",
            reviewer_model="design-conciseness-gate",
            diff_sha256=diff_sha256,
            changed_paths=changed_paths,
            duration_sec=t_cit1 - t0,
        )
    citation_errors = verify_changed_markdown_citations(worktree_path, changed_paths)
    t_cit1 = time.time()
    store.record_phase_span(
        run_id=run_id,
        item=item.item,
        phase="citation_link_check",
        started_at=t_cit0,
        ended_at=t_cit1,
        detail="rejected:unverified_claim" if citation_errors else "pass",
    )
    if citation_errors:
        notes = "Deterministic citation/link gate refused diff: " + "; ".join(citation_errors[:8])
        finish_review(
            run_id=run_id,
            item=item.item,
            stage=review_stage,
            reviewer_pool="mechanical",
            reviewer_model="citation-link-gate",
            spec_sha256=spec_sha,
            diff_sha256=diff_sha256,
            verdict="reject",
            rejection_reason="unverified_claim",
            notes=notes,
            duration_sec=t_cit1 - t0,
            now=now,
        )
        return ReviewOutcome(
            verdict="reject",
            rejection_reason="unverified_claim",
            notes=notes,
            reviewer_pool="mechanical",
            reviewer_model="citation-link-gate",
            diff_sha256=diff_sha256,
            changed_paths=changed_paths,
            duration_sec=t_cit1 - t0,
        )

    ext_quality_script = worktree_path / "dev" / "scripts" / "check-extended-quality.py"
    if review_stage == "diff_review" and ext_quality_script.is_file():
        from .worker import landing_capacity_blocked
        if landing_capacity_blocked(config, store):
            raise RuntimeError("Checkout filesystem is below the 50 GiB floor before extended quality check")
        t_eq0 = time.time()
        try:
            eq_proc = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    str(ext_quality_script),
                    "--repo",
                    str(worktree_path),
                    "--base",
                    base_sha,
                    "--head",
                    head_sha,
                ],
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            eq_rc = eq_proc.returncode
            eq_out = (eq_proc.stderr or eq_proc.stdout or "").strip()
        except (OSError, subprocess.SubprocessError) as exc:
            eq_rc = 0
            eq_out = f"skipped:{exc}"
        t_eq1 = time.time()
        store.record_phase_span(
            run_id=run_id,
            item=item.item,
            phase="extended_quality_gate",
            started_at=t_eq0,
            ended_at=t_eq1,
            detail=f"rejected:rc={eq_rc}" if eq_rc != 0 else "pass",
        )
        if eq_rc != 0:
            err_lines = [ln.strip() for ln in eq_out.splitlines() if ln.strip()][:8]
            notes = "Extended quality ratchet refused diff before cold review: " + "; ".join(err_lines)
            finish_review(
                run_id=run_id,
                item=item.item,
                stage=review_stage,
                reviewer_pool="mechanical",
                reviewer_model="extended-quality-gate",
                spec_sha256=spec_sha,
                diff_sha256=diff_sha256,
                verdict="reject",
                rejection_reason="overengineering",
                notes=notes,
                duration_sec=t_eq1 - t0,
                now=now,
            )
            return ReviewOutcome(
                verdict="reject",
                rejection_reason="overengineering",
                notes=notes,
                reviewer_pool="mechanical",
                reviewer_model="extended-quality-gate",
                diff_sha256=diff_sha256,
                changed_paths=changed_paths,
                duration_sec=t_eq1 - t0,
            )

    # Layer 3: Cold cross-vendor subtractive & runtime pre-screen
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
    settled_oob = store.settled_out_of_bounds_topics(item.item, spec_sha256=spec_sha)
    proxy_decs = store.list_proxy_decisions(item=item.item)
    all_items = store.list_items()
    atomic_sibs = (
        [s for s in all_items if s.atomic_group == item.atomic_group and s.item != item.item]
        if item.atomic_group
        else []
    )
    downstream_slices: list[WorkItemRow] = []
    frontier = {item.item}
    seen_down: set[str] = {item.item}
    while frontier and len(downstream_slices) < 10:
        next_frontier: set[str] = set()
        for cand in all_items:
            if cand.item in seen_down or cand.status in {"cancelled", "abandoned", "landed"}:
                continue
            if any(dep in frontier for dep in cand.depends_on):
                seen_down.add(cand.item)
                downstream_slices.append(cand)
                next_frontier.add(cand.item)
                if len(downstream_slices) >= 10:
                    break
        frontier = next_frontier
    chord_compacted = _compact_versioned_chord_diff(worktree_path, base_sha, head_sha, unified_diff)
    rename_compacted = (
        _compact_exact_renames(worktree_path, base_sha, head_sha, chord_compacted)
        if len(chord_compacted) > MAX_REVIEW_DIFF_CHARS
        else chord_compacted
    )
    review_diff = (
        _compact_whole_file_deletions(base_sha, rename_compacted)
        if len(rename_compacted) > MAX_REVIEW_DIFF_CHARS
        else rename_compacted
    )
    distinct_paths = len(set(changed_paths))
    warn_large_review_diff(
        store, item.item, run_id, review_stage, diff_sha256,
        files=distinct_paths, raw_chars=len(unified_diff), review_chars=len(review_diff),
        cap=MAX_REVIEW_DIFF_CHARS, truncated=len(review_diff) > MAX_REVIEW_DIFF_CHARS, now=now,
    )
    from .development_plans import review_context as development_review_context
    try:
        development_context = development_review_context(store, config, run_id)
    except ValueError as error:
        notes = str(error)
        finish_review(run_id=run_id, item=item.item, reviewer_pool="mechanical",
            reviewer_model="development-plan-gate", spec_sha256=spec_sha, diff_sha256=diff_sha256,
            verdict="reject", rejection_reason="unverified_claim", notes=notes, duration_sec=0, now=now)
        return ReviewOutcome(verdict="reject", rejection_reason="unverified_claim", notes=notes,
            reviewer_pool="mechanical", reviewer_model="development-plan-gate", diff_sha256=diff_sha256,
            changed_paths=changed_paths, duration_sec=0)
    prompt_args = dict(
        max_diff_chars=MAX_REVIEW_DIFF_CHARS,
        item=item,
        claude_md_text=claude_text,
        diff_stat=stat_proc.stdout,
        review_stage=review_stage,
        shared_memory_dir=config.shared_memory_dir,
        memory_index_text=mem_index_text,
        worktree_path=worktree_path,
        changed_paths=changed_paths,
        base_sha=base_sha,
        head_sha=head_sha,
        settled_out_of_bounds=settled_oob,
        atomic_siblings=atomic_sibs,
        downstream_slices=downstream_slices,
        proxy_decisions=proxy_decs,
    )

    from .retrospective_split import get_slice, slice_scope_context
    slice_context = slice_scope_context(store, item.item)
    large_review = _large_review(distinct_paths, len(unified_diff), len(review_diff))
    prompt = build_cold_review_prompt(
        unified_diff=review_diff, require_split_rationale=large_review, **prompt_args,
    ) + development_context + slice_context

    codex_sdir = config.pools["codex"].session_dir if "codex" in config.pools else None

    def _record_role_error(
        role_cls: str,
        sel: tuple[str, str, str, str, tuple[str, ...]],
        dur_s: float,
        exc: Exception,
    ) -> None:
        p_e, m_e, _cli_e, eff_e, _argv_e = sel
        store.record_role_arm_outcome(
            run_id=run_id,
            item=item.item,
            melody_class=role_cls,
            pool=p_e,
            model=m_e,
            effort=eff_e,
            succeeded=False,
            duration_sec=dur_s,
            detail=f"error:{type(exc).__name__}",
            now=now,
        )
        if router is not None:
            router.record_outcome(
                f"{role_cls}:{m_e}:{eff_e}:{p_e}",
                learning_eligible=store.run_in_active_learning_period(run_id),
                clean_land=False,
                wall_minutes=max(0.1, dur_s / 60.0),
            )

    def _invoke_tracked_reviewer(
        sel: tuple[str, str, str, str, tuple[str, ...]],
        *,
        r_dir: Path,
        p_path: Path,
        g_common: str,
        role_cls: str,
        suffix: str = "",
        in_worker_thread: bool = False,
    ) -> tuple[str, str, str, str, UsageMetrics, float]:
        t_arm0 = time.time()
        try:
            p_i, m_i, eff_i, raw_i = _invoke_one_cli_reviewer(
                selected=sel,
                run_dir=r_dir,
                prompt_path=p_path,
                worktree_path=worktree_path,
                git_common=g_common,
                run_id=run_id,
                item_id=item.item,
                suffix=suffix,
                config=config,
                store=None if in_worker_thread else store,
                router=router,
                quotas=quotas,
                worker_pool=worker_pool,
                now=now,
                # Partial verdict output cannot make a failed process authoritative.
                require_success=True,
            )
            dur_s = max(0.01, time.time() - t_arm0)
            unwrapped_i, usage_i = unwrap_cli_output_and_usage(
                raw_i,
                pool=p_i,
                model=m_i,
                cards=config.model_cards,
                codex_session_dir=codex_sdir,
                started_at=t_arm0,
            )
            return p_i, m_i, eff_i, unwrapped_i, usage_i, dur_s
        except (subprocess.TimeoutExpired, RuntimeError, ValueError, OSError) as exc:
            if not in_worker_thread:
                _record_role_error(role_cls, sel, max(0.01, time.time() - t_arm0), exc)
            raise

    reviewer_effort = "high"
    rev_usage = UsageMetrics()
    eval_entries: list[tuple[str, str, str, str, str, str, UsageMetrics, float]] = []

    if reviewer_fn is not None:
        reviewer_pool = "injected"
        reviewer_model = "injected-cold-reviewer"
        raw_reply = reviewer_fn(prompt, item, unified_diff)
        unwrapped_reply, rev_usage = unwrap_cli_output_and_usage(
            raw_reply,
            pool=reviewer_pool,
            model=reviewer_model,
            cards=config.model_cards,
        )
        verdict, reason, notes = parse_reviewer_json(unwrapped_reply, require_split_rationale=large_review)
        eval_entries.append((reviewer_pool, reviewer_model, reviewer_effort, verdict, reason, notes, rev_usage, 0.05))
    elif review_stage == "design_review" and len(config.reviewer_commands) >= 2:
        dual = select_dual_red_team_reviewers(
            config,
            worker_pool,
            router=router,
            quotas=quotas,
            review_stage=review_stage,
            round_number=round_number,
        )
        if not dual:
            raise RuntimeError("no cold adversarial reviewer configured")
        run_dir = config.effective_runs_dir / run_id
        run_dir.mkdir(parents=True, exist_ok=True)
        prompt_path = run_dir / "review_prompt.md"
        prompt_path.write_text(prompt, encoding="utf-8")
        git_common = subprocess.run(
            ["git", "-C", str(worktree_path), "rev-parse", "--path-format=absolute", "--git-common-dir"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()

        t_dual0 = time.time()
        review_errors: list[Exception] = []
        with ThreadPoolExecutor(max_workers=len(dual)) as ex:
            futs = [
                ex.submit(
                    _invoke_tracked_reviewer,
                    sel,
                    r_dir=run_dir,
                    p_path=prompt_path,
                    g_common=git_common,
                    role_cls=review_stage,
                    in_worker_thread=True,
                )
                for sel in dual
            ]
            results = []
            for sel_i, f_i in zip(dual, futs):
                try:
                    results.append(f_i.result())
                except (subprocess.TimeoutExpired, RuntimeError, ValueError, OSError) as exc:
                    _record_role_error(review_stage, sel_i, max(0.01, time.time() - t_dual0), exc)
                    review_errors.append(exc)
                    results.append(None)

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

        tot_in = tot_c = tot_out = 0
        tot_usd = 0.0
        for idx_r, result in enumerate(results):
            if result is None:
                continue
            r_pool, r_model, r_eff, r_unwrapped, u_i, dur_i = result
            try:
                v_i, r_i, n_i = parse_reviewer_json(r_unwrapped, require_split_rationale=large_review)
            except ValueError as exc:
                _record_role_error(review_stage, dual[idx_r], dur_i, exc)
                review_errors.append(exc)
                continue
            eval_entries.append((r_pool, r_model, r_eff, v_i, r_i, n_i, u_i, dur_i))
            tot_in += u_i.uncached_input_tokens
            tot_c += u_i.cached_tokens
            tot_out += u_i.output_tokens
            tot_usd += u_i.est_cost_usd
            # Persist individual per-arm review rows (without clobbering final item verdict) for live SQLite stats
            store.record_review(
                run_id=run_id,
                item=item.item,
                stage=review_stage,
                reviewer_pool=r_pool,
                reviewer_model=r_model,
                reviewer_effort=r_eff,
                spec_sha256=spec_sha,
                diff_sha256=diff_sha256,
                verdict=v_i,
                rejection_reason=r_i,
                notes=n_i,
                duration_sec=dur_i,
                input_tokens=u_i.uncached_input_tokens,
                cached_tokens=u_i.cached_tokens,
                output_tokens=u_i.output_tokens,
                est_cost_usd=u_i.est_cost_usd,
                update_item_verdict=False,
                now=now,
            )
            if router is not None and u_i.est_cost_usd > 0.0:
                router.record_outcome(
                    f"{review_stage}:{r_model}:{r_eff}:{r_pool}",
                    learning_eligible=store.run_in_active_learning_period(run_id),
                    clean_land=True,
                    zero_penalty=True,
                    wall_minutes=max(0.1, dur_i / 60.0),
                    cost_usd=u_i.est_cost_usd,
                )

        if review_errors:
            raise review_errors[0]

        rev_usage = UsageMetrics(tot_in, tot_c, tot_out, round(tot_usd, 6))
        rejections = [entry for entry in eval_entries if entry[3] != "approve"]
        reviewer_pool = "+".join(e[0] for e in eval_entries)
        reviewer_model = "+".join(e[1] for e in eval_entries)
        reviewer_effort = eval_entries[0][2]
        if rejections:
            verdict = "reject"
            reason = rejections[0][4]
            notes = " || ".join(f"[{e[0]}:{e[1]} -> {e[4]}] {e[5]}" for e in rejections)
        else:
            verdict = "approve"
            reason = "none"
            notes = " || ".join(f"[{e[0]}:{e[1]} PASS] {e[5]}" for e in eval_entries)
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
        run_dir = config.effective_runs_dir / run_id
        run_dir.mkdir(parents=True, exist_ok=True)
        prompt_path = run_dir / "review_prompt.md"
        prompt_path.write_text(prompt, encoding="utf-8")
        git_common = subprocess.run(
            ["git", "-C", str(worktree_path), "rev-parse", "--path-format=absolute", "--git-common-dir"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        reviewer_pool, reviewer_model, reviewer_effort, unwrapped_reply, rev_usage, dur_single = _invoke_tracked_reviewer(
            selected,
            r_dir=run_dir,
            p_path=prompt_path,
            g_common=git_common,
            role_cls=review_stage,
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
        try:
            verdict, reason, notes = parse_reviewer_json(unwrapped_reply, require_split_rationale=large_review)
        except ValueError as exc:
            _record_role_error(review_stage, selected, dur_single, exc)
            raise
        eval_entries.append((reviewer_pool, reviewer_model, reviewer_effort, verdict, reason, notes, rev_usage, dur_single))
        if router is not None and rev_usage.est_cost_usd > 0.0:
            router.record_outcome(
                f"{review_stage}:{reviewer_model}:{reviewer_effort}:{reviewer_pool}",
                learning_eligible=store.run_in_active_learning_period(run_id),
                clean_land=True,
                zero_penalty=True,
                wall_minutes=max(0.1, dur_single / 60.0),
                cost_usd=rev_usage.est_cost_usd,
            )

    rev_end = time.time()
    store.record_phase_span(
        run_id=run_id,
        item=item.item,
        phase="adversarial_review",
        started_at=rev_start,
        ended_at=rev_end,
        detail=f"{reviewer_pool}:{reviewer_model}:{verdict}:{reason}",
    )
    escalated_q: str | None = None
    escalated_rec: str | None = None

    # Layer 4: Review Chair (Scope & Altitude Arbiter) — runs ONLY when >= 1 cold reviewer rejected
    should_run_chair = verdict == "reject" and (chair_fn is not None or (reviewer_fn is None and bool(config.reviewer_commands)))
    if should_run_chair:
        chair_t0 = time.time()
        rej_entries = [e for e in eval_entries if e[3] != "approve"]
        rej_tuples = [(e[0], e[1], e[4], e[5]) for e in rej_entries]

        chair_prompt = build_chair_prompt(
            item=item,
            review_stage=review_stage,
            claude_md_text=claude_text,
            memory_index_text=mem_index_text,
            diff_stat=stat_proc.stdout,
            unified_diff=review_diff,
            worktree_path=worktree_path,
            changed_paths=changed_paths,
            base_sha=base_sha,
            head_sha=head_sha,
            settled_out_of_bounds=settled_oob,
            reviewer_rejections=rej_tuples,
            atomic_siblings=atomic_sibs,
            downstream_slices=downstream_slices,
            proxy_decisions=proxy_decs,
        ) + slice_context
        chair_decision: ChairDecision | None = None
        chair_usage = UsageMetrics()
        if chair_fn is not None:
            raw_chair = chair_fn(chair_prompt, item)
            unwrapped_chair, chair_usage = unwrap_cli_output_and_usage(
                raw_chair,
                pool="injected-chair",
                model="chair",
                cards=config.model_cards,
            )
            chair_decision = parse_chair_json(
                unwrapped_chair,
                chair_pool="injected-chair",
                chair_model="chair",
                chair_effort="high",
                fallback_reason=reason,
            )
        else:
            chair_sel = select_chair_reviewer(
                config,
                router=router,
                quotas=quotas,
                round_number=round_number,
            )
            if chair_sel is not None:
                run_dir = config.effective_runs_dir / run_id
                run_dir.mkdir(parents=True, exist_ok=True)
                chair_prompt_path = run_dir / "chair_prompt.md"
                chair_prompt_path.write_text(chair_prompt, encoding="utf-8")
                git_common = subprocess.run(
                    ["git", "-C", str(worktree_path), "rev-parse", "--path-format=absolute", "--git-common-dir"],
                    capture_output=True,
                    text=True,
                    check=True,
                ).stdout.strip()
                c_pool, c_model, c_eff, unwrapped_chair, chair_usage, dur_chair = _invoke_tracked_reviewer(
                    chair_sel,
                    r_dir=run_dir,
                    p_path=chair_prompt_path,
                    g_common=git_common,
                    role_cls="review_chair",
                    suffix="_chair",
                )
                try:
                    chair_decision = parse_chair_json(
                        unwrapped_chair,
                        chair_pool=c_pool,
                        chair_model=c_model,
                        chair_effort=c_eff,
                        fallback_reason=reason,
                    )
                except ValueError as exc:
                    _record_role_error("review_chair", chair_sel, dur_chair, exc)
                    raise
                if router is not None and chair_usage.est_cost_usd > 0.0:
                    router.record_outcome(
                        f"review_chair:{c_model}:{c_eff}:{c_pool}",
                        learning_eligible=store.run_in_active_learning_period(run_id),
                        clean_land=True,
                        zero_penalty=True,
                        wall_minutes=max(0.1, dur_chair / 60.0),
                        cost_usd=chair_usage.est_cost_usd,
                    )

        if chair_decision is not None:
            chair_t1 = time.time()
            store.record_phase_span(
                run_id=run_id,
                item=item.item,
                phase="review_chair",
                started_at=chair_t0,
                ended_at=chair_t1,
                detail=f"{chair_decision.chair_pool}:{chair_decision.chair_model}:{chair_decision.final_verdict}"
                f"(+{len(chair_decision.upheld)}/-{len(chair_decision.out_of_bounds)})",
            )
            (record_final_chair or store.record_chair_ruling)(
                run_id=run_id,
                item=item.item,
                stage=review_stage,
                spec_sha256=spec_sha,
                chair_pool=chair_decision.chair_pool,
                chair_model=chair_decision.chair_model,
                chair_effort=chair_decision.chair_effort,
                final_verdict=chair_decision.final_verdict,
                rejection_reason=chair_decision.rejection_reason,
                upheld=[{"finding": u.finding, "directive": u.directive} for u in chair_decision.upheld],
                out_of_bounds=[
                    {"topic": o.topic, "finding": o.finding, "why_out_of_bounds": o.why_out_of_bounds}
                    for o in chair_decision.out_of_bounds
                ],
                escalate_question=chair_decision.escalation.question_for_doug if chair_decision.escalation else None,
                escalate_recommendation=chair_decision.escalation.recommendation if chair_decision.escalation else None,
                chair_summary=chair_decision.summary,
                duration_sec=chair_t1 - chair_t0,
                input_tokens=chair_usage.uncached_input_tokens,
                cached_tokens=chair_usage.cached_tokens,
                output_tokens=chair_usage.output_tokens,
                est_cost_usd=chair_usage.est_cost_usd,
                now=now,
            )
            # Closed-loop feedback onto Cold Reviewers from Chair ruling:
            #   - If Chair overruled 100% of findings (`approve`), penalize the weed-chasing reviewer arm(s).
            #   - If Chair upheld >= 1 finding, reward the rejecting reviewer arm(s).
            reviewer_upheld = chair_decision.final_verdict != "approve"
            for rp_i, rm_i, reff_i, _rv_i, _rr_i, _rn_i, ru_i, rdur_i in rej_entries:
                if rp_i in {"injected", "mechanical"}:
                    continue
                store.record_role_arm_outcome(
                    run_id=run_id,
                    item=item.item,
                    melody_class=review_stage,
                    pool=rp_i,
                    model=rm_i,
                    effort=reff_i,
                    succeeded=reviewer_upheld,
                    duration_sec=rdur_i,
                    input_tokens=ru_i.uncached_input_tokens,
                    cached_tokens=ru_i.cached_tokens,
                    output_tokens=ru_i.output_tokens,
                    est_cost_usd=ru_i.est_cost_usd,
                    detail="chair_upheld" if reviewer_upheld else "chair_overruled_out_of_bounds",
                    now=now,
                )
                if router is not None:
                    router.record_outcome(
                        f"{review_stage}:{rm_i}:{reff_i}:{rp_i}",
                        learning_eligible=store.run_in_active_learning_period(run_id),
                        clean_land=reviewer_upheld,
                        wall_minutes=max(0.1, rdur_i / 60.0),
                        cost_usd=ru_i.est_cost_usd if ru_i.est_cost_usd > 0 else None,
                    )

            if chair_decision.final_verdict == "approve":
                verdict = "approve"
                reason = "none"
                oob_topics = ", ".join(o.topic for o in chair_decision.out_of_bounds[:6])
                notes = f"[Chair {chair_decision.chair_pool}:{chair_decision.chair_model} APPROVED — ruled {len(chair_decision.out_of_bounds)} finding(s) out of bounds ({oob_topics})] {chair_decision.summary}"
            elif chair_decision.final_verdict == "escalate" and chair_decision.escalation is not None:
                verdict = "reject"
                reason = chair_decision.rejection_reason
                escalated_q = chair_decision.escalation.question_for_doug
                escalated_rec = chair_decision.escalation.recommendation
                notes = f"[Chair Escalation to Doug] {escalated_q} (Recommendation: {escalated_rec})"
            else:
                verdict = "reject"
                reason = chair_decision.rejection_reason
                directives = "; ".join(f"({i}) {u.directive}" for i, u in enumerate(chair_decision.upheld, 1))
                notes = f"[Chair Upheld ({len(chair_decision.upheld)} in-bounds, {len(chair_decision.out_of_bounds)} ruled out of bounds)] {directives}"

    # A compacted overview (including a Chair ruling) cannot attest to omitted bodies.
    # Git-SHA-verified byte-identical moves/copies (`rename_compacted`) omit zero changed lines,
    # so only require chunked part review when substantive hunks were omitted, truncated, or spot-checked.
    split_slice = get_slice(store, item.item) is not None
    needs_part_review = (
        split_slice
        or review_diff != rename_compacted
        or len(review_diff) > MAX_REVIEW_DIFF_CHARS
        or any(_SPOT_CHECK_RE.search(entry[5]) for entry in eval_entries)
    )
    plumbing_failure: str | None = None
    if verdict == "approve" and needs_part_review:
        if reviewer_fn is None:
            part_reviewer = select_cross_vendor_reviewer(
                config, worker_pool, router=router, quotas=quotas, review_stage=review_stage,
                round_number=round_number,
            )
            if part_reviewer is None:
                raise RuntimeError("no independent reviewer for omitted changes")

        def _ask_part(part_prompt: str, body: str, label: str) -> tuple[str, str, str, str, UsageMetrics, float]:
            if reviewer_fn is None:
                part_path = run_dir / f"review_{label}.md"
                part_path.write_text(part_prompt, encoding="utf-8")
                return _invoke_tracked_reviewer(
                    part_reviewer, r_dir=run_dir, p_path=part_path, g_common=git_common,
                    role_cls=review_stage, suffix=f"_{label}", in_worker_thread=True,
                )
            started = time.monotonic()
            reply, usage = unwrap_cli_output_and_usage(
                reviewer_fn(part_prompt, item, body), pool=reviewer_pool, model=reviewer_model,
                cards=config.model_cards,
            )
            return reviewer_pool, reviewer_model, reviewer_effort, reply, usage, time.monotonic() - started

        part_diff = unified_diff if split_slice else rename_compacted
        parts = list(enumerate(_review_parts(part_diff, min(REVIEW_PART_CHARS, MAX_REVIEW_DIFF_CHARS)), 1))
        batch_size = 4 if reviewer_fn is None else 1

        def _eval_part(
            index: int, offset: int, location: str, body: str,
        ) -> tuple[int, int, str, str, str, str, str, str, str, str, UsageMetrics, float, str | None]:
            receipt = hashlib.sha256(f"{base_sha}:{head_sha}:{offset}:".encode() + body.encode()).hexdigest()
            part_prompt = build_cold_review_prompt(
                unified_diff=body, receipt=receipt, **prompt_args
            ) + development_context + slice_context + (
                f"\nRaw patch part {index}, character offset {offset}. Preceding file/hunk: {location}\n"
                "Review every change in this part, including deleted lines. `reviewed_part` is a required key "
                "of the verdict JSON schema above: copy its value only after inspecting the entire part. "
                'If you only sampled it, set it to "".'
            )
            pool, model, effort, reply, usage, duration = _ask_part(part_prompt, body, f"part_{index}")
            part_verdict, part_reason, part_notes = parse_reviewer_json(reply)
            state = _part_receipt_state(reply, receipt) if part_verdict == "approve" else "ok"
            if state == "missing" and not _SPOT_CHECK_RE.search(part_notes):
                # The CLI reviewers are stateless, so re-run this part once with the same selection.
                pool, model, effort, reply, again, again_duration = _ask_part(
                    part_prompt + "\nYour previous reply for this part omitted or garbled `reviewed_part`. "
                    "Review the part again and respond with ONLY the JSON object, including that key.",
                    body, f"part_{index}_reask",
                )
                usage = UsageMetrics(
                    usage.uncached_input_tokens + again.uncached_input_tokens,
                    usage.cached_tokens + again.cached_tokens,
                    usage.output_tokens + again.output_tokens,
                    round(usage.est_cost_usd + again.est_cost_usd, 6),
                )
                duration += again_duration
                part_verdict, part_reason, part_notes = parse_reviewer_json(reply)
                state = _part_receipt_state(reply, receipt) if part_verdict == "approve" else "ok"
            tag = ""
            part_plumbing: str | None = None
            spot_checked = bool(_SPOT_CHECK_RE.search(part_notes))
            if part_verdict == "approve" and (state != "ok" or spot_checked):
                part_verdict, part_reason = "reject", "unverified_claim"
                part_notes = (
                    f"[gate rewrote reviewer approve -> reject] Incomplete independent review of part {index}: "
                    f"{part_notes}"
                )
                if state == "missing" and not spot_checked:
                    part_plumbing = REVIEW_RECEIPT_MISSING
                    tag = f"[{part_plumbing}] "
            return (
                index, offset, receipt, pool, model, effort,
                part_verdict, part_reason, part_notes, tag, usage, duration, part_plumbing,
            )

        rejected_part = False
        for batch_start in range(0, len(parts), batch_size):
            batch = parts[batch_start : batch_start + batch_size]
            if len(batch) > 1:
                with ThreadPoolExecutor(max_workers=len(batch)) as pool_exec:
                    batch_results = list(
                        pool_exec.map(lambda p: _eval_part(p[0], p[1][0], p[1][1], p[1][2]), batch)
                    )
            else:
                idx0, (off0, loc0, body0) = batch[0]
                batch_results = [_eval_part(idx0, off0, loc0, body0)]
            for (
                index, offset, receipt, pool, model, effort,
                part_verdict, part_reason, part_notes, tag, usage, duration, part_plumbing,
            ) in batch_results:
                store.record_review(
                    run_id=run_id, item=item.item, stage=review_stage, reviewer_pool=pool, reviewer_model=model,
                    reviewer_effort=effort, spec_sha256=spec_sha, diff_sha256=receipt, verdict=part_verdict,
                    rejection_reason=part_reason, notes=f"{tag}Part {index} at {offset}: {part_notes}",
                    duration_sec=duration,
                    input_tokens=usage.uncached_input_tokens, cached_tokens=usage.cached_tokens,
                    output_tokens=usage.output_tokens, est_cost_usd=usage.est_cost_usd, update_item_verdict=False, now=now,
                )
                if part_verdict != "approve" and not rejected_part:
                    verdict, reason, notes = part_verdict, part_reason, tag + part_notes
                    plumbing_failure = part_plumbing
                    rejected_part = True
            if rejected_part:
                break
        if not rejected_part and parts:
            notes = f"{notes} | Independent reviewers approved all {len(parts)} raw patch parts."

    if verdict == "approve":
        current_head = subprocess.check_output(["git", "-C", str(worktree_path), "rev-parse", "HEAD"], text=True)
        dirty = subprocess.check_output(["git", "-C", str(worktree_path), "status", "--porcelain"])
        if current_head.strip() != head_sha or dirty:
            raise RuntimeError("candidate changed during independent review")

    final_end = time.time()
    finish_review(
        run_id=run_id,
        item=item.item,
        stage=review_stage,
        reviewer_pool=reviewer_pool,
        reviewer_model=reviewer_model,
        reviewer_effort=reviewer_effort,
        spec_sha256=spec_sha,
        diff_sha256=diff_sha256,
        review_base_sha=base_sha,
        review_head_sha=head_sha,
        verdict=verdict,
        rejection_reason=reason,
        notes=notes,
        duration_sec=final_end - t0,
        input_tokens=rev_usage.uncached_input_tokens,
        cached_tokens=rev_usage.cached_tokens,
        output_tokens=rev_usage.output_tokens,
        est_cost_usd=rev_usage.est_cost_usd,
        update_item_verdict=plumbing_failure is None,
        now=now,
    )
    return ReviewOutcome(
        plumbing_failure=plumbing_failure,
        verdict=verdict,
        rejection_reason=reason,
        notes=notes,
        reviewer_pool=reviewer_pool,
        reviewer_model=reviewer_model,
        diff_sha256=diff_sha256,
        changed_paths=changed_paths,
        duration_sec=final_end - t0,
        escalated_question=escalated_q,
        escalated_recommendation=escalated_rec,
    )
