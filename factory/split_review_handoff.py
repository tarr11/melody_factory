"""Supervise a detached split reviewer that predates revision checks."""

from dataclasses import asdict, dataclass
import json
import os
from pathlib import Path
import re
import signal
import sys

from .state import read_proc_start_ticks

_PROC = Path("/proc")
_STOP = "split-review-cargo-drain"
_INCIDENT = "split-review-promotion-incident:"
_SUMMARY = "Split review awaiting handoff after Factory promotion"
_SHA = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
STAGE = "split_completion_review"


@dataclass(frozen=True)
class ReviewTarget:
    parent: str
    spec: str
    head: str
    prior: int

    def run_dir(self, runs):
        suffix = f"-after-{self.prior}" if self.prior else ""
        return runs / f"split-review-{self.spec}-{self.head}{suffix}"


@dataclass(frozen=True)
class ClaimHolder:
    pid: int
    ticks: int
    parent: str
    head: str
    revision: str | None


def claim_path(store):
    return store.db_path.with_name(store.db_path.name + ".split-review.lock")


def _stat(pid):
    return (_PROC / str(pid) / "stat").read_text().rsplit(")", 1)[1].split()


def _holder(pid, store, factory_root):
    proc = _PROC / str(pid)
    try:
        stat = _stat(pid)
        if pid <= 1 or stat[2:4] != [str(pid), str(pid)]:
            return None
        args = os.fsdecode((proc / "cmdline").read_bytes()).rstrip("\0").split("\0")[1:]
        if args[:5] != ["-B", "-m", "factory.cli", "--state-db", str(store.db_path)]:
            return None
        args = args[7:] if args[5:6] == ["--config"] else args[5:]
        if (len(args) not in (7, 9, 11) or args[0:2] != ["review-split", "--parent"]
                or args[3] != "--landed-sha" or args[-2] != "--claim-fd" or not args[-1].isdecimal()
                or not _SHA.fullmatch(args[4])):
            return None
        revision = None
        if len(args) >= 9:
            if args[5] != "--factory-revision" or not _SHA.fullmatch(args[6]):
                return None
            revision = args[6]
        if len(args) == 11 and (args[7] != "--spec-sha" or not _SHA.fullmatch(args[8])):
            return None
        fd = args[-1]
        lock = claim_path(store)
        env = (proc / "environ").read_bytes().split(b"\0")
        pythonpath = next((os.fsdecode(var).partition("=")[2] for var in env if var.startswith(b"PYTHONPATH=")), "")
        if (proc.stat().st_uid != os.geteuid() or not (proc / "exe").samefile(sys.executable)
                or pythonpath.split(os.pathsep)[0] != str(factory_root)
                or not (proc / "fd" / fd).samefile(lock)
                or not re.search(r"^lock:\s+\d+: FLOCK\s+ADVISORY\s+WRITE\s",
                                 (proc / "fdinfo" / fd).read_text(), re.MULTILINE)):
            return None
        return ClaimHolder(pid, int(stat[19]), args[2], args[4], revision)
    except (OSError, IndexError, ValueError):
        return None


def find_holder(store, factory_root):
    holders = [holder for entry in _PROC.iterdir() if entry.name.isdecimal()
               if (holder := _holder(int(entry.name), store, factory_root))]
    return holders[0] if len(holders) == 1 else None


def _incidents(store):
    for row in store._conn.execute(
        "SELECT key, value FROM factory_flags WHERE key GLOB ? ORDER BY updated_at", (_INCIDENT + "*",)
    ).fetchall():
        yield int(row["key"].removeprefix(_INCIDENT)), ReviewTarget(**json.loads(row["value"]))


def track_incident(store, target, *, event_id=None):
    with store.review_application():
        if event_id is None:
            if any(existing == target for _, existing in _incidents(store)):
                return
            event_id = store.add_inbox_event(
                category="factory_plumbing", item=target.parent, summary=_SUMMARY,
                detail=f"Sealed spec {target.spec}, landed SHA {target.head}, prior review {target.prior}.",
                push_notify=False,
            )
        store.set_flag(f"{_INCIDENT}{event_id}", json.dumps(asdict(target)))


