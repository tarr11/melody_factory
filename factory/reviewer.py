"""Pre-landing mechanical diff gates and cold adversarial reviewer.

Enforces three independent layers before any worker branch can reach `ready_to_land`:
  1. Sealed SQLite `allowed_languages` + `docs/plan-reviews/` tamper check + non-empty diff.
  2. Static production anti-stub scanner on added diff lines (`/bin/true` runner stubs,
     `todo!()`, `unimplemented!()`, `NotImplementedError` in non-test files).
  3. Cold read-only adversarial diff review, preferably from another vendor,
     given ONLY the untouched SQLite Acceptance Spec, `CLAUDE.md`, and `git diff`,
     persisted with structured `rejection_reason` into SQLite `reviews` and `phase_spans`.
"""

from __future__ import annotations

import ast
from collections import defaultdict, deque
from collections.abc import Iterator
from contextlib import AbstractContextManager, closing, contextmanager, nullcontext
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
import hashlib
import io
import json
from pathlib import Path, PurePosixPath
import re
import sqlite3
import subprocess
import sys
import time
import tokenize
from threading import get_ident
from typing import Any, Callable
from uuid import uuid4

from .bandit import BanditRouter, PoolQuotaSnapshot, is_cli_error_output, parse_429_cooldown_seconds
from .chair import (
    ChairDecision,
    build_chair_prompt,
    chair_spec_identity,
    format_atomic_group_context,
    format_downstream_dag_context,
    format_out_of_bounds_ledger,
    format_prior_chair_rulings_context,
    format_proxy_decisions_context,
    format_superseded_rulings_ledger,
    parse_chair_json,
    select_chair_reviewer,
)
from .config import FactoryConfig
from .pool_slots import (
    NoPoolSlot,
    auth_excluded_pools,
    exclude_for_auth,
    resolve_sign_in_notice,
    pool_counts,
    reserve_slot,
    saturated_pools,
)
from .prompts import MAX_REVIEW_DIFF_CHARS, REVIEW_PART_CHARS, render_prompt, review_diff_context
from .score_gaps import COMPLETION_STAGE, GapCompletion, _git, gap_completion_evidence, recorded_completion_review
from .usage import UsageMetrics, unwrap_cli_output_and_usage
from .spec import (
    DESIGN_MAX_BYTES,
    DESIGN_MAX_NON_EMPTY_LINES,
    check_diff_against_sealed_languages,
    validate_acceptance_spec,
)
from .state import (
    PARTIAL_COVERAGE,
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
# How a CLI opens its own credential diagnosis. Always matched from the start of
# an error message or output line, so merely mentioning credentials is not enough.
_CLI_AUTH_MESSAGE = (
    r"(?:failed to authenticate\b|not logged in\b|invalid (?:x-)?api[- ]key\b"
    r"|please (?:run /login|log ?in again|sign in again)\b"
    r"|authentication[ _](?:error|failed|required)\b"
    r"|(?:your )?(?:login(?: session)?|session|credentials?|(?:oauth |access |refresh )token)"
    r" (?:(?:has |have )?(?:expired|been revoked)|revoked)\b"
    r"|(?:your )?(?:oauth |access |refresh )token (?:could not|cannot|can't) be refreshed\b"
    r"|(?:api error:|unexpected status)\s*401\b|401 unauthorized\b)"
)
_CLI_AUTH_MESSAGE_RE = re.compile(_CLI_AUTH_MESSAGE, re.IGNORECASE)
_CLI_AUTH_LINE_RE = re.compile(r"(?:(?:error|fatal|stream error):\s*)?" + _CLI_AUTH_MESSAGE, re.IGNORECASE)
LARGE_REVIEW_FLAG_CHARS: int = 200_000
LARGE_REVIEW_FLAG_FILES: int = 25
_EXTENDED_QUALITY_SCRIPT = "dev/scripts/check-extended-quality.py"
_EXTENDED_QUALITY_CAPTURE_CHARS = 2000
_SPOT_CHECK_RE = re.compile(r"\bspot[- ]check(?:ed|ing|s)?\b", re.I)
_UNATTESTED_FINDING = "[unattested part finding] "
_PART_REFUSED = "[incomplete part review] "
_ReviewEntry = tuple[str, str, str, str, str, str, UsageMetrics, float]
_Reviewer = tuple[str, str, str, str, tuple[str, ...]]


class ColdReviewExhausted(RuntimeError):
    """A whole-patch review ran out of alternatives after a reviewer timeout."""

    def __init__(self, models: set[str]):
        super().__init__(f"Cold review incomplete after reviewer timeout ({', '.join(sorted(models))})")


def _extended_quality_exec_failure(exc: BaseException) -> str:
    """Describe an extended-quality script that could not run to completion, including any captured output."""
    lines = [f"extended-quality gate did not complete ({type(exc).__name__}): {exc}"]
    captured = getattr(exc, "stderr", None) or getattr(exc, "stdout", None) or b""
    if isinstance(captured, bytes):
        captured = captured.decode("utf-8", errors="replace")
    captured = str(captured).strip()[:_EXTENDED_QUALITY_CAPTURE_CHARS]
    if captured:
        lines.append(captured)
    return "\n".join(lines)


def sealed_review_spec_identity(item: WorkItemRow) -> str:
    sealed = (
        item.spec_sha256, item.spec_text, item.requires_spec, item.allowed_languages, item.spec_approved_by,
        item.spec_approved_at, item.design_sha256, item.design_text, item.design_approved_by,
    )
    return hashlib.sha256(json.dumps(sealed).encode()).hexdigest()


def _coverage_receipt(identity: tuple[str, ...], part: str, body: str) -> str:
    return hashlib.sha256(json.dumps(("cold-review-v1", identity, part, body)).encode()).hexdigest()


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
    # Set when this verdict judged whether a landed gap prerequisite already meets the parent's full spec.
    completion: GapCompletion | None = None

    @property
    def approved(self) -> bool:
        return self.verdict == "approve"


_HYPHENATED_TEST_SCRIPT_SUFFIX = "-test.py"


def _is_hyphenated_dev_script_test(p: PurePosixPath) -> bool:
    """True only for a direct child of dev/scripts/ named `<stem>-test.py` (the repository's script-test convention)."""
    return (
        len(p.parts) == 3
        and p.parts[:2] == ("dev", "scripts")
        and p.name.endswith(_HYPHENATED_TEST_SCRIPT_SUFFIX)
        and len(p.name) > len(_HYPHENATED_TEST_SCRIPT_SUFFIX)
    )


def is_test_or_doc_path(path: str) -> bool:
    p = PurePosixPath(path)
    if path.endswith((".md", ".mdx", ".rst", ".txt", ".json", ".toml", ".tsv")):
        return True
    if any(seg in {"tests", "benches", "fixtures"} for seg in p.parts):
        return True
    if _is_hyphenated_dev_script_test(p):
        return True
    return p.name.endswith(("_test.py", "_tests.py", "_test.rs", "_tests.rs", "tests.rs"))


_PY_DIAGNOSTIC_EXEMPT_LABELS = frozenset({"production todo!() macro", "production unimplemented!() macro"})
_RUST_MACRO_LABELS = _PY_DIAGNOSTIC_EXEMPT_LABELS
_RUST_MACRO_MARKER_RE = re.compile(r"\b(?:todo|unimplemented)\s*!")
_RUST_NATIVE_KINDS = frozenset({"todo", "unimplemented"})
_NON_LF_BREAK_RE = re.compile("[\r\x0b\x0c\x1c-\x1e\x85\u2028\u2029]")  # str.splitlines() breaks, which rustc/syn do not share
_HUNK_HEADER_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")
_DIAG_KEY_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]*")
_DIAG_FORBIDDEN_MSG_PARTS = ("::", ";", "{", "}", "[", "]", "->", "=>", "=", "//", "/*", "*/")
_DIAG_QUALIFIED_MACRO_RE = re.compile(r"[:.]\s*(?:todo|unimplemented)!|(?:todo|unimplemented)!\s*\([^)]+\)")
_DIAG_EMPTY_MACRO_RE = re.compile(r"(?<!\S)(?:todo|unimplemented)!\(\)(?=[\s,]|$)")
_DIAG_ANY_MACRO_RE = re.compile(r"(?:todo|unimplemented)!")
_TOKENS_IGNORED_IN_DIAG_ENTRY = frozenset(
    {tokenize.INDENT, tokenize.DEDENT, tokenize.NL, tokenize.NEWLINE, tokenize.COMMENT, tokenize.ENDMARKER, tokenize.ENCODING}
)


def _diag_string_literal(tok: tokenize.TokenInfo) -> str | None:
    """Decode a plain single-line `'...'`/`"..."` STRING token; None for prefixed, triple-quoted, or non-str tokens."""
    if tok.type != tokenize.STRING or tok.string[:1] not in ("'", '"') or tok.string[:3] in ('"""', "'''"):
        return None
    try:
        value = ast.literal_eval(tok.string)
    except (SyntaxError, ValueError):
        return None
    return value if isinstance(value, str) else None


def _is_python_macro_diagnostic_entry(line: str) -> bool:
    """True only for a lone `("key", "prose"),` tuple or `"key": "prose",` dict entry naming empty `todo!()`/`unimplemented!()`."""
    try:
        toks = [
            t for t in tokenize.generate_tokens(io.StringIO(line).readline) if t.type not in _TOKENS_IGNORED_IN_DIAG_ENTRY
        ]
    except (tokenize.TokenError, SyntaxError):  # IndentationError is a SyntaxError
        return False
    ops = [(t.type == tokenize.OP, t.string) for t in toks]
    if ops[:1] == [(True, "(")] and len(toks) in (5, 6) and ops[2] == (True, ",") and ops[4] == (True, ")") and (
        len(toks) == 5 or ops[5] == (True, ",")
    ):
        key_tok, msg_tok = toks[1], toks[3]
    elif len(toks) in (3, 4) and ops[1] == (True, ":") and (len(toks) == 3 or ops[3] == (True, ",")):
        key_tok, msg_tok = toks[0], toks[2]
    else:
        return False
    key, msg = _diag_string_literal(key_tok), _diag_string_literal(msg_tok)
    if key is None or msg is None or not _DIAG_KEY_RE.fullmatch(key):
        return False
    if "\n" in msg or "\r" in msg or any(part in msg for part in _DIAG_FORBIDDEN_MSG_PARTS):
        return False
    if _DIAG_QUALIFIED_MACRO_RE.search(msg):
        return False
    prose = _DIAG_EMPTY_MACRO_RE.sub(" ", msg)
    return not _DIAG_ANY_MACRO_RE.search(prose) and len(re.findall(r"[A-Za-z]{2,}", prose)) >= 3


def _is_str_constant(node: ast.AST | None) -> bool:
    return isinstance(node, ast.Constant) and isinstance(node.value, str)


def _python_source_facts(source: str) -> tuple[list[str], frozenset[int]] | None:
    """Physical lines plus the lines that hold a real one-line str pair (2-tuple or dict entry) outside any multi-line token."""
    if "\r" in source:
        return None
    try:
        tree = ast.parse(source)
        multiline: set[int] = set()
        for tok in tokenize.generate_tokens(io.StringIO(source).readline):
            if tok.start[0] != tok.end[0]:
                multiline.update(range(tok.start[0], tok.end[0] + 1))
    except (SyntaxError, ValueError, tokenize.TokenError, RecursionError):
        return None
    entries: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Tuple) and len(node.elts) == 2 and all(map(_is_str_constant, node.elts)):
            if node.lineno == node.end_lineno:
                entries.add(node.lineno)
        elif isinstance(node, ast.Dict):
            for key, val in zip(node.keys, node.values):
                if _is_str_constant(key) and _is_str_constant(val):
                    if key.lineno == key.end_lineno == val.lineno == val.end_lineno:
                        entries.add(key.lineno)
    return source.split("\n"), frozenset(entries - multiline)


def _read_candidate_source(worktree_path: Path, head_sha: str | None, rel_path: str) -> str | None:
    """Full post-image text of `rel_path`: the committed blob at `head_sha`, else a file confined to the worktree."""
    try:
        if head_sha:
            if head_sha.startswith("-"):
                return None
            shown = subprocess.run(
                ["git", "-C", str(worktree_path), "show", "--no-textconv", f"{head_sha}:{rel_path}"],
                capture_output=True, check=False, timeout=60,
            )
            return shown.stdout.decode("utf-8") if shown.returncode == 0 else None
        root = worktree_path.resolve()
        target = (root / rel_path).resolve()
        if not target.is_relative_to(root) or not target.is_file():
            return None
        return target.read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError, subprocess.SubprocessError):
        return None


def _native_entry_findings(entry: Any) -> tuple[list[dict[str, Any]], str]:
    """The analyzer's findings for one path when its entry is well formed and `ok`, else `([], failure reason)`."""
    if not (isinstance(entry, dict) and entry.get("ok") is True and isinstance(entry.get("findings"), list)):
        error = entry.get("error") if isinstance(entry, dict) else None
        return [], f"reported error: {str(error)[:200]}" if error else "returned a malformed entry"
    if not all(
        isinstance(f, dict) and type(f.get("line")) is int and f["line"] >= 1
        and isinstance(f.get("kind"), str) and f["kind"] in _RUST_NATIVE_KINDS
        for f in entry["findings"]
    ):
        return [], "returned a malformed finding"
    return entry["findings"], ""


def _native_rust_macro_findings(
    cmd: tuple[str, ...],
    worktree_path: Path,
    head_sha: str | None,
    pending: dict[str, list[tuple[int, str]]],
    deferred: dict[str, list[str]],
) -> list[str]:
    """Ask the configured native Rust analyzer which `todo!`/`unimplemented!` macros sit on added lines (fail closed).

    Stdin is `{"files": [{"path", "source"}]}`; the answer is `{"files": {path: {"ok": true, "findings": [{"line", "kind"}]}}}`
    with 1-based lines in that exact source. A path's deferred regex hits are dropped only on a verified, well-formed answer.
    """
    findings: list[str] = []
    verified: dict[str, str] = {}
    for path, added_lines in pending.items():
        source = _read_candidate_source(worktree_path, head_sha, path)
        if source is None:
            reason = "could not read candidate source"
        elif _NON_LF_BREAK_RE.search(source):
            reason = "refused source with non-LF line breaks"
        else:
            lines = source[:-1].split("\n") if source.endswith("\n") else source.split("\n")
            if all(1 <= n <= len(lines) and lines[n - 1] == text for n, text in added_lines):
                verified[path] = source
                continue
            reason = "could not align added lines with candidate source"
        findings.append(f"{path}: native rust stub analyzer {reason}")
        findings.extend(deferred.get(path, []))
    if not verified:
        return findings
    failure, files_map = "", None
    try:
        run = subprocess.run(
            list(cmd), input=json.dumps({"files": [{"path": p, "source": src} for p, src in verified.items()]}),
            capture_output=True, text=True, timeout=60, check=False,
        )
        if run.returncode != 0:
            failure = f"exited with status {run.returncode}"
        else:
            root = json.loads(run.stdout)
            files_map = root.get("files") if isinstance(root, dict) else None
            failure = "" if isinstance(files_map, dict) else "returned a malformed result"
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        failure = f"failed ({type(exc).__name__})"
    for path in verified:
        items, reason = ([], failure) if failure else _native_entry_findings(files_map.get(path))
        if reason:
            findings.append(f"{path}: native rust stub analyzer {reason}")
            findings.extend(deferred.get(path, []))
            continue
        added_text = dict(pending[path])
        findings.extend(
            f"{path}:{line}: production {kind}!() macro in added line `{added_text[line].strip()[:100]}`"
            for line, kind in sorted({(f["line"], f["kind"]) for f in items if f["line"] in added_text})
        )
    return findings


