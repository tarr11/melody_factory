"""Prompt template loader for `/prompts/*.md` with fail-closed `{{variable}}` rendering."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
import re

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
