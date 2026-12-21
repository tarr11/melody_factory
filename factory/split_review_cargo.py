"""Cargo offload evidence for a clean, pinned split-review checkout."""

from collections.abc import Callable
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import stat
import subprocess
import tempfile
import time

from .config import FactoryConfig
from .hosts import offload_job_ssh


WORKSPACE_CHECK = ("check", "--workspace", "--tests")
MAX_EXACT_TESTS_PER_BATCH = 32
MAX_SUITE_REQUIREMENTS = 16
MAX_LIBRARY_SUITE_TESTS = 128
MAX_LISTED_HARNESSES = 24
_EXACT_TEST_ARGS = ("--no-fail-fast", "--", "--exact")
_BATCH_THREADS = "--test-threads=3"
_STACK_CONFIG = ("--config", 'env.RUST_MIN_STACK.value="16777216"')
_STEP_LOG = re.compile(r"step-([0-9]+)(-gate)?\.log")
_GATE_MESSAGE = re.compile(
    r"^pc-cargo: (?:FAILURE GATE CLOSED|.*\bclosed the failure gate\b)"
    r"|^\[pc-cargo\] Test execution exceeded \d+s post-compile cap"
)
_TEST_RESULT = re.compile(r"^test (.+?) \.\.\. (ok|FAILED|ignored)(?:, .*)?$")
_SCORE_SUMMARY = re.compile(r"score-compile-summary \S.*")
_TEST_START = re.compile(rf"test ([\w:]+) \.\.\.(?: ({_SCORE_SUMMARY.pattern}))?")
_TEST_STATUS = re.compile(r"ok|FAILED|ignored(?:, .*)?")
_WORKSPACE_CHECK_RE = re.compile(r"\bcargo\s+check\s+(?:--workspace\s+--tests|--tests\s+--workspace)\b")
_EXACT_TEST_NAME = re.compile(r"[\w:]+")
_CARGO_NAME = r"[A-Za-z0-9_][A-Za-z0-9_-]*"
_MODULE_NAME = re.compile(r"\w+(?:::\w+)*")
_LIST_ARGS = ("--", "--list")
_LIST_ENTRY = re.compile(r"(.+): (test|benchmark)")
_LIST_SUMMARY = re.compile(r"([0-9]+) tests?, ([0-9]+) benchmarks?")
_RUN_SUMMARY = re.compile(
    r"test result: ok\. ([0-9]+) passed; 0 failed; ([0-9]+) ignored; 0 measured; [0-9]+ filtered out(?:; .*)?"
)
_SPEC_TARGET_OPTION = (
    rf"(?:-p[ \t]+|--package(?:[ \t]+|=)){_CARGO_NAME}"
    rf"|--lib|--test(?:[ \t]+|=){_CARGO_NAME}|--no-fail-fast"
)
_SPEC_TEST_MENTION = re.compile(r"\bcargo[ \t]+test\b")
_SPEC_TEST_LINE = re.compile(
    r"(?:[-*][ \t]+)?(?:Acceptance:[ \t]*)?(?:Run[ \t]+)?(?P<quote>`?)cargo[ \t]+test"
    rf"(?P<options>(?:[ \t]+(?:{_SPEC_TARGET_OPTION}))+)"
    rf"(?:[ \t]+--(?:[ \t]+--exact(?=[ \t]+{_EXACT_TEST_NAME.pattern}))?(?:[ \t]+{_EXACT_TEST_NAME.pattern})*)?"
    r"(?P=quote)"
)
_SUITE_CARGO_ARGS = re.compile(
    rf"(?:{_SPEC_TARGET_OPTION}|--locked|--offline)(?: (?:{_SPEC_TARGET_OPTION}|--locked|--offline))*"
    rf"(?: (?P<filter>{_EXACT_TEST_NAME.pattern}))?"
)
_SUITE_OUTPUT_ARG = re.compile(r"--test-threads=[1-9][0-9]*|--nocapture|--show-output")

