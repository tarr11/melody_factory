"""Execute gap diagnosis -> exact draft -> delegated authorization -> cold review."""
from __future__ import annotations

from dataclasses import asdict
import json
import time
import subprocess

from . import gap_recovery_state as state
from .prompts import render_prompt
from .proxy import RESERVED_RED_LINES, build_proxy_prompt, load_doug_product_context, parse_proxy_json, select_proxy_arm
from .reviewer import _invoke_one_cli_reviewer, _vendor_family_pools, select_cross_vendor_reviewer
from .spec import validate_acceptance_spec
from .usage import unwrap_cli_output_and_usage


def _object(text, key):
    decoder = json.JSONDecoder()
    for offset, char in enumerate(text):
        if char == "{":
            try:
                value, _ = decoder.raw_decode(text, offset)
                if isinstance(value, dict) and key in value:
                    return value
            except ValueError:
                pass
    raise ValueError(f"missing structured recovery result: {key}")


def _required(data, *names):
    for name in names:
        if not isinstance(data.get(name), str) or not data[name].strip():
            raise ValueError(f"recovery result requires explicit {name}")


def _has_cross_vendor_quota(cfg, draft_pool, quotas) -> bool:
    """Return True when another vendor-family reviewer pool has usable quota (or quotas are unknown)."""
    if not draft_pool or not quotas:
        return True
    blocked = _vendor_family_pools(draft_pool)
    for pool_id in cfg.reviewer_commands:
        if pool_id in blocked:
            continue
        q = quotas.get(pool_id)
        if q is None:
            return True
        if q.remaining_pct > 0.0 and (q.weekly_remaining_pct is None or q.weekly_remaining_pct > 0.0):
            return True
    return False


def invoke_role(dispatcher, row, stage, prompt, quotas, role_fn=None):
    """Use existing model routing and execution, with no offline approval fallback."""
    if role_fn:
        return role_fn(stage, prompt, row)
    cfg, store, router = dispatcher.config, dispatcher.store, dispatcher.router
    if not cfg.reviewer_commands:
        raise RuntimeError("recovery requires a configured role runner")
    role = {"draft": "architectural_design", "proxy": "product_proxy", "review": "design_review"}[stage]
    require_cross_vendor = stage == "review" and _has_cross_vendor_quota(cfg, row["draft_pool"], quotas)
    if stage == "proxy":
        selected = select_proxy_arm(cfg, router=router, quotas=quotas)
    else:
        selected = select_cross_vendor_reviewer(cfg, row["draft_pool"] if stage == "review" else None,
            router=router, quotas=quotas, review_stage=role, round_number=row["revision"] + 1)
    if selected is None or (require_cross_vendor and selected[0] == row["draft_pool"]):
        raise RuntimeError("independent repair reviewer is unavailable")
    if quotas and selected[0] in quotas:
        q_sel = quotas[selected[0]]
        strictly_empty = q_sel.remaining_pct <= 0.0 or (
            q_sel.weekly_remaining_pct is not None and q_sel.weekly_remaining_pct <= 0.0
        )
        if strictly_empty or (stage == "draft" and q_sel.exhausted):
            raise RuntimeError("recovery role quota exhausted")
    run_id = f"gap-recovery-{row['gap_id']}-r{row['revision']}-{row['lease_token']}"
    run_dir = cfg.effective_runs_dir / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    path = run_dir / f"{stage}_prompt.md"
    path.write_text(prompt)
    wt = cfg.worktrees_root / row["parent_item"].lower().replace(".", "-")
    cwd = wt if wt.is_dir() else cfg.repo_root
    t0 = time.time()
    pool, model, effort, raw = _invoke_one_cli_reviewer(
        selected=selected, run_dir=run_dir, prompt_path=path, worktree_path=cwd,
        git_common=str(cfg.repo_root / ".git"), run_id=run_id, item_id=row["parent_item"],
        suffix=f"_gap_{stage}", config=cfg, store=store, router=router,
        quotas=quotas, worker_pool=row["draft_pool"] if stage == "review" else None, require_success=True)
    if require_cross_vendor and pool == row["draft_pool"]:
        raise RuntimeError("review failover lost vendor independence")
    text, usage = unwrap_cli_output_and_usage(raw, pool=pool, model=model, cards=cfg.model_cards)
    store.record_role_arm_outcome(run_id=run_id, item=row["parent_item"], melody_class=role,
        pool=pool, model=model, effort=effort, succeeded=True, duration_sec=time.time() - t0,
        input_tokens=usage.uncached_input_tokens, cached_tokens=usage.cached_tokens,
        output_tokens=usage.output_tokens, est_cost_usd=usage.est_cost_usd,
        detail=f"gap_recovery:{stage}:decision_received")
    return text, pool


