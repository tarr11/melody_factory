"""Deterministic `setsid` child wrapper that records exact exit code and timing to disk.

Allows separate `tick` CLI invocations (which are not the parent process of a
backgrounded `setsid` worker) to read the exact exit code (`0`, `42`, `1`, or signal)
and wall-clock span once the session PGID terminates.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Software Factory session runner shim")
    parser.add_argument("--exit-file", required=True, type=Path)
    parser.add_argument("--stdin-file", type=Path, default=None)
    parser.add_argument("--development-plan-config")
    parser.add_argument("--run-id")
    parser.add_argument("--wall-seconds", type=int)
    parser.add_argument("--plan-state-db")
    parser.add_argument("cmd", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)

    cmd = list(args.cmd)
    if cmd and cmd[0] == "--":
        cmd = cmd[1:]
    if not cmd:
        print("runner_shim: missing command after --", file=sys.stderr)
        return 2

    started_at = time.time()
    stdin_fh = None
    rc = 1
    try:
        if args.development_plan_config:
            sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
            from factory.development_plans import preflight
            preflight(args.development_plan_config, args.run_id, args.plan_state_db)
        if args.stdin_file is not None:
            stdin_fh = args.stdin_file.open("rb")
        proc = subprocess.Popen(cmd, stdin=stdin_fh if stdin_fh is not None else subprocess.DEVNULL)
        while True:
            try:
                rc = int(proc.wait(timeout=15))
                if args.development_plan_config:
                    from factory.development_plans import monitor
                    monitor(args.development_plan_config, args.run_id, args.plan_state_db)
                break
            except subprocess.TimeoutExpired:
                if args.wall_seconds and time.time()-started_at >= args.wall_seconds:
                    proc.terminate()
                    try: proc.wait(timeout=5)
                    except subprocess.TimeoutExpired: proc.kill(); proc.wait()
                    rc = 124
                    break
                if args.development_plan_config:
                    from factory.development_plans import monitor
                    if not monitor(args.development_plan_config, args.run_id, args.plan_state_db):
                        proc.terminate()
                        try: proc.wait(timeout=5)
                        except subprocess.TimeoutExpired: proc.kill(); proc.wait()
                        print("Factory: implementation stopped for changed plan or admission", flush=True)
                        rc = 1
                        break
    except Exception as exc:
        print(f"runner_shim: development/worker execution failed: {exc}", file=sys.stderr, flush=True)
        rc = 1
    finally:
        if stdin_fh is not None:
            stdin_fh.close()

    ended_at = time.time()
    payload = {
        "exit_code": rc,
        "started_at": started_at,
        "ended_at": ended_at,
        "duration_sec": round(max(0.0, ended_at - started_at), 3),
    }
    args.exit_file.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = args.exit_file.with_name(f".{args.exit_file.name}.tmp")
    tmp_path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    tmp_path.replace(args.exit_file)
    # Clean up any stray background helpers left inside this setsid PGID so killpg(pgid, 0)
    # never blocks exit.json reaping for 60 minutes after the worker CLI already finished.
    my_pid = os.getpid()
    if my_pid > 1 and os.getpgrp() == my_pid:
        try:
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
            os.killpg(my_pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError, OSError):
            pass
        while True:
            try:
                wpid, _ = os.waitpid(-1, os.WNOHANG)
                if wpid == 0:
                    break
            except ChildProcessError:
                break
    return rc


if __name__ == "__main__":
    sys.exit(main())
