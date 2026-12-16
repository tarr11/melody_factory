"""Prompt template loader for `/prompts/*.md` with fail-closed `{{variable}}` rendering."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
import re
import shlex

MAX_REVIEW_DIFF_CHARS = 400_000
REVIEW_PART_CHARS = 64_000

PROMPTS_DIR = Path(__file__).resolve().parents[1] / "prompts"
_PLACEHOLDER_RE = re.compile(r"\{\{([a-zA-Z0-9_]+)\}\}")


@lru_cache(maxsize=32)
def load_prompt(name: str) -> str:
    filename = name if name.endswith(".md") else f"{name}.md"
    path = PROMPTS_DIR / filename
    if not path.is_file():
        raise FileNotFoundError(f"missing Factory prompt template: {path}")
    return path.read_text(encoding="utf-8")


def list_prompt_files() -> list[Path]:
    return sorted(p for p in PROMPTS_DIR.glob("*.md") if p.name != "README.md")


def render_prompt(name: str, **values: object) -> str:
    template = load_prompt(name)
    missing: list[str] = []

    def _sub(match: re.Match[str]) -> str:
        key = match.group(1)
        if key not in values:
            missing.append(key)
            return match.group(0)
        val = values[key]
        return "" if val is None else str(val)

    rendered = _PLACEHOLDER_RE.sub(_sub, template)
    if missing:
        uniq = ", ".join(sorted(set(missing)))
        raise KeyError(f"prompt {name!r} missing template variable(s): {uniq}")
    leftover = _PLACEHOLDER_RE.findall(rendered)
    # Note: values themselves (e.g. diffs or code snippets) may contain `{{...}}` (like Rust/Score/Jinja syntax),
    # so only `missing` on the template keys is checked!
    _ = leftover
    return rendered


def review_diff_context(
    unified_diff: str, *, worktree_path: Path | None, changed_paths: tuple[str, ...],
    base_sha: str = "", head_sha: str = "", max_diff_chars: int = MAX_REVIEW_DIFF_CHARS,
) -> tuple[str, str]:
    """Share exact revision, complete path, and truncation context across reviewers."""
    header = f"Worktree path (read-only): {worktree_path}\n" if worktree_path else ""
    if base_sha and head_sha:
        header += f"Review base: {base_sha}\nReview candidate: {head_sha}\n"
    header += "Changed files (complete manifest):\n" + (
        "\n".join(f"- {path}" for path in changed_paths) if changed_paths else "(see diff stat)"
    ) + "\n"
    if len(unified_diff) <= max_diff_chars:
        return header, unified_diff
    sections = list(re.finditer(r"^diff --git .*", unified_diff, re.MULTILINE))
    unread = []
    for index, section in enumerate(sections):
        end = sections[index + 1].start() if index + 1 < len(sections) else len(unified_diff)
        if end > max_diff_chars:
            path = changed_paths[index] if len(changed_paths) == len(sections) else section.group()
            kind = "omitted" if section.start() >= max_diff_chars else "partial"
            unread.append(f"- {kind}: {path}")
    notice = f"\n... [diff truncated at {max_diff_chars} chars] ...\n"
    notice += "Partial or omitted diff sections:\n" + ("\n".join(unread) or "- remainder of supplied diff") + "\n"
    if worktree_path:
        notice += f"YOU MUST READ THE FULL CHANGED FILES DIRECTLY IN {worktree_path} BEFORE ISSUING A VERDICT.\n"
    if worktree_path and base_sha and head_sha:
        command = shlex.join(["git", "-C", str(worktree_path), "diff", "--no-renames", base_sha, head_sha, "--"])
        notice += f"Read the complete diff with `{command}` (append paths to read individual files).\n"
    notice += "Do not approve with unread changes or unchecked required evidence; complete the independent review first.\n"
    return header, unified_diff[:max_diff_chars] + notice
