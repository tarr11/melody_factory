"""Tests for deterministic Python citation gate, forced subtractive/runtime critique, and Pre-screened UI labels."""

from __future__ import annotations

import tempfile
from pathlib import Path
import unittest

from factory.config import FactoryConfig
from factory.reviewer import (
    build_cold_review_prompt,
    parse_reviewer_json,
    review_completed_run,
    verify_changed_markdown_citations,
)
from factory.state import FactoryStore
from factory.web_detail import _describe_attempt_outcome, _human_item_badge


class SubtractiveReviewStrategyTests(unittest.TestCase):
    def test_python_citation_gate_catches_broken_links_anchors_line_ranges_and_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "docs" / "designs").mkdir(parents=True)
            (root / "open" / "melody" / "src").mkdir(parents=True)
            (root / "open" / "melody" / "src" / "lib.rs").write_text("line1\nline2\nline3\n", encoding="utf-8")
            (root / "docs" / "guide.md").write_text("# Architecture Overview\n\n## Target Contract\n", encoding="utf-8")

            good_doc = root / "docs" / "designs" / "good.md"
            good_doc.write_text(
                "# Good Design\n\n"
                "- Reuses [guide](../guide.md#target-contract) and [lib](../../open/melody/src/lib.rs#L1-L3).\n"
                "- Existing owner `open/melody/src/lib.rs`.\n"
                "- Add **new** `open/melody/src/future_mod.rs`.\n"
                "```markdown\n[ignored_in_fence](../../missing.rs)\n```\n",
                encoding="utf-8",
            )
            self.assertEqual(verify_changed_markdown_citations(root, ("docs/designs/good.md",)), [])

            bad_doc = root / "docs" / "designs" / "bad.md"
            bad_doc.write_text(
                "# Bad Design\n\n"
                "1. Broken file: [missing](../nope.md)\n"
                "2. Broken heading: [bad anchor](../guide.md#nonexistent-section)\n"
                "3. Out-of-range line: [bad line](../../open/melody/src/lib.rs#L1-L99)\n"
                "4. Unmarked missing prose path: adapts open/melody/src/ghost.rs directly.\n",
                encoding="utf-8",
            )
            errs = verify_changed_markdown_citations(root, ("docs/designs/bad.md",))
            self.assertEqual(len(errs), 4, errs)
            self.assertTrue(any("missing file" in e for e in errs))
            self.assertTrue(any("broken heading anchor" in e for e in errs))
            self.assertTrue(any("out-of-range line anchor" in e for e in errs))
            self.assertTrue(any("ghost.rs" in e for e in errs))

    def test_non_empty_subtractive_or_runtime_findings_mechanically_force_reject(self) -> None:
        # Even if LLM timidly writes "verdict": "approve", non-empty cuttable_machinery flips to reject/overengineering!
        verdict, reason, notes = parse_reviewer_json(
            '{"cuttable_machinery": ["In-compiler SQL subset parser on L146 is unnecessary"], '
            '"runtime_or_latency_traps": [], "thesis_or_spec_conflicts": [], '
            '"verdict": "approve", "rejection_reason": "none", "notes": "Otherwise clean."}'
        )
        self.assertEqual(verdict, "reject")
        self.assertEqual(reason, "overengineering")
        self.assertIn("SQL subset parser", notes)

        # Runtime latency trap forces reject/bug
        v2, r2, n2 = parse_reviewer_json(
            '{"cuttable_machinery": [], '
            '"runtime_or_latency_traps": ["stdio spawns a fresh python3 process per tx (30ms fork/exec)"], '
            '"thesis_or_spec_conflicts": [], "verdict": "approve", "rejection_reason": "none", "notes": "ok"}'
        )
        self.assertEqual((v2, r2), ("reject", "bug"))
        self.assertIn("fork/exec", n2)

        # Empty critique arrays allow clean pre-screen pass
        v3, r3, _n3 = parse_reviewer_json(
            '{"cuttable_machinery": [], "runtime_or_latency_traps": [], '
            '"thesis_or_spec_conflicts": [], "verdict": "approve", "rejection_reason": "none", "notes": "Minimal."}'
        )
        self.assertEqual((v3, r3), ("approve", "none"))

    def test_ui_labels_say_pre_screened_not_approved_until_human_or_landed(self) -> None:
        self.assertIn("Pre-screened", _human_item_badge("ready_to_land"))
        self.assertNotIn("Approved", _human_item_badge("ready_to_land"))
        lbl, _cls = _describe_attempt_outcome(
            {"status": "succeeded", "exit_code": 0},
            {"verdict": "approve"},
            None,
            "queued",
        )
        self.assertEqual(lbl, "Pre-screened")
        lbl_landed, _ = _describe_attempt_outcome(
            {"status": "succeeded", "exit_code": 0},
            {"verdict": "approve"},
            None,
            "landed",
        )
        self.assertEqual(lbl_landed, "Landed on master")

    def test_conciseness_gate_and_dual_red_team_selection(self) -> None:
        from factory.bandit import BanditRouter, PoolQuotaSnapshot
        from factory.config import PoolConfig
        from factory.reviewer import select_dual_red_team_reviewers, verify_design_conciseness

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "docs" / "designs").mkdir(parents=True)
            bloated = root / "docs" / "designs" / "bloated.md"
            bloated.write_text("# Bloated\n" + ("word " * 7000) + "\n", encoding="utf-8")
            errs = verify_design_conciseness(root, ("docs/designs/bloated.md",))
            self.assertEqual(len(errs), 1)
            self.assertIn("exceeds conciseness ceiling", errs[0])

            cfg = FactoryConfig(
                state_db_path=root / "f.sqlite3",
                worktrees_root=root / "wts",
                score_gaps_dir=root / "gaps",
                pools={
                    "codex": PoolConfig("codex"),
                    "claude": PoolConfig("claude"),
                    "agy": PoolConfig("agy"),
                },
                reviewer_commands={
                    "codex": ("rev-codex",),
                    "claude": ("rev-claude",),
                    "agy": ("rev-agy",),
                },
            )
            router = BanditRouter(cfg.arms, explore_rate=0.0)
            quotas = {
                "codex": PoolQuotaSnapshot("codex", 90.0, 4.0),
                "claude": PoolQuotaSnapshot("claude", 90.0, 4.0),
                "agy": PoolQuotaSnapshot("agy", 90.0, 4.0),
            }
            dual = select_dual_red_team_reviewers(
                cfg,
                worker_pool="agy",
                router=router,
                quotas=quotas,
                review_stage="design_review",
                round_number=2,
            )
            self.assertEqual(len(dual), 2)
            pools = {d[0] for d in dual}
            self.assertEqual(pools, {"claude", "codex"})


if __name__ == "__main__":
    unittest.main()
