"""Build-host discovery and live OS resource utilization probing (local + SSH relays).

Discovers configured `build_hosts` plus `<cargo_offload_dir>/hosts*.json` SSH relays and
the local machine without hardcoding any private hostnames, IPs, or account paths.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import getpass
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import time
from typing import Any

from .config import FactoryConfig
from .state import FactoryStore


@dataclass(frozen=True)
class BuildHostSpec:
    host_id: str
    label: str
    mode: str  # "local" | "ssh"
    ssh_address: str = ""
    ssh_port: int = 22022
    host_key_alias: str = ""
    known_hosts: str = ""
    disk_path: str = "/"
    hosts_file: str = ""
    config_sources: tuple[str, ...] = ()


def _offload_ssh_settings(name, record):
    address = str(record.get("address") or f"{getpass.getuser()}@127.0.0.1")
    port = int(record.get("port") or 22022)
    raw_alias = str(record.get("host_key_alias") or "").strip()
    raw_known_hosts = str(record.get("known_hosts") or "").strip()
    ssh_dir = Path.home() / ".ssh"
    alias = raw_alias or name
    known_hosts = Path(raw_known_hosts).expanduser() if raw_known_hosts else ssh_dir / "known_hosts"
    if not (raw_alias and raw_known_hosts):
        for default_alias, path in (
            (f"melody-{name}", ssh_dir / f"known_hosts_melody_{name}"),
            (name, ssh_dir / f"known_hosts_{name}"),
        ):
            if path.is_file():
                alias = raw_alias or default_alias
                known_hosts = known_hosts if raw_known_hosts else path
                break
    return address, port, alias, str(known_hosts)


def offload_job_ssh(offload_root: Path, hosts_config: str, name: str) -> tuple[list[str], str]:
    """Get the configured SSH route and installed runner for this exact job host."""
    path = Path(hosts_config)
    if (not path.is_absolute() or path.resolve().parent != offload_root.resolve()
            or path.is_symlink() or not path.name.startswith("hosts") or path.suffix != ".json"):
        raise ValueError("Unconfigured Cargo hosts file")
    records = json.loads(path.read_text(encoding="utf-8"))
    record = records.get(name) if isinstance(records, dict) else None
    runner = record.get("runner") if isinstance(record, dict) else None
    if not isinstance(runner, str) or not Path(runner).is_absolute():
        raise ValueError("Cargo host has no configured installed runner")
    address, port, alias, known_hosts = _offload_ssh_settings(name, record)
    return _ssh_command(address, port, alias, known_hosts), runner


def _ssh_command(address, port, alias, known_hosts):
    return [
        "ssh", "-n", "-p", str(port), "-o", "BatchMode=yes", "-o", "ConnectTimeout=2",
        "-o", f"HostKeyAlias={alias}", "-o", f"UserKnownHostsFile={known_hosts}",
        "-o", "StrictHostKeyChecking=yes", "--", address,
    ]


_REMOTE_PROBE_PY = (
    "import os,shutil,socket,time;"
    "s1=open('/proc/stat').readline().split()[1:];"
    "time.sleep(0.12);"
    "s2=open('/proc/stat').readline().split()[1:];"
    "v1=[int(x) for x in s1];v2=[int(x) for x in s2];"
    "dt=max(1,sum(v2)-sum(v1));"
    "di=max(0,(v2[3]+(v2[4] if len(v2)>4 else 0))-(v1[3]+(v1[4] if len(v1)>4 else 0)));"
    "cpu_pct=max(0.0,min(100.0,100.0*(1.0-di/dt)));"
    "la=float(open('/proc/loadavg').read().split()[0]);"
    "mi={k.rstrip(':'):int(v) for k,v,*_ in (ln.split() for ln in open('/proc/meminfo') if ':' in ln)};"
    "mt=mi.get('MemTotal',0)*1024;ma=mi.get('MemAvailable',0)*1024;"
    "dp=os.path.expanduser('~');"
    "du=shutil.disk_usage(dp if os.path.isdir(dp) else '/');"
    "import json;"
    "print(json.dumps({'hostname':socket.gethostname(),'cpus':os.cpu_count() or 1,"
    "'cpu_pct':round(cpu_pct,1),'load_1m':round(la,2),"
    "'mem_total_bytes':mt,'mem_avail_bytes':ma,"
    "'disk_total_bytes':du.total,'disk_free_bytes':du.free}))"
)


def discover_build_hosts(
    config: FactoryConfig,
    offload_root: Path | None = None,
) -> list[BuildHostSpec]:
    """Discover local + SSH build hosts from `<offload_root>/hosts*.json` without hardcoded private IPs."""
    if offload_root is None:
        offload_root = getattr(config, "cargo_offload_dir", None)
        if offload_root is None:
            cand = Path.home() / ".cache" / "melody-cargo-offload"
            if cand.is_dir():
                offload_root = cand

    local_disk = str(config.repo_root if config.repo_root.exists() else Path("/"))
    hosts: list[BuildHostSpec] = [
        BuildHostSpec(
            host_id="local",
            label="Local / Factory Host",
            mode="local",
            disk_path=local_disk,
            config_sources=("local", "codex"),
        )
    ]

    if offload_root is None or not offload_root.is_dir():
        return hosts

    seen_ssh: dict[tuple[str, int, str], dict[str, Any]] = {}
    try:
        cfg_files = sorted(
            p for p in offload_root.iterdir()
            if p.is_file() and p.name.startswith("hosts") and p.name.endswith(".json")
        )
    except OSError:
        cfg_files = []

    for cfg_file in cfg_files:
        try:
            raw = json.loads(cfg_file.read_text(encoding="utf-8", errors="replace"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(raw, dict):
            continue
        for entry_name, rec in raw.items():
            if not isinstance(rec, dict) or entry_name == "codex":
                continue
            addr, port, alias, kh = _offload_ssh_settings(entry_name, rec)
            disk_root = str(rec.get("root") or "/")
            key = (addr, port, alias)
            slot = seen_ssh.get(key)
            tag = f"{entry_name}@{cfg_file.name}"
            is_preferred_file = cfg_file.name == "hosts.json" or (
                "no-mbx" not in cfg_file.name and "only" not in cfg_file.name
            )
            if slot is None:
                seen_ssh[key] = {
                    "addr": addr,
                    "port": port,
                    "alias": alias,
                    "kh": kh,
                    "disk_root": disk_root,
                    "hosts_file": str(cfg_file),
                    "has_preferred_file": is_preferred_file,
                    "sources": [tag],
                }
            else:
                slot["sources"].append(tag)
                if cfg_file.name == "hosts.json" or (is_preferred_file and not slot["has_preferred_file"]):
                    slot["hosts_file"] = str(cfg_file)
                    slot["has_preferred_file"] = True

    for idx, ((addr, port, alias), info) in enumerate(sorted(seen_ssh.items(), key=lambda x: x[0][1]), start=1):
        hid = f"ssh-{port}"
        hosts.append(
            BuildHostSpec(
                host_id=hid,
                label=f"SSH Offload (:{port})",
                mode="ssh",
                ssh_address=addr,
                ssh_port=port,
                host_key_alias=alias,
                known_hosts=info["kh"],
                disk_path=info["disk_root"],
                hosts_file=str(info["hosts_file"]),
                config_sources=tuple(info["sources"]),
            )
        )
    return hosts


def _read_local_cpu_stat() -> tuple[int, int]:
    try:
        line = Path("/proc/stat").read_text(encoding="utf-8").splitlines()[0]
        vals = [int(x) for x in line.split()[1:]]
        total = sum(vals)
        idle = vals[3] + (vals[4] if len(vals) > 4 else 0)
        return total, idle
    except (OSError, IndexError, ValueError):
        return (0, 0)


def probe_single_host(spec: BuildHostSpec, *, now: float | None = None) -> dict[str, Any]:
    """Probe CPU %, load, RAM, and Disk on one local or SSH build host."""
    ts = time.time() if now is None else now
    if spec.mode == "local":
        t1, i1 = _read_local_cpu_stat()
        if t1 > 0:
            time.sleep(0.10)
            t2, i2 = _read_local_cpu_stat()
            dt = max(1, t2 - t1)
            di = max(0, i2 - i1)
            cpu_pct = round(max(0.0, min(100.0, 100.0 * (1.0 - di / dt))), 1)
        else:
            cpu_pct = 0.0
        try:
            load_1m = round(float(Path("/proc/loadavg").read_text(encoding="utf-8").split()[0]), 2)
        except (OSError, ValueError, IndexError):
            load_1m = 0.0
        mem_total = 0
        mem_avail = 0
        try:
            for ln in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
                if ln.startswith("MemTotal:"):
                    mem_total = int(ln.split()[1]) * 1024
                elif ln.startswith("MemAvailable:"):
                    mem_avail = int(ln.split()[1]) * 1024
        except (OSError, ValueError, IndexError):
            pass
        dpath = spec.disk_path if os.path.exists(spec.disk_path) else "/"
        du = shutil.disk_usage(dpath)
        return _format_sample(
            spec=spec,
            sampled_at=ts,
            reachable=True,
            hostname=socket.gethostname(),
            cpus=os.cpu_count() or 1,
            cpu_pct=cpu_pct,
            load_1m=load_1m,
            mem_total_bytes=mem_total,
            mem_avail_bytes=mem_avail,
            disk_total_bytes=du.total,
            disk_free_bytes=du.free,
        )

    cmd = _ssh_command(spec.ssh_address, spec.ssh_port, spec.host_key_alias, spec.known_hosts)
    cmd.append(f"python3 -c {json.dumps(_REMOTE_PROBE_PY)}")
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=3.5, check=False)
        if proc.returncode == 0 and proc.stdout.strip():
            data = json.loads(proc.stdout.strip().splitlines()[-1])
            return _format_sample(
                spec=spec,
                sampled_at=ts,
                reachable=True,
                hostname=str(data.get("hostname") or spec.host_id),
                cpus=max(1, int(data.get("cpus") or 1)),
                cpu_pct=float(data.get("cpu_pct") or 0.0),
                load_1m=float(data.get("load_1m") or 0.0),
                mem_total_bytes=int(data.get("mem_total_bytes") or 0),
                mem_avail_bytes=int(data.get("mem_avail_bytes") or 0),
                disk_total_bytes=int(data.get("disk_total_bytes") or 0),
                disk_free_bytes=int(data.get("disk_free_bytes") or 0),
            )
    except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError, ValueError):
        pass

    return _format_sample(
        spec=spec,
        sampled_at=ts,
        reachable=False,
        hostname=spec.host_key_alias or spec.host_id,
        cpus=1,
        cpu_pct=0.0,
        load_1m=0.0,
        mem_total_bytes=0,
        mem_avail_bytes=0,
        disk_total_bytes=0,
        disk_free_bytes=0,
    )


def _format_sample(
    *,
    spec: BuildHostSpec,
    sampled_at: float,
    reachable: bool,
    hostname: str,
    cpus: int,
    cpu_pct: float,
    load_1m: float,
    mem_total_bytes: int,
    mem_avail_bytes: int,
    disk_total_bytes: int,
    disk_free_bytes: int,
) -> dict[str, Any]:
    gib = float(1024**3)
    mem_tot_gib = round(mem_total_bytes / gib, 1) if mem_total_bytes > 0 else 0.0
    mem_used_bytes = max(0, mem_total_bytes - mem_avail_bytes)
    mem_used_gib = round(mem_used_bytes / gib, 1) if mem_total_bytes > 0 else 0.0
    mem_pct = round((mem_used_bytes / mem_total_bytes) * 100.0, 1) if mem_total_bytes > 0 else 0.0

    disk_tot_gib = round(disk_total_bytes / gib, 1) if disk_total_bytes > 0 else 0.0
    disk_free_gib = round(disk_free_bytes / gib, 1) if disk_total_bytes > 0 else 0.0
    disk_used_bytes = max(0, disk_total_bytes - disk_free_bytes)
    disk_pct = round((disk_used_bytes / disk_total_bytes) * 100.0, 1) if disk_total_bytes > 0 else 0.0

    return {
        "host_id": spec.host_id,
        "label": spec.label,
        "hostname": hostname,
        "sampled_at": sampled_at,
        "reachable": reachable,
        "cpus": max(1, int(cpus)),
        "cpu_pct": round(max(0.0, min(100.0, float(cpu_pct))), 1),
        "load_1m": round(max(0.0, float(load_1m)), 2),
        "mem_total_gib": mem_tot_gib,
        "mem_used_gib": mem_used_gib,
        "mem_pct": mem_pct,
        "disk_total_gib": disk_tot_gib,
        "disk_free_gib": disk_free_gib,
        "disk_pct": disk_pct,
        "config_sources": list(spec.config_sources),
    }


def probe_all_build_hosts(
    specs: list[BuildHostSpec],
    *,
    now: float | None = None,
) -> list[dict[str, Any]]:
    if not specs:
        return []
    ts = time.time() if now is None else now
    with ThreadPoolExecutor(max_workers=min(6, len(specs))) as pool:
        futures = [pool.submit(probe_single_host, s, now=ts) for s in specs]
        return [f.result() for f in futures]


def ensure_fresh_host_samples(
    config: FactoryConfig,
    store: FactoryStore,
    *,
    min_interval_sec: float = 60.0,
    offload_root: Path | None = None,
    probe_fn: Any = None,
    now: float | None = None,
) -> list[dict[str, Any]]:
    """Sample all discovered build hosts if last sample is older than `min_interval_sec`."""
    ts = time.time() if now is None else now
    raw_last = store.get_flag("last_host_sample_at", "")
    if raw_last:
        try:
            if (ts - float(raw_last)) < min_interval_sec:
                existing = store.latest_host_samples()
                if existing:
                    return list(existing.values())
        except ValueError:
            pass

    specs = discover_build_hosts(config, offload_root=offload_root)
    effective_probe = probe_fn or probe_all_build_hosts
    samples = effective_probe(specs, now=ts)
    if samples:
        store.record_host_samples(samples, now=ts)
        store.set_flag("last_host_sample_at", str(ts), now=ts)
    return samples


def _is_single_host_overloaded(s: dict[str, Any]) -> bool:
    if not isinstance(s, dict) or not s.get("reachable"):
        return False
    if float(s.get("mem_pct") or 0.0) >= 90.0:
        return True
    disk_tot = float(s.get("disk_total_gib") or 0.0)
    disk_free = float(s.get("disk_free_gib") or 0.0)
    disk_pct = float(s.get("disk_pct") or 0.0)
    if disk_tot > 0.0 and (disk_free < 20.0 or (disk_pct >= 95.0 and disk_free < 50.0)):
        return True
    cpus = max(1, int(s.get("cpus") or 1))
    load_1m = float(s.get("load_1m") or 0.0)
    if load_1m > max(8.0, float(cpus) * 2.0):
        return True
    return False


def is_any_build_host_overloaded(
    samples: dict[str, dict[str, Any]] | list[dict[str, Any]],
) -> bool:
    """Return True if local host is overloaded OR all reachable SSH offload hosts are overloaded.

    When passed a single host sample `[s]`, checks that host directly so per-host routing
    can isolate an overloaded SSH host without freezing dispatch while other SSH hosts are healthy.
    """
    items = list(samples.values()) if isinstance(samples, dict) else list(samples)
    reachable = [s for s in items if isinstance(s, dict) and s.get("reachable")]
    if not reachable:
        return False
    local_hosts = [s for s in reachable if str(s.get("host_id") or "") == "local"]
    ssh_hosts = [s for s in reachable if str(s.get("host_id") or "") != "local"]
    if any(_is_single_host_overloaded(s) for s in local_hosts):
        return True
    if ssh_hosts and all(_is_single_host_overloaded(s) for s in ssh_hosts):
        return True
    return False


def select_offload_hosts_file(
    config: FactoryConfig,
    store: FactoryStore,
    worktree_slug: str,
    *,
    offload_root: Path | None = None,
) -> str | None:
    """Choose `MELODY_CARGO_HOSTS` across all reachable SSH offload hosts (sticky + load-aware)."""
    import zlib

    ssh_specs = [
        s for s in discover_build_hosts(config, offload_root=offload_root)
        if s.mode == "ssh" and s.hosts_file
    ]
    if not ssh_specs:
        return None
    if len(ssh_specs) == 1:
        return ssh_specs[0].hosts_file

    eff_offload = offload_root or getattr(config, "cargo_offload_dir", None) or (Path.home() / ".cache" / "melody-cargo-offload")
    active_by_file: dict[str, int] = {}
    seen_slugs: set[str] = set()
    req_root = eff_offload / "requests"
    if req_root.is_dir():
        now_ts = time.time()
        for req_json in req_root.glob("*/*/request.json"):
            try:
                if (now_ts - req_json.stat().st_mtime) > 3600.0:
                    continue
                rec = json.loads(req_json.read_text(encoding="utf-8", errors="replace"))
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(rec, dict) or rec.get("phase") == "terminal" or rec.get("cancel_requested"):
                continue
            hcfg = str(rec.get("hosts_config") or (eff_offload / "hosts.json"))
            active_by_file[hcfg] = active_by_file.get(hcfg, 0) + 1
            seen_slugs.add(req_json.parent.parent.name)

    # Also count currently active runs (even before their first Cargo job starts) so fan-out balances immediately.
    legacy_codex_dir = config.state_db_path.parent.parent / "codex"
    for r in store.list_active_runs():
        r_slug = str(r.get("worktree_slug") or "").strip()
        if not r_slug or r_slug == worktree_slug or r_slug in seen_slugs:
            continue
        marker = legacy_codex_dir / f"build-host.{r_slug}"
        if marker.is_file():
            for sp in ssh_specs:
                if Path(sp.hosts_file).name.startswith("hosts-pc2"):
                    active_by_file[sp.hosts_file] = active_by_file.get(sp.hosts_file, 0) + 1
                    break
        else:
            default_spec = ssh_specs[zlib.crc32(r_slug.encode("utf-8")) % len(ssh_specs)]
            active_by_file[default_spec.hosts_file] = active_by_file.get(default_spec.hosts_file, 0) + 1

    samples = store.latest_host_samples()
    scored: list[tuple[float, BuildHostSpec]] = []
    for spec in ssh_specs:
        samp = samples.get(spec.host_id)
        in_flight_penalty = 0.20 * float(active_by_file.get(spec.hosts_file, 0))
        if samp is not None:
            if not samp.get("reachable"):
                continue
            if is_any_build_host_overloaded([samp]):
                continue
            cpus = max(1.0, float(samp.get("cpus") or 1.0))
            load_norm = float(samp.get("load_1m") or 0.0) / cpus
            mem_norm = float(samp.get("mem_pct") or 0.0) / 200.0
            score = load_norm + mem_norm + in_flight_penalty
        else:
            score = in_flight_penalty
        scored.append((score, spec))

    if not scored:
        return None
    if len(scored) == 1:
        return scored[0][1].hosts_file

    # Sticky per worktree_slug when evenly loaded, spilling immediately (>= 0.04 delta) to an idle host
    home_idx = zlib.crc32(worktree_slug.encode("utf-8")) % len(scored)
    home_score, home_spec = scored[home_idx]
    best_score, best_spec = min(scored, key=lambda pair: (pair[0], pair[1].ssh_port))
    if (home_score - best_score) >= 0.04:
        return best_spec.hosts_file
    return home_spec.hosts_file
