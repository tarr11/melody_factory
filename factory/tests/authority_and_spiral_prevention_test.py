"""Behavioral replay tests for authority provenance, supersession reconciliation, Chair holds, and scoped guidance."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from factory.authority import (
    effective_ruling_findings,
    format_originating_authority_context,
    resolve_item_authority,
)
from factory.chair import (
    format_prior_chair_rulings_context,
    parse_chair_json,
    reconsider_ruling,
)
from factory.config import FactoryConfig, PoolConfig
from factory.flat_split import (
    _pins,
    _plan_choices,
    completion_context,
    install_slices,
    patch_context,
    validate_install,
)
from factory.retrospective import format_active_guidance, upsert_synthesized_guidance
from factory.retrospective_split import COMPLETION_HOLD, execute_split_item
from factory.reviewed_handoffs import digest
from factory.spec import validate_acceptance_spec
from factory.state import FactoryStore
from factory.worker import _pause_unchanged_rejected_patch


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()


def _init_repo(root: Path) -> tuple[Path, str, str]:
    repo = root / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "master")
    (repo / "src").mkdir()
    (repo / "src" / "lib.rs").write_text("pub fn v() -> u32 { 1 }\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@e.invalid", "commit", "-q", "-m", "base")
    base = _git(repo, "rev-parse", "HEAD")
    (repo / "src" / "lib.rs").write_text("pub fn v() -> u32 { 2 }\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@e.invalid", "commit", "-q", "-m", "cand")
    head = _git(repo, "rev-parse", "HEAD")
    return repo, base, head


def _spec(item: str, outcome: str, sketch: str, acceptance: str, non_goals: str = "None.") -> str:
    return (
        f"item: {item}\n"
        "allowed_languages: rust\n"
        f"Outcome: {outcome}\n"
        f"Non-goals: {non_goals}\n"
        f"Sketch: {sketch}\n"
        f"Acceptance: {acceptance}\n"
    )


class AuthorityAndSpiralPreventionTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo, self.base, self.head = _init_repo(self.root)
        self.db_path = self.root / "factory.sqlite3"
        self.cfg = FactoryConfig(
            state_db_path=self.db_path,
            worktrees_root=self.root / "wt",
            score_gaps_dir=self.root / "gaps",
            repo_root=self.repo,
            runs_dir=self.root / "runs",
            pools={"codex": PoolConfig("codex")},
        )
        self.store = FactoryStore(self.db_path)
        self.addCleanup(self.store.close)

    def _add_sealed(
        self,
        item: str,
        spec_text: str,
        *,
        task_class: str = "single_module_rust",
        approved_by: str = "Owner",
    ) -> str:
        self.store.upsert_item(item, item, task_class=task_class)
        parsed = validate_acceptance_spec(spec_text, approved_by=approved_by)
        self.store.attach_spec(parsed)
        return parsed.spec_sha256

    def _setup_flat_target(self, outer_id: str, slice_id: str, upheld_findings: list[dict[str, str]]):
        outer_sha = self._add_sealed(
            outer_id,
            _spec(
                outer_id,
                "Enforce bounded SQLite activation and admitted write limits.",
                "Validate keys on activation and admitted writes.",
                "Oversized writes refuse without proportional allocation.",
            ),
        )
        slice_sha = self._add_sealed(
            slice_id,
            _spec(
                slice_id,
                "Implement SQLite checked row bounds.",
                "Bound checked reads and writes on SQLite.",
                "All checked bounds pass focused tests.",
            ),
            approved_by="retro-split:retro-outer",
        )
        with self.store._conn as conn:
            conn.execute(
                "UPDATE work_items SET requires_landed_dependencies=1 WHERE item=?",
                (slice_id,),
            )
            conn.execute(
                "INSERT INTO retrospective_splits(parent, retro_id, spec_sha) VALUES (?, ?, ?)",
                (outer_id, "retro-outer", outer_sha),
            )
            conn.execute(
                "INSERT INTO retrospective_slices(item, parent, position, spec_sha, depends_on_json) VALUES (?, ?, 1, ?, '[]')",
                (slice_id, outer_id, slice_sha),
            )
        self.store.update_item_state(outer_id, status="paused_escalated", park_reason=COMPLETION_HOLD, now=9.0)
        run_id = f"run-{slice_id}-r1"
        self.store.record_run_start(
            run_id=run_id, item=slice_id, worktree_slug=slice_id, round_number=1,
            arm_key="single_module_rust:neon:xhigh:agy", pid=111, pgid=111, base_sha=self.base, now=10.0,
        )
        self.store.finish_run_record(
            run_id, status="failed", exit_code=1, failure_class="review_reject:bug", head_sha=self.head, now=15.0,
        )
        review_id = self.store.record_review(
            run_id=run_id, item=slice_id, stage="diff_review", spec_sha256=slice_sha,
            reviewer_pool="codex", reviewer_model="astra", diff_sha256="a" * 64,
            verdict="reject", rejection_reason="bug", notes="Rejected findings",
            duration_sec=1.0, review_base_sha=self.base, review_head_sha=self.head, now=16.0,
        )
        ruling_id = self.store.record_chair_ruling(
            run_id=run_id, item=slice_id, stage="diff_review", spec_sha256=slice_sha,
            chair_pool="codex", chair_model="astra", final_verdict="reject", rejection_reason="bug",
            upheld=upheld_findings, out_of_bounds=[], escalate_question=None,
            escalate_recommendation=None, chair_summary="Three allocation defects", duration_sec=1.0, now=17.0,
        )
        self.store.update_item_state(slice_id, status="paused_diagnosis", head_sha=self.head, now=18.0)
        event_id = self.store.add_inbox_event(
            category="needs_you", item=slice_id,
            summary="Retrospective stopped retries (split_item): flat replacement needed",
            detail=f"Flat split needed for {slice_id}", now=19.0,
        )
        return outer_sha, slice_sha, run_id, review_id, ruling_id, event_id

    # 1. TeamNotes #322-#353 replay: reconsideration sees originating spec (incl. Sketch) & strict contract rejects bare strings
    def test_teamnotes_322_to_353_originating_authority_and_strict_contract(self) -> None:
        parent_sha = self._add_sealed(
            "MASTER-TEAMNOTES-UPGRADE-KEYS",
            _spec(
                "MASTER-TEAMNOTES-UPGRADE-KEYS",
                "Restore five TeamNotes preview upgrade journeys with issued opaque keys.",
                "Reuse existing creation-time data-key UUID capture and keyed assertions.",
                "All five TeamNotes journeys pass with issued UUIDs.",
            ),
        )
        child_sha = self._add_sealed(
            "master-teamnotes-upgrade-keys-s1-p1",
            _spec(
                "master-teamnotes-upgrade-keys-s1-p1",
                "Establish native TeamNotes HTML5 listing evidence.",
                "Delegate HTML5 script and iframe recognition to libxml2.",
                "Pass synthetic iframe and script decoy regressions.",
            ),
        )
        with self.store._conn as conn:
            conn.execute(
                "INSERT INTO retrospective_splits(parent, retro_id, spec_sha) VALUES (?, ?, ?)",
                ("MASTER-TEAMNOTES-UPGRADE-KEYS", "retro-tn", parent_sha),
            )
            conn.execute(
                "INSERT INTO retrospective_slices(item, parent, position, spec_sha, depends_on_json) VALUES (?, ?, 1, ?, '[]')",
                ("master-teamnotes-upgrade-keys-s1-p1", "MASTER-TEAMNOTES-UPGRADE-KEYS", child_sha),
            )
        rid = self.store.record_chair_ruling(
            run_id="run-p1-r3", item="master-teamnotes-upgrade-keys-s1-p1", stage="diff_review",
            spec_sha256=child_sha, chair_pool="codex", chair_model="astra",
            final_verdict="reject", rejection_reason="bug",
            upheld=[{"finding": "HTML5 script decoy rejected by libxml2 2.9.14", "directive": "Handle HTML5 script escape"}],
            out_of_bounds=[], escalate_question=None, escalate_recommendation=None,
            chair_summary="HTML5 script decoy", duration_sec=1.0, now=10.0,
        )

        captured_prompts: list[str] = []

        def chair_fn(prompt: str, _row) -> str:
            captured_prompts.append(prompt)
            return json.dumps({
                "upheld": [],
                "out_of_bounds": [],
                "supersedes": [{
                    "ruling_id": rid,
                    "finding_index": 0,
                    "reason": "Originating TeamNotes spec only requires reusing existing UUID capture; HTML5 script decoy parsing exceeds approved authority.",
                    "replacement_contract": "Verify swapped UUID, missing row, and missing category on rendered TeamNotes output.",
                }],
                "summary": "Withdrew derived HTML5 conformance requirement against originating TeamNotes spec.",
            })

        dec = reconsider_ruling(
            config=self.cfg, store=self.store, item="master-teamnotes-upgrade-keys-s1-p1",
            ruling_id=rid, finding_index=0, challenger_role="worker",
            challenge_evidence="Ubuntu 24.04 ships HTML 4.01 libxml2 2.9.14 without HTML_PARSE_HTML5.",
            chair_fn=chair_fn, now=20.0,
        )
        self.assertEqual(dec.final_verdict, "approve")
        self.assertEqual(len(captured_prompts), 1)
        # Originating spec including Sketch MUST be visible during child reconsideration
        self.assertIn("Originating Approved Spec (`MASTER-TEAMNOTES-UPGRADE-KEYS`", captured_prompts[0])
        self.assertIn("Reuse existing creation-time data-key UUID capture", captured_prompts[0])
        # Strict contract rejects bare-string upheld findings and accepts structured fields
        with self.assertRaisesRegex(ValueError, "structured objects"):
            parse_chair_json(json.dumps({"upheld": ["bare string defect"]}), chair_pool="c", chair_model="m", strict_contract=True)
        structured = parse_chair_json(
            json.dumps({
                "upheld": [{
                    "finding": "Swapped UUID passes",
                    "directive": "Assert exact issued UUID",
                    "criterion_ref": "Originating Sketch",
                    "failure_evidence": "Swapping note1/note2 UUIDs still exited 0",
                    "source_finding_ids": ["R1-1"],
                }]
            }),
            chair_pool="c", chair_model="m", strict_contract=True,
        )
        self.assertEqual(structured.upheld[0].criterion_ref, "Originating Sketch")
        self.assertEqual(structured.upheld[0].source_finding_ids, ("R1-1",))

    # 2. SQLite #312 -> #315 replay: withdrawn live-injection stays withdrawn through flat split
    def test_sqlite_312_to_315_withdrawal_survives_flat_split(self) -> None:
        upheld = [
            {"finding": "Live external 16 MiB key injection causes seek allocation", "directive": "Block live external seek allocation"},
            {"finding": "Call args collected into Vec before size check", "directive": "Check encoded size before arg collection"},
            {"finding": "build_row_write copies oversized row before frame limit", "directive": "Check frame bound before row copy"},
        ]
        _, slice_sha, _, review_id, ruling_id, event_id = self._setup_flat_target("stage2-checked-rows", "stage2-checked-rows-S3", upheld)
        # Ruling #315 supersedes #312[0] (live external injection) while keeping [1] and [2]
        self.store.record_chair_ruling(
            run_id="chair-reconsider-315", item="stage2-checked-rows-S3", stage="diff_review",
            spec_sha256=slice_sha, chair_pool="codex", chair_model="astra",
            final_verdict="approve", rejection_reason="none", upheld=[], out_of_bounds=[],
            supersedes=[{
                "ruling_id": ruling_id, "finding_index": 0,
                "reason": "Withdraw live external tamper injection during exclusive custody",
                "replacement_contract": "Retain bounded activation and admitted write checks",
            }],
            escalate_question=None, escalate_recommendation=None,
            chair_summary="Superseded live external injection", duration_sec=1.0, now=25.0,
        )
        pins = _pins(self.store, "stage2-checked-rows-S3", event_id, review_id, ruling_id)
        self.assertEqual(pins["active_findings"], [2, 3])
        patches = [
            {
                "item": "s3-p1", "title": "Bound call args",
                "spec_text": _spec("s3-p1", "Check call size before arg collection.", "Update driver", "Tests pass"),
                "scope": {"changed_paths": ["src/lib.rs"], "owners": ["src/lib.rs"], "callers": [], "tests": ["t1"], "estimated_diff_chars": 500},
                "findings": [2],
            },
            {
                "item": "s3-p2", "title": "Bound build_row_write",
                "spec_text": _spec("s3-p2", "Check frame bound before row copy.", "Update driver", "Tests pass"),
                "scope": {"changed_paths": ["src/lib.rs"], "owners": ["src/lib.rs"], "callers": [], "tests": ["t2"], "estimated_diff_chars": 500},
                "findings": [3],
            },
        ]
        # Covering surviving [2, 3] succeeds; referencing withdrawn [1] is rejected
        _plan_choices(patches, pins)
        bad_patches = [dict(patches[0], findings=[1, 2]), patches[1]]
        with self.assertRaises(ValueError):
            _plan_choices(bad_patches, pins)

        payload = {
            "pins": pins,
            "base": self.base,
            "final_tests": [{"package": "drv", "harness": "lib", "name": "t1"}],
            "author": ["codex", "astra"],
            "patches": patches,
        }
        review = {"verdict": "approve", "receipt": digest(payload), "notes": "Approved covering surviving findings 2 and 3."}
        validate_install(self.store, payload, review)
        execute_split_item(
            self.store,
            "stage2-checked-rows-S3",
            install_slices(payload["patches"]),
            retro_id=f"flat-plan-{event_id}",
            source_event=event_id,
            rejected_head=pins["rejected_head"],
            require_scope=True,
            _flat_receipt=(payload, review),
        )

        p1_ctx = patch_context(self.store, "s3-p1")
        comp_ctx = completion_context(self.store, "stage2-checked-rows-S3")
        self.assertNotIn("Live external 16 MiB key injection", p1_ctx)
        self.assertNotIn("Live external 16 MiB key injection", comp_ctx)
        self.assertIn("Check encoded size before arg collection", p1_ctx)
        self.assertIn("Check frame bound before row copy", comp_ctx)
        # Non-cycle plan does NOT emit unconditional import-cycle audit demand
        self.assertNotIn("Audit production imports and dependency edges", comp_ctx)

    # 3. Checked rows #343 -> #346 replay: prior ruling formatting strips withdrawn findings while preserving surviving indices
    def test_checked_rows_prior_rulings_strip_withdrawn_and_preserve_sensitivity_finding(self) -> None:
        sha = self._add_sealed(
            "stage2-checked-rows-S3-S3",
            _spec("stage2-checked-rows-S3-S3", "Enforce retained tombstone sensitivity.", "Update JsonFiles", "Tests pass"),
        )
        r343 = self.store.record_chair_ruling(
            run_id="run-r6", item="stage2-checked-rows-S3-S3", stage="diff_review", spec_sha256=sha,
            chair_pool="codex", chair_model="astra", final_verdict="reject", rejection_reason="bug",
            upheld=[
                {"finding": "Consolidate repeated test fixture builders", "directive": "Deduplicate fixture builders"},
                {"finding": "Raw Delete erases retained checked tombstone sensitivity", "directive": "Preserve retained sensitivity"},
            ],
            out_of_bounds=[], escalate_question=None, escalate_recommendation=None,
            chair_summary="Mixed findings", duration_sec=1.0, now=10.0,
        )
        self.store.record_chair_ruling(
            run_id="chair-reconsider-style", item="stage2-checked-rows-S3-S3", stage="diff_review", spec_sha256=sha,
            chair_pool="codex", chair_model="astra", final_verdict="approve", rejection_reason="none",
            upheld=[], out_of_bounds=[],
            supersedes=[{"ruling_id": r343, "finding_index": 0, "reason": "Test-fixture consolidation is out of bounds"}],
            escalate_question=None, escalate_recommendation=None,
            chair_summary="Withdrew test-style finding", duration_sec=1.0, now=15.0,
        )
        rulings = self.store.list_chair_rulings(item="stage2-checked-rows-S3-S3")
        sups = self.store.active_supersessions("stage2-checked-rows-S3-S3", spec_sha256=sha)
        rendered = format_prior_chair_rulings_context(rulings, sups)
        self.assertNotIn("Consolidate repeated test fixture builders", rendered)
        self.assertIn("Raw Delete erases retained checked tombstone sensitivity", rendered)
        self.assertIn('"finding_index": 1', rendered)

    # 4. Partial supersession during flat planning invalidates stale plan before install
    def test_partial_supersession_blocks_stale_flat_plan_install(self) -> None:
        upheld = [
            {"finding": "Finding A", "directive": "Fix A"},
            {"finding": "Finding B (will be withdrawn)", "directive": "Fix B"},
            {"finding": "Finding C", "directive": "Fix C"},
        ]
        _, slice_sha, _, review_id, ruling_id, event_id = self._setup_flat_target("outer-x", "slice-x", upheld)
        stale_pins = _pins(self.store, "slice-x", event_id, review_id, ruling_id)
        patches = [
            {
                "item": "slice-x-p1", "title": "Fix A and B",
                "spec_text": _spec("slice-x-p1", "Fix A and B", "Code", "Tests"),
                "scope": {"changed_paths": ["src/lib.rs"], "owners": ["src/lib.rs"], "callers": [], "tests": ["t1"], "estimated_diff_chars": 300},
                "findings": [1, 2],
            },
            {
                "item": "slice-x-p2", "title": "Fix C",
                "spec_text": _spec("slice-x-p2", "Fix C", "Code", "Tests"),
                "scope": {"changed_paths": ["src/lib.rs"], "owners": ["src/lib.rs"], "callers": [], "tests": ["t2"], "estimated_diff_chars": 300},
                "findings": [3],
            },
        ]
        stale_payload = {
            "pins": stale_pins,
            "base": self.base,
            "final_tests": [{"package": "drv", "harness": "lib", "name": "t1"}],
            "author": ["codex", "astra"],
            "patches": patches,
        }
        stale_review = {"verdict": "approve", "receipt": digest(stale_payload), "notes": "Approved stale plan."}

        # Supersede finding 2 (index 1) BEFORE stale plan installs
        self.store.record_chair_ruling(
            run_id="chair-reconsider-midplan", item="slice-x", stage="diff_review", spec_sha256=slice_sha,
            chair_pool="codex", chair_model="astra", final_verdict="approve", rejection_reason="none",
            upheld=[], out_of_bounds=[],
            supersedes=[{"ruling_id": ruling_id, "finding_index": 1, "reason": "Withdrawn mid-planning"}],
            escalate_question=None, escalate_recommendation=None,
            chair_summary="Withdrew finding B", duration_sec=1.0, now=30.0,
        )
        with self.assertRaisesRegex(ValueError, "evidence changed during review"):
            validate_install(self.store, stale_payload, stale_review)

    # 5. Chair-directed hold: atomic hold persisted; no worker retry, reviewer_error, or approval
    def test_chair_directed_hold_pauses_cleanly_without_reviewer_error_or_approval(self) -> None:
        sha = self._add_sealed(
            "held-item",
            _spec("held-item", "Verify derived contract.", "Use native tool.", "Pass tests."),
        )
        run1 = "run-held-r1"
        self.store.record_run_start(
            run_id=run1, item="held-item", worktree_slug="held-item", round_number=1,
            arm_key="single_module_rust:neon:xhigh:agy", pid=200, pgid=200, base_sha=self.base, now=10.0,
        )
        self.store.finish_run_record(run1, status="failed", exit_code=1, failure_class="review_reject:bug", head_sha=self.head, now=12.0)
        self.store.record_review(
            run_id=run1, item="held-item", stage="diff_review", spec_sha256=sha,
            reviewer_pool="codex", reviewer_model="astra", diff_sha256="b" * 64,
            verdict="reject", rejection_reason="bug", notes="Infeasible tool constraint", duration_sec=1.0, now=13.0,
        )
        rid = self.store.record_chair_ruling(
            run_id=run1, item="held-item", stage="diff_review", spec_sha256=sha,
            chair_pool="codex", chair_model="astra", final_verdict="reject", rejection_reason="bug",
            upheld=[{"finding": "Needs HTML5 on libxml2 2.9.14", "directive": "Use native HTML5"}],
            out_of_bounds=[], escalate_question=None, escalate_recommendation=None,
            chair_summary="Rejected", duration_sec=1.0, now=14.0,
        )
        # Worker r2 starts, submits challenge to Chair reconsideration, Chair orders structured hold
        run2 = "run-held-r2"
        self.store.record_run_start(
            run_id=run2, item="held-item", worktree_slug="held-item", round_number=2,
            arm_key="single_module_rust:astra:xhigh:codex", pid=201, pgid=201, base_sha=self.base, now=20.0,
        )
        self.store.update_item_state("held-item", status="running", now=20.0)

        dec = reconsider_ruling(
            config=self.cfg, store=self.store, item="held-item", ruling_id=rid, finding_index=0,
            challenger_role="worker", challenge_evidence="Runner ships libxml2 2.9.14 only.",
            chair_fn=lambda *_: json.dumps({
                "upheld": [], "out_of_bounds": [],
                "hold": {
                    "reason": "Derived HTML5 contract is infeasible on Ubuntu 24.04 libxml2 2.9.14",
                    "blocking_authority": "Child P1 seal vs Ubuntu 24.04 libxml2",
                    "next_action": "Amend child spec or revert to originating UUID check",
                },
                "summary": "Hold pending contract reconsideration",
            }),
            now=25.0,
        )
        self.assertEqual(dec.final_verdict, "hold")
        self.assertEqual(self.store.get_item("held-item").status, "paused_diagnosis")
        self.assertIn("[Chair Hold #", self.store.get_item("held-item").diagnosis_note)

        # When r2 exits cleanly with unchanged patch, worker handler honors the Chair hold instead of reviewer_error
        run2_row = dict(self.store.get_run(run2))
        outcome = _pause_unchanged_rejected_patch(
            self.store, run2_row, self.store.get_item("held-item"), "diff_review", "b" * 64, now=26.0,
        )
        self.assertEqual(outcome, "paused_diagnosis")
        finished = self.store.get_run(run2)
        self.assertEqual(finished["status"], "stopped")
        self.assertEqual(finished["failure_class"], "chair_hold")
        self.assertIsNone(self.store.landing_review(self.store.get_item("held-item")))

    # 6. Unrelated worker dispatch excludes TeamNotes HTML guidance and cancelled-only rules
    def test_unrelated_worker_dispatch_excludes_teamnotes_html_guidance(self) -> None:
        self._add_sealed(
            "stage2-checked-rows-S3-S3-P3",
            _spec("stage2-checked-rows-S3-S3-P3", "Implement JsonFiles checked row reads.", "Update filesystem/store.rs", "JsonFiles tests pass"),
        )
        self._add_sealed(
            "MASTER-TEAMNOTES-NEW",
            _spec("MASTER-TEAMNOTES-NEW", "Update TeamNotes HTML preview journey.", "Update preview_web_journey.rs", "TeamNotes tests pass"),
        )
        upsert_synthesized_guidance(
            self.store,
            [
                {
                    "pattern_key": "html_assertions_count_inert_descendants",
                    "target_role": "worker",
                    "rule_text": "Pair genuine and inert HTML controls and delegate markup parsing to native libxml2.",
                },
                {
                    "pattern_key": "keep_focused_cargo_filters",
                    "target_role": "worker",
                    "rule_text": "Always run focused cargo test filters matching the sealed acceptance criteria.",
                },
            ],
            retro_id="retro-tn-1",
            now=10.0,
        )
        jsonfiles_row = self.store.get_item("stage2-checked-rows-S3-S3-P3")
        teamnotes_row = self.store.get_item("MASTER-TEAMNOTES-NEW")
        jf_guidance = format_active_guidance(self.store, "worker", item_row=jsonfiles_row)
        tn_guidance = format_active_guidance(self.store, "worker", item_row=teamnotes_row)

        self.assertNotIn("html_assertions_count_inert_descendants", jf_guidance)
        self.assertIn("keep_focused_cargo_filters", jf_guidance)
        self.assertIn("html_assertions_count_inert_descendants", tn_guidance)

        # Guidance backed solely by cancelled items is excluded even on matching items
        self.store.upsert_item("cancelled-tn", "Cancelled TeamNotes slice")
        self.store.update_item_state("cancelled-tn", status="cancelled", now=10.0)
        with self.store._conn as conn:
            conn.execute(
                "INSERT INTO retrospectives(retro_id,run_id,item,round_number,failure_class,root_cause_class,"
                "pattern_key,timeline_json,local_rationality,whys_json,recurrence_count,prior_retro_ids_json,"
                "disposition,disposition_note,actions_json,synthesized_guidance_json,facilitator_pool,"
                "facilitator_model,status,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                ("retro-tn-1", "run-cancelled-1", "cancelled-tn", 1, "review_reject:bug", "item_code",
                 "html_assertions_count_inert_descendants", '["t"]', "local context", '["w1","w2","w3"]', 0, "[]",
                 "item_fix", "Fix it", '[{"category":"mitigation","owner":"worker","description":"fix"}]',
                 "[]", "codex", "astra", "concluded", 10.0),
            )
        tn_after_cancel = format_active_guidance(self.store, "worker", item_row=teamnotes_row)
        self.assertNotIn("html_assertions_count_inert_descendants", tn_after_cancel)


if __name__ == "__main__":
    unittest.main()
