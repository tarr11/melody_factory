"""A patch the Chair already rejected cannot be reviewed, approved or landed again unchanged."""

import functools
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from factory.chair import SupersededRuling
from factory.config import FactoryConfig, PoolConfig
from factory.dispatcher import Dispatcher
from factory.reviewer import review_completed_run, review_diff_sha256
from factory.score_gaps import record_supersession
from factory.spec import validate_acceptance_spec
from factory.state import FactoryStore, WorkItemRow
from factory.tests.chair_test import _init_repo, _spec_text
from factory.tests.superseded_gap_recovery_test import Incident
from factory.worker import LandingEligibilityRefusal, build_real_merge_and_gate_fn, poll_and_advance_runs

UPHELD = [
    {"finding": "Failed Status evidence binding is hidden", "directive": "Surface the failed binding"},
    {"finding": "Metadata mutation is unrestricted", "directive": "Restrict metadata mutation"},
]
DIFF = "d" * 64


class RejectedPatchStoreTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.store = FactoryStore(self.root / "state.db")
        self.addCleanup(self.store.close)
        self.store.upsert_item("eng", "Engine", pipeline_stage="build")
        self.store.attach_spec(validate_acceptance_spec(_spec_text(), approved_by="Doug"))
        self.spec = self.store.get_item("eng").spec_sha256

    def reject(self, run_id, *, diff=DIFF, verdict="reject", stage="diff_review", spec=None, now=10, upheld=UPHELD):
        """A review of `run_id`'s patch and the Chair ruling on it."""
        spec = spec or self.spec
        self.store.record_review(
            run_id=run_id, item="eng", stage=stage, spec_sha256=spec, reviewer_pool="codex",
            reviewer_model="reviewer", diff_sha256=diff, verdict="reject", rejection_reason="bug",
            notes="Findings", duration_sec=0, now=now)
        return self.store.record_chair_ruling(
            run_id=run_id, item="eng", stage=stage, spec_sha256=spec, chair_pool="codex", chair_model="chair",
            final_verdict=verdict, rejection_reason="bug" if verdict == "reject" else "none",
            upheld=upheld if verdict == "reject" else [], out_of_bounds=[], escalate_question=None,
            escalate_recommendation=None, chair_summary="Ruling", duration_sec=0, now=now)

    def withdraw(self, ruling_id, index=None, *, now=20):
        return self.store.record_chair_ruling(
            run_id=f"reconsider-{ruling_id}-{index}", item="eng", stage="diff_review", spec_sha256=self.spec,
            chair_pool="codex", chair_model="chair", final_verdict="approve", rejection_reason="none",
            upheld=[], out_of_bounds=[], escalate_question=None, escalate_recommendation=None,
            chair_summary="Withdrawn", duration_sec=0, now=now,
            supersedes=[SupersededRuling(ruling_id, "Counterexample", "", index).to_dict()])

    def outstanding(self, *, diff=DIFF, stage="diff_review", spec=None, run="retry"):
        return self.store.unresolved_chair_rejection(
            "eng", stage=stage, spec_sha256=spec or self.spec, diff_sha256=diff, exclude_run_id=run)

    def test_identical_patch_matches_across_runs_and_ignores_commit_ids(self):
        ruling = self.reject("first")
        # The retry's commit IDs are not part of the identity; only its diff text is.
        found = self.outstanding()
        self.assertEqual((found["ruling_id"], found["run_id"], found["finding_indices"]), (ruling, "first", [0, 1]))
        self.assertEqual(found["upheld"], UPHELD)
        self.assertIsNone(self.outstanding(run="first"), "a run is never blocked by its own ruling")

    def test_only_a_substantive_ruling_on_the_same_item_stage_spec_and_diff_binds(self):
        self.reject("other-diff", diff="e" * 64)
        self.reject("design", stage="design_review")
        self.reject("other-spec", spec="f" * 64)
        self.reject("chair-approved", verdict="approve")
        self.reject("no-findings", upheld=[])
        self.assertIsNone(self.outstanding())
        self.reject("no-ruling-for-this-diff", diff="e" * 64)
        self.assertIsNone(self.outstanding())
        self.assertIsNone(self.outstanding(stage="design_review", diff="e" * 64))
        self.assertIsNotNone(self.outstanding(diff="e" * 64))

    def test_partial_withdrawal_leaves_the_remaining_findings_binding(self):
        ruling = self.reject("first")
        self.withdraw(ruling, 0)
        found = self.outstanding()
        self.assertEqual((found["ruling_id"], found["finding_indices"], found["upheld"]), (ruling, [1], UPHELD[1:]))
        self.withdraw(ruling, 1, now=21)
        self.assertIsNone(self.outstanding())

    def test_whole_ruling_withdrawal_and_invalid_withdrawals(self):
        ruling = self.reject("first")
        self.withdraw(ruling, 99)
        self.assertIsNotNone(self.outstanding(), "an out-of-range finding index withdraws nothing")
        self.store.record_chair_ruling(
            run_id="reconsider-before", item="eng", stage="diff_review", spec_sha256=self.spec, chair_pool="codex",
            chair_model="chair", final_verdict="approve", rejection_reason="none", upheld=[], out_of_bounds=[],
            escalate_question=None, escalate_recommendation=None, chair_summary="Too early", duration_sec=0, now=5,
            supersedes=[SupersededRuling(ruling, "Predates the ruling", "", None).to_dict()])
        self.assertIsNotNone(self.outstanding(), "a withdrawal cannot predate the ruling it withdraws")
        self.withdraw(ruling)
        self.assertIsNone(self.outstanding())

    def test_newest_binding_ruling_is_reported_when_an_older_one_is_withdrawn(self):
        older = self.reject("older", now=10)
        newer = self.reject("newer", now=12)
        self.withdraw(older)
        self.assertEqual(self.outstanding()["ruling_id"], newer)

    def test_verified_supersession_of_the_judged_run_releases_the_patch(self):
        self.store.record_run_start(run_id="first", item="eng", worktree_slug="eng", round_number=1,
                                    arm_key="standard:astra:high:codex", pid=1, pgid=1)
        self.reject("first")
        self.assertIsNotNone(self.outstanding())
        record_supersession(self.store, "first", "superseded_by_landed_prerequisite: test")
        self.assertIsNone(self.outstanding())


