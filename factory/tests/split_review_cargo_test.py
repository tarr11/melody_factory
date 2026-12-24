from io import StringIO
import json
from pathlib import Path
import subprocess
from subprocess import CompletedProcess
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

from factory.config import FactoryConfig
from factory.split_review_cargo import (
    CargoRunnerGateBlocked, MAX_LISTED_HARNESSES, MAX_SUITE_REQUIREMENTS, WORKSPACE_CHECK, _capture_fingerprint,
    _matches_cargo_args, _named_checks, _parse_results,
    _parse_listing, _test_output, ensure_required_cargo_checks, missing_cargo_checks, missing_suite_checks,
    missing_test_cases, sealed_test_profile, spec_harnesses, suite_candidates, suite_commands, suite_execution,
)


TARGET = ("-p", "compiler", "--lib")
LOAD_REFUSAL = ("unavailable", "diagnostics", "refused:load/parse")
OVERLAY_REFUSAL = ("example.overlay", "diagnostics", "refused:finalize/materialize")
CURRENT = ("example", "current", "success")
HISTORICAL = ("example", "historical:Some(0)", "success")
EXTENSION = ("example", "extension-inspection", "success")
NATIVE = ("example", "native-inputs", "success")
EXTENSION_REFUSAL = ("example", "extension-inspection", "refused:compile/complete")
# Preserve the six observed sequences of summary lines with shortened test names.
SHAPES = {
    "diagnostics::lazy_source": (OVERLAY_REFUSAL, LOAD_REFUSAL),
    "diagnostics::unsaved_location": (OVERLAY_REFUSAL,),
    "diagnostics::dependency_span": (("example.app", "diagnostics", "refused:finalize/materialize"),),
    "diagnostics::missing_resource": (LOAD_REFUSAL, LOAD_REFUSAL),
    "identity::source_correspondence": (CURRENT, EXTENSION, ("example", "native-inputs", "refused:finalize/materialize")),
    "inspection::schedule_history": (
        CURRENT, CURRENT, HISTORICAL, CURRENT, EXTENSION, HISTORICAL, NATIVE, EXTENSION, NATIVE,
        EXTENSION_REFUSAL, EXTENSION, NATIVE, EXTENSION_REFUSAL, EXTENSION, NATIVE, EXTENSION,
        ("unavailable", "historical:Some(0)", "refused:load/parse"),
    ),
}


def interrupted(name, summaries, status="ok\n"):
    lines = "".join(
        f'score-compile-summary invocation=123:{index} package="{package}" role="{role}" '
        f'outcome={outcome} total=1.000ms load/parse=1.000ms compile/complete=skipped finalize/materialize=skipped '
        'sampled_peak_process_rss_bytes=4096 process_high_water_rss_bytes=4096\n'
        for index, (package, role, outcome) in enumerate(summaries, 1)
    )
    return f"test {name} ... {lines}{status}"


def command(*names, target=TARGET):
    return ("test", *target, "--no-fail-fast", "--", "--exact", *names)


def evidence(args, log, exit_code=0):
    return {"args": args, "exit_code": exit_code, "tests": _parse_results(StringIO(log))}


