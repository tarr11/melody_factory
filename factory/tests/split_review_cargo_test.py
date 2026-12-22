from io import StringIO
from pathlib import Path
from subprocess import CompletedProcess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from factory.config import FactoryConfig
from factory.split_review_cargo import (
    CargoRunnerGateBlocked, MAX_SUITE_REQUIREMENTS, WORKSPACE_CHECK, _matches_cargo_args, _named_checks, _parse_results,
    _parse_listing, _test_output, ensure_required_cargo_checks, missing_cargo_checks, missing_suite_checks,
    suite_commands, suite_execution,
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