# The installed runner derives evidence_path from its own cache, caller and job.
# The submitting machine's receipt is evidence to match, not a path authority.
_READ_RUNNER_LOG = """
import json, os, shutil, stat, subprocess, sys
from pathlib import Path

runner, caller, job, head, fingerprint, args, log = sys.argv[1:]
receipt = json.loads(subprocess.check_output([runner, "receipt", caller, job]))
result = receipt.get("result", {})
submission = receipt.get("submission", {})
if (receipt.get("cleanup") != "finished" or receipt.get("source_binding_refused")
        or type(receipt.get("status_code")) is not int or receipt["status_code"] != 0
        or result.get("outcome") != "completed" or result.get("incomplete") is not False
        or type(result.get("code")) is not int or result["code"] != 0
        or submission.get("capture") != job or submission.get("head") != head
        or submission.get("fingerprint") != fingerprint or submission.get("args") != json.loads(args)):
    sys.exit(1)
directory = Path(receipt["evidence_path"])
path = directory / "evidence.log"
if (not directory.is_absolute() or directory.parts[-3:] != ("jobs", caller, job)
        or directory.resolve(strict=True) != directory
        or receipt["evidence"]["log"] != str(path) or log != str(path)):
    sys.exit(1)
fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
try:
    with os.fdopen(os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd), "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            sys.exit(1)
        shutil.copyfileobj(stream, sys.stdout.buffer)
finally:
    os.close(fd)
"""


def required_cargo_checks(parent: str, spec_text: str) -> tuple[tuple[str, ...], ...]:
    # Acceptance text can opt into the standard workspace check; it never supplies arbitrary executable arguments.
    del parent
    return (WORKSPACE_CHECK,) if _WORKSPACE_CHECK_RE.search(spec_text or "") else ()


def cargo_offload_dir(config: FactoryConfig) -> Path:
    return config.cargo_offload_dir or Path.home() / ".cache" / "melody-cargo-offload"


@dataclass(frozen=True)
class CargoReceipt:
    path: Path
    args: tuple[str, ...]
    exit_code: int
    fingerprint: str
    retained_at: float | None
    checkout: str | None
    head: str
    host: str | None
    hosts_config: str | None
    evidence_log: str | None

    @property
    def job(self) -> str:
        return self.path.parent.name


class CargoRunnerGateBlocked(ValueError):
    """The configured runner must authorize recovery before more Cargo work."""


