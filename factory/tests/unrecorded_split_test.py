"""Parents split before split records existed close through the ordinary completion review."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

from factory.bandit import PoolQuotaSnapshot
from factory.config import FactoryConfig
from factory.dispatcher import Dispatcher
from factory.retrospective_split import (
    COMPLETION_HOLD, admission_allowed, execute_split_item, get_split, landed_chain, reconcile_unrecorded_splits,
)
from factory.spec import validate_acceptance_spec
from factory.split_review import _factory_revision
from factory.state import FactoryStore

PARENT = "row-checks"
RETRO = "retro-run-row-checks-r12"
SLICES = [f"{PARENT}-S{i}" for i in range(1, 5)]
REJECTED = "f" * 40
QUOTAS = {pool: PoolQuotaSnapshot(pool, 90.0, 4.0) for pool in ("codex", "agy")}


def spec_text(item, outcome="Check stored rows"):
    return (f"item: {item}\nallowed_languages: rust\nOutcome: {outcome}\nNon-goals: Preserve existing behavior.\n"
            "Sketch: Validate rows at one boundary.\nAcceptance: Focused row checks pass.\n")


class UnrecordedSplitTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.repo = root / "repo"
        self.repo.mkdir()
        self.git("init")
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.com")
        self.master = self.commit("base")
        self.cfg = FactoryConfig(
            repo_root=self.repo, worktrees_root=root / "worktrees", state_db_path=root / "state.db",
            score_gaps_dir=root / "gaps", runs_dir=root / "runs", fetch_origin_on_worktree_setup=False,
            cargo_offload_dir=root / "cargo-offload",
            reviewer_commands={"codex": ("unused",), "agy": ("unused",)},
        )
        self.store = FactoryStore(self.cfg.state_db_path)
        self.addCleanup(self.store.close)
        self.dispatcher = Dispatcher(self.cfg, self.store)

    # --- helpers -----------------------------------------------------------------------------
    def git(self, *args):
        return subprocess.check_output(["git", "-C", str(self.repo), *args], text=True, stderr=subprocess.PIPE).strip()

    def commit(self, name):
        (self.repo / f"{name}.rs").write_text(f"// {name}\n")
        self.git("add", ".")
        self.git("commit", "-m", name)
        head = self.git("rev-parse", "HEAD")
        self.git("update-ref", "refs/remotes/origin/master", head)
        return head

    def sql(self, statement, *args):
        with self.store._conn:
            return self.store._conn.execute(statement, args).fetchall()

    def install(self, item, approved_by, depends_on=()):
        self.store.upsert_item(item, item)
        self.store.attach_spec(validate_acceptance_spec(spec_text(item), approved_by=approved_by))
        self.store.set_item_edges(item, depends_on=list(depends_on))

    def land(self, item):
        base = self.git("rev-parse", "HEAD")
        head = self.commit(item)
        self.store.record_landing_receipt(candidate_sha=head, tree_sha=self.git("rev-parse", "HEAD^{tree}"),
                                          base_sha=base, items=[item])
        self.store.record_landing(candidate_sha=head, landed_sha=head, items=[item], gate_exit_code=0, duration_sec=1)
        self.store.update_item_state(item, status="landed", head_sha=head)

    def land_through_nested_split(self, item):
        """Close `item` on its own completion review, so it has no landing receipt of its own."""
        nested = [f"{item}-N{i}" for i in (1, 2)]
        execute_split_item(self.store, item, [
            {"item": child, "title": child, "task_class": "standard", "depends_on": [], "spec_text": spec_text(child)}
            for child in nested
        ], retro_id=f"retro-{item}")
        for child in nested:
            self.land(child)
        head = self.store.get_item(nested[-1]).head_sha
        self.sql("UPDATE retrospective_splits SET completion_review_json=? WHERE parent=?",
                 json.dumps({"landed_sha": head, "spec_sha256": self.store.get_item(item).spec_sha256}), item)
        self.store.update_item_state(item, status="landed", head_sha=head)

    def stopped_parent(self):
        """A queued parent whose rejected round 12 ended in split_item."""
        self.install("contract", "Doug")
        self.land("contract")
        self.install(PARENT, "Doug", ["contract"])
        run_id = RETRO.removeprefix("retro-")
        self.store.record_run_start(run_id=run_id, item=PARENT, worktree_slug=PARENT, round_number=12,
                                    arm_key="standard:terra:high:codex", pool="codex", pid=123, pgid=123)
        self.store.finish_run_record(run_id, status="failed", exit_code=1, head_sha=REJECTED,
                                     failure_class="review_reject:bug")
        self.store.record_review(
            run_id=run_id, item=PARENT, reviewer_pool="agy", reviewer_model="astra",
            spec_sha256=self.store.get_item(PARENT).spec_sha256, diff_sha256="d" * 64, verdict="reject",
            rejection_reason="bug", notes="Crosses owners.", duration_sec=1, review_head_sha=REJECTED)
        self.sql("INSERT INTO retrospectives(retro_id,run_id,item,round_number,failure_class,root_cause_class,"
                 "pattern_key,timeline_json,local_rationality,whys_json,disposition,actions_json,status,created_at) "
                 "VALUES (?,?,?,12,'review_reject:bug','spec_too_large','oversized','[]','n/a','[]','split_item',"
                 "'[]','concluded',?)", RETRO, run_id, PARENT, time.time())
        self.store.update_item_state(PARENT, status="paused_diagnosis", round_count=12, branch_ref=f"factory/{PARENT}")
        self.requeue_parent()

    def requeue_parent(self):
        """The first split code did this before the store refused to requeue a stopped item."""
        self.sql("UPDATE work_items SET status='queued', consecutive_failures=0 WHERE item=?", PARENT)

    def legacy_split(self, *, unlanded=()):
        """Reproduce the rows the first auto-split code wrote: child items, parent edges and an audit event."""
        self.stopped_parent()
        for index, item in enumerate(SLICES):
            self.install(item, f"retro-split:{RETRO}", ["contract", *SLICES[max(0, index - 1):index]])
        self.store.set_item_edges(PARENT, depends_on=["contract", *SLICES])
        self.store.add_inbox_event(
            category="audit", item=PARENT,
            summary=f"Retrospective split {PARENT} into 4 bounded slices: {', '.join(SLICES)}",
            detail=f"Retrospective {RETRO} automatically decomposed oversized item without paging owner.")
        for index, item in enumerate(SLICES):
            if item not in unlanded:
                (self.land if index < 2 else self.land_through_nested_split)(item)

    def tick(self):
        with patch("factory.split_review.launch_claimed_role", return_value=True) as launch:
            summary = self.dispatcher.tick(quotas=QUOTAS, base_sha=self.master, now=1000.0)
        self.assertEqual(list(summary.dispatched), [])
        return [call.args[-1] for call in launch.call_args_list]

    def records(self):
        """Every row a registration writes, plus the events reported for the parent."""
        return (self.store.get_item(PARENT),
                [tuple(row) for row in self.sql("SELECT * FROM retrospective_splits ORDER BY parent")],
                [tuple(row) for row in self.sql("SELECT * FROM retrospective_slices ORDER BY parent, position")],
                [tuple(row) for row in self.sql("SELECT * FROM inbox_events WHERE item=? ORDER BY id", PARENT)])

    def plumbing(self):
        return [row["summary"] for row in self.sql(
            "SELECT summary FROM inbox_events WHERE item=? AND category='factory_plumbing'", PARENT)]

    def assert_refused(self, reason=None):
        """The parent and split tables stay as they were, and a reason is reported at most once."""
        before = self.records()
        for _ in range(2):
            reconcile_unrecorded_splits(self.store, self.repo)
        after = self.records()
        self.assertEqual(after[:3], before[:3])
        self.assertIsNone(get_split(self.store, PARENT))
        summaries = self.plumbing()
        self.assertEqual(len(summaries), 0 if reason is None else 1, summaries)
        if reason is not None:
            self.assertIn(RETRO, summaries[0])
            self.assertIn(reason, summaries[0])

    # --- registration ------------------------------------------------------------------------
    def test_landed_legacy_split_is_registered_once_and_selected_for_completion_review(self):
        self.legacy_split()
        self.assertIsNotNone(self.store.recovery_stop(PARENT))
        seal = self.store.get_item(PARENT).spec_sha256
        head = self.store.get_item(SLICES[-1]).head_sha
        expected = ["review-split", "--parent", PARENT, "--landed-sha", head,
                    "--factory-revision", _factory_revision()]
        self.assertEqual(self.tick(), [expected])

        parent = self.store.get_item(PARENT)
        self.assertEqual((parent.status, parent.park_reason), ("paused_escalated", COMPLETION_HOLD))
        self.assertEqual((parent.spec_sha256, parent.depends_on), (seal, ("contract", *SLICES)))
        self.assertFalse(admission_allowed(self.store, PARENT))
        split = get_split(self.store, PARENT)
        self.assertEqual(
            (split["retro_id"], split["spec_sha"], split["rejected_head"], split["rejected_branch"],
             split["completion_review_json"]),
            (RETRO, seal, REJECTED, f"factory/{PARENT}", None))
        rows = self.sql("SELECT * FROM retrospective_slices WHERE parent=? ORDER BY position", PARENT)
        stored = [self.store.get_item(item) for item in SLICES]
        self.assertEqual([(r["item"], r["position"], r["spec_sha"], json.loads(r["depends_on_json"])) for r in rows],
                         [(s.item, i, s.spec_sha256, list(s.depends_on)) for i, s in enumerate(stored)])
        self.assertEqual(landed_chain(self.store, self.repo, PARENT), tuple((s.item, s.head_sha) for s in stored))
        hold, = self.sql("SELECT * FROM inbox_events WHERE item=? AND summary=?", PARENT, COMPLETION_HOLD)
        self.assertEqual((hold["category"], hold["push_notify"], hold["resolved"]), ("needs_you", 0, 0))
        self.assertEqual(hold["detail"], f"Retrospective {RETRO}. Factory will schedule independent review of the "
                                         f"entire sealed parent spec ({seal}) after {SLICES[-1]} lands.")
        self.assertEqual(self.plumbing(), [])

        before = self.records()
        self.assertEqual(self.tick(), [expected])
        self.assertEqual(self.records(), before)

    def test_a_split_recorded_by_the_current_code_is_unchanged(self):
        self.stopped_parent()
        ids = execute_split_item(self.store, PARENT, [
            {"item": item, "title": item, "task_class": "standard", "depends_on": [], "spec_text": spec_text(item)}
            for item in SLICES
        ], retro_id=RETRO)
        for item in ids:
            self.land(item)
        def assert_unchanged():
            before = self.records()
            reconcile_unrecorded_splits(self.store, self.repo)
            self.assertEqual(self.records(), before)

        assert_unchanged()
        # Its own record still stands if something requeues the parent and a later retrospective stops it again.
        self.requeue_parent()
        assert_unchanged()
        self.sql("UPDATE retrospectives SET created_at=? WHERE item=?", time.time(), PARENT)
        self.assertIsNotNone(self.store.recovery_stop(PARENT))
        assert_unchanged()

    # --- refusals ----------------------------------------------------------------------------
    def test_an_unlanded_slice_waits_without_an_event(self):
        self.legacy_split(unlanded=SLICES[-1:])
        self.assert_refused()

    def test_an_active_run_or_worktree_lock_waits_without_an_event(self):
        self.legacy_split()
        for table, status in (("runs", "running"), ("runs", "reviewing"), ("worktree_locks", None)):
            with self.subTest(table=table, status=status):
                if status:
                    self.store.record_run_start(run_id=status, item=PARENT, worktree_slug=PARENT, round_number=13,
                                                arm_key="standard:terra:high:codex", pid=1, pgid=1)
                    self.sql("UPDATE runs SET status=? WHERE run_id=?", status, status)
                else:
                    self.sql("INSERT INTO worktree_locks VALUES (?,?,'held',1,1,1,1)", PARENT, PARENT)
                self.requeue_parent()
                self.assert_refused()
                self.sql(f"DELETE FROM {table} WHERE item=? AND run_id<>?", PARENT, RETRO.removeprefix("retro-"))

    def test_a_changed_parent_seal_is_refused(self):
        self.legacy_split()
        self.store.attach_spec(validate_acceptance_spec(spec_text(PARENT, "Check rows differently"),
                                                        approved_by="Doug"))
        self.assert_refused("the approved parent seal is not the one reviewed")

    def test_spec_text_that_does_not_match_its_seal_is_refused(self):
        self.legacy_split()
        for item in (PARENT, SLICES[1]):
            with self.subTest(item=item):
                self.sql("DELETE FROM inbox_events WHERE category='factory_plumbing'")
                self.sql("UPDATE work_items SET spec_text=spec_text || 'x' WHERE item=?", item)
                self.assert_refused(f"the stored spec of {item} does not match its seal")
                self.sql("UPDATE work_items SET spec_text=? WHERE item=?", spec_text(item), item)

    def test_a_broken_slice_order_is_refused(self):
        self.legacy_split()
        self.store.set_item_edges(SLICES[2], depends_on=["contract", SLICES[0]])
        self.assert_refused("do not form a single dependency chain")

    def test_a_slice_missing_from_the_recorded_split_is_refused(self):
        # Approving the last slice again leaves the other three as a valid but incomplete chain.
        self.legacy_split()
        self.sql("UPDATE work_items SET spec_approved_by='Doug' WHERE item=?", SLICES[-1])
        self.assert_refused("its slices differ from the ones recorded")

    def test_unverified_landings_are_refused_until_master_contains_them(self):
        self.legacy_split()
        head = self.git("rev-parse", "HEAD")
        self.git("update-ref", "refs/remotes/origin/master", self.master)
        self.assert_refused("no verified chain of landings on master")
        self.git("update-ref", "refs/remotes/origin/master", head)
        reconcile_unrecorded_splits(self.store, self.repo)
        self.assertIsNotNone(get_split(self.store, PARENT))
        refusal, = self.sql("SELECT resolved FROM inbox_events WHERE item=? AND category='factory_plumbing'", PARENT)
        self.assertTrue(refusal["resolved"])

    def test_an_atomic_group_parent_is_refused(self):
        self.legacy_split()
        self.store.set_item_edges(PARENT, atomic_group="release")
        self.assert_refused("outside atomic groups")

    def test_duplicate_dependency_entries_cannot_register_a_single_slice(self):
        self.stopped_parent()
        self.install(SLICES[0], f"retro-split:{RETRO}", ["contract"])
        self.land(SLICES[0])
        self.sql("UPDATE work_items SET depends_on_json=? WHERE item=?",
                 json.dumps(["contract", SLICES[0], SLICES[0]]), PARENT)
        self.assert_refused("stopped it with split_item and no split is recorded")

    def test_rejected_head_requires_verified_run_or_review_provenance(self):
        self.legacy_split()
        run_id = RETRO.removeprefix("retro-")
        unrelated = "e" * 40
        self.sql("UPDATE work_items SET head_sha=? WHERE item=?", unrelated, PARENT)

        # Missing head on both run and review must not fall back to parent.head_sha.
        self.sql("UPDATE runs SET head_sha=NULL WHERE run_id=?", run_id)
        self.sql("UPDATE reviews SET review_head_sha=NULL WHERE run_id=?", run_id)
        self.assert_refused("do not identify one rejected head")

        # Conflicting heads between run and review must also refuse.
        self.sql("DELETE FROM inbox_events WHERE category='factory_plumbing'")
        self.sql("UPDATE runs SET head_sha=? WHERE run_id=?", "a" * 40, run_id)
        self.sql("UPDATE reviews SET review_head_sha=? WHERE run_id=?", "b" * 40, run_id)
        self.assert_refused("do not identify one rejected head")

        # When run lacks a head but review identifies one, use the review head (not parent.head_sha).
        self.sql("UPDATE runs SET head_sha=NULL WHERE run_id=?", run_id)
        self.sql("UPDATE reviews SET review_head_sha=? WHERE run_id=?", REJECTED, run_id)
        reconcile_unrecorded_splits(self.store, self.repo)
        split = get_split(self.store, PARENT)
        self.assertIsNotNone(split)
        self.assertEqual(split["rejected_head"], REJECTED)

    # --- visibility --------------------------------------------------------------------------
    def test_a_stop_without_slices_still_blocks_dispatch_and_is_reported_once(self):
        self.stopped_parent()
        self.store.upsert_item("blocker", "Unlanded prerequisite", requires_spec=False)
        self.store.update_item_state("blocker", status="paused_diagnosis")
        self.store.set_item_edges(PARENT, depends_on=["contract", "blocker"])
        self.assertEqual(self.tick(), [])
        self.assertEqual(self.plumbing(), [], "an ordinary dependency wait is not a stall")

        self.store.update_item_state("blocker", status="landed")
        before = self.store.get_item(PARENT)
        for _ in range(2):
            self.assertEqual(self.tick(), [])
        self.assertEqual(self.store.get_item(PARENT), before)
        self.assertIsNone(get_split(self.store, PARENT))
        self.assertIsNotNone(self.store.recovery_stop(PARENT))
        summary, = self.plumbing()
        self.assertIn(f"{RETRO} stopped it with split_item and no split is recorded", summary)


if __name__ == "__main__":
    unittest.main()