class VerifiedPrerequisiteTests(unittest.TestCase):
    def test_landed_prerequisite_that_resolved_the_judged_run_releases_its_patch(self):
        incident = Incident(self)
        incident.route_through_gap()
        store, spec = incident.store, incident.store.get_item("app").spec_sha256
        store.record_review(run_id=incident.failed, item="app", stage="diff_review", spec_sha256=spec,
                            reviewer_pool="codex", reviewer_model="reviewer", diff_sha256=DIFF, verdict="reject",
                            rejection_reason="bug", notes="Findings", duration_sec=0, now=1)
        store.record_chair_ruling(run_id=incident.failed, item="app", stage="diff_review", spec_sha256=spec,
                                  chair_pool="codex", chair_model="chair", final_verdict="reject",
                                  rejection_reason="bug", upheld=UPHELD, out_of_bounds=[], escalate_question=None,
                                  escalate_recommendation=None, chair_summary="Ruling", duration_sec=0, now=1)

        def outstanding():
            return store.unresolved_chair_rejection("app", stage="diff_review", spec_sha256=spec, diff_sha256=DIFF,
                                                    exclude_run_id="retry")
        self.assertIsNotNone(outstanding(), "an unlanded prerequisite changes nothing")
        incident.land_repair()
        incident.reconcile()
        self.assertIsNone(outstanding())


