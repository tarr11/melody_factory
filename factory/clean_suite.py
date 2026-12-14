"""Runner-owned evidence for the sealed open/melody clean-suite requirement."""
from __future__ import annotations

import json
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile

from .config import FactoryConfig
from .pc_cargo import DEFAULT_TEST_LIMIT_SEC
from .spec import _strip_non_goals
from .state import FactoryStore, WorkItemRow

COMMANDS = (
    ("check", "--workspace", "--tests"),
    ("test", "-p", "melody", "--no-fail-fast", "--", "--test-threads=3"),
)
WRAPPER = Path(__file__).with_name("pc_cargo.py").resolve()


class SuiteHold(ValueError):
    """Construction is waiting on a sealed suite requirement."""


def required(row: WorkItemRow) -> bool:
    if row.pipeline_stage == "design":
        return False
    specs = [row.spec_text or ""] if row.spec_approved_by else []
    if row.design_approved_by and not row.design_approved_by.startswith("pre-screened:"):
        specs.append(row.design_text or "")
    body = "\n".join(_strip_non_goals(spec) for spec in specs)
    declarations = re.findall(r"^\s*clean_suite:[ \t]*(.*)$", body, re.I | re.M)
    if any(value.strip() != "open/melody" for value in declarations):
        raise SuiteHold(f"Unsupported clean_suite declaration: {declarations}")
    # Existing approved specs express the owner and validation in prose.
    owner = re.search(r"\bopen/melody(?![\w-])", body)
    full_suite = re.search(
        r"\b(?:full|clean|complete)\s+(?:`?open/melody`?\s+)?(?:test\s+)?suite\b|"
        r"\ball (?:existing )?(?:`?open/melody`? )?tests (?:in `?open/melody`? )?"
        r"(?:must )?(?:pass|stay green|remain green)\b|"
        r"\bopen/melody`? (?:test )?suite (?:must (?:be )?)?(?:pass|clean|green)", body, re.I)
    if not declarations and not (owner and full_suite):
        return False
    # Fail closed when the seal calls for a configuration this runner cannot attest.
    custom = re.search(r"--(?:all-features|no-default-features|features|profile|release|target)\b|"
                       r"(?:\s-F|RUSTFLAGS=|RUST_TEST_THREADS=)|--test-threads[= ](?!3\b)\d+", body)
    if custom:
        raise SuiteHold(f"Unsupported open/melody suite configuration: {custom.group().strip()}")
    return True


def configuration() -> str:
    return json.dumps({"commands": COMMANDS, "post_compile_limit": DEFAULT_TEST_LIMIT_SEC},
                      sort_keys=True)


def runner_commands(config: FactoryConfig) -> list[list[str]]:
    script = (config.repo_root / "dev/scripts/cargo-on-pc.sh").resolve()
    return [[sys.executable, "-B", str(WRAPPER), "--offload-script", str(script), *args]
            for args in COMMANDS]


def command_lines(config: FactoryConfig) -> str:
    return "\n".join(shlex.join(cmd) for cmd in runner_commands(config))


def require_base_pass(store: FactoryStore, sha: str) -> None:
    receipt = store._conn.execute(
        "SELECT id, result FROM suite_runs WHERE sha=? AND configuration=? AND purpose='base' "
        "ORDER BY id DESC LIMIT 1", (sha, configuration()),
    ).fetchone()
    if receipt and receipt["result"] == "passed":
        return
    if receipt:
        reason = f"runner receipt {receipt['id']} {receipt['result']}"
    else:
        latest = store._conn.execute(
            "SELECT sha,configuration FROM suite_runs WHERE purpose='base' AND "
            "(sha=? OR configuration=?) ORDER BY id DESC LIMIT 1", (sha, configuration()),
        ).fetchone()
        reason = "missing matching runner evidence"
        if latest:
            reason += f" (latest related receipt: {latest['sha']}, {latest['configuration']})"
    raise SuiteHold(f"open/melody base {sha}: {reason}. Run verify-base-suite {sha} "
                    f"for {configuration()}")


def verify(config: FactoryConfig, store: FactoryStore, sha: str, *, purpose: str) -> tuple[str, Path]:
    """Run from a disposable checkout. A newer started attempt supersedes an older pass."""
    if not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", sha):
        raise ValueError("Suite verification requires a full commit SHA")
    with store._conn:
        attempt = store._conn.execute(
            "INSERT INTO suite_runs(sha,configuration,purpose,result) VALUES(?,?,?,'pending')",
            (sha, configuration(), purpose),
        ).lastrowid
    log = config.effective_runs_dir / "suite-evidence" / f"{attempt}.log"
    result = "passed"
    try:
        log.parent.mkdir(parents=True, exist_ok=True)
        worktrees = config.repo_root / ".claude/worktrees"
        worktrees.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=worktrees) as tmp, log.open("w") as output:
            wt = Path(tmp) / "checkout"
            git = ["git", "-C", str(config.repo_root), "worktree"]
            subprocess.run([*git, "add", "--detach", str(wt), sha], check=True,
                           stdout=output, stderr=subprocess.STDOUT)
            try:
                for cmd in runner_commands(config):
                    print(shlex.join(cmd), file=output, flush=True)
                    rc = subprocess.run(cmd, cwd=wt, stdout=output, stderr=subprocess.STDOUT).returncode
                    if rc:
                        result = f"{shlex.join(cmd)} exited {rc}"
                        break
            finally:
                subprocess.run([*git, "remove", "--force", str(wt)], check=True,
                               stdout=output, stderr=subprocess.STDOUT)
    except (OSError, subprocess.SubprocessError) as exc:
        result = f"runner error: {exc} (log {log})"
    with store._conn:
        store._conn.execute("UPDATE suite_runs SET result=? WHERE id=?", (result, attempt))
    return result, log