def _commit_tree(repo: Path, rev: str) -> str | None:
    try:
        out = subprocess.check_output(
            ["git", "-C", str(repo), "rev-parse", "--verify", "--end-of-options", f"{rev}^{{tree}}"],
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


def cargo_receipts(offload_dir: Path, repo: Path, head: str, *, fingerprint: str | None = None,
                   after: float | None = None, exact_head: bool = False):
    """Yield completed runner receipts for the requested Git tree."""
    head_tree = _commit_tree(repo, head)
    if head_tree is None:
        return
    tree_cache: dict[str, str | None] = {head: head_tree}
    for path in sorted((offload_dir / "requests").glob("*/*/request.json")):
        try:
            request = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(request, dict) or request.get("phase") != "terminal":
            continue
        job = path.parent.name
        if request.get("job") != job:
            continue
        req_head = request.get("head")
        if not isinstance(req_head, str) or not req_head or (exact_head and req_head != head):
            continue
        args, rc = request.get("args"), request.get("result")
        if (not isinstance(args, list) or not args or not all(isinstance(arg, str) for arg in args)
                or args[0] not in ("check", "test") or type(rc) is not int):
            continue
        receipt = request.get("receipt")
        if (not isinstance(receipt, dict) or receipt.get("cleanup") != "finished"
                or receipt.get("source_binding_refused") is True
                or type(receipt.get("status_code")) is not int or receipt["status_code"] != rc):
            continue
        result, submission = receipt.get("result"), receipt.get("submission")
        if (not isinstance(result, dict) or result.get("outcome") != "completed"
                or result.get("incomplete") is not False or type(result.get("code")) is not int or result["code"] != rc
                or not isinstance(submission, dict) or submission.get("capture") != job
                or submission.get("head") != req_head
                or submission.get("args") != args):
            continue
        capture = request.get("fingerprint")
        if (not isinstance(capture, str) or not re.fullmatch(r"[0-9a-f]{64}", capture)
                or submission.get("fingerprint") != capture or fingerprint not in (None, capture)):
            continue
        evidence = receipt.get("evidence")
        retained_at = evidence.get("retained_at") if isinstance(evidence, dict) else None
        if after is not None and (type(retained_at) not in (int, float) or not retained_at > after):
            continue
        if req_head not in tree_cache:
            tree_cache[req_head] = _commit_tree(repo, req_head)
        if tree_cache[req_head] != head_tree:
            continue
        yield CargoReceipt(path, tuple(args), rc, capture,
                           retained_at if type(retained_at) in (int, float) else None, request.get("repo"),
                           req_head, request.get("host"), request.get("hosts_config"),
                           evidence.get("log") if isinstance(evidence, dict) else None)


def _parse_results(stream) -> list[dict]:
    results = {}
    pending = None
    saw_summary = False
    for raw in stream:
        line = raw.rstrip()
        if start := _TEST_START.fullmatch(line):
            # Overlapping starts make the next bare status ambiguous.
            pending = start[1] if pending is None else ""
            saw_summary = bool(start[2])
            continue
        if pending is not None and _SCORE_SUMMARY.fullmatch(line):
            saw_summary = True
            continue

        name, pending = pending, None
        if result := _TEST_RESULT.fullmatch(line):
            name, status = result.groups()
        elif name and saw_summary and _TEST_STATUS.fullmatch(line):
            status = line.partition(",")[0]
        else:
            continue
        # Multiple results for the same name in one receipt are ambiguous.
        results[name] = None if name in results else status
    return [{"name": name, "status": status} for name, status in results.items() if status is not None]


def _parse_listing(stream):
    names, benchmarks, summary = [], 0, None
    for raw in stream:
        line = raw.rstrip()
        if entry := _LIST_ENTRY.fullmatch(line):
            if summary is not None:
                return None
            if entry[2] == "test":
                names.append(entry[1])
            else:
                benchmarks += 1
        elif counts := _LIST_SUMMARY.fullmatch(line):
            if summary is not None:
                return None
            summary = (int(counts[1]), int(counts[2]))
    return {"listing": sorted(names)} if summary == (len(names), benchmarks) and len(set(names)) == len(names) else None


def _test_output(stream):
    counts = []

    def lines():
        for raw in stream:
            line = raw.rstrip()
            if line.startswith("test result:"):
                summary = _RUN_SUMMARY.fullmatch(line)
                counts.append([int(summary[1]), int(summary[2])] if summary else None)
            yield raw

    names = _parse_results(lines())
    result = {"tests": names} if names else {}
    if len(counts) == 1 and counts[0] is not None:
        result["suite_counts"] = counts[0]
    return result or None


def _local_output(root: Path, relative: Path, parse):
    try:
        root = root.resolve()
        log = root / relative
        if log.resolve(strict=True) == log and log.is_file():
            with log.open(encoding="utf-8", errors="replace") as stream:
                return parse(stream)
    except (OSError, RuntimeError):
        pass
    return None


def _remote_output(offload_dir: Path, receipt: CargoReceipt, parse):
    if not all(isinstance(value, str) and value for value in
               (receipt.host, receipt.hosts_config, receipt.evidence_log)):
        return None
    caller = receipt.path.parent.parent.name
    log = Path(receipt.evidence_log)
    if (not re.fullmatch(r"cargo-offload-[a-z0-9-]+", caller)
            or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,79}", receipt.job)
            or not log.is_absolute() or ".." in log.parts
            or log.parts[-4:] != ("jobs", caller, receipt.job, "evidence.log")):
        return None
    try:
        ssh, runner = offload_job_ssh(offload_dir, receipt.hosts_config, receipt.host)
        command = shlex.join(("python3", "-B", "-c", _READ_RUNNER_LOG, runner, caller, receipt.job,
                              receipt.head, receipt.fingerprint, json.dumps(receipt.args), receipt.evidence_log))
        with tempfile.TemporaryFile(mode="w+", encoding="utf-8", errors="replace") as stream:
            run = subprocess.run([*ssh, command], stdout=stream, stderr=subprocess.DEVNULL, timeout=30, check=False)
            if run.returncode == 0:
                stream.seek(0)
                return parse(stream)
    except (OSError, ValueError, TypeError, RuntimeError, subprocess.TimeoutExpired):
        pass
    return None


