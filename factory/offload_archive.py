"""Archive expired local Cargo offload logs under the runner's existing locks."""

from __future__ import annotations

from contextlib import ExitStack
import fcntl
import hashlib
import json
import logging
import os
from pathlib import Path
import shutil
import stat
import tempfile
import time

# Match the runner's `find status -mmin +1440` expiration (whole minutes).
RECEIPT_RETENTION_SEC = 1441 * 60
LOG_NAMES = ("log", "evidence.log")


def _directory_device(path: Path) -> int:
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError(f"Expected a directory at {path}")
    return info.st_dev


def _hold_lock(stack: ExitStack, path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    stack.callback(os.close, fd)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        raise ValueError(f"Expected a runner lock at {path}")
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _eligible_logs(job: Path, cutoff: float, device: int) -> dict[Path, os.stat_result]:
    try:
        # Interrupted jobs and pinned attempts are excluded from the runner's purge.
        if any(os.path.lexists(job / name) for name in ("interruption.json", "retain-attempt")):
            return {}
        for name in ("status", "result.json", "cleanup-finished"):
            info = (job / name).lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_mtime > cutoff:
                return {}
        result = json.loads((job / "result.json").read_text())
        code = int((job / "status").read_text())
        if (not isinstance(result, dict) or result.get("outcome") != "completed"
                or result.get("incomplete") is not False or result.get("code") != code):
            return {}

        logs = {}
        for name in LOG_NAMES:
            path = job / name
            try:
                info = path.lstat()
            except FileNotFoundError:  # A previous run may have reclaimed this file.
                continue
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                    or info.st_dev != device or info.st_mtime > cutoff):
                return {}
            logs[path] = info
        return logs
    except (FileNotFoundError, ValueError):
        return {}


def _sync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _digest(stream) -> bytes:
    return hashlib.file_digest(stream, "sha256").digest()


def _signature(info: os.stat_result) -> tuple[int, ...]:
    return (info.st_dev, info.st_ino, info.st_nlink, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _archive_log(source: Path, info: os.stat_result, target: Path, archive_device: int) -> None:
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(source, flags), "rb") as original:
        if _signature(os.fstat(original.fileno())) != _signature(info):
            raise ValueError(f"Source changed at {source}")
        if not os.path.lexists(target):
            with tempfile.NamedTemporaryFile(dir=target.parent) as staging:
                if os.fstat(staging.fileno()).st_dev != archive_device:
                    raise ValueError(f"Archive filesystem changed at {target}")
                shutil.copyfileobj(original, staging, length=1024**2)
                staging.flush()
                os.fsync(staging.fileno())
                original.seek(0)
                staging.seek(0)
                if _digest(staging) != _digest(original):
                    raise ValueError(f"Copied bytes differ at {target}")
                # Publish atomically without replacing an existing archive.
                os.link(staging.name, target)
        else:
            with os.fdopen(os.open(target, flags), "rb") as archived:
                archived_info = os.fstat(archived.fileno())
                if (not stat.S_ISREG(archived_info.st_mode) or archived_info.st_dev != archive_device
                        or _digest(archived) != _digest(original)):
                    raise ValueError(f"Existing archive differs at {target}")
                os.fsync(archived.fileno())


def _archive_job(job: Path, logs: dict[Path, os.stat_result], destination: Path, archive_device: int) -> None:
    for path in (destination.parent, destination):
        path.mkdir(mode=0o700, exist_ok=True)
        if _directory_device(path) != archive_device:
            raise ValueError(f"Archive path crosses a filesystem boundary at {path}")
    for source, info in logs.items():
        _archive_log(source, info, destination / source.name, archive_device)
    for path in (destination, destination.parent, destination.parent.parent):
        _sync_directory(path)

    # Keep both local files if either copy failed or the source changed during copy.
    for source, info in logs.items():
        if _signature(source.lstat()) != _signature(info):
            raise ValueError(f"Source changed at {source}")
    if any(os.path.lexists(job / name) for name in ("interruption.json", "retain-attempt")):
        return
    for source in logs:
        source.unlink()


def recover_space(jobs: Path, checkout: Path, archive: Path, floor_bytes: int) -> None:
    device = _directory_device(checkout)
    if _directory_device(jobs) != device:
        raise ValueError("The job cache must share the checkout filesystem")
    archive_device = _directory_device(archive)
    if archive_device == device:
        raise ValueError("The archive must be on a different filesystem from the checkout")

    locks = jobs.parent / "locks"
    _directory_device(locks)
    cutoff = time.time() - RECEIPT_RETENTION_SEC
    for job in sorted(jobs.glob("*/*")):
        try:
            if _directory_device(job.parent) != device or _directory_device(job) != device:
                continue
            with ExitStack() as stack:
                # Exclude receipt purge, launchers, reapers and terminal writers
                # until both verified logs have been reclaimed.
                _hold_lock(stack, locks / f"jobs-{job.parent.name}.lock")
                for name in ("job.lock", "cleanup.lock", "lifecycle.lock"):
                    _hold_lock(stack, job / name)
                logs = _eligible_logs(job, cutoff, device)
                if not logs:
                    continue
                _archive_job(job, logs, archive / job.relative_to(jobs), archive_device)
        except (FileNotFoundError, BlockingIOError):
            continue
        except (OSError, ValueError) as exc:
            logging.getLogger(__name__).warning("Cannot archive Cargo job %s: %s", job, exc)
            continue
        if shutil.disk_usage(checkout).free > floor_bytes:
            break


def prune_stale_requests(
    requests_dir: Path,
    checkout: Path,
    floor_bytes: int,
    *,
    min_age_sec: float = 86_400.0,
) -> int:
    """Prune stale (>min_age_sec) completed cargo-offload request dirs on the checkout filesystem."""
    if not requests_dir.exists() or requests_dir.is_symlink():
        return 0
    device = _directory_device(checkout)
    if _directory_device(requests_dir) != device:
        return 0
    cutoff = time.time() - min_age_sec
    candidates: list[tuple[float, Path, bool]] = []
    for entry in requests_dir.iterdir():
        try:
            info = entry.lstat()
        except OSError:
            continue
        if stat.S_ISLNK(info.st_mode) or info.st_dev != device or info.st_mtime > cutoff:
            continue
        candidates.append((info.st_mtime, entry, stat.S_ISDIR(info.st_mode)))
    candidates.sort(key=lambda item: item[0])
    removed = 0
    for _, entry, is_dir in candidates:
        if shutil.disk_usage(checkout).free > floor_bytes:
            break
        try:
            if is_dir:
                shutil.rmtree(entry)
            else:
                entry.unlink()
            removed += 1
        except OSError as exc:
            logging.getLogger(__name__).warning("Cannot prune stale Cargo request %s: %s", entry, exc)
    return removed
