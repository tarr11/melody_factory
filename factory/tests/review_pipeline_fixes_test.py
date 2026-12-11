"""Regression tests for the 4 Factory review/routing pipeline fixes."""

from __future__ import annotations

import tempfile
from pathlib import Path
import unittest

from factory.bandit import BanditRouter, PoolQuotaSnapshot
from factory.config import FactoryConfig, PoolConfig
from factory.dispatcher import Dispatcher
from factory.reviewer import select_cross_vendor_reviewer
from factory.spec import validate_acceptance_spec
from factory.state import FactoryStore
from factory.worker import filter_and_frame_prior_rejection, write_worker_brief


class ReviewPipelineFixesTests(unittest.TestCase):
    def _make_cfg_and_store(self, root: Path) -> tuple[FactoryConfig, FactoryStore]:
        cfg = FactoryConfig(
            state_db_path=root / "factory.sqlite3",
            worktrees_root=root / "wts",
            score_gaps_dir=root / "gaps",
            repo_root=root,
            runs_dir=root / "runs",
            fetch_origin_on_worktree_setup=False,
            pools={
                "codex": PoolConfig("codex"),
                "claude": PoolConfig("claude"),
                "agy": PoolConfig("agy"),
            },
            reviewer_commands={
                "codex": ("rev-codex", "{model}", "{effort}"),
                "claude": ("rev-claude", "{model}", "{effort}"),
                "agy": ("rev-agy", "{model}", "{effort}"),
            },
        )
        return cfg, FactoryStore(cfg.state_db_path)

    def test_diagnosis_note_persists_across_round1_rejection_until_stage_pass(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, store = self._make_cfg_and_store(Path(tmp))
            try:
                store.upsert_item("eng-v0", "Engine design", pipeline_stage="design", requires_spec=False)
                store.update_item_state(
                    "eng-v0",
                    status="queued",
                    diagnosis_note="Drop R6-85.43 and never reuse melody-control-plane.",
                )
                disp = Dispatcher(cfg, store)
                quotas = {
                    "codex": PoolQuotaSnapshot("codex", 90.0, 4.0),
                    "claude": PoolQuotaSnapshot("claude", 90.0, 4.0),
                    "agy": PoolQuotaSnapshot("agy", 90.0, 4.0),
                }

                # Round 1 starts -> diagnosis_note stays intact during run AND after Round 1 rejection
                r1 = disp.dispatch_one("eng-v0", base_sha="a" * 40, quotas=quotas, launcher=lambda *_: (8101, 8101))
                self.assertIn("Drop R6-85.43", store.get_item("eng-v0").diagnosis_note or "")
                disp.complete_run(r1.run_id, exit_code=1, failure_signature="review_reject:bug")
                row_after_r1 = store.get_item("eng-v0")
                assert row_after_r1 is not None
                self.assertIn("Drop R6-85.43", row_after_r1.diagnosis_note or "")

                # Round 2 brief still receives ## Prior Diagnosis / Feedback!
                brief_r2 = write_worker_brief(
                    config=cfg,
                    run_id="run-eng-v0-r2",
                    row=row_after_r1,
                    worker_packet="role: architect_design\n",
                    worktree_path=cfg.worktrees_root / "eng-v0",
                    branch_name="factory/eng-v0",
                ).read_text(encoding="utf-8")
                self.assertIn("## Prior Diagnosis / Feedback", brief_r2)
                self.assertIn("Drop R6-85.43", brief_r2)

                # Round 2 succeeds -> attach_design(reset_for_build=True) clears diagnosis_note cleanly!
                r2 = disp.dispatch_one("eng-v0", base_sha="a" * 40, quotas=quotas, launcher=lambda *_: (8102, 8102))
                disp.complete_run(
                    r2.run_id,
                    exit_code=0,
                    head_sha="b" * 40,
                    completed_design_text="# Clean Design",
                    design_approved_by="claude:fable",
                )
                self.assertIsNone(store.get_item("eng-v0").diagnosis_note)
            finally:
                store.close()

    def test_reviewer_selection_preserves_cross_vendor_eligibility_on_round2(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, store = self._make_cfg_and_store(Path(tmp))
            try:
                router = BanditRouter(cfg.arms, explore_rate=0.0)
                quotas = {
                    "codex": PoolQuotaSnapshot("codex", 90.0, 4.0),
                    "claude": PoolQuotaSnapshot("claude", 90.0, 4.0),
                    "agy": PoolQuotaSnapshot("agy", 90.0, 4.0),
                }
                # Retry routing must remain cross-vendor without forcing one model tier.
                picked = select_cross_vendor_reviewer(
                    cfg,
                    worker_pool="codex",
                    router=router,
                    quotas=quotas,
                    review_stage="design_review",
                    round_number=2,
                )
                assert picked is not None
                pool, model, _cli, effort, _argv = picked
                self.assertNotEqual(pool, "codex")
                self.assertTrue(any(a.task_class == "design_review" and (a.pool, a.model, a.effort) == (pool, model, effort) for a in cfg.arms))
            finally:
                store.close()

    def test_reviewer_bandit_penalizes_superseded_design_and_gate_failed_approvals(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, store = self._make_cfg_and_store(Path(tmp))
            try:
                # 1. Design rubber-stamp that gets superseded -> 0 passes, 1 failure!
                store.upsert_item("d-bad", "Bad design", pipeline_stage="design")
                ev_id = store.add_inbox_event(
                    category="needs_you",
                    item="d-bad",
                    summary="Approve Design for d-bad",
                    detail="# Bad",
                    now=1000.0,
                )
                store.record_review(
                    run_id="r-d-bad",
                    item="d-bad",
                    stage="design_review",
                    reviewer_pool="agy",
                    reviewer_model="carbon",
                    reviewer_effort="high",
                    spec_sha256="1" * 64,
                    diff_sha256="2" * 64,
                    verdict="approve",
                    rejection_reason="none",
                    notes="looks fine",
                    duration_sec=120.0,
                    now=1000.0,
                )
                store.resolve_inbox_event(ev_id, "superseded_by_plan_legacy_cleanup", now=1100.0)

                # 2. Design approval accepted by Doug -> 1 pass, 0 failures!
                store.upsert_item("d-good", "Good design", pipeline_stage="design")
                ev_ok = store.add_inbox_event(
                    category="needs_you",
                    item="d-good",
                    summary="Approve Design for d-good",
                    detail="# Good",
                    now=2000.0,
                )
                store.record_review(
                    run_id="r-d-good",
                    item="d-good",
                    stage="design_review",
                    reviewer_pool="claude",
                    reviewer_model="fable",
                    reviewer_effort="xhigh",
                    spec_sha256="3" * 64,
                    diff_sha256="4" * 64,
                    verdict="approve",
                    rejection_reason="none",
                    notes="verified",
                    duration_sec=180.0,
                    now=2000.0,
                )
                store.resolve_inbox_event(ev_ok, "approved:Doug", now=2100.0)

                stats = {
                    (s["melody_class"], s["pool"], s["model"], s["effort"]): s
                    for s in store.query_live_arm_stats()
                }
                self.assertEqual(stats[("design_review", "agy", "carbon", "high")]["passes"], 0)
                self.assertEqual(stats[("design_review", "agy", "carbon", "high")]["failures"], 1)
                self.assertEqual(stats[("design_review", "claude", "fable", "xhigh")]["passes"], 1)
                self.assertEqual(stats[("design_review", "claude", "fable", "xhigh")]["failures"], 0)
            finally:
                store.close()

    def test_prior_rejection_filters_stale_spec_and_false_premise_nongoal_demands(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _cfg, store = self._make_cfg_and_store(Path(tmp))
            try:
                store.upsert_item("eng-v0", "Engine v0", pipeline_stage="design")
                spec = validate_acceptance_spec(
                    "\n".join(
                        [
                            "item: eng-v0",
                            "melody_class: architectural_design",
                            "allowed_languages: docs",
                            "## Outcome",
                            "Design clean engine interface v0.",
                            "Cover JsonFiles, Tsv, and Sqlite targets.",
                            "Define unified K8s-style Score release operator.",
                            "## Non-goals",
                            "- Never keep `controller.k3` or keep dropped `R6-85.43` K3 replay tuning.",
                            "- Never reuse `melody-control-plane` or write V11 migration code.",
                            "- Never add `.rs` files under `open/control/`.",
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
                row = store.get_item("eng-v0")
                assert row is not None

                # Stale spec_sha256 rejection is completely ignored
                stale = {
                    "verdict": "reject",
                    "stage": "design_review",
                    "spec_sha256": "0" * 64,
                    "rejection_reason": "bug",
                    "notes": "Old spec complaint.",
                }
                self.assertIsNone(filter_and_frame_prior_rejection(row, stale))

                # Same spec_sha256 with mixed valid finding + false-premise demand to keep R6-85.43
                mixed = {
                    "verdict": "reject",
                    "stage": "design_review",
                    "spec_sha256": spec.spec_sha256,
                    "rejection_reason": "bug",
                    "notes": (
                        "Lines 83-87 define no separately sealed Bootstrap binding. "
                        "Line 136 also drops R6-85.43, which delivery.md still requires for cold startup."
                    ),
                }
                framed = filter_and_frame_prior_rejection(row, mixed)
                assert framed is not None
                self.assertIn("Sanity-check rule:", framed)
                self.assertIn("Lines 83-87 define no separately sealed Bootstrap binding.", framed)
                self.assertIn("Factory Sanity Filter — DO NOT OBEY", framed)
            finally:
                store.close()

    def test_shared_memory_design_worker_laws_and_deduplicated_reviewer_stdin(self) -> None:
        from dataclasses import replace
        from factory.reviewer import build_cold_review_prompt, should_pipe_prompt_on_stdin

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mem_dir = root / "memory"
            mem_dir.mkdir()
            (mem_dir / "README.md").write_text("# Shared notes\n", encoding="utf-8")
            (mem_dir / "MEMORY.md").write_text("- [Pre-launch](pre-launch.md) — launching fresh\n", encoding="utf-8")

            cfg, store = self._make_cfg_and_store(root)
            cfg = replace(cfg, shared_memory_dir=mem_dir)
            try:
                store.upsert_item("d-mem", "Clean operator design", pipeline_stage="design", requires_spec=False)
                row = store.get_item("d-mem")
                assert row is not None

                brief = write_worker_brief(
                    config=cfg,
                    run_id="run-d-mem",
                    row=row,
                    worker_packet="role: architect_design\n",
                    worktree_path=root / "wts" / "d-mem",
                    branch_name="factory/d-mem",
                ).read_text(encoding="utf-8")
                self.assertIn(str(mem_dir / "MEMORY.md"), brief)
                self.assertIn("Move 1 (Multiply by N and RTT)", brief)
                self.assertIn("Move 2 (Interleave 2 concurrent callers + 1 crash)", brief)
                self.assertIn("Move 3 (Collapse duplicate representations)", brief)

                rev_prompt = build_cold_review_prompt(
                    item=row,
                    claude_md_text="# CLAUDE",
                    diff_stat="docs/designs/d-mem.md | 120 +++",
                    unified_diff="+" + ("x" * 410_000),
                    review_stage="design_review",
                    shared_memory_dir=mem_dir,
                    memory_index_text=(mem_dir / "MEMORY.md").read_text(encoding="utf-8"),
                    worktree_path=root / "wts" / "d-mem",
                    changed_paths=("docs/designs/d-mem.md",),
                )
                self.assertIn("BEGIN SHARED MEMORY INDEX (MEMORY.MD)", rev_prompt)
                self.assertIn("Pre-launch", rev_prompt)
                self.assertIn("YOU MUST READ THE FULL CHANGED FILES DIRECTLY IN", rev_prompt)

                # Verify claude/agy (-p ... {prompt_path}) use DEVNULL stdin, while codex (-) uses stdin!
                self.assertFalse(
                    should_pipe_prompt_on_stdin(("claude", "-p", "Read {prompt_path} and output JSON"))
                )
                self.assertTrue(
                    should_pipe_prompt_on_stdin(("codex", "exec", "-C", "{worktree}", "-"))
                )
            finally:
                store.close()



    def test_deleted_unclassified_legacy_extensions_allowed_while_additions_rejected(self) -> None:
        from factory.spec import check_diff_against_sealed_languages

        # Pure deletion of legacy .h/.cpp/.c files alongside Rust cleanup passes
        reason_del, errs_del = check_diff_against_sealed_languages(
            ["open/melody-ffi/src/lib.rs", "open/melody-ffi/include/melody.h", "open/melody-ffi/cpp/demo.cpp"],
            ("rust",),
            deleted_paths={"open/melody-ffi/src/lib.rs", "open/melody-ffi/include/melody.h", "open/melody-ffi/cpp/demo.cpp"},
        )
        self.assertIsNone(reason_del, errs_del)
        self.assertEqual(errs_del, [])

        # Adding or editing an unclassified .h/.cpp/.c file still fails closed!
        reason_edit, errs_edit = check_diff_against_sealed_languages(
            ["open/melody-ffi/include/melody.h"],
            ("rust", "python", "shell", "web", "docs", "score", "sql"),
            deleted_paths=set(),
        )
        self.assertEqual(reason_edit, "language_violation")
        self.assertEqual(len(errs_edit), 1)

        # Deleting a classified file outside sealed_allowed_languages still fails closed!
        reason_py, errs_py = check_diff_against_sealed_languages(
            ["open/melody-ffi/python/melody.py"],
            ("rust",),
            deleted_paths={"open/melody-ffi/python/melody.py"},
        )
        self.assertEqual(reason_py, "language_violation")
        self.assertEqual(len(errs_py), 1)


if __name__ == "__main__":
    unittest.main()
