"""A landed score-gap prerequisite supersedes the failed run it resolved, and its leftover edits survive."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from factory import recovery_material, retrospective as retro
from factory.bandit import PoolQuotaSnapshot
from factory.config import FactoryConfig, PoolConfig
from factory.dispatcher import Dispatcher
from factory.recovery_material import RecoveryMaterialError
from factory.reviewer import review_completed_run
from factory.score_gaps import (
    prerequisite_supersession, reconcile_gap_prerequisites, resolve_gap, run_superseded,
    superseded_run_awaiting_worker,
)
from factory.spec import validate_acceptance_spec
from factory.state import FactoryStore
from factory.tests.factory_live_test import _init_git_repo_with_origin, _python_spec_text
from factory.tests.retrospective_test import _sample_retro_json
from factory.worker import prepare_git_worktree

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
            pools={p: PoolConfig(p) for p in QUOTAS}, worker_commands=commands,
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

    def retrospective_pauses(self, disposition="spec_conflict"):
        """What the dispatcher did before this fix: diagnose the original failure after its repair landed."""
        payload = json.loads(_sample_retro_json(pattern_key="resolved_spec_conflict", disposition=disposition))
        with patch("factory.retrospective.run_superseded", return_value=None):
            retro.run_retrospective_for_run(self.cfg, self.store, self.run(), invoke=lambda *a, **k: (
                json.dumps(payload), "codex", "m"))
        return self.store.get_item("app")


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


if __name__ == "__main__":
    unittest.main()
