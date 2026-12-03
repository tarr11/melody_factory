"""Lossless SQLite Release Plan, Debt Register, Obligation & Review Archive for the Factory.

Imports and validates Melody's release roadmap (`R1`..`R7`), implementation batches (`R*-XX`),
work items (`R*-XX.YY`), `APD-*` / `APD-NEW-*` debt register, `release-obligations.json`
allocations, and historical `docs/plan-reviews/*.md` directly in Factory SQLite so planning,
status, and review provenance have a single authoritative owner.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import time
from typing import Any

from .state import FactoryStore

RELEASE_ORDER: tuple[str, ...] = (
    "R1",
    "R2",
    "R25",
    "R26",
    "R4",
    "R45",
    "R46",
    "R47",
    "R5",
    "R51",
    "R6",
    "R61",
    "R7",
)

_RELEASE_SUMMARY_ROW_RE = re.compile(r"^\|\s*(R[0-9]+)\s*—\s*([^|]+?)\s*\|\s*([^|]+?)\s*\|\s*(.+?)\s*\|?\s*$")
_RELEASE_HEADING_RE = re.compile(r"^##\s+(R[0-9]+)\s*—\s*(.+?)\s*$")
_BATCH_ID_RE = re.compile(r"^R[0-9]+-[0-9]{2}$")
_ITEM_ID_RE = re.compile(r"^R[0-9]+-[0-9]{2}\.[0-9]{2}$")
_APD_ID_TOKEN_RE = re.compile(r"\b(APD-(?:NEW-)?[0-9]+)\b")
_PLAN_ITEM_TOKEN_RE = re.compile(r"\b(R[0-9]+-[0-9]{2}\.[0-9]{2})\b")
_CLOSED_STATUS_RE = re.compile(r"^(?:\*\*Closed[.;:]?\*\*|Closed\b)[.;:]?\s*", re.IGNORECASE)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def split_markdown_table_row(line: str) -> list[str]:
    """Split a Markdown table row on unescaped `|` outside inline backtick spans."""
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|"):
        s = s[:-1]
    cells: list[str] = []
    cur: list[str] = []
    in_code = False
    idx = 0
    while idx < len(s):
        ch = s[idx]
        if ch == "\\" and idx + 1 < len(s) and s[idx + 1] in {"|", "`", "\\"}:
            cur.append(s[idx + 1])
            idx += 2
            continue
        if ch == "`":
            in_code = not in_code
            cur.append(ch)
            idx += 1
            continue
        if ch == "|" and not in_code:
            cells.append("".join(cur).strip())
            cur = []
            idx += 1
            continue
        cur.append(ch)
        idx += 1
    cells.append("".join(cur).strip())
    return cells


def parse_delivery_plan_markdown(plan_text: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Parse `(releases, batches, items)` losslessly from `application-platform-delivery.md`."""
    lines = plan_text.splitlines()
    summary_by_rel: dict[str, tuple[str, str, str]] = {}
    for ln in lines:
        m = _RELEASE_SUMMARY_ROW_RE.match(ln)
        if m:
            rel_id, rel_title, can_do, status_txt = m.group(1), m.group(2).strip(), m.group(3).strip(), m.group(4).strip()
            summary_by_rel[rel_id] = (rel_title, can_do, status_txt)

    heading_indices: list[tuple[int, str, str]] = []
    for i, ln in enumerate(lines):
        hm = _RELEASE_HEADING_RE.match(ln)
        if hm:
            heading_indices.append((i, hm.group(1), hm.group(2).strip()))

    releases: list[dict[str, Any]] = []
    seen_rel: set[str] = set()
    for pos, (start_idx, rel_id, heading_title) in enumerate(heading_indices):
        end_idx = heading_indices[pos + 1][0] if pos + 1 < len(heading_indices) else len(lines)
        prose_lines: list[str] = []
        for ln in lines[start_idx + 1 : end_idx]:
            if ln.startswith("| R") or ln.startswith("| Batch |") or ln.startswith("| Item |") or ln.startswith("| ---"):
                continue
            prose_lines.append(ln)
        sum_title, can_do, status_txt = summary_by_rel.get(rel_id, (heading_title, "", ""))
        rank = RELEASE_ORDER.index(rel_id) if rel_id in RELEASE_ORDER else (len(RELEASE_ORDER) + pos)
        releases.append(
            {
                "release_id": rel_id,
                "rank_order": rank,
                "title": sum_title or heading_title,
                "what_someone_can_do": can_do,
                "status_summary": status_txt,
                "section_prose": "\n".join(prose_lines).strip(),
            }
        )
        seen_rel.add(rel_id)

    for rel_id, (sum_title, can_do, status_txt) in summary_by_rel.items():
        if rel_id not in seen_rel:
            rank = RELEASE_ORDER.index(rel_id) if rel_id in RELEASE_ORDER else len(releases)
            releases.append(
                {
                    "release_id": rel_id,
                    "rank_order": rank,
                    "title": sum_title,
                    "what_someone_can_do": can_do,
                    "status_summary": status_txt,
                    "section_prose": "",
                }
            )

    batches: list[dict[str, Any]] = []
    items: list[dict[str, Any]] = []
    for ln in lines:
        if not re.match(r"^\| R[0-9]+-", ln):
            continue
        raw_cells = [c.strip() for c in ln.strip("|").split("|")]
        first = raw_cells[0] if raw_cells else ""
        if _BATCH_ID_RE.fullmatch(first):
            cells = split_markdown_table_row(ln)
            if len(cells) < 5:
                cells = raw_cells
            key, outcome, deps_str, state, rem_str = cells[:5]
            confidence = cells[5] if len(cells) >= 6 else ""
            low, high = _parse_range(rem_str)
            deps = [] if deps_str in {"—", "-", ""} else [d.strip() for d in deps_str.split(",") if d.strip()]
            batches.append(
                {
                    "batch_id": key,
                    "release_id": key.split("-")[0],
                    "outcome": outcome,
                    "depends_on": deps,
                    "state": state,
                    "remaining_low": low,
                    "remaining_high": high,
                    "confidence": confidence,
                    "raw_row": ln,
                }
            )
        elif _ITEM_ID_RE.fullmatch(first):
            cells = split_markdown_table_row(ln)
            if not (8 <= len(cells) <= 12):
                cells = raw_cells
            key, change, owner, deps_str, done_when, state, rem_str = cells[:7]
            plan_review = cells[-1]
            confidence, difficulty, role, routing_reason = (cells[7:-1] + ["", "", "", ""])[:4]
            low, high = _parse_range(rem_str)
            deps = [] if deps_str in {"—", "-", ""} else [d.strip() for d in deps_str.split(",") if d.strip()]
            blocked_m = re.search(r"\bBlocked:\s*(\S.*)", " ".join((change, owner, done_when)), re.IGNORECASE)
            items.append(
                {
                    "item_id": key,
                    "batch_id": key.split(".")[0],
                    "release_id": key.split("-")[0],
                    "change_summary": change,
                    "owner_cell": owner,
                    "depends_on": deps,
                    "done_when": done_when,
                    "state": state,
                    "remaining_low": low,
                    "remaining_high": high,
                    "confidence": confidence,
                    "difficulty": difficulty,
                    "role": role,
                    "routing_reason": routing_reason,
                    "plan_review_cell": plan_review,
                    "blocked_reason": blocked_m.group(1).strip() if blocked_m else "",
                    "raw_row": ln,
                }
            )

    return releases, batches, items