def scan_diff_for_production_stubs(
    unified_diff: str,
    *,
    worktree_path: Path | None = None,
    head_sha: str | None = None,
    rust_stub_analyzer_cmd: tuple[str, ...] = (),
) -> list[str]:
    """Scan added lines (`+...`) in production files for stub/mock escape hatches.

    With `rust_stub_analyzer_cmd` and a `worktree_path`, production `.rs` macro hits are decided by that native analyzer
    over the full candidate source (it alone knows `#[cfg(test)]`/`#[test]` scope) and fail closed; no Rust is parsed here.

    A production `.py` line naming an empty Rust `todo!()`/`unimplemented!()` macro is exempt only when it is proven,
    from the full post-image source (never from the hunk alone), to be a one-line diagnostic catalog entry.
    """
    findings: list[str] = []
    current_file: str | None = None
    in_rust_cfg_test = False
    new_lineno: int | None = None
    py_facts: dict[str, tuple[list[str], frozenset[int]] | None] = {}
    use_native = bool(rust_stub_analyzer_cmd) and worktree_path is not None
    rs_added: dict[str, list[tuple[int, str]]] = {}
    rs_marked: set[str] = set()
    rs_deferred: dict[str, list[str]] = {}
    rust_test_attr_re = re.compile(r"#\s*\[\s*(?:cfg\s*\(\s*test\s*\)|(?:\w+::)*test)\s*\]")

    def proven_diagnostic_entry(path: str, lineno: int | None, added: str) -> bool:
        if worktree_path is None or lineno is None or not path.endswith(".py"):
            return False
        if path not in py_facts:
            source = _read_candidate_source(worktree_path, head_sha, path)
            py_facts[path] = None if source is None else _python_source_facts(source)
        facts = py_facts[path]
        if facts is None or not 1 <= lineno <= len(facts[0]) or facts[0][lineno - 1] != added:
            return False
        return lineno in facts[1] and _is_python_macro_diagnostic_entry(added)

    for raw_line in unified_diff.splitlines():
        if raw_line.startswith("+++ b/"):
            current_file = raw_line[6:].strip()
            in_rust_cfg_test = False
            new_lineno = None
            continue
        if not current_file or is_test_or_doc_path(current_file):
            continue
        is_rust = current_file.endswith((".rs", ".rs.txt"))
        native_rs = use_native and current_file.endswith(".rs")
        if raw_line.startswith("@@"):
            in_rust_cfg_test = is_rust and not native_rs and ("#[cfg(test)]" in raw_line or "mod tests" in raw_line)
            hunk = _HUNK_HEADER_RE.match(raw_line)
            new_lineno = int(hunk.group(1)) if hunk else None
            continue
        lineno = new_lineno
        if new_lineno is not None and raw_line[:1] in ("+", " "):
            new_lineno += 1
        if not raw_line.startswith("+") or raw_line.startswith("+++"):
            continue
        added = raw_line[1:]
        stripped = added.strip()
        if native_rs:  # before the `//` skip: `/*` ... `// */ todo!();` is real code
            rs_added.setdefault(current_file, []).append((lineno or 0, added))
            if _RUST_MACRO_MARKER_RE.search(added):
                rs_marked.add(current_file)
        if is_rust:
            if stripped.startswith("//"):
                continue
            if not native_rs and rust_test_attr_re.search(stripped):
                in_rust_cfg_test = True
                continue
            if in_rust_cfg_test:
                continue
        else:
            if stripped.startswith(("//", "#", '"""', "'''")):
                continue
        exempt: bool | None = None
        for label, pattern in _STUB_PATTERNS:
            if not pattern.search(added):
                continue
            if label in _PY_DIAGNOSTIC_EXEMPT_LABELS:
                if exempt is None:
                    exempt = proven_diagnostic_entry(current_file, lineno, added)
                if exempt:
                    continue
            hit = f"{current_file}: {label} in added line `{stripped[:100]}`"
            if native_rs and label in _RUST_MACRO_LABELS:
                rs_deferred.setdefault(current_file, []).append(hit)
            else:
                findings.append(hit)
    if rs_marked and worktree_path is not None:
        pending = {path: rs_added[path] for path in rs_added if path in rs_marked}
        findings.extend(
            _native_rust_macro_findings(rust_stub_analyzer_cmd, worktree_path, head_sha, pending, rs_deferred)
        )
    return findings


_MD_FENCE_RE = re.compile(r"^\s*(?:```|~~~)")
_MD_HEADING_RE = re.compile(r"^#{1,6}\s+(.+?)\s*#*\s*$")
_MD_HR_RE = re.compile(r"^\s*(?:-\s*-\s*-[-\s]*|\*\s*\*\s*\*[\*\s]*|_\s*_\s*_[_\s]*)$")
_MD_LIST_ITEM_RE = re.compile(r"^(\s*)(?:[-*+]|\d+[.)])\s+\S")
_MD_LIST_CONT_RE = re.compile(r"^(?: {2,}|\t+)\S")
_MD_TABLE_ROW_RE = re.compile(r"^\s*\|")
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
_EXPLICIT_NEW_BEFORE_PATH_RE = re.compile(
    r"\b(?:new|proposed|planned|create|creating)\s+(?:(?:file|module|doc|test|script|path)\s+)?[`*\"']*$",
    re.IGNORECASE,
)
_SAFE_GIT_COMMIT_REV_RE = re.compile(r"^[0-9a-fA-F]{7,40}(?:\^[0-9]*|~[0-9]+)*$")
_ENGLISH_HEX_WORDS: frozenset[str] = frozenset({"acceded", "defaced", "effaced", "facaded"})
_COMMIT_MODIFIER_WORDS = r"(?:[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*\s+){0,6}"
_PARENT_COMMIT_RE = re.compile(
    r"\b(?:"
    r"(?:parent|predecessor)\s+(?:(?:commit|revision)\s+)?of\s+(?:" + _COMMIT_MODIFIER_WORDS + r"(?:commit|revision):?\s+)?"
    r"|(?:before|prior\s+to|preceding)\s+" + _COMMIT_MODIFIER_WORDS + r"(?:commit|revision):?\s+"
    r")([0-9a-fA-F]{7,40})((?:\^[0-9]*|~[0-9]+)*)(?![0-9a-fA-F])"
    r"|\b(?:commit|revision):?\s+([0-9a-fA-F]{7,40})'s\s+parent\b",
    re.IGNORECASE,
)
_GIT_SHOW_REV_RE = re.compile(
    r"\bgit\s+(?:-C\s+\S+\s+)?show\s+(?:-[A-Za-z0-9-]+(?:=\S+)?\s+)*['\"]?"
    r"([0-9a-fA-F]{7,40}(?:\^[0-9]*|~[0-9]+)*):\S+"
)
_GIT_SHOW_CMD_LINE_RE = re.compile(r"^\s*(?:[$>]\s+)?git\s+(?:-C\s+\S+\s+)?show\b")
_COMMIT_PARENT_REV_RE = re.compile(
    r"\b(?:commit|revision):?\s+([0-9a-fA-F]{7,40})((?:\^[0-9]*|~[0-9]+)+)(?![A-Za-z0-9_])",
    re.IGNORECASE,
)
_BARE_PARENT_REV_RE = re.compile(
    r"(?<![A-Za-z0-9_./:-])([0-9a-fA-F]{7,40})((?:\^+(?!\d)|~[0-9]+)+)(?![A-Za-z0-9_])"
)
_DIRECT_COMMIT_RE = re.compile(
    r"\b(?:commit|revision):?\s+([0-9a-fA-F]{7,40})(?![0-9a-fA-F^~])",
    re.IGNORECASE,
)
_PINNED_COMMIT_PHRASE_RE = re.compile(
    r"\b(?:as\s+of|at|pinned\s+to|existed\s+(?:in|at))\s+(?:the\s+)?"
    r"(?:(?:historical|prior|earlier|previous|cleanup|parent|pre-cleanup)\s+){0,2}"
    r"(?:commit|revision):?\s+([0-9a-fA-F]{7,40})(?![0-9a-fA-F^~])",
    re.IGNORECASE,
)
_HISTORICAL_SCOPE_CUE_RE = re.compile(
    r"\b(?:"
    r"histor(?:y|ical)|archiv(?:e|ed)|archaeolog(?:y|ical)|archeolog(?:y|ical)"
    r"|delet(?:ed|ing)|remov(?:ed|ing|al)|retir(?:ed|ing|ement)|drop(?:ped|ping)"
    r"|supersed(?:ed|ing)|obsolete|legacy|former(?:ly)?|prior|previous(?:ly)?|earlier|old|pre-cleanup"
    r"|snapshot|existed"
    r"|no\s+longer\s+(?:exist|exists|present|in\b)"
    r"|(?:absent|missing|gone)\s+from\s+(?:the\s+)?(?:current|working|head\b|tree\b|repo\b)"
    r"|not\s+in\s+(?:the\s+)?(?:current|working|head\b|tree\b)"
    r")\b",
    re.IGNORECASE,
)
_EMPTY_FINDING_STRINGS: frozenset[str] = frozenset({"", "none", "n/a", "nil", "null", "[]"})


def _normalize_md_inline(text: str) -> str:
    cleaned = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", text)
    return re.sub(r"[`*]+", "", cleaned)


def _split_commit_rev(rev: str) -> tuple[str, str]:
    m = re.match(r"^([0-9a-fA-F]{7,40})((?:\^[0-9]*|~[0-9]+)*)$", rev)
    return (m.group(1), m.group(2)) if m else (rev, "")


def _is_valid_sha_token(sha: str) -> bool:
    return 7 <= len(sha) <= 40 and sha.lower() not in _ENGLISH_HEX_WORDS


def _merge_historical_revs(primary: str | None, secondary: str) -> str:
    """Combine a prose lead-in revision with an illustrative `git show <rev>:<path>` revision."""
    if primary is None:
        return secondary
    b1, s1 = _split_commit_rev(primary)
    b2, s2 = _split_commit_rev(secondary)
    if b1.lower().startswith(b2.lower()) or b2.lower().startswith(b1.lower()):
        base = b1 if len(b1) >= len(b2) else b2
        return f"{base}{s2 or s1}"
    return secondary


def _extract_historical_rev(text: str, *, allow_heading_cue: bool = False) -> str | None:
    """Extract a git revision (`<sha>` or `<sha>^`/`<sha>~N`) from an explicit historical commit attribution."""
    norm = _normalize_md_inline(text)
    parent_rev: str | None = None
    pm = _PARENT_COMMIT_RE.search(norm)
    if pm:
        sha = pm.group(1) or pm.group(3) or ""
        suffix = pm.group(2) or ""
        if _is_valid_sha_token(sha):
            parent_rev = f"{sha}{suffix or '^'}"

    sm = _GIT_SHOW_REV_RE.search(norm)
    if sm:
        show_rev = sm.group(1)
        show_base, _ = _split_commit_rev(show_rev)
        if _is_valid_sha_token(show_base):
            return _merge_historical_revs(parent_rev, show_rev)

    if parent_rev is not None:
        return parent_rev

    for pat in (_COMMIT_PARENT_REV_RE, _BARE_PARENT_REV_RE):
        em = pat.search(norm)
        if em and _is_valid_sha_token(em.group(1)):
            return f"{em.group(1)}{em.group(2)}"

    pin_m = _PINNED_COMMIT_PHRASE_RE.search(norm)
    if pin_m and _is_valid_sha_token(pin_m.group(1)):
        return pin_m.group(1)

    dm = _DIRECT_COMMIT_RE.search(norm)
    if dm and _is_valid_sha_token(dm.group(1)):
        if allow_heading_cue or _HISTORICAL_SCOPE_CUE_RE.search(norm):
            return dm.group(1)
    return None


def _extract_git_show_fence_rev(fence_lines: list[str]) -> str | None:
    """Return `<rev>` when a fenced block is an illustrative `git show <rev>:<path>` snippet, else None."""
    merged: str | None = None
    saw_cmd = False
    for raw in fence_lines:
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if not _GIT_SHOW_CMD_LINE_RE.match(stripped):
            return None
        saw_cmd = True
        norm = re.sub(r"[`*]+", "", stripped)
        sm = _GIT_SHOW_REV_RE.search(norm)
        if not sm:
            return None
        cand = sm.group(1)
        cand_base, cand_suf = _split_commit_rev(cand)
        if not _is_valid_sha_token(cand_base):
            return None
        if merged is None:
            merged = cand
            continue
        cur_base, cur_suf = _split_commit_rev(merged)
        if cur_suf != cand_suf or not (
            cur_base.lower().startswith(cand_base.lower()) or cand_base.lower().startswith(cur_base.lower())
        ):
            return None
        merged = f"{cur_base if len(cur_base) >= len(cand_base) else cand_base}{cur_suf}"
    return merged if saw_cmd else None


