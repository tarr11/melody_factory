"""Durable multipart cold review through the normal worker handoff."""

from collections import Counter
from contextlib import closing
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import subprocess
import tempfile
from threading import Lock
import time
import unittest
from unittest.mock import patch

from factory.chair import current_repair_directives
from factory.config import FactoryConfig, PoolConfig
from factory.dispatcher import Dispatcher
from factory.flat_split import _pins
from factory.retrospective_split import COMPLETION_HOLD, execute_split_item
from factory.multipart_recovery import _prior_findings
from factory.reviewer import _review_parts, review_completed_run
from factory.spec import validate_acceptance_spec
from factory.state import PARTIAL_COVERAGE, FactoryStore
from factory.tests.review_coverage_test import RECEIPT_RE, _long_candidate
from factory.worker import filter_and_frame_prior_rejection, poll_and_advance_runs


def _start_run(store, cfg, base, run_id="run"):
    store.record_run_start(
        run_id=run_id, item="s1", worktree_slug="repo", stage="build", round_number=4,
        arm_key="standard:terra:high:codex", pool="codex", pid=999999, pgid=999999,
        proc_start_ticks=1, base_sha=base,
    )
    store.acquire_worktree_lock(
        worktree_slug="repo", item="s1", run_id=run_id, pid=999999, pgid=999999, proc_start_ticks=1,
    )
    run_dir = cfg.effective_runs_dir / run_id
    run_dir.mkdir(parents=True)
    (run_dir / "exit.json").write_text('{"exit_code": 0}')