def _parse_range(rem_str: str) -> tuple[int, int]:
    m = re.fullmatch(r"([0-9]+)-([0-9]+)", rem_str.strip())
    if not m:
        return (0, 0)
    return (int(m.group(1)), int(m.group(2)))


def parse_debt_register_markdown(debt_text: str) -> list[dict[str, Any]]:
    """Parse both table rows (`| APD-... |`) and prose closures (`APD-NEW-... is closed...`) losslessly."""
    by_id: dict[str, dict[str, Any]] = {}
    lines = debt_text.splitlines()

    # First pass: parse structured table rows
    for line_no, ln in enumerate(lines, 1):
        rm = re.match(r"^\|\s*(APD-(?:NEW-)?[0-9]+)\s*\|", ln)
        if not rm:
            continue
        debt_id = rm.group(1)
        cells = split_markdown_table_row(ln)
        if len(cells) >= 5:
            area = cells[1]
            status_cell = cells[-1]
            impact = cells[-2]
            evidence = " | ".join(cells[2:-2])
        elif len(cells) == 4:
            area = cells[1]
            evidence = cells[2]
            impact = ""
            status_cell = cells[3]
        else:
            area = cells[1] if len(cells) > 1 else ""
            evidence = " | ".join(cells[2:]) if len(cells) > 2 else ""
            impact = ""
            status_cell = ln.strip().rstrip("|").rsplit("|", 1)[-1].strip()

        is_closed = bool(_CLOSED_STATUS_RE.match(status_cell))
        owner_m = re.search(r"\bOwner:\s*(.*?)(?:\.(?=\s|$)|Removal test:|Evidence:|$)", status_cell)
        owners = list(dict.fromkeys(_PLAN_ITEM_TOKEN_RE.findall(owner_m.group(1) if owner_m else status_cell)))
        by_id[debt_id] = {
            "debt_id": debt_id,
            "kind": "table",
            "area": area,
            "evidence": evidence,
            "impact": impact,
            "status_cell": status_cell,
            "closure_note": status_cell if is_closed else "",
            "is_closed": is_closed,
            "owner_items": owners,
            "raw_entry": ln,
            "line_no": line_no,
        }

    # Second pass: merge top-of-file prose closures (`APD-NEW-136 is closed...`)
    idx = 0
    while idx < len(lines):
        ln = lines[idx]
        if re.match(r"^APD-(?:NEW-)?[0-9]+", ln):
            start_line = idx + 1
            para_lines = [ln]
            idx += 1
            while idx < len(lines) and lines[idx].strip() and not lines[idx].startswith("|") and not re.match(r"^APD-(?:NEW-)?[0-9]+", lines[idx]):
                para_lines.append(lines[idx])
                idx += 1
            para = " ".join(x.strip() for x in para_lines)
            first_sentence = para.split(".", 1)[0]
            closed_ids = list(dict.fromkeys(_APD_ID_TOKEN_RE.findall(first_sentence)))
            if not closed_ids:
                closed_ids = list(dict.fromkeys(_APD_ID_TOKEN_RE.findall(ln)))[:1]
            is_closed_prose = bool(re.search(r"\b(?:is|are)\s+closed\b", first_sentence, re.IGNORECASE))
            for cid in closed_ids:
                existing = by_id.get(cid)
                if existing is not None:
                    existing["is_closed"] = existing["is_closed"] or is_closed_prose
                    existing["closure_note"] = para
                    existing["raw_entry"] = existing["raw_entry"] + "\n\n" + para
                else:
                    owners = list(dict.fromkeys(_PLAN_ITEM_TOKEN_RE.findall(para)))
                    by_id[cid] = {
                        "debt_id": cid,
                        "kind": "prose",
                        "area": "Closed debt verification",
                        "evidence": para,
                        "impact": "",
                        "status_cell": "Closed (prose record)" if is_closed_prose else para[:160],
                        "closure_note": para if is_closed_prose else "",
                        "is_closed": is_closed_prose,
                        "owner_items": owners,
                        "raw_entry": para,
                        "line_no": start_line,
                    }
            continue
        idx += 1

    return list(by_id.values())


