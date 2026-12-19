"""Review Chair (Scope & Altitude Arbiter) for the Melody Software Factory.

Sits between aggressive cold red-team reviewers and the worker retry loop:
  - Invoked for cold reviewer findings or targeted evidence challenges.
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

from dataclasses import asdict, dataclass
import hashlib
import json
from pathlib import Path
import subprocess
import time
from typing import Any, Callable
from uuid import uuid4

from .bandit import BanditRouter, PoolQuotaSnapshot
from .config import FactoryConfig
from .prompts import render_prompt, review_diff_context
from .spec import DESIGN_MAX_NON_EMPTY_LINES
from .state import VALID_REJECTION_REASONS, FactoryStore, WorkItemRow, split_partial_coverage
from .usage import unwrap_cli_output_and_usage


@dataclass(frozen=True)
class UpheldFinding:
    finding: str
    directive: str
    criterion: str = ""
    advice: str = ""

    def to_dict(self) -> dict[str, str]:
        optional = {"criterion": self.criterion, "advice": self.advice}
        return {"finding": self.finding, "directive": self.directive,
                **{key: value for key, value in optional.items() if value}}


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
class SupersededRuling:
    ruling_id: int
    reason: str
    replacement_contract: str = ""
    finding_index: int | None = None

    @classmethod
    def from_dict(cls, entry: Any) -> SupersededRuling:
        if not isinstance(entry, dict):
            raise ValueError("Each supersedes entry must be an object")
        ruling_id = entry.get("ruling_id")
        if type(ruling_id) is not int or ruling_id <= 0:
            raise ValueError("supersedes ruling_id must be a positive integer")
        reason = entry.get("reason")
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("supersedes reason must be non-empty text")
        index = entry.get("finding_index")
        if index is not None and (type(index) is not int or index < 0):
            raise ValueError("supersedes finding_index must be null or a non-negative integer")
        replacement = entry.get("replacement_contract")
        if replacement is not None and not isinstance(replacement, str):
            raise ValueError("supersedes replacement_contract must be text or null")
        return cls(ruling_id, reason.strip(), (replacement or "").strip(), index)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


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
    supersedes: tuple[SupersededRuling, ...] = ()



def chair_spec_identity(item: WorkItemRow) -> str:
    return item.spec_sha256 or hashlib.sha256(item.item.encode("utf-8")).hexdigest()


def current_repair_directives(store: FactoryStore, item: WorkItemRow) -> str:
    """Carry the applicable rejected review's remaining directives into both handoffs."""
    spec_identity = chair_spec_identity(item)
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
    coverage = split_partial_coverage(str(review["notes"] or ""))[0]
    coverage_note = f"{coverage}\n" if coverage else ""
    withdrawals = [s for s in store.active_supersessions(item.item, spec_sha256=spec_identity)
                   if s["ruling_id"] == ruling["id"]]
    withdrawn_indices = {s["finding_index"] for s in withdrawals}
    remaining = [(index, finding) for index, finding in enumerate(ruling["upheld"])
                 if None not in withdrawn_indices and index not in withdrawn_indices]
    if not remaining:
        contracts = dict.fromkeys(s["replacement_contract"] for s in withdrawals if s["replacement_contract"])
        return (f"## Prior Repair Directives Withdrawn\n{coverage_note}"
                f"Chair ruling #{ruling['id']} has no remaining upheld findings. "
                "Follow the sealed acceptance criteria.\n"
                + "".join(f"- Replacement contract: {contract}\n" for contract in contracts))
    payload = {
        "ruling_id": ruling["id"], "review_id": review["id"],
        "run_id": review["run_id"], "stage": stage, "spec_sha256": spec_identity,
        "finding_indices": [index for index, _ in remaining],
        "upheld": [finding for _, finding in remaining],
    }
    # These directives replace the rejection notes in the worker brief; keep their coverage line.
    return (
        "## Binding Repair Directives from the Review Chair\n"
        + coverage_note +
        "These findings and directives are copied verbatim from the applicable ruling. "
        "Under the Sealed Spec and recorded Owner rulings, repair these findings. "
        "Each entry's criterion, finding and directive define the binding observable obligation; "
        "advice is non-binding implementation advice. "
        "Diagnosis and fix_scope are implementation advice; they cannot replace, reverse "
        "or suppress these directives. Submit concrete evidence to Chair reconsideration "
        "with the ruling ID and the corresponding finding index to challenge a derived obligation.\n```json\n"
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


def format_superseded_rulings_ledger(supersessions: list[dict[str, Any]]) -> str:
    if not supersessions:
        return ""
    lines = [
        "## Superseded Chair Rulings",
        "Treat the listed derived obligations and their dependent regression expectations as withdrawn. "
        "Continue to enforce sealed owner acceptance and independent verification.",
    ]
    for entry in supersessions:
        index = entry["finding_index"]
        scope = "all upheld findings" if index is None else f"finding index {index}"
        lines.append(f"- Ruling #{entry['ruling_id']} ({scope}), superseded by #{entry['superseding_ruling_id']} "
                     f"in {entry['stage']}. Reason: {entry['reason']}")
        if entry["replacement_contract"]:
            lines.append(f"  Replacement contract: {entry['replacement_contract']}")
    return "\n".join(lines) + "\n"


def format_prior_chair_rulings_context(rulings: list[dict[str, Any]]) -> str:
    blocks = []
    for ruling in rulings:
        if ruling["upheld"]:
            findings = [{**finding, "finding_index": i} for i, finding in enumerate(ruling["upheld"])]
            blocks.append(f"- Ruling #{ruling['id']} ({ruling['item']}, {ruling['stage']})\n"
                          + json.dumps(findings, ensure_ascii=False))
    if not blocks:
        return ""
    return "## Prior Chair Rulings and 0-based Finding Indices\n" + "\n".join(blocks) + "\n"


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
    exclude_pools: set[str] | None = None,
) -> tuple[str, str, str, str, tuple[str, ...]] | None:
    from .reviewer import select_cross_vendor_reviewer

    return select_cross_vendor_reviewer(
        config, None, router=router, quotas=quotas, review_stage="review_chair",
        exclude_pools=exclude_pools or set(),
    )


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
    active_supersessions: list[dict[str, Any]] | None = None,
    prior_chair_rulings: list[dict[str, Any]] | None = None,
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
    oob_section = (format_proxy_decisions_context(proxy_decisions)
                   + format_out_of_bounds_ledger(settled_out_of_bounds)
                   + format_superseded_rulings_ledger(active_supersessions or [])
                   + format_prior_chair_rulings_context(prior_chair_rulings or []))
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
    """Parse and validate a Chair ruling, including withdrawals of earlier findings."""
    text = raw_text.strip()
    decoder = json.JSONDecoder(strict=False)
    parsed: dict[str, Any] | None = None
    for idx in range(len(text) - 1, -1, -1):
        if text[idx] == "{":
            try:
                obj, _ = decoder.raw_decode(text, idx)
                if isinstance(obj, dict) and {"upheld", "out_of_bounds", "escalate", "supersedes"}.intersection(obj):
                    parsed = obj
                    break
            except json.JSONDecodeError:
                continue
    if parsed is None:
        raise ValueError(f"Chair output did not contain valid JSON ruling: {text[:240]!r}")

    raw_supersedes = parsed.get("supersedes")
    if raw_supersedes is None:
        raw_supersedes = []
    elif isinstance(raw_supersedes, dict):
        raw_supersedes = [raw_supersedes]
    if not isinstance(raw_supersedes, list):
        raise ValueError("Chair supersedes must be an object, list, or null")
    supersedes = tuple(SupersededRuling.from_dict(entry) for entry in raw_supersedes)

    upheld_list: list[UpheldFinding] = []
    for raw_u in parsed.get("upheld") or []:
        if isinstance(raw_u, dict):
            f_txt = str(raw_u.get("finding") or "").strip()
            d_txt = str(raw_u.get("directive") or f_txt).strip()
            if d_txt:
                upheld_list.append(UpheldFinding(
                    finding=f_txt or d_txt, directive=d_txt,
                    criterion=str(raw_u.get("criterion") or "").strip(),
                    advice=str(raw_u.get("advice") or "").strip(),
                ))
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

    if not upheld_list and not oob_list and escalation is None and not supersedes:
        raise ValueError("Chair returned zero rulings (expected upheld, out_of_bounds, escalate, or supersedes)")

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
            summary = (f"Chair superseded {len(supersedes)} prior ruling obligation(s)." if supersedes else
                       f"Approved by Chair after ruling {len(oob_list)} reviewer finding(s) out of bounds.")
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
        supersedes=supersedes,
    )


