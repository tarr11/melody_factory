"""Landing capacity recovery with a tempfile database and local Git remote."""

from dataclasses import replace
import fcntl
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from factory.bandit import PoolQuotaSnapshot
from factory.config import FactoryConfig, load_config
from factory.dispatcher import Dispatcher
from factory.duty_officer import run_duty_audit
from factory.reviewer import review_completed_run, review_diff_sha256
from factory.spec import validate_acceptance_spec
from factory.state import FactoryStore
from factory.tests.factory_live_test import _init_git_repo_with_origin, _python_spec_text
from factory.web import build_status_payload, render_moving_tab, render_needs_you_card
from factory.worker import (
    _reclaim_landing_checkout, build_real_merge_and_gate_fn, poll_and_advance_runs, prepare_git_worktree,
)

GIB = 1024**3


def make_receipt(jobs: Path, name: str) -> Path:
    receipt = jobs / "cargo-offload-test" / name
    receipt.mkdir(parents=True)
    locks = jobs.parent / "locks"
    locks.mkdir(exist_ok=True)
    (locks / "jobs-cargo-offload-test.lock").touch()
    fields = {
        "status": "0\n",
        "result.json": json.dumps({"code": 0, "outcome": "completed", "incomplete": False}),
        "cleanup-finished": "1\n",
        "log": "Cargo output\n",
        "evidence.log": "Cargo evidence\n",
        "job.lock": "",
        "cleanup.lock": "",
        "lifecycle.lock": "",
    }
    for name, value in fields.items():
        path = receipt / name
        path.write_text(value)
        os.utime(path, (1, 1))
    return receipt


