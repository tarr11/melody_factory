from io import StringIO
import unittest

from factory.split_review_cargo import _parse_results, missing_cargo_checks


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


class SplitReviewCargoResultTests(unittest.TestCase):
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
