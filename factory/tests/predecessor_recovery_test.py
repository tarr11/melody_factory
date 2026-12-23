"""Real Git history and temporary SQLite state for stacked workers and legacy ancestry pauses."""

from dataclasses import replace
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from factory.bandit import PoolQuotaSnapshot
from factory.config import FactoryConfig
from factory.dispatcher import Dispatcher
from factory.predecessor_recovery import restore_predecessor_pauses
from factory.recovery_material import RecoveryMaterialError
from factory.review_range import _git
from factory.reviewer import review_diff_sha256
from factory.self_repair import record_pending_recovery
from factory.spec import validate_acceptance_spec
from factory.state import FactoryStore
from factory.tests.cli_sign_in_test import FAILED_LOG
from factory.tests.factory_live_test import _init_git_repo_with_origin, _python_spec_text
from factory.worker import build_real_merge_and_gate_fn, poll_and_advance_runs


PARENT = "R5-90.04"
ITEM = "R5-90.05"
SLUG = "r5-90-05"
APPROVE = '{"verdict":"approve","notes":"Checked the full implementation"}'


class PredecessorRecoveryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.repo, self.remote, self.base = _init_git_repo_with_origin(root)
        self.pair = "FIRST = 1\n" + "# context\n" * 12 + "LAST = 1\n"
        self.base = self.commit(self.repo, "pair.py", self.pair, "two independent edit sites")
        _git(self.repo, "push", "origin", "master")
        self.cfg = replace(FactoryConfig.default_for_root(root, repo_root=self.repo),
                           worker_commands={"codex": ("worker", "{brief_path}")})
        self.quotas = {"codex": PoolQuotaSnapshot("codex", 90, 4)}
        self.open_store()
        self.addCleanup(lambda: self.store.close())
        for name in (PARENT, ITEM):
            self.store.upsert_item(name, name, hold_landing=name == ITEM)
            self.store.attach_spec(validate_acceptance_spec(_python_spec_text(name), approved_by="owner"))
        self.store.set_item_edges(ITEM, depends_on=[PARENT])
        self.wt = self.cfg.worktrees_root / SLUG
        _git(self.repo, "worktree", "add", "-b", f"factory/{SLUG}", str(self.wt), self.base)
        self.assigned = self.commit(self.wt, "parent.py", "PARENT = 1\n", "original predecessor")
        self.approve_parent("first", self.assigned)
        self.start("source", ITEM, self.assigned, 2)
        self.store.acquire_worktree_lock(SLUG, item=ITEM, run_id="source", pid=999999, pgid=999999)
        self.commit(self.wt, "extra.py", "EXTRA = 3\n", "first implementation change")
        self.head = self.commit(self.wt, "app.py", "VALUE = 2\n", "second implementation change")
        self.exit("source")

    def open_store(self):
        self.store = FactoryStore(self.cfg.state_db_path)
        self.db = self.store._conn
        self.disp = Dispatcher(self.cfg, self.store, read_proc_ticks=lambda _: None, is_pgid_alive=lambda _: False,
                               killpg_fn=lambda pgid, _: self.assertEqual(pgid, 999999))

    @property
    def item(self):
        return self.store.get_item(ITEM)

    def poll(self, reviewer=lambda *_: APPROVE):
        return poll_and_advance_runs(self.disp, reviewer_fn=reviewer)

    def land(self, script):
        gate = build_real_merge_and_gate_fn(self.cfg, self.store, gate_cmd=(sys.executable, "-c", script))
        return self.disp.land_ready_batch(merge_and_gate_fn=gate)

    def restart(self):
        self.store.close()
        self.open_store()

    @staticmethod
    def commit(path, name, text, message):
        (path / name).write_text(text)
        _git(path, "add", name)
        _git(path, "commit", "-m", message)
        return _git(path, "rev-parse", "HEAD")

    def start(self, run_id, item, base, number):
        self.store.record_run_start(run_id=run_id, item=item, worktree_slug=SLUG if item == ITEM else "parent",
            round_number=number, arm_key="standard:terra:high:codex", pool="codex", pid=999999, pgid=999999,
            proc_start_ticks=1, base_sha=base)

    def exit(self, run_id):
        directory = self.cfg.effective_runs_dir / run_id
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "exit.json").write_text('{"exit_code":0}')

    def approve_parent(self, run_id, head):
        self.start(run_id, PARENT, self.base, 1 if run_id == "first" else 2)
        self.approve(run_id, PARENT, self.base, head)

    def approve(self, run_id, item, base, head):
        self.store.record_review(run_id=run_id, item=item, reviewer_pool="agy", reviewer_model="reviewer",
            spec_sha256=self.store.get_item(item).spec_sha256, diff_sha256=review_diff_sha256(self.repo, base, head),
            review_base_sha=base, review_head_sha=head, verdict="approve", rejection_reason="none",
            notes="checked", duration_sec=1)
        self.store.finish_run_record(run_id, status="succeeded", exit_code=0, head_sha=head)
        self.store.update_item_state(item, status="ready_to_land", head_sha=head, branch_ref=f"refs/heads/{item}")

    def reclassify(self):
        self.store.mark_latest_succeeded_run_failed(PARENT, "gate_rc:1")
        self.store.update_item_state(PARENT, status="queued")

    def land_replacement(self, *, divergent=False, batch=False, keep_success=False):
        if not keep_success:
            self.reclassify()
        text = "PARENT = 99\n" if divergent else "PARENT = 1\n"
        replacement = self.commit(self.repo, "parent.py", text, "independently reviewed replacement")
        self.approve_parent("second", replacement)
        _git(self.repo, "commit", "--amend", "-m", f"squash landing\n\nWork-Item: {PARENT}")
        items = [PARENT]
        if batch:
            self.commit(self.repo, "other.py", "OTHER = 1\n", "separate item\n\nWork-Item: sibling")
            items.append("sibling")
        landed = _git(self.repo, "rev-parse", "HEAD")
        self.assertEqual(len({self.assigned, replacement, landed}), 3)
        _git(self.repo, "push", "origin", "master")
        self.store.record_landing_receipt(candidate_sha=landed, tree_sha=_git(self.repo, "rev-parse", "HEAD^{tree}"),
                                          base_sha=self.base, items=items)
        self.store.record_landing(candidate_sha=landed, landed_sha=landed, items=items,
                                  gate_exit_code=0, duration_sec=1)
        self.store.update_item_state(PARENT, status="landed", head_sha=landed)

    def forget_assignment(self):
        with self.db:
            self.db.execute("DELETE FROM dispatch_predecessors")

    def legacy_pause(self, *, conflict=False, divergent=False, large=False):
        self.forget_assignment()

        def overlap(repo, count, value):
            for index in range(count):
                (repo / f"part{index}.py").write_text(f"VALUE = {value}\n")
            _git(repo, "add", ".")
            return self.commit(repo, "pair.py", self.pair.replace("1", value), "overlapping changes")

        if large:
            self.head = overlap(self.wt, 28, "2")
        self.land_replacement(divergent=divergent)
        if large:
            overlap(self.repo, 6, "7")
        self.commit(self.repo, "parent.py", "PARENT = 4\n", "subsequent parent change")
        if conflict:
            self.commit(self.repo, "app.py", "VALUE = 7\n", "overlap on master")
        _git(self.repo, "push", "origin", "master")
        # The old dispatcher pinned usage and head before the timeout, without a review_handoffs row.
        self.store.record_review_handoff("source", head_sha=self.head, quota_delta_pct=2,
            input_tokens=101, cached_tokens=0, cache_write_tokens=0, output_tokens=12, est_cost_usd=1)
        with patch("factory.worker.verified_review_base",
                   side_effect=ValueError("no distinct candidate above an upstream advancement")):
            result = self.poll(self.fail)
        self.assertEqual(result[0]["state"], "paused_diagnosis")
        self.assertEqual(self.item.round_count, 1)
        with self.db:
            self.db.execute("UPDATE inbox_events SET id=1144 WHERE item=?", (ITEM,))
        self.restart()
        return _git(self.repo, "rev-parse", "origin/master")

    def test_verified_assignment_survives_gate_reclassification_before_replacement(self):
        self.reclassify()
        self.restart()
        result = self.poll()
        self.assertEqual(result[0]["state"], "ready_to_land")
        self.assertEqual(self.store.review_handoff("source")["base_sha"], self.assigned)
        self.store.set_item_hold_landing(ITEM, False)
        self.assertFalse(self.disp.land_ready_batch(merge_and_gate_fn=self.fail).landed)

    def test_stacked_design_requires_both_sides_of_the_approval_handoff(self):
        name = "contract"
        wt = self.cfg.worktrees_root / name
        _git(self.repo, "worktree", "add", "-b", "factory/contract", str(wt), self.assigned)
        self.store.upsert_item(name, name, pipeline_stage="design")
        spec = _python_spec_text(name).replace("python, docs", "docs")
        self.store.attach_spec(validate_acceptance_spec(spec, approved_by="owner"))
        self.store.set_item_edges(name, depends_on=[PARENT])
        run = self.disp.dispatch_one(name, base_sha=self.assigned, quotas=self.quotas, launcher=lambda *_: (999999, 999999))
        self.commit(wt, "contract.md", "# Contract\n", "design")
        self.exit(run.run_id)
        self.poll()
        self.restart()
        seal = self.store.review_handoff(run.run_id)
        self.assertNotEqual(seal["spec_identity"], seal["landing_spec_identity"])
        for key in ("spec_identity", "landing_spec_identity"):
            with self.store.review_application(), self.store.provisional_writes() as rollback:
                self.db.execute(f"UPDATE review_handoffs SET {key}='wrong' WHERE run_id=?", (run.run_id,))
                self.assertNotIn(name, [i.item for i in self.disp._select_ready_to_land_batch()])
                rollback()
        outcome = self.land("from pathlib import Path; assert Path('contract.md').exists()")
        self.assertTrue(outcome.landed, outcome.reason)
        self.assertEqual(self.store.get_item(name).status, "landed")

    def review_timeout(self):
        with patch("factory.worker.review_completed_run", side_effect=subprocess.TimeoutExpired("reviewer", 900)):
            result = poll_and_advance_runs(self.disp)
        self.assertIn("reviewer_error", result[0])

    def test_equivalent_squash_timeout_and_restart_keep_the_original_review_range(self):
        self.review_timeout()
        handoff = dict(self.store.review_handoff("source"))
        self.assertEqual((handoff["dispatch_base_sha"], handoff["base_sha"]), (self.assigned, self.assigned))
        self.land_replacement(batch=True)
        self.restart()
        diffs = []
        self.poll(lambda _, row, diff: diffs.append(diff.strip()) or APPROVE)
        self.assertEqual(diffs, [_git(self.wt, "diff", "--no-renames", self.assigned, self.head)])
        self.assertEqual(dict(self.store.review_handoff("source")), handoff)
        self.assertEqual(self.item.round_count, 2)
        self.assertEqual(len(self.store.list_runs_for_item(ITEM)), 1)

    def test_divergence_during_timeout_blocks_the_pinned_retry(self):
        self.review_timeout()
        self.land_replacement(divergent=True)
        self.restart()
        result = self.poll(self.fail)
        self.assertEqual(result[0]["state"], "paused_diagnosis")
        self.assertFalse(self.store.list_reviews(item=ITEM))

    def test_divergent_replacement_is_not_assigned_predecessor_evidence(self):
        self.land_replacement(divergent=True)
        result = self.poll(self.fail)
        self.assertEqual(result[0]["state"], "paused_diagnosis")
        self.assertIsNone(self.store.review_handoff("source"))

    def test_legacy_recovery_requires_complete_evidence_and_an_unclaimed_pause(self):
        self.legacy_pause()
        before = self.item
        original = sqlite3.connect(self.cfg.state_db_path.with_name("original.sqlite3"))
        self.addCleanup(original.close)
        self.db.backup(original)
        for sql in (
            "UPDATE work_items SET depends_on_json='[]' WHERE item='R5-90.05'",
            "UPDATE work_items SET allowed_languages='docs' WHERE item='R5-90.04'",
            "UPDATE reviews SET spec_sha256='wrong' WHERE run_id='first'",
            "UPDATE reviews SET review_head_sha=NULL WHERE run_id='second'",
            "UPDATE reviews SET diff_sha256='wrong' WHERE run_id='second'",
            "UPDATE reviews SET reviewer_pool='mechanical' WHERE run_id='second'",
            "UPDATE runs SET failure_class='worker_exit:1' WHERE run_id='first'",
            "UPDATE landings SET gate_exit_code=1",
            "UPDATE factory_landing_receipts SET items_json='[\"other\"]'",
            "UPDATE factory_landing_receipts SET tree_sha='wrong'",
            "UPDATE inbox_events SET resolved=1",
            "UPDATE inbox_events SET detail='unrelated run'",
            "UPDATE work_items SET diagnosis_note='owner pause' WHERE item='R5-90.05'",
        ):
            with self.subTest(sql=sql):
                with self.db:
                    self.db.execute(sql)
                restore_predecessor_pauses(self.disp)
                self.assertEqual(self.item.status, "paused_diagnosis")
                self.assertFalse(_git(self.repo, "for-each-ref", "refs/factory/recovery"))
                original.backup(self.db)
        self.assertEqual(self.item, before)

    def test_legacy_divergence_keeps_candidate_paused(self):
        self.legacy_pause(divergent=True)
        restore_predecessor_pauses(self.disp)
        self.assertEqual(self.item.status, "paused_diagnosis")
        self.assertEqual(_git(self.wt, "rev-parse", "HEAD"), self.head)
        self.assertFalse(self.db.execute("SELECT * FROM predecessor_reconciliations").fetchall())

    def test_reclaim_dead_locks_before_requeue_and_before_reset(self):
        master = self.legacy_pause()

        def lock():
            self.assertTrue(self.store.acquire_worktree_lock(
                SLUG, item=ITEM, run_id="lost", pid=123, pgid=123, proc_start_ticks=1))

        lock()
        with patch.object(self.disp, "_is_pgid_alive", return_value=True):
            restore_predecessor_pauses(self.disp)
            self.assertEqual(self.item.status, "paused_diagnosis")
        restore_predecessor_pauses(self.disp)
        self.assertEqual(self.item.status, "queued")
        lock()
        with patch.object(self.disp, "_is_pgid_alive", return_value=True):
            with self.assertRaisesRegex(RecoveryMaterialError, "active worktree lock"):
                self.launch_recovery(master)
        self.assertEqual(_git(self.wt, "rev-parse", "HEAD"), self.head)
        self.launch_recovery(master)

    def interrupt_launch(self, master):
        with patch("factory.dispatcher.launch_in_session", side_effect=OSError("interrupted")):
            with self.assertRaisesRegex(OSError, "interrupted"):
                self.disp.dispatch_one(ITEM, quotas=self.quotas, base_sha=master)

    def interrupt_resets_and_resume(self, advanced):
        for after in (False, True):
            def interrupt(wt, *args):
                if args == ("reset", "--hard", advanced):
                    if after:
                        _git(wt, *args)
                    raise OSError("reset interrupted")
                return _git(wt, *args)

            with patch("factory.predecessor_recovery._git", interrupt):
                with self.assertRaisesRegex(RecoveryMaterialError, "reset interrupted"):
                    self.launch_recovery(advanced)
            self.restart()
        self.launch_recovery(advanced)

    def test_interrupted_dispatch_resumes_the_same_conflict_once(self):
        master = self.legacy_pause(conflict=True)
        with self.db:
            self.db.execute(
                "UPDATE reviews SET review_base_sha=NULL, review_head_sha=NULL WHERE run_id='first'")
        restore_predecessor_pauses(self.disp)
        self.interrupt_launch(master)
        self.assertFalse(self.db.execute("SELECT resolved FROM inbox_events WHERE id=1144").fetchone()[0])
        conflicts = _git(self.wt, "ls-files", "-u")
        self.assertIn("app.py", conflicts)
        self.restart()
        restore_predecessor_pauses(self.disp)
        resumed = self.disp.dispatch_one(ITEM, quotas=self.quotas, base_sha=master, launcher=lambda *_: (999999, 999999))
        self.assertEqual(_git(self.wt, "ls-files", "-u"), conflicts)
        self.assertEqual(resumed.round_number, 2)
        self.assertIn("interrupted replay", resumed.worker_packet)
        self.assertEqual(len(self.store.list_runs_for_item(ITEM)), 2)
        self.transient_exit(resumed.run_id, "HTTP 429", "quota_429")
        advanced = self.commit(self.repo, "upstream.py", "UP = 1\n", "advance during cooldown")
        _git(self.repo, "push", "origin", "master")
        self.enable_alternate_pool()
        self.interrupt_resets_and_resume(advanced)
        self.assertEqual(_git(self.wt, "ls-files", "-u"), conflicts)

    def test_clean_replay_preserves_only_implementation_and_still_checks_languages(self):
        master = self.legacy_pause()
        restore_predecessor_pauses(self.disp)
        self.assertEqual(_git(self.wt, "rev-parse", "HEAD"), self.head)
        self.assertEqual(_git(self.repo, "rev-parse", f"refs/factory/recovery/{self.head}"), self.head)
        self.restart()
        launched = self.launch_recovery(master)
        self.assertEqual(_git(self.wt, "diff", "--cached", "--name-only"), "app.py\nextra.py")
        self.assertEqual((self.wt / "parent.py").read_text(), "PARENT = 4\n")
        self.commit(self.wt, "forbidden.rs", "pub const VIOLATION: u8 = 3;\n", "include forbidden edit")
        self.exit(launched)
        result = self.poll(self.fail)
        self.assertEqual(result[0]["rejection_reason"], "language_violation")

    def test_successful_original_does_not_authorize_different_ready_replacement(self):
        # A zero-penalty rebase conflict leaves the original succeeded.
        replacement = self.commit(self.repo, "parent.py", "PARENT = 99\n", "new worker")
        self.approve_parent("second", replacement)
        self.assertEqual(self.store.get_run("first")["status"], "succeeded")
        outcome, = self.poll(self.fail)
        self.assertEqual(outcome["state"], "paused_diagnosis")
        self.assertIsNone(self.store.review_handoff("source"))

    def test_unpinned_successful_original_does_not_authorize_divergent_landing(self):
        self.forget_assignment()
        self.land_replacement(divergent=True, keep_success=True)
        outcome, = self.poll(self.fail)
        self.assertEqual(outcome["state"], "paused_diagnosis")
        self.assertFalse(self.store.list_reviews(item=ITEM))

    def test_refusal_blocks_repeat_landings_and_dependents(self):
        self.poll()
        self.store.set_item_hold_landing(ITEM, False)
        self.assertEqual([r.item for r in self.disp._select_ready_to_land_batch()], [PARENT, ITEM])
        self.land_replacement(divergent=True, keep_success=True)
        self.store.upsert_item("dependent", "dependent")
        self.store.attach_spec(validate_acceptance_spec(_python_spec_text("dependent"), approved_by="owner"))
        self.store.set_item_edges("dependent", depends_on=[ITEM])
        self.start("next", "dependent", self.head, 1)
        child = self.commit(self.wt, "dependent.py", "RESULT = 1\n", "downstream")
        self.approve("next", "dependent", self.head, child)
        for _ in range(2):
            self.restart()
            with patch.object(self.disp, "_spawn_async_land_batch", side_effect=self.fail):
                self.disp.tick(quotas=self.quotas, async_land=True)
            outcome = self.disp.land_ready_batch(merge_and_gate_fn=self.fail)
            self.assertIn("predecessor", outcome.reason)
        alerts = [e for e in self.store.list_inbox_events() if e["summary"] == "Landing review refused"]
        self.assertEqual([e["item"] for e in alerts], [ITEM])
        self.assertEqual(self.item.round_count, 2)

    def test_receipt_rechecks_legacy_dependency_after_gate_and_before_push(self):
        self.forget_assignment()
        self.land_replacement(keep_success=True)
        self.poll()
        self.store.set_item_hold_landing(ITEM, False)
        self.assertEqual([r.item for r in self.disp._select_ready_to_land_batch()], [ITEM])
        before = _git(self.remote, "rev-parse", "master")
        outcome = self.land(
            "import os,sqlite3\nwith sqlite3.connect(os.environ['MELODY_FACTORY_DB']) as db:\n"
            "    db.execute('DELETE FROM factory_landing_receipts')")
        self.assertIn("landing receipt refused", outcome.reason)
        self.assertIn("predecessor", outcome.reason)
        self.assertFalse(self.db.execute("SELECT 1 FROM factory_landing_receipts").fetchone())
        self.assertEqual(_git(self.remote, "rev-parse", "master"), before)
        self.assertFalse(self.disp._select_ready_to_land_batch())
        self.assertEqual(self.store.get_run("source")["status"], "succeeded")

    def launch_recovery(self, master):
        with patch("factory.dispatcher.launch_in_session") as launch:
            launch.return_value.pid = 999999
            run = self.disp.dispatch_one(ITEM, quotas=self.quotas, base_sha=master)
        self.assertIn(f"git diff {self.assigned} refs/factory/recovery/{self.head}", run.worker_packet)
        self.assertEqual(run.round_number, 2)
        return run.run_id

    def enable_alternate_pool(self):
        self.cfg.worker_commands["agy"] = ("worker", "{brief_path}")
        self.quotas["agy"] = PoolQuotaSnapshot("agy", 90, 4)

    def transient_exit(self, run_id, log, flag):
        directory = self.cfg.effective_runs_dir / run_id
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "worker.log").write_text(log)
        (directory / "exit.json").write_text('{"exit_code":1}')
        outcome, = self.poll(self.fail)
        self.assertTrue(outcome[flag])
        row = self.item
        self.assertEqual((row.status, row.round_count, row.consecutive_failures), ("queued", 1, 0))
        self.restart()

    def test_auth_retry_preserves_unmerged_index_then_quota_retry_ports_worker_progress(self):
        master = self.legacy_pause(conflict=True)
        restore_predecessor_pauses(self.disp)
        first = self.launch_recovery(master)
        conflicts = _git(self.wt, "ls-files", "-u")
        self.assertIn("app.py", conflicts)
        self.transient_exit(first, FAILED_LOG, "auth_failed")
        self.enable_alternate_pool()
        second = self.launch_recovery(master)
        self.assertEqual(_git(self.wt, "ls-files", "-u"), conflicts)
        self.commit(self.wt, "app.py", "VALUE = 9\n", "manual conflict resolution")
        (self.wt / "extra.py").write_text("EXTRA = 8\n")
        (self.wt / "started.py").write_text("STARTED = 1\n")
        self.transient_exit(second, "HTTP 429 rate_limit_error", "quota_429")
        advanced = self.commit(self.repo, "parent.py", "PARENT = 5\n", "new upstream change")
        _git(self.repo, "push", "origin", "master")
        with patch("factory.pool_slots.time") as clock:
            clock.time.return_value = 1e12  # sign-in exclusion expired
            third = self.launch_recovery(advanced)
        self.assertEqual(_git(self.wt, "rev-parse", "HEAD"), advanced)
        self.assertEqual((self.wt / "parent.py").read_text(), "PARENT = 5\n")
        self.assertEqual((self.wt / "app.py").read_text(), "VALUE = 9\n")
        self.assertEqual((self.wt / "extra.py").read_text(), "EXTRA = 8\n")
        self.assertEqual((self.wt / "started.py").read_text(), "STARTED = 1\n")
        _git(self.wt, "commit", "-m", "finish reconciliation")
        self.exit(third)
        self.poll(lambda *_:
            '{"verdict":"approve","notes":"checked","split_recommendation":"Single coherent change"}')
        review = self.store.landing_review(self.item)
        self.assertEqual((review["run_id"], review["review_base_sha"]), (third, advanced))

    def test_master_advance_after_interrupted_launch_preserves_partial_resolution(self):
        master = self.legacy_pause(conflict=True)
        restore_predecessor_pauses(self.disp)
        self.interrupt_launch(master)
        (self.wt / "app.py").write_text("VALUE = 12\n")
        self.restart()
        advanced = self.commit(self.repo, "upstream.py", "UP = 5\n", "advance")
        _git(self.repo, "push", "origin", "master")
        self.interrupt_resets_and_resume(advanced)
        self.assertEqual(_git(self.wt, "rev-parse", "HEAD"), advanced)
        self.assertEqual((self.wt / "app.py").read_text(), "VALUE = 12\n")
        self.assertEqual((self.wt / "extra.py").read_text(), "EXTRA = 3\n")
        self.assertEqual((self.wt / "upstream.py").read_text(), "UP = 5\n")

    def test_event_1144_conflict_preserves_source_and_requires_fresh_full_review_and_gate(self):
        master = self.legacy_pause(conflict=True, large=True)
        record_pending_recovery(self.store, repair_id="fixture", event_id=None, item=ITEM,
                                baseline_status="paused_diagnosis", commit_sha="fixture")
        original = self.store.get_run("source")
        with patch("factory.dispatcher.launch_in_session") as launch:
            launch.return_value.pid = 999999
            with patch.object(self.disp, "_is_pgid_alive", return_value=True):
                tick = self.disp.tick(quotas=self.quotas, reviewer_fn=self.fail, merge_and_gate_fn=self.fail)
        run_id, = tick.dispatched
        run = self.store.get_run(run_id)
        self.assertEqual((run["base_sha"], run["round_number"]), (master, 2))
        self.assertEqual(self.store.get_run("source"), original)
        self.assertEqual(self.item.consecutive_failures, 0)
        self.assertEqual(self.db.execute(
            "SELECT status FROM self_repair_recoveries WHERE repair_id='fixture'").fetchone()[0], "recovered")
        conflicts = _git(self.wt, "diff", "--name-only", "--diff-filter=U").splitlines()
        self.assertEqual(len(conflicts), 8)
        self.assertEqual(sum((self.wt / f).read_text().count("<<<<<<<") for f in conflicts), 9)
        self.assertEqual((self.wt / "extra.py").read_text(), "EXTRA = 3\n")
        ref = f"refs/factory/recovery/{self.head}"
        brief = (self.cfg.effective_runs_dir / run_id / "brief.md").read_text()
        self.assertIn(f"git diff {self.assigned} {ref}", brief)
        self.assertIn("Automatic replay failed", brief)
        self.assertEqual(_git(self.wt, "show", f"{ref}:app.py"), "VALUE = 2")
        self.assertTrue(self.db.execute("SELECT resolved FROM inbox_events WHERE id=1144").fetchone()[0])
        self.restart()
        restore_predecessor_pauses(self.disp)
        self.assertEqual(len(self.store.list_runs_for_item(ITEM)), 2)
        self.assertFalse(self.store.list_reviews(item=ITEM))
        self.assertIsNone(self.store.landing_review(self.item))
        for name in conflicts:
            (self.wt / name).write_text(self.pair.replace("1", "9") if name == "pair.py" else "VALUE = 9\n")
        _git(self.wt, "add", ".")
        resolved = self.commit(self.wt, "app.py", "VALUE = 9\n", "preserve both changes")
        self.exit(run_id)
        outcome, = self.poll()
        self.assertIn("split_recommendation", outcome["reviewer_error"])
        self.assertFalse(self.store.list_reviews(item=ITEM))
        self.assertFalse(self.disp._select_ready_to_land_batch())
        diffs = []

        def approve(prompt, row, diff):
            self.assertIn("split_recommendation", prompt)
            diffs.append(diff.strip())
            return '{"verdict":"approve","notes":"checked","split_recommendation":"Keep the shared fix together"}'

        self.poll(approve)
        self.assertEqual(self.store.get_run(run_id)["changed_files_count"], 31)
        self.assertEqual(diffs, [_git(self.repo, "diff", "--no-renames", master, resolved)])
        review = self.store.landing_review(self.item)
        self.assertEqual((review["run_id"], review["review_base_sha"], review["review_head_sha"]),
                         (run_id, master, resolved))
        self.assertFalse(self.disp.land_ready_batch(merge_and_gate_fn=self.fail).landed)
        self.store.set_item_hold_landing(ITEM, False)
        outcome = self.land("from pathlib import Path; assert Path('app.py').read_text().strip() == 'VALUE = 9'")
        self.assertTrue(outcome.landed, outcome.reason)
        self.assertEqual(_git(self.remote, "show", "master:app.py"), "VALUE = 9")