def parse_plan_review_file(path: Path) -> dict[str, Any]:
    raw_bytes = path.read_bytes()
    text = raw_bytes.decode("utf-8", errors="replace")
    header: dict[str, str] = {}
    for line in text.splitlines()[:25]:
        m = re.fullmatch(
            r"(item|reviewer|base|verdict|old-tests|allowed_languages|corpus_consistency):\s*(.+)",
            line.strip(),
        )
        if m and m.group(1) not in header:
            header[m.group(1)] = m.group(2).strip()
    items = [x.strip() for x in header.get("item", path.stem).split(",") if x.strip()]
    return {
        "stem": path.stem,
        "item_ids": items,
        "reviewer": header.get("reviewer", ""),
        "base_sha": header.get("base", ""),
        "verdict": header.get("verdict", ""),
        "allowed_languages": header.get("allowed_languages", ""),
        "sha256": hashlib.sha256(raw_bytes).hexdigest(),
        "markdown_text": text,
    }


def import_repo_plan_and_debt(
    store: FactoryStore,
    repo_root: Path,
    *,
    now: float | None = None,
) -> dict[str, Any]:
    """Losslessly import `application-platform-delivery.md`, `application-platform-debt.md`,
    `release-obligations.json`, and `docs/plan-reviews/*.md` into Factory SQLite."""
    ts = time.time() if now is None else now
    root = Path(repo_root).resolve()

    plan_path = root / "docs" / "application-platform-delivery.md"
    debt_path = root / "docs" / "application-platform-debt.md"
    obligations_path = root / "docs" / "release-obligations.json"
    reviews_dir = root / "docs" / "plan-reviews"

    if not plan_path.is_file():
        raise FileNotFoundError(f"delivery plan not found at {plan_path}")
    if not debt_path.is_file():
        raise FileNotFoundError(f"debt register not found at {debt_path}")

    plan_text = plan_path.read_text(encoding="utf-8")
    debt_text = debt_path.read_text(encoding="utf-8")
    releases, batches, items = parse_delivery_plan_markdown(plan_text)
    debts = parse_debt_register_markdown(debt_text)

    obligations: list[dict[str, Any]] = []
    obligations_text = ""
    if obligations_path.is_file():
        obligations_text = obligations_path.read_text(encoding="utf-8")
        ob_data = json.loads(obligations_text)
        for alloc in ob_data.get("allocations", []):
            if isinstance(alloc, dict) and alloc.get("id"):
                obligations.append(
                    {
                        "obligation_id": str(alloc["id"]),
                        "release_id": str(alloc.get("release") or alloc.get("destination") or ""),
                        "destination": str(alloc.get("destination") or alloc.get("release") or ""),
                        "payload_json": json.dumps(alloc, sort_keys=True),
                    }
                )

    reviews: list[dict[str, Any]] = []
    if reviews_dir.is_dir():
        for r_file in sorted(reviews_dir.glob("*.md")):
            reviews.append(parse_plan_review_file(r_file))

    snapshots = [
        ("docs/application-platform-delivery.md", _sha256_text(plan_text), len(plan_text.splitlines()), plan_text),
        ("docs/application-platform-debt.md", _sha256_text(debt_text), len(debt_text.splitlines()), debt_text),
    ]
    if obligations_text:
        snapshots.append(
            ("docs/release-obligations.json", _sha256_text(obligations_text), len(obligations_text.splitlines()), obligations_text)
        )

    store.replace_plan_registry(
        releases=releases,
        batches=batches,
        items=items,
        debts=debts,
        obligations=obligations,
        reviews=reviews,
        snapshots=snapshots,
        now=ts,
    )

    closed_cnt = sum(1 for d in debts if d["is_closed"])
    return {
        "imported_at": ts,
        "releases_count": len(releases),
        "batches_count": len(batches),
        "plan_items_count": len(items),
        "debt_items_count": len(debts),
        "open_debt_count": len(debts) - closed_cnt,
        "closed_debt_count": closed_cnt,
        "obligations_count": len(obligations),
        "plan_reviews_count": len(reviews),
        "source_digests": {doc_key: digest for doc_key, digest, _lc, _txt in snapshots},
    }