def _result(config: FactoryConfig, receipt: CargoReceipt, head: str, logs: Path | None, *, suites=False) -> dict:
    result = {"job": receipt.job, "head": head, "args": list(receipt.args),
              "exit_code": receipt.exit_code, "source_fingerprint": receipt.fingerprint}
    if receipt.args[0] == "test" and receipt.exit_code == 0:
        def parse(stream):
            if receipt.args[-2:] == _LIST_ARGS:
                return _parse_listing(stream)
            if suites and _BATCH_THREADS in receipt.args and _suite_test_selection(receipt.args):
                return _test_output(stream)
            names = _parse_results(stream)
            return {"tests": names} if names else None

        relative = Path(receipt.path.parent.parent.name, receipt.job)
        output = _local_output(logs, Path(f"{receipt.job}.log"), parse) if logs is not None else None
        offload_dir = cargo_offload_dir(config)
        if output is None:
            if receipt.host in (None, "codex", "local"):
                relative /= "evidence.log"
                output = _local_output(offload_dir / "jobs", relative, parse)
                if output is None and config.cargo_log_archive_dir:
                    output = _local_output(config.cargo_log_archive_dir, relative, parse)
            else:
                output = _remote_output(offload_dir, receipt, parse)
        if output is not None:
            result.update(output)
    return result


def _matches_cargo_args(recorded, requested: tuple[str, ...]) -> bool:
    if not isinstance(recorded, (list, tuple)):
        return False
    actual = tuple(recorded)
    if actual == requested:
        return True
    # pc-cargo.sh inserts this pair immediately after the debug test subcommand.
    if requested[:1] != ("test",) or actual != ("test", *_STACK_CONFIG, *requested[1:]):
        return False
    for index, arg in enumerate(requested[1:], 1):
        if arg == "--":
            break
        if arg == "--release" or "RUST_MIN_STACK" in arg:
            return False
        if arg == "--profile" and requested[index + 1:index + 2] not in (("dev",), ("test",)):
            return False
        if arg.startswith("--profile=") and arg not in ("--profile=dev", "--profile=test"):
            return False
    return True


def exact_test_batches(tests_by_target) -> list[tuple[str, ...]]:
    commands = []
    for target, names in tests_by_target.items():
        names = tuple(dict.fromkeys(names))
        for start in range(0, len(names), MAX_EXACT_TESTS_PER_BATCH):
            commands.append(("test", *target, *_EXACT_TEST_ARGS, *names[start:start + MAX_EXACT_TESTS_PER_BATCH]))
    return commands


def _exact_test_selection(args):
    """Recognize bounded Factory batches and legacy exact-name receipts."""
    if not isinstance(args, (list, tuple)):
        return None
    args = tuple(args)
    if args[:1] != ("test",) or "--" not in args:
        return None
    separator = args.index("--")
    if args[separator + 1:separator + 2] == (_BATCH_THREADS,):
        args = (*args[:separator + 1], *args[separator + 2:])
    if args[separator - 1:separator + 2] == _EXACT_TEST_ARGS:
        target, names = args[1:separator - 1], args[separator + 2:]
    elif (separator >= 3 and args[separator - 2:separator - 1] == _EXACT_TEST_ARGS[:1]
          and args[separator:] == _EXACT_TEST_ARGS[1:]):
        # Older receipts carry the singleton filter in Cargo's positional TESTNAME.
        target, names = args[1:separator - 2], args[separator - 1:separator]
    else:
        return None
    if not names or not all(isinstance(name, str) and _EXACT_TEST_NAME.fullmatch(name) for name in names):
        return None
    if target[:len(_STACK_CONFIG)] == _STACK_CONFIG:
        target = target[len(_STACK_CONFIG):]
    if target and (not all(isinstance(arg, str) for arg in target) or _test_target(("test", *target)) != target):
        return None
    return target, names


def cargo_check_overlaps(required: tuple[str, ...], recorded: tuple[str, ...]) -> bool:
    """Identify a completed job relevant to retrying an earlier review."""
    if _matches_cargo_args(recorded, required):
        return True
    expected, actual = _exact_test_selection(required), _exact_test_selection(recorded)
    return bool(expected and actual and expected[0] == actual[0] and not set(expected[1]).isdisjoint(actual[1]))


def _passing_test_names(result) -> set[str]:
    if (not isinstance(result, dict) or type(result.get("exit_code")) is not int or result["exit_code"] != 0
            or not isinstance(result.get("args"), (list, tuple)) or not result["args"] or result["args"][0] != "test"
            or not isinstance(result.get("tests"), list)):
        return set()
    names = {test["name"] for test in result["tests"] if isinstance(test, dict)
             and test.get("status") == "ok" and isinstance(test.get("name"), str) and test["name"].strip()}
    selection = _exact_test_selection(result["args"])
    if selection:
        return names.intersection(selection[1])
    if suite := _suite_test_selection(result["args"]):
        return {name for name in names if not suite[1] or any(word in name for word in suite[1])}
    return names


