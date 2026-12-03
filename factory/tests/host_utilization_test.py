"""Unit tests for build-host discovery, SQLite host_samples, and 24h utilization timelines."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import time
import unittest

from factory.config import FactoryConfig
from factory.hosts import BuildHostSpec, discover_build_hosts, ensure_fresh_host_samples
from factory.state import FactoryStore
from factory.web_builds import build_builds_payload, render_builds_tab


class HostUtilizationTests(unittest.TestCase):
    def test_discover_hosts_and_render_24h_utilization_timeline(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = FactoryConfig.default_for_root(root)
            offload = root / "offload"
            offload.mkdir(parents=True, exist_ok=True)
            (offload / "hosts.json").write_text(
                json.dumps({"pc": {"root": "/srv/db", "runner": "/bin/r", "port": 22022, "host_key_alias": "host-a"}}),
                encoding="utf-8",
            )
            (offload / "hosts-pc2.json").write_text(
                json.dumps({"pc": {"root": "/srv/db", "runner": "/bin/r", "port": 22023, "host_key_alias": "host-b"}}),
                encoding="utf-8",
            )

            specs = discover_build_hosts(cfg, offload_root=offload)
            self.assertEqual([s.host_id for s in specs], ["local", "ssh-22022", "ssh-22023"])

            # Create two synthetic Cargo offload receipts in the last 24h
            now = time.time()
            req_dir = offload / "requests" / "slug-a" / "job-1"
            req_dir.mkdir(parents=True, exist_ok=True)
            (req_dir / "request.json").write_text(
                json.dumps(
                    {
                        "job": "job-1",
                        "repo": "/repo/.claude/worktrees/item-1",
                        "args": ["test", "-p", "melody-score-package", "--lib"],
                        "phase": "terminal",
                        "host": "pc",
                        "hosts_config": str(offload / "hosts.json"),
                        "captured_at": now - 1200.0,
                        "execution_settings": {"cpu": 16},
                        "receipt": {
                            "result": {"code": 0},
                            "execution": {
                                "slot": "2",
                                "preparation-started": str(now - 1190.0),
                                "preparation-finished": str(now - 1185.0),
                                "command-started": str(now - 1185.0),
                                "command-finished": str(now - 285.0),
                            },
                        },
                    }
                ),
                encoding="utf-8",
            )

            def fake_probe(host_specs: list[BuildHostSpec], *, now: float | None = None) -> list[dict[str, object]]:
                ts = float(now or 0.0)
                return [
                    {
                        "host_id": s.host_id,
                        "label": s.label,
                        "hostname": f"node-{s.host_id}",
                        "sampled_at": ts,
                        "reachable": True,
                        "cpus": 32 if s.mode == "ssh" else 16,
                        "cpu_pct": 62.5 if s.host_id == "ssh-22022" else 4.0,
                        "load_1m": 18.2 if s.host_id == "ssh-22022" else 0.5,
                        "mem_total_gib": 120.0,
                        "mem_used_gib": 48.0,
                        "mem_pct": 40.0,
                        "disk_total_gib": 500.0,
                        "disk_free_gib": 250.0,
                        "disk_pct": 50.0,
                    }
                    for s in host_specs
                ]

            from dataclasses import replace

            cfg_with_offload = replace(cfg, cargo_offload_dir=offload)
            store = FactoryStore(cfg_with_offload.state_db_path)
            try:
                samples = ensure_fresh_host_samples(
                    cfg_with_offload,
                    store,
                    offload_root=offload,
                    probe_fn=fake_probe,
                    now=now - 1800.0,
                )
                self.assertEqual(len(samples), 3)

                payload = build_builds_payload(
                    cfg_with_offload,
                    store,
                    probe_fn=fake_probe,
                    now=now,
                )
                self.assertEqual(payload["summary"]["host_count"], 3)
                self.assertEqual(payload["summary"]["reachable_hosts"], 3)
                hosts_by_id = {h["host_id"]: h for h in payload["hosts"]}
                self.assertEqual(hosts_by_id["ssh-22022"]["jobs_24h"], 1)
                self.assertGreater(hosts_by_id["ssh-22022"]["duty_24h_pct"], 0.0)
                self.assertEqual(hosts_by_id["ssh-22023"]["jobs_24h"], 0)

                series_by_id = {s["host_id"]: s for s in payload["utilization_timeline"]["series"]}
                self.assertEqual(len(series_by_id["ssh-22022"]["buckets"]), 48)
                self.assertGreater(series_by_id["ssh-22022"]["buckets"][-1]["duty_pct"], 45.0)

                rendered = render_builds_tab(payload)
                self.assertIn("Build Hosts (Live CPU / RAM / Disk", rendered)
                self.assertIn("Host Utilization Over Time", rendered)
                self.assertIn("<svg", rendered)
                self.assertIn("node-ssh-22022", rendered)
                self.assertIn("node-ssh-22023", rendered)
            finally:
                store.close()



    def test_select_offload_hosts_file_balances_idle_host_and_sticky_affinity(self) -> None:
        from dataclasses import replace
        from factory.hosts import select_offload_hosts_file

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            offload = root / "offload"
            offload.mkdir(parents=True, exist_ok=True)
            h1 = offload / "hosts.json"
            h2 = offload / "hosts-pc2.json"
            h1.write_text(json.dumps({"pc": {"root": "/srv/db", "runner": "/bin/r", "port": 22022, "host_key_alias": "host-a"}}), encoding="utf-8")
            h2.write_text(json.dumps({"pc": {"root": "/srv/db", "runner": "/bin/r", "port": 22023, "host_key_alias": "host-b"}}), encoding="utf-8")

            cfg = replace(FactoryConfig.default_for_root(root), cargo_offload_dir=offload)
            store = FactoryStore(cfg.state_db_path)
            try:
                now = time.time()
                # When ssh-22022 is busy (load 20 / 32 = 0.625) and ssh-22023 is idle (load 0.2 / 32 = 0.006),
                # EVERY worktree spills to the idle host-b (hosts-pc2.json)!
                store.record_host_samples(
                    [
                        {"host_id": "ssh-22022", "label": "SSH (:22022)", "hostname": "box", "sampled_at": now, "reachable": True, "cpus": 32, "cpu_pct": 65.0, "load_1m": 20.0, "mem_total_gib": 120.0, "mem_used_gib": 48.0, "mem_pct": 40.0, "disk_total_gib": 500.0, "disk_free_gib": 200.0, "disk_pct": 60.0},
                        {"host_id": "ssh-22023", "label": "SSH (:22023)", "hostname": "pc2", "sampled_at": now, "reachable": True, "cpus": 32, "cpu_pct": 1.0, "load_1m": 0.2, "mem_total_gib": 108.0, "mem_used_gib": 2.0, "mem_pct": 1.8, "disk_total_gib": 2000.0, "disk_free_gib": 340.0, "disk_pct": 83.0},
                    ],
                    now=now,
                )
                for slug in ("item-alpha", "item-beta", "item-gamma", "item-delta"):
                    self.assertEqual(select_offload_hosts_file(cfg, store, slug, offload_root=offload), str(h2))

                # When both hosts are evenly loaded, worktrees shard across both hosts with sticky affinity!
                store.record_host_samples(
                    [
                        {"host_id": "ssh-22022", "label": "SSH (:22022)", "hostname": "box", "sampled_at": now + 10, "reachable": True, "cpus": 32, "cpu_pct": 10.0, "load_1m": 2.0, "mem_total_gib": 120.0, "mem_used_gib": 20.0, "mem_pct": 16.0, "disk_total_gib": 500.0, "disk_free_gib": 200.0, "disk_pct": 60.0},
                        {"host_id": "ssh-22023", "label": "SSH (:22023)", "hostname": "pc2", "sampled_at": now + 10, "reachable": True, "cpus": 32, "cpu_pct": 10.0, "load_1m": 2.0, "mem_total_gib": 108.0, "mem_used_gib": 18.0, "mem_pct": 16.0, "disk_total_gib": 2000.0, "disk_free_gib": 340.0, "disk_pct": 83.0},
                    ],
                    now=now + 10,
                )
                chosen = {select_offload_hosts_file(cfg, store, f"wt-{i}", offload_root=offload) for i in range(20)}
                self.assertEqual(chosen, {str(h1), str(h2)})
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