def validate_plan_registry(store: FactoryStore) -> dict[str, Any]:
    """Validate release ordering, batch/item DAG acyclicity, and debt owner existence directly in SQLite."""
    errors: list[str] = []
    releases = store.list_plan_releases()
    batches = store.list_plan_batches()
    items = store.list_plan_items()
    debts = store.list_debt_items()
    live_landed = {w.item for w in store.list_items(status="landed")}

    ranks = {r["release_id"]: int(r["rank_order"]) for r in releases}
    for idx, rname in enumerate(RELEASE_ORDER):
        ranks.setdefault(rname, idx)

    batch_by_id = {b["batch_id"]: b for b in batches}
    item_by_id = {it["item_id"]: it for it in items}

    def _effective_state(item_id: str, raw_state: str) -> str:
        return "done" if item_id in live_landed else raw_state

    graph: dict[str, list[str]] = {}
    state_map: dict[str, str] = {}
    for b in batches:
        bid = b["batch_id"]
        members = [it["item_id"] for it in items if it["batch_id"] == bid]
        graph[bid] = list(b["depends_on"]) + members
        state_map[bid] = str(b["state"])

    for it in items:
        iid = it["item_id"]
        if it["batch_id"] not in batch_by_id:
            errors.append(f"plan item {iid} references missing batch {it['batch_id']}")
        graph[iid] = list(it["depends_on"])
        state_map[iid] = _effective_state(iid, str(it["state"]))

    for node_id, deps in graph.items():
        own_rel = node_id.split("-")[0]
        for dep in deps:
            if dep not in graph:
                errors.append(f"unknown dependency {node_id} -> {dep}")
                continue
            dep_rel = dep.split("-")[0]
            if own_rel in ranks and dep_rel in ranks and ranks[dep_rel] > ranks[own_rel]:
                errors.append(f"dependency points to later release: {node_id} -> {dep}")
            if state_map.get(node_id) == "done" and state_map.get(dep) != "done":
                errors.append(f"completed node {node_id} depends on unfinished {dep} ({state_map.get(dep)})")

    visiting: set[str] = set()
    visited: set[str] = set()

    def _visit(nid: str) -> None:
        if nid in visiting:
            errors.append(f"dependency cycle involving {nid}")
            return
        if nid in visited or nid not in graph:
            return
        visiting.add(nid)
        for d in graph[nid]:
            _visit(d)
        visiting.remove(nid)
        visited.add(nid)

    for nid in graph:
        _visit(nid)

    # Check explicit `APD-[0-9]+` Owner clauses resolve to a known plan item (matching check-release-plan.py)
    for d in debts:
        if d["is_closed"] or not re.fullmatch(r"APD-[0-9]+", str(d["debt_id"])):
            continue
        status_cell = str(d.get("status_cell") or "")
        owner_m = re.search(r"\bOwner:\s*(.*?)(?:\.(?=\s|$)|Removal test:|Evidence:|$)", status_cell)
        if not owner_m:
            continue
        owner_keys = list(dict.fromkeys(_PLAN_ITEM_TOKEN_RE.findall(owner_m.group(1))))
        if not owner_keys:
            errors.append(f"{d['debt_id']}: Owner clause names no plan item")
        elif not any(k in item_by_id or any(it_k.startswith(k[:6]) for it_k in item_by_id) for k in owner_keys):
            errors.append(f"{d['debt_id']}: Owner clause references unknown item(s) {owner_keys}")

    return {
        "ok": len(errors) == 0,
        "error_count": len(errors),
        "errors": errors[:50],
        "releases_count": len(releases),
        "batches_count": len(batches),
        "plan_items_count": len(items),
        "debt_items_count": len(debts),
    }


