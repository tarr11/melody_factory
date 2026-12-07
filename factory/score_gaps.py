"""Verified gap resolutions and restart-safe prerequisite reconciliation."""
from __future__ import annotations

import json
import time

from .state import FactoryStore


def gap_context(store: FactoryStore, item: str, kind: str, dependencies=()) -> str:
    row = store.get_item(item)
    gap = store.latest_score_gap(item)
    deps = dependencies if kind == "wait" else ([gap["compiler_item"]] if gap else [])
    context = {"spec": row.spec_sha256 if row else None,
               "edges": sorted(row.depends_on) if row else [], "prerequisites": {}}
    for dep in sorted(set(deps)):
        target = store.get_item(dep)
        context["prerequisites"][dep] = None if target is None else {
            "spec": target.spec_sha256, "approved": bool(target.spec_approved_by),
            "cancelled": target.status == "cancelled"}
    return json.dumps(context, sort_keys=True)


def resolution_current(store: FactoryStore, item: str, resolution: dict) -> bool:
    return resolution["context_json"] == gap_context(
        store, item, resolution["kind"], json.loads(resolution["depends_on_json"]))


def resolve_gap(store: FactoryStore, item: str, **kwargs) -> None:
    with store._conn:
        store._conn.execute("BEGIN IMMEDIATE")
        resolve_gap_tx(store, item, **kwargs)


def resolve_gap_tx(store: FactoryStore, item: str, *, gap_id: int,
                spec_sha256: str | None, kind: str, dependencies: tuple[str, ...] = (),
                evidence: str, expected_context: str | None = None,
                expected_prerequisites: dict[str, str | None] | None = None, allow_pending: bool = False, now: float | None = None) -> None:
    """Persist one diagnosis without granting scope or bypassing landing gates."""
    if kind not in {"wait", "false_gap", "needs_spec"} or not evidence.strip():
        raise ValueError("gap resolution requires a valid kind and evidence")
    ts = time.time() if now is None else now
    row = store.get_item(item)
    gap = store.latest_score_gap(item)
    if (row is None or row.status != "parked_score_gap" or not gap
            or gap["id"] != gap_id or row.spec_sha256 != spec_sha256):
        raise ValueError("stale gap diagnosis")
    previous = store.score_gap_resolution(gap_id)
    current_context = gap_context(store, item, previous["kind"] if previous else "needs_spec",
                                  json.loads(previous["depends_on_json"]) if previous else ())
    if expected_context is not None and current_context != expected_context:
        raise ValueError("gap context changed during diagnosis")
    if previous and resolution_current(store, item, previous) and not (allow_pending and previous["kind"] == "needs_spec"):
        raise ValueError("gap already diagnosed; material state is unchanged")
    deps = tuple(dict.fromkeys(dependencies))
    prior_added = set(json.loads(previous["added_edges_json"])) if previous else set()
    base_deps = tuple(dep for dep in row.depends_on if dep not in prior_added)
    if kind == "wait":
        if not deps:
            raise ValueError("a prerequisite resolution needs dependencies")
        all_items = {r.item: r for r in store.list_items()}
        for dep in deps:
            target = all_items.get(dep)
            if target is None or target.status == "cancelled":
                raise ValueError(f"missing or cancelled prerequisite: {dep}")
            if expected_prerequisites is not None and expected_prerequisites.get(dep) != target.spec_sha256:
                raise ValueError("prerequisite changed during diagnosis")
            if not target.spec_sha256 or not target.spec_approved_by:
                raise ValueError(f"prerequisite needs an approved spec: {dep}")
            pending, seen = [dep], set()
            while pending:
                cursor = pending.pop()
                if cursor == item:
                    raise ValueError("cyclic gap prerequisite")
                if cursor in seen:
                    continue
                seen.add(cursor)
                ancestor = all_items.get(cursor)
                if ancestor:
                    pending.extend(ancestor.depends_on)
    merged = tuple(dict.fromkeys((*base_deps, *(deps if kind == "wait" else ()))))
    added = [dep for dep in merged if dep not in base_deps]
    store._conn.execute("UPDATE work_items SET depends_on_json = ?, updated_at = ? WHERE item = ?",
                        (json.dumps(merged), ts, item))
    store._conn.execute(
        "INSERT INTO score_gap_resolutions (gap_id, context_json, added_edges_json, spec_sha256, kind, depends_on_json, evidence, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (gap_id, gap_context(store, item, kind, deps), json.dumps(added), spec_sha256, kind, json.dumps(deps), evidence, ts))
    store._conn.execute(
        "UPDATE work_items SET status = ?, diagnosis_note = ?, park_reason = ?, updated_at = ? WHERE item = ?",
        ("queued" if kind == "false_gap" else "parked_score_gap", evidence,
         None if kind == "false_gap" else row.park_reason, ts, item))
    if kind == "false_gap":
        gap_row = store._conn.execute(
            "SELECT compiler_item FROM score_gaps WHERE id = ?",
            (gap_id,),
        ).fetchone()
        c_item = str(gap_row["compiler_item"] or "").strip() if gap_row else ""
        if c_item:
            store._conn.execute(
                """
                UPDATE work_items
                SET status = 'cancelled', park_reason = 'false_gap_placeholder', updated_at = ?
                WHERE item = ? AND status = 'queued' AND spec_sha256 IS NULL AND spec_approved_by IS NULL
                """,
                (ts, c_item),
            )
    if kind == "needs_spec":
        store._add_inbox_event_tx(category="factory_plumbing", item=item,
            summary=f"Preparing reviewed compiler prerequisite scope for {item}", detail=evidence,
            push_notify=False, now=ts)


def reconcile_gap_prerequisites(store: FactoryStore, *, now: float | None = None) -> list[str]:
    """Only recorded, unchanged resolutions whose prerequisites landed can wake."""
    ts = time.time() if now is None else now
    resumed = []
    with store._conn:
        store._conn.execute("BEGIN IMMEDIATE")
        for row in store.list_items(status="parked_score_gap"):
            gap = store.latest_score_gap(row.item)
            resolution = store.score_gap_resolution(gap["id"]) if gap else None
            if not resolution or resolution["kind"] != "wait":
                continue
            if not resolution_current(store, row.item, resolution):
                continue
            deps = json.loads(resolution["depends_on_json"])
            if not deps or not set(deps).issubset(row.depends_on):
                continue
            prerequisites = [store.get_item(dep) for dep in row.depends_on]
            if not all(p and p.status == "landed" and p.spec_approved_by for p in prerequisites):
                continue
            store._conn.execute(
                "UPDATE work_items SET status = 'queued', park_reason = NULL, updated_at = ? WHERE item = ?",
                (ts, row.item))
            resumed.append(row.item)
    return resumed