class SplitReviewCargoTargetTests(unittest.TestCase):
    def test_sealed_selectors_are_used_with_only_the_recorded_cases(self):
        cases = ("unit::second", "unit::first")
        for spec, target in (
            ("Run cargo test -p compiler --lib", TARGET),
            ("- Run `cargo test --lib --package=compiler -- unit::filter another_filter`", TARGET),
            ("Run cargo test --no-fail-fast --test probes --package compiler -- r510258_",
             ("-p", "compiler", "--test", "probes")),
            ("Validation: focused cargo test -p compiler --lib --profile test-opt --no-fail-fast -- unit::filter via pc_cargo plus scorefmt and check-code-quality.py.",
             TARGET),
            ("- Run `cargo test -p compiler --lib -- unit::filter` via pc_cargo plus scorefmt.",
             TARGET),
        ):
            with self.subTest(spec=spec):
                self.assertEqual(_named_checks(cases, [], spec_text=spec), [command(*sorted(cases), target=target)])
                self.assertEqual(_named_checks((), [], spec_text=spec), [])

    def test_rejects_ambiguous_targets_unsupported_arguments_and_shell_syntax(self):
        for spec in (
            "cargo test -p compiler",
            "cargo test --lib",
            "cargo test -p compiler -p other --lib",
            "cargo test -p compiler --test probes --lib",
            "Run cargo test -p compiler --lib\nRun cargo test -p other --lib",
            "Run cargo test -p compiler --lib\nRun cargo test -p compiler --test probes",
            "cargo test --workspace -p compiler --lib",
            "cargo test -p compiler --lib --manifest-path elsewhere/Cargo.toml",
            "cargo test -p compiler --lib --no-fail-fast --no-fail-fast",
            "cargo test -p compiler --lib filter",
            "cargo test -p compiler --lib -- filter --ignored",
            "cargo test -p compiler --lib -- filter*",
            "cargo test -p compiler --lib -- $FILTER",
            "cargo test -p compiler --lib -- filter; other-command",
            "cargo test -p compiler --lib -- filter > output",
            "cargo test -p compiler --lib -- filter | other-command",
            "Run `cargo test -p compiler --lib` && other-command",
            "other-command && cargo test -p compiler --lib",
            "Validation: focused cargo test -p compiler --lib -- unit::filter via pc_cargo --ignored",
            "Validation: focused cargo test -p compiler --lib -- unit::filter via pc_cargo; other-command",
            "cargo test --package=--lib --lib",
        ):
            with self.subTest(spec=spec), self.assertRaisesRegex(ValueError, "single Cargo test target"):
                _named_checks(("unit::first",), [], spec_text=spec)

    def test_sealed_target_cannot_resolve_conflicting_receipts_or_run_argument_like_cases(self):
        spec = "Run cargo test -p compiler --lib"
        results = [evidence(command("unit::first", target=("-p", package, "--lib")), "test unit::first ... ok\n")
                   for package in ("compiler", "other")]
        with self.assertRaisesRegex(ValueError, "single Cargo test target"):
            _named_checks(("unit::first", "unit::second"), results, spec_text=spec)
        with self.assertRaisesRegex(ValueError, "exact Cargo test names"):
            _named_checks(("--ignored",), [], spec_text=spec)


