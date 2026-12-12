"""Review Chair (Scope & Altitude Arbiter) for the Melody Software Factory.

Sits between aggressive cold red-team reviewers and the worker retry loop:
  - Zero cost on clean passes (invoked ONLY when >= 1 cold reviewer flags findings).
  - Classifies every reviewer finding against the Sealed Spec, MEMORY.md principles,
    stage altitude (`design_review` vs `diff_review`), and prior settled rulings into:
      1. `uphold`        — genuine contract/thesis/asymptotic/correctness defect in scope
      2. `out_of_bounds` — wrong altitude (implementation weeds in design doc), later-stage
                           scope creep, reviewer ping-pong, or Spec Non-goal conflict
      3. `escalate`      — genuine product/value tradeoff requiring Doug (`needs_you`)
  - If all findings are `out_of_bounds`, flips verdict to `approve` immediately.
  - Persists `out_of_bounds` topics in SQLite `chair_rulings` so neither workers nor
    subsequent reviewers can re-litigate ruled-out topics.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import subprocess
from typing import Any

from .bandit import BanditRouter, PoolQuotaSnapshot
from .config import FactoryConfig
from .prompts import render_prompt, review_diff_context
from .spec import DESIGN_MAX_NON_EMPTY_LINES
from .state import VALID_REJECTION_REASONS, FactoryStore, WorkItemRow


@dataclass(frozen=True)
class UpheldFinding:
    finding: str
    directive: str


@dataclass(frozen=True)
class OutOfBoundsRuling:
    topic: str
    finding: str
    why_out_of_bounds: str


@dataclass(frozen=True)
class ChairEscalation:
    question_for_doug: str
    recommendation: str


@dataclass(frozen=True)
class ChairDecision:
    final_verdict: str  # "approve" | "reject" | "escalate"
    rejection_reason: str
    upheld: tuple[UpheldFinding, ...]
    out_of_bounds: tuple[OutOfBoundsRuling, ...]
    escalation: ChairEscalation | None
    summary: str
    chair_pool: str
    chair_model: str
    chair_effort: str = "high"



def current_repair_directives(store: FactoryStore, item: WorkItemRow) -> str:
    """Carry the applicable rejected review's ruling intact into both handoffs."""
    import hashlib

    spec_identity = item.spec_sha256 or hashlib.sha256(item.item.encode("utf-8")).hexdigest()
    review = store.latest_review_for_item(item.item)
    stage = "design_review" if item.pipeline_stage == "design" else "diff_review"
    if not review or review["verdict"] != "reject":
        return ""
    if review["stage"] != stage or review["spec_sha256"] != spec_identity:
        return ""
    rulings = store.list_chair_rulings(run_id=review["run_id"], limit=1)
    if not rulings:
        return ""
    ruling = rulings[0]
    if (ruling["item"] != item.item or ruling["stage"] != stage
            or ruling["spec_sha256"] != spec_identity
            or ruling["final_verdict"] != "reject"
            or ruling["created_at"] > review["created_at"]
            or not ruling["upheld"]):
        return ""
    payload = {
        "ruling_id": ruling["id"], "review_id": review["id"],
        "run_id": review["run_id"], "stage": stage,
        "spec_sha256": spec_identity, "upheld": ruling["upheld"],
    }
    return (
        "## Binding Repair Directives from the Review Chair\n"
        "These findings and directives are copied verbatim from the applicable ruling. "
        "Under the Sealed Spec and recorded Owner rulings, repair these findings. "
        "Diagnosis and fix_scope are implementation advice; they cannot replace, reverse "
        "or suppress these directives. Surface a concrete conflict instead of silently "
        "substituting a different remedy.\n```json\n"
        + json.dumps(payload, ensure_ascii=False, indent=2) + "\n```\n"
    )