def missing_cargo_checks(required: tuple[tuple[str, ...], ...], results: list[dict]) -> list[tuple[str, ...]]:
    """Find missing command checks and repack uncovered exact names by target."""
    passed = {}
    for result in results:
        if (names := _passing_test_names(result)) and (selection := _exact_test_selection(result["args"])):
            target, selected = selection
            passed.setdefault(target, set()).update(names.intersection(selected))

    checks, tests = [], {}
    for args in required:
        if selection := _exact_test_selection(args):
            target, names = selection
            covered = passed.get(target, ())
            tests.setdefault(target, []).extend(name for name in names if name not in covered)
        elif not any(isinstance(result, dict) and _matches_cargo_args(result.get("args"), args)
                     and type(result.get("exit_code")) is int and result["exit_code"] == 0
                     and (args[0] != "test" or _passing_test_names(result)) for result in results):
            checks.append(args)
    return checks + exact_test_batches(tests)


def missing_test_cases(cases, results):
    passed = {name for result in results for name in _passing_test_names(result)}
    return sorted(set(cases) - passed)


def _test_targets(args):
    """Return the explicit harnesses selected for one package."""
    cargo = args[:args.index("--")] if "--" in args else args
    packages, targets = [], []
    for index, arg in enumerate(cargo[1:], 1):
        key, equal, value = arg.partition("=")
        following = cargo[index + 1:index + 2]
        if key in ("--workspace", "--all", "--exclude", "--all-targets", "--doc", "--tests", "--bins",
                   "--examples", "--benches", "--manifest-path"):
            return ()
        if key in ("-p", "--package", "--test", "--bin", "--example", "--bench"):
            value = value if equal else next(iter(following), "")
            if not re.fullmatch(r"[\w-]+", value):
                return ()
            if key in ("-p", "--package"):
                packages.append(value)
            else:
                targets.append((key, value))
        elif key == "--lib":
            targets.append((key,))
    if len(packages) != 1 or len(set(targets)) != len(targets):
        return ()
    return tuple(("-p", packages[0], *target) for target in targets)


def _test_target(args):
    targets = _test_targets(args)
    return targets[0] if len(targets) == 1 else None


def _suite_test_selection(args, *, multiple=False):
    """Accept selectors from single-harness runs with ordinary libtest filters."""
    args = tuple(args)
    if args[:1] != ("test",) or not all(isinstance(arg, str) for arg in args):
        return None
    if args[1:1 + len(_STACK_CONFIG)] == _STACK_CONFIG:
        args = (args[0], *args[1 + len(_STACK_CONFIG):])
    if any(not arg or any(char.isspace() for char in arg) for arg in args):
        return None
    separator = args.index("--") if "--" in args else len(args)
    options, filters = args[1:separator], args[separator + 1:]
    cargo = _SUITE_CARGO_ARGS.fullmatch(" ".join(options))
    if not cargo or not all(_EXACT_TEST_NAME.fullmatch(arg) or _SUITE_OUTPUT_ARG.fullmatch(arg) for arg in filters):
        return None
    targets = _test_targets(args[:separator])
    if targets and (multiple or len(targets) == 1):
        filters = tuple(arg for arg in filters if _EXACT_TEST_NAME.fullmatch(arg))
        return (targets if multiple else targets[0]), ((cargo["filter"],) if cargo["filter"] else ()) + filters
    return None


def suite_commands(requirements):
    if not isinstance(requirements, list) or not 0 < len(requirements) <= MAX_SUITE_REQUIREMENTS:
        raise ValueError(f"Specify 1–{MAX_SUITE_REQUIREMENTS} Cargo suite requirements")
    commands = []
    for suite in requirements:
        if (not isinstance(suite, dict) or not all(isinstance(suite.get(key), str)
                and re.fullmatch(_CARGO_NAME, suite[key]) for key in ("package", "harness"))):
            raise ValueError("Each Cargo suite needs a package and one harness")
        package, harness = suite["package"], suite["harness"]
        if harness == "lib":
            module = suite.get("module")
            if "module" in suite and (not isinstance(module, str) or not _MODULE_NAME.fullmatch(module)):
                raise ValueError("A library module must be an exact Cargo module path")
            if set(suite) - {"package", "harness", "module"}:
                raise ValueError("A library suite accepts only package, harness and optional module")
            target, filters = ("--lib",), (module + "::",) if module else ()
        else:
            if set(suite) != {"package", "harness"}:
                raise ValueError("Integration suites require the complete Cargo harness")
            target, filters = ("--test", harness), ()
        commands.append(("test", "-p", package, *target, "--no-fail-fast", "--", _BATCH_THREADS, *filters))
    if len(set(commands)) != len(commands):
        raise ValueError("Duplicate Cargo suite requirements")
    return tuple(sorted(commands))


