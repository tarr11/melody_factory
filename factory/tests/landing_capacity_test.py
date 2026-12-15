"""Landing capacity recovery with a tempfile database and local Git remote."""

from pathlib import Path
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from factory.bandit import PoolQuotaSnapshot
from factory.config import FactoryConfig
from factory.dispatcher import Dispatcher
from factory.spec import validate_acceptance_spec
from factory.state import FactoryStore
from factory.tests.factory_live_test import _init_git_repo_with_origin, _python_spec_text
from factory.worker import _reclaim_landing_checkout, build_real_merge_and_gate_fn, prepare_git_worktree


class LandingCapacityTests(unittest.TestCase):
    def test_disk_refusal_uses_one_incident_and_retries_full_batch_at_floor(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        repo, origin, base = _init_git_repo_with_origin(root)
        config = FactoryConfig.default_for_root(root, repo_root=repo)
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
                                spec_sha256=spec.spec_sha256, diff_sha256="test", verdict="approve",
                                rejection_reason="none", notes="approved", duration_sec=0,
                                review_base_sha=base, review_head_sha=head)
            store.update_item_state(item, status="ready_to_land", head_sha=head)

        before = {item: store.get_item(item) for item in items}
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
