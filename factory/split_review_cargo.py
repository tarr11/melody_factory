"""Cargo offload evidence for a clean, pinned split-review checkout."""

import hashlib
import json
import os
from pathlib import Path
import stat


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
    """Read terminal runner receipts bound to both the commit and captured bytes."""
    results = []
    fingerprint = None
    for path in sorted((offload_dir / "requests").glob("*/*/request.json")):
        try:
            request = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(request, dict) or request.get("phase") != "terminal" or request.get("head") != head:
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
                or not isinstance(submission, dict) or submission.get("head") != head
                or submission.get("args") != args):
            continue
        if fingerprint is None:
            fingerprint = _capture_fingerprint(checkout)
        if request.get("fingerprint") == submission.get("fingerprint") == fingerprint:
            results.append({"job": path.parent.name, "head": head, "args": args,
                            "exit_code": rc, "source_fingerprint": fingerprint})
    return results