def format_atomic_group_context(item: WorkItemRow, siblings: list[WorkItemRow] | tuple[WorkItemRow, ...]) -> str:
    """Format atomic_group sibling context so reviewers/Chair do not deadlock coupled language slices."""
    if not item.atomic_group or not siblings:
        return ""
    lines = [
        f"--- BEGIN ATOMIC BATCH CONTEXT (`atomic_group = {item.atomic_group}`) ---",
        "This item is one language-restricted slice of a coupled multi-item atomic batch.",
        "`land_ready_batch` holds all slices below until EVERY slice passes review, then merges them onto ONE candidate and runs `push-gate.sh` across the combined tree:",
    ]
    for s in siblings:
        s_langs = ",".join(s.allowed_languages) if s.allowed_languages else "any"
        lines.append(f"- `{s.item}` (`allowed_languages={s_langs}`, status=`{s.status}`): {s.title}")
    lines.append(
        "CRITICAL RULE: Workers in this worktree are mechanically forbidden from editing files outside this item's `allowed_languages`. "
        "Judge ONLY whether this item's own diff fulfills its Sealed Spec slice; NEVER reject (and Review Chair MUST rule `out_of_bounds`) "
        "because cross-language updates owned by the sibling `atomic_group` items above are not yet merged into this isolated worktree."
    )
    lines.append("--- END ATOMIC BATCH CONTEXT ---\n")
    return "\n".join(lines) + "\n"


def format_downstream_dag_context(
    item: WorkItemRow,
    downstream: list[WorkItemRow] | tuple[WorkItemRow, ...],
) -> str:
    """Format downstream `depends_on` slices so Reviewers/Chair rule later-slice work out_of_bounds."""
    if not downstream:
        return ""
    lines = [
        f"--- BEGIN DOWNSTREAM SEQUENTIAL DAG SLICES (blocked on `{item.item}`) ---",
        "The following follow-up work items depend on this item and own later integration/activation slices.",
        "NEVER reject this item (and Review Chair MUST rule `out_of_bounds`) for keeping refusals or leaving unimplemented behavior that belongs to a downstream slice below:",
    ]
    for s in downstream[:10]:
        s_langs = ",".join(s.allowed_languages) if s.allowed_languages else "any"
        lines.append(f"- `{s.item}` (`allowed_languages={s_langs}`, status=`{s.status}`): {s.title}")
    lines.append("--- END DOWNSTREAM SEQUENTIAL DAG SLICES ---\n")
    return "\n".join(lines) + "\n"


def format_out_of_bounds_ledger(topics: list[dict[str, str]] | tuple[dict[str, str], ...]) -> str:
    """Format settled Chair out-of-bounds rulings for injection into worker & reviewer prompts."""
    if not topics:
        return ""
    lines = [
        "## Settled Out-of-Bounds Topics (Ruled by Review Chair — DO NOT RE-LITIGATE OR IMPLEMENT)",
        "The Review Chair has ruled the following topics OUT OF BOUNDS for this item/stage.",
        "Workers MUST NOT add machinery for them; Reviewers MUST NOT flag them:",
    ]
    for entry in topics[:20]:
        t = str(entry.get("topic") or "scope").strip()
        why = str(entry.get("why_out_of_bounds") or "").strip()
        lines.append(f"- `{t}`: {why}")
    return "\n".join(lines) + "\n"


def format_proxy_decisions_context(decisions: list[dict[str, Any]] | tuple[dict[str, Any], ...]) -> str:
    """Format active Product Proxy / Owner scope rulings so Reviewers and Chair honor them."""
    active: list[str] = []
    for dec in reversed(list(decisions)):
        status = str(dec.get("status") or "").strip()
        if status == "overridden_by_doug" and dec.get("doug_override"):
            active.append(f"- [Owner Override]: {str(dec['doug_override']).strip()}")
        elif status == "proxy_decided" and dec.get("decision_made"):
            why = str(dec.get("why") or "").strip()
            why_suffix = f" (Rationale: {why})" if why else ""
            active.append(f"- [Product Proxy Ruling]: {str(dec['decision_made']).strip()}{why_suffix}")
    if not active:
        return ""
    lines = [
        "## Authoritative Scope Rulings (BINDING ON WORKER, REVIEWERS, AND CHAIR)",
        "The Product Owner / Product Proxy issued the following scope ruling(s) for this item.",
        "Reviewers MUST NOT reject work for following these rulings, and the Review Chair MUST rule any finding that contradicts or ignores these rulings `out_of_bounds`:",
        *active[-10:],
    ]
    return "\n".join(lines) + "\n"