def reconcile_incidents(store, *, resumed=None):
    """Resolve only with a matching replacement claim or a later bound verdict."""
    pending = []
    for event_id, target in _incidents(store):
        split = store._conn.execute(
            "SELECT completion_review_json FROM retrospective_splits WHERE parent=?", (target.parent,)
        ).fetchone()
        verdict = json.loads(split["completion_review_json"]) if split and split["completion_review_json"] else {}
        completed = (verdict.get("spec_sha256"), verdict.get("landed_sha")) == (target.spec, target.head)
        rejected = store._conn.execute(
            "SELECT 1 FROM reviews WHERE item=? AND spec_sha256=? AND review_head_sha=? "
            "AND stage=? AND verdict='reject' AND id>?",
            (target.parent, target.spec, target.head, STAGE, target.prior),
        ).fetchone()
        if target == resumed or completed or rejected:
            resolution = "Replacement claimed sealed split review" if target == resumed else "Split review verdict recorded"
            with store.review_application():
                store.resolve_inbox_event(event_id, resolution)
                store._conn.execute("DELETE FROM factory_flags WHERE key=?", (f"{_INCIDENT}{event_id}",))
        else:
            pending.append(target)
    return pending


def _children(pid):
    # A legacy reviewer waits synchronously on its single Cargo subprocess.
    return [int(child) for child in (_PROC / str(pid) / "task" / str(pid) / "children").read_text().split()]


def _cargo_child(holder, run_dir):
    try:
        child, = _children(holder.pid)
        proc = _PROC / str(child)
        checkout = (run_dir / ".claude" / "worktrees" / run_dir.name).resolve()
        out = (proc / "fd" / "1").readlink()
        if (out.parent != (run_dir / "cargo-logs").resolve() or not re.fullmatch(r"step-\d+\.log", out.name)
                or not (proc / "fd" / "2").samefile(out)
                or (proc / "cwd").readlink() != checkout):
            return None
        fields = _stat(child)
        if fields[1] == str(holder.pid):
            return child, int(fields[19])
    except (OSError, IndexError, ValueError):
        pass
    return None


def drain_legacy_cargo(store, factory_root, *, holder=None, target=None, runs=None):
    """Stop only the verified reviewer. Its Cargo client runs through cleanup."""
    recorded = store.get_flag(_STOP)
    boot = (_PROC / "sys/kernel/random/boot_id").read_text().strip()
    if recorded:
        drain = json.loads(recorded)
        holder = ClaimHolder(**drain["holder"])
        child, ticks = drain["child"]
        if drain["boot"] != boot:
            store.set_flag(_STOP, "")
            return
    else:
        if holder is None or holder.revision is not None:
            return
        run_dir = target.run_dir(runs)
        if not (cargo := _cargo_child(holder, run_dir)):
            return
        child, ticks = cargo

    # Pin the process before rechecking the command, session and locked descriptor.
    try:
        pidfd = os.pidfd_open(holder.pid)
    except ProcessLookupError:
        if recorded:
            store.set_flag(_STOP, "")
        return
    try:
        if _holder(holder.pid, store, factory_root) != holder:
            if recorded:
                store.set_flag(_STOP, "")
            return
        if not recorded:
            if _stat(holder.pid)[0] in ("T", "t"):
                return
            track_incident(store, target)
            store.set_flag(_STOP, json.dumps({"boot": boot, "holder": asdict(holder), "child": [child, ticks]}))
            if _cargo_child(holder, run_dir) == (child, ticks):
                signal.pidfd_send_signal(pidfd, signal.SIGSTOP)
            else:
                store.set_flag(_STOP, "")
            return

        state = _stat(holder.pid)[0]
        if _children(holder.pid) == [child] and read_proc_start_ticks(child) == ticks:
            if state == "T" and _stat(child)[0] == "Z":
                # subprocess.run would reap this child and could submit another job.
                signal.pidfd_send_signal(pidfd, signal.SIGKILL)
            elif state not in ("T", "t"):
                # Also covers a supervisor exit between recording the drain and signaling.
                signal.pidfd_send_signal(pidfd, signal.SIGSTOP)
            if state != "t":
                return
        # The process crossed the observed job boundary before the stop took effect.
        signal.pidfd_send_signal(pidfd, signal.SIGCONT)
        store.set_flag(_STOP, "")
    except (FileNotFoundError, ProcessLookupError):
        # Reconcile the recorded identity again after a concurrent exit.
        return
    finally:
        os.close(pidfd)


def drain_in_progress(store):
    return bool(store.get_flag(_STOP))
