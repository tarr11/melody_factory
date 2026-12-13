"""Enforced post-failure retrospectives, Facilitator role, and automatic guidance synthesis.

Grounded in Etsy's Debriefing Facilitation Guide (local rationality, timeline before solutions)
and Google SRE Postmortem Culture (multi-causal 5 Whys, concrete prevention actions, synthesis).
"""

from __future__ import annotations

import html
import json
import re
import time
from typing import Any

from .config import FactoryConfig
from .development_plans import obj as extract_json_obj
from .prompts import render_prompt
from .state import FactoryStore

SCHEMA = """
CREATE TABLE IF NOT EXISTS retrospectives (
    retro_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL UNIQUE,
    item TEXT NOT NULL,
    round_number INTEGER NOT NULL,
    failure_class TEXT NOT NULL,
    root_cause_class TEXT NOT NULL,
    pattern_key TEXT NOT NULL,
    timeline_json TEXT NOT NULL,
    local_rationality TEXT NOT NULL,
    whys_json TEXT NOT NULL,
    recurrence_count INTEGER NOT NULL DEFAULT 0,
    prior_retro_ids_json TEXT NOT NULL DEFAULT '[]',
    disposition TEXT NOT NULL,
    disposition_note TEXT NOT NULL DEFAULT '',
    actions_json TEXT NOT NULL,
    synthesized_guidance_json TEXT NOT NULL DEFAULT '[]',
    facilitator_pool TEXT,
    facilitator_model TEXT,
    status TEXT NOT NULL DEFAULT 'concluded',
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS retrospectives_item_idx ON retrospectives(item, created_at);
CREATE INDEX IF NOT EXISTS retrospectives_pattern_idx ON retrospectives(pattern_key, created_at);

CREATE TABLE IF NOT EXISTS factory_guidance (
    pattern_key TEXT PRIMARY KEY,
    target_role TEXT NOT NULL,
    rule_text TEXT NOT NULL,
    evidence_retro_ids_json TEXT NOT NULL DEFAULT '[]',
    hit_count INTEGER NOT NULL DEFAULT 1,
    active INTEGER NOT NULL DEFAULT 1,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS factory_guidance_role_idx ON factory_guidance(target_role, active, updated_at);
"""

VALID_ROOT_CAUSE_CLASSES = frozenset({
    "item_code",
    "spec_too_large",
    "factory_bug",
    "harness_or_tooling",
    "spec_conflict",
})
VALID_DISPOSITIONS = frozenset({
    "item_fix",
    "split_item",
    "factory_or_harness_fix",
    "spec_conflict",
})
VALID_ACTION_CATEGORIES = frozenset({"mitigation", "prevention", "detection"})
VALID_GUIDANCE_ROLES = frozenset({"worker", "reviewer", "spec_author", "factory"})
TRANSIENT_FAILURE_CLASSES = frozenset({"worker_quota_429", "worker_infra", "score_gap"})
TRANSIENT_EXIT_CODES = frozenset({-15, 137, 143, 42})

_PATTERN_KEY_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{2,63}$")
_FORBIDDEN_GUIDANCE_RE = re.compile(
    r"\b(skip|disable|bypass|ignore|drop|loosen|weaken)\s+(the\s+)?(push[-_ ]?gate|tests?|code\s+review|security|gate|verification|spec)\b",
    re.IGNORECASE,
)
_SHALLOW_EXCUSE_RE = re.compile(
    r"^\s*(worker\s+should\s+(do\s+better|be\s+more\s+careful)|try\s+again|retry\s+with\s+a\s+stronger\s+model)\s*\.?\s*$",
    re.IGNORECASE,
)