def historical_suite_hints(receipts):
    hints = set()
    for receipt in receipts:
        if receipt.exit_code != 0:
            continue
        if selection := _suite_test_selection(receipt.args, multiple=True):
            hints.add(selection)
    return sorted(hints)


def suite_candidates(required, declared, sealed_specs, historical):
    targets = {exact[0] for args in required if (exact := _exact_test_selection(args)) and exact[0]}
    if declared is not None:
        targets.update(_test_target(args) for args in suite_commands(declared))
    for spec in sealed_specs:
        for line in spec.splitlines():
            if match := _SPEC_TEST_LINE.fullmatch(line.strip()):
                targets.update(_test_targets(("test", *match["options"].split())))
    for harnesses, _ in historical:
        targets.update(harnesses)
    if not 0 < len(targets) <= MAX_LISTED_HARNESSES:
        raise ValueError(f"Suite selection needs 1–{MAX_LISTED_HARNESSES} approved Cargo harnesses")
    return sorted(targets)


def suite_execution(requirements, cases, listings):
    """Check suite boundaries against pinned inventories and bind Chair cases to a harness."""
    suites = []
    for args in suite_commands(requirements):
        target, filters = _suite_test_selection(args)
        if target not in listings:
            raise ValueError(f"Suite has no approved Cargo listing: {shlex.join(args)}")
        inventory = listings[target]
        selected = inventory
        if filters:
            prefix = filters[0]
            selected = [name for name in inventory if prefix in name]
            if any(not name.startswith(prefix) for name in selected):
                raise ValueError(f"Library suite filter exceeds its module or test budget: {shlex.join(args)}")
        if target[-1] == "--lib" and len(selected) > MAX_LIBRARY_SUITE_TESTS:
            raise ValueError(f"Library suite exceeds the {MAX_LIBRARY_SUITE_TESTS}-test budget: {shlex.join(args)}")
        if not selected:
            raise ValueError(f"Empty Cargo suite: {shlex.join(args)}")
        suites.append({"args": list(args), "tests": len(selected)})
    cases_by_target = {}
    for case in sorted(set(cases)):
        owners = [target for target, names in listings.items() if case in names]
        if not _MODULE_NAME.fullmatch(case) or len(owners) != 1:
            raise ValueError(f"Chair case must belong to exactly one approved Cargo harness: {case}")
        target, = owners
        cases_by_target.setdefault(target, []).append(case)
    return {"suites": suites, "case_checks": [list(args) for args in exact_test_batches(cases_by_target)]}


def missing_suite_checks(suites, results):
    def passed(suite, result):
        counts = result.get("suite_counts")
        return (_matches_cargo_args(result.get("args"), tuple(suite["args"]))
                and type(result.get("exit_code")) is int and result["exit_code"] == 0
                and isinstance(counts, list) and len(counts) == 2
                and all(type(count) is int and count >= 0 for count in counts)
                and counts[0] > 0 and sum(counts) == suite["tests"])

    return [suite for suite in suites if not any(passed(suite, result) for result in results)]


def _sealed_test_target(spec_text: str) -> tuple[str, ...] | None:
    """Read a single package and harness from the sealed Cargo test line(s)."""
    targets = set()
    for line in spec_text.split("\n"):
        if not _SPEC_TEST_MENTION.search(line):
            continue
        match = _SPEC_TEST_LINE.fullmatch(line.removesuffix("\r").strip(" \t"))
        if match is None:
            return None
        options = tuple(match["options"].split())
        target = _test_target(("test", *options))
        if target is None or options.count("--no-fail-fast") > 1:
            return None
        targets.add(target)
    if len(targets) == 1:
        return targets.pop()
    return None


