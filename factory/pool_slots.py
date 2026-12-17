"""Share pool capacity across dispatcher ticks, background reviews and repair CLIs."""
from __future__ import annotations

from collections import Counter
from collections.abc import Iterator
from contextlib import closing, contextmanager, ExitStack
import fcntl
from pathlib import Path
import sqlite3
import time

from .config import FactoryConfig

AUTH_EXCLUSION_SEC = 300.0
_AUTH_FLAG = "reviewer_auth_exclusion:"


class NoPoolSlot(RuntimeError):
    """Capacity changed between queue inspection and launch."""


def _directory(config: FactoryConfig, pool: str) -> Path:
    db = config.state_db_path
    return db.parent / (db.name + ".slots") / pool.encode().hex()


def _held(directory: Path) -> set[str]:
    # Files are reusable. Only a live exclusive lock counts, even after a crash.
    held = set()
    for path in directory.glob("*.slot"):
        with path.open("rb") as probe:
            try:
                fcntl.flock(probe, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                held.add(path.name)
    return held


def pool_counts(config: FactoryConfig) -> Counter[str]:
    counts = Counter({p: len(_held(_directory(config, p))) for p in config.pools})
    # A new worker holds its launch slot through commit of its runs row. Read
    # locks first, then rows, so that the handoff cannot hide a running worker.
    if config.state_db_path.is_file():
        uri = config.state_db_path.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as conn:
            for run, pool in conn.execute("SELECT run_id, pool FROM runs WHERE status='running'"):
                if pool and not (config.effective_runs_dir / run / "exit.json").is_file():
                    counts[pool] += 1
    return counts


def saturated_pools(config: FactoryConfig, counts: dict[str, int] | None = None) -> set[str]:
    if counts is None:
        counts = pool_counts(config)
    return {p for p, pool in config.pools.items() if counts.get(p, 0) >= pool.max_slots}


def exclude_for_auth(config: FactoryConfig | None, pool: str) -> None:
    """Rest a pool whose CLI login failed. Only time clears this: quota samples say nothing about credentials."""
    if config is None or not config.state_db_path.is_file():
        return
    now = time.time()
    uri = config.state_db_path.resolve().as_uri() + "?mode=rw"
    # Review part threads cannot use the owner's store connection, so publish on our own.
    with closing(sqlite3.connect(uri, uri=True, timeout=30.0)) as conn, conn:
        conn.execute(
            """INSERT INTO factory_flags (key, value, updated_at) VALUES (?, ?, ?)
               ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at""",
            (_AUTH_FLAG + pool, str(now + AUTH_EXCLUSION_SEC), now),
        )


def auth_excluded_pools(config: FactoryConfig | None) -> set[str]:
    if config is None or not config.state_db_path.is_file():
        return set()
    uri = config.state_db_path.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as conn:
        return {key.removeprefix(_AUTH_FLAG) for key, in conn.execute(
            "SELECT key FROM factory_flags WHERE key GLOB ? AND CAST(value AS REAL) > ?",
            (_AUTH_FLAG + "*", time.time()),
        )}


@contextmanager
def reserve_slot(config: FactoryConfig | None, pool: str) -> Iterator[bool]:
    """Claim one slot without waiting for a busy model. Release on exit or crash."""
    if config is None or not config.pools:
        yield True
        return
    if pool not in config.pools:
        yield False
        return
    directory = _directory(config, pool)
    directory.mkdir(parents=True, exist_ok=True)
    with ExitStack() as stack:
        # Serialize check-and-claim only. No admission lock spans a CLI call.
        with (directory / "admit.lock").open("a") as guard:
            fcntl.flock(guard, fcntl.LOCK_EX)
            limit = config.pools[pool].max_slots
            available = pool_counts(config)[pool] < limit
            if available:
                held = _held(directory)
                name = next(f"{i}.slot" for i in range(limit) if f"{i}.slot" not in held)
                slot = stack.enter_context((directory / name).open("a"))
                fcntl.flock(slot, fcntl.LOCK_EX)
        yield available