def select_chair_reviewer(
    config: FactoryConfig,
    *,
    router: BanditRouter | None = None,
    quotas: dict[str, PoolQuotaSnapshot] | None = None,
    round_number: int = 1,
) -> tuple[str, str, str, str, tuple[str, ...]] | None:
    """Route Review Chair via BanditRouter (`review_chair` class, Tier-3 model-card ceiling)."""
    if not config.reviewer_commands:
        return None
    avail_pools = set(config.reviewer_commands.keys())
    if router is not None:
        for cls_name in ("review_chair", "design_review"):
            try:
                choice = router.select_arm(
                    cls_name,
                    quotas or {},
                    round_number=max(1, int(round_number)),
                    allowed_pools=avail_pools,
                )
                p = choice.arm.pool
                cli_m = config.resolve_cli_model(choice.arm.model, choice.arm.effort, pool=p)
                return p, choice.arm.model, cli_m, choice.arm.effort, config.reviewer_commands[p]
            except RuntimeError:
                continue
    non_ex = [p for p in config.reviewer_commands if not (quotas and p in quotas and quotas[p].exhausted)]
    p0 = non_ex[0] if non_ex else next(iter(config.reviewer_commands))
    m0, e0 = config.reviewer_models.get(p0, ("default-chair", "high"))
    return p0, m0, config.resolve_cli_model(m0, e0, pool=p0), e0, config.reviewer_commands[p0]


def build_chair_prompt(
    *,
    item: WorkItemRow,
    review_stage: str,
    claude_md_text: str,
    memory_index_text: str,
    diff_stat: str,
    unified_diff: str = "",
    worktree_path: Path | None,
    changed_paths: tuple[str, ...] = (),
    base_sha: str = "",
    head_sha: str = "",
    settled_out_of_bounds: list[dict[str, str]],
    reviewer_rejections: list[tuple[str, str, str, str]],
    atomic_siblings: list[WorkItemRow] | tuple[WorkItemRow, ...] = (),
    downstream_slices: list[WorkItemRow] | tuple[WorkItemRow, ...] = (),
    proxy_decisions: list[dict[str, Any]] | tuple[dict[str, Any], ...] = (),
) -> str:
    """Build prompt for Review Chair. `reviewer_rejections` has `(pool, model, reason, notes)`."""
    spec_block = (item.spec_text or f"item: {item.item}\ntitle: {item.title}").strip()
    design_section = ""
    if review_stage != "design_review" and item.design_text and item.design_text.strip():
        design_section = (
            "--- BEGIN APPROVED DESIGN ---\n"
            f"{item.design_text.strip()}\n"
            "--- END APPROVED DESIGN ---\n\n"
        )
    oob_section = format_proxy_decisions_context(proxy_decisions) + format_out_of_bounds_ledger(settled_out_of_bounds)
    atomic_section = format_atomic_group_context(item, atomic_siblings) + format_downstream_dag_context(
        item, downstream_slices
    )
    rev_blocks = []
    for idx, (r_pool, r_model, r_reason, r_notes) in enumerate(reviewer_rejections, 1):
        rev_blocks.append(f"[Reviewer #{idx}: {r_pool}:{r_model} (reason={r_reason})]\n{r_notes.strip()}")
    joined_revs = "\n\n".join(rev_blocks)
    wt_line, review_diff = review_diff_context(
        unified_diff, worktree_path=worktree_path, changed_paths=changed_paths,
        base_sha=base_sha, head_sha=head_sha,
    )
    template_name = "review_chair_design" if review_stage == "design_review" else "review_chair_diff"
    extra = {"max_non_empty_lines": DESIGN_MAX_NON_EMPTY_LINES} if review_stage == "design_review" else {}
    return render_prompt(
        template_name,
        item_id=item.item,
        review_stage=review_stage,
        worktree_line=wt_line,
        spec_block=spec_block,
        atomic_section=atomic_section,
        design_section=design_section,
        oob_section=oob_section,
        claude_md_text=claude_md_text.strip()[:12_000],
        memory_index_text=memory_index_text.strip()[:12_000],
        diff_stat=diff_stat.strip(),
        unified_diff=review_diff,
        joined_reviews=joined_revs,
        **extra,
    )


