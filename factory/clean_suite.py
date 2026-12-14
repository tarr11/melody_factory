"""Runner-owned evidence for the sealed open/melody clean-suite requirement."""
from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile

from .config import FactoryConfig
from .pc_cargo import DEFAULT_TEST_LIMIT_SEC
from .spec import _strip_non_goals, compute_spec_sha256
from .state import FactoryStore, WorkItemRow

# Ruling 242 applies to this command configuration, including the execution limit.
_RULING_242_COMMANDS = (
    ("check", "--workspace", "--tests"),
    ("test", "-p", "melody", "--no-fail-fast", "--", "--test-threads=3"),
)
COMMANDS = _RULING_242_COMMANDS
_RULING_242_CONFIGURATION = json.dumps({"commands": _RULING_242_COMMANDS, "post_compile_limit": 900.0},
                                       sort_keys=True)
_RULING_242_ITEM = "debt-melody-tiny-unlink-dead"
_RULING_242_RUN = "run-debt-melody-tiny-unlink-dead-r2-f3122a52"
WRAPPER = Path(__file__).with_name("pc_cargo.py").resolve()
_FAILED_TEST = re.compile(r"test (\S+(?: \(line \d+\))?) \.\.\. FAILED")
_FAILED_RESULT = re.compile(r"test result: FAILED\. \d+ passed; (\d+) failed;.*")
_FAILED_TARGET = re.compile(r"error: (?:test|doctest) failed, to rerun pass `([^`]+)`")
_FAILED_TARGETS = re.compile(r"error: (\d+) targets? failed:")


@dataclass(frozen=True)
class SuitePolicy:
    base_sha: str
    configuration: str
    failures: tuple[str, ...] = ()
    checkpoint_sha: str | None = None
    ruling_id: int | None = None  # Set only when a ruling authorizes comparing inherited failures.

    def requirement(self) -> str:
        if not self.failures:
            return (f"Factory requires a passing candidate suite and a passing receipt for base {self.base_sha} "
                    f"under suite configuration {self.configuration}.")
        inherited = "\n".join(f"- `{name}`" for name in self.failures)
        return (f"Chair ruling {self.ruling_id} authorizes repairing the upheld findings from checkpoint "
                f"{self.checkpoint_sha} on base {self.base_sha} under suite configuration {self.configuration}. "
                "Proceed with the repairs while the landing owner handles the inherited master failures. "
                "Factory accepts a passing candidate suite or the following inherited failures only, "
                "with no new named failures. All landing gates still apply.\n" + inherited)

    def brief(self, config: FactoryConfig) -> str:
        return (f"\n{self.requirement()}\nFactory independently runs these commands on the committed candidate "
                "with the 15-minute post-compile test limit:\n" + command_lines(config) + "\n")

    def rejection(self, result: str) -> str | None:
        if result == "passed":
            return None
        named = _named_result(result)
        if self.failures and named:
            new_failures = sorted(set(named).difference(self.failures))
            return f"new named failures: {', '.join(new_failures)}" if new_failures else None
        return result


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
        r"\b(?:full|clean|complete|entire)\s+(?:`?open/melody`?\s+)?(?:crate\s+)?(?:test\s+)?suite\b|"
        r"\ball (?:existing )?(?:`?open/melody`? )?tests (?:in `?open/melody`? )?"
        r"(?:must )?(?:pass|stay green|remain green)\b|"
        r"\bopen/melody`? (?:crate )?(?:test )?suite (?:must (?:be )?)?(?:pass|clean|green|stay green|remain green)|"
        r"\b(?:all|full) (?:existing )?tests (?:for|under|in) `?open/melody(?![\w/-])|"
        r"\bopen/melody`?\s+(?:crate\s+)?tests\s+(?:must\s+)?pass\s+cleanly\b|"
        r"\b(?:cargo|pc-cargo\.sh|cargo-on-pc\.sh) test -p melody --no-fail-fast"
        r"(?: -- --test-threads=3)?(?=`|\s*$)", body, re.I | re.M)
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


def _named_result(result: str) -> tuple[str, ...]:
    if not result.startswith("named failures: "):
        return ()
    try:
        names = json.loads(result.removeprefix("named failures: "))
    except json.JSONDecodeError:
        return ()
    if isinstance(names, list) and all(isinstance(name, str) and name for name in names):
        return tuple(names) if len(names) == len(set(names)) else ()
    return ()


def _current_ruling(store: FactoryStore, item: str):
    """The item's newest Chair ruling at any stage or seal; it supersedes every earlier allowance."""
    return store._conn.execute(
        "SELECT id, run_id, stage, spec_sha256, final_verdict FROM chair_rulings "
        "WHERE item=? ORDER BY id DESC LIMIT 1", (item,),
    ).fetchone()


