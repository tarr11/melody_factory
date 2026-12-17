"""Duty audit ownership holds through a long live repair and recovers from dead owners and late completions."""
from dataclasses import replace
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from factory import duty_owner
from factory.config import FactoryConfig
from factory.dispatcher import Dispatcher
from factory.duty_officer import (
    IN_FLIGHT_GUARD_SEC, SELF_REPAIR_WAKEUP, run_duty_audit, should_run_duty_audit,
)
from factory.idle_health import AUDIT_DEADLINE_SEC, reconcile
from factory.state import FactoryStore, is_proc_zombie, read_proc_start_ticks

REPO_ROOT = Path(__file__).resolve().parents[2]
REAL_POPEN = subprocess.Popen   # tests patch subprocess.Popen globally
HEALTHY = json.dumps({"action": "healthy", "diagnosis": "Rows look valid", "evidence": "DB read"})
NEWER = json.dumps({"action": "healthy", "diagnosis": "Newer verdict", "evidence": "DB read"})


class DutyOwnerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg = FactoryConfig.default_for_root(Path(self.tmp.name))
        self.store = FactoryStore(self.cfg.state_db_path)
        self.addCleanup(self.store.close)
        self.disp = Dispatcher(self.cfg, self.store)
        self.store.upsert_item("task", "Unfinished work", requires_spec=False, now=100)

    def sleeper(self):
        child = REAL_POPEN([sys.executable, "-B", "-c", "import time; time.sleep(120)"])
        self.addCleanup(lambda: (child.kill(), child.wait()))
        return child

    def slot(self):
        return duty_owner.status(duty_owner.record(self.store))

    def lose_slot_and_run_newer_audit(self):
        """The running audit stops verifying as the owner and a newer audit completes."""
        rec = duty_owner.record(self.store)
        rec["proc_start_ticks"] += 1
        self.store.set_flag("duty_activity", json.dumps(rec))
        newer = run_duty_audit(self.disp, force=True, audit_fn=lambda *_: NEWER, now=2000)
        self.assertEqual(newer["diagnosis"], "Newer verdict")

    def test_live_repair_beyond_the_old_guard_keeps_the_slot(self):
        reconcile(self.store, now=100)
        start = 160.0
        self.assertTrue(should_run_duty_audit(self.cfg, self.store, now=start)[0])
        later = start + IN_FLIGHT_GUARD_SEC + 8   # 1,028 s into the same audit
        seen = {}

        def repairing(trigger, _prompt):
            seen["due"] = should_run_duty_audit(self.cfg, self.store, now=later)
            seen["forced"] = run_duty_audit(self.disp, force=True, audit_fn=self.fail_if_called, now=later)
            seen["tick"] = run_duty_audit(self.disp, audit_fn=self.fail_if_called, now=later)
            seen["idle"] = reconcile(self.store, now=later)
            return HEALTHY

        result = run_duty_audit(self.disp, audit_fn=repairing, now=start)
        self.assertEqual(result["action"], "healthy")
        self.assertEqual(seen["due"], (False, "in_flight_guard"))
        self.assertIsNone(seen["forced"])
        self.assertIsNone(seen["tick"])
        self.assertEqual(seen["idle"]["state"], "investigating")
        self.assertIn("currently active", seen["idle"]["summary"])
        self.assertEqual(self.slot(), "none")
        self.assertEqual(json.loads(self.store.get_flag("last_duty_audit_json"))["at"], start)

    def fail_if_called(self, *_):
        raise AssertionError("an overlapping audit started while the owner was alive")

    def test_concurrent_audits_run_once(self):
        entered, release, calls, results = threading.Event(), threading.Event(), [], {}
        self.addCleanup(release.set)

        def slow(trigger, _prompt):
            calls.append(trigger)
            entered.set()
            release.wait(30)
            return HEALTHY

        def first():
            store = FactoryStore(self.cfg.state_db_path)
            try:
                results["first"] = run_duty_audit(Dispatcher(self.cfg, store), force=True, audit_fn=slow, now=500)
            finally:
                store.close()

        owner = threading.Thread(target=first)
        owner.start()
        self.assertTrue(entered.wait(30))
        self.assertIsNone(run_duty_audit(self.disp, force=True, audit_fn=slow, now=501))
        self.assertIsNone(run_duty_audit(self.disp, audit_fn=slow, now=502))
        release.set()
        owner.join(30)
        self.assertEqual(len(calls), 1)
        self.assertEqual(results["first"]["action"], "healthy")

    def test_overlapping_ticks_reserve_exactly_one_child(self):
        spawned, outcomes = [], []
        barrier = threading.Barrier(4)

        def spawn():
            spawned.append(self.sleeper())
            return spawned[-1]

        def tick():
            store = FactoryStore(self.cfg.state_db_path)
            try:
                barrier.wait(30)
                outcomes.append(duty_owner.launch(store, spawn, now=1000))
            finally:
                store.close()

        threads = [threading.Thread(target=tick) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(60)
        self.assertEqual(sorted(outcomes), [False, False, False, True])
        self.assertEqual(len(spawned), 1)
        self.assertEqual(duty_owner.record(self.store)["pid"], spawned[0].pid)
        self.assertEqual(self.slot(), "live")

    def test_tick_launches_one_audit_child_and_overlapping_ticks_do_not(self):
        cfg = replace(self.cfg, reviewer_commands={"claude": ("true",)})
        disp = Dispatcher(cfg, self.store)
        self.store.update_item_state("task", status="paused_diagnosis", park_reason="needs plan")
        children = []

        def fake_popen(argv, **_kw):
            if "duty-audit" in argv:
                children.append(self.sleeper())
                return children[-1]
            return self.sleeper()

        with patch("factory.dispatcher.subprocess.Popen", side_effect=fake_popen):
            disp.tick(config_path=Path("factory.toml"), now=10_000)
            first = duty_owner.record(self.store)
            # Later ticks, well past the old 17-minute guard, see the live child and spawn nothing.
            for later in (10_001, 10_000 + IN_FLIGHT_GUARD_SEC + 8, 14_000):
                disp.tick(config_path=Path("factory.toml"), now=later)
        self.assertEqual(len(children), 1)
        self.assertEqual((first["pid"], first["launch"]), (children[0].pid, True))
        self.assertEqual(duty_owner.record(self.store)["token"], first["token"])
        self.assertEqual(self.slot(), "live")

    def test_reserved_child_adopts_its_reservation_and_nobody_else_can(self):
        script = (
            "import json, sys\n"
            "from pathlib import Path\n"
            "from factory.config import FactoryConfig\n"
            "from factory.dispatcher import Dispatcher\n"
            "from factory.duty_officer import run_duty_audit\n"
            "from factory.state import FactoryStore\n"
            "cfg = FactoryConfig.default_for_root(Path(sys.argv[1]))\n"
            "store = FactoryStore(cfg.state_db_path)\n"
            "print(json.dumps(run_duty_audit(Dispatcher(cfg, store), force=True, now=900.0,"
            " audit_fn=lambda *_: sys.argv[2])))\n"
        )
        idle = self.sleeper()
        self.assertTrue(duty_owner.launch(self.store, lambda: idle, now=800))
        self.assertIsNone(run_duty_audit(self.disp, force=True, audit_fn=self.fail_if_called, now=801))
        idle.kill()
        idle.wait()

        children = []

        def spawn():
            children.append(REAL_POPEN(
                [sys.executable, "-B", "-c", script, self.tmp.name, HEALTHY],
                cwd=str(REPO_ROOT), stdout=subprocess.PIPE, text=True))
            return children[-1]

        self.assertTrue(duty_owner.launch(self.store, spawn, now=1000))   # the dead reservation is reclaimed
        out, _ = children[0].communicate(timeout=120)
        self.assertEqual(json.loads(out)["action"], "healthy")
        self.assertEqual(self.slot(), "none")
        self.assertEqual(json.loads(self.store.get_flag("last_duty_audit_json"))["at"], 900.0)

    def test_dead_owner_is_reclaimed_then_retries_back_off(self):
        first = self.sleeper()
        self.assertTrue(duty_owner.launch(self.store, lambda: first, now=1000))
        self.assertEqual(self.slot(), "live")
        first.kill()
        deadline = time.monotonic() + 10
        while not is_proc_zombie(first.pid) and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(self.slot(), "dead")   # a zombie is not a live owner
        first.wait()
        due, reason = should_run_duty_audit(self.cfg, self.store, now=1001)
        self.assertTrue(due, reason)            # freed at once, not after the 17-minute guard

        second = self.sleeper()
        self.assertTrue(duty_owner.launch(self.store, lambda: second, now=1001))
        self.assertEqual(duty_owner.record(self.store)["reclaims"], 1)
        second.kill()
        second.wait()
        self.assertEqual(should_run_duty_audit(self.cfg, self.store, now=1002), (False, "in_flight_guard"))
        self.assertFalse(duty_owner.launch(self.store, self.fail_if_called, now=1002))

        third = self.sleeper()
        self.assertTrue(duty_owner.launch(self.store, lambda: third, now=1001 + IN_FLIGHT_GUARD_SEC))
        self.assertEqual(duty_owner.record(self.store)["reclaims"], 2)
        third.kill()
        third.wait()
        # An operator-forced audit may still reclaim a dead owner during the back-off.
        self.assertEqual(run_duty_audit(self.disp, force=True, audit_fn=lambda *_: HEALTHY, now=1003)["action"], "healthy")
        self.assertEqual(self.slot(), "none")

    def test_reused_pid_with_a_different_start_time_is_not_a_live_owner(self):
        child = self.sleeper()
        self.store.set_flag("duty_activity", json.dumps({
            "pid": child.pid, "proc_start_ticks": read_proc_start_ticks(child.pid) + 1,
            "token": "old", "reserved_at": 1}))
        self.assertEqual(self.slot(), "dead")
        self.assertIsNotNone(duty_owner.claim(self.store, now=2))
        self.assertEqual(self.slot(), "live")

    def test_idle_health_trusts_only_a_live_owner_past_the_audit_deadline(self):
        reconcile(self.store, now=100)
        child = self.sleeper()
        self.assertTrue(duty_owner.launch(self.store, lambda: child, now=160))
        state = reconcile(self.store, now=100 + AUDIT_DEADLINE_SEC + 60)
        self.assertEqual(state["state"], "investigating")
        self.assertIn("currently active", state["summary"])
        child.kill()
        child.wait()
        state = reconcile(self.store, now=100 + AUDIT_DEADLINE_SEC + 61)
        self.assertEqual(state["state"], "needs_owner")
        self.assertIn("did not complete a diagnosis", state["summary"])

    def test_delayed_completion_cannot_overwrite_a_newer_result(self):
        def delayed(_trigger, _prompt):
            self.lose_slot_and_run_newer_audit()
            return json.dumps({"action": "enqueue_master_fix", "item": "MASTER-LATE", "title": "Late",
                               "spec_text": "unused", "diagnosis": "Old verdict", "evidence": "old"})

        late = run_duty_audit(self.disp, force=True, audit_fn=delayed, now=1000)
        self.assertEqual(late["action"], "audit_superseded")
        self.assertIsNone(self.store.get_item("MASTER-LATE"))
        published = json.loads(self.store.get_flag("last_duty_audit_json"))
        self.assertEqual((published["diagnosis"], published["at"]), ("Newer verdict", 2000))
        self.assertEqual(self.store.get_flag("last_duty_audit_at"), "2000")
        self.assertEqual(self.slot(), "none")

    def test_delayed_promotion_still_wakes_duty_but_keeps_the_newer_result(self):
        def audit(*_):
            return json.dumps({"action": "flag_factory_bug", "diagnosis": "Parser stalls",
                               "fix_scope": "Repair factory/helper.py", "evidence": "log"})

        def promote(_cfg, store, record):
            self.lose_slot_and_run_newer_audit()
            with store._conn:
                store._conn.execute(
                    "INSERT INTO self_repairs(repair_id, retro_id, item, attempt, status, commit_sha, created_at) "
                    "VALUES('late-repair', ?, ?, 1, 'landed', ?, 1000)", (record["retro_id"], record["item"], "a" * 40))
            return {"status": "landed", "repair_id": "late-repair", "commit_sha": "a" * 40}

        run_duty_audit(self.disp, force=True, audit_fn=audit, self_repair_fn=promote, now=1000)
        self.assertEqual(json.loads(self.store.get_flag("last_duty_audit_json"))["diagnosis"], "Newer verdict")
        self.assertEqual(self.store.get_flag("last_duty_audit_at"), "0")
        self.assertEqual(self.slot(), "none")

    def test_promotion_wakeup_raised_during_a_long_audit_survives_it(self):
        def audit(*_):
            self.store.set_flag("last_duty_audit_at", "0")
            self.assertEqual(should_run_duty_audit(self.cfg, self.store, now=5000), (False, "in_flight_guard"))
            return HEALTHY

        run_duty_audit(self.disp, force=True, audit_fn=audit, now=100)
        self.assertEqual(self.store.get_flag("last_duty_audit_at"), "0")
        self.assertEqual(should_run_duty_audit(self.cfg, self.store, now=5001), (True, SELF_REPAIR_WAKEUP))

    def test_audit_that_raises_releases_the_slot(self):
        def audit(*_):
            return json.dumps({"action": "flag_factory_bug", "diagnosis": "Parser stalls",
                               "fix_scope": "Repair factory/helper.py", "evidence": "log"})

        def broken(*_):
            raise RuntimeError("repair crashed")

        with self.assertRaises(RuntimeError):
            run_duty_audit(self.disp, force=True, audit_fn=audit, self_repair_fn=broken, now=1000)
        self.assertEqual(self.slot(), "none")
        self.assertEqual(self.store.get_flag("duty_activity"), "")


if __name__ == "__main__":
    unittest.main()
