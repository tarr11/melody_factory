"""Construction and cold review consume independent, revision-bound suite evidence."""
from dataclasses import replace
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

from factory import clean_suite
from factory.config import FactoryConfig
from factory.dispatcher import Dispatcher
from factory.development_plans import init_worker_authored_plan
from factory.reviewer import review_completed_run
from factory.spec import validate_acceptance_spec
from factory.state import FactoryStore
from factory.tests.factory_live_test import _init_git_repo_with_origin, _python_spec_text
from factory.worker import poll_and_advance_runs

# Verbatim acceptance sentence from the incident item's seal. Do not paraphrase it.
SEALED_SENTENCE = "`cargo check --workspace --tests` and `open/melody` tests pass cleanly"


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

    def prepare_incident(self):
        item = "debt-melody-tiny-unlink-dead"
        self.store.update_item_state("delete", status="cancelled")
        self.store.upsert_item(item, "Remove dead code and retain live coverage")
        spec = validate_acceptance_spec(
            _python_spec_text(item) + f"\n{SEALED_SENTENCE}", approved_by="owner")
        self.store.attach_spec(spec)
        self.cfg = replace(self.cfg, worker_commands={pool: ("worker", "{brief_path}") for pool in self.cfg.pools})
        self.dispatcher = Dispatcher(self.cfg, self.store, is_pgid_alive=lambda _: False,
                                     read_proc_ticks=lambda _: None, killpg_fn=Mock())
        script = self.repo / "dev/scripts/cargo-on-pc.sh"
        script.write_text(
            '#!/bin/sh\nif [ "$1" != test ]; then exit "$(cat check_rc.py)"; fi\n'
            'if [ "$(cat rc.py)" != 0 ]; then exit "$(cat rc.py)"; fi\n'
            'if [ ! -s failures.py ]; then exit 0; fi\n'
            "sed 's/^# /test /; s/$/ ... FAILED/' failures.py\n"
            'count=$(wc -l < failures.py)\n'
            'echo "test result: FAILED. 0 passed; $count failed; 0 ignored; 0 measured; 0 filtered out"\n'
            "echo 'error: test failed, to rerun pass `--lib`'\n"
            'case "$(cat tail.py)" in\n'
            "crash) echo 'error: test failed, to rerun pass `--test other`' ;;\n"
            'cut) exit 101 ;;\n'
            'esac\n'
            "echo 'error: 1 target failed:'\n"
            "echo '    `--lib`'\n"
            'exit 101\n'
        )
        (self.repo / "check_rc.py").write_text("0")
        (self.repo / "tail.py").write_text("complete")
        (self.repo / "failures.py").write_text("".join(f"# inherited::failure_{i}\n" for i in range(9)))
        self.base = self.commit("reproduced baseline")
        return item, spec.spec_sha256

    def prior_rejection(self, item, spec_sha, *, checkpoint, ruling_id, round_number=1):
        run = "run-debt-melody-tiny-unlink-dead-r2-f3122a52" if ruling_id == 242 else f"rejected-{round_number}"
        self.store.record_run_start(run_id=run, item=item, worktree_slug=item,
            round_number=round_number, arm_key="test", pid=12345, pgid=12345, base_sha=self.base, now=1)
        self.store.record_review(run_id=run, item=item, reviewer_pool="codex", reviewer_model="test",
            spec_sha256=spec_sha, diff_sha256="d" * 64, verdict="reject", rejection_reason="bug",
            notes="Repair the upheld implementation findings.", duration_sec=0, now=3)
        generated_id = self.store.record_chair_ruling(run_id=run, item=item, stage="diff_review",
            spec_sha256=spec_sha, chair_pool="agy", chair_model="test", final_verdict="reject",
            rejection_reason="bug", upheld=[{"finding": "Missing coverage", "directive": "Restore coverage"}],
            out_of_bounds=[], escalate_question=None, escalate_recommendation=None,
            chair_summary="Repair the implementation", duration_sec=0, now=2)
        with self.store._conn:
            self.store._conn.execute("UPDATE chair_rulings SET id=? WHERE id=?", (ruling_id, generated_id))
        self.store.finish_run_record(run, status="failed", exit_code=1, head_sha=checkpoint, now=3)
        self.store.update_item_state(item, status="queued", now=3)

    def test_ruling_239_holds_initial_and_retry_admission(self):
        item, seal = self.prepare_incident()
        self.assertTrue(clean_suite.required(self.store.get_item(item)))
        launch = Mock()
        for attempts in (0, 1):
            with self.subTest(attempts=attempts):
                if attempts:
                    self.prior_rejection(item, seal, checkpoint="a" * 40, ruling_id=239)
                with self.assertLogs("factory.dispatcher", level="WARNING"):
                    selected = self.dispatcher.select_dispatchable_items(quotas={}, default_base=lambda: self.base)
                self.assertEqual(selected, [])
                with self.assertRaisesRegex(clean_suite.SuiteHold, "missing matching"):
                    self.dispatcher.dispatch_one(item, base_sha=self.base, quotas={}, launcher=launch)
                launch.assert_not_called()
                self.assertEqual(self.store.list_active_runs(), [])
                self.assertEqual(self.store.get_item(item).round_count, attempts)

    def test_ruling_242_dispatches_repairs_and_rejects_a_new_named_failure(self):
        item, seal = self.prepare_incident()
        worktree = self.cfg.worktrees_root / item
        (self.repo / "app.py").write_text("VALUE = 2\n")
        checkpoint = self.commit("checkpoint")
        self.prior_rejection(item, seal, checkpoint=checkpoint, ruling_id=242, round_number=2)

        baseline, _ = clean_suite.verify(self.cfg, self.store, self.base, purpose="base")
        self.assertIn("inherited::failure_8", baseline)
        row = self.store.get_item(item)
        for changed in (replace(row, item="different"), replace(row, spec_sha256="b" * 64)):
            with self.assertRaises(clean_suite.SuiteHold):
                clean_suite.admission_policy(self.store, changed, self.base)
        with self.assertRaises(clean_suite.SuiteHold):
            clean_suite.admission_policy(self.store, row, "c" * 40)
        with patch.object(clean_suite, "DEFAULT_TEST_LIMIT_SEC", 600):
            with self.assertRaises(clean_suite.SuiteHold):
                clean_suite.admission_policy(self.store, row, self.base)

        self.assertEqual([queued.item for queued in self.dispatcher.select_dispatchable_items(
            quotas={}, default_base=lambda: self.base)], [item])
        with patch("factory.dispatcher.launch_in_session") as launch:
            launch.return_value.pid = 987654
            run = self.dispatcher.dispatch_one(item, base_sha=self.base, quotas={})
        brief = (self.cfg.effective_runs_dir / run.run_id / "brief.md").read_text()
        self.assertIn("Chair ruling 242 authorizes repairing", brief)
        self.assertIn("Proceed with the repairs", brief)
        self.assertIn("inherited::failure_8", brief)
        self.assertIn("All landing gates still apply", brief)
        self.assertIn('"ruling_id": 242', brief)
        self.assertEqual(subprocess.check_output(["git", "-C", str(worktree), "rev-parse", "HEAD"], text=True).strip(), checkpoint)

        review = Mock(return_value=json.dumps({"verdict": "approve", "rejection_reason": "none", "notes": "checked"}))
        for payload, expected in (("# new::failure\n", "new named failures"),
                                  ("# inherited::failure_0\n", None)):
            (worktree / "failures.py").write_text(payload)
            subprocess.run(["git", "-C", str(worktree), "commit", "-qam", "candidate"], check=True)
            candidate = subprocess.check_output(["git", "-C", str(worktree), "rev-parse", "HEAD"], text=True).strip()
            result = review_completed_run(config=self.cfg, store=self.store, run_id=run.run_id,
                item=self.store.get_item(item), base_sha=self.base, head_sha=candidate,
                worktree_path=worktree, worker_pool="codex", reviewer_fn=review)
            if expected:
                self.assertIn(expected, result.notes)
                self.assertFalse(result.approved)
                review.assert_not_called()
            else:
                self.assertTrue(result.approved, result.notes)
                review.assert_called_once()
                self.assertIn("under Chair ruling 242", review.call_args.args[0])

    def test_exit_zero_with_unchanged_rejected_checkpoint_returns_to_prerequisite_owner(self):
        item, seal = self.prepare_incident()
        (self.repo / "app.py").write_text("VALUE = 2\n")
        checkpoint = self.commit("checkpoint")
        self.prior_rejection(item, seal, checkpoint=checkpoint, ruling_id=239)
        self.store.record_run_start(run_id="blocked", item=item, worktree_slug=self.repo.name,
            round_number=2, arm_key="test", pid=987655, pgid=987655, base_sha=self.base, now=4)
        self.store.acquire_worktree_lock(self.repo.name, item=item, run_id="blocked", pid=987655, pgid=987655)
        self.cfg = replace(self.cfg, worktrees_root=self.repo.parent)
        self.dispatcher.config = self.cfg
        run_dir = self.cfg.effective_runs_dir / "blocked"
        run_dir.mkdir(parents=True)
        (run_dir / "brief.md").touch()
        init_worker_authored_plan(self.cfg, self.store, "blocked")
        (run_dir / "development-progress.json").write_text(json.dumps({"steps": [{"title": "Validation",
            "status": "blocked", "blocker": "The base suite has inherited test failures.",
            "owner": "landing owner", "next_action": "Restore master suite health"}]}))
        (run_dir / "exit.json").write_text(json.dumps({"exit_code": 0, "ended_at": 5}))
        with patch("factory.worker.review_completed_run") as reviewer:
            outcomes = poll_and_advance_runs(self.dispatcher, now=6)
            self.assertEqual(poll_and_advance_runs(self.dispatcher, now=7), [])
        reviewer.assert_not_called()
        self.assertEqual(outcomes[0]["state"], "paused_escalated")
        self.assertEqual(self.store.get_item(item).round_count, 1)
        self.assertEqual(self.store.get_run("blocked")["head_sha"], checkpoint)
        self.assertIsNone(self.store._conn.execute("SELECT 1 FROM worktree_locks WHERE run_id='blocked'").fetchone())
        self.assertEqual(self.store.latest_review_for_item(item)["run_id"], "rejected-1")
        self.assertIn("Restore master suite health", self.store.list_open_needs_you()[0]["detail"])

    def test_sealed_sentence_requires_the_suite(self):
        row = self.store.get_item("delete")
        for text in (SEALED_SENTENCE, f"- {SEALED_SENTENCE}.",
                     SEALED_SENTENCE.replace("tests pass", "tests\n  pass")):
            with self.subTest(text=text):
                self.assertTrue(clean_suite.required(replace(row, spec_text=text)))
        self.assertFalse(clean_suite.required(replace(row, spec_text=f"Non-goals: {SEALED_SENTENCE}")))

    def reproduced_comparison(self):
        item, seal = self.prepare_incident()
        (self.repo / "app.py").write_text("VALUE = 2\n")
        checkpoint = self.commit("checkpoint")
        self.prior_rejection(item, seal, checkpoint=checkpoint, ruling_id=242, round_number=2)
        return item, seal, checkpoint

    def test_mismatched_receipts_block_launch(self):
        item, _, _ = self.reproduced_comparison()
        baseline, _ = clean_suite.verify(self.cfg, self.store, self.base, purpose="base")
        launch = Mock()
        for column, value in (("sha", "c" * 40), ("configuration", "other"), ("purpose", "candidate-run")):
            with self.subTest(column=column):
                with self.store._conn:
                    self.store._conn.execute("UPDATE suite_runs SET sha=?, configuration=?, purpose='base', result=?",
                                             (self.base, clean_suite.configuration(), baseline))
                    self.store._conn.execute(f"UPDATE suite_runs SET {column}=?", (value,))
                with self.assertRaisesRegex(clean_suite.SuiteHold, "missing matching"):
                    self.dispatcher.dispatch_one(item, base_sha=self.base, quotas={}, launcher=launch)
                launch.assert_not_called()

    def test_later_ruling_cannot_reuse_the_ruling_242_comparison(self):
        item, seal, checkpoint = self.reproduced_comparison()
        clean_suite.verify(self.cfg, self.store, self.base, purpose="base")
        policy = clean_suite.admission_policy(self.store, self.store.get_item(item), self.base)
        self.assertEqual((policy.ruling_id, policy.base_sha, policy.configuration),
                         (242, self.base, clean_suite.configuration()))
        rounds = self.store.get_item(item).round_count
        worktree = self.cfg.worktrees_root / item
        for stage, spec_sha in (("diff_review", seal), ("design_review", seal), ("diff_review", "b" * 64)):
            with self.subTest(stage=stage, spec_sha=spec_sha):
                generated = self.store.record_chair_ruling(run_id="later", item=item, stage=stage,
                    spec_sha256=spec_sha, chair_pool="agy", chair_model="test", final_verdict="reject",
                    rejection_reason="bug", upheld=[], out_of_bounds=[], escalate_question=None,
                    escalate_recommendation=None, chair_summary="Later", duration_sec=0, now=4)
                with self.store._conn:
                    self.store._conn.execute("UPDATE chair_rulings SET id=245 WHERE id=?", (generated,))
                launch = Mock()
                with self.assertRaisesRegex(clean_suite.SuiteHold, "current Chair ruling is 245"):
                    self.dispatcher.dispatch_one(item, base_sha=self.base, quotas={}, launcher=launch)
                launch.assert_not_called()
                self.assertEqual(self.store.get_item(item).round_count, rounds)
                self.assertEqual(self.store.list_active_runs(), [])
                self.assertFalse(worktree.exists())  # Held before any worktree or checkpoint is touched.
                with self.store._conn:
                    self.store._conn.execute("DELETE FROM chair_rulings WHERE id=245")
        self.assertEqual(clean_suite.admission_policy(self.store, self.store.get_item(item), self.base), policy)

    def test_review_rejects_incomplete_suite_runs_under_comparison(self):
        item, _, checkpoint = self.reproduced_comparison()
        clean_suite.verify(self.cfg, self.store, self.base, purpose="base")
        run = self.dispatcher.dispatch_one(item, base_sha=self.base, quotas={}, launcher=lambda *_: (999, 999))
        reviewer = Mock()
        for name, value in (("tail.py", "cut"), ("tail.py", "crash"), ("rc.py", "124"),
                            ("rc.py", "101"), ("check_rc.py", "101")):
            with self.subTest(name=name, value=value):
                subprocess.run(["git", "-C", str(self.repo), "reset", "-q", "--hard", checkpoint], check=True)
                (self.repo / name).write_text(value)
                candidate = self.commit("incomplete candidate")
                result = review_completed_run(config=self.cfg, store=self.store, run_id=run.run_id,
                    item=self.store.get_item(item), base_sha=self.base, head_sha=candidate,
                    worktree_path=self.repo, worker_pool="codex", reviewer_fn=reviewer)
                self.assertFalse(result.approved)
                self.assertEqual(result.reviewer_model, "clean-suite-gate")
                self.assertIn(f"exited {124 if value == '124' else 101}", result.notes)
                self.assertIn(self.base, result.notes)
                self.assertIn(candidate, result.notes)
                reviewer.assert_not_called()
