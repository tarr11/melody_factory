"""Prompt-contract tests: native compiler/AST/linter tools beat hand-rolled cross-language parsers."""

from __future__ import annotations

import re
import unittest

from factory.prompts import load_prompt, render_prompt

# Existing placeholder sets; the no-shadow-parser rule must not add, drop, or rename any of them.
PLACEHOLDERS = {
    "reviewer_diff": {
        "reason_enum", "receipt_field", "review_stage", "allowed_languages", "spec_sha256", "spec_block",
        "atomic_group_context", "out_of_bounds_ledger", "design_section", "claude_md_text", "memory_section",
        "worktree_header", "diff_stat", "clipped_diff",
    },
    "reviewer_design": {
        "reason_enum", "receipt_field", "review_stage", "allowed_languages", "spec_sha256", "spec_block",
        "atomic_group_context", "out_of_bounds_ledger", "design_section", "claude_md_text", "memory_section",
        "worktree_header", "diff_stat", "clipped_diff",
    },
    "review_chair_diff": {
        "item_id", "review_stage", "worktree_line", "spec_block", "atomic_section", "design_section", "oob_section",
        "claude_md_text", "memory_index_text", "diff_stat", "unified_diff", "joined_reviews",
    },
    "development_plan_review": {
        "plan_sha", "spec_sha", "inspected_head", "worktree", "spec", "scope_context", "repairs", "plan",
    },
    "worker_build": {
        "worktree_path", "branch_name", "memory_bullet", "allowed_languages", "base_sha", "item_id",
        "factory_pythonpath",
    },
}

_TOKEN = re.compile(r"\{\{([a-zA-Z0-9_]+)\}\}")


class NoShadowParserPromptTests(unittest.TestCase):
    def test_prompts_keep_placeholders_and_render_cleanly(self) -> None:
        for name, expected in PLACEHOLDERS.items():
            with self.subTest(prompt=name):
                self.assertEqual(set(_TOKEN.findall(load_prompt(name))), expected)
                rendered = render_prompt(name, **{key: f"<{key}>" for key in expected})
                self.assertEqual(_TOKEN.findall(rendered), [])
                for key in expected:
                    self.assertIn(f"<{key}>", rendered)

    def test_every_prompt_carries_the_native_tool_rule(self) -> None:
        for name in PLACEHOLDERS:
            with self.subTest(prompt=name):
                text = " ".join(load_prompt(name).split()).lower()
                self.assertIn("cross-language", text)
                self.assertRegex(text, r"native (parser, compiler, or linter|compiler, linter, or ast|compiler, ast, or linter)")
                self.assertRegex(text, r"parser|analyzer")

    def test_diff_reviewer_rejects_shadow_parser_as_workaround_or_overengineering(self) -> None:
        text = " ".join(load_prompt("reviewer_diff").split())
        self.assertIn("hand-rolled cross-language parser, lexer, brace-scanner, or static analyzer", text)
        self.assertIn("`workaround` or `overengineering`", text)
        self.assertIn("direct delegating to the native tool", text)

    def test_chair_must_uphold_shadow_parser_findings(self) -> None:
        text = " ".join(load_prompt("review_chair_diff").split())
        self.assertIn("MUST uphold (never rule `out_of_bounds`)", text)
        self.assertIn(
            "hand-rolled cross-language parsers/analyzers that duplicate an existing native compiler, linter, or AST tool",
            text,
        )

    def test_json_output_schemas_are_unchanged(self) -> None:
        self.assertIn(
            '{"multiply_n_and_rtt_flaws": ["..."], "concurrency_and_crash_bugs": ["..."], '
            '"redundant_layers_or_stepping_stones": ["..."], "spec_or_thesis_conflicts": ["..."], '
            '"verdict": "approve" | "reject", "rejection_reason": {{reason_enum}}',
            load_prompt("reviewer_diff"),
        )
        for chair in ("review_chair_diff", "review_chair_design"):
            self.assertIn('{"upheld": [{"finding": "...", "directive": "...", "criterion": "...", "advice": "..."}]',
                          load_prompt(chair))
        self.assertIn(
            '{"verdict":"approve", "notes":"...", "plan_sha":"{{plan_sha}}", "spec_sha":"{{spec_sha}}", '
            '"inspected_head":"{{inspected_head}}"}',
            load_prompt("development_plan_review"),
        )


if __name__ == "__main__":
    unittest.main()
