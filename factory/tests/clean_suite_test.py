"""Construction and cold review consume independent, revision-bound suite evidence."""
from dataclasses import replace
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

from factory import clean_suite
from factory.config import FactoryConfig
from factory.dispatcher import Dispatcher
from factory.reviewer import review_completed_run
from factory.spec import validate_acceptance_spec
from factory.state import FactoryStore
from factory.tests.factory_live_test import _init_git_repo_with_origin, _python_spec_text


class CleanSuiteTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.repo, _, _ = _init_git_repo_with_origin(root)
        self.cfg = FactoryConfig.default_for_root(root, repo_root=self.repo)
        self.store = FactoryStore(self.cfg.state_db_path)
        self.addCleanup(self.store.close)
        self.dispatcher = Dispatcher(self.cfg, self.store)
        self.store.upsert_item("delete", "Delete dead wrapper", task_class="single_module_rust")
        self.store.attach_spec(validate_acceptance_spec(
            _python_spec_text("delete") + "\nValidation: full open/melody suite",
            approved_by="owner"))
        script = self.repo / "dev/scripts/cargo-on-pc.sh"
        script.parent.mkdir(parents=True)
        script.write_text(
            '#!/bin/sh\ncase "$PWD" in */.claude/worktrees/*) ;; *) exit 2 ;; esac\n'
            'git rev-parse HEAD\nif [ "$1" = test ]; then exit "$(cat rc.py)"; fi\n'
        )
        script.chmod(0o755)
        (self.repo / "rc.py").write_text("0")
        self.base = self.commit("runner fixture")

    def commit(self, message):
        def git(*args):
            return subprocess.check_output(["git", "-C", str(self.repo), *args], text=True).strip()
        git("add", ".")
        git("commit", "-qm", message)
        return git("rev-parse", "HEAD")

    def test_initial_and_retry_require_matching_latest_base_pass(self):
        for prior_rounds in (0, 1):
            with self.subTest(prior_rounds=prior_rounds):
                self.store.update_item_state("delete", status="queued", round_count=prior_rounds)
                with self.store._conn:
                    self.store._conn.execute("DELETE FROM suite_runs")
                launch = Mock(return_value=(999, 999))
                def dispatch():
                    return self.dispatcher.dispatch_one("delete", base_sha=self.base, quotas={}, launcher=launch)
                def held(reason):
                    with self.assertRaisesRegex(clean_suite.SuiteHold, reason):
                        dispatch()
                    launch.assert_not_called()
                    self.assertEqual(self.store.list_active_runs(), [])
                    self.assertEqual(self.store.get_item("delete").round_count, prior_rounds)
                held("missing matching")
                with patch.object(clean_suite, "COMMANDS", (("check",),)):
                    self.assertEqual(clean_suite.verify(self.cfg, self.store, self.base, purpose="base")[0], "passed")
                held("missing matching")
                (self.repo / "app.py").write_text(f"VALUE = {2 + prior_rounds}\n")
                other = self.commit("different revision")
                self.assertEqual(clean_suite.verify(self.cfg, self.store, other, purpose="base")[0], "passed")
                held("missing matching")
                clean_suite.verify(self.cfg, self.store, self.base, purpose="base")
                with self.store._conn:
                    self.store._conn.execute(
                        "INSERT INTO suite_runs(sha,configuration,purpose,result) VALUES(?,?,'base',?)",
                        (self.base, clean_suite.configuration(), "test exited 101"))
                held("test exited 101")
                self.assertEqual(clean_suite.verify(self.cfg, self.store, self.base, purpose="base")[0], "passed")
                run = dispatch()
                self.assertEqual(run.round_number, prior_rounds + 1)
                self.assertIn("--no-fail-fast", run.worker_packet)
                self.assertIn("--test-threads=3", run.worker_packet)
                self.assertEqual(self.store.get_item("delete").status, "running")
                self.assertIsNone(self.store.latest_review_for_item("delete"))
                self.store.release_worktree_lock(run.worktree_slug, run_id=run.run_id)
                self.store.finish_run_record(run.run_id, status="failed", exit_code=1)

    def test_queue_uses_predecessor_and_keeps_its_slot_available(self):
        self.store.upsert_item("dep", "Predecessor", requires_spec=False)
        self.store.update_item_state("dep", status="ready_to_land", head_sha="a" * 40)
        self.store.set_item_edges("delete", depends_on=["dep"])
        self.store.upsert_item("other", "Independent", requires_spec=False)
        clean_suite.verify(self.cfg, self.store, self.base, purpose="base")
        with self.assertLogs("factory.dispatcher") as logs:
            selected = self.dispatcher.select_dispatchable_items(quotas={}, default_base=lambda: self.base)
        self.assertEqual([row.item for row in selected], ["other"])
        self.assertIn("a" * 40, logs.output[0])
        self.assertEqual(self.store.list_runs(), [])

    def test_only_approved_build_validation_enables_the_suite(self):
        row = self.store.get_item("delete")
        self.assertTrue(clean_suite.required(replace(row, spec_text="clean_suite: open/melody")))
        self.assertFalse(clean_suite.required(replace(row, pipeline_stage="design")))
        self.assertFalse(clean_suite.required(replace(row, spec_approved_by=None)))
        self.assertFalse(clean_suite.required(replace(row, spec_text="Non-goals: full open/melody suite")))
        for requirement in ("clean_suite: unknown", "Validation: full open/melody suite --all-features"):
            with self.assertRaisesRegex(clean_suite.SuiteHold, "Unsupported"):
                clean_suite.required(replace(row, spec_text=requirement))

    def test_pending_rerun_during_setup_invalidates_a_pass(self):
        clean_suite.verify(self.cfg, self.store, self.base, purpose="base")
        def build(*_):
            with self.store._conn:
                self.store._conn.execute(
                    "INSERT INTO suite_runs(sha,configuration,purpose,result) VALUES(?,?,'base','pending')",
                    (self.base, clean_suite.configuration()))
            return ["worker"]
        launch = Mock()
        with self.assertRaisesRegex(clean_suite.SuiteHold, "pending"):
            self.dispatcher.dispatch_one("delete", base_sha=self.base, quotas={}, cmd_builder=build, launcher=launch)
        launch.assert_not_called()
        self.assertEqual(self.store.get_item("delete").round_count, 0)

    def test_review_runs_again_on_candidate_and_retains_failed_command(self):
        clean_suite.verify(self.cfg, self.store, self.base, purpose="base")
        run = self.dispatcher.dispatch_one("delete", base_sha=self.base, quotas={}, launcher=lambda *_: (999, 999))
        # Fail the offload fixture only on the candidate (without modifying the runner).
        (self.repo / "rc.py").write_text("101")
        candidate = self.commit("candidate")
        reviewer = Mock()
        review = review_completed_run(config=self.cfg, store=self.store, run_id=run.run_id,
            item=self.store.get_item("delete"), base_sha=self.base, head_sha=candidate,
            worktree_path=self.repo, worker_pool="codex", reviewer_fn=reviewer)
        reviewer.assert_not_called()
        self.assertFalse(review.approved)
        self.assertIn(candidate, review.notes)
        self.assertIn("exited 101", review.notes)
        results = self.store._conn.execute(
            "SELECT id, sha, purpose FROM suite_runs ORDER BY id").fetchall()
        self.assertEqual([(r["sha"], r["purpose"]) for r in results],
                         [(self.base, "base"), (candidate, run.run_id)])
        log = self.cfg.effective_runs_dir / "suite-evidence" / f"{results[-1]['id']}.log"
        self.assertIn(candidate, log.read_text())
        self.assertIn("--workspace --tests", log.read_text())
        self.assertIn("--no-fail-fast -- --test-threads=3", log.read_text())
