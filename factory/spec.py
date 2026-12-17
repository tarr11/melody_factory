"""Approved Acceptance Spec & Design validation, Melody task classifier, and diff gates (#4, #9).

Enforces:
- 15-25 non-empty lines for an Approved Acceptance Spec.
- Required sections/fields: item, plain-English user outcome, explicit non-goals,
  concrete .score/CLI sketch, and allowed_languages subset.
- Mechanical Score purity: specs naming 'score' in allowed_languages cannot mix
  'rust', 'python', 'shell', 'web', or 'sql' (only {'score'} or {'score', 'docs'}),
  forcing missing Score constructs onto the zero-penalty SCORE_GAP (exit 42) path.
- Concrete Melody task classification (`classify_melody_task`) across design, design_review,
  build, diff_review, and diagnosis — including demoting build tier when an approved design
  already resolves the exact target files and symbols.
- Sealed SQLite diff enforcement: validates git diff paths against SQLite's pre-dispatch
  allowed_languages and forbids workers from touching docs/plan-reviews/.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
from pathlib import Path, PurePosixPath
import re

from .bandit import MELODY_CLASS_SET, STRONGEST, task_level

ALLOWED_LANGUAGE_TOKENS: frozenset[str] = frozenset(
    {"score", "rust", "python", "shell", "web", "sql", "docs"}
)
SCORE_INCOMPATIBLE_LANGUAGES: frozenset[str] = frozenset(
    {"rust", "python", "shell", "web", "sql"}
)
MIN_SPEC_LINES = 6
MAX_SPEC_LINES = 60
DESIGN_MAX_NON_EMPTY_LINES = 160
DESIGN_MAX_BYTES = 24_000

_ITEM_RE = re.compile(r"^item:\s*([A-Za-z0-9._-]+)\s*$", re.MULTILINE)
_LANG_RE = re.compile(r"^allowed_languages:\s*(.+)$", re.MULTILINE)
_CLASS_RE = re.compile(r"^melody_class:\s*([a-z0-9_]+)\s*$", re.MULTILINE)
_OUTCOME_RE = re.compile(r"(?im)^(?:#+\s*outcome|outcome:)")
_NON_GOALS_RE = re.compile(r"(?im)^(?:#+\s*non-goals|non-goals:)")
_SKETCH_RE = re.compile(r"(?im)^(?:#+\s*sketch|sketch:|```)")
_PACKAGING_BIN_RE = re.compile(r"packaging/[^/]+/bin/.+")
_TEMPLATE_PATH_RE = re.compile(r"dev/coordination/codex/[^/]+-template\.md")

_OWNER_REF_RE = re.compile(
    r"\b(?:open/control/[A-Za-z0-9_-]+|open/[A-Za-z0-9_-]+|demos/[A-Za-z0-9_-]+|dev/[A-Za-z0-9_-]+)\b"
)
_EXPLICIT_FILE_RE = re.compile(r"\b[A-Za-z0-9_./-]+\.(?:rs|py|sh|score)\b")
_CONCRETE_SYMBOL_RE = re.compile(r"\b(?:pub\s+)?(?:fn|struct|enum|trait|def|class)\s+[A-Za-z_][A-Za-z0-9_]*")
_ARCH_DESIGN_RE = re.compile(
    r"(?i)\b(?:gate[- ]?1|durable\s+format|crash\s+recovery|relational_dataflow_k3|scde1|"
    r"strict[- ]serializable|canonical\s+grammar|reuse\s+analysis|wire\s+protocol)\b"
)
_CORE_SYSTEMS_RE = re.compile(
    r"(?i)(?:relational_dataflow_k3|melody-score/src/canonical|\bscde1\b|"
    r"\brecovery\b|\bcrash\s+enumeration\b|\bjepsen\b|\bconsensus\b|\bwal\b)"
)
_SCORE_STATEFUL_RE = re.compile(
    r"\b(?:model|workflow|reaction|schedule|intent|feed|unique)\b|\bfn\s+[A-Za-z_]"
)
_MECHANICAL_RE = re.compile(
    r"(?i)\b(?:rename|baseline\s+sync|manifest\s+sync|format\s+sweep|plan[- ]row|flag\s+wiring|boilerplate)\b"
)

_INSTRUCTION_EXACT_PATHS: frozenset[str] = frozenset(
    {
        "CLAUDE.md",
        "AGENTS.md",
        "docs/codex-claude-parity.md",
        "docs/agent-routing.md",
        "dev/coordination/codex/impl-common.md",
    }
)
_PLAN_METADATA_EXACT_PATHS: frozenset[str] = frozenset(
    {
        "docs/application-platform-delivery.md",
        "docs/application-platform-debt.md",
        "docs/release-obligations.json",
        "docs/old-test-inventory.json",
    }
)


class SpecValidationError(ValueError):
    """Raised when an Acceptance Spec violates structure, length, or integrity rules."""


@dataclass(frozen=True)
class AcceptanceSpec:
    item: str
    raw_text: str
    allowed_languages: tuple[str, ...]
    line_count: int
    spec_sha256: str
    approved_by: str | None = None
    melody_class: str = "single_module_rust"

    @property
    def is_approved(self) -> bool:
        return bool(self.approved_by and self.approved_by.strip())


def compute_spec_sha256(raw_text: str) -> str:
    canonical = raw_text.replace("\r\n", "\n").strip() + "\n"
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def canonicalize_spec_text(raw_text: str) -> str:
    return raw_text.replace("\r\n", "\n").strip() + "\n"


def extract_referenced_owners(text: str) -> set[str]:
    return {m.group(0) for m in _OWNER_REF_RE.finditer(text or "")}


def summarize_diff_footprint(changed_paths: list[str] | tuple[str, ...]) -> tuple[int, int]:
    """Return `(changed_files_count, changed_crates_count)` ignoring plan/review metadata."""
    code_files: set[str] = set()
    owners: set[str] = set()
    for raw in changed_paths:
        path = raw.strip()
        if not path or path.startswith(("docs/plan-reviews/", "docs/plan-updates/", "docs/release-plan-assessments/")):
            continue
        if path in _PLAN_METADATA_EXACT_PATHS:
            continue
        code_files.add(path)
        parts = PurePosixPath(path).parts
        if len(parts) >= 3 and parts[0] == "open" and parts[1] == "control":
            owners.add(f"open/control/{parts[2]}")
        elif len(parts) >= 2 and parts[0] in {"open", "demos", "dev"}:
            owners.add(f"{parts[0]}/{parts[1]}")
        elif parts:
            owners.add(parts[0])
    return len(code_files), len(owners)


def _strip_non_goals(text: str) -> str:
    """Remove `## Non-goals` / `Non-goals:` sections so negated exclusions do not trigger upward escalation."""
    out_lines: list[str] = []
    in_non_goals = False
    for line in (text or "").splitlines():
        if _NON_GOALS_RE.match(line):
            in_non_goals = True
            continue
        if in_non_goals and re.match(r"^(?:#+\s+\S|[A-Za-z][A-Za-z0-9_-]*:)", line):
            in_non_goals = False
        if not in_non_goals:
            out_lines.append(line)
    return "\n".join(out_lines)


_ARCH_BOUNDARY_RE = re.compile(
    r"(?i)\b(?:reverse dependenc(?:y|ies)|dependency (?:cycles?|inversion)|"
    r"compiler invariants?|architectural (?:boundar(?:y|ies)|refactor|design))\b"
)


def work_level(task_class: str, *, title: str = "", spec_text: str = "", design_text: str = "") -> int:
    """A reporting class such as cross-crate plumbing can hide architectural work."""
    level = task_level(task_class)
    if level == STRONGEST:
        return level
    scope = "\n".join((title, _strip_non_goals(spec_text), _strip_non_goals(design_text)))
    if _ARCH_DESIGN_RE.search(scope) or _ARCH_BOUNDARY_RE.search(scope):
        return STRONGEST
    return level


def classify_melody_task(
    *,
    spec_text: str | None = None,
    design_text: str | None = None,
    allowed_languages: tuple[str, ...] | list[str] = (),
    stage: str = "build",
    title: str = "",
) -> str:
    """Deterministic pinned rubric mapping (stage, design, spec, allowed_languages) -> melody_class."""
    clean_stage = (stage or "build").strip().lower()
    if clean_stage == "design_review":
        return "design_review"
    if clean_stage == "diff_review":
        return "diff_review"
    if clean_stage == "diagnosis":
        return "diagnosis"

    positive_spec = _strip_non_goals(spec_text or "")
    positive_design = _strip_non_goals(design_text or "")
    combined = "\n".join(part for part in (title, positive_design, positive_spec) if part).strip()

    if clean_stage == "design":
        if _ARCH_DESIGN_RE.search(combined):
            return "architectural_design"
        return "scoped_spec_draft"

    # Explicit `melody_class:` override in spec or design wins when valid
    for src in (spec_text or "", design_text or ""):
        m = _CLASS_RE.search(src)
        if m and m.group(1) in MELODY_CLASS_SET:
            return m.group(1)

    langs = set(allowed_languages)
    if not langs and spec_text:
        lm = _LANG_RE.search(spec_text)
        if lm:
            langs = {p.strip() for p in lm.group(1).split(",") if p.strip()}

    # 1. Pure Score work splits into UI/view/routes vs stateful model/workflow/fn
    if "score" in langs:
        if _SCORE_STATEFUL_RE.search(combined):
            return "score_workflow"
        return "score_ui"

    owners = extract_referenced_owners(combined)
    has_core_systems = bool(_CORE_SYSTEMS_RE.search(combined))

    # 2. Docs-only or mechanical sync with <=1 owner and no core-systems invariant work
    if langs == {"docs"} or (not has_core_systems and len(owners) <= 1 and _MECHANICAL_RE.search(combined)):
        return "mechanical_sync"

    # 3. Approved design that already pins down exact target files & concrete symbols demotes
    #    the build step so Cargo loops run on single_module_rust / cross_crate_plumbing.
    design_body = (design_text or "").strip()
    design_resolves_targets = (
        bool(design_body)
        and bool(_EXPLICIT_FILE_RE.search(design_body))
        and bool(_CONCRETE_SYMBOL_RE.search(design_body))
        and "unknown root cause" not in design_body.lower()
    )
    if design_resolves_targets:
        return "cross_crate_plumbing" if len(owners) >= 2 else "single_module_rust"

    # 4. Unresolved core compiler / K3 / recovery invariants
    if has_core_systems:
        return "compiler_k3_core"

    # 5. Multi-crate vs single-owner module/test
    if len(owners) >= 2:
        return "cross_crate_plumbing"
    return "single_module_rust"


def validate_acceptance_spec(
    raw_text: str,
    *,
    approved_by: str | None = None,
    design_text: str | None = None,
    min_lines: int = MIN_SPEC_LINES,
    max_lines: int = MAX_SPEC_LINES,
) -> AcceptanceSpec:
    canonical = canonicalize_spec_text(raw_text)
    non_empty_lines = [line for line in canonical.splitlines() if line.strip()]
    line_count = len(non_empty_lines)
    if not (min_lines <= line_count <= max_lines):
        raise SpecValidationError(
            f"Acceptance Spec must have {min_lines}-{max_lines} non-empty lines (got {line_count})"
        )

    item_match = _ITEM_RE.search(canonical)
    if not item_match:
        raise SpecValidationError("Acceptance Spec missing 'item: <ID>' line")
    item = item_match.group(1)

    lang_match = _LANG_RE.search(canonical)
    if not lang_match:
        raise SpecValidationError("Acceptance Spec missing 'allowed_languages: ...' line")
    langs = tuple(sorted({part.strip() for part in lang_match.group(1).split(",") if part.strip()}))
    if not langs:
        raise SpecValidationError("Acceptance Spec has empty allowed_languages")
    unknown = [tok for tok in langs if tok not in ALLOWED_LANGUAGE_TOKENS]
    if unknown:
        raise SpecValidationError(
            f"Acceptance Spec has unknown allowed_languages {unknown}; "
            f"expected subset of {sorted(ALLOWED_LANGUAGE_TOKENS)}"
        )
    # Cross-layer specs (e.g. removing a field across score + rust + python + shell) are allowed when
    # explicitly declared in the approved spec; `check_diff_against_sealed_languages` still strictly blocks
    # any undeclared language edits.

    cls_match = _CLASS_RE.search(canonical)
    if cls_match and cls_match.group(1) not in MELODY_CLASS_SET:
        raise SpecValidationError(
            f"Acceptance Spec has unknown melody_class {cls_match.group(1)!r}; "
            f"expected one of {sorted(MELODY_CLASS_SET)}"
        )

    if not _OUTCOME_RE.search(canonical):
        raise SpecValidationError("Acceptance Spec missing plain-English 'Outcome:' section")
    if not _NON_GOALS_RE.search(canonical):
        raise SpecValidationError("Acceptance Spec missing explicit 'Non-goals:' section")
    if not _SKETCH_RE.search(canonical):
        raise SpecValidationError("Acceptance Spec missing concrete '.score/CLI Sketch:' section")

    melody_cls = classify_melody_task(
        spec_text=canonical,
        design_text=design_text,
        allowed_languages=langs,
        stage="build",
    )

    return AcceptanceSpec(
        item=item,
        raw_text=canonical,
        allowed_languages=langs,
        line_count=line_count,
        spec_sha256=compute_spec_sha256(canonical),
        approved_by=approved_by.strip() if approved_by and approved_by.strip() else None,
        melody_class=melody_cls,
    )


def classify_repo_path_languages(path: str) -> set[str] | None:
    """Classify a repo-relative path into check-plan-reviews language tokens (None = plan metadata)."""
    if (
        path.startswith(("docs/plan-updates/", "docs/release-plan-assessments/"))
        or path in _PLAN_METADATA_EXACT_PATHS
    ):
        return None
    name = Path(path).name
    if path.endswith(".score") or name in {"score-package.json", "score-package.lock"}:
        return {"score"}
    if (
        path.endswith((".rs", ".rs.txt"))
        or name in {"Cargo.toml", "Cargo.lock", "clippy.toml"}
        or path.startswith((".cargo/", "rust-toolchain"))
        or path in {"dev/scripts/code-quality-baseline.json", ".config/nextest.toml"}
    ):
        return {"rust"}
    if path.endswith(".py"):
        return {"python"}
    if (
        path.endswith((".sh", ".bash", ".service", ".timer", ".socket", ".target"))
        or path.startswith((".githooks/", "dev/hooks/"))
        or bool(_PACKAGING_BIN_RE.fullmatch(path))
    ):
        return {"shell"}
    if path.endswith((".js", ".mjs", ".cjs", ".ts", ".tsx", ".css", ".html", ".wasm")):
        return {"web"}
    if path.endswith(".sql"):
        return {"sql"}
    if (
        path in _INSTRUCTION_EXACT_PATHS
        or path.startswith("docs/agents/")
        or bool(_TEMPLATE_PATH_RE.fullmatch(path))
        or path.endswith((".md", ".mdx", ".rst"))
        or (path.startswith("docs/") and path.endswith((".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".txt")))
    ):
        return {"docs"}
    if path.endswith((".json", ".toml", ".txt", ".tsv", ".patch", ".diff")) or name == ".gitignore":
        return set(ALLOWED_LANGUAGE_TOKENS)
    return set()


def check_diff_against_sealed_languages(
    changed_paths: list[str] | tuple[str, ...],
    sealed_allowed_languages: tuple[str, ...],
    *,
    deleted_paths: set[str] | frozenset[str] = frozenset(),
    spec_text: str | None = None,
) -> tuple[str | None, list[str]]:
    """Validate worker diff paths against SQLite's pre-dispatch sealed allowed_languages.

    Returns `(rejection_reason, errors)` where `rejection_reason` is None when clean,
    `'workaround'` if the worker touched `docs/plan-reviews/`, or `'language_violation'`
    if any changed file falls outside SQLite's sealed `allowed_languages`.
    """
    errors: list[str] = []
    allows_review_retirement = bool(spec_text and "docs/plan-reviews/" in _strip_non_goals(spec_text))
    review_tamper = [
        p
        for p in changed_paths
        if p.startswith("docs/plan-reviews/") and not (allows_review_retirement and p in deleted_paths)
    ]
    if review_tamper:
        for p in sorted(review_tamper):
            errors.append(
                f"worker modified '{p}'; workers may never author or edit docs/plan-reviews/ "
                "(factory mints review files strictly from SQLite)"
            )
        return ("workaround", errors)

    if not sealed_allowed_languages:
        return (None, [])

    allowed_set = set(sealed_allowed_languages)
    for cpath in sorted(set(changed_paths)):
        acceptable = classify_repo_path_languages(cpath)
        if acceptable == set() and cpath in deleted_paths:
            continue
        if acceptable is not None and not (acceptable & allowed_set):
            allowed_str = ", ".join(sorted(allowed_set))
            errors.append(
                f"changed path '{cpath}' violates SQLite sealed allowed_languages {{{allowed_str}}}"
            )
    if errors:
        return ("language_violation", errors)
    return (None, [])


def verify_untouched_spec(expected_sha256: str, delivered_spec_text: str) -> None:
    actual = compute_spec_sha256(delivered_spec_text)
    if actual != expected_sha256:
        raise SpecValidationError(
            f"spec paraphrase/mutation rejected: expected sha256 {expected_sha256}, got {actual}"
        )


def render_role_packet(
    role: str,
    spec: AcceptanceSpec,
    *,
    base_sha: str,
    worktree: str,
    design_text: str | None = None,
    design_sha256: str | None = None,
) -> str:
    if role not in {"implementor", "reviewer", "architect_diff_check"}:
        raise ValueError(f"unsupported role {role!r}")
    if not spec.is_approved:
        raise SpecValidationError(f"cannot build {role} packet for unapproved spec {spec.item}")
    design_block = ""
    if design_text and design_text.strip():
        canon_design = canonicalize_spec_text(design_text)
        d_sha = design_sha256 or compute_spec_sha256(canon_design)
        design_block = (
            f"design_sha256: {d_sha}\n"
            "--- BEGIN APPROVED DESIGN ---\n"
            f"{canon_design}"
            "--- END APPROVED DESIGN ---\n"
        )
    return (
        f"role: {role}\n"
        f"item: {spec.item}\n"
        f"base: {base_sha}\n"
        f"worktree: {worktree}\n"
        f"spec_sha256: {spec.spec_sha256}\n"
        "--- BEGIN APPROVED ACCEPTANCE SPEC ---\n"
        f"{spec.raw_text}"
        "--- END APPROVED ACCEPTANCE SPEC ---\n"
        f"{design_block}"
    )


def extract_embedded_spec(packet: str) -> tuple[str, str]:
    sha_match = re.search(r"^spec_sha256:\s*([0-9a-f]{64})\s*$", packet, re.MULTILINE)
    if not sha_match:
        raise SpecValidationError("packet missing spec_sha256 header")
    begin = "--- BEGIN APPROVED ACCEPTANCE SPEC ---\n"
    end = "--- END APPROVED ACCEPTANCE SPEC ---\n"
    if begin not in packet or end not in packet:
        raise SpecValidationError("packet missing untouched spec delimiters")
    body = packet.split(begin, 1)[1].split(end, 1)[0]
    verify_untouched_spec(sha_match.group(1), body)
    return sha_match.group(1), body
