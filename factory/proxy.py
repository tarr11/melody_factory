"""Doug's Proxy (`product_proxy`) for the Melody Software Factory.

Represents Doug's product principles (`decide-by-default-review-at-milestones.md`,
`declare-once`, `melody-is-the-vehicle`, `workflows-are-the-app`) when Review Chair or
Factory Steward encounters an open product/UX/design/spelling fork:
  - Decides reversible choices immediately so lanes NEVER freeze waiting on web buttons,
    logging every guess transparently in `proxy_decisions` as `"Proxy guess (unreviewed by Doug)"`
    with a plain-English rationale and how to undo it at milestone review.
  - Parks (`parked_for_doug`) ONLY on Doug's 5 reserved red-lines:
      1. Changing what Melody is / core product scope
      2. Loosening a landing/push/security gate (`push-gate.sh`, `pre-push`)
      3. Raising the 15-minute test time limit
      4. Spending money / paid external services
      5. Irreversible public/external actions
"""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import subprocess
import time
from typing import Any, Callable

from .bandit import BanditRouter, PoolQuotaSnapshot
from .config import FactoryConfig
from .reviewer import _invoke_one_cli_reviewer
from .state import FactoryStore, WorkItemRow
from .usage import UsageMetrics, unwrap_cli_output_and_usage

RESERVED_RED_LINES: tuple[str, ...] = (
    "product_scope_change",
    "loosen_gate_or_security",
    "raise_test_time_limit",
    "spend_money",
    "public_irreversible",
)

_KEY_MEMORY_FILES: tuple[str, ...] = (
    "MEMORY.md",
    "decide-by-default-review-at-milestones.md",
    "vp-engineering-role.md",
    "declare-once-principle.md",
    "melody-is-the-vehicle.md",
    "workflows-are-the-app-idea.md",
    "score-optimized-for-agents.md",
    "gate-changes-ask-first.md",
    "apply-the-thesis.md",
)


@dataclass(frozen=True)
class ProxyDecision:
    action: str  # "decide_and_continue" | "park_for_doug"
    decision_made: str
    why: str
    undo_how: str
    reserved_reason: str | None = None
    proxy_pool: str = "injected-proxy"
    proxy_model: str = "proxy"
    proxy_effort: str = "high"


def load_doug_product_context(config: FactoryConfig, store: FactoryStore) -> str:
    """Load Doug's shared memory notes, product positioning, and past Proxy overrides."""
    chunks: list[str] = []
    if config.shared_memory_dir and config.shared_memory_dir.is_dir():
        for fname in _KEY_MEMORY_FILES:
            fpath = config.shared_memory_dir / fname
            if fpath.is_file():
                try:
                    txt = fpath.read_text(encoding="utf-8", errors="replace").strip()
                    chunks.append(f"### Memory: {fname}\n{txt[:3500]}")
                except OSError:
                    continue
    pos_path = config.repo_root / "docs" / "product-positioning.md"
    if pos_path.is_file():
        try:
            chunks.append(
                f"### docs/product-positioning.md\n{pos_path.read_text(encoding='utf-8', errors='replace')[:3000]}"
            )
        except OSError:
            pass
    overrides = [
        d for d in store.list_proxy_decisions(limit=25) if d.get("status") == "overridden_by_doug"
    ]
    if overrides:
        ov_lines = ["### Past Corrections from Doug (DO NOT REPEAT THESE MISTAKES)"]
        for ov in overrides[:10]:
            ov_lines.append(
                f"- Item `{ov['item']}`: Proxy guessed `{ov['decision_made']}` -> Doug corrected: `{ov.get('doug_override') or ''}`"
            )
        chunks.append("\n".join(ov_lines))
    return "\n\n".join(chunks)


def select_proxy_arm(
    config: FactoryConfig,
    *,
    router: BanditRouter | None = None,
    quotas: dict[str, PoolQuotaSnapshot] | None = None,
    round_number: int = 2,
) -> tuple[str, str, str, str, tuple[str, ...]] | None:
    """Route Doug's Proxy via BanditRouter (`product_proxy` class, Tier-3 ceiling)."""
    if not config.reviewer_commands:
        return None
    avail_pools = set(config.reviewer_commands.keys())
    if router is not None:
        for cls_name in ("product_proxy", "review_chair", "design_review"):
            try:
                choice = router.select_arm(
                    cls_name,
                    quotas or {},
                    round_number=max(1, int(round_number)),
                    allowed_pools=avail_pools,
                )
                p = choice.arm.pool
                cli_m = config.resolve_cli_model(choice.arm.model, choice.arm.effort)
                return p, choice.arm.model, cli_m, choice.arm.effort, config.reviewer_commands[p]
            except RuntimeError:
                continue
    p0 = next(iter(avail_pools))
    m0, e0 = config.reviewer_models.get(p0, ("default-proxy", "high"))
    return p0, m0, config.resolve_cli_model(m0, e0), e0, config.reviewer_commands[p0]