def _named_checks(cases, results, *, spec_text="", earlier_results=()):
    missing = missing_test_cases(cases, results)
    if not missing:
        return []
    if not all(_EXACT_TEST_NAME.fullmatch(case) for case in missing):
        raise ValueError("Execution findings require exact Cargo test names")
    targets = {}
    legacy_filter = False
    for result in (*results, *earlier_results):
        passed = set(cases) - set(missing_test_cases(cases, [result]))
        if passed and (target := _test_target(result["args"])):
            targets.setdefault(target, set()).update(case.rpartition("::")[0] for case in passed)
        elif any(_matches_cargo_args(result["args"], ("test", case, "--no-fail-fast", "--", "--exact"))
                 for case in passed):
            legacy_filter = True
    if not targets and not legacy_filter and (target := _sealed_test_target(spec_text)):
        # Carry forward only the selectors. The Chair's recorded names determine the batch.
        return exact_test_batches({target: missing})
    batches = {}
    for case in missing:
        owners = [target for target, modules in targets.items() if case.rpartition("::")[0] in modules]
        if not owners:
            if legacy_filter:
                # Reuse the old job's default target selection with one exact-name batch.
                owners = [()]
            elif len(targets) == 1:
                owners = list(targets)
        if len(owners) != 1:
            raise ValueError(f"Cannot identify a single Cargo test target for {case} from completed receipts "
                             "or an explicit package-and-harness command in the sealed spec")
        batches.setdefault(owners[0], []).append(case)
    return exact_test_batches(dict(sorted(batches.items())))


def _reports_closed_gate(log: Path) -> bool:
    with log.open(encoding="utf-8", errors="replace") as stream:
        return any(_GATE_MESSAGE.match(line) for line in stream)


