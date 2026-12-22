"""A landed score-gap prerequisite supersedes the failed run it resolved, and its leftover edits survive."""
from dataclasses import replace
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from factory import development_plans, recovery_material, retrospective as retro, score_gaps
from factory.bandit import PoolQuotaSnapshot
from factory.config import FactoryConfig, PoolConfig
from factory.dispatcher import Dispatcher
from factory.recovery_material import RecoveryMaterialError
from factory.reviewer import _completion_verdict, review_completed_run
from factory.score_gaps import (
    COMPLETION_NOTE, COMPLETION_STAGE, gap_completion_evidence, paused_gap_completion,
    prerequisite_supersession, reconcile_gap_prerequisites, resolve_gap, run_superseded,
    superseded_run_awaiting_worker,
)
from factory.spec import validate_acceptance_spec
from factory.split_review_cargo import _capture_fingerprint
from factory.state import FactoryStore
from factory.steward import detect_steward_incidents, run_steward_sweep
from factory.tests import retrospective_split_test
from factory.tests.factory_live_test import _init_git_repo_with_origin, _python_spec_text
from factory.tests.retrospective_test import _sample_retro_json
from factory.tests.review_coverage_test import PATCH_RE
from factory.worker import file_claim_held, poll_and_advance_runs, prepare_git_worktree, recover_paused_completions

T = time.time() + 86_400.0  # after the real-time spec seals the fixtures write
QUOTAS = {p: PoolQuotaSnapshot(p, 90, 4) for p in ("codex", "agy")}


def git(repo, *args, check=True):
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=check).stdout


class Incident:
    """One item whose attempt failed, was routed through a score gap, and whose repair has landed."""

    def __init__(self, case: unittest.TestCase, *, real_git: bool = False, worker_script: Path | None = None):
        tmp = tempfile.TemporaryDirectory()
        case.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo = self.root
        self.base = "b" * 40
        self.landed_sha = "c" * 40
        if real_git:
            self.repo, self.origin, self.base = _init_git_repo_with_origin(self.root)
            self._commit_fixtures()
            self.base = git(self.repo, "rev-parse", "HEAD").strip()
        commands = {p: (sys.executable, "-B", str(worker_script), "{worktree}") for p in QUOTAS} if worker_script else {}
        self.cfg = FactoryConfig(
            state_db_path=self.root / "state" / "factory.sqlite3", repo_root=self.repo,
            worktrees_root=self.root / "wts", score_gaps_dir=self.root / "gaps", runs_dir=self.root / "runs",
            pools={p: PoolConfig(p) for p in QUOTAS}, worker_commands=commands, cargo_offload_dir=self.root / "offload",
            reviewer_commands={p: ("unused",) for p in QUOTAS}, fetch_origin_on_worktree_setup=False)
        self.store = FactoryStore(self.cfg.state_db_path)
        case.addCleanup(self.store.close)
        self.disp = Dispatcher(self.cfg, self.store)
        self.store.upsert_item("app", "Team notes probes", requires_spec=True)
        self.store.attach_spec(validate_acceptance_spec(_python_spec_text("app"), approved_by="Doug"))
        self.failed = self._fail_first_attempt()

    def _commit_fixtures(self):
        files = {f"fixture_{n}.py": f"{n.upper()} = 1\n" for n in "abc"}
        files.update({"shared.py": "".join(f"# line {n:02d}\n" for n in range(1, 21)),
                      "conflict.py": "VALUE = 1\n", "engine.rs": "fn main() {}\n", "old_fixture.py": "OLD = 1\n"})
        for name, text in files.items():
            (self.repo / name).write_text(text)
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-m", "fixtures")
        git(self.repo, "push", "origin", "master")

    def _fail_first_attempt(self) -> str:
        run = self.disp.dispatch_one("app", base_sha=self.base, quotas=QUOTAS, launcher=lambda *_: (900001, 900001), now=T)
        self.disp.complete_run(run.run_id, exit_code=1, failure_signature="review_reject:unverified_claim", now=T + 10)
        return run.run_id

    def route_through_gap(self):
        """Steward parks the item on a compiler gap; its reviewed repair is approved and awaited."""
        row = self.store.get_item("app")
        self.repair = self.store.park_steward_gap(row, construct="CanonicalBytes lowering", evidence="repro",
                                                  diagnosis="compiler defect", now=T + 20)
        self.store.record_steward_action(item="app", run_id=self.failed, incident_kind="paused_diagnosis",
            steward_pool="codex", steward_model="m", steward_effort="high", action="park",
            diagnosis="compiler defect", now=T + 21)
        self.store.attach_spec(validate_acceptance_spec(_python_spec_text(self.repair), approved_by="Doug"))
        gap = self.store.latest_score_gap("app")
        resolve_gap(self.store, "app", gap_id=gap["id"], spec_sha256=self.store.get_item("app").spec_sha256,
                    kind="wait", dependencies=(self.repair,), evidence="reviewed repair", now=T + 30)

    def land_repair(self, *, at=T + 40, gate=0, items=None, sha=None):
        sha = sha or self.landed_sha
        self.store.update_item_state(self.repair, status="landed", head_sha=self.landed_sha, now=at)
        self.store.record_landing(candidate_sha=sha, landed_sha=sha, items=items or [self.repair],
                                  gate_exit_code=gate, duration_sec=1.0, now=at)

    def reconcile(self):
        return reconcile_gap_prerequisites(self.store, now=T + 50)

    @classmethod
    def resolved(cls, case, **kwargs):
        incident = cls(case, **kwargs)
        incident.route_through_gap()
        incident.land_repair()
        incident.reconcile()
        return incident

    def run(self, run_id=None):
        return self.store.get_run(run_id or self.failed)

    def diagnose(self, run_id=None, *, disposition="spec_conflict", at=None):
        """A failed run's retrospective pauses the item and alerts the owner."""
        reply = _sample_retro_json(pattern_key="resolved_spec_conflict", disposition=disposition)
        with patch("time.time", return_value=at or time.time()):
            retro.run_retrospective_for_run(self.cfg, self.store, self.run(run_id),
                                            invoke=lambda *a, **k: (reply, "codex", "m"))
        return self.store.get_item("app")

    def retrospective_pauses(self, disposition="spec_conflict"):
        """What the dispatcher did before this fix: diagnose the original failure after its repair landed."""
        with patch("factory.retrospective.run_superseded", return_value=None):
            return self.diagnose(disposition=disposition)

    def alerts(self, *, resolved=0):
        return [dict(e) for e in self.store._conn.execute(
            "SELECT * FROM inbox_events WHERE item='app' AND category='needs_you' AND resolved=? ORDER BY id",
            (resolved,))]