def needs_retrospective(store: FactoryStore, item_id: str) -> dict[str, Any] | None:
    """Return the latest real failed run for `item_id` lacking a concluded retrospective, or None."""
    row = store._conn.execute(
        "SELECT * FROM runs WHERE item=? AND status='failed' AND ended_at IS NOT NULL "
        "ORDER BY started_at DESC LIMIT 1",
        (item_id,),
    ).fetchone()
    if row is None:
        return None
    run = dict(row)
    fcls = str(run.get("failure_class") or "").strip()
    if fcls in TRANSIENT_FAILURE_CLASSES:
        return None
    if run.get("exit_code") in TRANSIENT_EXIT_CODES:
        return None
    # If a later run already succeeded, no retrospective is blocking.
    newer_ok = store._conn.execute(
        "SELECT 1 FROM runs WHERE item=? AND status='succeeded' AND started_at > ? LIMIT 1",
        (item_id, float(run.get("started_at") or 0.0)),
    ).fetchone()
    if newer_ok is not None:
        return None
    done = store._conn.execute(
        "SELECT 1 FROM retrospectives WHERE run_id=? AND status='concluded' LIMIT 1",
        (run["run_id"],),
    ).fetchone()
    if done is not None:
        return None
    return run


def list_retrospectives(
    store: FactoryStore,
    *,
    item: str | None = None,
    pattern_key: str | None = None,
    limit: int = 30,
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if item:
        clauses.append("item=?")
        params.append(item)
    if pattern_key:
        clauses.append("pattern_key=?")
        params.append(pattern_key)
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    params.append(int(limit))
    rows = store._conn.execute(
        f"SELECT * FROM retrospectives {where} ORDER BY created_at DESC LIMIT ?",
        tuple(params),
    ).fetchall()
    return [dict(r) for r in rows]


def list_active_guidance(
    store: FactoryStore,
    *,
    target_role: str | None = None,
    limit: int = 15,
) -> list[dict[str, Any]]:
    if target_role:
        rows = store._conn.execute(
            "SELECT * FROM factory_guidance WHERE active=1 AND target_role=? "
            "ORDER BY hit_count DESC, updated_at DESC LIMIT ?",
            (target_role, int(limit)),
        ).fetchall()
    else:
        rows = store._conn.execute(
            "SELECT * FROM factory_guidance WHERE active=1 "
            "ORDER BY target_role, hit_count DESC, updated_at DESC LIMIT ?",
            (int(limit),),
        ).fetchall()
    return [dict(r) for r in rows]


def format_active_guidance(store: FactoryStore, target_role: str, *, limit: int = 15) -> str:
    """Format synthesized active guidance rules for injection into worker/reviewer prompts."""
    rules = list_active_guidance(store, target_role=target_role, limit=limit)
    if not rules:
        return ""
    lines = ["## Synthesized Factory Guidance (from Recorded Retrospectives)"]
    for r in rules:
        lines.append(f"- [{r['pattern_key']}] {r['rule_text']}")
    return "\n".join(lines) + "\n"


def _normalize_pattern_key(raw: Any) -> str:
    s = re.sub(r"[^a-z0-9_-]+", "_", str(raw or "").strip().lower()).strip("_-")
    if len(s) < 3:
        raise ValueError("pattern_key must be at least 3 slug characters")
    s = s[:64]
    if not _PATTERN_KEY_RE.match(s):
        raise ValueError(f"Invalid pattern_key: {raw!r}")
    return s


def validate_retrospective_payload(
    raw_text: str,
    *,
    prior_same_pattern_count: int = 0,
) -> dict[str, Any]:
    """Parse and mechanically validate a Facilitator retrospective JSON response."""
    data = extract_json_obj(raw_text)

    timeline = data.get("timeline")
    if not isinstance(timeline, list) or not (1 <= len(timeline) <= 15) or any(not isinstance(x, str) or not x.strip() for x in timeline):
        raise ValueError("timeline must be a non-empty list of factual event strings (1-15)")

    local_rat = str(data.get("local_rationality") or "").strip()
    if len(local_rat) < 12 or _SHALLOW_EXCUSE_RE.match(local_rat):
        raise ValueError("local_rationality must explain concrete system/prompt/tool conditions")

    whys = data.get("whys")
    if not isinstance(whys, list) or not (3 <= len(whys) <= 7) or any(not isinstance(x, str) or not x.strip() for x in whys):
        raise ValueError("whys must contain 3-7 non-empty causal steps")

    root_cause_class = str(data.get("root_cause_class") or "").strip()
    if root_cause_class not in VALID_ROOT_CAUSE_CLASSES:
        raise ValueError(f"Invalid root_cause_class: {root_cause_class!r}")

    pattern_key = _normalize_pattern_key(data.get("pattern_key"))

    disposition = str(data.get("disposition") or "").strip()
    if disposition not in VALID_DISPOSITIONS:
        raise ValueError(f"Invalid disposition: {disposition!r}")

    if prior_same_pattern_count >= 2 and disposition == "item_fix":
        raise ValueError(
            f"Recurrence ratchet: pattern_key {pattern_key!r} already occurred {prior_same_pattern_count} times; "
            "item_fix is disallowed — must escalate to split_item, factory_or_harness_fix, or spec_conflict"
        )

    disposition_note = str(data.get("disposition_note") or "").strip()
    if len(disposition_note) < 10 or _SHALLOW_EXCUSE_RE.match(disposition_note):
        raise ValueError("disposition_note must state a concrete actionable next step")

    raw_actions = data.get("actions")
    if not isinstance(raw_actions, list) or not (1 <= len(raw_actions) <= 8):
        raise ValueError("actions must contain 1-8 concrete action items")
    actions: list[dict[str, str]] = []
    for act in raw_actions:
        if not isinstance(act, dict):
            raise ValueError("each action must be an object")
        cat = str(act.get("category") or "").strip().lower()
        owner = str(act.get("owner") or "").strip()
        desc = str(act.get("description") or "").strip()
        if cat not in VALID_ACTION_CATEGORIES or not owner or len(desc) < 8 or _SHALLOW_EXCUSE_RE.match(desc):
            raise ValueError(f"invalid action entry: {act!r}")
        actions.append({"category": cat, "owner": owner[:40], "description": desc[:1000]})

    raw_guidance = data.get("guidance_synthesis") or []
    if not isinstance(raw_guidance, list) or len(raw_guidance) > 5:
        raise ValueError("guidance_synthesis must be a list of at most 5 rules")
    guidance: list[dict[str, str]] = []
    for g in raw_guidance:
        if not isinstance(g, dict):
            raise ValueError("each guidance_synthesis item must be an object")
        g_key = _normalize_pattern_key(g.get("pattern_key"))
        g_role = str(g.get("target_role") or "").strip().lower()
        g_text = str(g.get("rule_text") or "").strip()
        if g_role not in VALID_GUIDANCE_ROLES or len(g_text) < 12 or len(g_text) > 500:
            raise ValueError(f"invalid guidance_synthesis entry: {g!r}")
        if _FORBIDDEN_GUIDANCE_RE.search(g_text):
            raise ValueError(f"guidance rule cannot weaken gates/tests/security: {g_text!r}")
        guidance.append({"pattern_key": g_key, "target_role": g_role, "rule_text": g_text})

    raw_slices = data.get("split_slices") or []
    if not isinstance(raw_slices, list) or len(raw_slices) > 5:
        raise ValueError("split_slices must be a list of at most 5 slice objects")
    split_slices: list[dict[str, Any]] = []
    for sl in raw_slices:
        if not isinstance(sl, dict):
            raise ValueError("each split_slices entry must be an object")
        s_item = str(sl.get("item") or "").strip()
        s_title = str(sl.get("title") or "").strip()
        s_class = str(sl.get("task_class") or "single_module_rust").strip()
        s_spec = str(sl.get("spec_text") or "").strip()
        s_deps = sl.get("depends_on") or []
        if not s_item or not s_title or not s_spec or not isinstance(s_deps, list):
            raise ValueError(f"invalid split_slice entry: {sl!r}")
        split_slices.append({
            "item": s_item[:80],
            "title": s_title[:240],
            "task_class": s_class[:40],
            "spec_text": s_spec,
            "depends_on": [str(d).strip() for d in s_deps if str(d).strip()],
        })

    return {
        "timeline": [x.strip()[:500] for x in timeline],
        "local_rationality": local_rat[:2000],
        "whys": [x.strip()[:500] for x in whys],
        "root_cause_class": root_cause_class,
        "pattern_key": pattern_key,
        "disposition": disposition,
        "disposition_note": disposition_note[:2000],
        "actions": actions,
        "guidance_synthesis": guidance,
        "split_slices": split_slices,
    }


_DISPOSITION_ONLY_RE = re.compile(r"\b(disposition[- ]only|zero[- ]diff|empty[- ]diff)\b", re.IGNORECASE)


def execute_split_item(
    store: FactoryStore,
    parent_item_id: str,
    slices: list[dict[str, Any]],
    *,
    retro_id: str,
) -> list[str]:
    """Mechanically validate and enqueue bounded child slices under `parent_item_id`."""
    from .spec import validate_acceptance_spec

    parent = store.get_item(parent_item_id)
    if parent is None:
        raise ValueError(f"Unknown parent item {parent_item_id!r}")
    if parent.requires_spec and not parent.spec_approved_by:
        raise ValueError("Refusing autonomous split: parent item has no approved spec")
    if not (2 <= len(slices) <= 5):
        raise ValueError(f"Autonomous split requires 2-5 slices (got {len(slices)})")

    parent_langs = {lang.strip().lower() for lang in (parent.allowed_languages or ()) if lang.strip()}
    validated: list[tuple[dict[str, Any], Any]] = []
    seen_ids: set[str] = {parent_item_id}
    for sl in slices:
        sid = sl["item"]
        if sid in seen_ids:
            raise ValueError(f"Duplicate or self-referential slice id: {sid!r}")
        seen_ids.add(sid)
        if _DISPOSITION_ONLY_RE.search(sl["spec_text"]):
            raise ValueError(f"Slice {sid!r} appears to be disposition-only/empty-diff")
        spec = validate_acceptance_spec(sl["spec_text"], approved_by=f"retro-split:{retro_id}")
        if spec.item != sid:
            raise ValueError(f"Slice spec item {spec.item!r} does not match slice id {sid!r}")
        slice_langs = {lang.strip().lower() for lang in (spec.allowed_languages or ()) if lang.strip()}
        if parent_langs and not slice_langs.issubset(parent_langs):
            raise ValueError(
                f"Slice {sid!r} languages {sorted(slice_langs)} exceed parent approved languages {sorted(parent_langs)}"
            )
        validated.append((sl, spec))

    parent_deps = list(parent.depends_on)
    created_ids: list[str] = []
    for sl, spec in validated:
        sid = sl["item"]
        store.upsert_item(
            sid,
            sl["title"],
            tier=parent.tier,
            task_class=sl["task_class"],
            requires_spec=True,
            on_milestone=parent.on_milestone,
            estimated_hours=max(1.0, round(float(parent.estimated_hours or 2.0) / len(validated), 1)),
            group_id=parent.group_id,
            group_title=parent.group_title,
        )
        store.attach_spec(spec)
        slice_deps = list(dict.fromkeys([*parent_deps, *sl["depends_on"]]))
        store.set_item_edges(sid, depends_on=slice_deps)
        if parent.requires_landed_dependencies:
            with store._conn:
                store._conn.execute(
                    "UPDATE work_items SET requires_landed_dependencies=1 WHERE item=?",
                    (sid,),
                )
        store.update_item_state(
            sid,
            status="queued",
            diagnosis_note=f"[Retrospective split {retro_id}] Bounded slice of {parent_item_id}.",
        )
        created_ids.append(sid)

    new_parent_deps = list(dict.fromkeys([*parent_deps, *created_ids]))
    store.set_item_edges(parent_item_id, depends_on=new_parent_deps)
    store.update_item_state(
        parent_item_id,
        status="queued",
        consecutive_failures=0,
        diagnosis_note=f"[Retrospective split {retro_id}] Split into bounded slices: {', '.join(created_ids)}.",
    )
    store.add_inbox_event(
        category="audit",
        item=parent_item_id,
        summary=f"Retrospective split {parent_item_id} into {len(created_ids)} bounded slices: {', '.join(created_ids)}",
        detail=f"Retrospective {retro_id} automatically decomposed oversized item without paging owner.",
        push_notify=False,
    )
    return created_ids


def upsert_synthesized_guidance(
    store: FactoryStore,
    entries: list[dict[str, str]],
    *,
    retro_id: str,
    now: float | None = None,
    max_active_per_role: int = 15,
) -> list[str]:
    """Deduplicate and persist synthesized guidance patterns into `factory_guidance`."""
    ts = time.time() if now is None else float(now)
    saved_keys: list[str] = []
    with store._conn:
        for entry in entries:
            key = entry["pattern_key"]
            role = entry["target_role"]
            rule = entry["rule_text"]
            existing = store._conn.execute(
                "SELECT evidence_retro_ids_json, hit_count FROM factory_guidance WHERE pattern_key=?",
                (key,),
            ).fetchone()
            if existing is not None:
                ids = json.loads(existing["evidence_retro_ids_json"] or "[]")
                if retro_id not in ids:
                    ids.append(retro_id)
                store._conn.execute(
                    "UPDATE factory_guidance SET target_role=?, rule_text=?, evidence_retro_ids_json=?, "
                    "hit_count=?, active=1, updated_at=? WHERE pattern_key=?",
                    (role, rule, json.dumps(ids[-20:]), int(existing["hit_count"]) + 1, ts, key),
                )
            else:
                store._conn.execute(
                    "INSERT INTO factory_guidance(pattern_key,target_role,rule_text,evidence_retro_ids_json,hit_count,active,created_at,updated_at) "
                    "VALUES(?,?,?,?,1,1,?,?)",
                    (key, role, rule, json.dumps([retro_id]), ts, ts),
                )
            saved_keys.append(key)
            # Enforce bounded active guidance cap per role (retire oldest low-hit rules past cap)
            active_rows = store._conn.execute(
                "SELECT pattern_key FROM factory_guidance WHERE active=1 AND target_role=? "
                "ORDER BY hit_count DESC, updated_at DESC",
                (role,),
            ).fetchall()
            if len(active_rows) > max_active_per_role:
                for stale in active_rows[max_active_per_role:]:
                    store._conn.execute(
                        "UPDATE factory_guidance SET active=0 WHERE pattern_key=?",
                        (stale["pattern_key"],),
                    )
    return saved_keys


def _default_invoke_facilitator(
    config: FactoryConfig,
    store: FactoryStore,
    prompt: str,
    run: dict[str, Any],
    *,
    quotas: dict[str, Any] | None = None,
) -> tuple[str, str, str]:
    from .dispatcher import Dispatcher
    from .quota import collect_live_quotas
    from .reviewer import select_cross_vendor_reviewer, _invoke_one_cli_reviewer
    from .usage import unwrap_cli_output_and_usage

    dispatcher = Dispatcher(config, store)
    live_quotas = quotas if quotas is not None else collect_live_quotas(config, store)
    selected = select_cross_vendor_reviewer(
        config,
        None,
        router=dispatcher.router,
        quotas=live_quotas,
        review_stage="diagnosis",
    )
    if selected is None:
        raise RuntimeError("No facilitator pool available for retrospective")
    run_dir = config.effective_runs_dir / str(run["run_id"])
    run_dir.mkdir(parents=True, exist_ok=True)
    prompt_path = run_dir / "retrospective-facilitator-prompt.md"
    prompt_path.write_text(prompt, encoding="utf-8")
    wt = config.worktrees_root / str(run["worktree_slug"])
    work_dir = wt if wt.is_dir() else config.repo_root
    before = time.time()
    pool, model, effort, raw = _invoke_one_cli_reviewer(
        selected=selected,
        run_dir=run_dir,
        prompt_path=prompt_path,
        worktree_path=work_dir,
        git_common=str(config.repo_root / ".git"),
        run_id=str(run["run_id"]),
        item_id=str(run["item"]),
        suffix="_retrospective_facilitator",
        config=config,
        store=store,
        router=dispatcher.router,
        quotas=live_quotas,
        worker_pool=None,
        require_success=True,
    )
    result, usage = unwrap_cli_output_and_usage(raw, pool=pool, model=model, cards=config.model_cards)
    store.record_role_arm_outcome(
        run_id=str(run["run_id"]),
        item=str(run["item"]),
        melody_class="diagnosis",
        pool=pool,
        model=model,
        effort=effort,
        succeeded=True,
        duration_sec=time.time() - before,
        input_tokens=usage.uncached_input_tokens,
        cached_tokens=usage.cached_tokens,
        output_tokens=usage.output_tokens,
        est_cost_usd=usage.est_cost_usd,
        detail="retrospective_facilitator",
    )
    return result, pool, model


def run_retrospective_for_run(
    config: FactoryConfig,
    store: FactoryStore,
    run: dict[str, Any],
    *,
    quotas: dict[str, Any] | None = None,
    invoke: Any = None,
    self_repair_fn: Any = None,
    enable_self_repair: bool = False,
    now: float | None = None,
) -> dict[str, Any]:
    """Run the Facilitator on a failed run, record the retrospective, synthesize guidance, and apply disposition."""
    ts = time.time() if now is None else float(now)
    item_id = str(run["item"])
    run_id = str(run["run_id"])
    row = store.get_item(item_id)
    if row is None:
        raise ValueError(f"Unknown item for retrospective: {item_id}")

    reviews = store._conn.execute(
        "SELECT reviewer_pool, reviewer_model, verdict, rejection_reason, notes FROM reviews WHERE run_id=? ORDER BY id",
        (run_id,),
    ).fetchall()
    reviews_text = "\n".join(
        f"- [{r['reviewer_pool']}:{r['reviewer_model']}] {r['verdict']} ({r['rejection_reason']}): {(r['notes'] or '')[:800]}"
        for r in reviews
    ) or "(no review rows)"

    prior_retros = list_retrospectives(store, limit=12)
    prior_text = "\n".join(
        f"- {r['retro_id']} ({r['item']} r{r['round_number']}): class={r['root_cause_class']} key={r['pattern_key']} -> {r['disposition']}: {r['disposition_note'][:180]}"
        for r in prior_retros
    ) or "(none yet)"

    active_g = list_active_guidance(store, limit=25)
    guidance_text = "\n".join(
        f"- [{g['target_role']}:{g['pattern_key']}] (hits={g['hit_count']}) {g['rule_text']}"
        for g in active_g
    ) or "(none yet)"

    dp = store._conn.execute(
        "SELECT state, error, review_notes FROM development_plans WHERE run_id=?",
        (run_id,),
    ).fetchone()
    evidence_bits = []
    if row.diagnosis_note:
        evidence_bits.append(f"Item diagnosis_note: {row.diagnosis_note[:600]}")
    if dp:
        evidence_bits.append(f"Development plan: state={dp['state']} err={(dp['error'] or '')[:300]}")
    evidence_text = "\n".join(evidence_bits) or "(see reviews and run metadata)"

    prompt = render_prompt(
        "retrospective_facilitator",
        item_id=item_id,
        item_title=row.title,
        run_id=run_id,
        round_number=run.get("round_number") or 0,
        pool=run.get("pool") or "",
        model=run.get("model") or "",
        effort=run.get("effort") or "",
        failure_class=run.get("failure_class") or "",
        exit_code=run.get("exit_code"),
        repo_root=str(config.repo_root),
        factory_repo_root=str(config.repo_root.parent / "factory"),
        spec_text=(row.spec_text or "")[:3000],
        reviews_text=reviews_text,
        evidence_text=evidence_text,
        prior_retros_text=prior_text,
        active_guidance_text=guidance_text,
    )

    caller = invoke if invoke is not None else _default_invoke_facilitator
    raw_reply, fac_pool, fac_model = caller(config, store, prompt, run, quotas=quotas)

    # First parse to determine pattern_key for exact recurrence count
    prelim = extract_json_obj(raw_reply)
    pkey = _normalize_pattern_key(prelim.get("pattern_key"))
    prior_same = store._conn.execute(
        "SELECT retro_id FROM retrospectives WHERE pattern_key=? AND status='concluded' ORDER BY created_at DESC",
        (pkey,),
    ).fetchall()
    prior_same_ids = [str(r["retro_id"]) for r in prior_same]
    parsed = validate_retrospective_payload(raw_reply, prior_same_pattern_count=len(prior_same_ids))

    retro_id = f"retro-{run_id}"
    with store._conn:
        store._conn.execute(
            "INSERT OR REPLACE INTO retrospectives("
            "retro_id,run_id,item,round_number,failure_class,root_cause_class,pattern_key,"
            "timeline_json,local_rationality,whys_json,recurrence_count,prior_retro_ids_json,"
            "disposition,disposition_note,actions_json,synthesized_guidance_json,"
            "facilitator_pool,facilitator_model,status,created_at"
            ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'concluded',?)",
            (
                retro_id,
                run_id,
                item_id,
                int(run.get("round_number") or 0),
                str(run.get("failure_class") or ""),
                parsed["root_cause_class"],
                parsed["pattern_key"],
                json.dumps(parsed["timeline"]),
                parsed["local_rationality"],
                json.dumps(parsed["whys"]),
                len(prior_same_ids),
                json.dumps(prior_same_ids[:20]),
                parsed["disposition"],
                parsed["disposition_note"],
                json.dumps(parsed["actions"]),
                json.dumps(parsed["guidance_synthesis"]),
                fac_pool,
                fac_model,
                ts,
            ),
        )

    if parsed["guidance_synthesis"]:
        upsert_synthesized_guidance(store, parsed["guidance_synthesis"], retro_id=retro_id, now=ts)

    # Apply mechanical disposition
    disp = parsed["disposition"]
    note = f"[Retrospective {retro_id} · {parsed['root_cause_class']}/{parsed['pattern_key']} -> {disp}] {parsed['disposition_note']}"
    if disp == "item_fix":
        merged_note = f"{row.diagnosis_note}\n{note}".strip() if row.diagnosis_note else note
        store.update_item_state(item_id, status=row.status, diagnosis_note=merged_note[:4000])
    elif disp == "split_item" and parsed.get("split_slices"):
        try:
            created = execute_split_item(store, item_id, parsed["split_slices"], retro_id=retro_id)
            rec = store._conn.execute("SELECT * FROM retrospectives WHERE retro_id=?", (retro_id,)).fetchone()
            out = dict(rec)
            out["created_slices"] = created
            return out
        except Exception as exc:
            store.update_item_state(item_id, status="paused_diagnosis", diagnosis_note=f"{note} (auto-split refused: {exc})"[:4000])
            store.add_inbox_event(
                category="needs_you",
                item=item_id,
                summary=f"Retrospective auto-split refused ({parsed['pattern_key']}): {exc}",
                detail=note,
                push_notify=True,
            )
    elif disp == "factory_or_harness_fix" and (enable_self_repair or self_repair_fn is not None):
        from .self_repair import execute_factory_self_repair
        sr_caller = self_repair_fn if self_repair_fn is not None else execute_factory_self_repair
        retro_row = dict(store._conn.execute("SELECT * FROM retrospectives WHERE retro_id=?", (retro_id,)).fetchone())
        sr = sr_caller(config, store, retro_row, quotas=quotas, now=ts)
        if sr.get("status") == "landed":
            store.update_item_state(
                item_id,
                status="queued",
                consecutive_failures=0,
                diagnosis_note=f"[Self-repaired Factory {str(sr.get('commit_sha') or '')[:10]} via {retro_id}] {parsed['disposition_note']}"[:4000],
            )
            store.add_inbox_event(
                category="audit",
                item=item_id,
                summary=f"Factory self-repaired ({str(sr.get('commit_sha') or '')[:10]}) for {parsed['pattern_key']}; resumed {item_id}",
                detail=f"Reviewed by {sr.get('reviewer_pool')}:{sr.get('reviewer_model')}; test.py passed.",
                push_notify=False,
            )
            out = dict(retro_row)
            out["self_repair"] = sr
            return out
        store.update_item_state(
            item_id,
            status="paused_diagnosis",
            diagnosis_note=f"{note} (self-repair {sr.get('status')}: {sr.get('error')})"[:4000],
        )
        store.add_inbox_event(
            category="needs_you",
            item=item_id,
            summary=f"Factory self-repair did not land ({sr.get('status')}): {parsed['pattern_key']}",
            detail=f"{sr.get('error')}\n\n{note}",
            push_notify=True,
        )
    else:
        store.update_item_state(item_id, status="paused_diagnosis", diagnosis_note=note[:4000])
        store.add_inbox_event(
            category="needs_you",
            item=item_id,
            summary=f"Retrospective stopped retries ({disp}): {parsed['pattern_key']}",
            detail="\n".join([
                f"Root cause ({parsed['root_cause_class']}): {parsed['disposition_note']}",
                "5 Whys:",
                *[f"{i}. {w}" for i, w in enumerate(parsed["whys"], 1)],
            ]),
            push_notify=True,
        )

    rec = store._conn.execute("SELECT * FROM retrospectives WHERE retro_id=?", (retro_id,)).fetchone()
    return dict(rec)