def _compute_historical_line_revs(lines: list[str]) -> tuple[list[str | None], set[int]]:
    """Map each 0-based line of a `docs/designs/*.md` file to its governing historical git `<rev>`, if any."""
    revs: list[str | None] = [None] * len(lines)
    consumed_lead_lines: set[int] = set()
    in_fence = False
    fence_lines: list[str] = []
    para_lines: list[tuple[int, str]] = []
    heading_hist_cue = False
    pending_lead_rev: str | None = None
    pending_lead_indices: list[int] = []
    in_list = False
    saw_blank_in_list = False
    active_list_rev: str | None = None
    sublist_stack: list[tuple[int, str]] = []

    def reset_list() -> None:
        nonlocal in_list, saw_blank_in_list, active_list_rev
        in_list = False
        saw_blank_in_list = False
        active_list_rev = None
        sublist_stack.clear()

    def flush_paragraph() -> None:
        nonlocal pending_lead_rev, pending_lead_indices, heading_hist_cue
        if not para_lines:
            return
        for p_idx, p_txt in para_lines:
            line_rev = _extract_historical_rev(p_txt)
            if line_rev is not None:
                revs[p_idx] = line_rev
        joined = " ".join(p_txt.strip() for _, p_txt in para_lines)
        pending_lead_rev = _extract_historical_rev(joined, allow_heading_cue=heading_hist_cue)
        pending_lead_indices = [p_idx for p_idx, _ in para_lines] if pending_lead_rev is not None else []
        heading_hist_cue = False
        para_lines.clear()

    for idx, raw_line in enumerate(lines):
        if _MD_FENCE_RE.match(raw_line):
            flush_paragraph()
            reset_list()
            if not in_fence:
                in_fence = True
                fence_lines = []
            else:
                in_fence = False
                fence_rev = _extract_git_show_fence_rev(fence_lines)
                if fence_rev is not None:
                    pending_lead_rev = _merge_historical_revs(pending_lead_rev, fence_rev)
                else:
                    pending_lead_rev = None
                    pending_lead_indices = []
                heading_hist_cue = False
                fence_lines = []
            continue
        if in_fence:
            fence_lines.append(raw_line)
            continue

        if not raw_line.strip():
            flush_paragraph()
            if in_list:
                saw_blank_in_list = True
            continue

        m_head = _MD_HEADING_RE.match(raw_line)
        if m_head:
            flush_paragraph()
            reset_list()
            head_text = m_head.group(1)
            head_rev = _extract_historical_rev(head_text)
            if head_rev is not None:
                revs[idx] = head_rev
                pending_lead_rev = head_rev
                pending_lead_indices = [idx]
                heading_hist_cue = False
            else:
                pending_lead_rev = None
                pending_lead_indices = []
                heading_hist_cue = bool(_HISTORICAL_SCOPE_CUE_RE.search(_normalize_md_inline(head_text)))
            continue

        if _MD_HR_RE.match(raw_line):
            flush_paragraph()
            reset_list()
            pending_lead_rev = None
            pending_lead_indices = []
            heading_hist_cue = False
            continue

        m_list = _MD_LIST_ITEM_RE.match(raw_line)
        if m_list:
            flush_paragraph()
            indent = len(m_list.group(1).expandtabs(4))
            if not in_list:
                in_list = True
                active_list_rev = pending_lead_rev
                if pending_lead_rev is not None:
                    consumed_lead_lines.update(pending_lead_indices)
                pending_lead_rev = None
                pending_lead_indices = []
                heading_hist_cue = False
            else:
                while sublist_stack and indent <= sublist_stack[-1][0]:
                    sublist_stack.pop()
            saw_blank_in_list = False
            own_rev = _extract_historical_rev(raw_line)
            inherited_rev = sublist_stack[-1][1] if sublist_stack else active_list_rev
            revs[idx] = own_rev or inherited_rev
            if own_rev is not None:
                sublist_stack.append((indent, own_rev))
            continue

        if in_list and not saw_blank_in_list and not _MD_TABLE_ROW_RE.match(raw_line) and _MD_LIST_CONT_RE.match(raw_line):
            own_rev = _extract_historical_rev(raw_line)
            inherited_rev = sublist_stack[-1][1] if sublist_stack else active_list_rev
            revs[idx] = own_rev or inherited_rev
            continue

        if in_list:
            reset_list()

        if _MD_TABLE_ROW_RE.match(raw_line):
            flush_paragraph()
            pending_lead_rev = None
            pending_lead_indices = []
            heading_hist_cue = False
            revs[idx] = _extract_historical_rev(raw_line)
            continue

        para_lines.append((idx, raw_line))

    flush_paragraph()
    return revs, consumed_lead_lines