class RejectedPatchFlowTests(unittest.TestCase):
    """Drive the real poll, review application and landing paths on a git fixture."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.repo, self.base, self.head = _init_repo(self.root)
        self.config = FactoryConfig(
            state_db_path=self.root / "state.sqlite3", repo_root=self.repo, worktrees_root=self.root,
            score_gaps_dir=self.root / "gaps", runs_dir=self.root / "runs",
            pools={p: PoolConfig(p) for p in ("codex", "claude")})
        self.store = FactoryStore(self.config.state_db_path)
        self.addCleanup(self.store.close)
        self.store.upsert_item("eng", "Engine", pipeline_stage="design")
        self.store.attach_spec(validate_acceptance_spec(_spec_text(), approved_by="Doug"))
        self.spec = self.store.get_item("eng").spec_sha256
        self.disp = Dispatcher(self.config, self.store, read_proc_ticks=lambda _: None)
        self.reviewed = []
        self.diff = review_diff_sha256(self.repo, self.base, self.head)

    def rejected_earlier(self, run_id="run-old", *, diff=None, now=10):
        self.store.record_review(
            run_id=run_id, item="eng", stage="design_review", spec_sha256=self.spec, reviewer_pool="codex",
            reviewer_model="reviewer", diff_sha256=diff or self.diff, verdict="reject", rejection_reason="bug",
            notes="Findings", duration_sec=0, now=now)
        return self.store.record_chair_ruling(
            run_id=run_id, item="eng", stage="design_review", spec_sha256=self.spec, chair_pool="codex",
            chair_model="chair", final_verdict="reject", rejection_reason="bug", upheld=UPHELD, out_of_bounds=[],
            escalate_question=None, escalate_recommendation=None, chair_summary="Ruling", duration_sec=0, now=now)

    def withdraw(self, ruling_id, index=None):
        return self.store.record_chair_ruling(
            run_id=f"reconsider-{ruling_id}-{index}", item="eng", stage="design_review", spec_sha256=self.spec,
            chair_pool="codex", chair_model="chair", final_verdict="approve", rejection_reason="none", upheld=[],
            out_of_bounds=[], escalate_question=None, escalate_recommendation=None, chair_summary="Withdrawn",
            duration_sec=0, now=20, supersedes=[SupersededRuling(ruling_id, "Counterexample", "", index).to_dict()])

    def finished_worker(self, run_id="run-retry"):
        started = time.time() - 2
        self.store.update_item_state("eng", status="running", round_count=1)
        self.store.record_run_start(
            run_id=run_id, item="eng", worktree_slug="repo", round_number=1, stage="design", pool="codex",
            arm_key="architectural_design:astra:high:codex", pid=999999, pgid=999999, proc_start_ticks=1,
            base_sha=self.base, now=started)
        self.store.acquire_worktree_lock(worktree_slug="repo", item="eng", run_id=run_id, pid=999999,
                                         pgid=999999, proc_start_ticks=1)
        run_dir = self.config.effective_runs_dir / run_id
        run_dir.mkdir(parents=True)
        (run_dir / "exit.json").write_text(json.dumps(dict(exit_code=0, ended_at=started + 1)))

    def reviewer(self, reply, before=None):
        def fn(*_):
            self.reviewed.append(1)
            if before:
                before()
            return reply
        return fn

    def poll(self, reply='{"verdict":"approve","notes":"checked"}', before=None):
        return poll_and_advance_runs(self.disp, reviewer_fn=self.reviewer(reply, before))

    def assert_stopped(self, outcome, ruling_id):
        self.assertEqual(outcome[0]["state"], "paused_diagnosis")
        self.assertEqual(self.reviewed, [], "no reviewer may see an already-rejected patch")
        run = self.store.get_run("run-retry")
        self.assertEqual((run["status"], run["failure_class"]), ("reviewer_error", "unchanged_rejected_patch"))
        item = self.store.get_item("eng")
        self.assertEqual(item.status, "paused_diagnosis")
        self.assertIn(f"#{ruling_id}", item.diagnosis_note)
        self.assertEqual(self.store.list_chair_rulings(ruling_id=ruling_id)[0]["upheld"], UPHELD)
        self.assertEqual(self.store.list_reviews(item="eng", limit=10)[0]["run_id"], "run-old")
        self.assertEqual(self.store._conn.execute("SELECT COUNT(*) FROM worktree_locks").fetchone()[0], 0)

    def test_unchanged_retry_is_stopped_before_review_and_keeps_the_ruling(self):
        ruling = self.rejected_earlier()
        self.finished_worker()
        self.assert_stopped(self.poll(), ruling)

    def test_recommitted_patch_with_new_commit_ids_is_still_unchanged(self):
        ruling = self.rejected_earlier()
        subprocess.run(["git", "-C", str(self.repo), "commit", "--amend", "-m", "restored"], check=True,
                       capture_output=True)
        new_head = subprocess.run(["git", "-C", str(self.repo), "rev-parse", "HEAD"], check=True,
                                  capture_output=True, text=True).stdout.strip()
        self.assertNotEqual(new_head, self.head)
        self.finished_worker()
        self.assert_stopped(self.poll(), ruling)

    def test_partial_withdrawal_still_stops_and_full_withdrawal_reviews_again(self):
        ruling = self.rejected_earlier()
        self.withdraw(ruling, 0)
        self.finished_worker()
        self.assert_stopped(self.poll(), ruling)

    def test_full_withdrawal_lets_the_unchanged_patch_through_to_review(self):
        ruling = self.rejected_earlier()
        self.withdraw(ruling)
        self.finished_worker()
        outcome = self.poll()
        self.assertEqual(self.reviewed, [1])
        self.assertEqual(outcome[0]["state"], "ready_to_land")

    def test_genuinely_changed_candidate_is_reviewed(self):
        self.rejected_earlier()
        (self.repo / "docs" / "designs" / "eng.md").write_text("# Repaired design\n\n| A | B |\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.repo), "commit", "-am", "repair"], check=True, capture_output=True)
        self.assertNotEqual(review_diff_sha256(self.repo, self.base, "HEAD"), self.diff)
        self.finished_worker()
        outcome = self.poll()
        self.assertEqual(self.reviewed, [1])
        self.assertEqual(outcome[0]["state"], "ready_to_land")

    def test_a_ruling_published_during_review_blocks_the_approval(self):
        self.finished_worker()
        ruling = []
        outcome = self.poll(before=lambda: ruling.append(self.rejected_earlier()))
        self.assertEqual(self.reviewed, [1])
        self.assertEqual(outcome[0]["state"], "paused_diagnosis")
        run = self.store.get_run("run-retry")
        self.assertEqual((run["status"], run["failure_class"]), ("reviewer_error", "unchanged_rejected_patch"))
        self.assertEqual([r["run_id"] for r in self.store.list_reviews(item="eng")], ["run-old"])
        self.assertNotEqual(self.store.get_item("eng").status, "ready_to_land")
        self.assertEqual(self.store.list_chair_rulings(ruling_id=ruling[0])[0]["upheld"], UPHELD)


    def poll_with_superseding_chair(self, ruling_id, *indices):
        """The retry's own review: the reviewer rejects, the Chair rules that out and withdraws `indices`."""
        finding = "Unproven boundary"
        reviewer = json.dumps({
            "verdict": "reject", "rejection_reason": "bug", "notes": finding, "multiply_n_and_rtt_flaws": [],
            "concurrency_and_crash_bugs": [finding], "redundant_layers_or_stepping_stones": [],
            "spec_or_thesis_conflicts": []})
        chair = json.dumps({
            "out_of_bounds": [{"topic": "boundary", "finding": finding, "why_out_of_bounds": "Outside the seal"}],
            "supersedes": [SupersededRuling(ruling_id, "Counterexample", "", i).to_dict() for i in indices]})
        # Publish the guard-visible ruling after the pre-review check, as a concurrent Chair would.
        with patch("factory.worker.review_completed_run",
                   functools.partial(review_completed_run, chair_fn=lambda *_: chair)):
            return self.poll(reviewer, before=self.publish_pending)

    def ruling_during_review(self):
        published = []
        self.publish_pending = lambda: published or published.append(self.rejected_earlier())
        # A fresh store assigns the first ruling ID 1, which the Chair reply must name.
        return 1

    def test_a_blocked_approval_publishes_no_partial_supersession(self):
        ruling = self.ruling_during_review()
        self.finished_worker()
        outcome = self.poll_with_superseding_chair(ruling, 0)
        self.assertEqual(outcome[0]["state"], "paused_diagnosis")
        self.assertEqual(self.store.list_chair_rulings(run_id="run-retry"), [])
        self.assertEqual(self.store.active_supersessions("eng", spec_sha256=self.spec), [])
        self.assertEqual([r["run_id"] for r in self.store.list_reviews(item="eng")], ["run-old"])
        self.assertIn("2 finding(s) outstanding", self.store.get_item("eng").diagnosis_note)
        # A later withdrawal of only the other finding cannot combine with the discarded one.
        self.withdraw(ruling, 1)
        found = self.store.unresolved_chair_rejection(
            "eng", stage="design_review", spec_sha256=self.spec, diff_sha256=self.diff, exclude_run_id="next")
        self.assertEqual(found["finding_indices"], [0])

    def test_a_full_supersession_by_the_approving_chair_is_kept(self):
        ruling = self.ruling_during_review()
        self.finished_worker()
        outcome = self.poll_with_superseding_chair(ruling, 0, 1)
        self.assertEqual(outcome[0]["state"], "ready_to_land")
        self.assertEqual(len(self.store.list_chair_rulings(run_id="run-retry")), 1)
        self.assertEqual(
            sorted(e["finding_index"] for e in self.store.active_supersessions("eng", spec_sha256=self.spec)), [0, 1])