def reconsider_ruling(
    *,
    config: FactoryConfig,
    store: FactoryStore,
    item: str,
    ruling_id: int,
    challenge_evidence: str,
    challenger_role: str,
    finding_index: int | None = None,
    chair_fn: Callable[[str, WorkItemRow], str] | None = None,
    router: BanditRouter | None = None,
    quotas: dict[str, PoolQuotaSnapshot] | None = None,
    now: float | None = None,
) -> ChairDecision:
    """Adjudicate a specific evidence challenge without issuing a candidate review or changing owner approvals."""
    from .pool_slots import NoPoolSlot
    from .reviewer import _invoke_one_cli_reviewer, sealed_review_spec_identity

    role = challenger_role.strip().casefold()
    if role not in {"worker", "steward", "facilitator"} or not challenge_evidence.strip():
        raise ValueError("Reconsideration requires a Worker, Steward, or Facilitator and concrete evidence")
    challenge = SupersededRuling.from_dict({"ruling_id": ruling_id, "finding_index": finding_index,
                                           "reason": challenge_evidence})
    if store.db_path.resolve() != config.state_db_path.resolve():
        raise RuntimeError("Chair reconsideration requires the canonical Factory store")
    row = store.get_item(item)
    rulings = store.list_chair_rulings(item=item, ruling_id=ruling_id)
    if row is None or not rulings:
        raise ValueError(f"Unknown Chair ruling #{ruling_id} for item {item!r}")
    ruling = rulings[0]
    spec_sha = chair_spec_identity(row)
    stage = ruling["stage"]
    if ruling["spec_sha256"] != spec_sha or not ruling["upheld"]:
        raise ValueError("Reconsideration requires upheld findings under the current sealed spec")
    if finding_index is not None and finding_index >= len(ruling["upheld"]):
        raise ValueError(f"Unknown finding index {finding_index} in ruling #{ruling_id}")
    authority = sealed_review_spec_identity(row)
    proxy_decisions = store.effective_proxy_decisions(item)
    active = store.active_supersessions(item, spec_sha256=spec_sha)
    prompt = build_chair_prompt(
        item=row, review_stage=stage, claude_md_text="", memory_index_text="", diff_stat="",
        worktree_path=None, settled_out_of_bounds=store.settled_out_of_bounds_topics(item, spec_sha256=spec_sha),
        reviewer_rejections=[], proxy_decisions=proxy_decisions, active_supersessions=active,
        prior_chair_rulings=rulings,
    ) + (
        "\n## Targeted Reconsideration\n"
        "Evaluate the evidence against the current sealed spec and authoritative owner rulings. "
        "Reconfirm a still-required obligation in upheld, withdraw only the challenged derived obligation "
        "using supersedes, or escalate a genuine owner product decision. "
        "A withdrawal cannot alter owner-approved acceptance or independent verification. "
        "Use escalate alone when owner approval is required. This ruling does not approve a candidate.\n"
        + json.dumps({"challenger_role": role, "ruling_id": ruling_id, "finding_index": finding_index,
                      "challenge_evidence": challenge.reason}, ensure_ascii=False) + "\n"
    )
    run_id = f"chair-reconsider-{uuid4().hex}"
    config.ensure_current_source()
    started = time.time()
    if chair_fn is not None:
        pool, model, effort = "injected-chair", "chair", "high"
        raw = chair_fn(prompt, row)
    else:
        selected = select_chair_reviewer(config, router=router, quotas=quotas)
        if selected is None:
            raise NoPoolSlot("No Chair available for ruling reconsideration")
        run_dir = config.effective_runs_dir / run_id
        run_dir.mkdir(parents=True)
        prompt_path = run_dir / "chair_prompt.md"
        prompt_path.write_text(prompt, encoding="utf-8")
        git_common = subprocess.check_output(
            ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"], cwd=config.repo_root, text=True,
        ).strip()
        pool, model, effort, raw = _invoke_one_cli_reviewer(
            selected=selected, config=config, store=store, router=router, quotas=quotas,
            review_stage="review_chair", run_dir=run_dir, prompt_path=prompt_path,
            worktree_path=config.repo_root, git_common=git_common, run_id=run_id, item_id=item,
            suffix="_chair_reconsider", require_success=True,
        )
    reply, usage = unwrap_cli_output_and_usage(raw, pool=pool, model=model, cards=config.model_cards)
    decision = parse_chair_json(reply, chair_pool=pool, chair_model=model, chair_effort=effort,
                                fallback_reason=ruling["rejection_reason"])
    if any(s.ruling_id != ruling_id or (finding_index is not None and s.finding_index != finding_index)
           or (s.finding_index is not None and s.finding_index >= len(ruling["upheld"]))
           for s in decision.supersedes):
        raise ValueError("Chair supersession must address only the challenged ruling and finding")
    if decision.supersedes and decision.escalation:
        raise ValueError("Resolve the owner escalation before withdrawing the obligation")
    if not (decision.supersedes or decision.escalation or decision.upheld):
        raise ValueError("Chair must reconfirm, supersede, or escalate the challenged obligation")

    with store.review_application():
        config.ensure_current_source()
        current = store.get_item(item)
        if (current is None or sealed_review_spec_identity(current) != authority
                or store.effective_proxy_decisions(item) != proxy_decisions
                or store.active_supersessions(item, spec_sha256=spec_sha) != active):
            raise ValueError("The sealed authority changed during Chair reconsideration")
        if now is not None and now < ruling["created_at"]:
            raise ValueError("Reconsideration cannot predate its target ruling")
        store.record_chair_ruling(
            run_id=run_id, item=item, stage=stage, spec_sha256=spec_sha,
            chair_pool=pool, chair_model=model, chair_effort=effort,
            final_verdict=decision.final_verdict, rejection_reason=decision.rejection_reason,
            upheld=[entry.to_dict() for entry in decision.upheld],
            out_of_bounds=[{"topic": entry.topic, "finding": entry.finding, "why_out_of_bounds": entry.why_out_of_bounds}
                           for entry in decision.out_of_bounds],
            supersedes=[entry.to_dict() for entry in decision.supersedes],
            escalate_question=decision.escalation.question_for_doug if decision.escalation else None,
            escalate_recommendation=decision.escalation.recommendation if decision.escalation else None,
            chair_summary=decision.summary, duration_sec=time.time() - started,
            input_tokens=usage.uncached_input_tokens, cached_tokens=usage.cached_tokens,
            output_tokens=usage.output_tokens, est_cost_usd=usage.est_cost_usd,
            cost_reliable=usage.cost_reliable, now=now,
        )
    return decision
