"""Chair withdrawals are scoped to sealed authority and preserve rejected work."""

import json
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from factory.bandit import RoutingChoice
from factory.chair import SupersededRuling, current_repair_directives, parse_chair_json, reconsider_ruling
from factory.config import FactoryConfig, PoolConfig
from factory.dispatcher import Dispatcher
from factory.reviewer import review_completed_run
from factory.spec import validate_acceptance_spec
from factory.state import FactoryStore
from factory.tests.chair_test import _init_repo, _spec_text


class ChairSupersessionTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.config = FactoryConfig(
            state_db_path=self.root / "state.db", runs_dir=self.root / "runs",
            repo_root=self.root / "repo", worktrees_root=self.root / "worktrees",
            score_gaps_dir=self.root / "gaps", fetch_origin_on_worktree_setup=False,
            pools={"codex": PoolConfig("codex")}, worker_commands={"codex": ("worker", "{brief_path}")},
        )
        self.store = FactoryStore(self.config.state_db_path)
        self.addCleanup(self.store.close)
        self.row = self.add_item("eng")
        self.upheld = [
            {"finding": "Obsolete correspondence guarantee", "directive": "Retain correspondence checks"},
            {"finding": "Required operator boundary", "directive": "Keep the specified release boundary"},
        ]

    def add_item(self, item):
        self.store.upsert_item(item, item, pipeline_stage="design", task_class="architectural_design")
        self.store.attach_spec(validate_acceptance_spec(_spec_text().replace("item: eng", f"item: {item}"),
                                                       approved_by="Doug"))
        return self.store.get_item(item)

    def ruling(self, row=None, *, stage="design_review", now=10, spec_sha=None, supersedes=None):
        row = row or self.row
        return self.store.record_chair_ruling(
            run_id=f"ruling-{row.item}-{now}", item=row.item, stage=stage, spec_sha256=spec_sha or row.spec_sha256,
            chair_pool="codex", chair_model="chair",
            final_verdict="approve" if supersedes else "reject", rejection_reason="none" if supersedes else "bug",
            upheld=[] if supersedes else self.upheld, out_of_bounds=[], supersedes=supersedes,
            escalate_question=None, escalate_recommendation=None, chair_summary="Ruling", duration_sec=0, now=now,
        )

    def review(self, *, run_id="ruling-eng-10", stage="design_review", verdict="reject"):
        self.store.record_review(
            run_id=run_id, item="eng", stage=stage, spec_sha256=self.row.spec_sha256,
            reviewer_pool="codex", reviewer_model="reviewer", diff_sha256="d" * 64, verdict=verdict,
            rejection_reason="none" if verdict == "approve" else "bug", notes="Previous review",
            duration_sec=0, now=11,
        )

    @staticmethod
    def withdrawal(ruling_id, index=None):
        return SupersededRuling(ruling_id, "Counterexample to the guarantee", "Verify the sealed boundary", index).to_dict()

    def test_parse_optional_null_object_and_list(self):
        def parse(**payload):
            return parse_chair_json(json.dumps(payload), chair_pool="codex", chair_model="chair")

        self.assertEqual(parse(upheld=self.upheld).supersedes, ())
        self.assertEqual(parse(upheld=self.upheld, supersedes=None).supersedes, ())
        self.assertEqual(parse(upheld=self.upheld, supersedes=[]).supersedes, ())
        raw = dict(self.withdrawal(12, 0), replacement_contract=None)
        decision = parse(supersedes=raw)
        self.assertEqual(decision.final_verdict, "approve")
        self.assertEqual(decision.supersedes, (SupersededRuling(12, raw["reason"], "", 0),))
        self.assertEqual(len(parse(supersedes=[raw, self.withdrawal(13)]).supersedes), 2)
        for invalid in (None, 0, -1, True, "12"):
            with self.subTest(ruling_id=invalid), self.assertRaisesRegex(ValueError, "ruling_id"):
                parse(supersedes=dict(raw, ruling_id=invalid))
        with self.assertRaisesRegex(ValueError, "finding_index"):
            parse(supersedes=dict(raw, finding_index=-1))
        with self.assertRaisesRegex(ValueError, "reason"):
            parse(supersedes=dict(raw, reason=" "))

    def test_legacy_migration_defaults_to_empty_and_reopens(self):
        ruling = self.ruling()
        self.store._conn.execute("ALTER TABLE chair_rulings DROP COLUMN supersedes_json")
        for _ in range(2):
            reopened = FactoryStore(self.config.state_db_path)
            try:
                self.assertEqual(reopened.list_chair_rulings(ruling_id=ruling)[0]["supersedes"], [])
            finally:
                reopened.close()

    def test_active_supersessions_use_each_ancestor_spec_and_validate_targets(self):
        target = self.add_item("flat-target")
        child = self.add_item("child")
        foreign = self.add_item("foreign")
        event = self.store.add_inbox_event(category="test", item=target.item, summary="Split", detail="Fixture")
        with self.store._conn as conn:
            conn.execute("INSERT INTO retrospective_splits(parent, retro_id, spec_sha) VALUES ('eng', 'retro', ?)",
                         (self.row.spec_sha256,))
            for position, row in enumerate((target, child), 1):
                conn.execute("INSERT INTO retrospective_slices VALUES (?, 'eng', ?, ?, '[]')",
                             (row.item, position, row.spec_sha256))
            conn.execute("INSERT INTO flat_split_plans VALUES ('flat-target', ?, '{}', '{}')", (event,))
            conn.execute("INSERT INTO flat_split_patches VALUES ('child', 'flat-target', 1)")

        parent_ruling = self.ruling()
        target_ruling = self.ruling(target)
        child_ruling = self.ruling(child)
        foreign_ruling = self.ruling(foreign)
        future_ruling = self.ruling(child, now=40)
        parent_withdrawal = self.ruling(now=20, supersedes=[self.withdrawal(parent_ruling, 0)])
        target_withdrawal = self.ruling(target, now=21, supersedes=[self.withdrawal(target_ruling)])
        child_withdrawal = self.ruling(child, now=22, supersedes=[
            self.withdrawal(child_ruling), self.withdrawal(foreign_ruling), self.withdrawal(future_ruling),
            self.withdrawal(child_ruling, 99),
        ])
        self.ruling(foreign, now=23, supersedes=[self.withdrawal(child_ruling)])
        self.ruling(now=24, spec_sha=child.spec_sha256, supersedes=[self.withdrawal(parent_ruling)])
        self.ruling(child, now=25, spec_sha=self.row.spec_sha256, supersedes=[self.withdrawal(child_ruling)])

        active = self.store.active_supersessions(child.item, spec_sha256=child.spec_sha256)
        self.assertEqual({s["superseding_ruling_id"] for s in active},
                         {parent_withdrawal, target_withdrawal, child_withdrawal})
        self.assertEqual({s["ruling_id"] for s in active}, {parent_ruling, target_ruling, child_ruling})
        self.assertEqual(len(active), 3)
        self.assertIn(dict(self.withdrawal(parent_ruling, 0), stage="design_review", created_at=20,
                           superseding_ruling_id=parent_withdrawal), active)
        self.store.attach_spec(validate_acceptance_spec(_spec_text().replace("seven-method", "eight-method"),
                                                       approved_by="Doug"))
        active = self.store.active_supersessions(child.item, spec_sha256=child.spec_sha256)
        self.assertEqual({s["superseding_ruling_id"] for s in active}, {target_withdrawal, child_withdrawal})

    def test_directives_keep_original_indices_and_drop_withdrawn_obligations(self):
        ruling = self.ruling()
        self.review()
        self.ruling(now=20, supersedes=[self.withdrawal(ruling, 0)])
        directives = current_repair_directives(self.store, self.row)
        payload = json.loads(directives.split("```json\n", 1)[1].split("\n```", 1)[0])
        self.assertEqual(payload["upheld"], [self.upheld[1]])
        self.assertEqual(payload["finding_indices"], [1])
        self.assertNotIn(self.upheld[0]["directive"], directives)

        self.ruling(now=30, supersedes=[self.withdrawal(ruling)])
        notice = current_repair_directives(self.store, self.row)
        self.assertIn("Prior Repair Directives Withdrawn", notice)
        self.assertIn("Verify the sealed boundary", notice)
        self.assertNotIn(self.upheld[1]["directive"], notice)

    def test_reconsideration_persists_withdrawal_without_changing_approval(self):
        ruling = self.ruling()
        foreign = self.ruling(self.add_item("foreign"))
        self.review()
        before = self.store.get_item(self.row.item)

        def chair(prompt, row):
            self.assertEqual(row, before)
            self.assertIn("seven-method trait", prompt)
            self.assertIn(f"Ruling #{ruling}", prompt)
            self.assertIn('"finding_index": 0', prompt)
            self.assertIn("Trace demonstrates bounded release without correspondence.", prompt)
            return json.dumps({"supersedes": self.withdrawal(ruling, 0)})

        args = dict(config=self.config, store=self.store, item="eng", finding_index=0,
                    challenge_evidence="Trace demonstrates bounded release without correspondence.",
                    challenger_role="Facilitator", chair_fn=chair, now=20)
        with self.assertRaisesRegex(ValueError, "Unknown Chair ruling"):
            reconsider_ruling(**args, ruling_id=foreign)
        with self.assertRaisesRegex(ValueError, "only the challenged"):
            reconsider_ruling(**(args | {"chair_fn": lambda *_: json.dumps({"supersedes": self.withdrawal(ruling)})}),
                              ruling_id=ruling)
        decision = reconsider_ruling(**args, ruling_id=ruling)
        self.assertEqual(decision.supersedes[0].to_dict(), self.withdrawal(ruling, 0))
        self.assertEqual(self.store.list_chair_rulings(item="eng")[0]["supersedes"], [self.withdrawal(ruling, 0)])
        self.assertEqual(self.store.active_supersessions("eng", spec_sha256=self.row.spec_sha256)[0]["ruling_id"], ruling)
        self.assertEqual(self.store.get_item("eng"), before)
        self.assertNotIn(self.upheld[0]["directive"], current_repair_directives(self.store, before))

    def test_review_passes_context_to_both_roles_and_persists_the_chair_withdrawal(self):
        repo, base, head = _init_repo(self.root)
        ruling = self.ruling()
        self.ruling(now=20, supersedes=[self.withdrawal(ruling, 0)])

        def reviewer(prompt, *_):
            self.assertIn("Superseded Chair Rulings", prompt)
            self.assertIn("Verify the sealed boundary", prompt)
            return json.dumps({"verdict": "reject", "rejection_reason": "bug", "notes": "Unproven boundary",
                               "multiply_n_and_rtt_flaws": [], "concurrency_and_crash_bugs": ["Unproven boundary"],
                               "redundant_layers_or_stepping_stones": [], "spec_or_thesis_conflicts": []})

        def chair(prompt, _):
            self.assertIn("Superseded Chair Rulings", prompt)
            self.assertIn(f"Ruling #{ruling} (eng, design_review)", prompt)
            self.assertIn('"finding_index": 1', prompt)
            return json.dumps({"upheld": [self.upheld[1]], "supersedes": [self.withdrawal(ruling, 1)]})

        outcome = review_completed_run(
            config=self.config, store=self.store, run_id="new-review", item=self.row, base_sha=base,
            head_sha=head, worktree_path=repo, worker_pool="codex", review_stage="design_review",
            reviewer_fn=reviewer, chair_fn=chair, now=30,
        )
        self.assertFalse(outcome.approved)
        self.assertEqual(self.store.list_chair_rulings(run_id="new-review")[0]["supersedes"],
                         [self.withdrawal(ruling, 1)])

    def test_dispatch_only_resets_failed_same_stage_runs_with_newer_matching_supersession(self):
        repo, base, head = _init_repo(self.root)
        dispatcher = Dispatcher(self.config, self.store, read_proc_ticks=lambda _: None, is_pgid_alive=lambda _: False)
        routing = RoutingChoice(next(a for a in self.config.arms if a.pool == "codex"), "test")

        def git(*args, cwd=repo):
            return subprocess.check_output(["git", *args], cwd=cwd, text=True, stderr=subprocess.PIPE).strip()

        cases = [
            ("design", "design", "failed", "design_review", 20, "reject", True),
            ("design", "build", "failed", "diff_review", 20, "reject", False),
            ("design", "design", "succeeded", "design_review", 20, "approve", False),
            ("design", "design", "failed", "design_review", 20, "approve", False),
            ("design", "design", "failed", "diff_review", 20, "reject", False),
            ("design", "design", "failed", "design_review", 10, "reject", False),
        ]
        for i, (prior_stage, stage, status, review_stage, when, verdict, reset) in enumerate(cases):
            with self.subTest(case=cases[i]):
                self.store.upsert_item("eng", "Engine", pipeline_stage=stage)
                row = self.store.get_item("eng")
                slug = f"eng-{i}"
                wt = self.config.worktrees_root / slug
                git("worktree", "add", "-b", f"factory/{slug}", str(wt), head)
                prior_id = f"prior-{i}"
                ts = 100 * i
                self.store.record_run_start(
                    run_id=prior_id, item="eng", worktree_slug=slug, round_number=1,
                    arm_key=routing.arm.arm_key, pid=987650, pgid=987650, stage=prior_stage, now=ts + 10,
                )
                self.store.finish_run_record(prior_id, status=status, exit_code=int(status == "failed"),
                                             head_sha=head, now=ts + 12)
                self.review(run_id=prior_id, verdict=verdict)
                ruling = self.ruling(now=ts + 5, stage=review_stage)
                self.ruling(now=ts + when, stage=review_stage, supersedes=[self.withdrawal(ruling, 0)])

                with patch("factory.dispatcher.launch_in_session", return_value=SimpleNamespace(pid=987654)):
                    run = dispatcher._launch_worker(row, routing, {}, base, slug, 2, "packet", None, None, ts + 30)
                ref = f"refs/factory/recovery/{head}"
                brief = (self.config.effective_runs_dir / run.run_id / "brief.md").read_text()
                self.assertIn("Superseded Chair Rulings", brief)
                self.assertEqual(git("rev-parse", "HEAD", cwd=wt), base if reset else head)
                self.assertEqual(ref in brief, reset)
                self.assertEqual("Clean-Base Rebuild" in brief, reset)
                if reset:
                    self.assertEqual(git("rev-parse", ref), head)
                    git("update-ref", "-d", ref)
                else:
                    self.assertEqual(git("for-each-ref", ref), "")