def render_item_retrospectives_card(retros: list[dict[str, Any]]) -> str:
    """Render recorded retrospectives for an item on `/item/<id>`."""
    if not retros:
        return ""
    blocks: list[str] = []
    for r in retros[:5]:
        whys = json.loads(r.get("whys_json") or "[]")
        actions = json.loads(r.get("actions_json") or "[]")
        synth = json.loads(r.get("synthesized_guidance_json") or "[]")
        why_html = "".join(f"<li>{html.escape(str(w))}</li>" for w in whys)
        act_html = "".join(
            f"<li><strong>{html.escape(a.get('category',''))}</strong> ({html.escape(a.get('owner',''))}): {html.escape(a.get('description',''))}</li>"
            for a in actions
        )
        synth_html = (
            "<p><strong>Synthesized guidance:</strong> "
            + "; ".join(f"<code>{html.escape(g['pattern_key'])}</code> ({html.escape(g['target_role'])}): {html.escape(g['rule_text'])}" for g in synth)
            + "</p>"
            if synth
            else ""
        )
        blocks.append(
            f'<details class="fold"><summary><strong>Round {int(r["round_number"])} &middot; {html.escape(r["pattern_key"])}</strong> '
            f'&rarr; <span class="badge badge-warn">{html.escape(r["disposition"])}</span></summary>'
            f'<p><strong>Local rationality:</strong> {html.escape(r["local_rationality"])}</p>'
            f'<p><strong>5 Whys:</strong></p><ol>{why_html}</ol>'
            f'<p><strong>Actions:</strong></p><ul>{act_html}</ul>'
            f'{synth_html}</details>'
        )
    return f'<div class="card"><h2>Retrospectives ({len(retros)})</h2>' + "".join(blocks) + "</div>"
