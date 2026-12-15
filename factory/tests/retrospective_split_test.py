import json
from pathlib import Path
import re
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from factory.bandit import PoolQuotaSnapshot
from factory.config import FactoryConfig
from factory.dispatcher import Dispatcher
from factory.retrospective import execute_split_item
from factory.retrospective_split import complete_split, get_split
from factory.reviewer import review_completed_run
from factory.spec import validate_acceptance_spec
from factory.split_event_570 import PARENT, REJECTED_HEAD, RETROSPECTIVE, recover_event_570
from factory.state import FactoryStore


class RetrospectiveSplitTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.repo = root / "repo"
        self.repo.mkdir()
        self.git("init")
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.com")
        self.master = self.commit("compiler.rs", "fn before() {}\n")
        self.git("update-ref", "refs/remotes/origin/master", self.master)
        self.cfg = FactoryConfig(
            repo_root=self.repo, worktrees_root=root / "worktrees", state_db_path=root / "state.db",
            score_gaps_dir=root / "gaps", runs_dir=root / "runs", fetch_origin_on_worktree_setup=False,
        )
        self.store = FactoryStore(self.cfg.state_db_path)
        self.addCleanup(self.store.close)
        self.dispatcher = Dispatcher(self.cfg, self.store)
        self.quotas = {"codex": PoolQuotaSnapshot("codex", 80.0, 4.0), "agy": PoolQuotaSnapshot("agy", 80.0, 4.0)}
        self.store.upsert_item(PARENT, "Extract compiler layers")
        self.spec = validate_acceptance_spec(
            f"item: {PARENT}\nallowed_languages: rust\nOutcome: Extract compiler layers\n"
            "Non-goals: Preserve equality semantics\nSketch: Separate symbolic, IR, Stage A and closure\n"
            "Acceptance: Verify the original compiler behavior at the final landing\n",
            approved_by="Doug",
        )
        self.store.attach_spec(self.spec)
        self.store.update_item_state(
            PARENT, status="paused_diagnosis", round_count=2, consecutive_failures=2,
            branch_ref=f"factory/{PARENT}", head_sha=REJECTED_HEAD, review_verdict="reject",
        )
        with self.store._conn:
            self.store._conn.execute(
                """INSERT INTO inbox_events(id,category,item,summary,detail,created_at)
                   VALUES(570,'audit','_fleet','Compiler split decision',?,0)""",
                (f"Five ordered slices for {PARENT}",),
            )

    def git(self, *args):
        return subprocess.check_output(
            ["git", "-C", str(self.repo), *args], text=True, stderr=subprocess.PIPE,
        ).strip()

    def commit(self, name, text):
        (self.repo / name).write_text(text)
        self.git("add", "--", name)
        self.git("commit", "-m", name)
        return self.git("rev-parse", "HEAD")

    def eligible(self):
        return [row.item for row in self.dispatcher.select_dispatchable_items(quotas=self.quotas)]

    def test_event_570_dispatches_only_from_landed_bases_and_closes_only_after_review(self):
        for item in ("html", "testgen", "stage-2", "postgres", "throughput"):
            self.store.upsert_item(item, item, requires_spec=False, hold_landing=item == "postgres")
        for item in ("html", "testgen", "stage-2"):
            self.store.set_item_edges(item, depends_on=[PARENT])
        self.store.update_item_state("stage-2", status="paused_diagnosis")
        self.store.update_item_state("postgres", status="ready_to_land")
        self.store.update_item_state("throughput", status="parked_for_doug")
        holds = {item: self.store.get_item(item) for item in ("stage-2", "postgres", "throughput")}

        children = recover_event_570(self.store)
        self.assertEqual(recover_event_570(self.store), children)
        self.assertEqual([self.store.get_item(item).title for item in children], [
            "Separate symbolic work from closure drivers", "Remove the remaining reverse dependencies",
            "Extract IR while preserving constructor authority", "Extract Stage A", "Extract closure",
        ])
        parent = self.store.get_item(PARENT)
        self.assertEqual((parent.status, parent.head_sha, parent.round_count), ("paused_escalated", REJECTED_HEAD, 2))
        self.assertEqual((get_split(self.store, PARENT)["retro_id"], get_split(self.store, PARENT)["source_event"]),
                         (RETROSPECTIVE, 570))

        review = {
            "spec_sha256": self.spec.spec_sha256, "landed_sha": self.master, "verdict": "approve",
            "full_spec_verified": True, "reviewer": "Independent reviewer",
            "verification_evidence": "Checked all parent outcomes against the final compiler and its tests.",
        }
        expected_base = self.master
        for index, child in enumerate(children):
            self.assertEqual(self.eligible(), [child])
            dispatch_one = self.dispatcher.dispatch_one

            def launch_stub(item, **kwargs):
                return dispatch_one(item, **kwargs, launcher=lambda *_: (4100 + index, 4100 + index))

            with patch.object(self.dispatcher, "dispatch_one", side_effect=launch_stub) as launch:
                run_ids = self.dispatcher._dispatch_eligible_batch(
                    quotas=self.quotas, host_overloaded=False, explicit_base_sha=REJECTED_HEAD,
                    cached_default_base=[], now=None,
                )
                self.assertEqual(launch.call_args.kwargs["base_sha"], expected_base)
            sha = self.commit(f"slice{index}.rs", f"fn extracted_{index}() {{}}\n")
            self.store.finish_run_record(run_ids[0], status="succeeded", exit_code=0, head_sha=sha)
            self.store.update_item_state(child, status="ready_to_land", head_sha=sha)
            self.assertEqual(self.eligible(), [])
            with self.assertRaisesRegex(ValueError, "final landed SHA"):
                complete_split(self.store, self.repo, PARENT, {**review, "landed_sha": sha})

            self.store.record_landing(candidate_sha=sha, landed_sha=sha, items=[child], gate_exit_code=0, duration_sec=1)
            self.store.update_item_state(child, status="landed", head_sha=sha)
            if index < len(children) - 1:
                self.assertEqual(self.eligible(), [])
            self.git("update-ref", "refs/remotes/origin/master", sha)
            expected_base = sha
            # A newer master does not replace the pinned predecessor landing.
            later = self.commit(f"unrelated{index}.rs", f"fn unrelated_{index}() {{}}\n")
            self.git("update-ref", "refs/remotes/origin/master", later)

        self.assertEqual(self.eligible(), [])
        with self.assertRaisesRegex(ValueError, "verification evidence"):
            complete_split(self.store, self.repo, PARENT, {**review, "full_spec_verified": False})
        with self.assertRaisesRegex(ValueError, "sealed parent spec"):
            complete_split(self.store, self.repo, PARENT, {**review, "spec_sha256": "stale"})
        with self.assertRaisesRegex(ValueError, "final landed SHA"):
            complete_split(self.store, self.repo, PARENT, {**review, "landed_sha": later})
        self.assertEqual(complete_split(self.store, self.repo, PARENT, {**review, "landed_sha": sha}), sha)
        self.assertEqual(set(self.eligible()), {"html", "testgen"})
        self.assertEqual(get_split(self.store, PARENT)["rejected_head"], REJECTED_HEAD)
        self.assertEqual({item: self.store.get_item(item) for item in holds}, holds)

    def test_rejects_invalid_plan_before_any_slice_can_dispatch(self):
        def slice_spec(item, depends_on):
            return {
                "item": item, "title": item, "task_class": "standard", "depends_on": depends_on,
                "spec_text": f"item: {item}\nallowed_languages: rust\nOutcome: Extract helper\n"
                             "Non-goals: Change behavior\nSketch: Move helper\nAcceptance: Tests pass",
            }
        before = self.store.get_item(PARENT)
        with self.assertRaisesRegex(ValueError, "missing or circular prerequisite"):
            execute_split_item(self.store, PARENT, [slice_spec("a", []), slice_spec("b", ["b"])], retro_id="bad")
        self.assertEqual(self.store.get_item(PARENT), before)
        self.assertIsNone(self.store.get_item("a"))

    def test_small_slice_requires_a_receipt_for_the_entire_patch(self):
        child = recover_event_570(self.store)[0]
        sha = self.commit("compiler.rs", "fn after() {}\n")
        calls = []

        def reviewer(prompt, _item, diff):
            receipt = re.search(r'"reviewed_part"\s*:\s*"([a-f0-9]{64})"', prompt)
            if receipt:
                calls.append(diff)
            return json.dumps({"verdict": "approve", "rejection_reason": "none", "notes": "Read the patch",
                               "reviewed_part": receipt.group(1) if receipt and accept_part else ""})

        for accept_part in (False, True):
            with self.subTest(accept_part=accept_part):
                result = review_completed_run(
                    config=self.cfg, store=self.store, item=self.store.get_item(child), run_id=f"run-{accept_part}",
                    worktree_path=self.repo, base_sha=self.master, head_sha=sha, worker_pool="codex", reviewer_fn=reviewer,
                )
                self.assertEqual(result.verdict, "approve" if accept_part else "reject")
        self.assertTrue(calls)
        self.assertEqual(calls[-1].strip(), self.git("diff", "--no-renames", self.master, sha))
