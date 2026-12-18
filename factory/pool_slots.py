"""Share pool capacity across dispatcher ticks, background reviews and repair CLIs."""
from __future__ import annotations

from collections import Counter
from collections.abc import Iterator
from contextlib import closing, contextmanager, ExitStack
import fcntl
from pathlib import Path
import shlex
import sqlite3
import time

from .config import FactoryConfig

AUTH_EXCLUSION_SEC = 300.0
_AUTH_FLAG = "reviewer_auth_exclusion:"
SIGN_IN_NOTICE_PREFIX = "CLI sign-in needed for pool "
# The CLI's config directory variable, then the commands that replace an expired login.
_SIGN_IN = {
    "codex": ("CODEX_HOME", ("codex logout", "codex login")),
    "claude": ("CLAUDE_CONFIG_DIR", ("claude auth logout", "claude auth login")),
}
_OPEN_NOTICE = "category = 'needs_you' AND item = '_fleet' AND resolved = 0 AND instr(summary, ?) = 1"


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


def _sign_in_command(config: FactoryConfig, pool: str) -> str:
    if pool not in _SIGN_IN:
        return f"the {pool} CLI's login command"
    variable, commands = _SIGN_IN[pool]
    session_dir = config.pools[pool].session_dir if pool in config.pools else None
    prefix = f"{variable}={shlex.quote(str(session_dir))} " if session_dir else ""
    return "; ".join(prefix + command for command in commands)


def exclude_for_auth(config: FactoryConfig | None, pool: str, message: str = "") -> None:
    """Rest a pool whose CLI login failed, and ask the owner once per open notice to sign in.

    Only time clears the rest: quota samples say nothing about credentials.
    """
    if config is None or not config.state_db_path.is_file():
        return
    now = time.time()
    message = " ".join(message.split())[:500] or "login failed"
    command = _sign_in_command(config, pool)
    prefix = f"{SIGN_IN_NOTICE_PREFIX}{pool}:"
    detail = (
        f"The {pool} CLI reported a login failure, and Factory cannot sign in for you.\n\n"
        f"Pool: {pool}\nCLI message: {message}\nSign in on the Factory host: {command}\n\n"
        "Factory rests this pool after each failure and routes work elsewhere. "
        "This notice closes when a later call on the pool succeeds."
    )
    if pool in _SIGN_IN:
        detail += (
            "\n\nFollow-up that needs a human change: factory/self_repair.py is protected, "
            "and its repair worker can still pick this pool without checking the login."
        )
    uri = config.state_db_path.resolve().as_uri() + "?mode=rw"
    # Review part threads cannot use the owner's store connection, so publish on our own.
    with closing(sqlite3.connect(uri, uri=True, timeout=30.0)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")  # One notice, however many threads and processes fail together.
        conn.execute(
            """INSERT INTO factory_flags (key, value, updated_at) VALUES (?, ?, ?)
               ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at""",
            (_AUTH_FLAG + pool, str(now + AUTH_EXCLUSION_SEC), now),
        )
        if conn.execute(f"SELECT 1 FROM inbox_events WHERE {_OPEN_NOTICE}", (prefix,)).fetchone() is None:
            conn.execute(
                """INSERT INTO inbox_events (category, item, summary, detail, push_notify, resolved, created_at)
                   VALUES ('needs_you', '_fleet', ?, ?, 1, 0, ?)""",
                (f"{prefix} run `{command}` on the Factory host. CLI said: {message}", detail, now),
            )


def resolve_sign_in_notice(config: FactoryConfig | None, pool: str, *, started_at: float) -> None:
    """A call on `pool` succeeded: close its notice, unless a login failure was seen after the call began."""
    if config is None or not config.state_db_path.is_file():
        return
    prefix = f"{SIGN_IN_NOTICE_PREFIX}{pool}:"
    uri = config.state_db_path.resolve().as_uri() + "?mode=rw"
    with closing(sqlite3.connect(uri, uri=True, timeout=30.0)) as conn:
        if conn.execute(f"SELECT 1 FROM inbox_events WHERE {_OPEN_NOTICE}", (prefix,)).fetchone() is None:
            return  # The usual case takes no write lock.
        with conn:
            conn.execute(
                f"""UPDATE inbox_events SET resolved = 1, resolution = ?, resolved_at = ?
                    WHERE {_OPEN_NOTICE}
                      AND NOT EXISTS (SELECT 1 FROM factory_flags WHERE key = ? AND updated_at > ?)""",
                (f"A later call on {pool} succeeded", time.time(), prefix, _AUTH_FLAG + pool, started_at),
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