def _comparison_checkpoint(store: FactoryStore, row: WorkItemRow, base_sha: str) -> str | None:
    if (row.item != _RULING_242_ITEM or configuration() != _RULING_242_CONFIGURATION
            or not row.spec_approved_by or not row.spec_text
            or compute_spec_sha256(row.spec_text) != row.spec_sha256):
        return None
    ruling = _current_ruling(store, row.item)
    if (not ruling or ruling["id"] != 242 or ruling["run_id"] != _RULING_242_RUN
            or ruling["stage"] != "diff_review" or ruling["spec_sha256"] != row.spec_sha256
            or ruling["final_verdict"] != "reject"):
        return None
    run = store.get_run(ruling["run_id"])
    if not run or run["item"] != row.item or run["stage"] != "build" or run["base_sha"] != base_sha:
        return None
    checkpoint = run["head_sha"]
    if not checkpoint or not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", checkpoint):
        return None
    if store._conn.execute(
        "SELECT 1 FROM reviews WHERE run_id=? AND item=? AND spec_sha256=? "
        "AND stage='diff_review' AND verdict='reject'", (run["run_id"], row.item, row.spec_sha256),
    ).fetchone():
        return checkpoint
    return None


def admission_policy(store: FactoryStore, row: WorkItemRow, base_sha: str) -> SuitePolicy | None:
    """Apply the sealed suite under the applicable Chair ruling and exact runner evidence."""
    if not required(row):
        return None
    if checkpoint := _comparison_checkpoint(store, row, base_sha):
        receipts = store._conn.execute(
            "SELECT result FROM suite_runs WHERE sha=? AND configuration=? AND purpose='base' ORDER BY id",
            (base_sha, configuration()),
        ).fetchall()
        if receipts:
            failures = _named_result(receipts[-1]["result"])
            if len(failures) == 9:
                # An inconsistent reproduction cannot replace the named baseline at this SHA.
                reproduced = {frozenset(names) for receipt in receipts if (names := _named_result(receipt["result"]))}
                if reproduced == {frozenset(failures)}:
                    return SuitePolicy(base_sha, configuration(), tuple(sorted(failures)), checkpoint, 242)
    try:
        require_base_pass(store, base_sha)
    except SuiteHold as exc:
        ruling = _current_ruling(store, row.item)
        if not ruling:
            raise
        raise SuiteHold(f"{exc}. No failure comparison applies; current Chair ruling is {ruling['id']}") from exc
    return SuitePolicy(base_sha, configuration())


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


def _cargo_failures(log: Path, *, start: int) -> tuple[str, ...]:
    """Accept complete named libtest failures tied to Cargo's failing targets."""
    names: list[str] = []
    failures: dict[str, list[str]] = {}
    summary_seen = False
    expected_targets = None
    with log.open("rb") as stream:
        stream.seek(start)
        for raw in stream:
            line = raw.decode("utf-8", errors="replace").strip()
            if match := _FAILED_TEST.fullmatch(line):
                names.append(match[1])
            elif match := _FAILED_RESULT.fullmatch(line):
                if summary_seen or int(match[1]) != len(names) or not names:
                    return ()
                summary_seen = True
            elif match := _FAILED_TARGET.fullmatch(line):
                if not summary_seen or match[1] in failures:
                    return ()
                failures[match[1]] = names
                names = []
                summary_seen = False
            elif match := _FAILED_TARGETS.fullmatch(line):
                if expected_targets is not None:
                    return ()
                expected_targets = int(match[1])
            elif line.startswith(("error:", "error[")):
                return ()
    # Cargo prints the target count after the last target; without it the run did not finish.
    if names or summary_seen or len(failures) != expected_targets:
        return ()
    return tuple(sorted(f"{target}: {name}" for target, tests in failures.items() for name in tests))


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
                for args, cmd in zip(COMMANDS, runner_commands(config)):
                    print(shlex.join(cmd), file=output, flush=True)
                    start = output.tell()
                    rc = subprocess.run(cmd, cwd=wt, stdout=output, stderr=subprocess.STDOUT).returncode
                    if rc:
                        result = f"{shlex.join(cmd)} exited {rc}"
                        if args == _RULING_242_COMMANDS[1] and rc == 101:
                            failures = _cargo_failures(log, start=start)
                            if failures:
                                result = "named failures: " + json.dumps(failures)
                        break
            finally:
                subprocess.run([*git, "remove", "--force", str(wt)], check=True,
                               stdout=output, stderr=subprocess.STDOUT)
    except (OSError, subprocess.SubprocessError) as exc:
        result = f"runner error: {exc} (log {log})"
    with store._conn:
        store._conn.execute("UPDATE suite_runs SET result=? WHERE id=?", (result, attempt))
    return result, log
