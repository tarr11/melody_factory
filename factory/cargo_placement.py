"""Correlate live coordinator compilation with Factory's dispatch placement."""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
from typing import Any

_PROC_ROOT = Path("/proc")
_RECEIPT_NAME = "cargo-placement.json"


def record_cargo_placement(run_dir: Path, hosts_config: str) -> None:
    """Record SSH-only placement before making the run visible to Steward."""
    try:
        hosts = json.loads(Path(hosts_config).read_text(encoding="utf-8"))
        if not isinstance(hosts, dict) or not hosts or {"codex", "local"}.intersection(hosts):
            return
        (run_dir / _RECEIPT_NAME).write_text(
            json.dumps({"hosts_config": hosts_config, "placement": "ssh-only"}), encoding="utf-8",
        )
    except (OSError, ValueError):
        # A missing receipt prevents a diagnosis. Dispatch can still proceed.
        return


@dataclass(frozen=True)
class _Process:
    name: str
    parent_pid: int
    started: int


def _read_process(pid: int) -> _Process | None:
    try:
        stat = (_PROC_ROOT / str(pid) / "stat").read_text(encoding="utf-8", errors="replace")
        name, sep, tail = stat.partition("(")[2].rpartition(")")
        fields = tail.split()
        if sep and fields[0] not in {"Z", "X", "x"}:
            return _Process(name, int(fields[1]), int(fields[19]))
    except (OSError, IndexError, ValueError):
        return None
    return None


def _is_compiling(pid: int) -> bool:
    directory = _PROC_ROOT / str(pid)
    try:
        if (directory / "exe").readlink().name != "rustc":
            return False
        args = (directory / "cmdline").read_bytes().split(b"\0")[1:]
    except OSError:
        return False
    query_flags = {b"--print", b"--version", b"-V", b"-vV", b"--help", b"-h", b"--explain"}
    if any(arg.partition(b"=")[0] in query_flags for arg in args):
        return False
    return any(arg == b"-" or arg.endswith(b".rs") or arg.partition(b"=")[0] == b"--emit" for arg in args)


@dataclass(frozen=True)
class CargoBypass:
    run_id: str
    item: str
    compiler_pid: int
    placement_receipt: Path
    hosts_config: str


def find_local_cargo_bypass(runs_dir: Path, active_runs: list[dict[str, Any]]) -> CargoBypass | None:
    leaders = {}
    for run in active_runs:
        if not run["proc_start_ticks"]:
            continue
        leader = _read_process(run["pid"])
        if leader is None or leader.started != run["proc_start_ticks"]:
            continue
        receipt = runs_dir / run["run_id"] / _RECEIPT_NAME
        try:
            placement = json.loads(receipt.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(placement, dict) and placement.get("placement") == "ssh-only":
            hosts_config = placement.get("hosts_config")
            if isinstance(hosts_config, str) and hosts_config:
                leaders[run["pid"], leader.started] = (run, receipt, hosts_config)
    if not leaders:
        return None
    try:
        entries = list(_PROC_ROOT.iterdir())
    except OSError:
        return None
    for entry in entries:
        if not entry.name.isdecimal():
            continue
        pid = int(entry.name)
        compiler = _read_process(pid)
        # Cargo can wait on a lock or on tests. Require its rustc child, or direct rustc.
        if compiler is None or compiler.name != "rustc" or not _is_compiling(pid):
            continue
        ancestor_pid, ancestor = pid, compiler
        while True:
            owner = leaders.get((ancestor_pid, ancestor.started))
            if owner is not None or ancestor.parent_pid <= 1:
                break
            ancestor_pid = ancestor.parent_pid
            parent = _read_process(ancestor_pid)
            if parent is None or parent.started > ancestor.started:
                break
            ancestor = parent
        if owner is not None and _read_process(ancestor_pid) == ancestor and _read_process(pid) == compiler:
            run, receipt, hosts_config = owner
            return CargoBypass(run["run_id"], run["item"], pid, receipt, hosts_config)
    return None
