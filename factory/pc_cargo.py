"""Bounded Cargo offload wrapper enforcing a 15-minute post-compile test execution cap.

Wraps `./dev/scripts/cargo-on-pc.sh` (or an explicit `--runner` for tests):
- Compilation time is uncapped.
- As soon as Cargo prints its first `Running ` or `Doc-tests ` line, a countdown
  (default 900s = 15 minutes) starts for test execution.
- If test execution exceeds the limit, cancels the remote offload job (if a job ID
  was observed), terminates the child process group, and exits 124 with a clear
  message requiring focused test filters instead of unfiltered whole-crate runs.
"""

from __future__ import annotations

import os
import re
import select
import signal
import subprocess
import sys
import time

DEFAULT_TEST_LIMIT_SEC = 900.0
_TEST_START_RE = re.compile(r"^\s*(?:Running\s+|Doc-tests\s+)")
_JOB_ID_RE = re.compile(
    r"\b([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|job-[A-Za-z0-9._-]+)\b"
)


def run_bounded_cargo(
    cargo_args: list[str],
    *,
    runner: list[str] | None = None,
    test_limit_sec: float = DEFAULT_TEST_LIMIT_SEC,
    offload_script: str = "./dev/scripts/cargo-on-pc.sh",
) -> int:
    cmd_prefix = list(runner) if runner is not None else [offload_script]
    full_cmd = [*cmd_prefix, *cargo_args]
    proc = subprocess.Popen(
        full_cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    assert proc.stdout is not None
    fd = proc.stdout.fileno()
    os.set_blocking(fd, False)

    test_started_at: float | None = None
    observed_job_id: str | None = None
    buf = b""
    timed_out = False

    try:
        while True:
            now = time.monotonic()
            if test_started_at is not None and (now - test_started_at) >= test_limit_sec:
                timed_out = True
                break

            wait_sec = 0.25
            if test_started_at is not None:
                rem = max(0.05, test_limit_sec - (now - test_started_at))
                wait_sec = min(wait_sec, rem)

            ready, _, _ = select.select([fd], [], [], wait_sec)
            if ready:
                try:
                    chunk = os.read(fd, 8192)
                except BlockingIOError:
                    chunk = b""
                if not chunk:
                    if proc.poll() is not None:
                        break
                    continue
                sys.stdout.buffer.write(chunk)
                sys.stdout.buffer.flush()
                buf += chunk
                while b"\n" in buf:
                    raw_line, buf = buf.split(b"\n", 1)
                    line = raw_line.decode("utf-8", errors="replace")
                    if observed_job_id is None:
                        jm = _JOB_ID_RE.search(line)
                        if jm:
                            observed_job_id = jm.group(1)
                    if test_started_at is None and _TEST_START_RE.match(line):
                        test_started_at = time.monotonic()
            elif proc.poll() is not None:
                break
    finally:
        if timed_out:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                proc.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                proc.wait(timeout=3.0)
            if observed_job_id and runner is None:
                try:
                    subprocess.run(
                        [*cmd_prefix, "--cancel", observed_job_id],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=10.0,
                        check=False,
                    )
                except (OSError, subprocess.SubprocessError):
                    pass
            sys.stderr.write(
                f"\n[pc-cargo] Test execution exceeded {int(test_limit_sec)}s post-compile cap"
                f"{f' (cancelled job {observed_job_id})' if observed_job_id else ''}. "
                "Do not run unfiltered whole-crate suites; pass focused module/test filters "
                "(and `-- --test-threads=3` when batching multiple slow tests).\n"
            )
            sys.stderr.flush()
            return 124

    if buf:
        sys.stdout.buffer.write(buf)
        sys.stdout.buffer.flush()
    return proc.wait()


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    test_limit_sec = DEFAULT_TEST_LIMIT_SEC
    runner: list[str] | None = None
    offload_script = "./dev/scripts/cargo-on-pc.sh"
    while args:
        if args[0] == "--test-limit" and len(args) >= 2:
            test_limit_sec = float(args[1])
            args = args[2:]
        elif args[0] == "--offload-script" and len(args) >= 2:
            offload_script = args[1]
            args = args[2:]
        elif args[0] == "--runner" and len(args) >= 2:
            runner = [args[1]]
            args = args[2:]
        elif args[0] == "--":
            args = args[1:]
            break
        else:
            break
    if not args:
        sys.stderr.write("usage: python3 -B -m factory.pc_cargo [--test-limit SEC] <cargo args...>\n")
        return 2
    return run_bounded_cargo(args, runner=runner, test_limit_sec=test_limit_sec, offload_script=offload_script)


if __name__ == "__main__":
    raise SystemExit(main())
