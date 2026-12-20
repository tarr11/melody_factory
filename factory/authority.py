"""Shared requirement authority and effective Chair-finding resolution.

Separates originating approved acceptance requirements (including Sketch) from
derived Chair findings and reconciles every ruling against active supersessions
so withdrawn obligations cannot persist across retries, flat splits, or
reconsideration prompts.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from typing import Any

from .state import FactoryStore, WorkItemRow

AUTHORITY_SECTIONS = ("outcome", "non-goals", "sketch", "acceptance")


def authority_sections(text: str | None) -> dict[str, str]:
    """Return Outcome, Non-goals, Sketch, and Acceptance sections in canonical order."""
    from .repair_history import spec_sections

    found: dict[str, str] = {}
    sections = spec_sections(text)
    for wanted in AUTHORITY_SECTIONS:
        for name, body in sections.items():
            if (name == wanted or name.startswith(wanted + "-")) and body:
                found[wanted] = body
                break
    return found


def _spec_identity(row: WorkItemRow | None, item_id: str) -> str:
    if row is None:
        return ""
    return row.spec_sha256 or hashlib.sha256(item_id.encode("utf-8")).hexdigest()


def withdrawn_finding_map(active_supersessions: list[dict[str, Any]] | tuple[dict[str, Any], ...]) -> dict[int, set[int | None]]:
    """Map `ruling_id -> set of withdrawn 0-based finding indices (None means all)`."""
    withdrawn: dict[int, set[int | None]] = {}
    for entry in active_supersessions or ():
        rid = int(entry["ruling_id"])
        idx = entry.get("finding_index")
        withdrawn.setdefault(rid, set()).add(None if idx is None else int(idx))
    return withdrawn


def effective_ruling_findings(
    store: FactoryStore,
    item_id: str,
    ruling_id: int,
    raw_upheld: list[Any] | tuple[Any, ...],
    *,
    spec_sha256: str | None = None,
    active_supersessions: list[dict[str, Any]] | None = None,
) -> list[tuple[int, Any]]:
    """Return `[(zero_based_index, finding), ...]` excluding active supersessions."""
    supersessions = (
        active_supersessions
        if active_supersessions is not None
        else store.active_supersessions(item_id, spec_sha256=spec_sha256)
    )
    gone = withdrawn_finding_map(supersessions).get(int(ruling_id), set())
    if None in gone:
        return []
    return [(i, finding) for i, finding in enumerate(raw_upheld) if i not in gone]


def supersessions_digest(active_supersessions: list[dict[str, Any]] | tuple[dict[str, Any], ...]) -> str:
    """Deterministic digest of active supersessions for plan-receipt pinning."""
    canonical = sorted(
        (
            int(entry["ruling_id"]),
            -1 if entry.get("finding_index") is None else int(entry["finding_index"]),
            int(entry.get("superseding_ruling_id") or 0),
        )
        for entry in (active_supersessions or ())
    )
    return hashlib.sha256(json.dumps(canonical).encode("utf-8")).hexdigest()


def filter_prior_chair_rulings(
    rulings: list[dict[str, Any]],
    active_supersessions: list[dict[str, Any]] | tuple[dict[str, Any], ...] = (),
) -> list[dict[str, Any]]:
    """Return rulings with withdrawn findings stripped while preserving 0-based indices."""
    withdrawn = withdrawn_finding_map(active_supersessions)
    filtered: list[dict[str, Any]] = []
    for ruling in rulings:
        rid = int(ruling["id"])
        gone = withdrawn.get(rid, set())
        if None in gone:
            continue
        surviving = [
            {**(f if isinstance(f, dict) else {"finding": str(f)}), "finding_index": i}
            for i, f in enumerate(ruling.get("upheld") or ())
            if i not in gone
        ]
        if surviving:
            filtered.append({**ruling, "effective_upheld": surviving})
    return filtered


@dataclass(frozen=True)
class ItemAuthority:
    item: WorkItemRow
    ancestors: tuple[WorkItemRow, ...]
    originating: WorkItemRow
    active_supersessions: tuple[dict[str, Any], ...]


def resolve_item_authority(store: FactoryStore, item_id: str) -> ItemAuthority | None:
    """Resolve logical ancestry, originating approved spec, and active supersessions."""
    from .repair_history import _ancestors

    row = store.get_item(item_id)
    if row is None:
        return None
    ancestor_rows: list[WorkItemRow] = []
    for anc_id in _ancestors(store, item_id):
        anc = store.get_item(anc_id)
        if anc is not None:
            ancestor_rows.append(anc)
    originating = ancestor_rows[-1] if ancestor_rows else row
    supersessions = store.active_supersessions(item_id, spec_sha256=_spec_identity(row, item_id))
    return ItemAuthority(
        item=row,
        ancestors=tuple(ancestor_rows),
        originating=originating,
        active_supersessions=tuple(supersessions),
    )


def format_originating_authority_context(store: FactoryStore, item_id: str) -> str:
    """Format the originating parent spec (including Sketch) when reviewing a split child."""
    auth = resolve_item_authority(store, item_id)
    if auth is None or auth.originating.item == auth.item.item:
        return ""
    origin = auth.originating
    sections = authority_sections(origin.spec_text)
    lines = [
        f"## Originating Approved Spec (`{origin.item}`, seal `{origin.spec_sha256 or 'unsealed'}`)",
        "This item is a split slice derived from the originating approved spec below. "
        "Derived child requirements and prior Chair rulings are subordinate to this originating authority; "
        "a review or split may uncover a missed obligation of this spec, never silently create a new product requirement.",
    ]
    if sections:
        for name, body in sections.items():
            lines.append(f"### {name.capitalize()}\n{body}")
    elif origin.spec_text:
        lines.append(origin.spec_text.strip())
    return "\n".join(lines) + "\n"
