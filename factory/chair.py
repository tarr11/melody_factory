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
from .spec import DESIGN_MAX_NON_EMPTY_LINES
from .state import VALID_REJECTION_REASONS, WorkItemRow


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
                cli_m = config.resolve_cli_model(choice.arm.model, choice.arm.effort)
                return p, choice.arm.model, cli_m, choice.arm.effort, config.reviewer_commands[p]
            except RuntimeError:
                continue
    p0 = next(iter(config.reviewer_commands))
    m0, e0 = config.reviewer_models.get(p0, ("default-chair", "high"))
    return p0, m0, config.resolve_cli_model(m0, e0), e0, config.reviewer_commands[p0]


def build_chair_prompt(
    *,
    item: WorkItemRow,
    review_stage: str,
    claude_md_text: str,
    memory_index_text: str,
    diff_stat: str,
    unified_diff: str = "",
    worktree_path: Path | None,
    settled_out_of_bounds: list[dict[str, str]],
    reviewer_rejections: list[tuple[str, str, str, str]],
    atomic_siblings: list[WorkItemRow] | tuple[WorkItemRow, ...] = (),
) -> str:
    """Build prompt for Review Chair. `reviewer_rejections` has `(pool, model, reason, notes)`."""
    spec_block = (item.spec_text or f"item: {item.item}\ntitle: {item.title}").strip()
    design_section = ""
    if review_stage != "design_review" and item.design_text and item.design_text.strip():
        design_section = (
            "--- BEGIN APPROVED DESIGN ---\n"
            f"{item.design_text.strip()[:24_000]}\n"
            "--- END APPROVED DESIGN ---\n\n"
        )
    oob_section = format_out_of_bounds_ledger(settled_out_of_bounds)
    atomic_section = format_atomic_group_context(item, atomic_siblings)
    if review_stage == "design_review":
        altitude_rules = (
            f"STAGE ALTITUDE = ARCHITECTURAL DESIGN (`docs/designs/*.md`, <= {DESIGN_MAX_NON_EMPTY_LINES} non-empty lines):\n"
            "- UPHOLD ONLY flaws that break: (a) the Sealed Acceptance Spec (`Outcome` / `Non-goals`),\n"
            "  (b) Melody thesis (`CLAUDE.md` / `MEMORY.md`: Score purity, `declare-once`, community-engine openness,\n"
            "      `open/control/**/*.rs` downward ratchet, zero pre-launch migrations, zero stepping-stone crates),\n"
            "  (c) the PUBLIC contract (`EngineSessionV0` method signatures, wire frame envelope, recovery/custody\n"
            "      invariants, asymptotic O(N) round-trip shape, or Stage 1-5 file ownership boundaries).\n"
            "- RULE `out_of_bounds` ANY reviewer finding that: (a) demands driver-internal micro-optimizations or\n"
            "  OS/library PRAGMA/clock/syscall micro-tuning inside an architecture doc when those belong to Stage 2+\n"
            "  implementation code and `melody engine test`, (b) nitpicks illustrative back-of-the-envelope constant\n"
            "  assumptions that do not change the asymptotic design, (c) flip-flops against a valid simplification\n"
            "  (ping-pong), (d) demands putting target-specific ASTs/SQL into the public interface, or (e) pulls\n"
            "  deferred plan batches (`R5-91.04+`, `R6-82`) into v0.\n"
        )
    else:
        altitude_rules = (
            "STAGE ALTITUDE = SCOPED CODE DIFF (`diff_review`):\n"
            "- UPHOLD genuine correctness, concurrency/crash, security, test-coverage, language-gate, or stub/workaround\n"
            "  defects within this item's Sealed Acceptance Spec.\n"
            "- RULE `out_of_bounds` demands to implement later stages/items, refactor unrelated modules outside the\n"
            "  Sealed Spec, or violate a Spec Non-goal.\n"
        )

    rev_blocks = []
    for idx, (r_pool, r_model, r_reason, r_notes) in enumerate(reviewer_rejections, 1):
        rev_blocks.append(f"[Reviewer #{idx}: {r_pool}:{r_model} (reason={r_reason})]\n{r_notes.strip()}")
    joined_revs = "\n\n".join(rev_blocks)
    wt_line = f"Read-only worktree (inspect files only if needed to check a disputed claim): {worktree_path}\n" if worktree_path else ""

    return (
        "You are the **Review Chair (Scope & Altitude Arbiter)** for the Melody Software Factory.\n"
        "Cold red-teamers are intentionally aggressive, which causes reviewer ping-pong and drags designs into\n"
        "implementation weeds unless the Chair enforces scope and altitude boundaries.\n\n"
        f"{altitude_rules}\n"
        "Classify EVERY distinct finding raised by the reviewers below into `upheld`, `out_of_bounds`, or `escalate`:\n"
        "- For `upheld`: merge overlapping points, resolve any contradiction between reviewers, and write ONE concise\n"
        "  SUBTRACTIVE directive per real defect (prefer deleting redundant mechanisms over adding synchronization).\n"
        "- For `out_of_bounds`: name a short `topic` slug and state clearly in 1 sentence why it is out of bounds for\n"
        "  this item/stage so neither the worker nor future reviewers re-litigate it.\n"
        "- If ALL reviewer findings are `out_of_bounds`, leave `upheld` as `[]` — the Factory will immediately APPROVE\n"
        "  the run without wasting another round.\n"
        "- Use `escalate` ONLY if a finding exposes an undecided product/scope tradeoff that genuinely requires Doug.\n\n"
        "Respond with ONLY a single JSON object matching this exact schema:\n"
        '{"upheld": [{"finding": "...", "directive": "..."}], '
        '"out_of_bounds": [{"topic": "...", "finding": "...", "why_out_of_bounds": "..."}], '
        '"escalate": null | {"question_for_doug": "...", "recommendation": "..."}, '
        '"rejection_reason": "none" | "bug" | "overengineering" | "workaround" | "language_violation" | "unverified_claim", '
        '"summary": "<1-2 sentence Chair ruling summary>"}\n\n'
        f"Item: {item.item} (stage={review_stage})\n"
        f"{wt_line}"
        "--- BEGIN SEALED ACCEPTANCE SPEC ---\n"
        f"{spec_block}\n"
        "--- END SEALED ACCEPTANCE SPEC ---\n\n"
        f"{atomic_section}"
        f"{design_section}"
        f"{oob_section}\n"
        "--- BEGIN CLAUDE.MD ---\n"
        f"{claude_md_text.strip()[:12_000]}\n"
        "--- END CLAUDE.MD ---\n\n"
        "--- BEGIN SHARED MEMORY INDEX ---\n"
        f"{memory_index_text.strip()[:12_000]}\n"
        "--- END SHARED MEMORY INDEX ---\n\n"
        "--- BEGIN DIFF STAT ---\n"
        f"{diff_stat.strip()}\n"
        "--- END DIFF STAT ---\n\n"
        "--- BEGIN UNIFIED DIFF ---\n"
        f"{unified_diff[:40_000]}\n"
        "--- END UNIFIED DIFF ---\n\n"
        "--- BEGIN COLD REVIEWER FINDINGS TO ADJUDICATE ---\n"
        f"{joined_revs}\n"
        "--- END COLD REVIEWER FINDINGS TO ADJUDICATE ---\n"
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