def _git_path_exists_at_rev(
    worktree_root: Path,
    rev: str,
    rel_path: str,
    cache: dict[tuple[str, str], bool],
) -> bool:
    """True only when `<rev>:<rel_path>` exists as a `blob` or `tree` in git object storage."""
    key = (rev, rel_path)
    if key in cache:
        return cache[key]
    if (
        not _SAFE_GIT_COMMIT_REV_RE.fullmatch(rev)
        or not rel_path
        or rel_path.startswith("/")
        or ".." in PurePosixPath(rel_path).parts
    ):
        cache[key] = False
        return False
    try:
        proc = subprocess.run(
            ["git", "-C", str(worktree_root), "cat-file", "-t", f"{rev}:{rel_path}"],
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
        ok = proc.returncode == 0 and proc.stdout.strip() in {"blob", "tree"}
    except (OSError, subprocess.SubprocessError):
        ok = False
    cache[key] = ok
    return ok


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
    git_obj_cache: dict[tuple[str, str], bool] = {}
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
        historical_revs, consumed_lead_lines = (
            _compute_historical_line_revs(lines) if check_prose_paths else ([], set())
        )
        declared_planned_paths: set[str] = set()
        declared_planned_dirs: set[str] = set()
        if check_prose_paths:
            scan_fence = False
            for s_idx, s_ln in enumerate(lines):
                if _MD_FENCE_RE.match(s_ln):
                    scan_fence = not scan_fence
                    continue
                if scan_fence or not _NEW_OR_RETIRED_LINE_RE.search(s_ln):
                    continue
                line_is_hist = historical_revs[s_idx] is not None or s_idx in consumed_lead_lines
                for pm_pre in _PROSE_REPO_PATH_RE.finditer(s_ln):
                    if not line_is_hist or _EXPLICIT_NEW_BEFORE_PATH_RE.search(s_ln[:pm_pre.start()]):
                        declared_planned_paths.add(pm_pre.group(1))
                if not line_is_hist:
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

            if check_prose_paths:
                hist_rev = historical_revs[line_no - 1]
                if hist_rev is not None:
                    for pm in _PROSE_REPO_PATH_RE.finditer(raw_line):
                        cand_rel = pm.group(1)
                        if (
                            cand_rel.startswith("docs/plan-reviews/")
                            or cand_rel in declared_planned_paths
                            or any(cand_rel.startswith(dp) for dp in declared_planned_dirs)
                            or _EXPLICIT_NEW_BEFORE_PATH_RE.search(raw_line[:pm.start()])
                            or (root / cand_rel).exists()
                            or _git_path_exists_at_rev(root, hist_rev, cand_rel, git_obj_cache)
                        ):
                            continue
                        errors.append(
                            f"{rel_path}:{line_no}: cited historical path `{cand_rel}` does not exist at `{hist_rev}` "
                            "(and is absent from HEAD)"
                        )
                elif not _NEW_OR_RETIRED_LINE_RE.search(raw_line):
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


# Two distinct timed-out runs start the cooldown. A failed probe doubles it
# up to eight hours. Leave time for the 900s CLI call before reusing a claim.
_ROLE_TIMEOUT_COOLDOWNS = (3600, 7200, 14400, 28800)
_ROLE_PROBE_SECONDS = 20 * 60


def _role_timeout_deadlines(config: FactoryConfig, role: str, now: float) -> dict[str, float]:
    """Earliest probe time per route, including elapsed cooldowns awaiting verified recovery."""
    if not config.state_db_path.is_file():
        return {}
    timeout = "steward_error:TimeoutExpired" if role == "diagnosis" else "error:TimeoutExpired"
    params = dict(role=role, now=now, timeout=timeout, runs=len(_ROLE_TIMEOUT_COOLDOWNS) + 1)
    # Detached reviews and concurrent part retries cannot share the owner's connection.
    uri = config.state_db_path.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as conn:
        # Bound the history by the number of distinct runs needed to hit the
        # cap. Quiet periods between batches say nothing about recovery.
        failures = conn.execute("""
            WITH ranked AS (
                SELECT pool, model, MAX(created_at) AS at,
                       ROW_NUMBER() OVER (PARTITION BY pool, model ORDER BY MAX(created_at) DESC) AS n
                FROM role_arm_outcomes
                WHERE melody_class = :role AND succeeded = 0 AND run_id != '' AND created_at <= :now
                  AND (detail = :timeout OR (:role = 'diff_review' AND detail GLOB 'error:TimeoutExpired:?*'))
                GROUP BY pool, model, run_id
            )
            SELECT pool, model, at FROM ranked WHERE n <= :runs
        """, params).fetchall()
        if len(failures) < 2:
            return {}
        params["since"] = min(at for _, _, at in failures)
        if role == "diagnosis":
            # Duty audits and retrospective calls also use diagnosis arms.
            successes = conn.execute("""
                SELECT steward_pool, steward_model, MAX(created_at) FROM steward_actions
                WHERE created_at BETWEEN :since AND :now AND incident_kind != 'duty_audit'
                  AND action NOT IN ('steward_error', 'steward_exhausted')
                GROUP BY steward_pool, steward_model
            """, params)
        else:
            # Pinned approvals and Chair-verified findings are recorded separately.
            successes = conn.execute("""
                SELECT reviewer_pool, reviewer_model, MAX(created_at) FROM reviews
                WHERE created_at BETWEEN :since AND :now AND stage = :role AND verdict = 'approve'
                  AND review_base_sha IS NOT NULL AND review_head_sha IS NOT NULL
                GROUP BY reviewer_pool, reviewer_model
                UNION ALL
                SELECT pool, model, MAX(created_at) FROM role_arm_outcomes
                WHERE created_at BETWEEN :since AND :now AND melody_class = :role
                  AND succeeded = 1 AND detail = 'chair_upheld'
                GROUP BY pool, model
            """, params)
        recovered: dict[tuple[str, str], float] = {}
        for pools, models, at in successes:
            # Dual design verdicts join the two pool and model lists in the same order.
            routes = zip(pools.split("+"), models.split("+")) if role == "design_review" else [(pools, models)]
            for route in routes:
                recovered[route] = max(at, recovered.get(route, at))
    streaks: dict[str, list[float]] = defaultdict(list)
    for pool, model, at in failures:
        if (pool, model) not in recovered or at > recovered[pool, model]:
            streaks[f"{pool}:{model}"].append(at)
    return {key: max(times) + _ROLE_TIMEOUT_COOLDOWNS[len(times) - 2]
            for key, times in streaks.items() if len(times) >= 2}


def _claim_role_probe(config: FactoryConfig, role: str, key: str, now: float) -> bool:
    """Only one detached selector may promote this route until the claim expires."""
    uri = config.state_db_path.resolve().as_uri() + "?mode=rw"
    try:
        with closing(sqlite3.connect(uri, uri=True, timeout=0)) as conn, conn:
            return conn.execute("""
                INSERT INTO factory_flags (key, value, updated_at) VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
                WHERE CAST(factory_flags.value AS REAL) <= excluded.updated_at
            """, (f"role_timeout_probe:{role}:{key}", str(now + _ROLE_PROBE_SECONDS), now)).rowcount == 1
    except sqlite3.OperationalError as exc:
        # The low byte also covers SQLITE_BUSY_RECOVERY when detached
        # processes open the WAL concurrently.
        if exc.sqlite_errorcode & 0xFF == sqlite3.SQLITE_BUSY:
            return False  # Defer the optional probe without waiting on another writer.
        raise


def select_cross_vendor_reviewer(
    config: FactoryConfig,
    worker_pool: str | None,
    *,
    router: BanditRouter | None = None,
    quotas: dict[str, PoolQuotaSnapshot] | None = None,
    review_stage: str = "diff_review",
    round_number: int = 1,
    level: int | None = None,
    exclude_pools: set[str] | frozenset[str] = frozenset(),
    avoid_pools: tuple[set[str], ...] = (),
    tried: set[str] | frozenset[str] = frozenset(),
    now: float | None = None,
    steward: bool = False,
    ignore_saturation: bool = False,
) -> tuple[str, str, str, str, tuple[str, ...]] | None:
    """Select a qualified read-only runner. Diversity is a preference after eligibility."""
    if quotas is None:
        from .quota import collect_live_quotas
        quotas = collect_live_quotas(config)
    router = router or BanditRouter(config.arms)
    ts = time.time() if now is None else now
    deadlines = {}
    if review_stage in {"diff_review", "design_review"} or (review_stage == "diagnosis" and steward):
        deadlines = _role_timeout_deadlines(config, review_stage, ts)
    avoid_models = {key for key, deadline in deadlines.items() if ts < deadline}
    saturated = frozenset() if ignore_saturation else saturated_pools(config)
    excluded = exclude_pools | auth_excluded_pools(config)
    while True:
        choice = router.choose(
            review_stage, quotas, allowed_pools=config.runner_pools(review=True), level=level,
            saturated_pools=saturated, exclude_pools=excluded, tried=tried,
            avoid_models=avoid_models,
            avoid_pools=(*avoid_pools, _vendor_family_pools(worker_pool)),
        )
        if choice is None:
            return None
        arm = choice.arm
        key = f"{arm.pool}:{arm.model}"
        if (
            ignore_saturation
            or key not in deadlines
            or key in avoid_models
            or _claim_role_probe(config, review_stage, key, ts)
        ):
            break
        # The probe couldn't be claimed. Keep the route as a qualified fallback.
        avoid_models.add(key)
    cli = config.resolve_cli_model(arm.model, arm.effort, pool=arm.pool)
    return arm.pool, arm.model, cli, arm.effort, config.reviewer_commands[arm.pool]


def select_dual_red_team_reviewers(
    config: FactoryConfig,
    worker_pool: str | None,
    *,
    router: BanditRouter | None = None,
    quotas: dict[str, PoolQuotaSnapshot] | None = None,
    review_stage: str = "design_review",
    round_number: int = 1,
    now: float | None = None,
) -> list[tuple[str, str, str, str, tuple[str, ...]]]:
    """Use two distinct pools when available, preferring independent vendors."""
    chosen = []
    for _ in range(2):
        selected = select_cross_vendor_reviewer(
            config, worker_pool, router=router, quotas=quotas, review_stage=review_stage, now=now,
            exclude_pools={r[0] for r in chosen},
            avoid_pools=tuple(_vendor_family_pools(r[0]) for r in chosen),
        )
        if selected is None:
            break
        chosen.append(selected)
    return chosen


def _cli_auth_report(text: str) -> str | None:
    """The message of a CLI's own JSON error object naming a credential failure, never of a model reply."""
    try:
        report = json.loads(text)
    except ValueError:
        return None
    if not isinstance(report, dict) or "verdict" in report:
        return None
    denied = False
    if report.get("is_error") is True:  # `--output-format json` result envelope
        denied = report.get("api_error_status") in (401, "401")
        message = report.get("result") or report.get("error")
    elif report.get("type") in ("error", "turn.failed"):  # API error body or `--json` event
        message = report.get("error") or report.get("message")
    else:
        return None
    if isinstance(message, dict):
        message = ": ".join(str(message[key]) for key in ("type", "message") if message.get(key))
    message = str(message or "").strip()
    if denied:
        return message or "HTTP 401"
    return message if _CLI_AUTH_MESSAGE_RE.match(message) else None


def _cli_auth_failure(replies: tuple[str, ...], stderr: str, returncode: int) -> str | None:
    """The CLI's own report of a login failure, or None. Text quoted inside a reply never counts."""
    failed = returncode != 0
    for reply in replies:
        text = reply.strip()
        if not text:
            continue
        try:
            json.loads(text)
        except ValueError:
            lines = text.splitlines()
            head = "\n".join(lines[:-1])
            # Status lines or an event stream may precede the CLI's final report.
            if failed or not ("{" in head or "```" in head):
                message = _cli_auth_report(lines[-1])
                if message is not None:
                    return message
            # Plain diagnostics count only from a failed process that sent no JSON or quoted block.
            if failed and "{" not in text and "```" not in text:
                for line in reversed(lines[-5:]):
                    if _CLI_AUTH_LINE_RE.match(line):
                        return line
        else:
            message = _cli_auth_report(text)
            if message is not None:
                return message
    # Some CLIs echo the prompt and tool output to stderr: read only its closing lines.
    if failed:
        for line in reversed(stderr.rstrip().splitlines()[-5:]):
            if _CLI_AUTH_LINE_RE.match(line):
                return line
    return None


def _cli_auth_failed(replies: tuple[str, ...], stderr: str, returncode: int) -> bool:
    """Did the CLI itself report a login failure?"""
    return _cli_auth_failure(replies, stderr, returncode) is not None


def _model_routes(config: FactoryConfig, models: set[str]) -> set[str]:
    """A card's model name is shared across CLI routes and effort levels."""
    if models and config.model_cli_ids:
        # A local alias can also resolve to the same concrete CLI model.
        routes = {(arm.model, config.resolve_cli_model(arm.model, arm.effort, pool=arm.pool))
                  for arm in config.arms}
        ids = {cli for model, cli in routes if model in models}
        models = models | {model for model, cli in routes if cli in ids}
    return {card.card_key for card in config.model_cards if card.model in models}


def _invoke_one_cli_reviewer(
    *,
    selected: _Reviewer,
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
    review_stage: str = "diff_review",
    steward: bool = False,
    level: int | None = None,
    avoid_pools: tuple[set[str], ...] = (),
    exclude_pools: set[str] | frozenset[str] = frozenset(),
    _tried: set[str] | None = None,
    pending_cooldowns: deque[tuple[str, str, float, float]] | None = None,
    require_success: bool = False,
    retry_on_timeout: bool = False,
    track_attempt: Callable[[_Reviewer, float], AbstractContextManager[None]] | None = None,
    _timeout_error: subprocess.TimeoutExpired | None = None,
    deadline: float | None = None,
    codex_log: list[str] | None = None,
    before_attempt: Callable[[], None] | None = None,
) -> tuple[str, str, str, str]:
    # The self-repair caller identifies its independent review by this suffix.
    retry_on_timeout = retry_on_timeout or suffix == "_self_repair_review"
    timeout_error = _timeout_error
    # A previous part may have hit 429, or a concurrent process may have
    # claimed the last slot since selection. Retry only on eligible routes.
    tried = set(_tried or ())
    busy = set(exclude_pools)
    while True:
        if deadline is not None and time.monotonic() >= deadline:
            raise subprocess.TimeoutExpired(run_id, 900)
        auth_excluded = auth_excluded_pools(config)
        if selected is None:
            selected = select_cross_vendor_reviewer(
                config, worker_pool, router=router, quotas=quotas, review_stage=review_stage,
                now=now, steward=steward,
                level=level, tried=tried, avoid_pools=avoid_pools, exclude_pools=busy,
            ) if config is not None else None
            if selected is None:
                if timeout_error is not None:
                    raise timeout_error
                raise NoPoolSlot(f"no qualified {review_stage} runner with available capacity")
        route = selected
        reviewer_pool, reviewer_model, cli_model, reviewer_effort, argv_template = route
        selected = None
        model_key = f"{reviewer_pool}:{reviewer_model}"
        # A caller may reuse one selection across parts, after its login has since failed.
        if reviewer_pool in auth_excluded or (router is not None and model_key in router.cooled_models()):
            continue
        with reserve_slot(config, reviewer_pool) as acquired:
            if not acquired:
                busy.add(reviewer_pool)
                continue
            if before_attempt is not None:
                before_attempt()
            tried.add(model_key)
            tag = f"_{reviewer_pool}{suffix}" if suffix or len(reviewer_pool) else ""
            if timeout_error is not None:
                # A child of the timed-out launcher may still write to its old result path.
                tag += "_timeout_retry"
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
            timeout = 900 if deadline is None else min(900, deadline - time.monotonic())
            if timeout <= 0:
                raise subprocess.TimeoutExpired(argv, 900)
            call_started = time.time()
            try:
                with (
                    track_attempt(route, call_started) if track_attempt else nullcontext(),
                    (prompt_path.open("rb") if should_pipe_prompt_on_stdin(argv_template)
                     else nullcontext(subprocess.DEVNULL)) as stdin,
                ):
                    proc = subprocess.run(argv, cwd=str(run_dir), stdin=stdin,
                                          capture_output=True, timeout=timeout, check=False)
            except subprocess.TimeoutExpired as exc:
                if not retry_on_timeout:
                    raise
                result_path.unlink(missing_ok=True)
                if timeout_error is not None:
                    raise
                timeout_error = exc
                if config is not None:
                    tried.update(_model_routes(config, {reviewer_model}))
                busy = set(exclude_pools)
            else:
                break
    stdout_text = proc.stdout.decode("utf-8", errors="replace")
    if result_path.is_file() and result_path.stat().st_size > 0:
        raw_reply = result_path.read_text(encoding="utf-8", errors="replace")
    else:
        raw_reply = stdout_text
        if raw_reply:
            result_path.write_text(raw_reply, encoding="utf-8")
    if proc.stderr:
        (run_dir / f"review_stderr{tag}.txt").write_bytes(proc.stderr)
    stderr_text = proc.stderr.decode("utf-8", errors="replace") if proc.stderr else ""
    outer_cli_error = is_cli_error_output(raw_reply) or (bool(stderr_text) and is_cli_error_output(stderr_text))
    valid_json_reply = False
    if proc.returncode == 0 and raw_reply.strip() and not outer_cli_error:
        try:
            cards = config.model_cards if config is not None else ()
            unwrapped_probe, _ = unwrap_cli_output_and_usage(
                raw_reply, pool=reviewer_pool, model=reviewer_model,
                **({"cards": cards} if cards else {}),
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
    auth_message = _cli_auth_failure((stdout_text, raw_reply), stderr_text, proc.returncode)
    auth_failed = auth_message is not None
    cooldown_s = None if auth_failed or valid_json_reply else parse_429_cooldown_seconds(combined_probe, now=now)
    if auth_failed or cooldown_s is not None:
        if auth_failed:
            # The login is shared by every model in the pool.
            exclude_for_auth(config, reviewer_pool, auth_message)
            exclude_pools = exclude_pools | {reviewer_pool}
            failure = "authentication failed"
        else:
            if store is not None:
                store.record_model_cooldown(reviewer_pool, reviewer_model, cooldown_s, now=now)
            elif pending_cooldowns is not None:
                observed_at = time.time() if now is None else now
                pending_cooldowns.append((reviewer_pool, reviewer_model, cooldown_s, observed_at))
            if router is not None:
                router.mark_model_cooled_down(reviewer_pool, reviewer_model)
            failure = "hit model quota limit (429 usage_limit_reached)"
        result_path.unlink(missing_ok=True)
        nxt = select_cross_vendor_reviewer(
            config, worker_pool, router=router, quotas=quotas, review_stage=review_stage,
            now=now, steward=steward,
            level=level, tried=tried, avoid_pools=avoid_pools, exclude_pools=exclude_pools,
        ) if config is not None else None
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
                review_stage=review_stage, steward=steward, level=level, avoid_pools=avoid_pools,
                exclude_pools=exclude_pools, _tried=tried, pending_cooldowns=pending_cooldowns,
                require_success=require_success, retry_on_timeout=retry_on_timeout,
                track_attempt=track_attempt, _timeout_error=timeout_error, deadline=deadline,
                codex_log=codex_log, before_attempt=before_attempt,
            )
        raise RuntimeError(f"cold adversarial reviewer ({reviewer_pool}:{reviewer_model}) {failure}")
    if valid_json_reply:
        resolve_sign_in_notice(config, reviewer_pool, started_at=call_started)
    if require_success and proc.returncode != 0:
        raise RuntimeError(f"recovery role process failed with exit {proc.returncode}")
    if proc.returncode != 0:
        stderr_tail = stderr_text[-300:]
        raise RuntimeError(
            f"cold adversarial reviewer ({reviewer_pool}:{reviewer_model}) failed rc={proc.returncode}: {stderr_tail}"
        )
    if reviewer_pool == "codex" and codex_log is not None:
        # Use the finished attempt's stderr even when a retry changes its file tag.
        codex_log.append(stderr_text)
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
    """Classify a part reply's attestation.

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
    if evidence.get("verdict") in ("approve", "reject") and evidence.get("reviewed_part") == receipt:
        return "ok"
    return "missing"


def _attests_patch(reply: str, token: str) -> bool:
    """True only when the reviewer affirmatively returned the token for the exact patch it was shown."""
    return bool(token) and decode_reviewer_json(reply).get("reviewed_patch") == token


def _chair_feedback(
    decision: ChairDecision, reports: list[_ReviewEntry | None], *, multipart: bool,
) -> list[_ReviewEntry]:
    """Reviewer outcomes a Chair ruling supports; repeated reports never multiply them.

    Approval penalizes each overruled arm once, with its usage and duration summed.
    Rejection credits each distinct upheld finding at most once. `reports[n - 1]` is
    this review's entry behind report [Rn], or None for a historical finding.
    Escalation adjudicates nothing.
    """
    def real(entry: _ReviewEntry | None) -> bool:
        return entry is not None and entry[0] not in {"injected", "mechanical"}

    current = [entry for entry in reports if real(entry)]
    if decision.final_verdict == "approve":
        arms: dict[tuple[str, str, str], _ReviewEntry] = {}
        for entry in current:
            total = arms.get(entry[:3])
            if total is not None:
                seen, more = total[6], entry[6]
                usage = UsageMetrics(
                    uncached_input_tokens=seen.uncached_input_tokens + more.uncached_input_tokens,
                    cached_tokens=seen.cached_tokens + more.cached_tokens,
                    cache_write_tokens=seen.cache_write_tokens + more.cache_write_tokens,
                    output_tokens=seen.output_tokens + more.output_tokens,
                    est_cost_usd=round(seen.est_cost_usd + more.est_cost_usd, 6),
                    cost_reliable=(seen.cost_reliable or seen.est_cost_usd <= 0.0)
                    and (more.cost_reliable or more.est_cost_usd <= 0.0),
                )
                entry = (*total[:6], usage, total[7] + entry[7])
            arms[entry[:3]] = entry
        return list(arms.values())
    if decision.final_verdict != "reject" or not decision.upheld:
        return []
    if len(current) == 1 and not multipart:
        return current
    # With several reports, only an explicit [Rn] citation says whose finding was upheld.
    credited: dict[str, _ReviewEntry] = {}
    for ruling in decision.upheld:
        defect = " ".join(re.sub(r"\[R\d+\]", " ", ruling.finding).split()).casefold() or ruling.directive
        for number in map(int, re.findall(r"\[R(\d+)\]", ruling.finding)):
            if 0 < number <= len(reports) and real(reports[number - 1]):
                credited.setdefault(defect, reports[number - 1])
                break
    return list(credited.values())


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
    active_supersessions: list[dict[str, Any]] | None = None,
    atomic_siblings: list[WorkItemRow] | tuple[WorkItemRow, ...] = (),
    downstream_slices: list[WorkItemRow] | tuple[WorkItemRow, ...] = (),
    proxy_decisions: list[dict[str, Any]] | tuple[dict[str, Any], ...] = (),
    receipt: str = "",
    require_split_rationale: bool = False,
    patch_token: str = "",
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
    additional_fields = ""
    if require_split_rationale:
        additional_fields += ', "split_recommendation": "<buildable cut or why the edits belong together>"'
        wt_header += "Advisory size warning. Explain the split recommendation for this review.\n"
    if receipt:
        additional_fields += f', "reviewed_part": "{receipt}"'
    attestation = ""
    if patch_token:
        additional_fields += ', "reviewed_patch": "<coverage token printed after the diff, else empty>"'
        # After the diff, so a read that stops early never sees it.
        attestation = (
            f"Coverage token for this exact pinned patch: {patch_token}\n"
            "Read every added AND deleted line of the diff above, paging through anything your tools truncate "
            "or elide; a diff stat, summary, sample or split rationale is not a read. Copy the token into "
            '`reviewed_patch` only if that is true. After a truncated, sampled or partial read set it to "" '
            "and the Factory will review the patch in parts. Never report your own incomplete read as a "
            "finding: the empty token is how you say so.\n"
        )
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
        out_of_bounds_ledger=(format_proxy_decisions_context(proxy_decisions)
                              + format_out_of_bounds_ledger(settled_out_of_bounds or [])
                              + format_superseded_rulings_ledger(active_supersessions or [])),
        design_section=design_section,
        claude_md_text=claude_md_text.strip(),
        memory_section=memory_section,
        worktree_header=wt_header,
        diff_stat=diff_stat.strip(),
        clipped_diff=clipped_diff,
    ) + attestation


def _review_unified_diff(worktree_path: Path, base_sha: str, head_sha: str) -> str:
    return subprocess.run(
        ["git", "--no-replace-objects", "-C", str(worktree_path), "diff", "--no-renames", "--no-ext-diff", "--no-textconv",
         "--no-color", base_sha, head_sha, "--"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout


def review_diff_sha256(worktree_path: Path, base_sha: str, head_sha: str) -> str | None:
    """The diff identity stored on a review row, or None when the range cannot be diffed."""
    try:
        return hashlib.sha256(_review_unified_diff(worktree_path, base_sha, head_sha).encode("utf-8")).hexdigest()
    except (OSError, subprocess.SubprocessError):
        return None


def review_waits_for_capacity(
    config: FactoryConfig, store: FactoryStore, worktree_path: Path, review_stage: str,
) -> bool:
    """A diff review that runs the extended quality check needs the checkout disk floor."""
    if review_stage != "diff_review" or not (worktree_path / _EXTENDED_QUALITY_SCRIPT).is_file():
        return False
    from .worker import landing_capacity_blocked
    return landing_capacity_blocked(config, store)


def can_resume_timeout_exhausted_review(
    config: FactoryConfig,
    store: FactoryStore,
    router: BanditRouter | None,
    *,
    run: dict[str, Any],
    row: WorkItemRow,
    handoff: dict[str, Any],
    worktree_path: Path,
    quotas: dict[str, PoolQuotaSnapshot] | None,
    reviewer_fn: Callable[[str, WorkItemRow, str], str] | None = None,
    now: float | None = None,
    exclude_pools: set[str] | frozenset[str] = frozenset(),
    chosen_pool: list[str] | None = None,
) -> bool:
    """Return True when a timeout-exhausted candidate can resume via whole-patch or multipart review."""
    if reviewer_fn is not None:
        return True
    if not config.reviewer_commands:
        return False
    review_stage = "design_review" if str(run.get("stage") or row.pipeline_stage) == "design" else "diff_review"
    run_id = str(run["run_id"])
    base_sha = str(handoff["base_sha"])
    head_sha = str(handoff["head_sha"])
    try:
        unified_diff = _review_unified_diff(worktree_path, base_sha, head_sha)
    except (OSError, subprocess.SubprocessError):
        return False
    if not unified_diff:
        return False
    diff_sha256 = hashlib.sha256(unified_diff.encode("utf-8")).hexdigest()
    if diff_sha256 != handoff["diff_sha256"]:
        return False
    reconciliation = store.reconciliation_for_run(run_id)
    chord_compacted = unified_diff if reconciliation else _compact_versioned_chord_diff(
        worktree_path, base_sha, head_sha, unified_diff)
    rename_compacted = (
        _compact_exact_renames(worktree_path, base_sha, head_sha, chord_compacted)
        if not reconciliation and len(chord_compacted) > MAX_REVIEW_DIFF_CHARS
        else chord_compacted
    )
    review_diff = (
        _compact_whole_file_deletions(base_sha, rename_compacted)
        if not reconciliation and len(rename_compacted) > MAX_REVIEW_DIFF_CHARS
        else rename_compacted
    )
    spec_sha = chair_spec_identity(row)
    active_sups = store.active_supersessions(row.item, spec_sha256=spec_sha)
    needs_part_review = review_diff != rename_compacted or len(review_diff) > MAX_REVIEW_DIFF_CHARS
    identity = (run_id, row.item, review_stage, sealed_review_spec_identity(row), base_sha, head_sha, diff_sha256)
    if handoff.get("source_review_id"):
        identity += (f"reconciled:{handoff['source_review_id']}",)
    if active_sups:
        identity += (json.dumps(active_sups, sort_keys=True),)
    patch_token = "" if needs_part_review else _coverage_receipt(identity, "patch", review_diff)
    overview_receipt = _coverage_receipt(identity, f"overview:0:{MAX_REVIEW_DIFF_CHARS}", review_diff)
    has_saved_overview = store._conn.execute(
        """SELECT 1 FROM reviews WHERE run_id=? AND item=? AND stage=? AND spec_sha256=?
           AND review_base_sha=? AND review_head_sha=? AND diff_sha256=? LIMIT 1""",
        (run_id, row.item, f"{review_stage}_coverage", spec_sha, base_sha, head_sha, overview_receipt),
    ).fetchone() is not None
    timed_out_models: set[str] = set()
    if review_stage == "diff_review" and (bool(patch_token) or not has_saved_overview):
        timeout_token = patch_token or overview_receipt
        timeout_detail = f"error:TimeoutExpired:{timeout_token}"
        legacy = "error:TimeoutExpired" if not handoff.get("source_review_id") else None
        timed_out_models.update(r["model"] for r in store._conn.execute(
            """SELECT DISTINCT model FROM role_arm_outcomes WHERE run_id=? AND item=?
               AND melody_class='diff_review' AND succeeded=0 AND detail IN (?, ?)""",
            (run_id, row.item, timeout_detail, legacy),
        ))
    worker_pool = run.get("pool") or None
    round_number = int(run.get("round_number") or row.round_count or 1)
    tried = _model_routes(config, timed_out_models) if review_stage == "diff_review" else frozenset()
    selected = select_cross_vendor_reviewer(
        config,
        worker_pool,
        router=router,
        quotas=quotas,
        review_stage=review_stage,
        level=row.routing_level,
        round_number=round_number,
        exclude_pools=exclude_pools,
        now=now,
        tried=tried,
    )
    if selected is not None:
        if chosen_pool is not None:
            chosen_pool.append(selected[0])
        return True
    if review_stage == "diff_review" and len(review_diff) > REVIEW_PART_CHARS and not has_saved_overview:
        fallback_selected = select_cross_vendor_reviewer(
            config,
            worker_pool,
            router=router,
            quotas=quotas,
            review_stage=review_stage,
            level=row.routing_level,
            round_number=round_number,
            exclude_pools=exclude_pools,
            now=now,
            tried=frozenset(),
        )
        if fallback_selected is not None:
            if chosen_pool is not None:
                chosen_pool.append(fallback_selected[0])
            return True
    return False


_COMPLETION_LOG_CHARS = 16_000
_COMPLETION_JOB_LOG_LINES = 120
_MAX_COMPLETION_JOBS = 12


def _tail(path: Path, limit: int = _COMPLETION_LOG_CHARS) -> str:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return f"(no readable file at {path})"
    return f"File: {path} ({len(text)} chars, last {min(limit, len(text))} shown)\n{text[-limit:]}"


def _completion_test_logs(config: FactoryConfig, run: dict[str, Any], worktree_path: Path) -> str:
    """Finished Cargo jobs for the pinned tree since this run began, those that captured exactly this checkout first."""
    from .split_review_cargo import _capture_fingerprint, cargo_offload_dir, cargo_receipts, receipt_output

    receipts = list(cargo_receipts(cargo_offload_dir(config), worktree_path, run["head_sha"], after=run["started_at"]))
    if not receipts:
        return "(no Cargo job finished for this commit since the worker started; see the worker report and log)"
    clean = _capture_fingerprint(worktree_path)
    receipts.sort(key=lambda r: (r.fingerprint != clean, -(r.retained_at or 0.0)))
    blocks = []
    for receipt in receipts[:_MAX_COMPLETION_JOBS]:
        log = receipt_output(config, receipt, lambda stream: "".join(deque(stream, _COMPLETION_JOB_LOG_LINES)))
        blocks.append(
            f"Job {receipt.job}: cargo {' '.join(receipt.args)}\nexit_code={receipt.exit_code} checkout={receipt.checkout} "
            f"captured_source_is_this_exact_commit={receipt.fingerprint == clean}\n"
            f"{(log or '(log not readable)')[-_COMPLETION_LOG_CHARS:]}")
    if len(receipts) > len(blocks):
        blocks.append(f"({len(receipts) - len(blocks)} further jobs are not shown)")
    return "\n\n".join(blocks)


def _landed_prerequisite_context(store: FactoryStore, completion: GapCompletion, worktree_path: Path) -> str:
    """Each waited-on prerequisite's sealed spec, approving review and landed diff."""
    blocks = []
    for landed in completion.prerequisites:
        target = store.get_item(landed.item)
        receipt = store._conn.execute(
            "SELECT base_sha FROM factory_landing_receipts WHERE candidate_sha=?", (landed.head_sha,)).fetchone()
        base = receipt["base_sha"] if receipt else subprocess.check_output(
            ["git", "-C", str(worktree_path), "rev-parse", f"{landed.head_sha}^"], text=True).strip()
        paths = subprocess.check_output(
            ["git", "-C", str(worktree_path), "diff", "--name-only", "--no-renames", base, landed.head_sha], text=True)
        header, diff = review_diff_context(
            _review_unified_diff(worktree_path, base, landed.head_sha), worktree_path=worktree_path,
            changed_paths=tuple(paths.splitlines()), base_sha=base, head_sha=landed.head_sha,
            max_diff_chars=MAX_REVIEW_DIFF_CHARS // len(completion.prerequisites))
        review = store._conn.execute(
            "SELECT * FROM reviews WHERE item=? AND verdict='approve' AND stage NOT GLOB '*_coverage' "
            "ORDER BY id DESC LIMIT 1", (landed.item,)).fetchone()
        verdict = (f"Review #{review['id']} ({review['stage']}, {review['reviewer_pool']}:{review['reviewer_model']}): "
                   f"{review['notes']}" if review else "(no recorded approval)")
        blocks.append(
            f"--- BEGIN LANDED PREREQUISITE {landed} ---\n"
            f"Sealed spec {landed.spec_sha256}:\n{(target.spec_text or '').strip()}\n\nApproving review:\n{verdict}\n\n"
            f"Landed diff (a batch landing can include other items' work):\n{header}{diff}\n"
            f"--- END LANDED PREREQUISITE {landed.item} ---\n")
    return "\n".join(blocks)


def _completion_verdict(reply: str, receipt: str) -> tuple[str, str, str]:
    """Accept an approval only with an explicit full-spec confirmation and evidence for every listed point."""
    parsed = decode_reviewer_json(reply)
    verdict, reason, notes = validate_reviewer_verdict(parsed)
    missing = []
    if parsed.get("reviewed_completion") != receipt:
        missing.append("completion token missing or wrong")
    if parsed.get("full_spec_verified") is not True:
        missing.append("full spec not confirmed")
    evidence = {}
    for field, required in (("acceptance", ("met",)), ("non_goals", ("met",)), ("required_tests", ("ran", "met"))):
        entries = evidence[field] = parsed.get(field)
        if not isinstance(entries, list) or not entries:
            missing.append(f"no {field} evidence")
            continue
        for entry in entries:
            if (not isinstance(entry, dict) or any(entry.get(key) is not True for key in required)
                    or any(not isinstance(entry.get(key), str) or not entry[key].strip()
                           for key in ("criterion", "evidence"))):
                missing.append(f"{field} entry unmet or without evidence: {json.dumps(entry)[:300]}")
    recorded = json.dumps(evidence, ensure_ascii=False)
    if _SPOT_CHECK_RE.search(notes) or _SPOT_CHECK_RE.search(recorded):
        missing.append("a sampled check is not full verification")
    if verdict == "approve" and missing:
        verdict, reason = "reject", "unverified_claim"
        notes = f"Incomplete completion review: {'; '.join(missing)}. Reviewer notes: {notes}"
    return verdict, reason, f"{notes}\nChecked evidence: {recorded}"


def _review_gap_completion(
    *, config: FactoryConfig, store: FactoryStore, completion: GapCompletion, run: dict[str, Any], item: WorkItemRow,
    worktree_path: Path, worker_pool: str | None, router: BanditRouter | None,
    quotas: dict[str, PoolQuotaSnapshot] | None, reviewer_fn: Callable[[str, WorkItemRow, str], str] | None,
    finish_review: Callable[..., Any], diff_sha256: str, deadline: float | None, now: float | None,
) -> ReviewOutcome:
    """One independent cold review of a parent's full sealed spec at a commit that already holds its gap repair.

    A reviewer that cannot run or answer raises, exactly as for a patch review, and is never a verdict.
    """
    from .development_plans import get_plan, review_context as development_review_context

    started = time.time()
    run_id, head_sha, spec_sha = completion.run_id, completion.head_sha, completion.spec_sha256
    pool, model, effort, usage = "injected", "injected-cold-reviewer", "high", UsageMetrics()
    try:
        development_context = development_review_context(store, config, run_id)
    except ValueError as error:
        # A pause rewrites the diagnosis note this plan was pinned to, which says nothing about the landed commit.
        plan = get_plan(store, run_id) or {}
        development_context = (
            f"\nDEVELOPMENT PLAN NOT CURRENT (advisory only, not a finding about the pinned commit): {error}\n"
            f"Plan: {plan.get('plan_json')}\nReported progress: {plan.get('progress_json')}\n")
    run_dir = config.effective_runs_dir / run_id
    gap, resolution = store.latest_score_gap(item.item), store.score_gap_resolution(completion.gap_id)
    supersessions = store.active_supersessions(item.item, spec_sha256=spec_sha)
    values = dict(
        item=item.item, spec_sha256=spec_sha, head_sha=head_sha, worktree_path=worktree_path,
        spec_block=item.spec_text.strip(),
        design_section=(f"--- BEGIN APPROVED DESIGN ---\n{design}\n--- END APPROVED DESIGN ---\n\n"
                        if (design := (item.design_text or "").strip()) else ""),
        binding_rulings=(
            format_proxy_decisions_context(store.effective_proxy_decisions(item.item))
            + format_out_of_bounds_ledger(store.settled_out_of_bounds_topics(item.item, spec_sha256=spec_sha))
            + format_superseded_rulings_ledger(supersessions)
            + format_prior_chair_rulings_context(
                [r for r in store.list_chair_rulings(item=item.item) if r["spec_sha256"] == spec_sha], supersessions)),
        gap_block=(f"Gap #{gap['id']}: {gap['construct']}\n{gap['why']}\nRepro: {gap['repro']}\n"
                   f"Resolution #{resolution['id']}: {resolution['evidence']}"),
        prerequisites=_landed_prerequisite_context(store, completion, worktree_path),
        worker_report=(f"{_tail(run_dir / 'worker_result.txt')}\n\n{_tail(run_dir / 'worker.log')}\n"
                       f"{development_context}"),
        test_logs=_completion_test_logs(config, run, worktree_path),
    )
    receipt = hashlib.sha256(render_prompt("gap_completion_review", receipt="", **values).encode()).hexdigest()
    prompt = render_prompt("gap_completion_review", receipt=receipt, **values)
    if reviewer_fn is not None:
        reply = reviewer_fn(prompt, item, "")
    else:
        selected = select_cross_vendor_reviewer(
            config, worker_pool, router=router, quotas=quotas, review_stage="diff_review", level=item.routing_level, now=now)
        if selected is None:
            raise NoPoolSlot("no independent reviewer is available for this gap completion")
        pool, model, _, effort, _ = selected
        run_dir.mkdir(parents=True, exist_ok=True)
        prompt_path = run_dir / "gap_completion_prompt.md"
        prompt_path.write_text(prompt, encoding="utf-8")
        codex_log: list[str] = []
        try:
            pool, model, effort, raw = _invoke_one_cli_reviewer(
                selected=selected, run_dir=run_dir, prompt_path=prompt_path, worktree_path=worktree_path,
                git_common=subprocess.check_output(
                    ["git", "-C", str(worktree_path), "rev-parse", "--path-format=absolute", "--git-common-dir"],
                    text=True).strip(),
                run_id=run_id, item_id=item.item, suffix=f"_gap_completion_{uuid4().hex}", config=config, store=store,
                router=router, quotas=quotas, worker_pool=worker_pool, review_stage="diff_review",
                level=item.routing_level, now=now, require_success=True, retry_on_timeout=True, deadline=deadline,
                codex_log=codex_log)
            reply, usage = unwrap_cli_output_and_usage(
                raw, log_text="".join(codex_log), pool=pool, model=model, cards=config.model_cards,
                codex_session_dir=config.pools["codex"].session_dir if "codex" in config.pools else None,
                started_at=started)
            decode_reviewer_json(reply)
        except (subprocess.SubprocessError, RuntimeError, ValueError, OSError) as exc:
            store.record_role_arm_outcome(
                run_id=run_id, item=item.item, melody_class="diff_review", pool=pool, model=model, effort=effort,
                succeeded=False, duration_sec=time.time() - started, detail=f"error:{type(exc).__name__}", now=now)
            raise
    verdict, reason, notes = _completion_verdict(reply, receipt)
    if _git(worktree_path, "rev-parse", "HEAD") != head_sha or _git(worktree_path, "status", "--porcelain") != "":
        raise RuntimeError("cold reviewer unexpectedly mutated worker worktree; aborting review")
    ended = time.time()
    store.record_phase_span(run_id=run_id, item=item.item, phase="adversarial_review", started_at=started, ended_at=ended,
                            detail=f"{COMPLETION_STAGE}:{pool}:{model}:{verdict}:{reason}")
    finish_review(
        run_id=run_id, item=item.item, stage=COMPLETION_STAGE, reviewer_pool=pool, reviewer_model=model,
        reviewer_effort=effort, spec_sha256=spec_sha, diff_sha256=diff_sha256, review_base_sha=head_sha,
        review_head_sha=head_sha, verdict=verdict, rejection_reason=reason, notes=notes, duration_sec=ended - started,
        input_tokens=usage.uncached_input_tokens, cached_tokens=usage.cached_tokens, output_tokens=usage.output_tokens,
        est_cost_usd=usage.est_cost_usd, cost_reliable=usage.cost_reliable, now=now)
    return ReviewOutcome(verdict=verdict, rejection_reason=reason, notes=notes, reviewer_pool=pool, reviewer_model=model,
                         diff_sha256=diff_sha256, changed_paths=(), duration_sec=ended - started, completion=completion)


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
    fresh_review_parts: list[dict[str, Any]] | None = None,
    recovery_identity: str | None = None,
    deadline: float | None = None,
    prior_findings: tuple[tuple[str, str, str, str], ...] = (),
) -> ReviewOutcome:
    """Run mechanical diff checks + cold adversarial diff review and persist to SQLite."""
    if store.db_path.resolve() != config.state_db_path.resolve():
        raise RuntimeError(
            f"Factory bypass blocked: store.db_path ({store.db_path}) != canonical config.state_db_path "
            f"({config.state_db_path}). Run reviews exclusively via Dispatcher.tick()."
        )
    run = store.get_run(run_id)
    if recovery_identity is not None and (
        not run or run["status"] != "failed" or not record_final_review or not record_final_chair
    ):
        raise ValueError("Terminal review recovery requires a failed run and deferred publication")
    if reviewer_fn is None and config.reviewer_commands and run is None:
        raise RuntimeError(
            f"Factory bypass blocked: run_id {run_id!r} is not a Dispatcher-recorded run in {store.db_path}. "
            "Never invoke review_completed_run from ad-hoc scripts outside Dispatcher."
        )
    finish_review = record_final_review or store.record_review

    # A re-review of an already successful run must start from scratch.
    # Publishing even one arm early would supersede its pinned final review.
    def record_part(**record):
        if fresh_review_parts is None:
            store.record_review(**record)
        else:
            fresh_review_parts.append(record)

    t0 = time.time()
    spec_sha = chair_spec_identity(item)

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
        ["git", "--no-replace-objects", "-C", str(worktree_path), "diff", "--name-only", "--no-renames", base_sha, head_sha],
        capture_output=True,
        text=True,
        check=True,
    )
    changed_paths = tuple(p.strip() for p in names_proc.stdout.splitlines() if p.strip())
    unified_diff = _review_unified_diff(worktree_path, base_sha, head_sha)
    diff_sha256 = hashlib.sha256(unified_diff.encode("utf-8")).hexdigest()
    handoff = store.review_handoff(run_id)
    if handoff and (
        (handoff["base_sha"], handoff["head_sha"], handoff["spec_identity"], handoff["diff_sha256"])
        != (base_sha, head_sha, sealed_review_spec_identity(item), diff_sha256)
    ):
        raise RuntimeError("requested review does not match the pinned handoff")

    # Re-verify SQLite spec integrity if present
    if item.requires_spec and item.spec_text:
        validated = validate_acceptance_spec(item.spec_text, approved_by=item.spec_approved_by)
        if item.spec_sha256 and validated.spec_sha256 != item.spec_sha256:
            raise ValueError(f"SQLite spec_sha256 mismatch on {item.item}")

    # Layer 1: Non-empty diff + Sealed SQLite allowed_languages + docs/plan-reviews tamper check
    if not changed_paths or not unified_diff:
        # Only a landed gap prerequisite can make "nothing left to change" a claim worth one independent review.
        completion = (
            gap_completion_evidence(store, config, run_id)
            if run and review_stage == "diff_review" and recovery_identity is None else None
        )
        prior = recorded_completion_review(store, completion) if completion else None
        t1 = time.time()
        store.record_phase_span(
            run_id=run_id,
            item=item.item,
            phase="sealed_diff_check",
            started_at=t0,
            ended_at=t1,
            detail="empty_diff:gap_completion" if completion and not prior else "rejected:empty_diff",
        )
        if completion and not prior:
            return _review_gap_completion(
                config=config, store=store, completion=completion, run=run, item=item, worktree_path=worktree_path,
                worker_pool=worker_pool, router=router, quotas=quotas, reviewer_fn=reviewer_fn,
                finish_review=finish_review, diff_sha256=diff_sha256, deadline=deadline, now=now)
        notes = "Worker produced zero file changes between base_sha and head_sha."
        if prior:
            notes += (f" Completion review #{prior['id']} already judged this spec at this commit "
                      f"({prior['verdict']}): {prior['notes']}")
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
        ["git", "--no-replace-objects", "-C", str(worktree_path), "diff", "--name-only",
         "--diff-filter=D", "--no-renames", base_sha, head_sha],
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
            review_base_sha=base_sha,
            review_head_sha=head_sha,
            stage=review_stage,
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
    stub_hits = scan_diff_for_production_stubs(
        unified_diff,
        worktree_path=worktree_path,
        head_sha=head_sha,
        rust_stub_analyzer_cmd=config.rust_stub_analyzer_cmd,
    )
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

    if review_waits_for_capacity(config, store, worktree_path, review_stage):
        raise RuntimeError("Checkout filesystem is below the disk floor before extended quality check")
    ext_quality_script = worktree_path / _EXTENDED_QUALITY_SCRIPT
    if review_stage == "diff_review" and ext_quality_script.is_file():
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
            # A gate that could not run has not passed: refuse before cold review.
            eq_rc = 1
            eq_out = _extended_quality_exec_failure(exc)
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

    # Layer 3: Cold subtractive & runtime pre-screen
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
    recovering = recovery_identity is not None
    settled_oob = store.settled_out_of_bounds_topics(item.item, spec_sha256=spec_sha)
    active_sups = store.active_supersessions(item.item, spec_sha256=spec_sha)
    proxy_decs = store.effective_proxy_decisions(item.item)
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
    reconciliation = store.reconciliation_for_run(run_id)
    # Keep every line of a reconciled patch, including in multipart review.
    chord_compacted = unified_diff if reconciliation else _compact_versioned_chord_diff(
        worktree_path, base_sha, head_sha, unified_diff)
    rename_compacted = (
        _compact_exact_renames(worktree_path, base_sha, head_sha, chord_compacted)
        if not reconciliation and len(chord_compacted) > MAX_REVIEW_DIFF_CHARS
        else chord_compacted
    )
    review_diff = (
        _compact_whole_file_deletions(base_sha, rename_compacted)
        if not reconciliation and len(rename_compacted) > MAX_REVIEW_DIFF_CHARS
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
        active_supersessions=active_sups,
        atomic_siblings=atomic_sibs,
        downstream_slices=downstream_slices,
        proxy_decisions=proxy_decs,
    )

    from .retrospective_split import slice_scope_context
    slice_context = slice_scope_context(store, item.item)
    needs_part_review = recovering or review_diff != rename_compacted or len(review_diff) > MAX_REVIEW_DIFF_CHARS
    large_review = bool(reconciliation) or _large_review(distinct_paths, len(unified_diff), len(review_diff))
    part_only_fallback = False
    part_fallback: _Reviewer | None = None

    # Keep coverage in the existing review log, with a stage that cannot serve
    # as a landing verdict. The versioned digest excludes legacy, unbound rows.
    coverage_stage = f"{review_stage}_coverage"
    identity = (run_id, item.item, review_stage, sealed_review_spec_identity(item), base_sha, head_sha, diff_sha256)
    if handoff and handoff["source_review_id"]:
        identity += (f"reconciled:{handoff['source_review_id']}",)
    if active_sups:
        identity += (json.dumps(active_sups, sort_keys=True),)
    if recovering:
        identity += (f"recovery:{recovery_identity}",)
    # Only a review that could approve on its own is asked to attest the whole patch.
    patch_token = "" if needs_part_review else _coverage_receipt(identity, "patch", review_diff)
    prompt = build_cold_review_prompt(
        unified_diff=review_diff, require_split_rationale=large_review, patch_token=patch_token, **prompt_args,
    ) + development_context + slice_context
    saved: dict[str, list[_ReviewEntry]] = {}
    saved_rows = () if fresh_review_parts is not None else store._conn.execute(
        """SELECT * FROM reviews WHERE run_id=? AND item=? AND stage=? AND spec_sha256=?
           AND review_base_sha=? AND review_head_sha=? ORDER BY id""",
        (run_id, item.item, coverage_stage, spec_sha, base_sha, head_sha),
    )
    for row in saved_rows:
        usage = UsageMetrics(
            uncached_input_tokens=row["input_tokens"], cached_tokens=row["cached_tokens"],
            output_tokens=row["output_tokens"], est_cost_usd=row["est_cost_usd"],
            cost_reliable=bool(row["cost_reliable"]),
        )
        saved.setdefault(row["diff_sha256"], []).append((
            row["reviewer_pool"], row["reviewer_model"], row["reviewer_effort"], row["verdict"],
            row["rejection_reason"], row["notes"], usage, row["duration_sec"],
        ))

    def _save_coverage(receipt: str, entry: _ReviewEntry) -> None:
        pool, model, effort, verdict, reason, notes, usage, duration = entry
        record_part(
            run_id=run_id, item=item.item, stage=coverage_stage, spec_sha256=spec_sha,
            review_base_sha=base_sha, review_head_sha=head_sha, diff_sha256=receipt,
            reviewer_pool=pool, reviewer_model=model, reviewer_effort=effort,
            verdict=verdict, rejection_reason=reason, notes=notes, duration_sec=duration,
            input_tokens=usage.uncached_input_tokens, cached_tokens=usage.cached_tokens,
            output_tokens=usage.output_tokens, est_cost_usd=usage.est_cost_usd,
            cost_reliable=usage.cost_reliable,
            update_item_verdict=False, now=now,
        )
        saved.setdefault(receipt, []).append(entry)

    overview_receipts = [
        _coverage_receipt(identity, f"overview:{i}:{MAX_REVIEW_DIFF_CHARS}", review_diff)
        for i in range(2)
    ]
    can_part_fallback = (
        review_stage == "diff_review"
        and not recovering
        and reviewer_fn is None
        and len(review_diff) > REVIEW_PART_CHARS
        and overview_receipts[0] not in saved
    )
    overview_timeout_tracked = (
        review_stage == "diff_review"
        and not recovering
        and reviewer_fn is None
        and (bool(patch_token) or overview_receipts[0] not in saved)
    )
    timeout_token = patch_token or overview_receipts[0]
    timeout_detail = f"error:TimeoutExpired:{timeout_token}"
    timed_out_models: set[str] = set()
    if overview_timeout_tracked:
        # Older single-session reviews logged only the run and role. Accept those
        # observations only for the original, verified, immutable worker handoff.
        legacy = "error:TimeoutExpired" if handoff and not handoff["source_review_id"] else None
        timed_out_models.update(row["model"] for row in store._conn.execute(
            """SELECT DISTINCT model FROM role_arm_outcomes WHERE run_id=? AND item=?
               AND melody_class='diff_review' AND succeeded=0 AND detail IN (?, ?)""",
            (run_id, item.item, timeout_detail, legacy),
        ))
    attempt = uuid4().hex

    codex_sdir = config.pools["codex"].session_dir if "codex" in config.pools else None

    def _record_role_error(
        role_cls: str,
        pool: str,
        model: str,
        effort: str,
        dur_s: float,
        exc: Exception,
        *, detail: str | None = None,
    ) -> None:
        store.record_role_arm_outcome(
            run_id=run_id,
            item=item.item,
            melody_class=role_cls,
            pool=pool,
            model=model,
            effort=effort,
            succeeded=False,
            duration_sec=dur_s,
            detail=detail or f"error:{type(exc).__name__}",
            now=now,
        )
        if router is not None:
            router.record_outcome(
                f"{role_cls}:{model}:{effort}:{pool}",
                learning_eligible=store.run_in_active_learning_period(run_id),
                clean_land=False,
                wall_minutes=max(0.1, dur_s / 60.0),
            )

    # SQLite belongs to the calling thread. Child threads immediately cool the
    # shared router, then the owner persists their observations even on error.
    owner_thread = get_ident()
    pending_cooldowns: deque[tuple[str, str, float, float]] = deque()
    pending_role_errors: deque[tuple[str, str, str, str, float, Exception]] = deque()

    @contextmanager
    def _review_threads(count: int) -> Iterator[ThreadPoolExecutor]:
        try:
            with ThreadPoolExecutor(max_workers=count) as executor:
                yield executor
        finally:
            while pending_cooldowns:
                pool, model, seconds, observed_at = pending_cooldowns.popleft()
                store.record_model_cooldown(pool, model, seconds, now=observed_at)
            while pending_role_errors:
                err_role, err_pool, err_model, err_effort, err_dur, err_exc = pending_role_errors.popleft()
                _record_role_error(err_role, err_pool, err_model, err_effort, err_dur, err_exc)

    def _invoke_tracked_reviewer(
        sel: _Reviewer,
        *,
        r_dir: Path,
        p_path: Path,
        g_common: str,
        role_cls: str,
        suffix: str = "",
        other_review_pools: frozenset[str] = frozenset(),
        retry_on_timeout: bool = False,
    ) -> tuple[str, str, str, str, UsageMetrics, float]:
        t_arm0 = time.time()
        in_worker_thread = get_ident() != owner_thread
        codex_log: list[str] = []
        whole_patch = overview_timeout_tracked and role_cls == "diff_review" and not suffix

        @contextmanager
        def track_attempt(route: _Reviewer, started: float) -> Iterator[None]:
            # Attribute failures and elapsed time to the CLI that actually ran.
            nonlocal sel, t_arm0
            sel, t_arm0 = route, started
            try:
                yield
            except subprocess.TimeoutExpired as exc:
                # Commit before failover in case the detached process exits mid-retry.
                timed_out_models.add(route[1])
                _record_role_error(role_cls, route[0], route[1], route[3],
                                   max(0.01, time.time() - started), exc, detail=timeout_detail)
                raise

        try:
            p_i, m_i, eff_i, raw_i = _invoke_one_cli_reviewer(
                selected=sel,
                run_dir=r_dir,
                prompt_path=p_path,
                worktree_path=worktree_path,
                git_common=g_common,
                run_id=run_id,
                item_id=item.item,
                suffix=f"{suffix}_{attempt}" if retry_on_timeout else suffix,
                config=config,
                store=None if in_worker_thread else store,
                pending_cooldowns=pending_cooldowns,
                router=router,
                quotas=quotas,
                worker_pool=worker_pool if role_cls != "review_chair" else None,
                review_stage=role_cls,
                level=item.routing_level if role_cls == "diff_review" else None,
                exclude_pools=other_review_pools,
                _tried=(
                    None
                    if (part_only_fallback and suffix) or role_cls != "diff_review"
                    else _model_routes(config, timed_out_models)
                ),
                now=now,
                # Partial verdict output cannot make a failed process authoritative.
                require_success=True,
                retry_on_timeout=retry_on_timeout,
                track_attempt=track_attempt if whole_patch else None,
                deadline=deadline,
                codex_log=codex_log,
            )
            dur_s = max(0.01, time.time() - t_arm0)
            unwrapped_i, usage_i = unwrap_cli_output_and_usage(
                raw_i,
                log_text="".join(codex_log),
                pool=p_i,
                model=m_i,
                cards=config.model_cards,
                codex_session_dir=codex_sdir,
                started_at=t_arm0,
            )
            return p_i, m_i, eff_i, unwrapped_i, usage_i, dur_s
        except NoPoolSlot:
            raise
        except (subprocess.TimeoutExpired, RuntimeError, ValueError, OSError) as exc:
            if not (whole_patch and isinstance(exc, subprocess.TimeoutExpired)):
                dur_err = max(0.01, time.time() - t_arm0)
                if in_worker_thread:
                    if role_cls != "design_review":
                        pending_role_errors.append((role_cls, sel[0], sel[1], sel[3], dur_err, exc))
                else:
                    _record_role_error(role_cls, sel[0], sel[1], sel[3], dur_err, exc)
            if whole_patch and timed_out_models:
                raise ColdReviewExhausted(timed_out_models) from exc
            if part_only_fallback and suffix and role_cls == "diff_review" and isinstance(exc, subprocess.TimeoutExpired):
                raise ColdReviewExhausted(timed_out_models | {sel[1]}) from exc
            raise

    if reviewer_fn is None:
        run_dir = config.effective_runs_dir / run_id
        run_dir.mkdir(parents=True, exist_ok=True)
        git_common = subprocess.check_output(
            ["git", "-C", str(worktree_path), "rev-parse", "--path-format=absolute", "--git-common-dir"],
            text=True,
        ).strip()

    reviewer_effort = "high"
    rev_usage = UsageMetrics()
    eval_entries: list[_ReviewEntry] = []
    attested: list[bool] = []  # per overview entry from this pass

    if overview_receipts[0] in saved:
        eval_entries = [saved[key][0] for key in overview_receipts if key in saved]
        reviewer_pool = "+".join(e[0] for e in eval_entries)
        reviewer_model = "+".join(e[1] for e in eval_entries)
        reviewer_effort = eval_entries[0][2]
        entry = next((e for e in eval_entries if e[3] == "reject"), eval_entries[0])
        verdict, reason, notes = entry[3:6]
    elif reviewer_fn is not None:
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
        # An in-process stand-in is handed the whole prompt as an argument: nothing can page past it.
        attested.append(True)
    elif review_stage == "design_review" and len(config.reviewer_commands) >= 2:
        dual = select_dual_red_team_reviewers(
            config,
            worker_pool,
            router=router,
            quotas=quotas,
            review_stage=review_stage,
            round_number=round_number,
            now=now,
        )
        if not dual:
            if config.reviewer_commands and (
                auth_excluded_pools(config)
                or select_cross_vendor_reviewer(
                    config,
                    worker_pool,
                    router=router,
                    quotas=quotas,
                    review_stage=review_stage,
                    round_number=round_number,
                    now=now,
                    tried=frozenset(),
                    ignore_saturation=True,
                )
                is not None
            ):
                raise NoPoolSlot("no cold reviewer slot currently available")
            raise RuntimeError("no cold adversarial reviewer configured")
        prompt_path = run_dir / "review_prompt.md"
        prompt_path.write_text(prompt, encoding="utf-8")

        t_dual0 = time.time()
        review_errors: list[Exception] = []
        with _review_threads(len(dual)) as ex:
            futs = [
                ex.submit(
                    _invoke_tracked_reviewer,
                    sel,
                    r_dir=run_dir,
                    p_path=prompt_path,
                    g_common=git_common,
                    role_cls=review_stage,
                    other_review_pools=frozenset(r[0] for r in dual if r[0] != sel[0]),
                )
                for sel in dual
            ]
            results = []
            for sel_i, f_i in zip(dual, futs):
                try:
                    results.append(f_i.result())
                except (subprocess.TimeoutExpired, RuntimeError, ValueError, OSError) as exc:
                    if not isinstance(exc, NoPoolSlot):
                        _record_role_error(review_stage, sel_i[0], sel_i[1], sel_i[3], max(0.01, time.time() - t_dual0), exc)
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
        for result in results:
            if result is None:
                continue
            r_pool, r_model, r_eff, r_unwrapped, u_i, dur_i = result
            try:
                v_i, r_i, n_i = parse_reviewer_json(r_unwrapped, require_split_rationale=large_review)
            except ValueError as exc:
                _record_role_error(review_stage, r_pool, r_model, r_eff, dur_i, exc)
                review_errors.append(exc)
                continue
            eval_entries.append((r_pool, r_model, r_eff, v_i, r_i, n_i, u_i, dur_i))
            attested.append(_attests_patch(r_unwrapped, patch_token))
            tot_in += u_i.uncached_input_tokens
            tot_c += u_i.cached_tokens
            tot_out += u_i.output_tokens
            tot_usd += u_i.est_cost_usd
            # Persist individual per-arm review rows (without clobbering final item verdict) for live SQLite stats
            record_part(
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
                cost_reliable=u_i.cost_reliable,
                update_item_verdict=False,
                now=now,
            )
            cost_usd = u_i.learning_cost_usd(r_pool)
            if router is not None and cost_usd is not None:
                router.record_outcome(
                    f"{review_stage}:{r_model}:{r_eff}:{r_pool}",
                    learning_eligible=store.run_in_active_learning_period(run_id),
                    clean_land=True,
                    zero_penalty=True,
                    wall_minutes=max(0.1, dur_i / 60.0),
                    cost_usd=cost_usd,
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
        def _try_part_only_fallback() -> bool:
            nonlocal part_fallback, part_only_fallback, needs_part_review
            if not can_part_fallback:
                return False
            part_fallback = select_cross_vendor_reviewer(
                config,
                worker_pool,
                router=router,
                quotas=quotas,
                review_stage=review_stage,
                level=item.routing_level,
                round_number=round_number,
                now=now,
                tried=frozenset(),
            )
            if part_fallback is None:
                return False
            part_only_fallback = True
            needs_part_review = True
            return True

        selected = select_cross_vendor_reviewer(
            config,
            worker_pool,
            router=router,
            quotas=quotas,
            review_stage=review_stage, level=item.routing_level,
            round_number=round_number,
            now=now,
            tried=_model_routes(config, timed_out_models),
        )
        if selected is None:
            if (
                select_cross_vendor_reviewer(
                    config,
                    worker_pool,
                    router=router,
                    quotas=quotas,
                    review_stage=review_stage,
                    level=item.routing_level,
                    round_number=round_number,
                    now=now,
                    tried=_model_routes(config, timed_out_models),
                    ignore_saturation=True,
                )
                is not None
            ):
                raise NoPoolSlot("all eligible review pool slots are busy")
            elif timed_out_models:
                if not _try_part_only_fallback():
                    if (
                        can_part_fallback
                        and select_cross_vendor_reviewer(
                            config,
                            worker_pool,
                            router=router,
                            quotas=quotas,
                            review_stage=review_stage,
                            level=item.routing_level,
                            round_number=round_number,
                            now=now,
                            tried=frozenset(),
                            ignore_saturation=True,
                        )
                        is not None
                    ):
                        raise NoPoolSlot("all eligible multipart review pool slots are busy")
                    raise ColdReviewExhausted(timed_out_models)
            else:
                if config.reviewer_commands and (
                    auth_excluded_pools(config)
                    or select_cross_vendor_reviewer(
                        config,
                        worker_pool,
                        router=router,
                        quotas=quotas,
                        review_stage=review_stage,
                        level=item.routing_level,
                        round_number=round_number,
                        now=now,
                        tried=frozenset(),
                        ignore_saturation=True,
                    )
                    is not None
                ):
                    raise NoPoolSlot("no cold reviewer slot currently available")
                raise RuntimeError(
                    "no cold adversarial reviewer configured (set reviewer_commands in factory config)"
                )
        else:
            prompt_path = run_dir / "review_prompt.md"
            prompt_path.write_text(prompt, encoding="utf-8")
            try:
                reviewer_pool, reviewer_model, reviewer_effort, unwrapped_reply, rev_usage, dur_single = _invoke_tracked_reviewer(
                    selected,
                    r_dir=run_dir,
                    p_path=prompt_path,
                    g_common=git_common,
                    role_cls=review_stage,
                    retry_on_timeout=needs_part_review or overview_timeout_tracked,
                )
            except ColdReviewExhausted:
                if not _try_part_only_fallback():
                    if (
                        can_part_fallback
                        and select_cross_vendor_reviewer(
                            config,
                            worker_pool,
                            router=router,
                            quotas=quotas,
                            review_stage=review_stage,
                            level=item.routing_level,
                            round_number=round_number,
                            now=now,
                            tried=frozenset(),
                            ignore_saturation=True,
                        )
                        is not None
                    ):
                        raise NoPoolSlot("all eligible multipart review pool slots are busy")
                    raise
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
            if not part_only_fallback:
                try:
                    verdict, reason, notes = parse_reviewer_json(unwrapped_reply, require_split_rationale=large_review)
                except ValueError as exc:
                    _record_role_error(review_stage, reviewer_pool, reviewer_model, reviewer_effort, dur_single, exc)
                    if timed_out_models:
                        raise ColdReviewExhausted(timed_out_models) from exc
                    raise
                eval_entries.append((reviewer_pool, reviewer_model, reviewer_effort, verdict, reason, notes, rev_usage, dur_single))
                attested.append(_attests_patch(unwrapped_reply, patch_token))
                cost_usd = rev_usage.learning_cost_usd(reviewer_pool)
                if router is not None and cost_usd is not None:
                    router.record_outcome(
                        f"{review_stage}:{reviewer_model}:{reviewer_effort}:{reviewer_pool}",
                        learning_eligible=store.run_in_active_learning_period(run_id),
                        clean_land=True,
                        zero_penalty=True,
                        wall_minutes=max(0.1, dur_single / 60.0),
                        cost_usd=cost_usd,
                    )

    needs_part_review |= any(_SPOT_CHECK_RE.search(entry[5]) for entry in eval_entries)
    chair_available = chair_fn is not None or (reviewer_fn is None and bool(config.reviewer_commands))
    # Silence is not coverage: each approval must attest the exact patch. Rejections need one
    # attestation too when a Chair could overrule them into an approval. A saved overview
    # means this run already required parts.
    needs_part_review |= (
        overview_receipts[0] in saved
        or any(entry[3] == "approve" and not ok for entry, ok in zip(eval_entries, attested))
        or (chair_available and not any(attested))
    )
    if needs_part_review and not part_only_fallback and overview_receipts[0] not in saved:
        with store.review_application():
            for receipt, entry in zip(overview_receipts, eval_entries):
                _save_coverage(receipt, entry)
    if needs_part_review:
        # For multipart review the overview is already metered in its own rows.
        rev_usage = UsageMetrics()

    if not part_only_fallback:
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

    part_blocker: _ReviewEntry | None = None
    unattested_parts: list[int] = []
    coverage_line = ""
    if needs_part_review:
        part_diff = unified_diff if recovering else rename_compacted
        parts = [
            (index, offset, location, body, _coverage_receipt(identity, f"part:{index}:{offset}", body))
            for index, (offset, location, body) in enumerate(
                _review_parts(part_diff, min(REVIEW_PART_CHARS, MAX_REVIEW_DIFF_CHARS)), 1
            )
        ]
        # An overruled finding without a receipt still needs an attested read.
        retry_unattested = store._conn.execute(
            """SELECT 1 FROM reviews WHERE run_id=? AND item=? AND stage=? AND spec_sha256=?
               AND review_base_sha=? AND review_head_sha=? AND diff_sha256=? AND instr(notes, ?) = 1""",
            (run_id, item.item, review_stage, spec_sha, base_sha, head_sha, diff_sha256, f"[{REVIEW_RECEIPT_MISSING}]"),
        ).fetchone()

        def _part_entries(receipt: str) -> list[_ReviewEntry]:
            # A refused approval saved by an earlier Factory revision is not coverage.
            return [e for e in saved.get(receipt, []) if not e[5].startswith(_PART_REFUSED)]

        pending = [
            part for part in parts
            if not _part_entries(part[4]) or (
                (recovering or retry_unattested)
                and all(e[5].startswith(_UNATTESTED_FINDING) for e in _part_entries(part[4]))
            )
        ]
        part_reviewer = None
        if pending and reviewer_fn is None:
            part_reviewer = select_cross_vendor_reviewer(
                config, worker_pool, router=router, quotas=quotas, review_stage=review_stage,
                round_number=round_number, level=item.routing_level, now=now,
                tried=_model_routes(config, timed_out_models),
            )
            if part_reviewer is None and part_only_fallback:
                part_reviewer = part_fallback
            if part_reviewer is None:
                part_tried = frozenset() if part_only_fallback else _model_routes(config, timed_out_models)
                if (
                    select_cross_vendor_reviewer(
                        config,
                        worker_pool,
                        router=router,
                        quotas=quotas,
                        review_stage=review_stage,
                        round_number=round_number,
                        level=item.routing_level,
                        now=now,
                        tried=part_tried,
                        ignore_saturation=True,
                    )
                    is not None
                ):
                    raise NoPoolSlot("all eligible multipart review pool slots are busy")
                if timed_out_models:
                    raise ColdReviewExhausted(timed_out_models)
                raise NoPoolSlot("no independent reviewer for omitted changes")

        def _ask_part(part_prompt: str, body: str, label: str) -> tuple[str, str, str, str, UsageMetrics, float]:
            if reviewer_fn is None:
                part_path = run_dir / f"review_{label}.md"
                part_path.write_text(part_prompt, encoding="utf-8")
                return _invoke_tracked_reviewer(
                    part_reviewer, r_dir=run_dir, p_path=part_path, g_common=git_common,
                    role_cls=review_stage, suffix=f"_{label}", retry_on_timeout=True,
                )
            started = time.monotonic()
            reply, usage = unwrap_cli_output_and_usage(
                reviewer_fn(part_prompt, item, body), pool=reviewer_pool, model=reviewer_model,
                cards=config.model_cards,
            )
            return reviewer_pool, reviewer_model, reviewer_effort, reply, usage, time.monotonic() - started

        batch_size = 1
        if part_reviewer is not None:
            pool = part_reviewer[0]
            pool_cfg = config.pools.get(pool)
            limit = pool_cfg.max_slots if pool_cfg is not None else 4
            free = limit - pool_counts(config)[pool]
            all_review_pools = config.runner_pools(review=True)
            review_pools = all_review_pools - auth_excluded_pools(config)
            if config.arms:
                cooled = router.cooled_models() if router is not None else frozenset()
                review_pools = {
                    arm.pool for arm in config.arms
                    if arm.pool in review_pools
                    and arm.task_class == review_stage
                    and f"{arm.pool}:{arm.model}" not in cooled
                }
            if quotas:
                active_review_pools = {
                    p for p in review_pools
                    if (snap := quotas.get(p)) is not None and not snap.exhausted
                }
            else:
                active_review_pools = review_pools
            pool_snap = quotas.get(pool) if quotas else None
            metered_or_degraded = (
                len(all_review_pools) > 1
                or (
                    pool_cfg is not None
                    and bool(
                        pool_cfg.quota_command
                        or pool_cfg.session_dir
                        or (pool_cfg.usage_tsv_key and config.usage_history_tsv)
                    )
                )
                or (
                    pool_snap is not None
                    and (pool_snap.remaining_pct < 100.0 or pool_snap.weekly_remaining_pct < 100.0)
                )
            )
            if metered_or_degraded and len(active_review_pools) <= 1 and limit > 1:
                batch_size = max(1, min(2, free - 1))
            else:
                batch_size = max(1, min(4, free))

        def _eval_part(
            index: int, offset: int, location: str, body: str, receipt: str,
        ) -> _ReviewEntry:
            need_split_rationale = part_only_fallback and large_review and index == 1
            part_header = (
                f"[MULTIPART SUB-STAGE: Raw patch part {index} of {len(parts)}, offset {offset}] "
                "Review only the changes in this assigned patch part (consulting repository files only as "
                "needed for callers/contracts of these changes) and populate reviewed_part.\n\n"
            )
            part_prompt = (
                part_header
                + build_cold_review_prompt(
                    unified_diff=body, receipt=receipt, require_split_rationale=need_split_rationale, **prompt_args
                )
                + development_context
                + slice_context
                + (
                    f"\nRaw patch part {index}, character offset {offset}. Preceding file/hunk: {location}\n"
                    "Review only the changes present in this assigned raw patch part, including deleted lines in "
                    "this part. Consult repository context only as needed to verify those changes. Do not report "
                    "defects solely from files or hunks outside this part; a defect that a change in this part "
                    "causes elsewhere is still in scope. `reviewed_part` is a required key "
                    "of the verdict JSON schema above: copy its value only after inspecting the entire part. "
                    'If you only sampled or partly read it, set it to "" and do not report that as a finding.'
                )
            )
            pool, model, effort, reply, usage, duration = _ask_part(part_prompt, body, f"part_{index}")
            part_verdict, part_reason, part_notes = parse_reviewer_json(
                reply, require_split_rationale=need_split_rationale,
            )
            state = _part_receipt_state(reply, receipt)
            if part_verdict == "approve" and state == "missing" and not _SPOT_CHECK_RE.search(part_notes):
                # The CLI reviewers are stateless, so re-run this part once with the same selection.
                original_arm = pool, model, effort
                pool, model, effort, reply, again, again_duration = _ask_part(
                    part_prompt + "\nYour previous reply for this part omitted or garbled `reviewed_part`. "
                    "Review the part again and respond with ONLY the JSON object, including that key.",
                    body, f"part_{index}_reask",
                )
                usage = UsageMetrics(
                    uncached_input_tokens=usage.uncached_input_tokens + again.uncached_input_tokens,
                    cached_tokens=usage.cached_tokens + again.cached_tokens,
                    output_tokens=usage.output_tokens + again.output_tokens,
                    est_cost_usd=round(usage.est_cost_usd + again.est_cost_usd, 6),
                    cost_reliable=(usage.est_cost_usd <= 0.0
                                   or (usage.cost_reliable and original_arm == (pool, model, effort)))
                    and (again.cost_reliable or again.est_cost_usd <= 0.0),
                )
                duration += again_duration
                part_verdict, part_reason, part_notes = parse_reviewer_json(
                    reply, require_split_rationale=need_split_rationale,
                )
                state = _part_receipt_state(reply, receipt)
            tag = ""
            spot_checked = bool(_SPOT_CHECK_RE.search(part_notes))
            if state != "ok" or spot_checked:
                if part_verdict == "reject":
                    tag = _UNATTESTED_FINDING
                else:
                    tag = f"[{REVIEW_RECEIPT_MISSING}] " if state == "missing" and not spot_checked else _PART_REFUSED
                    part_verdict, part_reason = "reject", "unverified_claim"
                    part_notes = f"Incomplete independent review of part {index}: {part_notes}"
            return pool, model, effort, part_verdict, part_reason, f"{tag}Part {index} at {offset}: {part_notes}", usage, duration

        def _collect_part(receipt: str, entry: _ReviewEntry) -> None:
            nonlocal part_blocker
            # A missing or partial read is not saved as coverage, so a retry asks for it again.
            if entry[5].startswith((_PART_REFUSED, f"[{REVIEW_RECEIPT_MISSING}]")):
                part_blocker = part_blocker or entry
            else:
                _save_coverage(receipt, entry)

        # A blocked part never ends the pass: another reviewer's rejection would discard the
        # blocker and reach the worker with the later parts never read.
        for start in range(0, len(pending), batch_size):
            batch = pending[start : start + batch_size]
            if len(batch) == 1:
                part = batch[0]
                _collect_part(part[4], _eval_part(*part))
            else:
                failures: list[Exception] = []
                with _review_threads(len(batch)) as executor:
                    futures = {executor.submit(_eval_part, *part): part[4] for part in batch}
                    for future in as_completed(futures):
                        try:
                            entry = future.result()
                        except Exception as exc:
                            failures.append(exc)
                        else:
                            _collect_part(futures[future], entry)
                if failures:
                    raise failures[0]

        unread: list[str] = []
        for index, offset, _, _, receipt in parts:
            entries = _part_entries(receipt)
            if all(e[5].startswith(_UNATTESTED_FINDING) for e in entries):
                unread.append(f"part {index} at offset {offset}")
                if entries:
                    unattested_parts.append(index)
            seen_findings = set()
            for entry in entries:
                if entry[3] == "reject" and entry[5] not in seen_findings:
                    eval_entries.append(entry)
                    seen_findings.add(entry[5])
        if unread:
            coverage_line = (
                f"{PARTIAL_COVERAGE} {len(parts) - len(unread)} of {len(parts)} raw patch parts read; "
                f"unread: {', '.join(unread)}."
            )

        if not part_blocker and any(not _part_entries(receipt) for *_, receipt in parts):
            raise RuntimeError("missing independent patch coverage")
        if recovering and (part_blocker or unattested_parts):
            raise RuntimeError("terminal recovery requires fresh independent receipts for every raw patch part")
        if part_only_fallback:
            part_results = [entries[-1] for *_, receipt in parts if (entries := _part_entries(receipt))]
            part_rejections = [entry for entry in eval_entries if entry[3] == "reject"]
            if part_rejections:
                lead = part_rejections[0]
                reviewer_pool, reviewer_model, reviewer_effort = lead[:3]
                verdict, reason = "reject", lead[4]
                notes = " || ".join(entry[5] for entry in part_rejections)
                span_verdict, span_reason = verdict, reason
            elif part_blocker is not None:
                reviewer_pool, reviewer_model, reviewer_effort = part_blocker[:3]
                verdict, reason = "approve", "none"
                notes = " || ".join(entry[5] for entry in part_results) if part_results else part_blocker[5]
                span_verdict, span_reason = part_blocker[3], part_blocker[4]
            else:
                lead = part_results[0]
                reviewer_pool, reviewer_model, reviewer_effort = lead[:3]
                verdict, reason = "approve", "none"
                notes = " || ".join(entry[5] for entry in part_results)
                span_verdict, span_reason = verdict, reason
            rev_end = time.time()
            store.record_phase_span(
                run_id=run_id,
                item=item.item,
                phase="adversarial_review",
                started_at=rev_start,
                ended_at=rev_end,
                detail=f"{reviewer_pool}:{reviewer_model}:{span_verdict}:{span_reason}",
            )

    rej_entries = [entry for entry in eval_entries if entry[3] == "reject"]
    if needs_part_review and rej_entries:
        verdict, reason = "reject", rej_entries[0][4]
        notes = " || ".join(entry[5] for entry in rej_entries)
    chair_record = None
    # Layer 4: Review Chair (Scope & Altitude Arbiter)
    should_run_chair = (verdict == "reject" or prior_findings) and chair_available
    if recovering and (verdict == "reject" or prior_findings) and not should_run_chair:
        raise NoPoolSlot("no Chair available to adjudicate recovery findings")
    if should_run_chair:
        chair_t0 = time.time()
        rej_tuples = [(e[0], e[1], e[4], e[5]) for e in rej_entries]
        # report_entries[n - 1] is this review's entry behind report [Rn], or None if only historical.
        report_entries: list[_ReviewEntry | None] = list(rej_entries)
        if recovering:
            current = dict(zip(rej_tuples, rej_entries))
            rej_tuples = list(dict.fromkeys([*rej_tuples, *prior_findings]))
            report_entries = [current.get(report) for report in rej_tuples]
            report_ids = {f"[R{i}]" for i in range(1, len(rej_tuples) + 1)}
            rej_tuples = [(pool, model, reason, f"[R{i}] {notes}")
                          for i, (pool, model, reason, notes) in enumerate(rej_tuples, 1)]

        from .authority import format_originating_authority_context

        # Terminal recovery admits historical findings only from its pinned candidate.
        prior_rulings = [] if recovering else [
            r for r in store.list_chair_rulings(item=item.item) if r["spec_sha256"] == spec_sha
        ]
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
            active_supersessions=active_sups,
            prior_chair_rulings=prior_rulings,
            reviewer_rejections=rej_tuples,
            atomic_siblings=atomic_sibs,
            downstream_slices=downstream_slices,
            proxy_decisions=proxy_decs,
            originating_authority=format_originating_authority_context(store, item.item),
        ) + slice_context
        if coverage_line:
            chair_prompt += f"\n{coverage_line}\n"
        if recovering:
            chair_prompt += (
                "\nAdjudicate every substantive finding, including historical reports from this exact Git range. "
                "Verify each claim against the pinned source. Include its [R<number>] report ID in the "
                "finding field of each upheld or out_of_bounds entry (or in the escalation question). "
                "If several reports describe one finding, cite each report ID in that ruling. "
                "Keep each distinct defect and directive explicit.\n"
            )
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
            # A failed login delays adjudication; it never lets a finding skip the Chair.
            if chair_sel is None and (needs_part_review or auth_excluded_pools(config)):
                raise NoPoolSlot("no Chair available to adjudicate multipart review findings"
                                 if needs_part_review else "no Chair available to adjudicate review findings")
            if chair_sel is not None:
                chair_prompt_path = run_dir / "chair_prompt.md"
                chair_prompt_path.write_text(chair_prompt, encoding="utf-8")
                c_pool, c_model, c_eff, unwrapped_chair, chair_usage, dur_chair = _invoke_tracked_reviewer(
                    chair_sel,
                    r_dir=run_dir,
                    p_path=chair_prompt_path,
                    g_common=git_common,
                    role_cls="review_chair",
                    suffix="_chair",
                    retry_on_timeout=needs_part_review,
                )
                try:
                    chair_decision = parse_chair_json(
                        unwrapped_chair,
                        chair_pool=c_pool,
                        chair_model=c_model,
                        chair_effort=c_eff,
                        fallback_reason=reason,
                        strict_contract=True,
                    )
                except ValueError as exc:
                    _record_role_error("review_chair", c_pool, c_model, c_eff, dur_chair, exc)
                    raise
                cost_usd = chair_usage.learning_cost_usd(c_pool)
                if router is not None and cost_usd is not None:
                    router.record_outcome(
                        f"review_chair:{c_model}:{c_eff}:{c_pool}",
                        learning_eligible=store.run_in_active_learning_period(run_id),
                        clean_land=True,
                        zero_penalty=True,
                        wall_minutes=max(0.1, dur_chair / 60.0),
                        cost_usd=cost_usd,
                    )

        if chair_decision is not None:
            if rej_tuples and chair_decision.supersedes and not (
                chair_decision.upheld or chair_decision.out_of_bounds or chair_decision.escalation or chair_decision.hold
            ):
                raise ValueError("Chair must classify current findings even when superseding a prior ruling")
            if recovering:
                classified = [r.finding for r in (*chair_decision.upheld, *chair_decision.out_of_bounds)]
                if chair_decision.escalation:
                    classified.append(chair_decision.escalation.question_for_doug)
                if set(re.findall(r"\[R\d+\]", "\n".join(classified))) != report_ids:
                    raise ValueError("Chair must adjudicate every recovery finding report")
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
            chair_record = dict(
                run_id=run_id,
                item=item.item,
                stage=review_stage,
                spec_sha256=spec_sha,
                chair_pool=chair_decision.chair_pool,
                chair_model=chair_decision.chair_model,
                chair_effort=chair_decision.chair_effort,
                final_verdict=chair_decision.final_verdict,
                rejection_reason=chair_decision.rejection_reason,
                upheld=[u.to_dict() for u in chair_decision.upheld],
                supersedes=[s.to_dict() for s in chair_decision.supersedes],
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
                cost_reliable=chair_usage.cost_reliable,
                now=now,
            )
            # Closed-loop feedback onto Cold Reviewers from Chair ruling (see _chair_feedback).
            reviewer_upheld = chair_decision.final_verdict != "approve"
            for rp_i, rm_i, reff_i, _rv_i, _rr_i, _rn_i, ru_i, rdur_i in _chair_feedback(
                chair_decision, report_entries, multipart=needs_part_review,
            ):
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
                    cost_reliable=ru_i.cost_reliable,
                    detail="chair_upheld" if reviewer_upheld else "chair_overruled_out_of_bounds",
                    now=now,
                )
                if router is not None:
                    router.record_outcome(
                        f"{review_stage}:{rm_i}:{reff_i}:{rp_i}",
                        learning_eligible=store.run_in_active_learning_period(run_id),
                        clean_land=reviewer_upheld,
                        wall_minutes=max(0.1, rdur_i / 60.0),
                        cost_usd=ru_i.learning_cost_usd(rp_i),
                    )

            if chair_decision.final_verdict == "approve":
                verdict = "approve"
                reason = "none"
                oob_topics = ", ".join(o.topic for o in chair_decision.out_of_bounds[:6])
                notes = f"[Chair {chair_decision.chair_pool}:{chair_decision.chair_model} APPROVED — ruled {len(chair_decision.out_of_bounds)} finding(s) out of bounds ({oob_topics})] {chair_decision.summary}"
            elif chair_decision.final_verdict == "hold" and chair_decision.hold is not None:
                verdict = "reject"
                reason = chair_decision.rejection_reason
                escalated_q = f"Chair hold: {chair_decision.hold.reason}"
                escalated_rec = chair_decision.hold.next_action or "Resolve blocking derived contract or prerequisite before resuming."
                notes = f"[Chair Hold] {chair_decision.hold.reason}"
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

    plumbing_failure: str | None = None
    if verdict == "approve" and part_blocker:
        _, _, _, verdict, reason, notes, _, _ = part_blocker
        plumbing_failure = REVIEW_RECEIPT_MISSING
        if not notes.startswith(f"[{plumbing_failure}]"):
            # The worker's retry bound and the latest-finding filter both key on this prefix.
            notes = f"[{plumbing_failure}] {notes}"
        chair_record = None
    elif verdict == "approve" and unattested_parts:
        plumbing_failure = REVIEW_RECEIPT_MISSING
        verdict, reason = "reject", "unverified_claim"
        notes = f"[{plumbing_failure}] Need coverage receipts after Chair review of parts {unattested_parts}"
        chair_record = None
    elif verdict == "approve" and needs_part_review:
        coverage = "covered" if chair_record else "approved"
        notes = f"{notes} | Independent reviewers {coverage} all {len(parts)} raw patch parts."

    if coverage_line and verdict == "reject" and plumbing_failure is None:
        notes = f"{coverage_line}\n{notes}"

    if verdict == "approve" or needs_part_review:
        current_head = subprocess.check_output(["git", "-C", str(worktree_path), "rev-parse", "HEAD"], text=True)
        dirty = subprocess.check_output(["git", "-C", str(worktree_path), "status", "--porcelain"])
        if current_head.strip() != head_sha or dirty:
            raise RuntimeError("candidate changed during independent review")

    if chair_record is not None:
        (record_final_chair or store.record_chair_ruling)(**chair_record)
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
        cost_reliable=rev_usage.cost_reliable,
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
