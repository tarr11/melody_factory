"""Prompt-contract tests: test-style and fixture-consolidation nitpicks do not block diff review."""

from __future__ import annotations

import unittest

from factory.prompts import load_prompt


class TestStyleReviewBoundaryTests(unittest.TestCase):
    def test_diff_reviewer_excludes_test_fixture_style_nitpicks_but_keeps_broken_tests(self) -> None:
        text = " ".join(load_prompt("reviewer_diff").split())
        self.assertIn("Test-code boundary:", text)
        self.assertIn("repeated test fixtures", text)
        self.assertIn("broken, vacuous, or false-passing tests", text)

    def test_chair_rules_test_fixture_consolidation_out_of_bounds(self) -> None:
        text = " ".join(load_prompt("review_chair_diff").split())
        self.assertIn("RULE `out_of_bounds` test-style and test-fixture consolidation nitpicks", text)
        self.assertIn("Still UPHOLD tests that are broken, vacuous, or false-passing", text)


if __name__ == "__main__":
    unittest.main()