def build_proxy_prompt(
    *,
    item: WorkItemRow,
    source_role: str,
    question: str,
    recommendation: str,
    product_context: str,
) -> str:
    spec_block = (item.spec_text or f"item: {item.item}\ntitle: {item.title}").strip()
    return (
        "You are **Doug's Proxy (`product_proxy`)** inside the Melody Software Factory.\n"
        "Doug interacts with the Factory through `agy` at milestones and wants FEWER in-flight interrupts:\n"
        "- DEFAULT (`decide_and_continue`): For design details, technical tradeoffs, small Score spellings, stdlib helpers,\n"
        "  UX defaults, or ambiguous spec edges, DECIDE NOW using Doug's principles (`declare-once`, `melody-is-the-vehicle`,\n"
        "  `workflows-are-the-app`, subtractive simplicity, zero fake/stubbed compilation). State your choice in plain English,\n"
        "  why it matches Doug's principles, and what it would take to undo at milestone review. Never claim Doug approved it.\n"
        "- RESERVED (`park_for_doug`): Park ONLY if this question crosses one of Doug's 5 hard red-lines:\n"
        "    1. `product_scope_change` (changing what Melody is or adding/cutting user-facing release scope)\n"
        "    2. `loosen_gate_or_security` (weakening `push-gate.sh`, `pre-push`, or security boundaries)\n"
        "    3. `raise_test_time_limit` (raising the 15-minute test limit)\n"
        "    4. `spend_money` (paid services or billing)\n"
        "    5. `public_irreversible` (publishing externally or irreversible action outside git)\n\n"
        "Respond with ONLY a single JSON object matching this exact schema:\n"
        '{"action": "decide_and_continue" | "park_for_doug", '
        '"decision_made": "<1-2 plain-English sentences stating the decision or the crisp question for Doug>", '
        '"why": "<1 sentence grounding in Doug\'s principles>", '
        '"undo_how": "<1 short phrase on how to change/undo this at milestone review>", '
        '"reserved_reason": null | "product_scope_change" | "loosen_gate_or_security" | "raise_test_time_limit" | "spend_money" | "public_irreversible"}\n\n'
        f"Item: {item.item} — {item.title}\n"
        f"Escalated by: {source_role}\n"
        f"Question: {question}\n"
        f"Upstream recommendation: {recommendation}\n\n"
        "--- BEGIN SEALED SPEC ---\n"
        f"{spec_block}\n"
        "--- END SEALED SPEC ---\n\n"
        "--- BEGIN DOUG PRODUCT & MEMORY CONTEXT ---\n"
        f"{product_context[:28_000]}\n"
        "--- END DOUG PRODUCT & MEMORY CONTEXT ---\n"
    )


def parse_proxy_json(
    raw_text: str,
    *,
    fallback_recommendation: str = "",
    proxy_pool: str = "injected-proxy",
    proxy_model: str = "proxy",
    proxy_effort: str = "high",
) -> ProxyDecision:
    text = raw_text.strip()
    decoder = json.JSONDecoder(strict=False)
    parsed: dict[str, Any] | None = None
    for idx in range(len(text) - 1, -1, -1):
        if text[idx] == "{":
            try:
                obj, _ = decoder.raw_decode(text, idx)
                if isinstance(obj, dict) and "action" in obj:
                    parsed = obj
                    break
            except json.JSONDecodeError:
                continue
    if parsed is None:
        raise ValueError(f"Doug's Proxy output did not contain valid JSON: {text[:240]!r}")

    action = str(parsed.get("action") or "").strip()
    if action not in {"decide_and_continue", "park_for_doug"}:
        raise ValueError(f"invalid Doug's Proxy action {action!r}")

    decision_made = str(parsed.get("decision_made") or fallback_recommendation or "Follow Sealed Spec.").strip()
    why = str(parsed.get("why") or "Matches decide-by-default and subtractive simplicity.").strip()
    undo_how = str(parsed.get("undo_how") or "Revert or adjust in a follow-up item at milestone review.").strip()
    res_reason = str(parsed["reserved_reason"]).strip() if parsed.get("reserved_reason") else None
    if action == "park_for_doug" and res_reason not in RESERVED_RED_LINES:
        res_reason = "product_scope_change"

    return ProxyDecision(
        action=action,
        decision_made=decision_made,
        why=why,
        undo_how=undo_how,
        reserved_reason=res_reason,
        proxy_pool=proxy_pool,
        proxy_model=proxy_model,
        proxy_effort=proxy_effort,
    )