class SupersessionTests(unittest.TestCase):
    def test_landed_prerequisite_supersedes_the_exact_failed_run(self):
        incident = Incident.resolved(self)
        self.assertEqual(self.store_status(incident), "queued")
        self.assertIsNone(retro.needs_retrospective(incident.store, "app"))
        evidence = run_superseded(incident.store, incident.run())
        for part in (incident.failed, incident.repair, "landing #1", "score gap #1"):
            self.assertIn(part, evidence)
        row = incident.store.get_item("app")
        self.assertEqual((row.consecutive_failures, row.round_count, row.depends_on),
                         (1, 1, (incident.repair,)))

    def store_status(self, incident):
        return incident.store.get_item("app").status

    def test_unlanded_or_unrouted_prerequisite_leaves_the_failure_to_its_retrospective(self):
        incident = Incident(self)
        incident.route_through_gap()
        self.assertEqual(incident.reconcile(), [])
        self.assertEqual(retro.needs_retrospective(incident.store, "app")["run_id"], incident.failed)
        # The same landing with no Steward action naming this run is not evidence about it.
        incident = Incident(self)
        incident.route_through_gap()
        incident.store._conn.execute("DELETE FROM steward_actions")
        incident.land_repair()
        incident.reconcile()
        self.assertEqual(incident.store.get_item("app").status, "queued")
        self.assertEqual(retro.needs_retrospective(incident.store, "app")["run_id"], incident.failed)

    def test_stale_or_unverified_evidence_cannot_supersede(self):
        cases = {
            "landing predates the failure": lambda i: i.land_repair(at=T + 5),
            "gate refused the landing": lambda i: i.land_repair(gate=1),
            "landing receipt names another item": lambda i: i.land_repair(items=["other"]),
            "landed head differs from the receipt": lambda i: i.land_repair(sha="d" * 40),
            "no landing receipt": lambda i: i.store.update_item_state(i.repair, status="landed", now=T + 40),
            "gap raised before the run ended": lambda i: (i.store._conn.execute(
                "UPDATE score_gaps SET created_at=?", (T + 5,)), i.land_repair()),
            "another attempt ran after the failure": lambda i: (i.store._conn.execute(
                "INSERT INTO runs (run_id,item,worktree_slug,round_number,arm_key,pid,pgid,status,started_at) "
                "VALUES ('later','app','app',2,'a',1,1,'stopped',?)", (T + 15,)), i.land_repair()),
            "parent spec changed": lambda i: (i.store._conn.execute(
                "UPDATE work_items SET spec_sha256='amended' WHERE item='app'"), i.land_repair()),
            "prerequisite spec changed": lambda i: (i.store._conn.execute(
                "UPDATE work_items SET spec_sha256='amended' WHERE item=?", (i.repair,)), i.land_repair()),
        }
        for name, break_evidence in cases.items():
            with self.subTest(name):
                incident = Incident(self)
                incident.route_through_gap()
                break_evidence(incident)
                incident.store._conn.commit()
                incident.reconcile()
                self.assertIsNone(prerequisite_supersession(incident.store, incident.run()))
                self.assertIsNone(incident.store.get_flag(f"gap_superseded_run:{incident.failed}") or None)
                self.assertEqual(retro.needs_retrospective(incident.store, "app")["run_id"], incident.failed)

    def test_a_later_failure_is_diagnosed_and_an_earlier_one_stays_resolved(self):
        incident = Incident.resolved(self)
        later = incident.disp.dispatch_one("app", base_sha=incident.base, quotas=QUOTAS,
                                           launcher=lambda *_: (900002, 900002), now=T + 100)
        incident.disp.complete_run(later.run_id, exit_code=1, failure_signature="gate_rc:1", now=T + 110)
        self.assertEqual(retro.needs_retrospective(incident.store, "app")["run_id"], later.run_id)
        self.assertIsNone(prerequisite_supersession(incident.store, incident.run(later.run_id)))
        self.assertTrue(run_superseded(incident.store, incident.run()))

    def test_supersession_survives_a_second_gap_on_the_same_item(self):
        incident = Incident.resolved(self)
        incident.store.record_score_gap(app_item="app", compiler_item="GAP-app", construct="new", why="w",
                                        repro="r", head_sha="h", now=T + 200)
        self.assertIsNone(prerequisite_supersession(incident.store, incident.run()))
        self.assertIsNone(retro.needs_retrospective(incident.store, "app"))


class StalePauseTests(unittest.TestCase):
    def test_stale_pause_and_event_are_reconciled_keeping_item_state(self):
        incident = Incident.resolved(self)
        before = incident.store.get_item("app")
        paused = incident.retrospective_pauses()
        self.assertEqual(paused.status, "paused_diagnosis")
        event = incident.store._conn.execute("SELECT * FROM inbox_events WHERE category='needs_you'").fetchone()
        self.assertTrue(event["summary"].startswith("Retrospective stopped retries (spec_conflict)"))
        self.assertEqual(retro.restore_gap_superseded_pauses(incident.store, now=T + 70), ["app"])
        after = incident.store.get_item("app")
        self.assertEqual(after.status, "queued")
        for field in ("spec_sha256", "spec_approved_by", "depends_on", "round_count", "max_rounds",
                      "consecutive_failures", "park_reason", "on_milestone"):
            self.assertEqual(getattr(after, field), getattr(before, field), field)
        resolved = incident.store._conn.execute("SELECT * FROM inbox_events WHERE id=?", (event["id"],)).fetchone()
        self.assertEqual(resolved["resolved"], 1)
        self.assertIn(incident.repair, resolved["resolution"])
        self.assertIsNone(retro.needs_retrospective(incident.store, "app"))
        self.assertEqual(retro.restore_gap_superseded_pauses(incident.store, now=T + 80), [])

    def test_reconcile_leaves_the_alert_of_a_pause_still_in_force_to_the_restore(self):
        incident = Incident.resolved(self)
        incident.retrospective_pauses()
        (alert,) = incident.alerts()
        self.assertEqual(incident.reconcile(), [])
        self.assertEqual(incident.alerts(), [alert])
        self.assertEqual(retro.restore_gap_superseded_pauses(incident.store, now=T + 70), ["app"])
        self.assertEqual((incident.alerts(), incident.store.get_item("app").status), ([], "queued"))

    def test_restore_leaves_every_other_hold_alone(self):
        def answered(i):
            i.store.resolve_inbox_event(i.store._conn.execute(
                "SELECT id FROM inbox_events WHERE category='needs_you'").fetchone()["id"], "owner answered")

        def second_alert(i):
            i.store.add_inbox_event(category="needs_you", item="app", summary="Owner hold", detail="d", now=T + 65)

        def rewritten(i):
            i.store.update_item_state("app", status="paused_diagnosis", diagnosis_note="[Duty Officer] holding")

        def parked(i):
            i.store.update_item_state("app", status="paused_diagnosis", park_reason="[Factory Plumbing] bug")

        def attempts_spent(i):
            i.store.update_item_state("app", status="paused_diagnosis", round_count=4)

        holds = {"owner answered the alert": answered, "second alert": second_alert,
                 "note rewritten by another role": rewritten, "other park reason": parked,
                 "attempt limit reached": attempts_spent}
        for name, hold in holds.items():
            with self.subTest(name):
                incident = Incident.resolved(self)
                incident.retrospective_pauses()
                hold(incident)
                self.assertEqual(retro.restore_gap_superseded_pauses(incident.store, now=T + 70), [])
                self.assertEqual(incident.store.get_item("app").status, "paused_diagnosis")

    def test_split_stop_and_stale_evidence_are_not_restored(self):
        incident = Incident.resolved(self)
        incident.retrospective_pauses(disposition="split_item")
        self.assertIsNotNone(incident.store.recovery_stop("app"))
        self.assertEqual(retro.restore_gap_superseded_pauses(incident.store, now=T + 70), [])
        incident = Incident.resolved(self)
        incident.retrospective_pauses()
        incident.store._conn.execute("UPDATE work_items SET spec_sha256='amended' WHERE item='app'")
        incident.store._conn.commit()
        self.assertEqual(retro.restore_gap_superseded_pauses(incident.store, now=T + 70), [])
        self.assertEqual(incident.store.get_item("app").status, "paused_diagnosis")


class RecoveryDispatchTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        worker = Path(tmp.name) / "worker.py"
        worker.write_text("import sys,time\nsys.stdin.read()\ntime.sleep(60)\n")
        self.incident = Incident(self, real_git=True, worker_script=worker)
        i = self.incident
        self.wt = i.cfg.worktrees_root / "app"
        prepare_git_worktree(repo_root=i.repo, worktree_path=self.wt, branch_name="factory/app", base_sha=i.base)
        # Nine edits left uncommitted by the rejected candidate.
        for name in "abc":
            (self.wt / f"fixture_{name}.py").write_text(f"{name.upper()} = 2  # repaired\n")
        shared = (self.wt / "shared.py").read_text().replace("# line 02\n", "# line 02 repaired\n")
        (self.wt / "shared.py").write_text(shared)
        (self.wt / "conflict.py").write_text("VALUE = 2\n")
        (self.wt / "engine.rs").write_text("fn main() { repaired(); }\n")
        (self.wt / "old_fixture.py").unlink()
        (self.wt / "new_fixture.py").write_text("NEW = 1\n")
        i.route_through_gap()
        # The repair lands on master: new regressions, one in a file the candidate also edited.
        shared = (i.repo / "shared.py").read_text().replace("# line 19\n", "# line 19\n# compiler regression\n")
        (i.repo / "shared.py").write_text(shared)
        (i.repo / "conflict.py").write_text("VALUE = 3  # compiler regression\n")
        (i.repo / "regression_test.py").write_text("# canonical bytes regression\n")
        git(i.repo, "add", ".")
        git(i.repo, "commit", "-m", "repair")
        git(i.repo, "push", "origin", "master")
        i.landed_sha = git(i.repo, "rev-parse", "HEAD").strip()
        i.land_repair()
        i.reconcile()
        self.new_base = i.landed_sha

    def dispatch(self, **patches):
        i = self.incident
        self.addCleanup(self.stop_workers)
        with patch("factory.retrospective.run_retrospective_for_run",
                   side_effect=AssertionError("the resolved failure was diagnosed again")):
            return i.disp._dispatch_eligible_batch(quotas=QUOTAS, host_overloaded=False,
                explicit_base_sha=self.new_base, cached_default_base=[], now=T + 100)

    def stop_workers(self):
        for run in self.incident.store.list_active_runs():
            self.incident.disp.stop_run_by_session_id(run["run_id"])
            try:
                os.waitpid(int(run["pid"]), 0)
            except ChildProcessError:
                pass

    def test_stale_pause_is_reconciled_and_edits_restored_selectively_without_retrospective(self):
        i = self.incident
        i.retrospective_pauses()
        self.assertEqual(i.store.get_item("app").status, "paused_diagnosis")
        (dispatched,) = self.dispatch()
        self.assertEqual(git(self.wt, "rev-parse", "HEAD").strip(), self.new_base)
        read = lambda name: (self.wt / name).read_text()
        self.assertEqual(read("fixture_a.py"), "A = 2  # repaired\n")
        self.assertFalse((self.wt / "old_fixture.py").exists())
        self.assertEqual(read("new_fixture.py"), "NEW = 1\n")
        # Overlapping files keep the repair's regressions: merged where clean, untouched where not.
        self.assertIn("# compiler regression\n", read("shared.py"))
        self.assertIn("# line 02 repaired\n", read("shared.py"))
        self.assertEqual(read("conflict.py"), "VALUE = 3  # compiler regression\n")
        self.assertEqual(read("regression_test.py"), "# canonical bytes regression\n")
        self.assertEqual(read("engine.rs"), "fn main() {}\n")
        # Nothing is committed: the candidate must still be verified, committed and independently reviewed.
        status = git(self.wt, "status", "--porcelain")
        self.assertEqual(sorted(line[3:] for line in status.splitlines()),
                         ["fixture_a.py", "fixture_b.py", "fixture_c.py", "new_fixture.py", "old_fixture.py",
                          "shared.py"])
        pinned = git(i.repo, "show", f"refs/factory/recovery/{i.failed}:conflict.py")
        self.assertEqual(pinned, "VALUE = 2\n")
        brief = (i.cfg.effective_runs_dir / dispatched / "brief.md").read_text()
        self.assertIn("BEGIN UNVERIFIED RECOVERY MATERIAL", brief)
        self.assertIn(f"refs/factory/recovery/{i.failed}", brief)
        self.assertIn('Left at the repaired base because both sides changed the same content: ["conflict.py"]', brief)
        self.assertIn('outside the sealed allowed_languages: ["engine.rs"]', brief)
        row = i.store.get_item("app")
        self.assertEqual((row.status, row.consecutive_failures, row.depends_on, row.spec_sha256),
                         ("running", 1, (i.repair,), i.store.get_item("app").spec_sha256))
        self.assertEqual(i.store._conn.execute("SELECT COUNT(*) FROM retrospectives").fetchone()[0], 1)

    def test_unfinished_recovery_cannot_reach_review_or_landing(self):
        i = self.incident
        (run_id,) = self.dispatch()
        row = i.store.get_item("app")
        outcome = review_completed_run(
            config=i.cfg, store=i.store, run_id=run_id, item=row, base_sha=self.new_base,
            head_sha=self.new_base, worktree_path=self.wt, worker_pool=None,
            reviewer_fn=lambda *a: self.fail("a dirty candidate reached the cold reviewer"))
        self.assertEqual((outcome.verdict, outcome.reviewer_model), ("reject", "clean-worktree-gate"))
        self.assertIn("fixture_a.py", outcome.notes)

    def test_edits_are_pinned_once_and_a_failed_capture_holds_dispatch_without_resetting(self):
        i = self.incident
        with patch("factory.dispatcher.capture_uncommitted", side_effect=RecoveryMaterialError("disk full")):
            self.assertEqual(self.dispatch(), [])
            self.assertEqual(self.dispatch(), [])
        self.assertEqual((self.wt / "conflict.py").read_text(), "VALUE = 2\n")
        self.assertEqual(i.store._conn.execute(
            "SELECT COUNT(*) FROM inbox_events WHERE category='factory_plumbing' AND resolved=0 "
            "AND summary LIKE 'Dispatch held:%'").fetchone()[0], 1)
        self.assertEqual(i.store.list_active_runs(), [])
        ref, commit = recovery_material.capture_uncommitted(i.repo, self.wt, i.failed)
        (self.wt / "conflict.py").write_text("VALUE = 99\n")
        self.assertEqual(recovery_material.capture_uncommitted(i.repo, self.wt, i.failed), (ref, commit))
        self.assertEqual(git(i.repo, "show", f"{ref}:conflict.py"), "VALUE = 2\n")

    def test_edits_return_only_until_a_worker_reaches_an_outcome(self):
        i = self.incident
        self.assertEqual(superseded_run_awaiting_worker(i.store, "app")["run_id"], i.failed)
        for status, expected in (("quota_exhausted", True), ("stopped", True), ("auth_failed", True),
                                 ("failed", False), ("succeeded", False), ("score_gap", False)):
            with self.subTest(status):
                i.store._conn.execute("DELETE FROM runs WHERE run_id='later'")
                i.store._conn.execute(
                    "INSERT INTO runs (run_id,item,worktree_slug,round_number,arm_key,pid,pgid,status,started_at) "
                    "VALUES ('later','app','app',2,'a',1,1,?,?)", (status, T + 90))
                self.assertEqual(superseded_run_awaiting_worker(i.store, "app") is not None, expected)