def ensure_required_cargo_checks(
    config: FactoryConfig,
    checkout: Path,
    head: str,
    required: tuple[tuple[str, ...], ...],
    logs: Path,
    *, cases=(), spec_text: str = "", before_submit: Callable[[], None] | None = None,
    listing_targets=(), select_suites=None,
) -> list[dict]:
    """Collect source-bound results and run missing checks through the configured wrapper."""
    offload_dir = cargo_offload_dir(config)
    fingerprint = _capture_fingerprint(checkout)
    steps = sorted(((int(match[1]), bool(match[2]), path) for path in logs.glob("step-*.log")
                    if (match := _STEP_LOG.fullmatch(path.name))), reverse=True)
    # Older reviewers left overtime and refusal transcripts as ordinary step logs.
    blocked = next((path for _, marked, path in steps if marked or _reports_closed_gate(path)), None)
    after = blocked.stat().st_mtime if blocked else None
    runner = config.cargo_runner

    def run_wrapper(args, output):
        if before_submit is not None:
            before_submit()
        config.ensure_current_source()
        logs.mkdir(parents=True, exist_ok=True)
        try:
            with output.open("wb") as stream:
                # The configured runner owns test execution limits and cleanup.
                return subprocess.run([str(runner), *args], cwd=checkout, stdin=subprocess.DEVNULL,
                                      stdout=stream, stderr=subprocess.STDOUT, check=False).returncode
        except OSError as exc:
            raise ValueError(f"Cargo runner could not start {shlex.join(args)}: {exc}; log: {output}") from exc

    if blocked:
        if runner is None:
            raise CargoRunnerGateBlocked(f"Configure the gate-owning Cargo runner for recovery; failure log: {blocked}")
        output = logs / "gate-check.log"
        rc = run_wrapper(("--gate-check",), output)
        if rc:
            raise CargoRunnerGateBlocked(f"Cargo runner gate check refused recovery (exit {rc}); "
                                         f"failure log: {blocked}; gate requirements: {output}")
        if _capture_fingerprint(checkout) != fingerprint:
            raise ValueError(f"Cargo runner changed the pinned source during gate recovery; log: {output}")

    def matching():
        return {receipt.path: receipt for receipt in cargo_receipts(offload_dir, checkout, head, fingerprint=fingerprint,
                                                                  exact_head=bool(cases or blocked or select_suites))}

    def fresh(receipt):
        return after is None or (receipt.retained_at is not None and receipt.retained_at > after)

    receipts = matching()
    results, earlier_results, listings = [], [], {}
    listing_commands = {("test", *target, "--no-fail-fast", *_LIST_ARGS): target for target in listing_targets}
    for receipt in receipts.values():
        if receipt.args[-2:] == _LIST_ARGS:
            target = next((target for args, target in listing_commands.items()
                           if _matches_cargo_args(receipt.args, args)), None)
            if target and receipt.exit_code == 0 and fresh(receipt):
                names = _result(config, receipt, head, logs).get("listing")
                if names is not None and listings.setdefault(target, names) != names:
                    raise ValueError(f"Conflicting pinned Cargo listings for {shlex.join(target)}")
            continue
        (results if fresh(receipt) else earlier_results).append(_result(config, receipt, head, logs, suites=bool(select_suites)))

    step = steps[0][0] if steps else 0

    def submit(args):
        nonlocal runner, receipts, step
        step += 1
        if (selection := _exact_test_selection(args)) and len(selection[1]) > 1:
            separator = args.index("--")
            args = (*args[:separator + 1], _BATCH_THREADS, *args[separator + 1:])
        command = shlex.join(("cargo", *args))
        if select_suites and runner is None:
            raise ValueError(f"Configure the gate-owning Cargo runner to execute {command}")
        if runner is None:
            fallback = checkout / "dev" / "scripts" / "cargo-offload.sh"
            if fallback.is_file():
                runner = fallback
        if runner is None:
            raise ValueError(f"Configure cargo_runner to execute {command}")
        output = logs / f"step-{step}.log"
        for attempt in range(3):
            rc = run_wrapper(args, output)
            if rc and (rc in (4, 124) or _reports_closed_gate(output)):
                output = output.rename(logs / f"step-{step}-gate.log")
                failure = "overtime" if rc == 124 else "failure gate closed"
                raise CargoRunnerGateBlocked(f"Cargo runner {failure} during {command} (exit {rc}); log: {output}")
            if rc == 70 and attempt < 2:
                time.sleep(10)
                continue
            break
        if rc:
            raise ValueError(f"Cargo runner failed {command} (exit {rc}); log: {output}")
        if _capture_fingerprint(checkout) != fingerprint:
            raise ValueError(f"Cargo runner changed the pinned source during {command}; log: {output}")
        refreshed = matching()
        resolved_checkout = checkout.resolve()
        submitted = [receipt for path, receipt in refreshed.items() if path not in receipts
                     and receipt.checkout and Path(receipt.checkout).resolve() == resolved_checkout
                     and fresh(receipt)
                     and _matches_cargo_args(receipt.args, args) and receipt.exit_code == 0]
        if len(submitted) != 1:
            raise ValueError(f"Cargo runner did not produce a unique source-matched receipt for {command}; log: {output}")
        receipt = submitted[0]
        bound_log = output.rename(logs / f"{receipt.job}.log")
        evidence = _result(config, receipt, head, logs, suites=bool(select_suites))
        receipts = refreshed
        return evidence, bound_log

    def run_checks(commands):
        for args in commands:
            evidence, bound_log = submit(args)
            if missing_cargo_checks((args,), [evidence]):
                names = _exact_test_selection(args)
                label = repr(names[1]) if names else "any named tests"
                raise ValueError(f"Cargo runner did not produce passing results for {label} in "
                                 f"{shlex.join(args)}; log: {bound_log}")
            results.append(evidence)

    if select_suites:
        for args, target in listing_commands.items():
            if target not in listings:
                evidence, bound_log = submit(args)
                if "listing" not in evidence:
                    raise ValueError(f"Cargo runner produced no complete listing for {shlex.join(target)}; log: {bound_log}")
                listings[target] = evidence["listing"]
        execution = select_suites(listings)
        run_checks(missing_cargo_checks(required, results))
        for suite in missing_suite_checks(execution["suites"], results):
            args = tuple(suite["args"])
            evidence, bound_log = submit(args)
            if missing_suite_checks([suite], [evidence]):
                raise ValueError(f"Cargo runner did not complete the nonempty listed suite {shlex.join(args)}; log: {bound_log}")
            results.append(evidence)
        run_checks(missing_cargo_checks(tuple(map(tuple, execution["case_checks"])), results))
    else:
        run_checks(missing_cargo_checks(required, results))
        run_checks(_named_checks(cases, results, spec_text=spec_text, earlier_results=earlier_results))
    if missing := missing_test_cases(cases, results):
        raise ValueError(f"Missing named passing tests: {missing}")
    return sorted(results, key=lambda result: result["job"])