class SplitReviewCargoResultTests(unittest.TestCase):
    def test_suite_receipts_require_nonempty_successful_completion_of_the_listed_selection(self):
        suites = [{"package": "compiler", "harness": "lib", "module": "codec"}]
        execution = suite_execution(suites, ("other::case",), {TARGET: ["codec::one", "codec::two", "other::case"]})
        self.assertEqual(execution["case_checks"], [list(command("other::case"))])
        suite, = execution["suites"]
        log = ("test codec::one ... subprocess status\nok\ntest codec::two ... ignored\n"
               "test result: ok. 1 passed; 0 failed; 1 ignored; 0 measured; 1 filtered out; finished in 0.01s\n")
        result = {"args": suite["args"], "exit_code": 0, **_test_output(StringIO(log))}
        self.assertEqual(result["tests"], [{"name": "codec::two", "status": "ignored"}])
        self.assertEqual(missing_suite_checks([suite], [result]), [])
        for bad in ({**result, "suite_counts": [0, 2]}, {**result, "suite_counts": [0, 0]},
                    {**result, "suite_counts": [1, 0]}, {**result, "suite_counts": None},
                    {**result, "exit_code": 5}, {**result, "args": command("codec::one", "codec::two")}):
            with self.subTest(bad=bad):
                self.assertEqual(missing_suite_checks([suite], [bad]), [suite])

    def test_suite_selection_rejects_empty_broad_and_ambiguous_filters(self):
        suite = {"package": "compiler", "harness": "lib", "module": "codec"}
        for names in (("other::ignored",), ("codec::case", "other_codec::case"),
                      tuple(f"codec::case_{i}" for i in range(665))):
            with self.subTest(count=len(names)), self.assertRaisesRegex(ValueError, "Empty|budget"):
                suite_execution([suite], (), {TARGET: names})
        with self.assertRaisesRegex(ValueError, "exact Cargo module path"):
            suite_commands([{**suite, "module": ""}])
        with self.assertRaisesRegex(ValueError, "complete Cargo harness"):
            suite_commands([{**suite, "harness": "integration"}])
        for log in ("codec::case: test\n", "codec::case: test\n2 tests, 0 benchmarks\n",
                    "codec::case: test\ncodec::case: test\n2 tests, 0 benchmarks\n"):
            self.assertIsNone(_parse_listing(StringIO(log)))

    def test_complete_library_suites_handle_overlapping_namespaces_and_enforce_inventory_bound(self):
        library = {"package": "compiler", "harness": "lib"}
        command = ("test", *TARGET, "--no-fail-fast", "--", "--test-threads=3")
        for count in (1, 27, 59, 128):
            with self.subTest(count=count):
                names = [f"tests::case_{i}" if i % 2 else f"module::tests::case_{i}" for i in range(count)]
                suite, = suite_execution([library], (), {TARGET: names})["suites"]
                self.assertEqual(suite, {"args": list(command), "tests": count})
        with self.assertRaisesRegex(ValueError, "Empty Cargo suite"):
            suite_execution([library], (), {TARGET: []})
        oversized = [f"tests::case_{i}" for i in range(128)] + ["elsewhere::case"]
        with self.assertRaisesRegex(ValueError, "128-test budget"):
            suite_execution([library], (), {TARGET: oversized})
        suite, = suite_execution([{**library, "module": "tests"}], (), {TARGET: oversized})["suites"]
        self.assertEqual(suite, {"args": [*command, "tests::"], "tests": 128})

    def test_slow_library_suite_passes_only_when_every_disjoint_job_passes(self):
        module = {"package": "compiler", "harness": "lib", "module": "codec"}
        names = [f"codec::case_{i}" for i in range(10)]
        slow = suite_commands([module])
        suite, = suite_execution([module], (), {TARGET: names}, slow)["suites"]
        jobs = suite["jobs"]
        self.assertEqual([job["tests"] for job in jobs], [4, 4, 2])
        self.assertEqual([name for job in jobs for name in job["args"][job["args"].index("--exact") + 1:]], names)
        results = [{"args": job["args"], "exit_code": 0, "suite_counts": [job["tests"], 0]} for job in jobs]
        self.assertEqual(missing_suite_checks([suite], results), [])
        # An all-ignored job is complete, but a suite in which nothing passed is not.
        ignored = [{**result, "suite_counts": [0, job["tests"]]} for job, result in zip(jobs, results)]
        self.assertEqual(missing_suite_checks([suite], [results[0], *ignored[1:]]), [])
        self.assertEqual(missing_suite_checks([suite], ignored), [suite])
        for bad in (results[1:], [{**results[0], "exit_code": 101}, *results[1:]],
                    [{**results[0], "suite_counts": [3, 0]}, *results[1:]],
                    [{**results[0], "suite_counts": None}, *results[1:]]):
            with self.subTest(bad=bad[0]):
                self.assertEqual(missing_suite_checks([suite], bad), [suite])
        overlapping = {**suite, "jobs": [jobs[0], jobs[0], jobs[2]]}
        self.assertEqual(missing_suite_checks([overlapping], results), [overlapping])

        inventory = {TARGET: [*names, "other::case"]}
        complete, = suite_execution([{"package": "compiler", "harness": "lib"}], (), inventory, slow)["suites"]
        self.assertEqual(sum(job["tests"] for job in complete["jobs"]), 11)
        other, = suite_execution([{**module, "module": "other"}], (), inventory, slow)["suites"]
        self.assertNotIn("jobs", other)

    def test_sibling_harnesses_count_toward_the_same_suite_limit(self):
        requirements = [{"package": "compiler", "harness": f"check_{i}"} for i in range(MAX_SUITE_REQUIREMENTS)]
        listings = {("-p", "compiler", "--test", suite["harness"]): ["tests::case"] for suite in requirements}
        self.assertEqual(len(suite_execution(requirements, (), listings)["suites"]), MAX_SUITE_REQUIREMENTS)
        with self.assertRaisesRegex(ValueError, "1–16 Cargo suite requirements"):
            suite_execution([*requirements, {"package": "compiler", "harness": "lib"}], (), listings)
        with self.assertRaisesRegex(ValueError, "exactly one approved Cargo harness"):
            suite_execution(requirements, ("tests::case",), listings)

    def test_bounded_batch_receipt_binds_threads_and_exact_names(self):
        names = ("unit::one", "unit::two")
        bounded = ("test", *TARGET, "--no-fail-fast", "--", "--test-threads=3", "--exact", *names)
        log = "test unit::one ... ok\ntest unit::two ... ok\n"
        self.assertEqual(missing_cargo_checks((command(*names),), [evidence(bounded, log)]), [])
        self.assertTrue(_matches_cargo_args(bounded, bounded))
        for other in (command(*names), (*bounded[:-1], "unit::three"),
                      (*bounded[:6], "--test-threads=1", *bounded[7:])):
            with self.subTest(args=other):
                self.assertFalse(_matches_cargo_args(other, bounded))

    def test_observed_summaries_in_singleton_receipts(self):
        for name, summaries in SHAPES.items():
            with self.subTest(name=name):
                required = (command(name),)
                legacy = ("test", *TARGET, "--no-fail-fast", name, "--", "--exact")
                log = f"running 1 test\n{interrupted(name, summaries)}\ntest result: ok. 1 passed\n"
                self.assertEqual(missing_cargo_checks(required, [evidence(legacy, log)]), [])
                self.assertEqual(missing_cargo_checks(required, [evidence(required[0], log)]), [])

    def test_mixed_batch_credits_all_31_exact_names(self):
        rows = {f"plain::case_{i}": f"test plain::case_{i} ... ok\n" for i in range(25)}
        for index, (name, summaries) in enumerate(SHAPES.items()):
            rows[f"plain::case_{index}"] += interrupted(name, summaries)
        args = command(*rows, *SHAPES)
        self.assertEqual(missing_cargo_checks((args,), [evidence(args, "".join(rows.values()))]), [])

    def test_incomplete_or_nonpassing_rows_leave_only_the_exact_name_missing(self):
        other = "plain::passing"
        for name, summaries in SHAPES.items():
            args = command(other, name)
            prefix = interrupted(name, summaries, "")
            negatives = {
                "truncated": prefix,
                "partial status": prefix + "o\n",
                "ignored": prefix + "ignored, reason\n",
                "failed": prefix + "FAILED\n",
                "status inside summary": prefix.rstrip("\n") + " ... ok\n",
                "past test-run boundary": prefix + "test result: ok. 1 passed\nok\n",
                "after unknown output": prefix + "unexpected output\nok\n",
                "after a complete named result": prefix + "test unrelated::case ... ok\nok\n",
                "overlapping starts": interrupted("other::unfinished", summaries, "") + prefix + "ok\n",
                "different exact name": interrupted(name + "_longer", summaries),
                "duplicate name": prefix + f"ok\ntest {name} ... FAILED\n",
            }
            for reason, bad in negatives.items():
                with self.subTest(name=name, reason=reason):
                    self.assertEqual(missing_cargo_checks((args,), [evidence(args, bad + f"test {other} ... ok\n")]),
                                     [command(name)])
                    single = command(name)
                    self.assertEqual(missing_cargo_checks((single,), [evidence(single, bad)]), [single])

    def test_explicit_pass_still_requires_matching_target_selection_and_exit_code(self):
        name, summaries = next(iter(SHAPES.items()))
        required = (command(name),)
        log = interrupted(name, summaries)
        for args, code in (
            (command(name, target=("-p", "different", "--lib")), 0),
            (command(name, target=("-p", "compiler", "--test", "integration")), 0),
            (command("other::name"), 0),
            (("test", *TARGET, "--no-fail-fast", "other::name", "--", "--exact"), 0),
            (("test", *TARGET, "--no-fail-fast", name, "--", "--exact", "--ignored"), 0),
            (command(name), 1),
        ):
            with self.subTest(args=args, code=code):
                self.assertEqual(missing_cargo_checks(required, [evidence(args, log, code)]), list(required))

    def test_bare_status_needs_an_uninterrupted_association(self):
        name = "compiler::case"
        args = command(name)
        split = interrupted(name, (LOAD_REFUSAL,)).replace(" ... score-", " ...\nscore-")
        self.assertEqual(missing_cargo_checks((args,), [evidence(args, split)]), [])
        for log in ("ok\n", f"test {name} ...\nok\n", f"test {name} ...\n\nok\n"):
            self.assertEqual(missing_cargo_checks((args,), [evidence(args, log)]), [args])


