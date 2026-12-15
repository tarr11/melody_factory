"""Cargo offload evidence for a clean, pinned split-review checkout."""

import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess


def _commit_tree(repo: Path, rev: str) -> str | None:
    try:
        out = subprocess.check_output(
            ["git", "-C", str(repo), "rev-parse", "--verify", f"{rev}^{{tree}}"],
            stderr=subprocess.DEVNULL,
            text=True,
        ).strip()
        return out or None
    except (OSError, subprocess.CalledProcessError):
        return None


def _capture_fingerprint(root: Path) -> str:
    # Match cargo-host-entry.py's capture fingerprint without executing code from the checkout.
    digest = hashlib.sha256()
    for base, dirs, files in os.walk(root, followlinks=False):
        directory = Path(base)
        rel = directory.relative_to(root)
        dirs[:] = sorted(d for d in dirs if d not in ("target", ".git")
                         and str(rel / d) not in (".claude/worktrees", ".local-cargo-host-ssh"))
        for name in sorted(files + [d for d in dirs if (directory / d).is_symlink()]):
            if rel == Path(".") and name == ".git":
                continue
            path = directory / name
            info = path.lstat()
            digest.update(str(path.relative_to(root)).encode() + b"\0")
            if stat.S_ISLNK(info.st_mode):
                digest.update(b"link\0" + os.readlink(path).encode())
            elif stat.S_ISREG(info.st_mode):
                digest.update(str(info.st_mode & 0o111).encode() + b"\0" + path.read_bytes())
            else:
                raise ValueError("Cargo capture contains a non-file")
            digest.update(b"\0")
    return digest.hexdigest()


def matching_cargo_results(offload_dir: Path, checkout: Path, head: str) -> list[dict]:
    """Read terminal runner receipts bound to the commit tree and captured source bytes."""
    results = []
    fingerprint = None
    head_tree = _commit_tree(checkout, head)
    tree_cache: dict[str, str | None] = {head: head_tree}
    for path in sorted((offload_dir / "requests").glob("*/*/request.json")):
        try:
            request = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(request, dict) or request.get("phase") != "terminal":
            continue
        req_head = request.get("head")
        if not isinstance(req_head, str) or not req_head:
            continue
        if req_head != head:
            if head_tree is None:
                continue
            if req_head not in tree_cache:
                tree_cache[req_head] = _commit_tree(checkout, req_head)
            if tree_cache[req_head] != head_tree:
                continue
        args, rc = request.get("args"), request.get("result")
        if (not isinstance(args, list) or not args or not all(isinstance(arg, str) for arg in args)
                or type(rc) is not int):
            continue
        receipt = request.get("receipt")
        if (not isinstance(receipt, dict) or receipt.get("cleanup") != "finished"
                or receipt.get("source_binding_refused") is True
                or type(receipt.get("status_code")) is not int or receipt["status_code"] != rc):
            continue
        result, submission = receipt.get("result"), receipt.get("submission")
        if (not isinstance(result, dict) or result.get("outcome") != "completed"
                or result.get("incomplete") is not False or type(result.get("code")) is not int or result["code"] != rc
                or not isinstance(submission, dict) or submission.get("head") != req_head
                or submission.get("args") != args):
            continue
        if fingerprint is None:
            fingerprint = _capture_fingerprint(checkout)
        if request.get("fingerprint") == submission.get("fingerprint") == fingerprint:
            results.append({"job": path.parent.name, "head": head, "args": args,
                            "exit_code": rc, "source_fingerprint": fingerprint})
    return results


def ensure_required_cargo_checks(
    offload_dir: Path,
    checkout: Path,
    head: str,
    spec_text: str,
    results: list[dict],
) -> list[dict]:
    """Run missing standard workspace check via the repo's Cargo offload runner on the pinned checkout."""
    required_args = ["check", "--workspace", "--tests"]
    if "cargo check --workspace --tests" not in (spec_text or ""):
        return results
    if any(r.get("exit_code") == 0 and r.get("args") == required_args for r in results):
        return results
    script = checkout / "dev" / "scripts" / "cargo-offload.sh"
    if not script.is_file():
        return results
    try:
        subprocess.run(
            [str(script), *required_args],
            cwd=str(checkout),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=900,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return results
    return matching_cargo_results(offload_dir, checkout, head)