class RejectedPatchLandingTests(unittest.TestCase):
    """Landing re-reads the Chair record: at selection and again before the receipt is issued."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.remote, self.repo = self.root / "remote.git", self.root / "repo"
        git = lambda *args, cwd=None: subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True,
                                                    check=True).stdout.strip()
        git("init", "--bare", str(self.remote))
        git("clone", str(self.remote), str(self.repo))
        git("config", "user.email", "f@example.com", cwd=self.repo)
        git("config", "user.name", "Factory", cwd=self.repo)
        (self.repo / "a.txt").write_text("base\n", encoding="utf-8")
        git("add", ".", cwd=self.repo)
        git("commit", "-m", "initial", cwd=self.repo)
        git("push", "-u", "origin", "HEAD:master", cwd=self.repo)
        base = git("rev-parse", "HEAD", cwd=self.repo)
        self.config = FactoryConfig.default_for_root(self.root / "state", repo_root=self.repo)
        self.store = FactoryStore(self.config.state_db_path)
        self.addCleanup(self.store.close)
        self.store.upsert_item("LAND-1", "Landing item", tier=2, requires_spec=False, on_milestone=True)
        worktree = self.config.worktrees_root / "land-1"
        git("worktree", "add", "-B", "factory/land-1", str(worktree), base, cwd=self.repo)
        (worktree / "land.txt").write_text("work\n", encoding="utf-8")
        git("add", "land.txt", cwd=worktree)
        git("commit", "-m", "work", cwd=worktree)
        head = git("rev-parse", "HEAD", cwd=worktree)
        self.store.record_run_start(run_id="r-land", item="LAND-1", worktree_slug="land-1", round_number=1,
                                    arm_key="single_module_rust:astra:high:codex", pid=10, pgid=10, pool="codex",
                                    model="astra", effort="high", base_sha=base)
        review_completed_run(config=self.config, store=self.store, run_id="r-land",
                             item=self.store.get_item("LAND-1"), base_sha=base, head_sha=head,
                             worktree_path=worktree, worker_pool="codex",
                             reviewer_fn=lambda *_: '{"verdict":"approve","notes":"checked"}')
        self.store.finish_run_record("r-land", status="succeeded", exit_code=0, head_sha=head)
        self.store.update_item_state("LAND-1", status="ready_to_land", branch_ref="refs/heads/factory/land-1",
                                     head_sha=head, round_count=1)
        self.approval = self.store.get_item("LAND-1")
        self.review = self.store.landing_review(self.approval)
        self.assertIsNotNone(self.review)
        self.remote_master = lambda: git("rev-parse", "master", cwd=self.remote)
        self.master_before = self.remote_master()
        self.marker = self.root / "gate-ran"
        self.disp = Dispatcher(self.config, self.store)

    def reject_identical_patch(self, run_id="r-old", now=10):
        self.store.record_review(
            run_id=run_id, item="LAND-1", stage="diff_review", spec_sha256=self.review["spec_sha256"],
            reviewer_pool="codex", reviewer_model="reviewer", diff_sha256=self.review["diff_sha256"],
            verdict="reject", rejection_reason="bug", notes="Findings", duration_sec=0, now=now)
        return self.store.record_chair_ruling(
            run_id=run_id, item="LAND-1", stage="diff_review", spec_sha256=self.review["spec_sha256"],
            chair_pool="codex", chair_model="chair", final_verdict="reject", rejection_reason="bug",
            upheld=UPHELD, out_of_bounds=[], escalate_question=None, escalate_recommendation=None,
            chair_summary="Ruling", duration_sec=0, now=now)

    def withdraw(self, ruling_id, index=None):
        return self.store.record_chair_ruling(
            run_id=f"reconsider-{ruling_id}", item="LAND-1", stage="diff_review",
            spec_sha256=self.review["spec_sha256"], chair_pool="codex", chair_model="chair",
            final_verdict="approve", rejection_reason="none", upheld=[], out_of_bounds=[],
            escalate_question=None, escalate_recommendation=None, chair_summary="Withdrawn", duration_sec=0,
            now=20, supersedes=[SupersededRuling(ruling_id, "Counterexample", "", index).to_dict()])

    def land(self):
        script = self.root / "gate.py"
        script.write_text("from pathlib import Path\nimport sys\nPath(sys.argv[1]).write_text('x')\n")
        gate = build_real_merge_and_gate_fn(self.config, self.store,
                                            gate_cmd=(sys.executable, "-B", str(script), str(self.marker)))
        return self.disp.land_ready_batch(merge_and_gate_fn=gate)

    def receipts(self):
        return self.store._conn.execute("SELECT COUNT(*) FROM factory_landing_receipts").fetchone()[0]

    def test_approval_of_an_already_rejected_patch_is_not_landable(self):
        ruling = self.reject_identical_patch()
        self.assertIsNone(self.store.landing_review(self.approval))
        outcome = self.land()
        self.assertFalse(outcome.landed)
        self.assertFalse(self.marker.exists(), "the gate must not run for a patch the Chair rejected")
        self.assertEqual((self.receipts(), self.remote_master()), (0, self.master_before))
        self.assertEqual(self.store.list_chair_rulings(ruling_id=ruling)[0]["upheld"], UPHELD)

    def test_explicit_supersession_restores_the_approval(self):
        ruling = self.reject_identical_patch()
        self.withdraw(ruling, 0)
        self.assertIsNone(self.store.landing_review(self.approval), "a partial withdrawal is not enough")
        self.withdraw(ruling, 1)
        self.assertEqual(self.store.landing_review(self.approval)["id"], self.review["id"])
        outcome = self.land()
        self.assertTrue(outcome.landed)
        self.assertEqual(self.receipts(), 1)
        self.assertNotEqual(self.remote_master(), self.master_before)

    def test_a_rejection_of_the_winning_run_itself_does_not_block_its_recovered_approval(self):
        # Multipart recovery publishes the approval on the failed run that carries the earlier ruling.
        self.reject_identical_patch(run_id="r-land")
        self.assertIsNone(self.store.landing_review(self.approval), "the run's newest review is its rejection")
        recovered = self.store.record_review(
            run_id="r-land", item="LAND-1", stage="diff_review", spec_sha256=self.review["spec_sha256"],
            reviewer_pool="codex", reviewer_model="recovery", diff_sha256=self.review["diff_sha256"],
            review_base_sha=self.review["review_base_sha"], review_head_sha=self.review["review_head_sha"],
            verdict="approve", rejection_reason="none", notes="Recovered", duration_sec=0)
        self.assertEqual(self.store.landing_review(self.approval)["id"], recovered)

    def test_ruling_published_during_the_gate_prevents_the_receipt_and_push(self):
        # Another run's Chair rejection of this exact patch commits while push-gate is still running.
        race = (
            "import json, sqlite3, sys\n"
            "from pathlib import Path\n"
            "marker, db, spec, diff = sys.argv[1:5]\n"
            "Path(marker).write_text('x')\n"
            "conn = sqlite3.connect(db)\n"
            "conn.execute('INSERT INTO reviews (run_id, item, stage, reviewer_pool, reviewer_model, spec_sha256,'\n"
            "             ' diff_sha256, verdict, rejection_reason, notes, duration_sec, created_at)'\n"
            "             \" VALUES ('r-race', 'LAND-1', 'diff_review', 'codex', 'reviewer', ?, ?, 'reject', 'bug',\"\n"
            "             \" 'n', 0, 10)\", (spec, diff))\n"
            "conn.execute('INSERT INTO chair_rulings (run_id, item, stage, spec_sha256, chair_pool, chair_model,'\n"
            "             ' final_verdict, rejection_reason, upheld_json, out_of_bounds_json, chair_summary,'\n"
            "             ' duration_sec, created_at)'\n"
            "             \" VALUES ('r-race', 'LAND-1', 'diff_review', ?, 'codex', 'chair', 'reject', 'bug', ?,\"\n"
            "             \" '[]', 'r', 0, 10)\", (spec, json.dumps([{'finding': 'f', 'directive': 'd'}])))\n"
            "conn.commit()\n"
        )
        script = self.root / "race_gate.py"
        script.write_text(race)
        gate = build_real_merge_and_gate_fn(
            self.config, self.store,
            gate_cmd=(sys.executable, "-B", str(script), str(self.marker), str(self.config.state_db_path),
                      self.review["spec_sha256"], self.review["diff_sha256"]))
        self.assertIsNotNone(self.store.landing_review(self.approval))
        outcome = self.disp.land_ready_batch(merge_and_gate_fn=gate)
        self.assertTrue(self.marker.exists(), "the race happens while the gate runs")
        self.assertFalse(outcome.landed)
        self.assertEqual((self.receipts(), self.remote_master()), (0, self.master_before))
        self.assertIsNone(self.store.list_landings(limit=1)[0]["landed_sha"])
        self.assertIsNone(self.store.landing_review(self.approval))

    def land_after_changing(self, sql, params=(), *, gate_rc=0):
        """Run a gate during which another connection commits `sql`."""
        script = self.root / "change_gate.py"
        script.write_text(
            "import json, sqlite3, sys\n"
            "conn = sqlite3.connect(sys.argv[1])\n"
            "conn.execute(sys.argv[2], json.loads(sys.argv[3]))\n"
            "conn.commit()\n"
            "sys.exit(int(sys.argv[4]))\n")
        gate = build_real_merge_and_gate_fn(self.config, self.store, gate_cmd=(
            sys.executable, "-B", str(script), str(self.config.state_db_path), sql, json.dumps(list(params)),
            str(gate_rc)))
        return self.disp.land_ready_batch(merge_and_gate_fn=gate)

    def assert_refused_without_penalty(self, outcome, **expected):
        self.assertFalse(outcome.landed)
        self.assertEqual((self.receipts(), self.remote_master()), (0, self.master_before))
        item = self.store.get_item("LAND-1")
        expected = {"status": "ready_to_land", "hold_landing": False, "consecutive_failures": 0} | expected
        self.assertEqual({name: getattr(item, name) for name in expected}, expected)
        self.assertEqual(self.store.get_run("r-land")["status"], "succeeded")

    def test_hold_set_during_the_gate_refuses_the_receipt_and_is_preserved(self):
        outcome = self.land_after_changing("UPDATE work_items SET hold_landing = 1")
        self.assertIn("landing is held", outcome.reason)
        self.assert_refused_without_penalty(outcome, hold_landing=True)

    def test_status_changed_during_the_gate_refuses_the_receipt_and_is_preserved(self):
        outcome = self.land_after_changing("UPDATE work_items SET status = 'parked_for_doug'")
        self.assertIn("status is now parked_for_doug", outcome.reason)
        self.assert_refused_without_penalty(outcome, status="parked_for_doug")

    def test_spec_changed_during_the_gate_refuses_the_receipt(self):
        outcome = self.land_after_changing("UPDATE work_items SET spec_sha256 = ?", ["f" * 64])
        self.assertIn("spec or head changed", outcome.reason)
        self.assert_refused_without_penalty(outcome, spec_sha256="f" * 64)

    def test_head_changed_during_the_gate_refuses_the_receipt(self):
        outcome = self.land_after_changing("UPDATE work_items SET head_sha = ?", ["0" * 40])
        self.assertIn("spec or head changed", outcome.reason)
        self.assert_refused_without_penalty(outcome, head_sha="0" * 40)

    def test_dependency_added_during_the_gate_refuses_the_receipt(self):
        outcome = self.land_after_changing("UPDATE work_items SET depends_on_json = ?", ['["MISSING"]'])
        self.assertIn("dependencies changed", outcome.reason)
        self.assert_refused_without_penalty(outcome, depends_on=("MISSING",))

    def test_rejecting_review_of_the_winning_run_during_the_gate_refuses_the_receipt(self):
        outcome = self.land_after_changing(
            "INSERT INTO reviews (run_id, item, stage, reviewer_pool, reviewer_model, spec_sha256, diff_sha256,"
            " verdict, rejection_reason, notes, duration_sec, created_at)"
            " VALUES ('r-land', 'LAND-1', 'diff_review', 'codex', 'reviewer', ?, ?, 'reject', 'bug', 'n', 0, 10)",
            [self.review["spec_sha256"], self.review["diff_sha256"]])
        self.assertIn("winning approval changed", outcome.reason)
        self.assert_refused_without_penalty(outcome)

    def test_gate_failure_does_not_overwrite_a_decision_made_while_it_ran(self):
        outcome = self.land_after_changing("UPDATE work_items SET hold_landing = 1", gate_rc=1)
        self.assertEqual(outcome.gate_exit_code, 1)
        self.assert_refused_without_penalty(outcome, hold_landing=True, last_failure_sig=None)

    def test_no_concurrent_rejection_can_commit_between_validation_and_receipt(self):
        attempts = []
        validate = self.store.landing_review

        def validate_beside_a_rival_writer(item):
            if self.store._conn.in_transaction:
                rival = sqlite3.connect(self.config.state_db_path, timeout=0)
                try:
                    with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                        rival.execute("BEGIN IMMEDIATE")
                    attempts.append(self.receipts())
                finally:
                    rival.close()
            return validate(item)

        with patch.object(self.store, "landing_review", validate_beside_a_rival_writer):
            self.assertTrue(self.land().landed)
        self.assertEqual(attempts, [0], "the receipt transaction must hold the write lock while validating")
        self.assertEqual(self.receipts(), 1)


class RefusedUnitTests(unittest.TestCase):
    def test_a_refused_isolated_unit_is_left_alone_and_the_others_still_land(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        config = FactoryConfig.default_for_root(root / "state", repo_root=root)
        store = FactoryStore(config.state_db_path)
        self.addCleanup(store.close)
        for item in ("A", "B"):
            store.upsert_item(item, item, requires_spec=False)
            store.update_item_state(item, status="ready_to_land", head_sha="1" * 40)
        before = store.get_item("A")

        def gate(rows: list[WorkItemRow]):
            if len(rows) > 1:
                return (1, None, [], 0, 0)
            if rows[0].item == "A":
                raise LandingEligibilityRefusal("landing receipt refused: A: landing is held")
            return (0, "2" * 40, [], 0, 0)

        outcome = Dispatcher(config, store).land_ready_batch(merge_and_gate_fn=gate)
        self.assertEqual(outcome.items, ("B",))
        self.assertEqual(store.get_item("A"), before)
        self.assertEqual(store.get_item("B").status, "landed")


if __name__ == "__main__":
    unittest.main()