class SplitReviewHarnessOwnershipTests(unittest.TestCase):
    """An ordinary split whose sealed spec names its package, filters and profile only in prose."""

    SPEC = "Acceptance: Focused validation in compiler (checked, roles --profile test-opt) and scorefmt pass.\n"
    CASES = ("roles::accept", "roles::refuse")
    LIB = ("--profile", "test-opt", "-p", "compiler", "--lib")
    PROBES = ("--profile", "test-opt", "-p", "compiler", "--test", "probes")

    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.checkout, self.logs = root / "checkout", root / "logs"
        self.write("Cargo.toml", '[workspace]\nmembers = ["crates/*"]\n')
        self.write("crates/compiler/Cargo.toml", '[package]\nname = "compiler"\n'
                   '[[test]]\nname = "custom"\npath = "tests/custom.rs"\nharness = false\n')
        self.write("crates/compiler/tests/custom.rs", "fn main() {}\n")
        self.write("crates/compiler/tests/probes.rs", "\n")
        self.write("crates/unnamed/Cargo.toml", '[package]\nname = "compiler-unnamed"\n')
        for crate in ("compiler", "unnamed"):
            self.write(f"crates/{crate}/src/lib.rs", "\n")
        for args in (("init", "-q"), ("add", "."), ("-c", "user.name=Test", "-c", "user.email=test@example.com",
                                                  "commit", "-qm", "workspace")):
            self.git(*args)
        self.head = self.git("rev-parse", "HEAD")
        self.config = FactoryConfig(state_db_path=root / "state.db", worktrees_root=root / "worktrees",
                                    score_gaps_dir=root / "gaps", repo_root=self.checkout,
                                    cargo_runner=root / "pc-cargo.sh", cargo_offload_dir=root / "offload")
        self.tests = {self.LIB: [*self.CASES, "checked::roles"], self.PROBES: ["probe::case"]}
        self.commands, self.recorded = [], []

    def write(self, name, text):
        path = self.checkout / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def git(self, *args):
        return subprocess.check_output(["git", "-C", str(self.checkout), *args], text=True).strip()

    def receipt(self, job, args):
        path = self.config.cargo_offload_dir / "requests" / "caller" / job / "request.json"
        path.parent.mkdir(parents=True)
        fingerprint = _capture_fingerprint(self.checkout)
        path.write_text(json.dumps({
            "phase": "terminal", "job": job, "head": self.head, "args": list(args), "result": 0,
            "fingerprint": fingerprint, "repo": str(self.checkout),
            "receipt": {"cleanup": "finished", "status_code": 0, "evidence": {"retained_at": time.time()},
                        "result": {"code": 0, "outcome": "completed", "incomplete": False},
                        "submission": {"capture": job, "head": self.head, "args": list(args),
                                       "fingerprint": fingerprint}},
        }))

    def collect(self, spec=SPEC, **options):
        run = subprocess.run

        def submit(argv, **kwargs):
            if argv[0] != str(self.config.cargo_runner):
                return run(argv, **kwargs)
            args = tuple(argv[1:])
            self.commands.append(args)
            self.receipt(f"job-{len(self.commands)}", args)
            names = self.tests[args[1:args.index("--no-fail-fast")]]
            if args[-1] == "--list":
                log = "".join(f"{name}: test\n" for name in names) + f"\n{len(names)} tests, 0 benchmarks\n"
            else:
                names = args[args.index("--exact") + 1:] if "--exact" in args else names
                log = ("".join(f"test {name} ... ok\n" for name in names)
                       + f"test result: ok. {len(names)} passed; 0 failed; 0 ignored; 0 measured; 0 filtered out\n")
            kwargs["stdout"].write(log.encode())
            return CompletedProcess(argv, 0)

        with patch("factory.split_review_cargo.subprocess.run", side_effect=submit):
            return ensure_required_cargo_checks(self.config, self.checkout, self.head, (), self.logs, cases=self.CASES,
                                                spec_text=spec, record_listings=self.recorded.append, **options)

    def listings(self):
        return [("test", *target, "--no-fail-fast", "--", "--list") for target in (self.LIB, self.PROBES)]

    def test_prose_only_spec_runs_the_cases_in_the_one_library_harness_that_lists_them(self):
        results = self.collect()
        batch = ("test", *self.LIB, "--no-fail-fast", "--", "--test-threads=3", "--exact", *self.CASES)
        self.assertEqual(self.commands, [*self.listings(), batch])
        self.assertEqual([tuple(result["args"]) for result in results], [batch])
        self.assertEqual(missing_test_cases(self.CASES, results, "test-opt"), [])
        # A restarted review reuses every receipt and still hands its reviewers the listings.
        self.assertEqual(self.collect(), results)
        self.assertEqual(self.commands, [*self.listings(), batch])
        self.assertEqual(self.recorded, [{target: sorted(names) for target, names in self.tests.items()}] * 2)

    def assert_refused_after_listing(self):
        with self.assertRaisesRegex(ValueError, "exactly one approved Cargo harness: roles::refuse"):
            self.collect()
        self.assertEqual(self.commands, self.listings())
        self.assertEqual(self.recorded, [])

    def test_a_case_listed_in_two_harnesses_is_refused_before_any_test_runs(self):
        self.tests[self.PROBES].append("roles::refuse")
        self.assert_refused_after_listing()

    def test_a_case_listed_in_no_harness_is_refused_before_any_test_runs(self):
        self.tests[self.LIB].remove("roles::refuse")
        self.assert_refused_after_listing()

    def test_harnesses_follow_the_pinned_manifest(self):
        self.write("crates/compiler/tests/nested/main.rs", "\n")
        library, nested, probes = (("-p", "compiler", *target) for target in
                                   (("--lib",), ("--test", "nested"), ("--test", "probes")))
        self.assertEqual(spec_harnesses(self.checkout, self.SPEC), [library, nested, probes])
        manifest = ('[package]\nname = "compiler"\nautotests = false\n[[test]]\nname = "probes"\n'
                    '[[test]]\nname = "gated"\nrequired-features = ["slow"]\n')
        self.write("crates/compiler/Cargo.toml", manifest)
        self.assertEqual(spec_harnesses(self.checkout, self.SPEC), [library, probes])
        self.write("Cargo.toml", '[workspace]\nmembers = ["crates/*"]\nexclude = ["crates/compiler"]\n')
        self.assertEqual(spec_harnesses(self.checkout, self.SPEC), [])

    def test_only_plainly_named_workspace_packages_within_the_limit_are_listed(self):
        for spec in ("Verify the compilers.\n", "Edit crates/compiler/src/lib.rs.\n", "Edit compiler.rs.\n",
                     "Verify absent-package.\n"):
            with self.subTest(spec=spec), self.assertRaisesRegex(ValueError, "single Cargo test target"):
                self.collect(spec)
        self.assertEqual(spec_harnesses(self.checkout, self.SPEC),
                         [("-p", "compiler", "--lib"), ("-p", "compiler", "--test", "probes")])
        for index in range(MAX_LISTED_HARNESSES):
            self.write(f"crates/compiler/tests/extra_{index}.rs", "\n")
        with self.assertRaisesRegex(ValueError, f"over the limit of {MAX_LISTED_HARNESSES}"):
            self.collect()
        self.assertEqual(self.commands, [])

    def test_malformed_or_conflicting_cargo_test_lines_are_not_replaced_by_listings(self):
        for line in ("Run cargo test -p compiler", "Run cargo test -p compiler --lib\nRun cargo test -p other --lib",
                     "Run cargo test -p compiler --lib --profile release --profile test-opt"):
            with self.subTest(line=line), self.assertRaises(ValueError):
                self.collect(self.SPEC + line)
        self.assertEqual(self.commands, [])

    def test_generic_backticked_cargo_test_mention_falls_back_to_spec_harnesses(self):
        spec = (
            "- Run focused `cargo test --no-fail-fast` via `python3 -B -m factory.pc_cargo` "
            "on `compiler` (`roles`, `--profile test-opt`), each under 15 minutes.\n"
        )
        results = self.collect(spec)
        batch = ("test", *self.LIB, "--no-fail-fast", "--", "--test-threads=3", "--exact", *self.CASES)
        self.assertEqual(self.commands, [*self.listings(), batch])
        self.assertEqual([tuple(result["args"]) for result in results], [batch])

    def test_validation_line_with_trailing_prose_selects_single_target_without_listing(self):
        spec = (
            "Validation: focused cargo test -p compiler --lib --profile test-opt --no-fail-fast "
            "-- roles via pc_cargo plus scorefmt and check-code-quality.py.\n"
        )
        results = self.collect(spec)
        batch = ("test", *self.LIB, "--no-fail-fast", "--", "--test-threads=3", "--exact", *self.CASES)
        self.assertEqual(self.commands, [batch])
        self.assertEqual([tuple(result["args"]) for result in results], [batch])

    def test_a_default_profile_receipt_cannot_satisfy_a_required_profile(self):
        self.logs.mkdir()
        for job, target in (("default", TARGET), ("optimized", self.LIB)):
            args = command(*self.CASES, target=target)
            self.receipt(job, args)
            (self.logs / f"{job}.log").write_text("".join(f"test {name} ... ok\n" for name in self.CASES))
            result = evidence(args, (self.logs / f"{job}.log").read_text())
            self.assertEqual(missing_test_cases(self.CASES, [result]), [])
            self.assertEqual(missing_test_cases(self.CASES, [result], "test-opt"),
                             list(self.CASES) if job == "default" else [])
            self.assertEqual(missing_cargo_checks((command(*self.CASES, target=self.LIB),), [result]),
                             [command(*self.CASES, target=self.LIB)] if job == "default" else [])
            if job == "default":
                # The default run still shows which harness owns the cases. Only their results must be fresh.
                self.assertEqual(_named_checks(self.CASES, [result], spec_text=self.SPEC, profile="test-opt"),
                                 [command(*self.CASES, target=self.LIB)])
        self.collect()
        self.assertEqual(self.commands, [])

    def test_only_allowlisted_profiles_are_carried_from_the_spec(self):
        for spec, profile in (
            ("", ""), (self.SPEC, "test-opt"), ("Use --profile=test-opt.", "test-opt"), ("--profile\ntest-opt", "test-opt"),
            ("Build with `cargo build --profile wasm-artifact`; bench --profile-time 5", ""),
        ):
            with self.subTest(spec=spec):
                self.assertEqual(sealed_test_profile(spec), profile)
        for value in ("release", "$PROFILE", "<name>", "--config", "test-opt or --profile dev", "test-opt-custom"):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "one supported Cargo test profile"):
                self.collect(f"Validate compiler with --profile {value}")
        self.assertEqual(self.commands, [])
        line = "Run `cargo test -p compiler --lib --profile test-opt -- roles`"
        self.assertEqual(_named_checks(self.CASES, [], spec_text=line, profile=sealed_test_profile(line)),
                         [command(*self.CASES, target=self.LIB)])

    def test_flat_plans_keep_their_own_harnesses_and_profile(self):
        self.assertEqual(suite_candidates((command("roles::accept"),), None,
                                          [self.SPEC, "Run cargo test -p other --lib --profile test-opt"], []), [TARGET])
        self.tests = {TARGET: list(self.CASES)}
        self.collect("Validate compiler with --profile release", listing_targets=[TARGET], select_suites=lambda listings:
                     suite_execution([{"package": "compiler", "harness": "lib"}], self.CASES, listings))
        self.assertEqual(self.commands, [("test", *TARGET, "--no-fail-fast", "--", *tail)
                                         for tail in (("--list",), ("--test-threads=3",),
                                                      ("--test-threads=3", "--exact", *self.CASES))])
        self.assertEqual(self.recorded, [])


