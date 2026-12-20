"""Read-only repair history shared by the Steward, Retrospective Facilitator and flat planning.

The history links one item's repair attempts to the obligation they serve: the originating
parent Outcome, Non-goals and Acceptance; the split-review findings and Chair rulings derived
from it, with each finding's current authority; the approaches already tried; and the
base-relative footprint of every recorded candidate. It is descriptive evidence only. It sets
no caps, thresholds or blocks and never writes to the store.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import sqlite3
import subprocess
from typing import Any, Callable

from .reviewer import is_test_or_doc_path
from .state import FactoryStore, WorkItemRow

RECONSIDERATION_QUESTION = (
    "Does the remaining failure demonstrate an implementation defect, or does it reveal that the current "
    "interpretation or architecture is unsuitable? Compare incremental repair with replacing or deleting "
    "the mechanism from the assigned base."
)

ORIGINATING_SECTIONS = ("outcome", "non-goals", "acceptance")
RECONSIDER_RUN_PREFIX = "chair-reconsider-"

# The same section boundaries as factory/spec.py: an unindented Markdown heading, or an unindented
# single-token key such as `Acceptance:`. Indented lines and prose keys with spaces, dots or slashes
# (`  - In open/control/foo.rs: ...`, `Define Public Engine Interface v0: ...`) stay in their section.
_HEADER_RE = re.compile(r"^(?:#{1,6}[ \t]+(?P<heading>\S.*?)[ \t#]*$|(?P<key>[A-Za-z][A-Za-z0-9_-]*):(?P<rest>.*)$)")
_FENCE_RE = re.compile(r"^[ \t]*(?:```|~~~)")
_SHA_RE = re.compile(r"[a-f0-9]{40}|[a-f0-9]{64}")
_HISTORY_ERRORS = (sqlite3.Error, OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError)


def _section_name(raw: str) -> str:
    return re.sub(r"[\s_]+", "-", raw.strip().rstrip(":").strip().casefold())


def spec_sections(text: str | None) -> dict[str, str]:
    """Split a spec into its named sections, keyed by normalized lower-case header name."""
    sections: dict[str, list[str]] = {}
    current: list[str] | None = None
    in_fence = False
    for line in (text or "").replace("\r\n", "\n").split("\n"):
        if _FENCE_RE.match(line):
            in_fence = not in_fence
        header = None if in_fence else _HEADER_RE.match(line)
        if header:
            name = _section_name(header["heading"] or header["key"])
            current = sections.setdefault(name, [])
            rest = (header["rest"] or "").strip()
            if rest:
                current.append(rest)
        elif current is not None:
            current.append(line)
    return {name: "\n".join(lines).strip() for name, lines in sections.items()}


def originating_sections(text: str | None) -> dict[str, str]:
    """Return the Outcome, Non-goals and Acceptance sections present in a spec, in that order."""
    found: dict[str, str] = {}
    sections = spec_sections(text)
    for wanted in ORIGINATING_SECTIONS:
        for name, body in sections.items():
            if (name == wanted or name.startswith(wanted + "-")) and body:
                found[wanted] = body
                break
    return found


def _ancestors(store: FactoryStore, item: str) -> list[str]:
    """Nearest parent first, following each item's logical parent.

    A flat replacement patch is physically parented on the outer item but logically replaces an
    intermediate slice (`flat_split_patches.target`); the logical parent comes first, exactly as in
    factory.retrospective_split.get_slice, so `outer -> slice -> patch` yields `[slice, outer]`.
    """
    chain: list[str] = []
    seen = {item}
    current = item
    while True:
        row = store._conn.execute(
            "SELECT coalesce(f.target, s.parent) AS up FROM retrospective_slices s "
            "LEFT JOIN flat_split_patches f ON f.item=s.item WHERE s.item=?", (current,),
        ).fetchone()
        if row is None or row["up"] is None:
            return chain
        up = str(row["up"])
        if up in seen:
            return chain
        seen.add(up)
        chain.append(up)
        current = up


def _seal(row: WorkItemRow | None, item: str) -> str:
    # The Chair's spec identity (factory.chair.chair_spec_identity) without importing the Chair.
    if row is None:
        return ""
    return row.spec_sha256 or hashlib.sha256(item.encode("utf-8")).hexdigest()


def _clip(text: Any, limit: int = 600) -> str:
    """Trim free-text notes for display. Spec sections and footprints are never trimmed."""
    value = " ".join(str(text or "").split())
    return value if len(value) <= limit else value[:limit] + " ..."


def _obligation_section(store: FactoryStore, row: WorkItemRow, ancestors: list[str],
                        redact: Callable[[str], str]) -> list[str]:
    lines = ["### Originating obligation"]
    scopes = [row.item, *ancestors]
    for depth, scope in enumerate(scopes):
        scope_row = row if depth == 0 else store.get_item(scope)
        if scope_row is None:
            lines.append(f"- {scope}: work item not found")
            continue
        role = ("this item" if depth == 0 else
                "originating parent" if depth == len(scopes) - 1 else "intermediate parent")
        lines.append(f"#### {scope} ({role}, seal {scope_row.spec_sha256 or 'unsealed'})")
        sections = originating_sections(scope_row.spec_text)
        sketch = spec_sections(scope_row.spec_text).get("sketch", "")
        if not sections and not sketch:
            lines.append("(no Outcome, Non-goals or Acceptance section in the sealed spec)")
        # Sealed acceptance text is authoritative and never redacted.
        for name, body in sections.items():
            lines.append(f"{name.capitalize()}:\n{body}")
        if sketch:
            lines.append(f"Sketch:\n{sketch}")
        split = store._conn.execute(
            "SELECT retro_id, spec_sha, rejected_head FROM retrospective_splits WHERE parent=?", (scope,),
        ).fetchone()
        if split:
            lines.append(f"Split by retrospective {split['retro_id']} at seal {split['spec_sha']} "
                         f"(rejected head {split['rejected_head'] or 'none'}).")
        plan = store._conn.execute(
            "SELECT p.payload_json FROM flat_split_patches f JOIN flat_split_plans p ON p.item=f.target "
            "WHERE f.item=?", (scope,),
        ).fetchone()
        if plan:
            pins = json.loads(plan["payload_json"]).get("pins") or {}
            lines.append(f"Flat replacement patch of {pins.get('item')}: originating review #{pins.get('review')}, "
                         f"Chair ruling #{pins.get('ruling')}, inbox #{pins.get('event')}.")
        repairs = store._conn.execute(
            """SELECT p.parent, p.review_id, 'original' AS kind FROM split_completion_repairs p WHERE p.item=?
               UNION ALL SELECT p.parent, f.review_id, 'follow-up' FROM split_repair_followups f
               JOIN split_completion_repairs p ON p.item=f.item WHERE f.item=? ORDER BY review_id""",
            (scope, scope),
        ).fetchall()
        for repair in repairs:
            review = store._conn.execute(
                "SELECT r.notes, f.findings_json FROM reviews r LEFT JOIN split_review_findings f ON f.review_id=r.id "
                "WHERE r.id=?", (repair["review_id"],),
            ).fetchone()
            if review is None:
                continue
            lines.append(redact(f"Originating split-review finding(s), {repair['kind']} review #{repair['review_id']} "
                                f"of {repair['parent']}: {_clip(review['notes'], 1200)}"))
            if review["findings_json"]:
                lines.append(redact(f"Classified findings: {review['findings_json']}"))
    return lines


def _finding_key(finding: Any) -> str:
    text = finding.get("finding") if isinstance(finding, dict) else finding
    return " ".join(str(text or "").casefold().split())


def _rulings_section(store: FactoryStore, row: WorkItemRow, ancestors: list[str]) -> list[str]:
    lines = ["### Chair rulings and current authority"]
    # Newest superseding ruling first; keep that precedence when two rulings withdraw the same finding.
    withdrawals: dict[tuple[int, int | None], dict[str, Any]] = {}
    for entry in store.active_supersessions(row.item, spec_sha256=_seal(row, row.item)):
        withdrawals.setdefault((int(entry["ruling_id"]), entry["finding_index"]), entry)
    any_ruling = False
    for scope in (row.item, *ancestors):
        scope_row = row if scope == row.item else store.get_item(scope)
        seal = _seal(scope_row, scope)
        for entry in store.active_supersessions(scope, spec_sha256=seal or None):
            withdrawals.setdefault((int(entry["ruling_id"]), entry["finding_index"]), entry)
        rulings = list(reversed(store.list_chair_rulings(item=scope, limit=200)))
        if not rulings:
            continue
        any_ruling = True
        lines.append(f"#### Rulings for {scope} (current seal {seal or 'unknown'})")
        for ruling in rulings:
            ruling_id = int(ruling["id"])
            current = bool(seal) and ruling["spec_sha256"] == seal
            reconsider = str(ruling.get("run_id") or "").startswith(RECONSIDER_RUN_PREFIX)
            kind = "targeted reconsideration" if reconsider else "candidate review"
            lines.append(f"- Ruling #{ruling_id} ({ruling['stage']}, {kind}, run {ruling['run_id']}) -> "
                         f"{ruling['final_verdict']}: {_clip(ruling.get('chair_summary'), 400)}")
            if not current:
                lines.append(f"  Seal {ruling['spec_sha256'] or 'none'}: EARLIER SEAL (non-current); "
                             "its findings carry no authority under the current seal.")
            for entry in ruling.get("supersedes") or []:
                scope_text = ("all findings" if entry.get("finding_index") is None
                              else f"finding {entry.get('finding_index')}")
                lines.append(f"  Withdraws ruling #{entry.get('ruling_id')} {scope_text}: {_clip(entry.get('reason'), 300)}")
            for index, finding in enumerate(ruling["upheld"]):
                candidates = [w for w in (withdrawals.get((ruling_id, index)), withdrawals.get((ruling_id, None))) if w]
                withdrawal = max(candidates, key=lambda w: w["superseding_ruling_id"]) if candidates else None
                if not current:
                    status = "EARLIER SEAL (non-current)"
                elif withdrawal:
                    status = (f"WITHDRAWN by ruling #{withdrawal['superseding_ruling_id']}: "
                              f"{_clip(withdrawal['reason'], 300)}")
                    if withdrawal.get("replacement_contract"):
                        status += f" Replacement contract: {_clip(withdrawal['replacement_contract'], 300)}"
                else:
                    status = "ACTIVE"
                criterion = finding.get("criterion") if isinstance(finding, dict) else ""
                text = finding.get("finding") if isinstance(finding, dict) else finding
                lines.append(f"  [{index}] {status}. "
                             + (f"Criterion: {_clip(criterion, 300)}. " if criterion else "")
                             + f"Finding: {_clip(text, 400)}")
        lines.extend(_finding_trajectory(rulings))
    if not any_ruling:
        lines.append("(no Chair rulings recorded for this item or its parents)")
    return lines


def _finding_trajectory(rulings: list[dict[str, Any]]) -> list[str]:
    """Compare consecutive candidate-review rulings of one stage and seal (oldest first).

    Targeted reconsiderations adjudicate a single challenge and are not candidate reviews: a partial
    withdrawal with no upheld findings must not read as the candidate having resolved the rest.
    """
    lines: list[str] = []
    previous: dict[tuple[str, str], dict[str, Any]] = {}
    for ruling in rulings:
        if str(ruling.get("run_id") or "").startswith(RECONSIDER_RUN_PREFIX):
            continue
        key = (str(ruling["stage"]), str(ruling["spec_sha256"]))
        before = previous.get(key)
        previous[key] = ruling
        if before is None:
            continue
        old = {_finding_key(f): i for i, f in enumerate(before["upheld"])}
        new = {_finding_key(f): i for i, f in enumerate(ruling["upheld"])}
        resolved = [old[k] for k in old if k not in new]
        introduced = [new[k] for k in new if k not in old]
        repeated = [new[k] for k in new if k in old]
        lines.append(f"  Ruling #{before['id']} -> #{ruling['id']} ({key[0]}): "
                     f"resolved #{before['id']} findings {resolved}, newly introduced #{ruling['id']} findings "
                     f"{introduced}, repeated #{ruling['id']} findings {repeated}. "
                     "(Literal prose comparison only; verify underlying obligations independently.)")
    return lines


def _approaches_section(store: FactoryStore, row: WorkItemRow, ancestors: list[str], runs: list[dict[str, Any]]) -> list[str]:
    lines = ["### Prior approaches"]
    scopes = (row.item, *ancestors)
    for run in runs:
        lines.append(f"- Run {run['run_id']} ({run['item']} r{run.get('round_number')}, {run.get('stage')}, "
                     f"{run.get('pool')}:{run.get('model')}): status={run.get('status')} "
                     f"failure={run.get('failure_class') or 'none'}")
    marks = ",".join("?" * len(scopes))
    retros = store._conn.execute(
        f"SELECT retro_id, run_id, item, round_number, root_cause_class, pattern_key, disposition, disposition_note "
        f"FROM retrospectives WHERE item IN ({marks}) ORDER BY created_at, retro_id", scopes,
    ).fetchall()
    for retro in retros:
        refs = []
        for ruling in store.list_chair_rulings(run_id=str(retro["run_id"]), limit=20):
            refs.append(f"Chair ruling #{ruling['id']} findings {list(range(len(ruling['upheld'])))}")
        for review in store._conn.execute("SELECT id FROM reviews WHERE run_id=? ORDER BY id", (retro["run_id"],)):
            refs.append(f"review #{review['id']}")
        lines.append(f"- Retrospective {retro['retro_id']} ({retro['item']} r{retro['round_number']}): "
                     f"pattern_key={retro['pattern_key']} (failure diagnosis), root cause={retro['root_cause_class']}, "
                     f"disposition={retro['disposition']}: {_clip(retro['disposition_note'], 400)}")
        lines.append(f"  Obligation refs (separate from pattern_key): {', '.join(refs) or 'none recorded'}")
    for scope in scopes:
        for action in reversed(store.list_steward_actions(item=scope, limit=20)):
            lines.append(f"- Steward {action['action']} on {scope} ({action['incident_kind']}): "
                         f"diagnosis: {_clip(action['diagnosis'], 400)} fix_scope: {_clip(action['fix_scope'], 400)}")
    if len(lines) == 1:
        lines.append("(no prior runs, retrospectives or Steward actions)")
    return lines


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, timeout=60,
    ).stdout.decode("utf-8", errors="replace")


def measure_footprint(repo: Path, base: str, head: str) -> dict[str, int] | None:
    """Describe `base..head`; None when either SHA is not a full hex object resolvable in `repo`."""
    if not all(_SHA_RE.fullmatch(sha or "") for sha in (base, head)):
        return None
    try:
        for sha in (base, head):
            _git(repo, "cat-file", "-e", f"{sha}^{{commit}}")
        span = (f"{base}^{{commit}}", f"{head}^{{commit}}", "--")
        diff_args = ("diff", "--no-renames", "--no-ext-diff", "--no-textconv", "--no-color")
        numstat = _git(repo, *diff_args, "--numstat", "-z", *span)
        raw = _git(repo, *diff_args, *span)
    except (OSError, subprocess.SubprocessError):
        return None
    out = {"files": 0, "prod_add": 0, "prod_del": 0, "test_add": 0, "test_del": 0, "raw_chars": len(raw)}
    for record in numstat.split("\0"):
        if not record.strip():
            continue
        added, deleted, path = record.split("\t", 2)
        bucket = "test" if is_test_or_doc_path(path) else "prod"
        out["files"] += 1
        out[f"{bucket}_add"] += int(added) if added.isdigit() else 0
        out[f"{bucket}_del"] += int(deleted) if deleted.isdigit() else 0
    return out


def _footprint_section(repo: Path, runs: list[dict[str, Any]]) -> list[str]:
    lines = ["### Base-relative footprint history (descriptive evidence; no size limit applies)"]
    for run in reversed(runs):
        base, head = str(run.get("base_sha") or ""), str(run.get("head_sha") or "")
        measured = measure_footprint(repo, base, head)
        if measured is None:
            lines.append(f"- Run {run['run_id']} ({run['item']} r{run.get('round_number')}): footprint unavailable "
                         "(no resolvable pinned base and head)")
            continue
        lines.append(f"- Run {run['run_id']} ({run['item']} r{run.get('round_number')}) {base[:12]}..{head[:12]}: "
                     f"{measured['files']} files, production +{measured['prod_add']}/-{measured['prod_del']} LOC, "
                     f"test/doc +{measured['test_add']}/-{measured['test_del']} LOC, "
                     f"{measured['raw_chars']:,} raw diff chars")
    if len(lines) == 1:
        lines.append("(no recorded runs)")
    return lines


def _section(build, *args, redact: Callable[[str], str] | None = None) -> list[str]:
    try:
        lines = build(*args)
        return [redact(line) for line in lines] if redact else lines
    except _HISTORY_ERRORS as exc:
        return [f"### {build.__name__.strip('_').replace('_', ' ')} unavailable: {type(exc).__name__}: {exc}"]


def build_repair_history_context(repo_root: Path, store: FactoryStore, row: WorkItemRow | None, *,
                                 max_runs: int = 10, redact: Callable[[str], str] | None = None) -> str:
    """Render the shared, read-only repair history for one item and its split ancestry.

    `redact` rewrites derived evidence (rulings, findings, approaches) such as mechanisms a reviewed
    amendment retired. It is never applied to sealed Outcome, Non-goals or Acceptance text.
    """
    derived = redact or (lambda text: text)
    if row is None:
        return "## Repair History\n(work item not found)\n"
    try:
        ancestors = _ancestors(store, row.item)
    except _HISTORY_ERRORS:
        ancestors = []
    try:
        runs = sorted(
            (run for scope in (row.item, *ancestors) for run in store.list_runs_for_item(scope, limit=max_runs)),
            key=lambda run: (float(run.get("started_at") or 0), str(run["run_id"])), reverse=True,
        )[:max_runs]
    except _HISTORY_ERRORS:
        runs = []
    blocks = [
        f"## Repair History for {row.item}",
        "Read-only evidence linking each attempt to the obligation it serves. Rejected commits are evidence, "
        "not an architecture to inherit.",
        *_section(_obligation_section, store, row, ancestors, derived),
        *_section(_rulings_section, store, row, ancestors, redact=derived),
        *_section(_approaches_section, store, row, ancestors, runs, redact=derived),
        *_section(_footprint_section, Path(repo_root), runs),
        "### Architectural reconsideration",
        RECONSIDERATION_QUESTION,
    ]
    return "\n".join(blocks) + "\n"
