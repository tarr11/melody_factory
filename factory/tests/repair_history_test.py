"""Shared read-only repair history for the Steward, Facilitator and flat planning."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from factory.config import FactoryConfig
from factory.repair_history import (
    RECONSIDERATION_QUESTION, _ancestors, _seal, build_repair_history_context, measure_footprint,
    originating_sections,
)
from factory.retrospective import run_retrospective_for_run
from factory.spec import validate_acceptance_spec
from factory.state import FactoryStore
from factory.steward import StewardIncident, build_steward_prompt

PARENT_SPEC = """item: engine-parent
allowed_languages: rust, python
Outcome: Ship a linter engine with a stable public interface.
  - In open/control/foo.rs: keep the existing entry point.
Define Public Engine Interface v0: one entry point, one report type.
Non-goals: No AST diff engine.
  - Do not touch open/control/bar.rs: it is owned elsewhere.
Sketch: melody lint path/to/app.score
```
# not a heading inside a fence
Acceptance: fenced text is not a section header
```
Acceptance: The engine reports every rule violation.
Report correspondence v1: each finding maps to one source span.
  - In open/control/foo.rs: the report type is public.
Final line of acceptance.
"""

CHILD_SPEC = """item: engine-child
allowed_languages: rust
Outcome: Implement the report type.
Non-goals: Changing the entry point.
Sketch: cargo test report
Acceptance: Report spans are exact.
"""


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()


def _commit(repo: Path, files: dict[str, str], message: str) -> str:
    for name, content in files.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


class RepairHistoryTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        _git(self.repo, "init", "-q", "-b", "master")
        self.base = _commit(self.repo, {"src/lib.rs": "fn a() {}\n"}, "base")
        self.store = FactoryStore(self.root / "factory.sqlite3")
        self.addCleanup(self.store.close)
        self.cfg = FactoryConfig(repo_root=self.repo, state_db_path=self.root / "factory.sqlite3",
                                 worktrees_root=self.root / "wt", score_gaps_dir=self.root / "gaps")
        for item, spec in (("engine-parent", PARENT_SPEC), ("engine-child", CHILD_SPEC)):
            self.store.upsert_item(item, item, now=1)
            self.store.attach_spec(validate_acceptance_spec(spec, approved_by="Owner"), now=1)
        self.parent_seal = self.store.get_item("engine-parent").spec_sha256
        self.store._conn.execute("INSERT INTO retrospective_splits(parent, retro_id, spec_sha) VALUES (?,?,?)",
                                 ("engine-parent", "retro-split-1", self.parent_seal))
        self.store._conn.execute(
            "INSERT INTO retrospective_slices(item, parent, position, spec_sha, depends_on_json) VALUES (?,?,?,?,?)",
            ("engine-child", "engine-parent", 0, self.store.get_item("engine-child").spec_sha256, "[]"))
        self.store._conn.commit()

    def ruling(self, run_id, findings, *, now, seal=None, item="engine-child", supersedes=None, verdict="reject"):
        return self.store.record_chair_ruling(
            run_id=run_id, item=item, stage="diff_review",
            spec_sha256=seal or self.store.get_item(item).spec_sha256, chair_pool="codex", chair_model="sol",
            final_verdict=verdict, rejection_reason="bug",
            upheld=[{"finding": f, "directive": "Fix it."} for f in findings], out_of_bounds=[],
            escalate_question=None, escalate_recommendation=None, chair_summary=f"summary {run_id}",
            duration_sec=1, supersedes=supersedes, now=now,
        )

    def run_record(self, run_id, base, head, *, item="engine-child", now=10.0):
        self.store.record_run_start(run_id=run_id, item=item, worktree_slug=item, round_number=2,
                                    arm_key="standard:astra:high:codex", pid=1, pgid=1, base_sha=base, now=now)
        self.store.finish_run_record(run_id, status="failed", exit_code=1, failure_class="review_reject:bug",
                                     head_sha=head, now=now + 1)

    def history(self) -> str:
        return build_repair_history_context(self.repo, self.store, self.store.get_item("engine-child"))

    def test_parent_sections_keep_prose_with_colons(self) -> None:
        sections = originating_sections(PARENT_SPEC)
        self.assertEqual(list(sections), ["outcome", "non-goals", "acceptance"])
        self.assertIn("Define Public Engine Interface v0: one entry point, one report type.", sections["outcome"])
        self.assertIn("In open/control/foo.rs: keep the existing entry point.", sections["outcome"])
        self.assertIn("Do not touch open/control/bar.rs: it is owned elsewhere.", sections["non-goals"])
        self.assertEqual(sections["acceptance"].splitlines(), [
            "The engine reports every rule violation.",
            "Report correspondence v1: each finding maps to one source span.",
            "  - In open/control/foo.rs: the report type is public.",
            "Final line of acceptance.",
        ])
        markdown = originating_sections("## Outcome\nA plain line: b\n## Acceptance criteria\nDone when: x\n# Notes\nignored\n")
        self.assertEqual(markdown, {"outcome": "A plain line: b", "acceptance": "Done when: x"})
        history = self.history()
        self.assertIn("engine-parent (originating parent", history)
        self.assertIn("Final line of acceptance.", history)
        self.assertIn("No AST diff engine.", history)
        self.assertIn("Split by retrospective retro-split-1", history)

    def test_rulings_report_current_authority_without_false_resolution(self) -> None:
        first = self.ruling("cand-1", ["Spans drift.", "Report lacks rule id.", "Entry point renamed."], now=10)
        # Two withdrawals of the same finding: the newest one governs.
        self.ruling("chair-reconsider-aaa", [], now=11, supersedes=[
            {"ruling_id": first, "finding_index": 1, "reason": "older withdrawal reason"}])
        self.ruling("chair-reconsider-bbb", [], now=12, supersedes=[
            {"ruling_id": first, "finding_index": 1, "reason": "newest withdrawal reason",
             "replacement_contract": "Rule ids are optional."}])
        stale = self.ruling("cand-old-seal", ["Earlier-seal finding."], now=5, seal="e" * 64)
        second = self.ruling("cand-2", ["Spans drift.", "Report type is private."], now=20)
        history = self.history()
        self.assertIn(f"[1] WITHDRAWN by ruling #{first + 2}: newest withdrawal reason Replacement contract: "
                      "Rule ids are optional.", history)
        self.assertNotIn("older withdrawal reason Replacement", history)
        self.assertIn("[0] ACTIVE. Finding: Spans drift.", history)
        self.assertIn("[2] ACTIVE. Finding: Entry point renamed.", history)
        stale_block = history.split(f"Ruling #{stale} ")[1].split("- Ruling #")[0]
        self.assertIn("EARLIER SEAL (non-current)", stale_block)
        self.assertNotIn("ACTIVE", stale_block)
        # The reconsiderations are not candidate reviews and never appear in the finding trajectory.
        self.assertIn(f"Ruling #{first} -> #{second} (diff_review): resolved #{first} findings [1, 2], "
                      f"newly introduced #{second} findings [1], repeated #{second} findings [0].", history)
        self.assertNotIn(f"-> #{first + 1}", history)
        self.assertNotIn(f"-> #{first + 2}", history)

    def test_footprint_trajectory_is_descriptive_for_large_and_unresolvable_runs(self) -> None:
        head = _commit(self.repo, {"src/lib.rs": "fn a() {}\nfn b() {}\nfn c() {}\n",
                                   "tests/report_test.rs": "#[test]\nfn t() {}\n"}, "small")
        big = "x" * 99 + "\n"
        large = _commit(self.repo, {"src/engine.rs": big * 4500}, "large")
        raw = subprocess.run(["git", "-C", str(self.repo), "diff", "--no-renames", self.base, head, "--"],
                             check=True, capture_output=True).stdout.decode()
        self.assertEqual(measure_footprint(self.repo, self.base, head),
                         {"files": 2, "prod_add": 2, "prod_del": 0, "test_add": 2, "test_del": 0, "raw_chars": len(raw)})
        self.assertIsNone(measure_footprint(self.repo, "f" * 40, head))
        self.assertIsNone(measure_footprint(self.repo, "HEAD", head))
        self.run_record("small", self.base, head, now=10)
        self.run_record("huge", head, large, now=20)
        self.run_record("lost", "f" * 40, "e" * 40, now=30)
        self.run_record("unpinned", "", "", now=40)
        history = self.history()
        self.assertIn("Run small (engine-child r2)", history)
        self.assertIn(f"2 files, production +2/-0 LOC, test/doc +2/-0 LOC, {len(raw):,} raw diff chars", history)
        huge = measure_footprint(self.repo, head, large)
        self.assertGreater(huge["raw_chars"], 400_000)
        self.assertIn(f"production +4500/-0 LOC, test/doc +0/-0 LOC, {huge['raw_chars']:,} raw diff chars", history)
        self.assertIn("Run lost (engine-child r2): footprint unavailable", history)
        self.assertIn("Run unpinned (engine-child r2): footprint unavailable", history)
        self.assertIn("no size limit applies", history)
        for refusal in ("exceeds", "too large", "rejected for size", "must shrink"):
            self.assertNotIn(refusal, history)

    def test_retrospectives_keep_pattern_key_separate_from_obligation_refs(self) -> None:
        self.run_record("cand-1", self.base, self.base)
        ruling = self.ruling("cand-1", ["Spans drift.", "Report lacks rule id."], now=12)
        self.store._conn.execute(
            "INSERT INTO retrospectives(retro_id, run_id, item, round_number, failure_class, root_cause_class, "
            "pattern_key, timeline_json, local_rationality, whys_json, disposition, disposition_note, actions_json, created_at) "
            "VALUES ('retro-a','cand-1','engine-child',2,'review_reject:bug','item_code','span_off_by_one',"
            "'[]','','[]','item_fix','Fix the span arithmetic.','[]',13)")
        self.store._conn.commit()
        self.store.record_steward_action(
            item="engine-child", run_id="cand-1", incident_kind="paused_diagnosis", steward_pool="codex",
            steward_model="sol", steward_effort="high", action="rerun", diagnosis="Span math is off.", fix_scope="Fix spans.",
            duration_sec=1, now=14)
        history = self.history()
        self.assertIn("pattern_key=span_off_by_one (failure diagnosis)", history)
        self.assertIn(f"Obligation refs (separate from pattern_key): Chair ruling #{ruling} findings [0, 1]", history)
        self.assertIn("Steward rerun on engine-child (paused_diagnosis): diagnosis: Span math is off.", history)

    def test_steward_and_facilitator_receive_history_and_question(self) -> None:
        self.run_record("cand-1", self.base, self.base)
        self.ruling("cand-1", ["Spans drift."], now=12)
        row = self.store.get_item("engine-child")
        steward = build_steward_prompt(config=self.cfg, store=self.store, row=row, worktree_path=self.repo,
                                       incident=StewardIncident("paused_diagnosis", row.item, "cand-1", "stuck"))
        seen: list[str] = []

        def invoke(_cfg, _store, prompt, _run, **_kw):
            seen.append(prompt)
            return json.dumps({
                "timeline": ["t"], "local_rationality": "The worker prompt lacked the parent acceptance, so span math looked local.", "whys": ["a", "b", "c"],
                "root_cause_class": "item_code", "pattern_key": "span_drift", "disposition": "item_fix",
                "disposition_note": "Repair spans.",
                "actions": [{"category": "mitigation", "owner": "worker", "description": "Fix spans."}],
            }), "codex", "astra"

        run_retrospective_for_run(self.cfg, self.store, self.store.get_run("cand-1"), invoke=invoke)
        for role, prompt in (("steward", steward), ("facilitator", seen[0])):
            with self.subTest(role=role):
                self.assertIn("## Repair History for engine-child", prompt)
                self.assertIn("Final line of acceptance.", prompt)
                self.assertIn("[0] ACTIVE. Finding: Spans drift.", prompt)
                self.assertGreaterEqual(prompt.count(RECONSIDERATION_QUESTION), 2)
        self.assertIn("`pattern_key` names the reusable failure diagnosis only", seen[0])
        fleet = self.store.get_item("engine-child")
        fleet_prompt = build_steward_prompt(
            config=self.cfg, store=self.store, row=fleet.__class__(**{**fleet.__dict__, "item": "_fleet"}),
            worktree_path=self.repo, incident=StewardIncident("wall_limit_churn", "_fleet", None, "churn"))
        self.assertNotIn("## Repair History for", fleet_prompt)

    def test_redaction_spares_sealed_acceptance(self) -> None:
        self.ruling("cand-1", ["derived_checker.py misses imports."], now=12)
        history = build_repair_history_context(
            self.repo, self.store, self.store.get_item("engine-child"),
            redact=lambda text: text.replace("derived_checker.py", "[retired]").replace("Report", "[retired]"))
        self.assertNotIn("derived_checker.py", history)
        self.assertIn("Report correspondence v1: each finding maps to one source span.", history)

    def flat_patch_chain(self) -> tuple[str, str, str]:
        """`outer -> slice -> patch`, where the outer name sorts before its slice's name."""
        outer, slice_, patch = "compiler-layer-extraction", "compiler-layer-extraction-s2", "terminal-audit"
        specs = {
            outer: "Outcome: Extract the compiler layer.\nNon-goals: No new syntax.\nSketch: cargo test\n"
                   "Acceptance: The outer layer obligation holds.\n",
            slice_: "Outcome: Move the second layer.\nNon-goals: No renames.\nSketch: cargo test\n"
                    "Acceptance: The slice obligation holds.\n",
            patch: "Outcome: Audit terminals.\nNon-goals: No parser work.\nSketch: cargo test\n"
                   "Acceptance: The patch obligation holds.\n",
        }
        for item, body in specs.items():
            self.store.upsert_item(item, item, now=1)
            self.store.attach_spec(validate_acceptance_spec(f"item: {item}\nallowed_languages: rust\n{body}",
                                                            approved_by="Owner"), now=1)
        seal = {item: self.store.get_item(item).spec_sha256 for item in specs}
        event = self.store.add_inbox_event(category="decision", item=slice_, summary="flat", detail="flat", now=2)
        db = self.store._conn.execute
        db("INSERT INTO retrospective_splits(parent, retro_id, spec_sha) VALUES (?,?,?)", (outer, "retro-outer", seal[outer]))
        for item, position in ((slice_, 1), (patch, 2)):
            # A flat replacement patch is physically parented on the outer item.
            db("INSERT INTO retrospective_slices(item, parent, position, spec_sha, depends_on_json) VALUES (?,?,?,?,?)",
               (item, outer, position, seal[item], "[]"))
        db("INSERT INTO flat_split_plans(item, source_event, payload_json, review_json) VALUES (?,?,?,?)",
           (slice_, event, json.dumps({"pins": {"item": slice_, "review": 7, "ruling": 8, "event": event}}), "{}"))
        db("INSERT INTO flat_split_patches(item, target, position) VALUES (?,?,?)", (patch, slice_, 0))
        self.store._conn.commit()
        return outer, slice_, patch

    def test_flat_replacement_patch_walks_logical_parent_first(self) -> None:
        outer, slice_, patch = self.flat_patch_chain()
        self.assertLess(outer, slice_)
        self.assertEqual(_ancestors(self.store, patch), [slice_, outer])
        self.assertEqual(_ancestors(self.store, slice_), [outer])
        self.assertEqual(_ancestors(self.store, "engine-child"), ["engine-parent"])
        self.assertEqual(_ancestors(self.store, "engine-parent"), [])
        history = build_repair_history_context(self.repo, self.store, self.store.get_item(patch))
        headers = [line for line in history.splitlines() if line.startswith("#### ")]
        self.assertEqual([h.split(" (")[0] for h in headers[:3]], [f"#### {patch}", f"#### {slice_}", f"#### {outer}"])
        self.assertTrue(headers[0].startswith(f"#### {patch} (this item, "))
        self.assertTrue(headers[1].startswith(f"#### {slice_} (intermediate parent, "))
        self.assertTrue(headers[2].startswith(f"#### {outer} (originating parent, "))
        self.assertLess(history.index("The slice obligation holds."), history.index("The outer layer obligation holds."))
        self.assertIn(f"Flat replacement patch of {slice_}: originating review #7, Chair ruling #8", history)

    def test_originating_split_review_findings_surface_original_and_followups(self) -> None:
        outer, slice_, patch = self.flat_patch_chain()
        event = self.store.add_inbox_event(category="decision", item=outer, summary="repair", detail="repair", now=3)
        reviews = []
        for n, notes in enumerate(("Split completion missed the outer contract.", "Follow-up: still missing.")):
            reviews.append(self.store.record_review(
                run_id=f"split-review-{n}", item=outer, reviewer_pool="codex", reviewer_model="sol",
                spec_sha256=self.store.get_item(outer).spec_sha256, diff_sha256="d" * 64, verdict="reject",
                rejection_reason="bug", notes=notes, duration_sec=1, update_item_verdict=False, now=4 + n))
        db = self.store._conn.execute
        db("INSERT INTO split_review_findings(review_id, findings_json) VALUES (?,?)",
           (reviews[0], json.dumps([{"finding": "Outer contract unmet.", "class": "in_scope"}])))
        db("INSERT INTO split_completion_repairs(parent, spec_sha, rejected_head, item, review_id, event_id) "
           "VALUES (?,?,?,?,?,?)", (outer, self.store.get_item(outer).spec_sha256, "a" * 40, slice_, reviews[0], event))
        db("INSERT INTO split_repair_followups(item, review_id, event_id) VALUES (?,?,?)", (slice_, reviews[1], event))
        self.store._conn.commit()
        history = build_repair_history_context(self.repo, self.store, self.store.get_item(patch))
        slice_block = history.split(f"#### {slice_} (intermediate parent")[1].split(f"#### {outer} ")[0]
        self.assertIn(f"Originating split-review finding(s), original review #{reviews[0]} of {outer}: "
                      "Split completion missed the outer contract.", slice_block)
        self.assertIn('Classified findings: [{"finding": "Outer contract unmet.", "class": "in_scope"}]', slice_block)
        self.assertIn(f"Originating split-review finding(s), follow-up review #{reviews[1]} of {outer}: "
                      "Follow-up: still missing.", slice_block)
        self.assertLess(slice_block.index(f"review #{reviews[0]}"), slice_block.index(f"review #{reviews[1]}"))
        self.assertNotIn("Originating split-review finding", history.split(f"#### {slice_} ")[0])

    def test_unsealed_item_does_not_inherit_withdrawals_from_another_seal(self) -> None:
        self.store.upsert_item("loose-item", "loose-item", now=1)
        row = self.store.get_item("loose-item")
        self.assertIsNone(row.spec_sha256)
        identity = hashlib.sha256(b"loose-item").hexdigest()
        self.assertEqual(_seal(row, "loose-item"), identity)
        self.assertEqual(_seal(None, "loose-item"), "")
        target = self.ruling("cand-loose", ["Loose finding."], now=10, item="loose-item", seal=identity)
        self.ruling("chair-reconsider-other", [], now=11, item="loose-item", seal="c" * 64, supersedes=[
            {"ruling_id": target, "finding_index": 0, "reason": "withdrawn under an unrelated seal"}])
        # Unscoped, the unrelated seal's withdrawal would apply; scoped to the Chair identity it does not.
        self.assertTrue(self.store.active_supersessions("loose-item", spec_sha256=None))
        self.assertEqual(self.store.active_supersessions("loose-item", spec_sha256=_seal(row, "loose-item")), [])
        history = build_repair_history_context(self.repo, self.store, row)
        self.assertIn("[0] ACTIVE. Finding: Loose finding.", history)
        self.assertNotIn("WITHDRAWN", history)


if __name__ == "__main__":
    unittest.main()