def adjudicate_escalation_via_proxy(
    *,
    config: FactoryConfig,
    store: FactoryStore,
    router: BanditRouter | None,
    quotas: dict[str, PoolQuotaSnapshot] | None,
    item: WorkItemRow,
    run_id: str | None,
    source_role: str,
    question: str,
    recommendation: str,
    proxy_fn: Callable[[str, WorkItemRow], str] | None = None,
    now: float | None = None,
) -> ProxyDecision:
    """Resolve an `escalate` event via Doug's Proxy, recording `proxy_decisions` + bandit telemetry."""
    t0 = time.time()
    prod_ctx = load_doug_product_context(config, store)
    prompt = build_proxy_prompt(
        item=item,
        source_role=source_role,
        question=question,
        recommendation=recommendation,
        product_context=prod_ctx,
    )
    usage = UsageMetrics()
    codex_sdir = config.pools["codex"].session_dir if "codex" in config.pools else None

    if proxy_fn is not None:
        raw_out = proxy_fn(prompt, item)
        unwrapped, usage = unwrap_cli_output_and_usage(
            raw_out,
            pool="injected-proxy",
            model="proxy",
            cards=config.model_cards,
        )
        decision = parse_proxy_json(unwrapped, fallback_recommendation=recommendation)
    elif config.reviewer_commands:
        sel = select_proxy_arm(config, router=router, quotas=quotas, round_number=max(2, item.round_count))
        assert sel is not None
        p_dir = config.effective_runs_dir / (run_id or f"proxy-{item.item}-{int(t0)}")
        p_dir.mkdir(parents=True, exist_ok=True)
        p_path = p_dir / "proxy_prompt.md"
        p_path.write_text(prompt, encoding="utf-8")
        slug = item.item.lower().replace(".", "-")
        wt_path = config.worktrees_root / slug
        exec_cwd = wt_path if wt_path.is_dir() else config.repo_root
        git_common = str(config.repo_root / ".git")
        p_pool, p_model, p_eff, raw_out = _invoke_one_cli_reviewer(
            selected=sel,
            run_dir=p_dir,
            prompt_path=p_path,
            worktree_path=exec_cwd,
            git_common=git_common,
            run_id=run_id or f"proxy-{item.item}",
            item_id=item.item,
            suffix="_proxy",
        )
        unwrapped, usage = unwrap_cli_output_and_usage(
            raw_out,
            pool=p_pool,
            model=p_model,
            cards=config.model_cards,
            codex_session_dir=codex_sdir,
            started_at=t0,
        )
        decision = parse_proxy_json(
            unwrapped,
            fallback_recommendation=recommendation,
            proxy_pool=p_pool,
            proxy_model=p_model,
            proxy_effort=p_eff,
        )
    else:
        # Offline/unit-test default when no CLI or proxy_fn is injected: decide-by-default using upstream recommendation!
        decision = ProxyDecision(
            action="decide_and_continue",
            decision_made=recommendation or f"Proceed with simplest option on {item.item}.",
            why="Default decide-by-default policy when no external CLI is configured.",
            undo_how="Adjust in a follow-up item at milestone review.",
        )

    dur = max(0.01, time.time() - t0)
    status_str = "proxy_decided" if decision.action == "decide_and_continue" else "parked_for_doug"
    store.record_proxy_decision(
        item=item.item,
        run_id=run_id,
        source_role=source_role,
        question=question,
        decision_made=decision.decision_made,
        why=decision.why,
        undo_how=decision.undo_how,
        reserved_reason=decision.reserved_reason,
        status=status_str,
        proxy_pool=decision.proxy_pool,
        proxy_model=decision.proxy_model,
        proxy_effort=decision.proxy_effort,
        duration_sec=dur,
        input_tokens=usage.uncached_input_tokens,
        cached_tokens=usage.cached_tokens,
        output_tokens=usage.output_tokens,
        est_cost_usd=usage.est_cost_usd,
        now=now,
    )
    if decision.proxy_pool not in {"injected-proxy", "mechanical"}:
        store.record_role_arm_outcome(
            run_id=run_id or f"proxy-{item.item}",
            item=item.item,
            melody_class="product_proxy",
            pool=decision.proxy_pool,
            model=decision.proxy_model,
            effort=decision.proxy_effort,
            succeeded=True,
            duration_sec=dur,
            input_tokens=usage.uncached_input_tokens,
            cached_tokens=usage.cached_tokens,
            output_tokens=usage.output_tokens,
            est_cost_usd=usage.est_cost_usd,
            detail=f"proxy:{status_str}",
            now=now,
        )
        if router is not None:
            router.record_outcome(
                f"product_proxy:{decision.proxy_model}:{decision.proxy_effort}:{decision.proxy_pool}",
                clean_land=True,
                wall_minutes=max(0.1, dur / 60.0),
                cost_usd=usage.est_cost_usd if usage.est_cost_usd > 0 else None,
            )
    return decision


def build_milestone_review_digest(store: FactoryStore) -> dict[str, Any]:
    """Compile plain-English Milestone Review List for `agy` to share with Doug."""
    decisions = store.list_proxy_decisions(limit=100)
    parked_for_doug = [d for d in decisions if d.get("status") == "parked_for_doug"]
    unreviewed_guesses = [d for d in decisions if d.get("status") == "proxy_decided"]
    landed_items = [
        {
            "item": it.item,
            "title": it.title,
            "summary": it.human_summary or it.title,
            "head_sha": it.head_sha,
        }
        for it in store.list_items(status="landed")
    ]
    return {
        "parked_for_doug": parked_for_doug,
        "unreviewed_proxy_guesses": unreviewed_guesses,
        "landed_items": landed_items,
    }