def build_plan_view_payload(
    store: FactoryStore,
    *,
    release_filter: str = "",
    state_filter: str = "open",
) -> dict[str, Any]:
    releases = store.list_plan_releases()
    batches = store.list_plan_batches()
    items = store.list_plan_items()
    work_by_id = {w.item: w for w in store.list_items()}
    snapshots = store.list_plan_source_snapshots()

    rel_stats: dict[str, dict[str, int]] = {}
    enriched_items: list[dict[str, Any]] = []
    for it in items:
        iid = str(it["item_id"])
        rel = str(it["release_id"])
        w_row = work_by_id.get(iid)
        live_status = w_row.status if w_row is not None else None
        eff_state = "done" if (it["state"] == "done" or live_status == "landed") else str(it["state"])
        st_slot = rel_stats.setdefault(rel, {"total": 0, "done": 0, "open": 0, "in_factory": 0, "rem_low": 0, "rem_high": 0})
        st_slot["total"] += 1
        if eff_state == "done":
            st_slot["done"] += 1
        else:
            st_slot["open"] += 1
            st_slot["rem_low"] += int(it["remaining_low"])
            st_slot["rem_high"] += int(it["remaining_high"])
        if w_row is not None and w_row.status != "landed":
            st_slot["in_factory"] += 1

        if release_filter and rel != release_filter:
            continue
        if state_filter == "open" and eff_state == "done":
            continue
        if state_filter == "done" and eff_state != "done":
            continue
        if state_filter == "factory" and w_row is None:
            continue
        enriched_items.append(
            {
                **it,
                "effective_state": eff_state,
                "factory_status": live_status,
                "in_factory": w_row is not None,
            }
        )

    release_cards: list[dict[str, Any]] = []
    for r in releases:
        rid = str(r["release_id"])
        st = rel_stats.get(rid, {"total": 0, "done": 0, "open": 0, "in_factory": 0, "rem_low": 0, "rem_high": 0})
        release_cards.append({**r, **st})

    filtered_batches = [
        b for b in batches
        if (not release_filter or b["release_id"] == release_filter)
        and (state_filter != "open" or b["state"] != "done")
        and (state_filter != "done" or b["state"] == "done")
    ]

    return {
        "has_plan": len(releases) > 0 or len(items) > 0,
        "release_filter": release_filter,
        "state_filter": state_filter,
        "total_items": len(items),
        "done_items": sum(x["done"] for x in rel_stats.values()),
        "open_items": sum(x["open"] for x in rel_stats.values()),
        "releases": release_cards,
        "batches": filtered_batches[:200],
        "items": enriched_items[:300],
        "matching_items_count": len(enriched_items),
        "snapshots": snapshots,
    }


def build_debt_view_payload(
    store: FactoryStore,
    *,
    status_filter: str = "open",
) -> dict[str, Any]:
    all_debts = store.list_debt_items()
    work_ids = {w.item for w in store.list_items()}
    open_cnt = sum(1 for d in all_debts if not d["is_closed"])
    closed_cnt = len(all_debts) - open_cnt

    if status_filter == "open":
        filtered = [d for d in all_debts if not d["is_closed"]]
    elif status_filter == "closed":
        filtered = [d for d in all_debts if d["is_closed"]]
    else:
        filtered = all_debts

    rows: list[dict[str, Any]] = []
    for d in filtered[:400]:
        rows.append(
            {
                **d,
                "factory_owner_links": [oid for oid in d["owner_items"] if oid in work_ids],
            }
        )
    return {
        "has_debt": len(all_debts) > 0,
        "status_filter": status_filter,
        "total_count": len(all_debts),
        "open_count": open_cnt,
        "closed_count": closed_cnt,
        "matching_count": len(filtered),
        "items": rows,
    }