TOKEN_RE = re.compile(r"Completion token for this exact evidence: ([0-9a-f]{64})")


ENTRY = {"criterion": "greeting()", "met": True, "evidence": "repair.py:1"}


def completion_reply(prompt, **changes) -> str:
    return json.dumps({
        "verdict": "approve", "rejection_reason": "none", "full_spec_verified": True,
        "reviewed_completion": TOKEN_RE.search(prompt)[1], "acceptance": [ENTRY], "non_goals": [ENTRY],
        "required_tests": [{**ENTRY, "ran": True}], "notes": "Every point holds at the pinned commit.", **changes})


class GapCompletionTests(unittest.TestCase):
    """A parent whose landed gap repair may have left nothing to change."""

    def incident(self, *, landed=True, diagnosed=None) -> Incident:
        i = Incident(self, real_git=True)
        if diagnosed:  # the first failure's retrospective pauses the item before the Steward routes it
            self.assertEqual(i.diagnose(disposition=diagnosed, at=T + 12).status, "paused_diagnosis")
            self.assertEqual([e["summary"] for e in i.alerts()],
                             [f"Retrospective stopped retries ({diagnosed}): resolved_spec_conflict"])
            for category, item in (("needs_you", "other"), ("factory_plumbing", "app")):
                i.store.add_inbox_event(category=category, item=item, summary="Unrelated", detail="d", now=T + 13)
        if landed:
            i.route_through_gap()
            (i.repo / "repair.py").write_text("def greeting(name):\n    return f'hello {name}'\n")
            git(i.repo, "add", ".")
            git(i.repo, "commit", "-m", "repair")
            git(i.repo, "push", "origin", "master")
            i.landed_sha = git(i.repo, "rev-parse", "HEAD").strip()
            i.land_repair()
            self.assertEqual(i.reconcile(), ["app"])
        else:
            i.landed_sha = i.base
        return i

    def attempt(self, i, *, edit=False, at=T + 100) -> str:
        """The next worker starts from the landed commit, reports success and exits."""
        run = i.disp.dispatch_one("app", base_sha=i.landed_sha, quotas=QUOTAS,
                                  launcher=lambda *_: (900003, 900003), now=at)
        i.wt = i.cfg.worktrees_root / i.run(run.run_id)["worktree_slug"]
        prepare_git_worktree(repo_root=i.repo, worktree_path=i.wt, branch_name="factory/app", base_sha=i.landed_sha)
        if edit:
            (i.wt / "remaining.py").write_text("REMAINING = 1\n")
            git(i.wt, "add", ".")
            git(i.wt, "commit", "-m", "remaining work")
        run_dir = i.cfg.effective_runs_dir / run.run_id
        run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / "exit.json").write_text(json.dumps({"exit_code": 0, "ended_at": at + 10}))
        (run_dir / "worker_result.txt").write_text("Worker report: the landed repair left nothing to change.")
        return run.run_id

    def poll(self, i, reviewer):
        (outcome,) = poll_and_advance_runs(i.disp, quotas=QUOTAS, reviewer_fn=reviewer, now=T + 200)
        return outcome

    def no_review(self, *_):
        self.fail("a cold reviewer ran")

    def stalled(self, *, flagged=True, capped=False):
        """What Factory did before this path existed: the empty-diff gate paused the parent, then the Steward."""
        i = self.incident()
        run_id = self.attempt(i)
        with patch("factory.reviewer.gap_completion_evidence", return_value=None):
            self.assertEqual(self.poll(i, self.no_review)["state"], "paused_diagnosis")
        if flagged:
            self.flag(i)
        if capped:
            i.store._conn.execute("UPDATE work_items SET max_rounds=round_count WHERE item='app'")
            i.store._conn.commit()
        return i, run_id

    def flag(self, i):
        with patch("factory.steward.paused_gap_completion", return_value=None):
            run_steward_sweep(i.disp, quotas=QUOTAS, now=T + 210, steward_fn=lambda *_: json.dumps(
                {"action": "flag_factory_bug", "diagnosis": "no completion path", "fix_scope": "add one"}))
        self.assertEqual(i.store.get_item("app").park_reason, "[Factory Plumbing] no completion path")

    def plan(self, i, run_id):
        """Give the run an independently reviewed development plan, pinned to the item's context now."""
        context = development_plans.context(i.store, "app")
        with i.store._conn:
            i.store._conn.execute(
                "INSERT INTO development_plans (run_id,item,spec_sha,context_sha,context_json,inspected_head,plan_json,"
                "state,reviewer_pool,created_at,updated_at) VALUES (?,'app',?,?,?,'h','reuse greeting()','approved','agy',1,1)",
                (run_id, context["spec_sha"], development_plans.digest(context), development_plans.canonical(context)))
        self.assertIn("REVIEWED DEVELOPMENT PLAN", development_plans.review_context(i.store, i.cfg, run_id))

    def recover(self, i, reviewer, *, at=T + 300):
        return recover_paused_completions(i.disp, quotas=QUOTAS, reviewer_fn=reviewer, now=at)

    def assert_completed(self, i, run_id):
        row, run = i.store.get_item("app"), i.run(run_id)
        self.assertEqual((row.status, row.head_sha, row.park_reason, row.round_count, row.consecutive_failures),
                         ("landed", i.landed_sha, None, 2, 0))
        self.assertEqual((run["status"], run["exit_code"], run["failure_class"]),
                         ("stopped", 0, "gap_prerequisite_satisfied"))
        (review,) = i.store._conn.execute("SELECT * FROM reviews WHERE stage=?", (COMPLETION_STAGE,)).fetchall()
        self.assertEqual((review["verdict"], review["review_head_sha"]), ("approve", i.landed_sha))
        # The only landing is still the repair's own, and nothing is waiting to land.
        self.assertEqual([json.loads(r["items_json"]) for r in i.store._conn.execute("SELECT * FROM landings")],
                         [[i.repair]])
        self.assertEqual(i.store.list_items(status="ready_to_land"), [])
        self.assertIsNone(i.store.landing_review(row))
        self.assertEqual(i.store._conn.execute(
            "SELECT COUNT(*) FROM inbox_events WHERE category='landed'").fetchone()[0], 0)
        # Only the first attempt counts for or against the worker model.
        passes, failures = (sum(stat[key] for stat in i.store.query_live_arm_stats()
                                if stat["melody_class"] == row.task_class) for key in ("passes", "failures"))
        self.assertEqual((passes, failures), (0, 1))
        self.assertEqual(i.store._conn.execute("SELECT COUNT(*) FROM worktree_locks").fetchone()[0], 0)
        (event,) = i.store._conn.execute("SELECT * FROM inbox_events WHERE category='audit'").fetchall()
        for part in (i.landed_sha, "score gap #1", "resolution #1", "landing #1", f"review #{review['id']}", i.repair):
            self.assertIn(part, event["summary"] + event["detail"])

    def test_satisfied_parent_is_completed_by_an_independent_review_without_a_landing(self):
        i = self.incident()
        run_id = self.attempt(i)
        prompts = []
        outcome = self.poll(i, lambda prompt, *_: prompts.append(prompt) or completion_reply(prompt))
        self.assertEqual(outcome["state"], "landed")
        self.assert_completed(i, run_id)
        (prompt,) = prompts
        for part in (i.store.get_item("app").spec_text.strip(), i.store.get_item(i.repair).spec_text.strip(),
                     "+def greeting(name):", "the landed repair left nothing to change", i.landed_sha):
            self.assertIn(part, prompt)

    def stuck(self):
        """What Factory left before reconcile closed answered alerts: the open alert blocked the completion review."""
        i = self.incident(diagnosed="spec_conflict")
        with i.store._conn:
            i.store._conn.execute("UPDATE inbox_events SET resolved=0, resolution=NULL, resolved_at=NULL "
                                  "WHERE item='app' AND category='needs_you'")
        run_id = self.attempt(i)
        self.assertEqual(self.poll(i, self.no_review)["state"], "paused_diagnosis")
        self.flag(i)
        self.assertTrue(run_superseded(i.store, i.run()))
        self.assertIsNone(paused_gap_completion(i.store, i.cfg, "app"))
        return i, run_id, i.alerts()[0]

    def tick(self, i, reviewer, *, at=T + 1_200):
        i.disp.tick(quotas=QUOTAS, host_overloaded=False, base_sha=i.landed_sha, reviewer_fn=reviewer, now=at)
        return i.store.get_item("app")

    def closed(self, i, alert, *, at):
        return {**alert, "resolved": 1, "resolution": i.store.get_flag(f"gap_superseded_run:{i.failed}"),
                "resolved_at": at}

    def test_recorded_supersession_closes_the_first_failures_alert_and_the_parent_completes(self):
        i = self.incident(diagnosed="spec_conflict")
        self.assertEqual((i.store.get_item("app").status, i.alerts()), ("queued", []))
        (alert,) = i.alerts(resolved=1)
        self.assertEqual(alert, self.closed(i, alert, at=T + 50))
        self.assertIn("superseded_by_landed_prerequisite: ", alert["resolution"])
        self.assertEqual([e["item"] for e in i.store.list_inbox_events(unresolved_only=True)
                          if e["summary"] == "Unrelated"], ["other", "app"])
        run_id, prompts = self.attempt(i), []
        self.assertEqual(self.poll(i, lambda prompt, *_: prompts.append(prompt) or completion_reply(prompt))["state"],
                         "landed")
        self.assertEqual(len(prompts), 1)
        self.assert_completed(i, run_id)

    def test_reconcile_changes_only_the_alert_of_a_stuck_parent(self):
        i, _, alert = self.stuck()
        tables = ("work_items", "runs", "reviews", "retrospectives", "score_gap_resolutions", "factory_flags")
        rows = lambda: [[tuple(r) for r in i.store._conn.execute(f"SELECT * FROM {table}")] for table in tables]
        events = lambda: {e["id"]: e for e in i.store.list_inbox_events()}
        before, expected = rows(), {**events(), alert["id"]: self.closed(i, alert, at=T + 50)}
        for _ in range(2):
            self.assertEqual(i.reconcile(), [])
            self.assertEqual((rows(), events()), (before, expected))

    def test_stuck_parent_is_recovered_by_one_tick_and_later_ticks_change_nothing(self):
        (i, run_id, alert), prompts = self.stuck(), []
        self.tick(i, lambda prompt, *_: prompts.append(prompt) or completion_reply(prompt))
        self.assertEqual((len(prompts), len(i.store.list_runs(item="app"))), (1, 2))
        self.assertEqual((i.alerts(), i.alerts(resolved=1)), ([], [self.closed(i, alert, at=T + 1_200)]))
        self.assert_completed(i, run_id)

        def state():
            return [[tuple(r) for r in i.store._conn.execute(f"SELECT * FROM {table}")]
                    for table in ("work_items", "inbox_events", "runs", "reviews", "landings", "score_gap_resolutions")]

        after = state()
        self.tick(i, self.no_review, at=T + 2_600)
        self.assertEqual(state(), after)
        i.store.close()
        i.store = FactoryStore(i.cfg.state_db_path)
        self.addCleanup(i.store.close)
        i.disp = Dispatcher(i.cfg, i.store)
        self.tick(i, self.no_review, at=T + 4_000)
        self.assertEqual(state(), after)

    def test_separate_owner_question_stays_open_and_blocks_completion_until_answered(self):
        i, run_id, alert = self.stuck()
        before = i.store.get_item("app")
        question = i.store.add_inbox_event(category="needs_you", item="app", summary="Owner question", detail="d",
                                           now=T + 220)
        self.assertEqual(self.tick(i, self.no_review), before)
        self.assertEqual([e["id"] for e in i.alerts()], [question])
        self.assertEqual([e["id"] for e in i.alerts(resolved=1)], [alert["id"]])
        self.assertIsNone(gap_completion_evidence(i.store, i.cfg, run_id))
        i.store.resolve_inbox_event(question, "answered", now=T + 1_300)
        self.assertEqual(self.tick(i, lambda prompt, *_: completion_reply(prompt), at=T + 1_400).status, "landed")

    def test_two_matching_alerts_are_both_left_open(self):
        i, _, alert = self.stuck()
        before = i.store.get_item("app")
        i.store.add_inbox_event(category="needs_you", item="app", summary=alert["summary"], detail="d", now=T + 60)
        self.assertEqual(self.tick(i, self.no_review), before)
        self.assertEqual([e["summary"] for e in i.alerts()], [alert["summary"]] * 2)

    def test_a_later_unsuperseded_runs_alert_stays_open_even_for_the_same_pattern(self):
        i = self.incident(diagnosed="spec_conflict")
        (answered,) = i.alerts(resolved=1)
        later = i.disp.dispatch_one("app", base_sha=i.landed_sha, quotas=QUOTAS,
                                    launcher=lambda *_: (900002, 900002), now=T + 100).run_id
        i.disp.complete_run(later, exit_code=1, failure_signature="gate_rc:1", now=T + 110)
        i.diagnose(later, at=T + 112)
        (alert,) = i.alerts()
        self.assertEqual(alert["summary"], answered["summary"])
        i.reconcile()
        self.assertEqual((i.alerts(), i.alerts(resolved=1)), ([alert], [answered]))

    def test_a_split_stop_keeps_its_alert_and_stays_in_force(self):
        i = self.incident(diagnosed="split_item")
        self.assertTrue(run_superseded(i.store, i.run()))
        (alert,) = i.alerts()
        self.tick(i, self.no_review)
        self.assertEqual((i.alerts(), len(i.store.list_runs(item="app"))), ([alert], 1))
        self.assertIsNotNone(i.store.recovery_stop("app"))

    def test_test_logs_reach_the_reviewer_and_name_the_source_they_ran_against(self):
        i = self.incident()
        self.attempt(i)
        jobs = {"job-exact": _capture_fingerprint(i.wt), "job-edited": "0" * 64}
        for job, fingerprint in jobs.items():
            with patch("time.time", return_value=T + 105):  # after the worker started
                retrospective_split_test.RetrospectiveSplitTests.cargo_receipt(
                    i, job, i.landed_sha, fingerprint, ["test", "greeting"], checkout=i.wt)
            log = i.cfg.cargo_offload_dir / "jobs" / "caller" / job / "evidence.log"
            log.parent.mkdir(parents=True)
            log.write_text(f"test {job}::greeting ... ok\n")
        prompts = []
        self.poll(i, lambda prompt, *_: prompts.append(prompt) or completion_reply(prompt))
        exact, edited = (prompts[0].index(f"test {job}::greeting ... ok") for job in jobs)
        self.assertLess(exact, edited)
        self.assertIn("captured_source_is_this_exact_commit=True", prompts[0][:exact])
        self.assertIn("captured_source_is_this_exact_commit=False", prompts[0][exact:edited])

    def test_partly_satisfied_parent_is_requeued_and_its_patch_gets_the_normal_review(self):
        i = self.incident()
        self.assertEqual(i.store.get_item("app").status, "queued")
        run_id = self.attempt(i, edit=True)
        diffs = []

        def approve(prompt, _item, diff):
            diffs.append(diff)
            return json.dumps({"verdict": "approve", "rejection_reason": "none", "notes": "Checked",
                               "reviewed_patch": PATCH_RE.search(prompt)[1]})

        self.assertEqual(self.poll(i, approve)["state"], "ready_to_land")
        self.assertIn("+REMAINING = 1", diffs[0])
        self.assertEqual({r["stage"] for r in i.store.list_reviews(item="app")}, {"diff_review"})
        self.assertEqual(i.run(run_id)["status"], "succeeded")

    def test_empty_diff_without_a_landed_prerequisite_is_still_a_stub(self):
        i = self.incident(landed=False)
        self.attempt(i)
        outcome = self.poll(i, self.no_review)
        self.assertEqual((outcome["state"], outcome["rejection_reason"]), ("paused_diagnosis", "stub_or_mock"))
        (review,) = i.store.list_reviews(item="app")
        self.assertEqual((review["reviewer_model"], review["stage"]), ("sealed-diff-gate", "diff_review"))
        self.assertEqual(self.recover(i, self.no_review), [])

    def test_only_an_explicit_full_spec_confirmation_with_evidence_approves(self):
        token = "a" * 64
        prompt = f"Completion token for this exact evidence: {token}"
        self.assertEqual(_completion_verdict(completion_reply(prompt), token)[0], "approve")
        incomplete = {
            "no confirmation": {"full_spec_verified": False}, "confirmation as text": {"full_spec_verified": "true"},
            "other evidence": {"reviewed_completion": "b" * 64}, "no acceptance points": {"acceptance": []},
            "no non-goals": {"non_goals": None}, "no required tests": {"required_tests": []},
            "unmet point": {"acceptance": [ENTRY, {**ENTRY, "met": False}]},
            "point without evidence": {"non_goals": [{**ENTRY, "evidence": " "}]},
            "test that never ran": {"required_tests": [{**ENTRY, "ran": False}]},
            "test with no run recorded": {"required_tests": [ENTRY]},
            "sampled check": {"notes": "Spot-checked the main points."},
        }
        for name, changes in incomplete.items():
            with self.subTest(name):
                verdict, reason, notes = _completion_verdict(completion_reply(prompt, **changes), token)
                self.assertEqual((verdict, reason), ("reject", "unverified_claim"))
                self.assertIn("Incomplete completion review", notes)
        with self.assertRaises(ValueError):
            _completion_verdict("the reviewer CLI crashed", token)

    def test_rejected_or_incomplete_review_leaves_the_parent_paused_with_its_findings(self):
        replies = {"rejected": {"verdict": "reject", "rejection_reason": "bug"}, "incomplete": {"required_tests": []}}
        for name, changes in replies.items():
            for paused in (False, True):
                with self.subTest(name, already_paused=paused):
                    if paused:
                        i, _ = self.stalled()
                    else:
                        i = self.incident()
                        self.attempt(i)
                        # A first failure would normally requeue; findings on a satisfied-looking parent must not.
                        i.store.update_item_state("app", status="running", consecutive_failures=0)
                    act = self.recover if paused else self.poll
                    act(i, lambda prompt, *_: completion_reply(prompt, notes="greeting() is missing", **changes))
                    row = i.store.get_item("app")
                    self.assertEqual((row.status, row.park_reason), ("paused_diagnosis", None))
                    self.assertTrue(row.diagnosis_note.startswith(COMPLETION_NOTE))
                    self.assertIn("greeting() is missing", row.diagnosis_note)
                    # One verdict per item, spec and commit. The Steward now owns the findings.
                    self.assertEqual(self.recover(i, self.no_review, at=T + 9_000), [])
                    self.assertEqual([x.item for x in detect_steward_incidents(i.cfg, i.store, now=T + 9_000)], ["app"])
        i.store.update_item_state("app", status="queued")
        self.attempt(i, at=T + 10_000)
        self.assertEqual(self.poll(i, self.no_review)["rejection_reason"], "stub_or_mock")
        self.assertIn("greeting() is missing", i.store.latest_review_for_item("app")["notes"])

    def test_changed_or_missing_facts_block_completion(self):
        i, run_id = self.stalled()
        sql = lambda text, *args: lambda: i.store._conn.execute(text, args)
        stop = "Prohibit further incremental repair of this item until an approved amendment lands."
        other_run = ("INSERT INTO runs (run_id,item,worktree_slug,round_number,arm_key,pid,pgid,status,started_at) "
                     "VALUES ('other','app',?,3,'a',1,1,?,?)")
        item = lambda name, change, *args: sql(f"UPDATE work_items SET {change} WHERE item='{name}'", *args)
        split = "INSERT INTO retrospective_splits (parent,retro_id,spec_sha) VALUES (?,'r','s')"
        blocked = {
            "changed spec text": item("app", "spec_text=spec_text||' more'"),
            "amended spec": lambda: i.store.attach_spec(validate_acceptance_spec(
                _python_spec_text("app") + "\n# amended", approved_by="Doug")),
            "unapproved spec": item("app", "spec_approved_by=NULL"),
            "spec changed after the run began": item("app", "spec_changed_at=?", T + 101),
            "newer score gap": lambda: i.store.record_score_gap(
                app_item="app", compiler_item=i.repair, construct="c", why="w", repro="r", head_sha="h", now=T + 60),
            "stale resolution": item(i.repair, "spec_sha256='amended'"),
            "resolution after the run began": sql("UPDATE score_gap_resolutions SET created_at=?", T + 101),
            "prerequisite reopened": item(i.repair, "status='queued'"),
            "no landing receipt": sql("DELETE FROM landings"),
            "receipt for another commit": sql("UPDATE landings SET landed_sha=?", "d" * 40),
            "gate refused the landing": sql("UPDATE landings SET gate_exit_code=1"),
            "landed after the run began": sql("UPDATE landings SET created_at=?", T + 101),
            "landing hold": item("app", "hold_landing=1"),
            "recovery stop": lambda: i.store.record_proxy_decision(
                item="app", run_id=run_id, source_role="chair", question="q", decision_made=stop, why="w", undo_how="u"),
            "owner question": lambda: i.store.add_inbox_event(
                category="needs_you", item="app", summary="Owner question", detail="d"),
            "another active run": sql(other_run, "app-2", "running", T + 50),
            "newer run": sql(other_run, "app", "stopped", T + 150),
            "design run": sql("UPDATE runs SET stage='design' WHERE run_id=?", run_id),
            "split parent": sql(split, "app"),
            "split slice": lambda: (
                sql(split, i.repair)(),
                sql("INSERT INTO retrospective_slices VALUES ('app',?,1,'s','[]')", i.repair)()),
        }
        self.assertIsNotNone(gap_completion_evidence(i.store, i.cfg, run_id))
        for name, change in blocked.items():
            with self.subTest(name), i.store.review_application(), i.store.provisional_writes() as discard:
                change()
                self.assertIsNone(gap_completion_evidence(i.store, i.cfg, run_id))
                self.assertIsNone(paused_gap_completion(i.store, i.cfg, "app"))
                discard()
        exit_file = i.cfg.effective_runs_dir / run_id / "exit.json"
        for name, change, undo in (
            ("failed worker", lambda: exit_file.write_text('{"exit_code": 1}'),
             lambda: exit_file.write_text('{"exit_code": 0}')),
            ("dirty worktree", lambda: (i.wt / "left.py").write_text(""), lambda: (i.wt / "left.py").unlink()),
            ("moved worktree", lambda: git(i.wt, "commit", "--allow-empty", "-m", "later"),
             lambda: git(i.wt, "reset", "--hard", i.landed_sha)),
            ("commit not on master", lambda: git(i.repo, "update-ref", "refs/remotes/origin/master", i.base),
             lambda: git(i.repo, "update-ref", "refs/remotes/origin/master", i.landed_sha)),
        ):
            with self.subTest(name):
                change()
                self.assertIsNone(gap_completion_evidence(i.store, i.cfg, run_id))
                undo()
        self.assertIsNotNone(paused_gap_completion(i.store, i.cfg, "app"))

    def test_facts_that_change_during_the_review_discard_its_verdict(self):
        def hold_then_approve(i):
            def review(prompt, *_):
                i.store._conn.execute("UPDATE work_items SET hold_landing=1 WHERE item='app'")
                i.store._conn.commit()
                return completion_reply(prompt)
            return review

        i = self.incident()
        self.attempt(i)
        self.assertEqual(self.poll(i, hold_then_approve(i))["state"], "paused_diagnosis")
        self.assertEqual(i.store.list_reviews(item="app"), [])
        i, _ = self.stalled()
        before = i.store.get_item("app")
        (outcome,) = self.recover(i, hold_then_approve(i))
        self.assertIn("changed during review", outcome["reviewer_error"])
        self.assertEqual(replace(i.store.get_item("app"), hold_landing=False), before)

    def test_paused_parent_at_its_round_cap_is_reviewed_once_without_a_worker_and_only_then_can_expire(self):
        for ending, flagged in (("approve", True), ("approve", False), ("reject", True), ("lost eligibility", True)):
            with self.subTest(ending, steward_flagged=flagged):
                i, run_id = self.stalled(flagged=flagged, capped=True)
                i.store.add_inbox_event(category="factory_plumbing", item="app", summary="Unrelated alert", detail="d")
                calls = []

                def review(prompt, *_):
                    calls.append(prompt)
                    if len(calls) == 1:
                        raise RuntimeError("reviewer outage")
                    return completion_reply(prompt, verdict=ending)

                def tick(at):
                    i.disp.tick(quotas=QUOTAS, host_overloaded=False, base_sha=i.landed_sha, reviewer_fn=review, now=at)
                    return i.store.get_item("app"), [e["summary"] for e in i.store.list_open_needs_you()], len(calls)

                before = i.store.get_item("app")
                self.assertEqual(before.round_count, before.max_rounds)
                self.assertGreater(T + 1_200 - before.updated_at, 900)
                # The outage, then a tick too soon to retry it: neither parks the parent nor alerts the owner.
                self.assertEqual([tick(T + 1_200), tick(T + 1_210)], [(before, [], 1)] * 2)
                self.assertEqual(detect_steward_incidents(i.cfg, i.store, now=T + 9_000), [])
                if ending == "lost eligibility":
                    i.store._conn.execute("UPDATE work_items SET hold_landing=1 WHERE item='app'")
                    i.store._conn.commit()
                else:
                    row, *rest = tick(T + 1_600)
                    self.assertEqual(rest, [[], 2])
                    self.assertEqual(row.status, "landed" if ending == "approve" else "paused_diagnosis")
                row, alerts, count = tick(T + 2_600)
                self.assertEqual((count, len(i.store.list_runs(item="app"))), (1 if "lost" in ending else 2, 2))
                if ending == "approve":
                    self.assert_completed(i, run_id)
                    self.assertEqual([e["summary"] for e in i.store._conn.execute(
                        "SELECT summary FROM inbox_events WHERE category='factory_plumbing' AND resolved=0")],
                        ["Unrelated alert"])
                else:
                    self.assertEqual((row.status, len(alerts)), ("parked", 1))
                    self.assertIn("Attempt limit reached", alerts[0])

    def test_a_plan_gone_stale_after_the_run_is_advice_and_only_the_cold_reviewer_decides(self):
        for verdict in ("approve", "reject"):
            with self.subTest(verdict):
                i, run_id = self.stalled(flagged=False)
                self.plan(i, run_id)
                self.flag(i)  # rewrites diagnosis_note, which the plan's context pins
                with self.assertRaises(ValueError):
                    development_plans.review_context(i.store, i.cfg, run_id)
                prompts = []
                self.recover(i, lambda prompt, *_: prompts.append(prompt) or completion_reply(prompt, verdict=verdict))
                self.assertEqual(self.recover(i, self.no_review, at=T + 9_000), [])
                (prompt,) = prompts
                self.assertRegex(prompt, r"PLAN NOT CURRENT \(advisory only[^\n]*\nPlan: .*reuse greeting\(\)")
                (review,) = [r for r in i.store.list_reviews(item="app") if r["stage"] == COMPLETION_STAGE]
                self.assertEqual((review["reviewer_pool"], review["verdict"]), ("injected", verdict))
        # A patch is still refused by the unchanged plan gate before any cold review.
        i = self.incident()
        self.plan(i, self.attempt(i, edit=True))
        i.store.update_item_state("app", status="running", diagnosis_note="[Steward] changed")
        self.assertEqual(self.poll(i, self.no_review)["rejection_reason"], "unverified_claim")
        self.assertEqual(i.store.latest_review_for_item("app")["reviewer_model"], "development-plan-gate")

    def test_only_the_gate_or_stewards_own_plumbing_pause_is_released(self):
        i, run_id = self.stalled()
        state = lambda **kw: lambda: i.store.update_item_state("app", status="paused_diagnosis", **kw)
        holds = {
            "Duty Officer hold": state(diagnosis_note="[Duty Officer] holding"),
            "other park reason": state(park_reason="Owner hold"),
            "plumbing park from another failure": state(park_reason="[Factory Plumbing] something else"),
            "not paused for diagnosis": lambda: i.store.update_item_state("app", status="parked"),
            "a review other than the gate's": lambda: i.store.record_review(
                run_id=run_id, item="app", reviewer_pool="codex", reviewer_model="m", spec_sha256="s",
                diff_sha256="d", verdict="reject", rejection_reason="bug", notes="n", duration_sec=1),
        }
        for name, hold in holds.items():
            with self.subTest(name), i.store.review_application(), i.store.provisional_writes() as discard:
                hold()
                self.assertIsNone(paused_gap_completion(i.store, i.cfg, "app"))
                discard()
        i.disp.set_global_hold(True)
        self.assertEqual(self.recover(i, self.no_review), [])

    def test_background_review_survives_an_interrupted_process(self):
        i, run_id = self.stalled(capped=True)
        script, started, release = (i.root / name for name in ("reviewer.py", "started", "release"))
        script.write_text(
            "import os, re, sys, time\nfrom pathlib import Path\n"
            f"sys.path.insert(0, {str(Path(score_gaps.__file__).parents[1])!r})\n"
            "from factory.tests.superseded_gap_recovery_test import completion_reply\n"
            f"started, release = Path({str(started)!r}), Path({str(release)!r})\n"
            "with started.open('a') as log:\n    print(os.getpid(), os.getppid(), file=log)\n"
            "while started.exists() and not release.exists():\n    time.sleep(0.02)\n"
            "print(completion_reply(Path(sys.argv[1]).read_text()))\n")
        config = i.root / "config.json"
        command = [sys.executable, "-B", str(script), "{prompt_path}"]
        config.write_text(json.dumps({
            "state_db_path": str(i.cfg.state_db_path), "repo_root": str(i.repo),
            "worktrees_root": str(i.cfg.worktrees_root), "runs_dir": str(i.cfg.runs_dir),
            "score_gaps_dir": str(i.cfg.score_gaps_dir), "cargo_offload_dir": str(i.cfg.cargo_offload_dir),
            "pools": {pool: {} for pool in QUOTAS}, "reviewer_commands": {pool: command for pool in QUOTAS}}))
        i.store.set_flag("live_pool_quotas", json.dumps(
            {pool: {"pool_id": pool, "remaining_pct": 90, "hours_until_reset": 4} for pool in QUOTAS}))
        lock = i.cfg.effective_runs_dir / run_id / "review.lock"

        def launch(at):
            return recover_paused_completions(i.disp, quotas=QUOTAS, background_reviews=True, config_path=config, now=at)

        def wait(done):
            deadline = time.monotonic() + 20
            while not done():
                if time.monotonic() > deadline:
                    self.fail((lock.with_name("review-session.log")).read_text())
                time.sleep(0.02)

        self.addCleanup(release.touch)
        before = i.store.get_item("app")
        self.assertEqual(launch(T + 300)[0]["completion_review"], "started")
        wait(lambda: started.exists() and started.read_text().endswith("\n"))
        self.assertEqual(launch(T + 9_000), [])  # the running review keeps its claim
        run_steward_sweep(i.disp, quotas=QUOTAS, now=T + 9_000)  # and holds off the round cap
        self.assertEqual(i.store.get_item("app"), before)
        for pid in reversed(started.read_text().split()):
            os.kill(int(pid), signal.SIGKILL)
        wait(lambda: not file_claim_held(lock))
        self.assertEqual(i.store.get_item("app"), before)
        self.assertEqual(launch(T + 310), [])  # a restarted Factory waits for the recorded retry time
        release.touch()
        self.assertEqual(launch(T + 700)[0]["completion_review"], "started")
        wait(lambda: i.store.get_item("app").status == "landed")
        wait(lambda: not file_claim_held(lock))
        self.assert_completed(i, run_id)
        self.assertEqual(launch(T + 9_000), [])


if __name__ == "__main__":
    unittest.main()
