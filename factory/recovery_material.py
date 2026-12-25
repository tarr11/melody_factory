"""Carry a superseded run's uncommitted edits across the dispatch worktree reset.

The edits were never committed, reviewed or gated. They are pinned under a Git ref before the reset and
reapplied, still uncommitted, only where that cannot discard anything the newer base changed.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import tempfile
from typing import Any, Callable

from .spec import check_diff_against_sealed_languages

_REGULAR_MODES = {"100644", "100755"}


class RecoveryMaterialError(RuntimeError):
    """The edits could not be preserved or reapplied, so the dispatch must not proceed."""


def _git(repo: Path, *args: str, env: dict[str, str] | None = None) -> bytes:
    proc = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, env=env, check=False)
    if proc.returncode != 0:
        raise RecoveryMaterialError(
            f"git {args[0]} failed in {repo}: {proc.stderr.decode(errors='replace')[:500]}")
    return proc.stdout


def pin_worktree_head(worktree: Path, run_id: str) -> str:
    """A failed rebase can fall back to a clean base. Keep the original HEAD across relaunches."""
    ref = f"refs/factory/recovery/{run_id}-head"
    if subprocess.run(["git", "show-ref", "--verify", "--quiet", ref], cwd=worktree).returncode:
        _git(worktree, "update-ref", ref, "HEAD", "")
    return ref


def pinned_recovery_material(repo_root: Path, run_id: str) -> tuple[str, str] | None:
    """Return `(ref, commit_sha)` if `run_id` already has pinned uncommitted edits, else `None`."""
    ref = f"refs/factory/recovery/{run_id}"
    pinned = subprocess.run(
        ["git", "-C", str(repo_root), "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"],
        capture_output=True, text=True, check=False,
    )
    if pinned.returncode == 0:
        return ref, pinned.stdout.strip()
    return None


def capture_uncommitted(repo_root: Path, worktree: Path, run_id: str) -> tuple[str, str] | None:
    """Pin the uncommitted edits as a commit on the worktree's HEAD and return (ref, sha).

    A pinned ref is never recaptured: after a failed launch the worktree holds only a partial restore.
    """
    existing = pinned_recovery_material(repo_root, run_id)
    if existing is not None:
        return existing
    ref = f"refs/factory/recovery/{run_id}"
    if not (worktree / ".git").exists():
        return None
    with tempfile.TemporaryDirectory() as tmp:
        # A private index leaves the worktree's own index and the shared stash stack alone.
        env = {**os.environ, "GIT_INDEX_FILE": str(Path(tmp) / "index"),
               "GIT_AUTHOR_NAME": "Melody Factory", "GIT_AUTHOR_EMAIL": "factory@melody.local",
               "GIT_COMMITTER_NAME": "Melody Factory", "GIT_COMMITTER_EMAIL": "factory@melody.local"}
        _git(worktree, "read-tree", "HEAD", env=env)
        _git(worktree, "add", "-A", env=env)
        tree = _git(worktree, "write-tree", env=env).decode().strip()
        if tree == _git(worktree, "rev-parse", "HEAD^{tree}").decode().strip():
            return None
        commit = _git(worktree, "commit-tree", tree, "-p", "HEAD", "-m",
                      f"Unverified recovery material from {run_id}", env=env).decode().strip()
    _git(repo_root, "update-ref", ref, commit, "")
    return ref, commit


def _tree(repo: Path, rev: str) -> dict[str, tuple[str, str]]:
    entries = {}
    for record in _git(repo, "ls-tree", "-r", "-z", "--full-tree", rev).split(b"\0"):
        if record:
            meta, path = record.split(b"\t", 1)
            mode, _kind, sha = meta.decode().split()
            entries[os.fsdecode(path)] = (mode, sha)
    return entries


def _merge(worktree: Path, path: str, was, theirs, ours) -> bool:
    """Apply a clean three-way text merge; leave the base version on any conflict."""
    if not all(entry and entry[0] in _REGULAR_MODES for entry in (was, theirs, ours)):
        return False
    with tempfile.TemporaryDirectory() as tmp:
        files = []
        for name, (_mode, sha) in (("ours", ours), ("was", was), ("theirs", theirs)):
            file = Path(tmp) / name
            file.write_bytes(_git(worktree, "cat-file", "blob", sha))
            files.append(str(file))
        proc = subprocess.run(["git", "merge-file", "-p", *files], capture_output=True, check=False)
    if proc.returncode != 0:
        return False
    target = worktree / path
    target.write_bytes(proc.stdout)
    if theirs[0] != was[0]:
        target.chmod(0o755 if theirs[0] == "100755" else 0o644)
    return True


def restore_uncommitted(
    worktree: Path, commit: str, *, allowed_languages: tuple[str, ...],
) -> dict[str, list[str]]:
    """Reapply pinned edits to a freshly prepared worktree and report what happened to each path."""
    old, new, base = (_tree(worktree, rev) for rev in (f"{commit}^", commit, "HEAD"))
    outcome: dict[str, list[str]] = {"restored": [], "merged": [], "conflicted": [], "skipped": []}
    for path in sorted(old.keys() | new.keys()):
        was, theirs, ours = old.get(path), new.get(path), base.get(path)
        if was == theirs or theirs == ours:
            continue
        deleted = {path} if theirs is None else set()
        if check_diff_against_sealed_languages([path], allowed_languages, deleted_paths=deleted)[0]:
            outcome["skipped"].append(path)
        elif ours == was:
            if theirs is None:
                (worktree / path).unlink(missing_ok=True)
            else:
                _git(worktree, "restore", f"--source={commit}", "--worktree", "--", f":(literal){path}")
            outcome["restored"].append(path)
        elif _merge(worktree, path, was, theirs, ours):
            outcome["merged"].append(path)
        else:
            outcome["conflicted"].append(path)
    return outcome


def trailing_quota_exhausted_chain(store: Any, item: str, stage: str, slug: str) -> list[str]:
    """Return chronological `quota_exhausted` run IDs in an uninterrupted trailing chain for `(item, stage, slug)`."""
    rows = store._conn.execute(
        "SELECT run_id, status FROM runs WHERE item=? AND stage=? AND worktree_slug=? "
        "ORDER BY started_at DESC, rowid DESC",
        (item, stage, slug),
    ).fetchall()
    quota_runs_rev: list[str] = []
    for r in rows:
        st = str(r["status"] or "")
        if st == "quota_exhausted":
            quota_runs_rev.append(str(r["run_id"]))
        elif st == "auth_failed":
            continue
        else:
            break
    quota_runs_rev.reverse()
    return quota_runs_rev


def capture_quota_chain_uncommitted(
    repo_root: Path,
    worktree: Path,
    quota_run_ids: list[str],
    *,
    capture_fn: Callable[[Path, Path, str], tuple[str, str] | None] = capture_uncommitted,
) -> tuple[str, tuple[str, str]] | None:
    """Reuse the earliest existing recovery pin in a trailing `quota_exhausted` chain, else capture the latest."""
    if not quota_run_ids:
        return None
    for rid in quota_run_ids:
        existing = pinned_recovery_material(repo_root, rid)
        if existing is not None:
            return rid, existing
    latest_rid = quota_run_ids[-1]
    captured = capture_fn(repo_root, worktree, latest_rid)
    if captured is None:
        return None
    return latest_rid, captured


def recovery_note(
    run_id: str,
    ref: str,
    evidence: str | None,
    outcome: dict[str, list[str]],
    *,
    quota_interrupted: bool = False,
) -> str:
    """Worker packet appendix: what was reapplied, and that none of it has been verified."""
    listed = {key: json.dumps(paths) if paths else "(none)" for key, paths in outcome.items()}
    if quota_interrupted:
        reason = f"Run `{run_id}` exited on a provider HTTP 429 / quota limit before committing its worktree changes."
    elif evidence:
        reason = f"A landed prerequisite resolved the failure of run `{run_id}` ({evidence})."
    else:
        reason = f"The Product Proxy authorized resumption after run `{run_id}`."
    return (
        "\n--- BEGIN UNVERIFIED RECOVERY MATERIAL ---\n"
        f"{reason}\n"
        "That run left uncommitted edits. Factory pinned them at "
        f"`{ref}` before resetting the worktree to the repaired base.\n"
        "Nothing in them has been committed, reviewed or gated. "
        f"Inspect them with `git diff {ref}^ {ref} -- <path>`.\n\n"
        f"- Reapplied unchanged, uncommitted: {listed['restored']}\n"
        f"- Merged with newer base changes, uncommitted: {listed['merged']}\n"
        "- Left at the repaired base because both sides changed the same content: "
        f"{listed['conflicted']}\n"
        f"- Not reapplied because they fall outside the sealed allowed_languages: {listed['skipped']}\n\n"
        "Before finishing:\n"
        "- Check every reapplied change against the sealed spec. Port a conflicted change by hand only "
        "where it is still needed.\n"
        "- Keep the regression tests on the base. Never overwrite a base file with the pinned version.\n"
        "- Run every acceptance probe in the sealed spec. All of them must pass.\n"
        "- Commit the result so the worktree is clean. The committed candidate goes to independent review.\n"
        "--- END UNVERIFIED RECOVERY MATERIAL ---\n"
    )
