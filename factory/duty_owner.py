"""Exclusive, process-bound ownership of the Duty Officer audit slot.

One `run_duty_audit` covers diagnosis, a sandboxed repair worker, the full test
suite, independent review and publication. That can legitimately outlast any
fixed guard, so the slot is held by a reservation bound to the owning process
(PID plus /proc start ticks) and lasts exactly as long as that process does.

* `claim` and `launch` take the slot atomically (`BEGIN IMMEDIATE`), so
  concurrent ticks, forced runs and the tick's own spawned child cannot overlap.
* An owner whose process is gone (or whose PID was reused) is reclaimed at once,
  but only `IMMEDIATE_RECLAIMS` times in a row; after that the slot is retried
  once per `IN_FLIGHT_GUARD_SEC`, so a crash loop cannot burn frontier quota.
* `duty_audit_token` always names the newest claim. A completion whose token is
  no longer current is stale and must not publish or apply anything.
"""
from __future__ import annotations

import json
import os
import time
from typing import Any, Callable
import uuid

from .state import FactoryStore, is_proc_zombie, read_proc_start_ticks

FLAG = "duty_activity"
TOKEN_FLAG = "duty_audit_token"
IN_FLIGHT_GUARD_SEC: float = 1020.0   # retry spacing after repeated dead owners; legacy-marker guard
IMMEDIATE_RECLAIMS: int = 1           # dead-owner takeovers allowed back to back before backing off


def record(store: FactoryStore) -> dict[str, Any]:
    try:
        parsed = json.loads(store.get_flag(FLAG) or "{}")
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _identity(rec: dict[str, Any]) -> tuple[int, int] | None:
    try:
        pid, ticks = rec.get("pid"), rec.get("proc_start_ticks")
        return (int(pid), int(ticks)) if pid and ticks is not None else None
    except (TypeError, ValueError):
        return None


def _number(rec: dict[str, Any], key: str) -> float:
    try:
        return float(rec.get(key) or 0)
    except (TypeError, ValueError):
        return 0.0


def status(rec: dict[str, Any]) -> str:
    """'live' and 'dead' need a verified PID + start-time identity; anything else is 'unverified'/'none'."""
    if not rec:
        return "none"
    identity = _identity(rec)
    if identity is None:
        return "unverified"
    pid, ticks = identity
    return "live" if read_proc_start_ticks(pid) == ticks and not is_proc_zombie(pid) else "dead"


def blocked(store: FactoryStore, *, now: float) -> bool:
    """True while a new audit may not be scheduled because of the recorded owner."""
    rec = record(store)
    state = status(rec)
    if state == "live":
        return True
    return (state == "dead" and _number(rec, "reclaims") >= IMMEDIATE_RECLAIMS
            and now - _number(rec, "reserved_at") < IN_FLIGHT_GUARD_SEC)


def reclaimable(store: FactoryStore) -> bool:
    """A verified owner that is gone; its reservation no longer holds the slot."""
    return status(record(store)) == "dead"


def _reservation(rec: dict[str, Any], *, pid: int, ticks: int | None, token: str, now: float, **extra: Any) -> str:
    reclaims = int(_number(rec, "reclaims")) + 1 if status(rec) == "dead" else 0
    return json.dumps({
        "item": "_fleet", "title": "Factory progress", "kind": "duty_audit",
        "started_at": time.time(), "reserved_at": now, "pid": pid, "proc_start_ticks": ticks,
        "token": token, "reclaims": reclaims, **extra,
    }, sort_keys=True)


def launch(store: FactoryStore, spawn: Callable[[], Any], *, now: float) -> bool:
    """Reserve the slot for the child `spawn()` creates, atomically with creating it.

    The reservation is written before the transaction ends, so the child's own `claim`
    waits for it and then adopts it. Returns False (without spawning) if the slot is held.
    """
    with store.review_application():
        if blocked(store, now=now):
            return False
        child = spawn()
        pid, token = int(child.pid), uuid.uuid4().hex
        store.set_flag(FLAG, _reservation(record(store), pid=pid, ticks=read_proc_start_ticks(pid),
                                          token=token, now=now, launch=True), now=now)
        store.set_flag(TOKEN_FLAG, token, now=now)
        store.set_flag("last_duty_audit_started_at", str(now), now=now)
    return True


def claim(store: FactoryStore, *, now: float, expected_result: str | None = None) -> str | None:
    """Atomically take the slot for this process and return its token, or None if refused.

    A live owner refuses everyone except the process a `launch` reserved the slot for.
    `expected_result` (the last audit result seen when due-ness was decided) refuses a
    claim made stale by an audit that completed in between.
    """
    pid = os.getpid()
    ticks = read_proc_start_ticks(pid)
    with store.review_application():
        rec = record(store)
        state = status(rec)
        launched = state == "live" and bool(rec.get("launch")) and _identity(rec) == (pid, ticks)
        if state == "live" and not launched:
            return None
        if expected_result is not None and store.get_flag("last_duty_audit_json") != expected_result:
            return None
        if launched:
            token = str(rec["token"])
            store.set_flag(FLAG, json.dumps({**{k: v for k, v in rec.items() if k != "launch"},
                                             "started_at": time.time(), "reserved_at": now}, sort_keys=True), now=now)
        else:
            token = uuid.uuid4().hex
            store.set_flag(FLAG, _reservation(rec, pid=pid, ticks=ticks, token=token, now=now), now=now)
        store.set_flag(TOKEN_FLAG, token, now=now)
    return token


def is_current(store: FactoryStore, token: str) -> bool:
    """False once a newer claim exists: this audit's completion is stale."""
    return store.get_flag(TOKEN_FLAG) == token


def release_tx(store: FactoryStore, token: str) -> None:
    """Free the slot inside the caller's transaction, never one a newer owner holds."""
    if record(store).get("token") == token:
        store.set_flag(FLAG, "")


def release(store: FactoryStore, token: str) -> None:
    with store.review_application():
        release_tx(store, token)
