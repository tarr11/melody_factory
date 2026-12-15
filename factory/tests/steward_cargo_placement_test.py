"""A fleet Cargo incident needs a local compiler and the owning run's placement."""

from dataclasses import replace
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from factory.config import FactoryConfig
from factory.dispatcher import Dispatcher
from factory.state import FactoryStore
from factory.steward import detect_steward_incidents


class StewardCargoPlacementTests(unittest.TestCase):
    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.offload = root / "offload"
        self.offload.mkdir()
        self.hosts_file = self.offload / "hosts.json"
        self.ssh_hosts = {"pc": {"port": 22023, "root": "/srv/build", "runner": "/bin/runner"}}
        self.hosts_file.write_text(json.dumps(self.ssh_hosts))
        self.cfg = replace(FactoryConfig.default_for_root(root), cargo_offload_dir=self.offload)
        self.store = FactoryStore(self.cfg.state_db_path)
        self.addCleanup(self.store.close)
        self.now = 5000.0
        self.store.record_host_samples([
            {"host_id": "local", "cpus": 16, "load_1m": 18.0},
            {"host_id": "ssh-22023", "cpus": 32, "load_1m": 0.1},
        ], now=self.now)
        self.proc = root / "proc"
        self.proc.mkdir()

    def _dispatch(self):
        self.store.upsert_item("slice", "Candidate slice", requires_spec=False)
        dispatcher = Dispatcher(self.cfg, self.store, read_proc_ticks=lambda _: 100)

        def launch(_cmd, *, cwd, env, log_path):
            log_path.parent.mkdir(parents=True)
            self.assertEqual(env["MELODY_CARGO_HOSTS"], str(self.hosts_file))
            return SimpleNamespace(pid=200)

        with patch("factory.dispatcher.launch_in_session", side_effect=launch):
            return dispatcher.dispatch_one(
                "slice", base_sha="a" * 40, quotas={}, cmd_builder=lambda *_: ["worker"],
                now=self.now - 300,
            )

    def _completed_ssh_job(self, run) -> None:
        job_dir = self.offload / "requests" / "worktree-bucket" / "job-remote"
        job_dir.mkdir(parents=True)
        (job_dir / "request.json").write_text(json.dumps({
            "job": "job-remote",
            "repo": str(self.cfg.worktrees_root / run.worktree_slug),
            "hosts_config": str(self.hosts_file),
            "args": ["test", "--lib"],
            "captured_at": self.now - 180,
            "phase": "terminal",
            "host": "pc",
            "receipt": {"execution": {"command-finished": self.now - 60}, "result": {"code": 0}},
        }))
        self.store.update_run_heartbeat(run.run_id, pc_job_id="job-remote", now=self.now - 60)

    def _process(self, pid: int, parent: int, ticks: int, name: str, *args: str) -> None:
        folder = self.proc / str(pid)
        folder.mkdir(exist_ok=True)
        fields = ["S", str(parent), *(["0"] * 17), str(ticks)]
        (folder / "stat").write_text(f"{pid} ({name}) {' '.join(fields)}\n")
        (folder / "cmdline").write_bytes(b"\0".join(arg.encode() for arg in (name, *args)) + b"\0")
        (folder / "exe").unlink(missing_ok=True)
        (folder / "exe").symlink_to(f"/toolchain/bin/{name}")

    def _incidents(self):
        with patch("factory.cargo_placement._PROC_ROOT", self.proc):
            return detect_steward_incidents(self.cfg, self.store, now=self.now)

    def test_review_with_completed_ssh_job_and_idle_ssh_host(self) -> None:
        run = self._dispatch()
        self._completed_ssh_job(run)
        self.store.record_review_handoff(
            run.run_id, head_sha="b" * 40, quota_delta_pct=0, input_tokens=0,
            cached_tokens=0, cache_write_tokens=0, output_tokens=0, est_cost_usd=0,
            now=self.now - 30,
        )
        self.assertEqual(self._incidents(), [])

    def test_live_local_compilation_under_ssh_only_assignment(self) -> None:
        run = self._dispatch()
        self._completed_ssh_job(run)
        self._process(200, 1, 100, "worker")
        self._process(201, 200, 110, "cargo", "test", "--lib")
        self._process(202, 201, 120, "rustc", "--crate-name", "slice", "--emit=link", "src/lib.rs")

        incident, = self._incidents()
        self.assertEqual((incident.kind, incident.item, incident.run_id),
                         ("local_cargo_bleed", "_fleet", run.run_id))
        self.assertIn("rustc PID 202", incident.summary)
        self.assertIn(str(self.hosts_file), incident.summary)

    def test_completed_job_cannot_supply_a_missing_dispatch_receipt(self) -> None:
        run = self._dispatch()
        self._completed_ssh_job(run)
        (self.cfg.effective_runs_dir / run.run_id / "cargo-placement.json").unlink()
        self._process(200, 1, 100, "worker")
        self._process(201, 200, 110, "rustc", "src/lib.rs")
        self.assertEqual(self._incidents(), [])

    def test_unrelated_compiler_probes_and_reused_worker_pid(self) -> None:
        self._dispatch()
        self._process(200, 1, 100, "worker")
        self._process(201, 200, 110, "cargo", "test", "--lib")
        self._process(202, 201, 120, "rustc", "-", "--print=file-names")
        self._process(300, 1, 120, "rustc", "src/lib.rs")
        self.assertEqual(self._incidents(), [])

        self._process(200, 1, 105, "worker")
        self._process(202, 201, 120, "rustc", "src/lib.rs")
        self.assertEqual(self._incidents(), [])

    def test_local_placement_allowed_by_dispatch(self) -> None:
        self.hosts_file.write_text(json.dumps(self.ssh_hosts | {"codex": {"runner": "/bin/local-runner"}}))
        self._dispatch()
        self._process(200, 1, 100, "worker")
        self._process(201, 200, 110, "rustc", "src/lib.rs")
        self.assertEqual(self._incidents(), [])
