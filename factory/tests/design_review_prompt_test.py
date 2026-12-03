"""Tests for dedicated Principal Architectural `design_review` prompt and `overengineering` reason."""

from __future__ import annotations

import tempfile
from pathlib import Path
import unittest

from factory.reviewer import build_cold_review_prompt, parse_reviewer_json
from factory.state import FactoryStore


class DesignReviewPromptTests(unittest.TestCase):
    def test_design_review_prompt_enforces_spec_precedence_and_anti_gold_plating(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = FactoryStore(Path(tmp) / "factory.sqlite3")
            store.upsert_item("arch-1", "Clean sheet operator design", tier=2)
            row = store.get_item("arch-1")
            assert row is not None

            design_prompt = build_cold_review_prompt(
                item=row,
                claude_md_text="# CLAUDE",
                diff_stat="docs/designs/arch-1.md | 40 +++",
                unified_diff="+## Design",
                review_stage="design_review",
            )
            diff_prompt = build_cold_review_prompt(
                item=row,
                claude_md_text="# CLAUDE",
                diff_stat="src/lib.rs | 10 +++",
                unified_diff="+fn ok() {}",
                review_stage="diff_review",
            )

            self.assertIn("Principal Architectural Reviewer", design_prompt)
            self.assertIn("Sealed Acceptance Spec outranks superseded plan rows", design_prompt)
            self.assertIn("Read cited 'reuse/adapt' files against Non-goals", design_prompt)
            self.assertIn("pre-launch legacy state migrations (`overengineering`)", design_prompt)
            self.assertNotIn("Principal Architectural Reviewer", diff_prompt)
            self.assertIn("independent code reviewer", diff_prompt)
            store.close()

    def test_parse_reviewer_json_accepts_overengineering_reason(self) -> None:
        verdict, reason, notes = parse_reviewer_json(
            '{"verdict": "reject", "rejection_reason": "overengineering", '
            '"notes": "Stage 5 invents pre-launch controller.k3 state migration before deleting V11."}'
        )
        self.assertEqual(verdict, "reject")
        self.assertEqual(reason, "overengineering")
        self.assertIn("controller.k3", notes)


if __name__ == "__main__":
    unittest.main()