class SplitReviewCargoGateTests(unittest.TestCase):
    def test_closed_gate_refusal_is_held_across_invocations_including_legacy_logs(self):
        for legacy in (False, True):
            with self.subTest(legacy=legacy), TemporaryDirectory() as tmp:
                root = Path(tmp)
                checkout = root / "checkout"
                checkout.mkdir()
                logs = root / "logs"
                logs.mkdir()
                config = FactoryConfig(state_db_path=root / "state.db", worktrees_root=root / "worktrees",
                                       score_gaps_dir=root / "gaps", repo_root=checkout,
                                       cargo_runner=root / "pc-cargo.sh", cargo_offload_dir=root / "offload")
                if legacy:
                    (logs / "step-1.log").write_text("pc-cargo: FAILURE GATE CLOSED for review. A long run failed:\n"
                                                     "  kind: overtime\n")
                calls = []

                def refuse(argv, **kwargs):
                    calls.append(tuple(argv[1:]))
                    return CompletedProcess(argv, 4)

                with (patch("factory.split_review_cargo.cargo_receipts", return_value=()),
                      patch("factory.split_review_cargo.subprocess.run", side_effect=refuse)):
                    for _ in range(2):
                        with self.assertRaises(CargoRunnerGateBlocked):
                            ensure_required_cargo_checks(config, checkout, "head", (WORKSPACE_CHECK,), logs)

                self.assertEqual(calls, [("--gate-check",), ("--gate-check",)] if legacy else
                                 [WORKSPACE_CHECK, ("--gate-check",)])