class MultipartReviewResumeTest(unittest.TestCase):
    def test_mixed_parallel_batch_survives_restart_and_matches_flat_replacement_pins(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, base, head, diff = _long_candidate(root)
            names = ("primary", "fallback", "chair")
            commands = {name: (f"mock-{name}", "{prompt_path}", "{result_path}") for name in names}
            routes = {
                name: (name, name, name, "high", commands[name]) for name in names
            }
            cfg = FactoryConfig(
                root / "state.sqlite3", root, root / "gaps", repo_root=repo, runs_dir=root / "runs",
                pools={name: PoolConfig(name, max_slots=4) for name in names}, reviewer_commands=commands,
            )
            findings = {1: "Cfg exclusion removed production tokens.", 3: "Glob exports and precise-capture bounds hide dependencies."}
            calls = []
            prompt_calls = Lock()
            timed_out = True
            chair_failed = True
            real_run = subprocess.run

            def select(*_, tried=frozenset(), **__):
                return next((routes[name] for name in names[:2] if f"{name}:{name}" not in tried), None)

            def launch(argv, **kwargs):
                if not argv[0].startswith("mock-"):
                    return real_run(argv, **kwargs)
                name = argv[0].removeprefix("mock-")
                prompt = Path(argv[1]).read_text()
                match = re.search(r"Raw patch part (\d+),", prompt)
                index = int(match[1]) if match else 0
                with prompt_calls:
                    calls.append((name, index, argv[2]))
                reply = dict(verdict="approve", notes="Read the full patch part")
                if index == 2 and timed_out:
                    # Keep the failed future open until its siblings are visible
                    # from a separate connection, while this batch is still running.
                    deadline = time.monotonic() + 3
                    with closing(sqlite3.connect(cfg.state_db_path)) as reader:
                        while reader.execute("SELECT COUNT(*) FROM reviews WHERE notes LIKE 'Part %'").fetchone()[0] < 3:
                            if time.monotonic() >= deadline:
                                self.fail("Completed results were not persisted while a sibling was blocked")
                            time.sleep(0.01)
                    raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
                if index:
                    reply["reviewed_part"] = RECEIPT_RE.search(prompt)[1]
                    if index in findings:
                        reply.update(verdict="reject", rejection_reason="bug", notes=findings[index])
                elif name == "chair":
                    for finding in findings.values():
                        self.assertIn(finding, prompt)
                    reply = dict(upheld=[dict(finding=finding, directive=f"Correct {finding}") for finding in findings.values()])
                    if chair_failed:
                        return subprocess.CompletedProcess(argv, 1, stdout=json.dumps(reply).encode(), stderr=b"")
                else:
                    for probe in ("cfg exclusions", "glob exports", "precise-capture `use<...>`"):
                        self.assertNotIn(probe, prompt)
                return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(reply).encode(), stderr=b"")

            def spec(item):
                return (f"item: {item}\nallowed_languages: docs\nOutcome: Extract helper\n"
                        "Non-goals: Preserve behavior\nSketch: Move helper\nAcceptance: Tests pass\n")

            def poll(store):
                return poll_and_advance_runs(Dispatcher(cfg, store, read_proc_ticks=lambda _: None))[0]

            with patch("factory.reviewer.MAX_REVIEW_DIFF_CHARS", 800), \
                    patch("factory.reviewer.REVIEW_PART_CHARS", 400), \
                    patch("factory.reviewer.select_cross_vendor_reviewer", side_effect=select), \
                    patch("factory.reviewer.select_chair_reviewer", return_value=routes["chair"]), \
                    patch("factory.reviewer.subprocess.run", side_effect=launch):
                with closing(FactoryStore(cfg.state_db_path)) as store:
                    store.upsert_item("parent", "Parent", hold_landing=True)
                    store.attach_spec(validate_acceptance_spec(spec("parent"), approved_by="Doug"))
                    execute_split_item(store, "parent", [
                        dict(item="s1", title="First", task_class="standard", depends_on=[], spec_text=spec("s1")),
                        dict(item="s2", title="Second", task_class="standard", depends_on=["s1"], spec_text=spec("s2")),
                    ], retro_id="fixture")
                    held = store.get_item("s2")
                    parent = store.get_item("parent")
                    self.assertEqual(parent.park_reason, COMPLETION_HOLD)
                    _start_run(store, cfg, base)
                    seal = store.get_item("s1").spec_sha256
                    first = poll(store)
                    self.assertEqual(first["state"], "reviewing")
                    self.assertEqual(store.get_item("s1").round_count, 4)
                    self.assertEqual(store.get_run("run")["head_sha"], head)
                    self.assertIsNone(store.latest_review_for_item("s1"))
                    self.assertEqual(store.list_chair_rulings(run_id="run"), [])
                    parts = [row for row in store.list_reviews(item="s1") if row["notes"].startswith("Part ")]
                    self.assertCountEqual([row["verdict"] for row in parts], ["reject", "reject", "approve"])
                    self.assertTrue(all((row["review_base_sha"], row["review_head_sha"], row["spec_sha256"])
                                        == (base, head, seal) for row in parts))
                    self.assertEqual({name for name, index, _ in calls if index == 2}, {"primary", "fallback"})
                    self.assertEqual(sum(index == 2 for _, index, _ in calls), 2)

                timed_out = False
                with closing(FactoryStore(cfg.state_db_path)) as store:
                    self.assertEqual(poll(store)["state"], "reviewing")
                    self.assertEqual(store.list_chair_rulings(run_id="run"), [])
                    self.assertIsNone(store.latest_review_for_item("s1"))
                    chair_failed = False
                    self.assertEqual(poll(store)["review_verdict"], "reject")
                    self.assertEqual(store.get_run("run")["status"], "failed")
                    self.assertEqual(store.get_item("s1").round_count, 4)
                    self.assertEqual(store.get_item("s2"), held)
                    self.assertEqual(store.get_item("parent"), parent)
                    review = store.latest_review_for_item("s1")
                    ruling, = store.list_chair_rulings(run_id="run")
                    self.assertEqual(review["diff_sha256"], hashlib.sha256(diff.encode()).hexdigest())
                    self.assertEqual({entry["finding"] for entry in ruling["upheld"]}, set(findings.values()))
                    store.update_item_state("s1", status="paused_diagnosis")
                    event = store.add_inbox_event(category="factory_plumbing", item="s1", summary="Flat replacement",
                                                  detail="Review the held findings.", push_notify=False)
                    pins = _pins(store, "s1", event, review["id"], ruling["id"])
                    self.assertEqual((pins["rejected_head"], pins["rejected_base"], pins["finding_count"]), (head, base, 2))
            counts = Counter(index for name, index, _ in calls if name != "chair")
            self.assertEqual(counts, {i: 3 if i == 2 else 1 for i in range(1 + len(list(_review_parts(diff, 400))))})
            self.assertEqual(len({path for _, _, path in calls}), len(calls))

    def test_unattested_finding_cannot_be_overruled_into_approval_until_part_is_reread(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, base, head, _ = _long_candidate(root)
            cfg = FactoryConfig.default_for_root(root / "state", repo_root=repo)
            with closing(FactoryStore(cfg.state_db_path)) as store:
                store.upsert_item("s1", "First", requires_spec=False)
                calls = Counter()

                def reviewer(prompt, *_):
                    match = re.search(r"Raw patch part (\d+),", prompt)
                    index = int(match[1]) if match else 0
                    calls[index] += 1
                    if index == 1 and calls[index] == 1:
                        return json.dumps(dict(verdict="reject", notes="Spec does not cover a future caller"))
                    receipt = RECEIPT_RE.search(prompt)
                    return json.dumps(dict(verdict="approve", reviewed_part=receipt[1] if receipt else ""))

                def chair(prompt, _):
                    self.assertIn("Spec does not cover a future caller", prompt)
                    return json.dumps(dict(out_of_bounds=[dict(topic="future-caller", finding="Future caller",
                                                               why_out_of_bounds="Later spec")]))

                with patch("factory.reviewer.MAX_REVIEW_DIFF_CHARS", 800):
                    def review():
                        return review_completed_run(
                            config=cfg, store=store, run_id="run", item=store.get_item("s1"),
                            base_sha=base, head_sha=head, worktree_path=repo, worker_pool="codex",
                            reviewer_fn=reviewer, chair_fn=chair,
                        )

                    result = review()
                    self.assertEqual(result.plumbing_failure, "review_receipt_missing")
                    self.assertIsNone(store.get_item("s1").review_verdict)
                    self.assertEqual(store.list_chair_rulings(run_id="run"), [])
                    self.assertTrue(review().approved)
                    ruling, = store.list_chair_rulings(run_id="run")
                    self.assertEqual(ruling["final_verdict"], "approve")
                    self.assertEqual({i: count for i, count in calls.items() if count != 1}, {1: 2})

    def test_unread_part_never_hides_later_parts_from_a_rejection(self):
        for case in ("reject", "approve", "approve_beside_refused_part"):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                repo, base, head, diff = _long_candidate(root)
                commands = {name: (f"mock-{name}", "{prompt_path}", "{result_path}") for name in ("part", "chair")}
                routes = {name: (name, name, name, "high", command) for name, command in commands.items()}
                cfg = FactoryConfig(
                    root / "state.sqlite3", root, root / "gaps", repo_root=repo, runs_dir=root / "runs",
                    pools={name: PoolConfig(name, max_slots=2) for name in commands}, reviewer_commands=commands,
                )
                asked, chair_prompts = [], []
                real_run = subprocess.run

                def launch(argv, **kwargs):
                    if not argv[0].startswith("mock-"):
                        return real_run(argv, **kwargs)
                    prompt = Path(argv[1]).read_text()
                    part = re.search(r"Raw patch part (\d+), character offset (\d+)", prompt)
                    reply = dict(verdict="approve", notes="Read every line")
                    if argv[0] == "mock-chair":
                        chair_prompts.append(prompt)
                        reply = dict(upheld=[dict(finding="Synthetic defect", directive="Correct it")])
                    elif part:
                        index = int(part[1])
                        asked.append((index, int(part[2])))
                        reply["reviewed_part"] = RECEIPT_RE.search(prompt)[1]
                        if index == 1:
                            reply["notes"] = "Spot-checked the rest"
                        if index == 3 and case == "reject":
                            reply.update(verdict="reject", rejection_reason="bug", notes="Synthetic defect")
                        if index == 3 and case == "approve_beside_refused_part":
                            reply["reviewed_part"] = ""
                    return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(reply).encode(), stderr=b"")

                with closing(FactoryStore(cfg.state_db_path)) as store, \
                        patch("factory.reviewer.MAX_REVIEW_DIFF_CHARS", 800), \
                        patch("factory.reviewer.select_cross_vendor_reviewer", return_value=routes["part"]), \
                        patch("factory.reviewer.select_chair_reviewer", return_value=routes["chair"]), \
                        patch("factory.reviewer.subprocess.run", side_effect=launch):
                    store.upsert_item("s1", "First", requires_spec=False)
                    _start_run(store, cfg, base)
                    outcome = review_completed_run(
                        config=cfg, store=store, run_id="run", item=store.get_item("s1"), base_sha=base,
                        head_sha=head, worktree_path=repo, worker_pool="codex",
                    )
                    offsets = [offset for offset, _, _ in _review_parts(diff, 800)]
                    self.assertEqual(len(offsets), 4)
                    self.assertEqual(sorted(asked), list(enumerate(offsets, 1)))
                    self.assertEqual(store._conn.execute(
                        "SELECT COUNT(*) FROM reviews WHERE stage='diff_review_coverage' AND notes LIKE '%Part 1 at%'"
                    ).fetchone()[0], 0)
                    if case != "reject":
                        self.assertEqual(outcome.plumbing_failure, "review_receipt_missing")
                        self.assertTrue(outcome.notes.startswith(
                            "[review_receipt_missing] [incomplete part review] Part 1 at 0:"), outcome.notes)
                        self.assertEqual(chair_prompts, [])
                        self.assertIsNone(store.latest_review_for_item("s1"))
                        continue
                    line = f"{PARTIAL_COVERAGE} 3 of 4 raw patch parts read; unread: part 1 at offset 0."
                    self.assertEqual((outcome.verdict, outcome.plumbing_failure), ("reject", None))
                    self.assertTrue(outcome.notes.startswith(f"{line}\n[Chair Upheld"), outcome.notes)
                    chair_prompt, = chair_prompts
                    self.assertIn(line, chair_prompt)
                    # The next worker sees the line with or without binding Chair directives.
                    item, review = store.get_item("s1"), store.latest_review_for_item("s1")
                    self.assertIn(line, current_repair_directives(store, item))
                    self.assertIn(line, filter_and_frame_prior_rejection(item, review))
                    # Recovery carries findings forward, not the old coverage statement.
                    carried = _prior_findings(store, review, repo, diff)
                    self.assertTrue(carried)
                    self.assertNotIn(PARTIAL_COVERAGE, json.dumps(carried))

    def test_part_that_admits_sampling_is_review_plumbing_not_a_candidate_failure(self):
        for receipt in ("matching", "empty"):
            with self.subTest(receipt=receipt), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                repo, base, head, _ = _long_candidate(root)
                cfg = FactoryConfig.default_for_root(root / "state", repo_root=repo)

                def reviewer(prompt, *_):
                    part = re.search(r"Raw patch part (\d+),", prompt)
                    if not part:
                        return json.dumps(dict(verdict="approve", notes="Overview is sound"))
                    reply = dict(verdict="approve", notes="Read every line", reviewed_part=RECEIPT_RE.search(prompt)[1])
                    if part[1] == "1":
                        reply.update(verdict="reject", rejection_reason="bug", notes="Minor style nit")
                    if part[1] == "2":
                        reply.update(notes="Spot-checked the rest", reviewed_part=reply["reviewed_part"] if receipt == "matching" else "")
                    return json.dumps(reply)

                def chair(*_):
                    return json.dumps(dict(out_of_bounds=[dict(topic="style", finding="Minor style nit",
                                                               why_out_of_bounds="Later spec")]))

                with closing(FactoryStore(cfg.state_db_path)) as store, patch("factory.reviewer.MAX_REVIEW_DIFF_CHARS", 800):
                    store.upsert_item("s1", "First", requires_spec=False)
                    outcome = review_completed_run(
                        config=cfg, store=store, run_id="run", item=store.get_item("s1"), base_sha=base, head_sha=head,
                        worktree_path=repo, worker_pool="codex", reviewer_fn=reviewer, chair_fn=chair,
                    )
                    self.assertFalse(outcome.approved)
                    self.assertEqual(outcome.plumbing_failure, "review_receipt_missing")
                    self.assertTrue(outcome.notes.startswith("[review_receipt_missing] [incomplete part review] Part 2 at "))
                    # The Chair's approval of the other finding is discarded with the refused review.
                    self.assertEqual(store.list_chair_rulings(run_id="run"), [])
                    self.assertIsNone(store.get_item("s1").review_verdict)
                    self.assertIsNone(store.latest_review_for_item("s1"))
                    self.assertIsNone(store.landing_review(replace(store.get_item("s1"), head_sha=head)))

    def test_sampled_part_keeps_its_round_and_is_asked_again_within_the_retry_bound(self):
        for recovers in (True, False):
            with self.subTest(recovers=recovers), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                repo, base, head, _ = _long_candidate(root)
                cfg = replace(FactoryConfig.default_for_root(root / "state", repo_root=repo), worktrees_root=root)
                sampled = True
                calls = Counter()

                def reviewer(prompt, *_):
                    part = re.search(r"Raw patch part (\d+),", prompt)
                    if not part:
                        return json.dumps(dict(verdict="approve", notes="Overview is sound"))
                    calls[int(part[1])] += 1
                    notes = "Only spot-checked this part" if sampled and part[1] == "2" else "Read every line"
                    return json.dumps(dict(verdict="approve", notes=notes, reviewed_part=RECEIPT_RE.search(prompt)[1]))

                with closing(FactoryStore(cfg.state_db_path)) as store, patch("factory.reviewer.MAX_REVIEW_DIFF_CHARS", 800):
                    store.upsert_item("s1", "First", requires_spec=False, hold_landing=True)
                    dispatcher = Dispatcher(cfg, store, read_proc_ticks=lambda _: None)
                    _start_run(store, cfg, base)
                    self.assertEqual(poll_and_advance_runs(dispatcher, reviewer_fn=reviewer)[0]["state"], "reviewing")
                    run, item = store.get_run("run"), store.get_item("s1")
                    self.assertEqual((run["status"], run["head_sha"], item.round_count, item.review_verdict),
                                     ("running", head, 4, None))
                    self.assertIsNone(store.latest_review_for_item("s1"))
                    self.assertIsNone(store.landing_review(replace(item, head_sha=head)))
                    # The unread part is not saved as coverage, so the retry reads it.
                    self.assertEqual(store._conn.execute(
                        "SELECT COUNT(*) FROM reviews WHERE stage='diff_review_coverage' AND notes LIKE '%Incomplete%'"
                    ).fetchone()[0], 0)
                    self.assertEqual((calls[1], calls[2]), (1, 1))

                    sampled = not recovers
                    outcome = poll_and_advance_runs(dispatcher, reviewer_fn=reviewer)[0]
                    run, item = store.get_run("run"), store.get_item("s1")
                    self.assertEqual(item.round_count, 4)
                    self.assertEqual(store._conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0], 1)
                    if recovers:
                        self.assertEqual((outcome["review_verdict"], run["status"], item.status),
                                         ("approve", "succeeded", "ready_to_land"))
                        self.assertEqual((calls[1], calls[2]), (1, 2))
                        self.assertEqual(store.landing_review(item)["review_head_sha"], head)
                    else:
                        # Two receipt-free reviews pause the pinned candidate instead of looping.
                        self.assertEqual((outcome["state"], run["status"], run["failure_class"]),
                                         ("paused_diagnosis", "reviewer_error", "review_receipt_missing"))
                        self.assertIsNone(store.landing_review(replace(item, head_sha=head)))

    def test_changed_candidate_cannot_reuse_an_unchanged_part_or_its_receipt(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, base, old_head, _ = _long_candidate(root)
            cfg = replace(FactoryConfig.default_for_root(root / "state", repo_root=repo), worktrees_root=root)
            receipts = []
            mode = "timeout"

            def reviewer(prompt, *_):
                part = re.search(r"Raw patch part (\d+),", prompt)
                if not part:
                    return '{"verdict":"approve"}'
                receipt = RECEIPT_RE.search(prompt)[1]
                receipts.append((int(part[1]), receipt))
                if mode == "timeout" and part[1] == "2":
                    raise subprocess.TimeoutExpired("reviewer", 900)
                token = old_receipt if mode == "stale" else receipt
                return json.dumps(dict(verdict="approve", reviewed_part=token))

            with closing(FactoryStore(cfg.state_db_path)) as store, patch("factory.reviewer.MAX_REVIEW_DIFF_CHARS", 800):
                store.upsert_item("s1", "First", requires_spec=False, hold_landing=True)
                dispatcher = Dispatcher(cfg, store, read_proc_ticks=lambda _: None)

                def poll():
                    return poll_and_advance_runs(dispatcher, reviewer_fn=reviewer)[0]

                _start_run(store, cfg, base)
                self.assertEqual(poll()["state"], "reviewing")
                self.assertEqual([index for index, _ in receipts], [1, 2])
                old_receipt = receipts[0][1]
                with (repo / "long.txt").open("a") as patch_file:
                    patch_file.write("new line at the tail\n")
                subprocess.run(["git", "-C", str(repo), "commit", "-qam", "changed candidate"], check=True)
                self.assertEqual(poll()["state"], "paused_diagnosis")
                self.assertEqual(store.get_run("run")["head_sha"], old_head)
                self.assertEqual(store.get_run("run")["failure_class"], "review_candidate_changed")
                self.assertEqual(len(receipts), 2)

                _start_run(store, cfg, base, run_id="fresh")
                mode = "stale"
                self.assertEqual(poll()["state"], "reviewing")
                self.assertEqual([index for index, _ in receipts[2:]], [1, 1, 2, 2, 3, 3, 4, 4])
                self.assertNotEqual(receipts[2][1], old_receipt)
                self.assertIsNone(store.get_item("s1").review_verdict)
                self.assertIsNone(store.landing_review(store.get_item("s1")))
                mode = "complete"
                self.assertEqual(poll()["review_verdict"], "approve")
                self.assertEqual(store.get_item("s1").round_count, 4)