def parse_chair_json(
    raw_text: str,
    *,
    chair_pool: str,
    chair_model: str,
    chair_effort: str = "high",
    fallback_reason: str = "bug",
) -> ChairDecision:
    """Parse and validate Chair JSON output; forbid empty rulings when findings were submitted."""
    text = raw_text.strip()
    decoder = json.JSONDecoder(strict=False)
    parsed: dict[str, Any] | None = None
    for idx in range(len(text) - 1, -1, -1):
        if text[idx] == "{":
            try:
                obj, _ = decoder.raw_decode(text, idx)
                if isinstance(obj, dict) and ("upheld" in obj or "out_of_bounds" in obj or "escalate" in obj):
                    parsed = obj
                    break
            except json.JSONDecodeError:
                continue
    if parsed is None:
        raise ValueError(f"Chair output did not contain valid JSON ruling: {text[:240]!r}")

    upheld_list: list[UpheldFinding] = []
    for raw_u in parsed.get("upheld") or []:
        if isinstance(raw_u, dict):
            f_txt = str(raw_u.get("finding") or "").strip()
            d_txt = str(raw_u.get("directive") or f_txt).strip()
            if d_txt:
                upheld_list.append(UpheldFinding(finding=f_txt or d_txt, directive=d_txt))
        elif isinstance(raw_u, str) and raw_u.strip():
            upheld_list.append(UpheldFinding(finding=raw_u.strip(), directive=raw_u.strip()))

    oob_list: list[OutOfBoundsRuling] = []
    for raw_o in parsed.get("out_of_bounds") or []:
        if isinstance(raw_o, dict):
            topic = str(raw_o.get("topic") or "out-of-scope").strip()
            f_txt = str(raw_o.get("finding") or "").strip()
            why = str(raw_o.get("why_out_of_bounds") or "Out of bounds for current spec/stage").strip()
            if topic or why:
                oob_list.append(OutOfBoundsRuling(topic=topic, finding=f_txt, why_out_of_bounds=why))

    esc_raw = parsed.get("escalate")
    escalation: ChairEscalation | None = None
    if isinstance(esc_raw, dict):
        q = str(esc_raw.get("question_for_doug") or "").strip()
        rec = str(esc_raw.get("recommendation") or "").strip()
        if q:
            escalation = ChairEscalation(
                question_for_doug=q,
                recommendation=rec or "Follow the simpler option aligned with the Sealed Spec.",
            )

    if not upheld_list and not oob_list and escalation is None:
        raise ValueError("Chair returned zero rulings (must classify reviewer findings into upheld, out_of_bounds, or escalate)")

    summary = str(parsed.get("summary") or "").strip()
    raw_reason = str(parsed.get("rejection_reason") or fallback_reason).strip().lower()
    if raw_reason not in VALID_REJECTION_REASONS or raw_reason == "none":
        raw_reason = fallback_reason if fallback_reason in VALID_REJECTION_REASONS and fallback_reason != "none" else "bug"

    if escalation is not None:
        final_verdict = "escalate"
        reason = raw_reason
        if not summary:
            summary = f"Escalated product/scope question to Doug: {escalation.question_for_doug}"
    elif not upheld_list:
        final_verdict = "approve"
        reason = "none"
        if not summary:
            summary = f"Approved by Chair after ruling {len(oob_list)} reviewer finding(s) out of bounds."
    else:
        final_verdict = "reject"
        reason = raw_reason
        if not summary:
            summary = f"Chair upheld {len(upheld_list)} blocking finding(s) and ruled {len(oob_list)} out of bounds."

    return ChairDecision(
        final_verdict=final_verdict,
        rejection_reason=reason,
        upheld=tuple(upheld_list),
        out_of_bounds=tuple(oob_list),
        escalation=escalation,
        summary=summary,
        chair_pool=chair_pool,
        chair_model=chair_model,
        chair_effort=chair_effort,
    )