def _bound_result(text, row, key):
    data = _object(text, key)
    _required(data, key, "spec_sha256", "authority_sha256")
    if data["spec_sha256"] != row["spec_sha"] or data["authority_sha256"] != row["authority_sha"]:
        raise ValueError("decision does not match the exact draft and authority hashes")
    return data


def has_pending_gap_recovery(store, now=None) -> bool:
    """Fast <1ms check whether any Score gap needs a draft/proxy/review step."""
    ts = time.time() if now is None else now
    state.discover(store, ts)
    row = store._conn.execute(
        """
        SELECT 1 FROM gap_recoveries
        WHERE status IN ('draft', 'proxy', 'review', 'materialize')
          AND (lease_until IS NULL OR lease_until <= ?)
          AND (retry_at IS NULL OR retry_at <= ?)
        LIMIT 1
        """,
        (ts, ts),
    ).fetchone()
    return row is not None


def advance_gap_recovery(dispatcher, *, quotas=None, role_fn=None, now=None):
    """One persisted stage per tick; all model calls occur outside write transactions."""
    ts = time.time() if now is None else now
    store, cfg = dispatcher.store, dispatcher.config
    state.discover(store, ts)
    row = state.claim(store, ts)
    if row is None:
        return None
    stage = row["status"]
    try:
        parent = store.get_item(row["parent_item"])
        gap = store.latest_score_gap(parent.item)
        candidates = state.authority_candidates(store, parent.item)
        directions = state.binding_directions(store, row["gap_id"])
        if stage == "draft":
            # Once chosen, the authority item stays pinned while it remains an approved candidate.
            pinned = row.get("authority_item")
            if pinned in candidates:
                candidates = {pinned: candidates[pinned]}
            rejected_spec, rejections = state.rejection_history(store, row["gap_id"])
            fb_parts = [str(row["feedback"] or "").strip()]
            if row.get("last_error"):
                fb_parts.append(f"Previous draft error (must fix): {row['last_error']}")
            combined_feedback = "\n".join(p for p in fb_parts if p)
            prompt = render_prompt("gap_repair_draft", repair_item=row["repair_item"],
                gap=json.dumps(gap), parent_spec=parent.spec_text or "",
                parent_diagnosis=parent.diagnosis_note or "", feedback=combined_feedback,
                directions=directions, rejected_spec=rejected_spec or "(none)",
                rejections="\n".join(rejections) or "(none)",
                authority_specs=json.dumps([
                    {
                        "item": r.item,
                        "sha256": r.spec_sha256,
                        "allowed_languages": list(r.allowed_languages),
                        "spec": r.spec_text,
                    }
                    for r in candidates.values()
                ]),
                worktree=cfg.worktrees_root / parent.item.lower().replace(".", "-"))
            raw, pool = invoke_role(dispatcher, row, stage, prompt, quotas, role_fn)
            draft = _object(raw, "spec")
            _required(draft, "spec", "authority_item", "authority_sha256", "authority_clause", "evidence")
            spec = validate_acceptance_spec(draft["spec"])
            authority = candidates.get(draft["authority_item"])
            if spec.item != row["repair_item"]:
                raise ValueError("draft must name its reserved unique repair item")
            if not authority or authority.spec_sha256 != draft["authority_sha256"]:
                raise ValueError("draft authority is not an approved related spec"
                                 + (f"; authority is pinned to {pinned}" if pinned in candidates else ""))
            if draft["authority_clause"] not in authority.spec_text:
                raise ValueError("draft must cite an exact authorizing clause")
            if not set(spec.allowed_languages) <= set(authority.allowed_languages):
                raise ValueError("repair language scope exceeds approved authority")
            state.finish(store, row, dict(status="proxy", revision=row["revision"] + 1,
                spec_text=spec.raw_text, spec_sha=spec.spec_sha256, authority_item=authority.item,
                authority_sha=authority.spec_sha256, authority_clause=draft["authority_clause"],
                draft_pool=pool, proxy_receipt=None, review_receipt=None, feedback=draft["evidence"]),
                {"draft": draft, "pool": pool, "spec_sha256": spec.spec_sha256}, ts)
        elif stage == "proxy":
            authority = candidates.get(row["authority_item"])
            if not authority or authority.spec_sha256 != row["authority_sha"]:
                state.finish(store, row, dict(status="draft", feedback="Authority changed; redraft."),
                             {"stale_authority": True}, ts)
                return "draft"
            base = build_proxy_prompt(item=authority, source_role="gap_recovery",
                question="Does this exact repair fall within the recorded approved outcome? A technical prerequisite is not automatically new product scope. Do not authorize new product scope, weakened gates, spending, timeout changes or irreversible external actions.",
                recommendation=f"Assess the exact proposed spec, not merely its title.\n{row['spec_text']}\nAuthority clause: {row['authority_clause']}\nEvidence: {row['feedback']}",
                product_context=load_doug_product_context(cfg, store))
            prompt = render_prompt("gap_repair_proxy", proxy_prompt=base, directions=directions,
                                   spec_sha=row["spec_sha"], authority_sha=row["authority_sha"])
            raw, pool = invoke_role(dispatcher, row, stage, prompt, quotas, role_fn)
            data = _bound_result(raw, row, "action")
            _required(data, "decision_made", "why", "undo_how")
            if data["action"] not in {"decide_and_continue", "park_for_doug"}:
                raise ValueError("invalid repair authorization")
            if data["action"] == "park_for_doug" and data.get("reserved_reason") not in RESERVED_RED_LINES:
                raise ValueError("parking requires an explicit reserved decision")
            decision = parse_proxy_json(json.dumps(data), proxy_pool=pool)
            data["proxy_pool"] = pool
            state.finish(store, row, dict(status="review" if decision.action == "decide_and_continue" else "parked_for_doug",
                proxy_receipt=json.dumps(data)), data, ts)
            role_run = f"gap-recovery-{row['gap_id']}-r{row['revision']}-{row['lease_token']}"
            role_meta = store._conn.execute(
                "SELECT model, effort FROM role_arm_outcomes WHERE run_id=? AND melody_class='product_proxy' ORDER BY id DESC LIMIT 1",
                (role_run,)).fetchone()
            decision_id = store.record_proxy_decision(item=parent.item, run_id=f"gap-recovery-{row['gap_id']}-r{row['revision']}",
                source_role="gap_recovery", question=f"Authorize repair spec {row['spec_sha']} under {authority.item}@{authority.spec_sha256}",
                decision_made=decision.decision_made, why=decision.why, undo_how=decision.undo_how,
                reserved_reason=decision.reserved_reason,
                status="proxy_decided" if decision.action == "decide_and_continue" else "parked_for_doug",
                proxy_pool=pool, proxy_model=role_meta["model"] if role_meta else "test-fixture",
                proxy_effort=role_meta["effort"] if role_meta else "test-fixture", duration_sec=0, now=ts)
            if decision.action == "park_for_doug":
                store.add_inbox_event(category="needs_you", item=parent.item,
                    summary=decision.decision_made, detail=f"{decision.why}\nExact repair spec:\n{row['spec_text']}",
                    push_notify=True, now=ts, proxy_decision_id=decision_id)
        elif stage == "review":
            authority = candidates.get(row["authority_item"])
            if not authority or authority.spec_sha256 != row["authority_sha"]:
                state.finish(store, row, dict(status="draft", feedback="Authority changed; redraft."),
                             {"stale_authority": True}, ts)
                return "draft"
            prompt = render_prompt("gap_repair_review", spec=row["spec_text"],
                spec_sha=row["spec_sha"], authority_spec=authority.spec_text,
                authority_sha=row["authority_sha"], authority_clause=row["authority_clause"],
                evidence=row["feedback"], gap=json.dumps(gap), directions=directions,
                worktree=cfg.worktrees_root / parent.item.lower().replace(".", "-"))
            raw, pool = invoke_role(dispatcher, row, stage, prompt, quotas, role_fn)
            data = _bound_result(raw, row, "verdict")
            _required(data, "reason")
            require_cross_vendor = _has_cross_vendor_quota(cfg, row["draft_pool"], quotas)
            if data["verdict"] not in {"approve", "reject"} or (require_cross_vendor and pool == row["draft_pool"]):
                raise ValueError("repair review must be independent and explicit")
            data["reviewer_pool"] = pool
            if pool == row["draft_pool"]:
                data["same_vendor_fallback"] = True
            approved = data["verdict"] == "approve"
            updates = dict(status="materialize" if approved else "draft", review_receipt=json.dumps(data))
            if not approved:
                updates.update(proxy_receipt=None, review_rejections=row["review_rejections"] + 1,
                    feedback=f"Cold spec review rejected: {data['reason']}\nPrior evidence: {row['feedback']}")
                # Lifetime count from the append-only review events (+1 for this rejection).
                lifetime = len(state.rejection_history(store, row["gap_id"])[1]) + 1
                if lifetime >= state.rejection_limit(
                        store, row["gap_id"], cfg.max_rounds_off_milestone):
                    updates["status"] = "paused_diagnosis"
            state.finish(store, row, updates, data, ts)
            if updates["status"] == "paused_diagnosis":
                store.add_inbox_event(category="factory_plumbing", item=parent.item,
                    summary="Repair spec review reached its revision bound; whole-path diagnosis required",
                    detail=f"gap_id={row['gap_id']}; {data['reason']}. Resume with retry-gap-recovery after diagnosis.",
                    push_notify=False, now=ts)
        elif stage == "materialize":
            state.materialize(store, row, ts)
        return stage
    except (ValueError, RuntimeError, OSError, subprocess.TimeoutExpired) as error:
        state.retry(store, row, error, ts)
        return "retry"
