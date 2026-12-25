"""Tests for deterministic Python citation gate, forced subtractive/runtime critique, and Pre-screened UI labels."""

from __future__ import annotations

import subprocess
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
                "- Later paragraph references `open/melody/src/future_mod.rs` without repeating the marker.\n"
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

    def test_citation_gate_verifies_commit_attributed_historical_paths_in_git(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            def git(*args: str) -> str:
                proc = subprocess.run(
                    ["git", "-C", str(root), "-c", "user.name=Test", "-c", "user.email=test@example.com", *args],
                    capture_output=True,
                    text=True,
                    check=True,
                )
                return proc.stdout.strip()

            git("init")
            (root / "docs" / "designs").mkdir(parents=True)
            (root / "docs" / "development-plans").mkdir(parents=True)
            (root / "open" / "melody" / "src").mkdir(parents=True)
            (root / "open" / "melody" / "tests").mkdir(parents=True)

            (root / "open" / "melody" / "src" / "lib.rs").write_text("pub fn live() {}\n", encoding="utf-8")
            p_h1 = "docs/development-plans/prior-engine-plan.md"
            p_h2 = "docs/development-plans/score-relational-dataflow-001-consistency-recovery.md"
            p_h3 = "open/melody/tests/recipe_bounds.rs"
            p_h4 = "open/melody/tests/extra_historical.rs"
            (root / p_h1).write_text("# Old plan\n", encoding="utf-8")
            (root / p_h2).write_text("# Consistency recovery\n", encoding="utf-8")
            (root / p_h3).write_text("// historical bounds test\n", encoding="utf-8")
            (root / p_h4).write_text("// extra historical test\n", encoding="utf-8")

            git("add", ".")
            git("commit", "-m", "Initial tree with historical plans and tests")
            initial_sha = git("rev-parse", "HEAD")

            git("rm", p_h1, p_h2, p_h3, p_h4)
            git("commit", "-m", "Cleanup retired plans and tests")
            cleanup_sha = git("rev-parse", "HEAD")
            short_cleanup = cleanup_sha[:9]

            # 1. Valid commit-attributed historical scopes (parent-of-commit + git show fence,
            #    before-commit numbered list, direct historical commit list, and same-line attributions).
            valid_doc = root / "docs" / "designs" / "historical-ok.md"
            valid_doc.write_text(
                "# Engine Interface Design\n\n"
                "- Current owner: `open/melody/src/lib.rs`.\n"
                "- Add **new** `open/melody/src/future_engine.rs` (replaces loop retired in commit `"
                f"{cleanup_sha}`).\n\n"
                "## Historical Sources\n\n"
                f"Historical sources from the parent of cleanup commit `{cleanup_sha}` "
                "(these paths no longer exist in the current tree):\n\n"
                "```sh\n"
                f"git show {short_cleanup}^:{p_h2}\n"
                "```\n\n"
                f"- **H1**: `{p_h1}` (superseded by `{p_h2}` at that revision and `open/melody/src/lib.rs`)\n"
                f"- **H2**: `{p_h2}` — consistency recovery contract\n"
                f"- **H3**: `{p_h3}` — recipe bounds suite\n"
                f"  covering `{p_h4}` invariants\n\n"
                f"Numbered references before cleanup commit `{cleanup_sha}`:\n"
                f"1. `{p_h2}`\n"
                f"2. `{p_h3}`\n\n"
                f"Archived snapshot from commit `{initial_sha}`:\n"
                f"- `{p_h4}`\n\n"
                "Historical files governed by immediately following `git show` fence:\n\n"
                "```sh\n"
                f"git show {short_cleanup}^:{p_h3}\n"
                "```\n\n"
                f"- `{p_h2}`\n"
                f"- `{p_h3}`\n\n"
                "Current section notes:\n"
                f"- Same-line parent attribution (`{p_h3}` from the parent of commit `{short_cleanup}`).\n"
                f"- Same-line direct commit attribution (`{p_h2}` at commit `{initial_sha[:10]}`).\n"
                "- Planned module `open/melody/src/future_engine.rs` remains valid.\n",
                encoding="utf-8",
            )
            self.assertEqual(
                verify_changed_markdown_citations(root, ("docs/designs/historical-ok.md",)),
                [],
            )

            # 2. Fabricated paths inside a commit-attributed historical block (even with `superseded`)
            #    MUST be rejected when missing from git at `<sha>^`.
            fabricated_doc = root / "docs" / "designs" / "historical-fabricated.md"
            fabricated_doc.write_text(
                "# Fabricated Historical Citation\n\n"
                f"Historical sources from the parent of cleanup commit `{cleanup_sha}` "
                "(paths no longer exist in the current tree):\n\n"
                "```sh\n"
                f"git show {short_cleanup}^:{p_h2}\n"
                "```\n\n"
                f"- **H1**: `{p_h2}`\n"
                "- **H2**: `open/melody/tests/fabricated_missing.rs`\n"
                "- **H3**: `docs/development-plans/fabricated-superseded.md` (superseded)\n",
                encoding="utf-8",
            )
            fab_errs = verify_changed_markdown_citations(root, ("docs/designs/historical-fabricated.md",))
            self.assertEqual(len(fab_errs), 2, fab_errs)
            self.assertTrue(any("fabricated_missing.rs" in e for e in fab_errs), fab_errs)
            self.assertTrue(any("fabricated-superseded.md" in e for e in fab_errs), fab_errs)

            # 3. Stale deleted paths cited OUTSIDE the historical block (after a non-list paragraph
            #    or next heading), lacking a resolvable revision, or under non-historical commit prose
            #    MUST still be rejected.
            outside_doc = root / "docs" / "designs" / "historical-outside.md"
            outside_doc.write_text(
                "# Scope Boundary Checks\n\n"
                f"Historical sources from the parent of cleanup commit `{cleanup_sha}`\n"
                "(deleted from `docs/development-plans/`):\n\n"
                "```sh\n"
                f"git show {short_cleanup}^:{p_h2}\n"
                "```\n\n"
                f"- **H1**: `{p_h1}` (superseded)\n"
                f"- **H2**: `{p_h2}`\n\n"
                "After the historical list ends, a non-list paragraph closes the scope:\n"
                f"Stale prose citation `{p_h3}` is not in HEAD.\n\n"
                "## Current Implementation\n\n"
                f"- Stale bullet after heading `{p_h1}` is not exempted by the earlier block.\n\n"
                "Historical sources without any commit SHA (no resolvable revision):\n"
                f"- `{p_h2}`\n\n"
                "Historical sources from commit `deadbeefdeadbeef` (unresolvable revision):\n"
                f"- `{p_h4}`\n\n"
                f"Building on commit `{initial_sha}`, current active owners:\n"
                f"- `{p_h3}`\n\n"
                f"Continuing from the foundation in commit `{initial_sha}`, current active owners:\n"
                f"- `{p_h4}`\n",
                encoding="utf-8",
            )
            out_errs = verify_changed_markdown_citations(root, ("docs/designs/historical-outside.md",))
            self.assertEqual(len(out_errs), 6, out_errs)
            self.assertTrue(any(":14:" in e and p_h3 in e for e in out_errs), out_errs)
            self.assertTrue(any(":18:" in e and p_h1 in e for e in out_errs), out_errs)
            self.assertTrue(any(":21:" in e and p_h2 in e for e in out_errs), out_errs)
            self.assertTrue(any(":24:" in e and p_h4 in e for e in out_errs), out_errs)
            self.assertTrue(any(":27:" in e and p_h3 in e for e in out_errs), out_errs)
            self.assertTrue(any(":30:" in e and p_h4 in e for e in out_errs), out_errs)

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
            bloated.write_text("# Bloated\n" + ("word " * 14000) + "\n", encoding="utf-8")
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
            router = BanditRouter(cfg.arms)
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

    def test_subtractive_retry_mandate_truth_probes_and_reviewer_deletion_bias(self) -> None:
        from factory.config import PoolConfig
        from factory.spec import validate_acceptance_spec
        from factory.worker import filter_and_frame_prior_rejection, write_worker_brief

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = FactoryConfig(
                state_db_path=root / "f.sqlite3",
                worktrees_root=root / "wts",
                score_gaps_dir=root / "gaps",
                runs_dir=root / "runs",
                pools={"codex": PoolConfig("codex")},
            )
            store = FactoryStore(cfg.state_db_path)
            try:
                store.upsert_item("eng-sub", "Engine subtractive test", pipeline_stage="design")
                spec = validate_acceptance_spec(
                    "\n".join(
                        [
                            "item: eng-sub",
                            "melody_class: architectural_design",
                            "allowed_languages: docs",
                            "## Outcome",
                            "Single-channel operator submission over operator.sock.",
                            "Embedded SQLite truth driver with WAL and backup.",
                            "Score-owned static route and header lowering.",
                            "## Non-goals",
                            "- Never keep `controller.k3` or parallel spool queues.",
                            "- Never add `.rs` files under `open/control/`.",
                            "- Never invent pre-launch state migrations.",
                            "## Sketch",
                            "```score",
                            "release Prod for App {",
                            "  use { Sqlite, LocalServer }",
                            "}",
                            "```",
                        ]
                    )
                )
                store.attach_spec(spec)
                row = store.get_item("eng-sub")
                assert row is not None

                prior_reject = {
                    "verdict": "reject",
                    "stage": "design_review",
                    "spec_sha256": spec.spec_sha256,
                    "rejection_reason": "bug",
                    "notes": "Parallel spool/ file queue races with operator.sock on self-update.",
                }
                framed = filter_and_frame_prior_rejection(row, prior_reject)
                assert framed is not None
                self.assertIn("Subtractive-first repair rule:", framed)
                self.assertIn("DELETING that redundant mechanism", framed)
                self.assertIn("1-second local truth probe", framed)

                brief = write_worker_brief(
                    config=cfg,
                    run_id="run-eng-sub-r2",
                    row=row,
                    worker_packet="role: architect_design\n",
                    worktree_path=root / "wts" / "eng-sub",
                    branch_name="factory/eng-sub",
                    prior_review=prior_reject,
                ).read_text(encoding="utf-8")
                self.assertIn("Move 5 (1-second local truth probes & subtractive cut before commit)", brief)
                self.assertIn("Subtractive-first repair rule:", brief)

                rev_prompt = build_cold_review_prompt(
                    item=row,
                    claude_md_text="# CLAUDE",
                    diff_stat="docs/designs/eng-sub.md | 80 +++",
                    unified_diff="+## Design",
                    review_stage="design_review",
                )
                self.assertIn("Subtractive fix rule:", rev_prompt)
                self.assertIn("MUST recommend DELETING that mechanism", rev_prompt)

                # Verify docs-only design item transitions directly to ready_to_land upon dual design_review pass
                from factory.bandit import PoolQuotaSnapshot
                from factory.dispatcher import Dispatcher
                disp = Dispatcher(cfg, store)
                r = disp.dispatch_one(
                    "eng-sub",
                    base_sha="a" * 40,
                    quotas={"codex": PoolQuotaSnapshot("codex", 90.0, 4.0)},
                    launcher=lambda *_: (9101, 9101),
                )
                next_st = disp.complete_run(
                    r.run_id,
                    exit_code=0,
                    branch_ref="factory/eng-sub",
                    head_sha="b" * 40,
                    completed_design_text="# Clean Approved Design",
                    design_approved_by="pre-screened:claude+codex:fable+astra",
                )
                self.assertEqual(next_st, "ready_to_land")
                updated = store.get_item("eng-sub")
                assert updated is not None
                self.assertEqual(updated.status, "ready_to_land")
                self.assertEqual(updated.head_sha, "b" * 40)

                # Lock #2: hold_landing pauses auto-landing at ready_to_land without bypassing Factory
                store.set_item_hold_landing("eng-sub", True)
                held_out = disp.land_ready_batch(merge_and_gate_fn=lambda _rows: (0, "c" * 40, [], 0, 0))
                self.assertFalse(held_out.landed)
                self.assertEqual(store.get_item("eng-sub").status, "ready_to_land")
                store.set_item_hold_landing("eng-sub", False)
                released_out = disp.land_ready_batch(merge_and_gate_fn=lambda _rows: (0, "c" * 40, [], 0, 0))
                self.assertTrue(released_out.landed)
                self.assertEqual(store.get_item("eng-sub").status, "landed")

                # Lock #3: factory_landing_receipts round-trip
                store.record_landing_receipt(
                    candidate_sha="c" * 40,
                    tree_sha="d" * 40,
                    base_sha="a" * 40,
                    items=["eng-sub"],
                )
                self.assertTrue(
                    store.has_landing_receipt(candidate_sha="c" * 40, tree_sha="d" * 40, base_sha="a" * 40)
                )
                self.assertFalse(
                    store.has_landing_receipt(candidate_sha="e" * 40, tree_sha="d" * 40, base_sha="a" * 40)
                )

                # Lock #1: /tmp shadow store and unrecorded CLI run_id are mechanically blocked
                shadow_store = FactoryStore(root / "shadow_tmp.sqlite3")
                try:
                    with self.assertRaisesRegex(RuntimeError, "Factory bypass blocked"):
                        review_completed_run(
                            config=cfg,
                            store=shadow_store,
                            run_id="fake-run",
                            item=updated,
                            base_sha="a" * 40,
                            head_sha="b" * 40,
                            worktree_path=root,
                            worker_pool="agy",
                        )
                finally:
                    shadow_store.close()

                from dataclasses import replace
                cfg_with_rev = replace(cfg, reviewer_commands={"codex": ("rev-codex",)})
                with self.assertRaisesRegex(RuntimeError, "Factory bypass blocked"):
                    review_completed_run(
                        config=cfg_with_rev,
                        store=store,
                        run_id="unrecorded-adhoc-run",
                        item=updated,
                        base_sha="a" * 40,
                        head_sha="b" * 40,
                        worktree_path=root,
                        worker_pool="agy",
                    )
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
