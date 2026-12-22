"""Migration, admission and worker accounting for held pre-identity approvals."""

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from factory.bandit import PoolQuotaSnapshot
from factory.config import FactoryConfig, load_config
from factory.dispatcher import Dispatcher
from factory.landing_recovery import recover_landing_reviews
from factory.retrospective import run_retrospective_for_run
from factory.reviewed_handoffs import decide, digest, reconcile, register
from factory.reviewer import review_completed_run, review_diff_sha256
from factory.spec import validate_acceptance_spec
from factory.state import FactoryStore
from factory.tests.chair_test import _spec_text
from factory.tests.factory_live_test import _init_git_repo_with_origin, _rebased_worker
from factory.tests.retrospective_test import _sample_retro_json
from factory.tests.review_coverage_test import PATCH_RE
from factory.worker import LandingReviewRefusal, build_real_merge_and_gate_fn


class LandingReviewRecoveryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo, self.remote, self.base = _init_git_repo_with_origin(self.root)
        self.cfg = FactoryConfig.default_for_root(self.root, repo_root=self.repo)
        self.quotas = {"codex": PoolQuotaSnapshot("codex", 90, 4)}
        self.open_store()
        self.addCleanup(lambda: self.store.close())
        self.log = self.root / "gates"
        self.script = self.root / "gate.py"
        self.script.write_text(
            "from pathlib import Path\nimport sys\n"
            "with Path(sys.argv[1]).open('a') as log:\n"
            "    print(*sorted(p.stem for p in Path('docs/designs').glob('*.md')), file=log)\n"
            "sys.exit(int(sys.argv[2]))\n")

    def open_store(self):
        self.store = FactoryStore(self.cfg.state_db_path)
        self.disp = Dispatcher(self.cfg, self.store)

    def git(self, repo, *args):
        return subprocess.check_output(["git", "-C", str(repo), *args], text=True, stderr=subprocess.PIPE).strip()

    def candidate(self, name="contract", *, held=False, exact=False):
        wt = self.cfg.worktrees_root / name
        self.git(self.repo, "worktree", "add", "-b", f"factory/{name}", str(wt), self.base)
        path = wt / "docs" / "designs" / f"{name}.md"
        path.parent.mkdir(parents=True)
        path.write_text(f"# Approved proposal for {name}\n")
        self.git(wt, "add", ".")
        self.git(wt, "commit", "-m", name)
        head = self.git(wt, "rev-parse", "HEAD")
        self.store.upsert_item(name, name, pipeline_stage="design", hold_landing=held)
        spec = validate_acceptance_spec(_spec_text().replace("item: eng", f"item: {name}"), approved_by="owner")
        self.store.attach_spec(spec)
        run = f"run-{name}"
        self.store.record_run_start(run_id=run, item=name, worktree_slug=name, round_number=1, stage="design",
            arm_key="architectural_design:astra:high:codex", pool="codex", pid=0, pgid=0, base_sha=self.base)
        review = self.store.record_review(run_id=run, item=name, stage="design_review", reviewer_pool="agy",
            reviewer_model="reviewer", spec_sha256=spec.spec_sha256, diff_sha256=review_diff_sha256(wt, self.base, head),
            verdict="approve", rejection_reason="none", notes="original", duration_sec=1,
            review_base_sha=self.base if exact else None, review_head_sha=head if exact else None)
        self.disp.complete_run(run, exit_code=0, branch_ref=f"refs/heads/factory/{name}", head_sha=head,
                               completed_design_text=path.read_text(), design_approved_by="reviewer")
        self.assertEqual(self.store.get_item(name).pipeline_stage, "build")
        return review

    def gate(self, rc=0):
        return build_real_merge_and_gate_fn(self.cfg, self.store,
            gate_cmd=(sys.executable, "-B", str(self.script), str(self.log), str(rc)))

    def rejected_rebase(self):
        wt, base, upstream, head = _rebased_worker(self.cfg, self.store)
        # Reproduce the old mechanical rejection, including its unbound review row.
        old = review_completed_run(config=self.cfg, store=self.store, run_id="run",
            item=self.store.get_item("target"), base_sha=base, head_sha=head,
            worktree_path=wt, worker_pool="codex", reviewer_fn=self.fail)
        self.assertEqual(old.rejection_reason, "language_violation")
        with self.store._conn:
            self.store._conn.execute("UPDATE reviews SET review_base_sha=NULL, review_head_sha=NULL")
        self.disp.complete_run("run", exit_code=1, head_sha=head, failure_signature="review_reject:language_violation",
                               input_tokens=123, changed_files_count=len(old.changed_paths))
        diagnosis = json.loads(_sample_retro_json(pattern_key="stale_dispatch_base_after_worker_rebase",
                                                  disposition="factory_or_harness_fix"))
        diagnosis["root_cause_class"] = "factory_bug"

        def promoted(*args, **kwargs):
            with self.store._conn:
                self.store._conn.execute(
                    """INSERT INTO self_repairs(repair_id,retro_id,item,attempt,status,commit_sha,review_verdict,
                       test_rc,created_at) VALUES ('repair','retro-run','target',1,'landed',?,'approve',0,1)""",
                    ("b" * 40,))
            return dict(status="landed", commit_sha="b" * 40)

        run_retrospective_for_run(self.cfg, self.store, self.store.get_run("run"),
            invoke=lambda *a, **kw: (json.dumps(diagnosis), "agy", "reviewer"), self_repair_fn=promoted)
        return base, upstream, head, self.store.latest_review_for_item("target")

    def test_promoted_repair_reopens_only_the_review_and_never_reuses_the_old_range(self):
        base, upstream, head, source = self.rejected_rebase()
        calls = []

        def approve(prompt, row, diff):
            calls.append(row.item)
            self.assertIn("target.rs", diff)
            self.assertIn("item registration", diff)
            self.assertNotIn("release.md", diff)
            return '{"verdict":"approve","notes":"Independent review of the entire candidate"}'

        tick = self.disp.tick(quotas=self.quotas, reviewer_fn=approve, merge_and_gate_fn=self.fail)
        self.assertEqual(tick.dispatched, ())
        self.assertEqual(calls, ["target"])
        fresh, original = self.store.list_reviews(item="target")
        self.assertEqual(original, source)
        self.assertEqual(self.store.review_handoff("run")["source_review_id"], source["id"])
        self.assertEqual((fresh["review_base_sha"], fresh["review_head_sha"], fresh["diff_sha256"]),
                         (upstream, head, review_diff_sha256(self.repo, upstream, head)))
        run, = self.store.list_runs()
        self.assertEqual((run["input_tokens"], run["changed_files_count"], run["status"]), (123, 2, "succeeded"))
        row = self.store.get_item("target")
        self.assertEqual((row.status, row.round_count, row.hold_landing), ("ready_to_land", 2, True))
        self.store.set_item_hold_landing("target", False)
        for key, value in (("review_base_sha", base), ("diff_sha256", original["diff_sha256"])):
            with self.store._conn:
                self.store._conn.execute(f"UPDATE reviews SET {key}=? WHERE id=?", (value, fresh["id"]))
            self.assertFalse(self.disp.land_ready_batch(merge_and_gate_fn=self.fail).landed)
            with self.store._conn:
                self.store._conn.execute(f"UPDATE reviews SET {key}=? WHERE id=?", (fresh[key], fresh["id"]))
        self.assertTrue(self.disp.land_ready_batch(merge_and_gate_fn=self.gate()).landed)

    def test_repair_cannot_reopen_a_different_rejected_patch(self):
        self.rejected_rebase()
        with self.store._conn:
            self.store._conn.execute("UPDATE reviews SET diff_sha256=?", ("f" * 64,))
        tick = self.disp.tick(quotas=self.quotas, reviewer_fn=self.fail, merge_and_gate_fn=self.fail)
        self.assertEqual(tick.dispatched, ())
        row = self.store.get_item("target")
        self.assertEqual((row.status, row.round_count), ("paused_diagnosis", 2))
        self.assertEqual(self.store.get_run("run")["status"], "failed")
        self.assertIsNone(self.store.review_handoff("run"))

    def test_migration_hold_release_and_fresh_design_review(self):
        source = self.candidate(held=True)
        sibling = self.candidate("sibling", held=True)
        self.candidate("ready")
        self.store.set_item_edges("sibling", depends_on=["contract"])
        original = self.store.get_run("run-contract")
        before = self.store.get_item("contract")
        # Reopen a database whose reviews actually predate the two columns.
        with self.store._conn:
            for column in ("review_base_sha", "review_head_sha"):
                self.store._conn.execute(f"ALTER TABLE reviews DROP COLUMN {column}")
        self.store.close()
        self.open_store()
        events = {e["item"]: e["detail"] for e in self.store.list_inbox_events()}
        self.assertIn("ready", events)
        for item, identity in (("contract", source), ("sibling", sibling)):
            for field in (f"run=run-{item}", f"review_id={identity}", "review_base_sha", "review_head_sha"):
                self.assertIn(field, events[item])
        self.assertEqual(self.store.get_item("contract"), before)
        self.store.set_item_hold_landing("ready", True)
        self.assertEqual(recover_landing_reviews(self.disp, quotas=self.quotas, reviewer_fn=self.fail), [])
        self.store.set_item_hold_landing("contract", False)
        released = self.store.get_item("contract")
        with self.assertRaisesRegex(LandingReviewRefusal, "missing review identity"):
            self.gate()([released])
        refused = self.disp.land_ready_batch(merge_and_gate_fn=self.fail)
        self.assertIn("missing review identity", refused.reason)
        self.assertFalse(refused.landed)
        self.assertFalse(self.log.exists())
        self.assertEqual(self.store.list_landings(), [])
        self.assertEqual(self.store.get_run("run-contract"), original)
        self.assertEqual(self.store.get_item("contract"), released)
        self.assertEqual(len(self.store.list_inbox_events()), 3)
        # Recovery does not require a surviving worker checkout.
        self.git(self.repo, "worktree", "remove", str(self.cfg.worktrees_root / "contract"))
        calls = []
        def reviewer(prompt, item, diff):
            self.assertEqual(item, released)
            self.assertIn(released.spec_sha256, prompt)
            self.assertIn("+# Approved proposal for contract", diff)
            self.assertFalse(self.log.exists())
            calls.append(item.item)
            return json.dumps(dict(verdict="approve", notes="Read the exact contract"))
        tick = self.disp.tick(quotas=self.quotas, reviewer_fn=reviewer, merge_and_gate_fn=self.gate())
        self.assertEqual(tick.dispatched, ())
        self.assertEqual(calls, ["contract"])
        self.assertTrue(tick.land_outcome.landed, tick)
        self.assertEqual(self.log.read_text(), "contract\n")
        self.assertEqual(self.store.get_run("run-contract"), original)
        fresh, legacy = self.store.list_reviews(item="contract")
        self.assertEqual((legacy["id"], legacy["review_base_sha"], legacy["review_head_sha"]), (source, None, None))
        self.assertEqual((fresh["review_base_sha"], fresh["review_head_sha"], fresh["stage"]),
                         (self.base, released.head_sha, "design_review"))
        for key in ("run_id", "spec_sha256", "diff_sha256"):
            self.assertEqual(fresh[key], legacy[key])
        self.assertEqual(self.git(self.remote, "show", "master:docs/designs/contract.md"), released.design_text.strip())
        self.assertTrue(self.store.get_item("sibling").hold_landing)
        self.assertEqual(self.store.get_item("sibling").depends_on, ("contract",))

    def test_isolation_preserves_atomic_group_and_dependents_and_charges_real_failure(self):
        self.candidate()
        for item in ("peer", "dependent", "unrelated"):
            self.candidate(item, exact=True)
        for item in ("contract", "peer"):
            self.store.set_item_edges(item, atomic_group="pair")
        self.store.set_item_edges("dependent", depends_on=["peer"])
        before = [self.store.get_item(i) for i in ("contract", "peer", "dependent")]
        result = self.disp.land_ready_batch(merge_and_gate_fn=self.gate(1))
        self.assertEqual(result.items, ("unrelated",))
        self.assertEqual(result.gate_exit_code, 1)
        self.assertEqual(self.log.read_text(), "unrelated\n")
        self.assertEqual(self.store.get_run("run-unrelated")["failure_class"], "gate_rc:1")
        self.assertEqual(self.store.get_item("unrelated").consecutive_failures, 1)
        self.candidate("clean", exact=True)
        result = self.disp.land_ready_batch(merge_and_gate_fn=self.gate())
        self.assertEqual(result.items, ("clean",))
        self.assertTrue(result.landed)
        for row in before:
            self.assertEqual(self.store.get_item(row.item), row)
            self.assertEqual(self.store.get_run("run-" + row.item)["status"], "succeeded")

    def test_mismatched_evidence_never_triggers_recovery_or_gate(self):
        source = self.candidate()
        original = self.store.list_reviews(item="contract")[0]
        for field in ("review_base_sha", "review_head_sha", "spec_sha256", "diff_sha256", "stage"):
            with self.subTest(field=field):
                with self.store._conn:
                    self.store._conn.execute(f"UPDATE reviews SET {field}=? WHERE id=?", ("f" * 40, source))
                self.assertEqual(recover_landing_reviews(self.disp, quotas=self.quotas, reviewer_fn=self.fail), [])
                result = self.disp.land_ready_batch(merge_and_gate_fn=self.gate())
                self.assertFalse(result.landed)
                self.assertFalse(self.log.exists())
                self.assertEqual(self.store.get_run("run-contract")["status"], "succeeded")
                with self.store._conn:
                    self.store._conn.execute(f"UPDATE reviews SET {field}=? WHERE id=?", (original[field], source))

    def test_exact_shas_with_wrong_digest_are_isolated_by_real_gate_preflight(self):
        bad = self.candidate(exact=True)
        self.candidate("clean", exact=True)
        with self.store._conn:
            self.store._conn.execute("UPDATE reviews SET diff_sha256=? WHERE id=?", ("f" * 64, bad))
        result = self.disp.land_ready_batch(merge_and_gate_fn=self.gate())
        self.assertEqual(result.items, ("clean",))
        self.assertEqual(self.log.read_text(), "clean\n")
        self.assertEqual(self.store.get_run("run-contract")["status"], "succeeded")
        self.assertTrue(any("diff_sha256 mismatch" in e["detail"] for e in self.store.list_inbox_events()))

    def test_fresh_rejection_is_final_and_never_dispatched_as_a_worker_failure(self):
        self.candidate()
        tick = self.disp.tick(quotas=self.quotas, merge_and_gate_fn=self.fail,
            reviewer_fn=lambda *_: '{"verdict":"reject","rejection_reason":"bug","notes":"Missing case"}')
        self.assertEqual(tick.dispatched, ())
        self.assertEqual(self.store.list_reviews(item="contract")[0]["verdict"], "reject")
        self.assertEqual(self.store.get_run("run-contract")["status"], "succeeded")
        self.assertEqual(recover_landing_reviews(self.disp, quotas=self.quotas, reviewer_fn=self.fail), [])
        self.assertFalse(self.disp.land_ready_batch(merge_and_gate_fn=self.fail).landed)

    def test_hold_during_review_prevents_publication_and_retries_are_bounded(self):
        self.candidate()
        def hold(*_):
            self.store.set_item_hold_landing("contract", True)
            return '{"verdict":"approve","notes":"Read everything"}'
        outcome = recover_landing_reviews(self.disp, quotas=self.quotas, reviewer_fn=hold, now=1)
        self.assertIn("reviewer_error", outcome[0])
        self.assertTrue(self.store.get_item("contract").hold_landing)
        self.store.set_item_hold_landing("contract", False)
        self.store.close()
        self.open_store()
        def outage(*_):
            raise RuntimeError("reviewer offline")
        outcome = recover_landing_reviews(self.disp, quotas=self.quotas, reviewer_fn=outage, now=100)
        self.assertIn("reviewer offline", outcome[0]["reviewer_error"])
        self.assertEqual(recover_landing_reviews(self.disp, quotas=self.quotas, reviewer_fn=self.fail, now=500), [])
        self.assertEqual(len(self.store.list_reviews(item="contract")), 1)
        self.assertEqual(self.store.get_run("run-contract")["status"], "succeeded")
        self.assertIsNone(self.store.landing_review(self.store.get_item("contract")))

    def test_chair_rejection_between_selection_and_publication_still_binds(self):
        source = self.candidate()
        def reject_elsewhere(prompt, item, diff):
            old = self.store.list_reviews(item=item.item)[0]
            pins = dict(run_id="another", item=item.item, stage=old["stage"], spec_sha256=item.spec_sha256,
                        rejection_reason="bug", duration_sec=1)
            self.store.record_review(**pins, reviewer_pool="agy", reviewer_model="reviewer", verdict="reject",
                notes="missing case", diff_sha256=old["diff_sha256"], update_item_verdict=False)
            self.store.record_chair_ruling(**pins, chair_pool="codex", chair_model="chair", final_verdict="reject",
                upheld=[{"finding": "missing case", "directive": "cover it"}], out_of_bounds=[],
                escalate_question=None, escalate_recommendation=None, chair_summary="upheld")
            return '{"verdict":"approve","notes":"Read everything"}'
        recover_landing_reviews(self.disp, quotas=self.quotas, reviewer_fn=reject_elsewhere)
        self.assertEqual(recover_landing_reviews(self.disp, quotas=self.quotas, reviewer_fn=self.fail), [])
        result = self.disp.land_ready_batch(merge_and_gate_fn=self.gate())
        self.assertIn("unresolved Chair rejection", result.reason)
        self.assertFalse(self.log.exists())
        self.assertEqual(self.store.latest_review_for_item("contract", run_id="run-contract")["id"], source)
        self.assertEqual(self.store.get_run("run-contract")["status"], "succeeded")

    def test_approved_handoff_accepts_only_its_own_linked_recovery(self):
        def pin(name, review_id):
            row = self.store.get_item(name)
            return dict(item=name, spec_sha256=row.spec_sha256, run_id="run-" + name, head_sha=row.head_sha,
                        review_id=review_id, depends_on=list(row.depends_on))
        source = pin("source", self.candidate("source", exact=True))
        self.assertTrue(self.disp.land_ready_batch(merge_and_gate_fn=self.gate()).landed)
        candidate = pin("contract", self.candidate(held=True))
        payload = dict(version=1, id="handoff", question="Accept?", choices=["Approve"], document="Proposal",
                       source=source, candidates=[candidate], amendments=[])
        register(self.store, payload, dict(payload_sha256=digest(payload), verdict="approve", reviewer="independent",
                                            notes="checked", exact_specs_reviewed=True))
        decide(self.store, "handoff", digest(payload), "approve", "Approved")
        reconcile(self.store)
        self.assertFalse(self.store.get_item("contract").hold_landing)
        self.assertTrue(any("missing review identity" in e["detail"] for e in self.store.list_inbox_events()))
        outcome = recover_landing_reviews(self.disp, quotas=self.quotas,
            reviewer_fn=lambda *_: '{"verdict":"approve","notes":"Reviewed"}')
        self.assertEqual(outcome[0]["review_verdict"], "approve")
        reconcile(self.store)
        self.assertTrue(self.disp.land_ready_batch(merge_and_gate_fn=self.gate()).landed)
        reconcile(self.store)
        handoff = self.store._conn.execute("SELECT * FROM reviewed_handoffs").fetchone()
        self.assertEqual(handoff["progress"], 1)
        self.assertEqual(json.loads(handoff["payload_json"]), payload)

    def test_detached_cold_review_uses_the_original_run(self):
        self.candidate()
        script = self.root / "reviewer.py"
        script.write_text(
            "import json, re, sys\nfrom pathlib import Path\nprompt = Path(sys.argv[1]).read_text()\n"
            f"token = re.search({PATCH_RE.pattern!r}, prompt)[1]\n"
            "print(json.dumps(dict(verdict='approve', notes='Checked', reviewed_patch=token)))\n")
        config = self.root / "config.json"
        config.write_text(json.dumps(dict(state_db_path=str(self.cfg.state_db_path), repo_root=str(self.repo),
            worktrees_root=str(self.cfg.worktrees_root), runs_dir=str(self.cfg.effective_runs_dir),
            pools={"codex": {}, "agy": {}}, reviewer_commands={"agy": [sys.executable, str(script), "{prompt_path}"]})))
        self.disp = Dispatcher(load_config(config), self.store)
        children = []
        popen = subprocess.Popen

        def launch(*args, **kwargs):
            process = popen(*args, **kwargs)
            if kwargs.get("start_new_session"):
                children.append(process)
            return process

        with patch("factory.worker.subprocess.Popen", side_effect=launch):
            started = recover_landing_reviews(self.disp, quotas=self.quotas, background_reviews=True, config_path=config)
        self.assertEqual(started[0]["landing_review"], "started")
        self.assertEqual(len(children), 1)
        session = self.cfg.effective_runs_dir / "run-contract" / "review-session.log"
        self.assertEqual(children[0].wait(timeout=10), 0, session.read_text())
        review = self.store.landing_review(self.store.get_item("contract"))
        self.assertIsNotNone(review, session.read_text())
        self.assertEqual((review["run_id"], review["review_base_sha"]), ("run-contract", self.base))
        self.assertEqual(len(self.store.list_runs()), 1)