class LandingCapacityTests(unittest.TestCase):
    def ready_batch(self):
        """Two independently approved items waiting to land."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        repo, origin, base = _init_git_repo_with_origin(root)
        # Low-disk cleanup must never reach the host's real Cargo cache.
        config = replace(FactoryConfig.default_for_root(root, repo_root=repo), cargo_offload_dir=root / "cargo")
        store = FactoryStore(config.state_db_path)
        self.addCleanup(store.close)
        dispatcher = Dispatcher(config, store)
        quotas = {"codex": PoolQuotaSnapshot("codex", 90, 4)}

        # Independent items would normally be retried individually after a batch failure.
        items = ("first", "second")
        for item in items:
            checkout = config.worktrees_root / item
            prepare_git_worktree(repo_root=repo, worktree_path=checkout,
                                 branch_name=f"factory/{item}", base_sha=base)
            source = f"{item}.py"
            (checkout / source).write_text("VALUE = 2\n")
            git = ["git", "-C", str(checkout)]
            subprocess.run([*git, "add", source], check=True, capture_output=True)
            subprocess.run([*git, "commit", "-m", item], check=True, capture_output=True)
            head = subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip()
            store.upsert_item(item, item)
            spec = validate_acceptance_spec(_python_spec_text(item), approved_by="Doug")
            store.attach_spec(spec)
            store.record_run_start(run_id=item, item=item, worktree_slug=item, round_number=1,
                                   arm_key="test", pid=0, pgid=0, base_sha=base)
            store.finish_run_record(item, status="succeeded", exit_code=0, head_sha=head)
            store.record_review(run_id=item, item=item, reviewer_pool="agy", reviewer_model="test",
                                spec_sha256=spec.spec_sha256, diff_sha256=review_diff_sha256(repo, base, head),
                                verdict="approve",
                                rejection_reason="none", notes="approved", duration_sec=0,
                                review_base_sha=base, review_head_sha=head)
            store.update_item_state(item, status="ready_to_land", head_sha=head)

        before = {item: store.get_item(item) for item in items}
        return root, repo, origin, config, store, quotas, items, before

    def refused_batch(self):
        root, repo, origin, config, store, quotas, items, before = self.ready_batch()
        dispatcher = Dispatcher(config, store)
        gate_script = root / "gate.py"
        launches = root / "gate-launches"
        gate_script.write_text(
            "from pathlib import Path\n"
            "import sys\n"
            "log = Path(sys.argv[1])\n"
            "first = not log.exists()\n"
            "with log.open('a') as stream:\n"
            "    stream.write('gate\\n')\n"
            "if first:\n"
            "    print('DISK GUARD: only 49GB free (floor 50GB) on the filesystem holding this checkout.')\n"
            "    sys.exit(1)\n"
            "assert Path('first.py').is_file() and Path('second.py').is_file()\n"
        )
        gate = build_real_merge_and_gate_fn(config, store, gate_cmd=(sys.executable, "-B", str(gate_script), str(launches)))
        started = time.time()
        first = dispatcher.tick(quotas=quotas, merge_and_gate_fn=gate, now=started).land_outcome
        self.assertEqual(first.gate_exit_code, 1)
        self.assertEqual(launches.read_text().splitlines(), ["gate"])
        self.assertFalse((config.worktrees_root / "_batch_land").exists())
        for item in items:
            self.assertTrue((config.worktrees_root / item / f"{item}.py").is_file())

        return root, repo, origin, config, store, quotas, items, before, gate_script, launches, started

    def test_disk_refusal_uses_one_incident_and_retries_full_batch_at_floor(self):
        (root, repo, origin, config, store, quotas, items, before,
         gate_script, launches, started) = self.refused_batch()
        # The next ticks may run in a new dispatcher process, including the detached landing path.
        restarted_store = FactoryStore(config.state_db_path)
        self.addCleanup(restarted_store.close)
        landing_pid = 42001
        dispatcher = Dispatcher(config, restarted_store, is_pgid_alive=lambda pid: pid == landing_pid,
                                read_proc_ticks=lambda _pid: None)
        gate = build_real_merge_and_gate_fn(config, restarted_store,
                                            gate_cmd=(sys.executable, "-B", str(gate_script), str(launches)))
        floor = 50 * 1024**3
        free_bytes = floor - 1
        checkout_free_bytes = floor - 1

        def disk_usage(path):
            if path == config.worktrees_root / "_batch_land":
                if not path.exists():
                    raise FileNotFoundError(path)
                return SimpleNamespace(free=checkout_free_bytes)
            self.assertEqual(path, config.worktrees_root)
            return SimpleNamespace(free=free_bytes)

        with patch("factory.worker.shutil.disk_usage", side_effect=disk_usage), \
                patch("factory.dispatcher.launch_in_session", return_value=SimpleNamespace(pid=landing_pid)) as launch:
            for minute in range(1, 5):
                tick = dispatcher.tick(quotas=quotas, async_land=True, now=started + minute * 60)
                self.assertEqual(tick.land_outcome.reason, "landing waits for disk capacity")
            synchronous = dispatcher.tick(quotas=quotas, merge_and_gate_fn=gate, now=started + 300)
            self.assertEqual(synchronous.land_outcome.reason, "landing waits for disk capacity")
            launch.assert_not_called()
            self.assertEqual(launches.read_text().splitlines(), ["gate"])
            self.assertEqual([row["gate_exit_code"] for row in store.list_landings()], [1])
            for item in items:
                self.assertEqual(store.get_item(item), before[item])
                self.assertEqual(store.get_run(item)["status"], "succeeded")
                self.assertIsNotNone(store.landing_review(before[item]))

            free_bytes = floor
            rebuilt = dispatcher.land_ready_batch(merge_and_gate_fn=gate, now=started + 330)
            self.assertEqual(rebuilt.reason, "landing waits for disk capacity")
            self.assertEqual(launches.read_text().splitlines(), ["gate"])
            self.assertIsNotNone(store.open_landing_capacity_incident())

            checkout_free_bytes = floor
            resumed = dispatcher.tick(quotas=quotas, async_land=True, now=started + 360).land_outcome
            self.assertTrue(resumed.reason.startswith("async_land_spawned:"))
            duplicate = dispatcher.tick(quotas=quotas, async_land=True, now=started + 420).land_outcome
            self.assertEqual(duplicate.reason, "async_land_already_running")
            launch.assert_called_once()
            # Run the detached CLI's landing entry point against the recovered filesystem.
            recovered = dispatcher.land_ready_batch(merge_and_gate_fn=gate, now=started + 420)
            self.assertTrue(recovered.landed)
            self.assertCountEqual(recovered.items, items)
            restarted_store.release_worktree_lock("_batch_land", run_id=resumed.reason.split(":", 1)[1])
            self.assertIsNone(dispatcher.tick(quotas=quotas, async_land=True, now=started + 480).land_outcome)
            launch.assert_called_once()

        self.assertEqual(launches.read_text().splitlines(), ["gate", "gate"])
        self.assertEqual([row["gate_exit_code"] for row in store.list_landings()], [0, 1])
        events = [row for row in store.list_inbox_events() if row["category"] == "landing_capacity"]
        self.assertEqual(len(events), 1)
        self.assertIn("floor 50GB", events[0]["detail"])
        self.assertTrue(events[0]["resolved"])
        landed_head = subprocess.check_output(["git", "--git-dir", str(origin), "rev-parse", "master"], text=True).strip()
        self.assertEqual(landed_head, recovered.candidate_sha)

    def test_tick_archives_verified_logs_and_lands_after_scratch_reclaim(self):
        (root, repo, origin, config, store, quotas, items, _, gate_script,
         launches, started) = self.refused_batch()
        incident = store.open_landing_capacity_incident()["id"]
        jobs = root / "cargo/local-host/cache/jobs"
        corrupt, leased, pinned, recent, incomplete, expired, surplus = [
            make_receipt(jobs, name) for name in ("a-conflict", "b-leased", "c-pinned", "d-recent",
                                                  "e-incomplete", "f-expired", "g-surplus")
        ]
        (pinned / "retain-attempt").touch()
        (recent / "status").touch()
        (incomplete / "cleanup-finished").unlink()
        archive = Path(self.enterContext(tempfile.TemporaryDirectory(dir="/dev/shm")))
        bad_copy = archive / corrupt.relative_to(jobs) / "evidence.log"
        bad_copy.parent.mkdir(parents=True)
        bad_copy.write_bytes(b"wrong evidence")

        config_file = root / "factory.toml"

        def restart(destination=None):
            settings = {
                "repo_root": str(repo), "worktrees_root": str(config.worktrees_root),
                "state_db_path": str(config.state_db_path), "cargo_offload_dir": "cargo",
            }
            if destination is not None:
                settings["cargo_log_archive_dir"] = str(destination)
            config_file.write_text("\n".join(f"{key} = {json.dumps(value)}" for key, value in settings.items()))
            loaded = load_config(config_file)
            return Dispatcher(loaded, store), build_real_merge_and_gate_fn(
                loaded, store, gate_cmd=(sys.executable, "-B", str(gate_script), str(launches)))

        operator_action = (
            f"Provision a private directory writable by the Factory tick under {archive.parent}. "
            f"Set its absolute path as the top-level cargo_log_archive_dir in {config_file}."
        )
        endpoint = "https://push.example.test/landing-capacity"
        store.upsert_push_subscription(endpoint=endpoint, p256dh="key", auth="auth", max_subscriptions=1)
        floor = 50 * 1024**3

        def disk_usage(path):
            path.stat()  # The refused scratch checkout was removed.
            self.assertIn(path, (config.worktrees_root, config.worktrees_root / "_batch_land"))
            return SimpleNamespace(free=floor - 1 if (expired / "log").exists() else floor + 1)

        lock = self.enterContext((leased / "job.lock").open("rb"))
        fcntl.flock(lock, fcntl.LOCK_EX)
        with patch("factory.worker.shutil.disk_usage", side_effect=disk_usage), patch("factory.push.spawn_delivery"):
            dispatcher, gate = restart()
            for offset, trigger in ((10, "zero_landings_in_3h"), (20, "periodic_90m_audit")):
                def audit(*_):
                    return json.dumps({
                        "action": "flag_factory_bug",
                        "diagnosis": f"Landing blocked; audit at +{offset}",
                        "fix_scope": f"{operator_action} Then let the normal tick retry."
                        if offset == 20 else operator_action,
                        "evidence": f"Incident #{incident}; checkout below its 50 GiB floor",
                    })

                run_duty_audit(dispatcher, force=True, audit_fn=audit, trigger_reason_override=trigger,
                               self_repair_fn=lambda *_: self.fail("Host fix entered repository self-repair"),
                               now=started + offset)
            pending = store.list_pending_decision_pushes(endpoint)
            self.assertEqual(len(pending), 1)
            notice = pending[0]
            self.assertIn(f"#{incident}", notice["summary"])
            self.assertIn(operator_action, notice["detail"])
            self.assertIn(operator_action, render_moving_tab(build_status_payload(dispatcher.config, store)))
            self.assertIn(operator_action, render_needs_you_card(store))
            self.assertEqual([event["id"] for event in store.list_inbox_events()
                              if event["category"] == "needs_you"], [notice["id"]])

            blocked = dispatcher.tick(quotas=quotas, merge_and_gate_fn=gate, now=started + 60)
            self.assertEqual(blocked.land_outcome.reason, "landing waits for disk capacity")
            self.assertEqual([event["id"] for event in store.list_open_needs_you()], [notice["id"]])
            dispatcher, gate = restart(root)
            blocked = dispatcher.tick(quotas=quotas, merge_and_gate_fn=gate, now=started + 90)
            self.assertEqual(blocked.land_outcome.reason, "landing waits for disk capacity")
            self.assertTrue((expired / "log").exists())
            dispatcher, gate = restart(archive)
            # Observe the incident at the remote while the push is still in flight.
            hook = origin / "hooks/pre-receive"
            hook.write_text(
                f"#!{sys.executable}\nimport sqlite3\n"
                f"db = sqlite3.connect({str(config.state_db_path)!r})\n"
                f"assert db.execute('SELECT resolved FROM inbox_events WHERE id = ?', "
                f"({incident},)).fetchone() == (0,)\n"
            )
            hook.chmod(0o755)
            outcome = dispatcher.tick(quotas=quotas, merge_and_gate_fn=gate, now=started + 120).land_outcome
            self.assertGreater(disk_usage(config.worktrees_root).free, floor)
        self.assertTrue(outcome.landed)
        self.assertCountEqual(outcome.items, items)
        landed_head = subprocess.check_output(["git", "--git-dir", str(origin), "rev-parse", "master"], text=True).strip()
        self.assertEqual(landed_head, outcome.candidate_sha)
        self.assertIsNone(store.open_landing_capacity_incident())
        self.assertEqual(store.list_pending_decision_pushes(endpoint), [])
        self.assertTrue(next(event for event in store.list_inbox_events() if event["id"] == notice["id"])["resolved"])
        self.assertEqual(launches.read_text().splitlines(), ["gate", "gate"])
        for name in ("log", "evidence.log"):
            self.assertEqual((archive / expired.relative_to(jobs) / name).read_bytes(),
                             (leased / name).read_bytes())
            self.assertFalse((expired / name).exists())
            for job in (corrupt, leased, pinned, recent, incomplete, surplus):
                self.assertTrue((job / name).is_file())
        self.assertEqual(bad_copy.read_bytes(), b"wrong evidence")
        self.assertTrue((expired / "result.json").is_file())

    def test_preflight_without_gate_refusal_notifies_once_and_lands_after_recovery(self):
        root, _, origin, config, store, quotas, items, before = self.ready_batch()
        dispatcher = Dispatcher(config, store)
        endpoint = "https://push.example.test/landing-capacity"
        store.upsert_push_subscription(endpoint=endpoint, p256dh="key", auth="auth", max_subscriptions=1)
        launches = root / "gate-launches"
        gate = build_real_merge_and_gate_fn(config, store, gate_cmd=(
            sys.executable, "-B", "-c", f"open({str(launches)!r}, 'a').write('gate\\n')"))
        free_bytes = int(16.6 * GIB)
        started = time.time()

        with patch("factory.worker.shutil.disk_usage", side_effect=lambda _: SimpleNamespace(free=free_bytes)), \
                patch("factory.dispatcher.launch_in_session") as launch, patch("factory.push.spawn_delivery"):
            detached = dispatcher.tick(quotas=quotas, async_land=True, now=started).land_outcome
            incident = store.open_landing_capacity_incident()["id"]
            for minute in (1, 2):
                synchronous = dispatcher.tick(quotas=quotas, merge_and_gate_fn=gate, now=started + minute * 60)
                self.assertEqual(synchronous.land_outcome.reason, "landing waits for disk capacity")
            self.assertEqual(detached.reason, "landing waits for disk capacity")
            launch.assert_not_called()
            self.assertFalse(launches.exists())
            self.assertEqual(store.list_landings(), [])

            events = store.list_inbox_events()
            self.assertEqual([e["category"] for e in events if e["category"] == "landing_capacity"],
                             ["landing_capacity"])
            notice, = [e for e in events if e["category"] == "needs_you"]
            self.assertIn(f"#{incident}: add at least 34 GiB", notice["summary"])
            self.assertIn("16.6 GiB free", notice["detail"])
            self.assertIn("Do not delete other repositories' files", notice["detail"])
            self.assertEqual([e["id"] for e in store.list_pending_decision_pushes(endpoint)], [notice["id"]])
            self.assertIn("at least 34 GiB", render_needs_you_card(store))

            # A later Duty diagnosis adds its host setup to the same notification.
            archive_setup = "Set cargo_log_archive_dir to a directory on another filesystem."
            for _ in range(2):
                self.assertEqual(store.notify_landing_capacity_host(
                    incident, detail=archive_setup, now=started + 180), notice["id"])
            pending, = store.list_pending_decision_pushes(endpoint)
            self.assertEqual(pending["detail"], f"{notice['detail']}\n\n{archive_setup}")
            for item in items:
                self.assertEqual(store.get_item(item), before[item])
                self.assertIsNotNone(store.landing_review(before[item]))

            free_bytes = 50 * GIB
            outcome = dispatcher.tick(quotas=quotas, merge_and_gate_fn=gate, now=started + 240).land_outcome

        self.assertTrue(outcome.landed)
        self.assertCountEqual(outcome.items, items)
        self.assertEqual(launches.read_text().splitlines(), ["gate"])
        self.assertIsNone(store.open_landing_capacity_incident())
        self.assertEqual(store.list_open_needs_you(), [])
        self.assertTrue(all(e["resolved"] for e in store.list_inbox_events() if e["category"] == "needs_you"))
        landed_head = subprocess.check_output(["git", "--git-dir", str(origin), "rev-parse", "master"], text=True).strip()
        self.assertEqual(landed_head, outcome.candidate_sha)

    def test_low_disk_holds_quality_review_without_relaunch_until_recovery(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        repo, _, base = _init_git_repo_with_origin(root)
        config = replace(FactoryConfig.default_for_root(root, repo_root=repo), cargo_offload_dir=root / "cargo")
        store = FactoryStore(config.state_db_path)
        self.addCleanup(store.close)
        dispatcher = Dispatcher(config, store, is_pgid_alive=lambda _: False, read_proc_ticks=lambda _: None)
        checkout = config.worktrees_root / "candidate"
        prepare_git_worktree(repo_root=repo, worktree_path=checkout, branch_name="factory/candidate", base_sha=base)
        script = checkout / "dev/scripts/check-extended-quality.py"
        script.parent.mkdir(parents=True, exist_ok=True)
        script.write_text("raise SystemExit(0)\n")
        git = ["git", "-C", str(checkout)]
        subprocess.run([*git, "add", "."], check=True, capture_output=True)
        subprocess.run([*git, "commit", "-m", "candidate"], check=True, capture_output=True)
        head = subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip()
        store.upsert_item("candidate", "candidate", requires_spec=False)
        store.record_run_start(run_id="run", item="candidate", worktree_slug="candidate", round_number=1,
                               arm_key="test", pid=0, pgid=0, base_sha=base)
        store.update_item_state("candidate", status="running")
        rounds = store.get_item("candidate").round_count
        run_dir = config.effective_runs_dir / "run"
        run_dir.mkdir(parents=True)
        (run_dir / "exit.json").write_text('{"exit_code": 0}')
        free_bytes = 16 * GIB

        with patch("factory.worker.shutil.disk_usage", side_effect=lambda _: SimpleNamespace(free=free_bytes)), \
                patch("factory.worker._launch_review", return_value=True) as launch:
            for _ in range(3):
                outcome, = poll_and_advance_runs(dispatcher, background_reviews=True)
                self.assertEqual(outcome["waiting_for"], "disk_capacity")
            launch.assert_not_called()
            # A review already past the launch check reports the same incident and starts nothing.
            with self.assertRaisesRegex(RuntimeError, "below the disk floor"):
                review_completed_run(
                    config=config, store=store, item=store.get_item("candidate"), run_id="run",
                    worktree_path=checkout, base_sha=base, head_sha=head, worker_pool="codex",
                    reviewer_fn=lambda *_: self.fail("Reviewer started below the disk floor"))
            self.assertEqual(sorted(e["category"] for e in store.list_inbox_events()),
                             ["landing_capacity", "needs_you"])
            run = store.get_run("run")
            self.assertEqual((run["status"], run["head_sha"]), ("running", head))
            self.assertEqual(store.get_item("candidate").round_count, rounds)
            self.assertIsNone(store.latest_review_for_item("candidate"))

            free_bytes = 50 * GIB
            outcome, = poll_and_advance_runs(dispatcher, background_reviews=True)

        self.assertNotIn("waiting_for", outcome)
        launch.assert_called_once()
        self.assertEqual(launch.call_args.args[1].head_sha, head)
        # No landing is waiting to close the incident, so recovery closes it and the owner request.
        self.assertIsNone(store.open_landing_capacity_incident())
        self.assertEqual(store.list_open_needs_you(), [])

    def test_reclaim_preserves_checkout_with_ignored_content(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, _, base = _init_git_repo_with_origin(root)
            config = FactoryConfig.default_for_root(root, repo_root=repo)
            checkout = config.worktrees_root / "_batch_land"
            prepare_git_worktree(repo_root=repo, worktree_path=checkout,
                                 branch_name="factory/_batch_land", base_sha=base)
            (repo / ".git" / "info" / "exclude").write_text("/local-artifact\n")
            artifact = checkout / "local-artifact"
            artifact.write_text("unverified content")

            _reclaim_landing_checkout(config, checkout)

            self.assertEqual(artifact.read_text(), "unverified content")

    def test_prune_stale_requests_reclaims_old_entries_only(self):
        from factory.offload_archive import prune_stale_requests

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            req = root / "requests"
            req.mkdir()
            old_dir = req / "req-old"
            old_dir.mkdir()
            (old_dir / "payload").write_text("stale")
            fresh_dir = req / "req-fresh"
            fresh_dir.mkdir()
            (fresh_dir / "payload").write_text("fresh")
            old_ts = time.time() - 90_000
            os.utime(old_dir, (old_ts, old_ts))

            floor = 50 * 1024**3
            with patch(
                "factory.offload_archive.shutil.disk_usage",
                side_effect=lambda _: SimpleNamespace(free=floor - 1 if old_dir.exists() else floor + 1),
            ):
                removed = prune_stale_requests(req, root, floor)

            self.assertEqual(removed, 1)
            self.assertFalse(old_dir.exists())
            self.assertTrue(fresh_dir.exists())
