"""Part-scoped review and bounded Chair feedback onto reviewer arms (synthetic data only)."""

from contextlib import closing, nullcontext
import json
from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import patch

from factory.config import FactoryConfig, PoolConfig
from factory.retrospective_split import execute_split_item
from factory.reviewer import _review_parts, review_completed_run
from factory.spec import validate_acceptance_spec
from factory.state import FactoryStore
from factory.tests.review_coverage_test import RECEIPT_RE, _long_candidate, attest_patch

PART_RE = re.compile(r"Raw patch part (\d+),")
AUDIT_PROBES = ("cfg exclusions", "glob exports", "precise-capture")
SCOPE_RULE = "Review only the changes present in this assigned raw patch part"
ARM = ("primary", "synthetic-model", "synthetic-model", "high", ("unused",))
CAP, PART = 800, 400


class _RecordingRouter:
    def __init__(self):
        self.graded = []

    def record_outcome(self, key, *, clean_land, zero_penalty=False, **_):
        if not zero_penalty:
            self.graded.append((key, clean_land))


def _upheld(*findings):
    return dict(upheld=[dict(finding=text, directive="Fix the counter") for text in findings])


def _overruled(*findings):
    return [dict(topic="elsewhere", finding=text, why_out_of_bounds="Not this item") for text in findings]


class ReviewPartScopeTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo, self.base, self.head, self.diff = _long_candidate(self.root)
        self.parts = len(list(_review_parts(self.diff, PART)))

    def _review(self, cfg, store, item, **kwargs):
        return review_completed_run(
            config=cfg, store=store, run_id="run", item=store.get_item(item), base_sha=self.base,
            head_sha=self.head, worktree_path=self.repo, worker_pool="codex", **kwargs,
        )

    def _feedback(self, ruling, *, rejecting, arm_per_part=False, cap=CAP, recovery_prior=()):
        """Run one CLI-backed review where every `rejecting` part repeats the same defect."""
        state = Path(tempfile.mkdtemp(dir=self.root))
        cfg = FactoryConfig(
            state / "state.sqlite3", state, state / "gaps", repo_root=self.repo, runs_dir=state / "runs",
            pools={"primary": PoolConfig("primary", max_slots=4)},
            reviewer_commands={"primary": ("unused", "{prompt_path}")},
        )
        router = _RecordingRouter()

        def invoke(*, prompt_path, **_):
            prompt = prompt_path.read_text(encoding="utf-8")
            part = PART_RE.search(prompt)
            index = int(part[1]) if part else 0
            reply = dict(verdict="approve", notes="Read it")
            if part:
                reply["reviewed_part"] = RECEIPT_RE.search(prompt)[1]
            if index in rejecting:
                reply.update(verdict="reject", rejection_reason="bug", notes="Counter is off by one")
            reply = attest_patch(prompt, reply)
            model = f"synthetic-model-{index}" if arm_per_part else "synthetic-model"
            return "primary", model, "high", json.dumps(dict(
                total_cost_usd=0.01, usage=dict(input_tokens=10, output_tokens=5), result=json.dumps(reply)))

        recovery = {}
        if recovery_prior:
            recovery = dict(recovery_identity="synthetic", prior_findings=recovery_prior,
                            record_final_review=lambda **_: None, record_final_chair=lambda **_: None)
        limits = patch.multiple("factory.reviewer", MAX_REVIEW_DIFF_CHARS=cap, REVIEW_PART_CHARS=PART)
        with closing(FactoryStore(cfg.state_db_path)) as store, (limits if cap else nullcontext()), \
                patch("factory.reviewer.select_cross_vendor_reviewer", return_value=ARM), \
                patch("factory.reviewer._invoke_one_cli_reviewer", side_effect=invoke):
            store.upsert_item("sample", "Sample", requires_spec=False)
            store.record_run_start(
                run_id="run", item="sample", worktree_slug="repo", round_number=1,
                arm_key="standard:terra:high:codex", pid=999999, pgid=999999, pool="codex", base_sha=self.base,
            )
            if recovery:
                with store._conn:
                    store._conn.execute("UPDATE runs SET status='failed' WHERE run_id='run'")
            self._review(cfg, store, "sample", router=router,
                         chair_fn=lambda *_: json.dumps(ruling), **recovery)
            rows = [dict(row) for row in store._conn.execute("SELECT * FROM role_arm_outcomes ORDER BY id")]
        return rows, router.graded

    def _credited(self, ruling, **kwargs):
        rows, graded = self._feedback(ruling, arm_per_part=True, **kwargs)
        self.assertEqual({(row["detail"], row["succeeded"]) for row in rows} - {("chair_upheld", 1)}, set())
        self.assertEqual(graded, [(f"diff_review:{row['model']}:high:primary", True) for row in rows])
        return [row["model"] for row in rows]

    def test_fitting_split_slice_gets_one_complete_pass_without_an_audit_probe(self):
        cfg = FactoryConfig.default_for_root(self.root / "state", repo_root=self.repo)

        def spec(item):
            return (f"item: {item}\nallowed_languages: docs\nOutcome: Add a list\n"
                    "Non-goals: None\nSketch: Add a file\nAcceptance: Tests pass\n")

        prompts = []

        def reviewer(prompt, *_):
            prompts.append(prompt)
            return json.dumps(dict(verdict="approve", notes="Checked all changes"))

        with closing(FactoryStore(cfg.state_db_path)) as store:
            store.upsert_item("parent-sample", "Parent", hold_landing=True)
            store.attach_spec(validate_acceptance_spec(spec("parent-sample"), approved_by="owner"))
            execute_split_item(store, "parent-sample", [
                dict(item="slice-a", title="First", task_class="standard", depends_on=[], spec_text=spec("slice-a")),
                dict(item="slice-b", title="Second", task_class="standard", depends_on=["slice-a"],
                     spec_text=spec("slice-b")),
            ], retro_id="synthetic")
            self.assertTrue(self._review(cfg, store, "slice-a", reviewer_fn=reviewer).approved)
            self.assertEqual([row["stage"] for row in store.list_reviews(item="slice-a")], ["diff_review"])
        prompt, = prompts
        self.assertIn("BEGIN SEALED PARENT SPEC", prompt)
        self.assertIn("+line 299\n", prompt)
        for text in (*AUDIT_PROBES, "Raw patch part"):
            self.assertNotIn(text, prompt)

    def test_oversized_diff_gets_lossless_receipted_parts_each_scoped_to_itself(self):
        cfg = FactoryConfig.default_for_root(self.root / "state", repo_root=self.repo)
        calls = []

        def reviewer(prompt, _, body):
            calls.append((prompt, body))
            receipt = RECEIPT_RE.search(prompt)
            return json.dumps(dict(verdict="approve", reviewed_part=receipt[1] if receipt else ""))

        with closing(FactoryStore(cfg.state_db_path)) as store, \
                patch.multiple("factory.reviewer", MAX_REVIEW_DIFF_CHARS=CAP, REVIEW_PART_CHARS=PART):
            store.upsert_item("sample", "Sample", requires_spec=False)
            outcome = self._review(cfg, store, "sample", reviewer_fn=reviewer)
        self.assertTrue(outcome.approved, outcome.notes)
        self.assertIn(f"all {self.parts} raw patch parts", outcome.notes)
        overview, *parts = calls
        self.assertNotIn(SCOPE_RULE, overview[0])
        self.assertEqual("".join(body for _, body in parts), self.diff)
        self.assertEqual(len({RECEIPT_RE.search(prompt)[1] for prompt, _ in parts}), self.parts)
        for prompt, _ in parts:
            self.assertIn(SCOPE_RULE, prompt)
        for prompt, _ in calls:
            for probe in AUDIT_PROBES:
                self.assertNotIn(probe, prompt)

    def test_repeated_part_reports_credit_only_attributed_distinct_findings(self):
        self.assertGreaterEqual(self.parts, 8)
        everywhere = set(range(1, self.parts + 1))
        cases = {
            "unattributed": (_upheld("Counter is off by one"), []),
            "unknown report ids": (_upheld(f"[R0] [R{self.parts + 1}] Counter is off by one"), []),
            "one finding, two reports": (_upheld("[R1] [R2] Counter is off by one"), [1]),
            "one finding restated": (_upheld("[R1] Counter is off by one", "[R2] counter is  off by one"), [1]),
            "two findings": (_upheld("[R1] Counter is off by one", "[R3] Label is stale"), [1, 3]),
        }
        for name, (ruling, expected) in cases.items():
            with self.subTest(name):
                self.assertEqual(self._credited(ruling, rejecting=everywhere),
                                 [f"synthetic-model-{index}" for index in expected])

    def test_overruled_parts_penalize_each_arm_once_with_its_total_usage(self):
        ruling = dict(out_of_bounds=_overruled("Counter is off by one"))
        rows, graded = self._feedback(ruling, rejecting={1, 2, 3, 4})
        row, = rows
        self.assertEqual((row["detail"], row["succeeded"]), ("chair_overruled_out_of_bounds", 0))
        self.assertEqual((row["input_tokens"], row["output_tokens"]), (40, 20))
        self.assertAlmostEqual(row["est_cost_usd"], 0.04)
        self.assertGreaterEqual(row["duration_sec"], 0.04)
        self.assertEqual(graded, [("diff_review:synthetic-model:high:primary", False)])

        rows, _ = self._feedback(ruling, rejecting={1, 2}, arm_per_part=True)
        self.assertEqual([row["model"] for row in rows], ["synthetic-model-1", "synthetic-model-2"])

    def test_escalation_neither_rewards_nor_penalizes_reviewers(self):
        ruling = _upheld("[R1] Counter is off by one")
        ruling["escalate"] = dict(question_for_doug="Which bound applies?", recommendation="The lower one")
        self.assertEqual(self._feedback(ruling, rejecting={1, 2, 3, 4}), ([], []))

    def test_unambiguous_single_pass_rejection_is_credited_once(self):
        ruling = _upheld("Counter is off by one", "Label is stale")
        self.assertEqual(self._credited(ruling, rejecting={0}, cap=None), ["synthetic-model-0"])

    def test_recovery_report_ids_never_credit_a_historical_only_report(self):
        prior = (("primary", "synthetic-earlier", "bug", "Earlier report"),)
        historical = _upheld("[R3] Earlier report")
        historical["out_of_bounds"] = _overruled("[R1] [R2] Counter is off by one")
        self.assertEqual(self._credited(historical, rejecting={1, 2}, recovery_prior=prior), [])

        shared = _upheld("[R3] [R2] Shared defect")
        shared["out_of_bounds"] = _overruled("[R1] Counter is off by one")
        self.assertEqual(self._credited(shared, rejecting={1, 2}, recovery_prior=prior), ["synthetic-model-2"])


if __name__ == "__main__":
    unittest.main()
