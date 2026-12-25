from contextlib import closing, redirect_stdout
from dataclasses import asdict, replace
import fcntl
import hashlib
import io
import json
import multiprocessing
import os
from pathlib import Path
import re
import shlex
import signal
import sqlite3
import subprocess
import sys
import tempfile
import textwrap
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from factory.bandit import ArmSpec, PoolQuotaSnapshot
from factory.chair import build_chair_prompt, current_repair_directives, parse_chair_json, select_chair_reviewer
from factory.cli import main
from factory.config import FactoryConfig, PoolConfig, load_config
from factory.dispatcher import Dispatcher, FactoryRepairPromoted
from factory.duty_officer import (
    FLAT_REPLACEMENT_RECOVERY, MULTIPART_REVIEW_RECOVERY, SELF_REPAIR_DEFERRED, SELF_REPAIR_WAKEUP,
    run_duty_audit, should_run_duty_audit,
)
from factory.flat_split import (
    _active_flat_patch_rows, _active_tests, _amended_specs, _diagnosis_key, _focused_commands, _install_patch_revision,
    _installed_patch_pins, _normalize_draft_acceptance, _patch_choices, _pins, _plan_choices, _record_revision,
    _redraft_key, _scope_receipt, completion_context, completion_requirements, completion_suite_inputs,
    duty_route_context, install_slices,
    involves_import_cycle, list_revisions, patch_context, route, seals_current, validate_install,
)
from factory.idle_health import reconcile as reconcile_idle
from factory.multipart_recovery import due_recovery, recover_multipart_review
from factory.pool_slots import pool_counts, reserve_slot
from factory.patch_recovery import (
    covering_revision, reconcile_patch_recoveries, restore_superseded_recoveries,
)
from factory.retrospective import execute_split_item, needs_retrospective, run_retrospective_for_run
from factory.retrospective_split import (
    COMPLETION_HOLD, COMPLETION_REPAIR, COMPLETION_SCOPE_DECISION, admission_allowed, complete_split, dispatch_base,
    get_slice, get_split, landed_chain, slice_scope_context, split_depth,
)
from factory.reviewer import _review_parts, build_cold_review_prompt, review_completed_run, review_diff_sha256
from factory.reviewed_handoffs import digest
from factory.spec import compute_spec_sha256, validate_acceptance_spec
from factory.split_review import (
    STAGE, _claim_path, _factory_revision, _has_new_cargo_evidence, _patch_parts, _record_rejection, _review,
    run_claimed_split_review, schedule_split_review, split_review_in_flight, validate_split_approval,
)
from factory.split_review_cargo import (
    MAX_EXACT_TESTS_PER_BATCH, WORKSPACE_CHECK, _capture_fingerprint, ensure_required_cargo_checks,
)
from factory.split_review_handoff import drain_in_progress
from factory.self_repair import reconcile_self_repair_recoveries, record_pending_recovery
from factory.state import FactoryStore
from factory.worker import build_real_merge_and_gate_fn


PARENT = "compiler-layer-extraction"
RETROSPECTIVE = "retro-fixture-parent"
REJECTED_HEAD = "4328c84ca"
EVENT_588_PARENT = "compiler-layer-extraction-s2"

LIB_SUITE = ("test", "-p", "compiler", "--lib")
CHECKS_SUITE = ("test", "-p", "compiler", "--test", "checks")
SUITE_TESTS = {LIB_SUITE: ("unit::focused", "unit::other", "unit::witness"),
               CHECKS_SUITE: ("admitted::focused", "admitted::witness")}
SUITE_REQUIREMENTS = [{"package": "compiler", "harness": "lib"}, {"package": "compiler", "harness": "checks"}]
SUITE_RUN = ("--no-fail-fast", "--", "--test-threads=3")

# A library with a module too slow to run as one job, listed after the module that reports a named failure.
WALK_TESTS = tuple(f"walk::case_{i}" for i in range(9))
SPLIT_TESTS = {**SUITE_TESTS, LIB_SUITE: (*SUITE_TESTS[LIB_SUITE], *WALK_TESTS)}
SPLIT_REQUIREMENTS = [{"package": "compiler", "harness": "lib", "module": "unit"},
                      {"package": "compiler", "harness": "lib", "module": "walk"},
                      {"package": "compiler", "harness": "checks"}]
UNIT_RUN = (*LIB_SUITE, *SUITE_RUN, "unit::")
WALK_RUN = (*LIB_SUITE, *SUITE_RUN, "walk::")
CHECKS_RUN = (*CHECKS_SUITE, *SUITE_RUN)
NAMED_THEN_OVERTIME = {"unit::": ("unit::witness",), "walk::": "overtime"}


def libtest_report(names, failed=(), ignored=()):
    """A libtest report. Each failure captured a child harness that ran nothing and printed its own summary."""
    lines = [f"test {name} ... {'FAILED' if name in failed else 'ignored' if name in ignored else 'ok'}"
             for name in names]
    if failed:
        lines += ["", "failures:", ""]
        for name in failed:
            lines += [f"---- {name} stdout ----", "running 0 tests", "",
                      "test result: ok. 0 passed; 0 failed; 0 ignored; 0 measured; 3 filtered out", "",
                      f"thread '{name}' panicked at src/witness.rs:7:5:", f"{name} witness must execute", ""]
        lines += ["", "failures:", *(f"    {name}" for name in failed)]
    lines += ["", f"test result: {'FAILED' if failed else 'ok'}. {len(names) - len(failed) - len(ignored)} passed; "
              f"{len(failed)} failed; {len(ignored)} ignored; 0 measured; 0 filtered out; finished in 0.01s"]
    return "\n".join(lines) + "\n"

_FIXTURE_SLICES = (
    ("Separate symbolic work from closure drivers", "Separate symbolic work from closure drivers",
     "Move symbolic work behind an explicit interface.", "Existing entry points preserve behavior."),
    ("Remove the remaining reverse dependencies", "Break reverse dependencies inside the facade",
     "Pass required inputs explicitly across the boundary.", "No dependency cycle remains."),
    ("Extract IR while preserving constructor authority", "Extract IR with constructor authority intact",
     "Move IR definitions and authorized constructors together.", "Authorized construction succeeds and unauthorized fails."),
    ("Extract Stage A", "Extract Stage A against the landed IR boundary",
     "Move Stage A helpers behind an explicit interface.", "Stage A has no reverse dependency on closure."),
    ("Extract closure", "Extract closure against landed Stage A and IR",
     "Move closure drivers behind a closure interface.", "Complete pipeline passes established tests."),
)


def recover_event_570(store: FactoryStore) -> list[str]:
    parent = store.get_item(PARENT)
    if not parent:
        raise ValueError(f"Parent {PARENT!r} is missing")
    slices = []
    for index, (title, outcome, sketch, acceptance) in enumerate(_FIXTURE_SLICES, 1):
        item = f"{PARENT}-s{index}"
        slices.append({
            "item": item, "title": title, "task_class": "standard", "depends_on": [],
            "spec_text": f"item: {item}\nallowed_languages: {', '.join(parent.allowed_languages)}\n"
                         f"Outcome: {outcome}\nNon-goals: Preserve existing behavior.\n"
                         f"Sketch: {sketch}\nAcceptance: {acceptance}\n",
        })
    return execute_split_item(
        store, PARENT, slices, retro_id=RETROSPECTIVE, expected_parent=parent,
        source_event=570, rejected_head=REJECTED_HEAD,
    )


class RetrospectiveSplitTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.repo = root / "repo"
        self.repo.mkdir()
        self.git("init")
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.com")
        self.master = self.commit("compiler.rs", "fn before() {}\n")
        self.git("update-ref", "refs/remotes/origin/master", self.master)
        self.cfg = FactoryConfig(
            repo_root=self.repo, worktrees_root=root / "worktrees", state_db_path=root / "state.db",
            score_gaps_dir=root / "gaps", runs_dir=root / "runs", fetch_origin_on_worktree_setup=False,
            cargo_offload_dir=root / "cargo-offload",
        )
        self.store = FactoryStore(self.cfg.state_db_path)
        self.addCleanup(self.store.close)
        self.dispatcher = Dispatcher(self.cfg, self.store)
        self.quotas = {"codex": PoolQuotaSnapshot("codex", 80.0, 4.0), "agy": PoolQuotaSnapshot("agy", 80.0, 4.0)}
        self.spec = self.install_parent(PARENT)
        with self.store._conn:
            self.store._conn.execute(
                """INSERT INTO inbox_events(id,category,item,summary,detail,created_at)
                   VALUES(570,'audit','_fleet','Compiler split decision',?,0)""",
                (f"Five ordered slices for {PARENT}",),
            )

    def install_parent(self, item):
        self.store.upsert_item(item, "Extract compiler layers")
        spec = validate_acceptance_spec(
            f"item: {item}\nallowed_languages: rust\nOutcome: Extract compiler layers\n"
            "Non-goals: Preserve equality semantics\nSketch: Separate symbolic, IR, Stage A and closure\n"
            "Acceptance: Verify compiler behavior, reverse dependencies and failure owners at the final landing\n",
            approved_by="Doug",
        )
        self.store.attach_spec(spec)
        self.store.update_item_state(
            item, status="paused_diagnosis", round_count=2, consecutive_failures=2,
            branch_ref=f"factory/{item}", head_sha=REJECTED_HEAD, review_verdict="reject",
        )
        return spec

    def git(self, *args):
        return subprocess.check_output(
            ["git", "-C", str(self.repo), *args], text=True, stderr=subprocess.PIPE,
        ).strip()

    def commit(self, name, text):
        (self.repo / name).write_text(text)
        self.git("add", "--", name)
        self.git("commit", "-m", name)
        return self.git("rev-parse", "HEAD")

    def eligible(self):
        return [row.item for row in self.dispatcher.select_dispatchable_items(quotas=self.quotas)]

    def rejected_run(self, item, head):
        self.store.record_run_start(
            run_id="failed-slice", item=item, worktree_slug=item, round_number=1,
            arm_key="standard:terra:high:codex", pid=123, pgid=123, base_sha=self.master,
        )
        self.dispatcher.complete_run("failed-slice", exit_code=1, head_sha=head,
                                     failure_signature="review_reject:unverified_claim")
        return self.store.get_run("failed-slice")

    def split_response(self, slices):
        return json.dumps({
            "timeline": ["The first slice was rejected in review."],
            "local_rationality": "The worker followed a spec that crossed multiple compiler boundaries.",
            "whys": ["The slice touched multiple owners.", "The split omitted callers.", "There was no footprint check."],
            "root_cause_class": "spec_too_large",
            "pattern_key": "split_footprint",
            "disposition": "split_item",
            "disposition_note": "Separate signature changes from the closure refactor.",
            "actions": [{"category": "prevention", "owner": "factory", "description": "Map the affected callers first."}],
            "split_slices": slices,
        })

    def proposed_slice(self, item, file_count, chars):
        return {
            "item": item, "title": item, "depends_on": [],
            "spec_text": f"item: {item}\nallowed_languages: rust\nOutcome: Extract helper\n"
                         "Non-goals: Change behavior\nSketch: Move helper\nAcceptance: Tests pass",
            "scope": {
                "changed_paths": [f"affected_{i}.rs" for i in range(file_count)],
                "owners": ["compiler.rs::closure"],
                "callers": ["driver.rs::compile"],
                "tests": ["cargo test compiler_closure"],
                "estimated_diff_chars": chars,
            },
        }

    def test_nested_split_uses_failed_patch_and_flags_both_inclusive_size_limits(self):
        child, *_ = recover_event_570(self.store)
        outer_hold = self.store.get_item(PARENT)
        self.commit("compiler.rs", "fn rejected() {} // é\n")
        head = self.commit("candidate tests.rs", "fn test_candidate() {}\n")
        self.commit("later.rs", "fn later() {}\n")
        run = self.rejected_run(child, head)
        patch_text = subprocess.check_output(
            ["git", "-C", str(self.repo), "diff", "--no-renames", self.master, head], text=True,
        )
        small, many_files, many_chars = [
            self.proposed_slice("small", 24, 199_999),
            self.proposed_slice("many-files", 25, 80_000),
            self.proposed_slice("many-chars", 2, 200_000),
        ]
        many_files["scope"]["split_recommendation"] = "Extract and test the caller adapter first."
        many_chars["scope"]["split_recommendation"] = "The generated interface and its owner must change together."

        def facilitate(_cfg, _store, prompt, _run, **_kwargs):
            self.assertIn(f"{self.master} to {head}): 2 files, {len(patch_text)} raw diff characters", prompt)
            self.assertIn('Changed paths (JSON): ["candidate tests.rs", "compiler.rs"]', prompt)
            self.assertNotIn("later.rs", prompt)
            self.assertIn("25 or more files or 200,000 or more characters", prompt)
            return self.split_response([small, many_files, many_chars]), "codex", "terra"

        result = run_retrospective_for_run(self.cfg, self.store, run, invoke=facilitate, max_split_depth=2)
        self.assertEqual(result["created_slices"], ["small", "many-files", "many-chars"])
        events = self.store.list_inbox_events()
        warnings = {ev["item"]: ev for ev in events if ev["summary"].startswith("Large retrospective slice")}
        self.assertEqual(set(warnings), {"many-files", "many-chars"})
        self.assertIn("25 files, 80,000", warnings["many-files"]["summary"])
        self.assertIn("2 files, 200,000", warnings["many-chars"]["summary"])
        self.assertIn(many_files["scope"]["split_recommendation"], warnings["many-files"]["detail"])
        hold = next(ev for ev in events if ev["item"] == child and ev["summary"] == COMPLETION_HOLD)
        for entry in ("compiler.rs::closure", "driver.rs::compile", "cargo test compiler_closure"):
            self.assertIn(entry, hold["detail"])
        self.assertEqual(self.store.get_item(PARENT), outer_hold)
        self.assertEqual(self.store.get_item(child).park_reason, COMPLETION_HOLD)
        self.assertEqual(get_split(self.store, child)["rejected_head"], head)
        self.assertEqual(self.eligible(), ["small"])

    def test_unmapped_slice_keeps_the_entire_proposal_from_dispatch(self):
        child, *_ = recover_event_570(self.store)
        run = self.rejected_run(child, self.master)
        first = self.proposed_slice("mapped", 2, 10_000)
        second = self.proposed_slice("unmapped", 2, 10_000)
        del second["scope"]["callers"]
        result = run_retrospective_for_run(
            self.cfg, self.store, run,
            invoke=lambda *_args, **_kwargs: (self.split_response([first, second]), "codex", "terra"),
            max_split_depth=2,
        )
        self.assertNotIn("created_slices", result)
        self.assertIn("scope.callers", self.store.get_item(child).diagnosis_note)
        self.assertIsNone(get_split(self.store, child))
        self.assertIsNone(self.store.get_item("mapped"))
        self.assertIsNone(self.store.get_item("unmapped"))
        self.assertEqual(self.eligible(), [])

    def land(self, item, prior, head):
        self.store.record_landing_receipt(candidate_sha=head, tree_sha=self.git("rev-parse", f"{head}^{{tree}}"),
                                          base_sha=prior, items=[item])
        self.store.record_landing(candidate_sha=head, landed_sha=head, items=[item], gate_exit_code=0,
                                  duration_sec=1)
        self.store.update_item_state(item, status="landed", head_sha=head)
        self.git("update-ref", "refs/remotes/origin/master", head)

    def prepare_flat_replacement(self):
        self.cfg = replace(self.cfg, reviewer_commands={"codex": ("unused",), "agy": ("unused",)})
        self.dispatcher = Dispatcher(self.cfg, self.store)
        children = recover_event_570(self.store)
        first, blocked, *_ = children

        base = self.commit("symbolic.rs", "fn extract_symbolic() {}\n")
        self.land(first, self.master, base)
        rejected = self.commit("compiler.rs", "use closure::refresh;\n")
        self.git("checkout", "--detach", base)
        old_seal = self.store.get_item(blocked).spec_sha256
        self.store.record_run_start(
            run_id="rejected", item=blocked, worktree_slug=blocked, round_number=3,
            arm_key="standard:terra:high:codex", pid=123, pgid=123, base_sha=base,
        )
        self.store.record_review_handoff(
            "rejected", head_sha=rejected, quota_delta_pct=0, input_tokens=0, cached_tokens=0,
            cache_write_tokens=0, output_tokens=0, est_cost_usd=0,
        )
        self.store.finish_run_record("rejected", status="failed", exit_code=1, failure_class="review_reject:bug")
        self.store.update_item_state(blocked, status="paused_diagnosis", round_count=3)
        review_id = self.store.record_review(
            run_id="rejected", item=blocked, reviewer_pool="agy", reviewer_model="astra",
            spec_sha256=old_seal, diff_sha256="d" * 64, verdict="reject", rejection_reason="bug",
            notes="Production imports point into closure.", duration_sec=1, review_base_sha=base,
            review_head_sha=rejected,
        )
        ruling_id = self.store.record_chair_ruling(
            run_id="rejected", item=blocked, stage="diff_review", spec_sha256=old_seal,
            chair_pool="codex", chair_model="sol", final_verdict="reject", rejection_reason="bug",
            upheld=[{"finding": "Separate opaque IDs from refs and package identity."},
                    {"finding": "Remove closure imports in compiler.rs and its callers."}],
            out_of_bounds=[], escalate_question=None, escalate_recommendation=None,
            chair_summary="Both findings upheld.", duration_sec=1,
        )
        event_id = self.store.add_inbox_event(
            category="factory_plumbing", item="_fleet", summary="Flat replacement required",
            detail=f"Replace {blocked} with independently reviewed patches, opaque IDs first.",
        )
        return children, base, rejected, event_id, review_id, ruling_id

    def terminal_multipart_patch(self):
        children, base, _, *evidence = self.prepare_flat_replacement()
        self.cfg = replace(self.cfg, pools={pool: PoolConfig(pool, max_slots=1) for pool in self.quotas})
        self.dispatcher = Dispatcher(self.cfg, self.store)
        patch_item, successor = "terminal-audit", "terminal-migration"
        patches = [dict(self.proposed_slice(item, 2, 3000), findings=[i])
                   for i, item in enumerate((patch_item, successor), 1)]
        test = {"package": "compiler", "harness": "lib", "name": "audit::retains_tokens"}

        def plan(**kwargs):
            prompt = kwargs["prompt_path"].read_text()
            reply = ({"patches": patches, "final_tests": [test]} if kwargs["suffix"] == "_draft" else
                     {"verdict": "approve", "notes": "Verified patch boundaries.",
                      "receipt": re.search(r"exact receipt ([a-f0-9]{64})", prompt)[1]})
            return kwargs["selected"][0], "planner", "high", json.dumps(reply)

        with patch("factory.flat_split._invoke_one_cli_reviewer", side_effect=plan):
            self.assertEqual(route(self.dispatcher, children[1], *evidence, quotas=self.quotas), [patch_item, successor])
        head = self.commit("audit.rs", "".join(f"fn audit_{i}() {{}}\n" for i in range(120)))
        worktree = self.cfg.worktrees_root / patch_item
        self.git("worktree", "add", "--detach", str(worktree), head)
        self.git("checkout", "--detach", base)
        diff = subprocess.check_output(["git", "-C", str(worktree), "diff", "--no-renames", base, head, "--"], text=True)
        parts = list(_review_parts(diff, 350))
        self.assertGreater(len(parts), 3)
        self.enterContext(patch("factory.reviewer.REVIEW_PART_CHARS", 350))
        row = self.store.get_item(patch_item)
        for run_id, round_number in (("previous-patch", 3), ("terminal-patch", 4)):
            self.store.record_run_start(
                run_id=run_id, item=patch_item, worktree_slug=patch_item, round_number=round_number,
                arm_key="standard:terra:high:codex", pool="codex", pid=125, pgid=125, base_sha=base,
            )
            self.store.finish_run_record(run_id, status="failed", exit_code=1,
                head_sha=head, failure_class="review_reject:bug")
        old_ruling = self.store.record_chair_ruling(
            run_id="previous-patch", item=patch_item, stage="diff_review", spec_sha256=row.spec_sha256,
            chair_pool="codex", chair_model="sol", final_verdict="reject", rejection_reason="bug",
            upheld=[{"finding": "Previous candidate only.", "directive": "Discard when superseded."}],
            out_of_bounds=[], escalate_question=None, escalate_recommendation=None,
            chair_summary="Different candidate.", duration_sec=1,
        )
        report = dict(run_id="terminal-patch", item=patch_item, reviewer_pool="agy", reviewer_model="astra",
                      spec_sha256=row.spec_sha256, verdict="reject", rejection_reason="bug", duration_sec=1)
        findings = ("Cfg exclusion consumes following production tokens.", "Precise capture hides imports.")
        for index, finding in enumerate(findings, 1):
            offset, _, body = parts[index - 1]
            receipt = hashlib.sha256(f"{base}:{head}:{offset}:".encode() + body.encode()).hexdigest()
            self.store.record_review(**report, diff_sha256=receipt,
                notes=f"Part {index} at {offset}: {finding}", update_item_verdict=False)
        offset, _, body = parts[2]
        incomplete = "[gate rewrote reviewer approve -> reject] Incomplete independent review of part 3: Sampled only."
        self.store.record_review(
            **(report | {"rejection_reason": "unverified_claim"}),
            diff_sha256=hashlib.sha256(f"{base}:{head}:{offset}:".encode() + body.encode()).hexdigest(),
            notes=f"Part 3 at {offset}: {incomplete}", update_item_verdict=False,
        )
        legacy = self.store.record_review(**report, diff_sha256=hashlib.sha256(diff.encode()).hexdigest(),
            notes=incomplete, review_base_sha=base, review_head_sha=head)
        self.store.update_item_state(patch_item, status="parked", round_count=4, consecutive_failures=4,
                                     park_reason="reached 4-round cap (progress assessment timed out)")
        cap_event = self.store.add_inbox_event(category="needs_you", item=patch_item, summary="Round cap reached",
                                              detail="Prior opportunity to assess progress timed out.")
        return patch_item, successor, legacy, old_ruling, cap_event, head, worktree, parts, findings

    def flat_plan_prompts(self, *, import_cycle):
        children, base, _, event_id, review_id, ruling_id = self.prepare_flat_replacement()
        if not import_cycle:
            self.store._conn.execute("UPDATE chair_rulings SET upheld_json=? WHERE id=?", (json.dumps(
                [{"finding": "Lint findings lose their source spans."},
                 {"finding": "The report type is not public."}]), ruling_id))
            self.store._conn.execute("UPDATE reviews SET notes='Spans drift in the Python linter.' WHERE id=?",
                                     (review_id,))
            self.store._conn.execute("UPDATE inbox_events SET detail=? WHERE id=?",
                                     (f"Replace {children[1]} with independently reviewed patches.", event_id))
            self.store._conn.commit()
        patches = [dict(self.proposed_slice(item, 2, 450_000), findings=[i])
                   for i, item in enumerate(("lint-spans", "lint-report"), 1)]
        for part in patches:
            part["scope"]["split_recommendation"] = "The engine and its callers change together."
        prompts = {}

        def plan(**kwargs):
            prompt = kwargs["prompt_path"].read_text()
            prompts[kwargs["suffix"]] = prompt
            reply = ({"patches": patches, "final_tests": [{"package": "compiler", "harness": "lib", "name": "a::b"}]}
                     if kwargs["suffix"] == "_draft" else
                     {"verdict": "approve", "notes": "Verified checkpoints.",
                      "receipt": re.search(r"exact receipt ([a-f0-9]{64})", prompt)[1]})
            return kwargs["selected"][0], "planner", "high", json.dumps(reply)

        with patch("factory.flat_split._invoke_one_cli_reviewer", side_effect=plan):
            # Oversized but justified patches are installed: the history adds no size cap.
            self.assertEqual(route(self.dispatcher, children[1], event_id, review_id, ruling_id, quotas=self.quotas),
                             ["lint-spans", "lint-report"])
        return prompts["_draft"], prompts["_review"]

    CYCLE_DRAFT = ("breaks the dependency cycle", "put the opaque IDs in the first patch",
                   "Assign each forbidden production import edge", "the production import edges they own")
    CYCLE_REVIEW = ("breaks the identified cycle with opaque IDs", "each forbidden production import edge has an assigned")

    def test_flat_plan_prompts_require_cycle_checkpoints_only_for_import_cycles(self):
        self.assertTrue(involves_import_cycle("Separate opaque IDs from refs."))
        self.assertTrue(involves_import_cycle("A circular import between closure and compiler."))
        self.assertFalse(involves_import_cycle("Lint findings lose spans; lifecycle hooks recycle buffers."))
        draft, review = self.flat_plan_prompts(import_cycle=True)
        for clause in self.CYCLE_DRAFT:
            self.assertIn(clause, draft)
        for clause in self.CYCLE_REVIEW:
            self.assertIn(clause, review)
        self.assertIn("## Repair History for", draft)
        self.assertIn("Does the remaining failure demonstrate an implementation defect", draft)
        self.assertIn("without inheriting their architecture", draft)

    def test_flat_plan_prompts_omit_cycle_checkpoints_for_non_cycle_repairs(self):
        draft, review = self.flat_plan_prompts(import_cycle=False)
        for clause in (*self.CYCLE_DRAFT, *self.CYCLE_REVIEW):
            self.assertNotIn(clause, draft)
            self.assertNotIn(clause, review)
        self.assertIn("clean, independently verifiable checkpoints that together deliver the sealed specs", draft)
        self.assertIn("Check that the patches deliver clean, independently verifiable checkpoints covering the "
                      "sealed specs and upheld findings.", review)
        self.assertIn("Does the remaining failure demonstrate an implementation defect", draft)
        self.assertIn("Lint findings lose their source spans.", draft)

    def test_terminal_multipart_recovery_resumes_timeout_and_authorizes_only_reviewed_flat_revision(self):
        item, _, source, old_ruling, cap_event, _, _, parts, historical = self.terminal_multipart_patch()
        before = self.store.list_items()
        paused = self.store.get_item(item)
        failed = self.store.get_run("terminal-patch")
        calls = []
        timeout = True
        chair_omits_finding = True

        def reviewer(**kwargs):
            prompt = kwargs["prompt_path"].read_text()
            if kwargs["review_stage"] == "review_chair":
                return (*kwargs["selected"][:2], "high", chair(prompt))
            part = re.search(r"Raw patch part (\d+),", prompt)
            index = int(part[1]) if part else 0
            calls.append(index)
            if index == 2 and timeout:
                raise subprocess.TimeoutExpired("fixture reviewer", 900)
            reply = {"verdict": "approve", "notes": "Read all changes."}
            if part:
                reply["reviewed_part"] = re.search(r'"reviewed_part":\s*"([a-f0-9]{64})"', prompt)[1]
            if index == 3:
                reply.update(verdict="reject", rejection_reason="bug", notes="Glob exports hide dependencies.")
            return (*kwargs["selected"][:2], "high", json.dumps(reply))

        def chair(prompt):
            self.assertNotIn("Previous candidate only.", prompt)
            self.assertNotIn("Sampled only.", prompt)
            reports = [f"Part 3 at {parts[2][0]}: Glob exports hide dependencies.",
                       *(f"Part {i} at {parts[i - 1][0]}: {finding}" for i, finding in enumerate(historical, 1))]
            for report in reports:
                self.assertIn(report, prompt)
            return json.dumps({"upheld": [{"finding": f"[R{i}] {report}", "directive": "Correct " + report}
                                          for i, report in enumerate(reports, 1) if i != 3 or not chair_omits_finding]})

        def steward(**kwargs):
            self.assertEqual(kwargs["run_id"], "terminal-patch")
            self.assertEqual(kwargs["avoid_pools"], ({"codex"},))
            prompt = kwargs["prompt_path"].read_text()
            for finding in historical:
                self.assertIn(finding, prompt)
            receipt = re.search(r"Include receipt ([a-f0-9]{64})", prompt)[1]
            return (*kwargs["selected"][:2], "high", json.dumps(dict(action="route_flat_patch", receipt=receipt,
                evidence="The complete review isolates the remaining audit defects.", fix_scope="Repair the audit and test each exclusion.")))

        self.enterContext(patch("factory.reviewer._invoke_one_cli_reviewer", side_effect=reviewer))
        checkpoint = self.enterContext(patch("factory.steward._invoke_one_cli_reviewer", side_effect=steward))
        lock_path = self.cfg.effective_runs_dir / "terminal-patch" / "review.lock"
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        with lock_path.open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertNotEqual(should_run_duty_audit(self.cfg, self.store, now=9_999)[1], MULTIPART_REVIEW_RECOVERY)
        self.assertEqual(self.run_terminal_multipart_audit(10_000)["status"], "review_incomplete")
        self.assertNotEqual(should_run_duty_audit(self.cfg, self.store, now=10_059)[1], MULTIPART_REVIEW_RECOVERY)
        self.assertEqual(self.store.latest_review_for_item(item)["id"], source)
        self.assertEqual(self.store.list_chair_rulings(run_id="terminal-patch"), [])
        timeout = False
        self.assertIn("every recovery finding", self.run_terminal_multipart_audit(10_060)["detail"])
        self.assertEqual(self.store.latest_review_for_item(item)["id"], source)
        chair_omits_finding = False
        evidence = self.run_terminal_multipart_audit(10_120)
        self.assertEqual(evidence["status"], "reviewed")
        checkpoint.assert_not_called()
        # A matching ruling alone cannot authorize a decision event or release the cap.
        withheld = self.store.add_inbox_event(category="audit", item=item, summary="Flat patch revision", detail="")
        with self.assertRaisesRegex(ValueError, "fresh matching Steward"):
            _pins(self.store, item, withheld, evidence["review_id"], evidence["ruling_id"])
        result = self.run_terminal_multipart_audit(10_121)
        self.assertEqual(result["status"], "authorized")
        checkpoint.assert_called_once()
        self.assertEqual(calls, [0, 1, 2, *range(2, len(parts) + 1)])
        self.assertEqual(self.store.list_items(), before)
        self.assertEqual(self.store.get_run("terminal-patch"), failed)
        self.assertNotEqual(result["ruling_id"], old_ruling)
        self.assertEqual(len(self.store.list_chair_rulings(run_id="terminal-patch")), 1)
        self.assertEqual(len(self.store.list_steward_actions(item=item)), 1)
        self.assertEqual(self.eligible(), [])

        event, review, ruling = (result[key] for key in ("event_id", "review_id", "ruling_id"))
        unrelated = self.store.add_inbox_event(category="audit", item=item, summary="Flat patch revision",
                                               detail="This is a different decision.")
        for bad_event, bad_ruling in ((cap_event, ruling), (unrelated, ruling), (event, old_ruling)):
            with self.assertRaises(ValueError):
                _pins(self.store, item, bad_event, review, bad_ruling)
        pins = _pins(self.store, item, event, review, ruling)
        self.assertEqual(pins["finding_count"], 3)
        self.assertIn("checkpoint", pins)
        self.assertIn(str((item, event, review, ruling)), duty_route_context(self.store, self.repo)[0])

        def revision(**kwargs):
            self.assertEqual(self.store.get_item(item), paused)
            prompt = kwargs["prompt_path"].read_text()
            if kwargs["suffix"] == "_draft":
                scopes = [{"kind": kind, "scope": self.proposed_slice(item, 2, 3000)["scope"],
                           "findings": [i], "acceptance": "Verify production tokens remain visible."}
                          for i, kind in enumerate(("audit", "ownership", "diagnostics"), 1)]
                reply = {"scopes": scopes, "final_tests": [
                    {"package": "compiler", "harness": "lib", "name": "audit::retains_tokens"},
                ]}
            else:
                reply = {"verdict": "approve", "notes": "Verified scope against the pinned patch.",
                         "receipt": re.search(r"exact receipt ([a-f0-9]{64})", prompt)[1]}
            return kwargs["selected"][0], "planner", "high", json.dumps(reply)

        def duty(trigger, prompt):
            self.assertEqual(trigger, SELF_REPAIR_WAKEUP)
            self.assertIn(str((item, event, review, ruling)), prompt)
            return json.dumps(dict(action="route_flat_replacement", item=item, event_id=event,
                                   review_id=review, ruling_id=ruling, fix_scope="Repair the three upheld defects."))

        with patch("factory.flat_split._invoke_one_cli_reviewer", side_effect=revision):
            routed = run_duty_audit(self.dispatcher, quotas=self.quotas, audit_fn=duty, now=10_122)
        self.assertEqual(routed["action"], "route_flat_replacement", routed)
        after = self.store.get_item(item)
        self.assertEqual((after.status, after.round_count, after.max_rounds), ("queued", 4, 5))
        self.assertEqual((after.spec_sha256, after.cap_lifted), (paused.spec_sha256, paused.cap_lifted))
        self.assertEqual([row for row in self.store.list_items() if row.item != item],
                         [row for row in before if row.item != item])
        self.assertEqual(self.store.get_run("terminal-patch"), failed)

    def authorized_checkpoint(self):
        """Authorize the Steward checkpoint for a round-cap-parked patch, as in the live incident."""
        item, _, _, _, _, _, _, parts, historical = self.terminal_multipart_patch()
        warning = "Proxy decision 89 requires explicit Chair adjudication of the unresolved warning."

        def reviewer(**kwargs):
            prompt = kwargs["prompt_path"].read_text()
            if kwargs["review_stage"] == "review_chair":
                reports = [f"Part 3 at {parts[2][0]}: {warning}",
                           *(f"Part {i} at {parts[i - 1][0]}: {text}" for i, text in enumerate(historical, 1))]
                reply = {"upheld": [{"finding": f"[R{i}] {text}", "directive": "Correct " + text}
                                    for i, text in enumerate(reports, 1)]}
                return (*kwargs["selected"][:2], "high", json.dumps(reply))
            part = re.search(r"Raw patch part (\d+),", prompt)
            reply = {"verdict": "approve", "notes": "Read all changes."}
            if part:
                reply["reviewed_part"] = re.search(r'"reviewed_part":\s*"([a-f0-9]{64})"', prompt)[1]
            if part and int(part[1]) == 3:
                reply.update(verdict="reject", rejection_reason="bug", notes=warning)
            return (*kwargs["selected"][:2], "high", json.dumps(reply))

        def steward(**kwargs):
            receipt = re.search(r"Include receipt ([a-f0-9]{64})", kwargs["prompt_path"].read_text())[1]
            return (*kwargs["selected"][:2], "high", json.dumps(dict(
                action="route_flat_patch", receipt=receipt, evidence="The review isolates the remaining defects.",
                fix_scope="Repair the audit and diagnostics defects.")))

        with (patch("factory.reviewer._invoke_one_cli_reviewer", side_effect=reviewer),
              patch("factory.steward._invoke_one_cli_reviewer", side_effect=steward)):
            self.run_terminal_multipart_audit(10_000)
            result = self.run_terminal_multipart_audit(10_001)
        self.assertEqual(result["status"], "authorized")
        return item, *(result[key] for key in ("event_id", "review_id", "ruling_id")), warning

    def install_revision(self, item, event, review, ruling):
        def revision(**kwargs):
            prompt = kwargs["prompt_path"].read_text()
            if kwargs["suffix"] == "_draft":
                scope = self.proposed_slice(item, 2, 3000)["scope"]
                reply = {"scopes": [{"kind": kind, "scope": scope, "findings": found, "acceptance": f"Verify {kind}."}
                                    for kind, found in (("audit", [1, 3]), ("ownership", [2]), ("diagnostics", []))],
                         "final_tests": [{"package": "compiler", "harness": "lib", "name": "audit::retains_tokens"}]}
            else:
                reply = {"verdict": "approve", "notes": "Verified scope against the pinned patch.",
                         "receipt": re.search(r"exact receipt ([a-f0-9]{64})", prompt)[1]}
            return kwargs["selected"][0], "planner", "high", json.dumps(reply)

        with patch("factory.flat_split._invoke_one_cli_reviewer", side_effect=revision):
            self.assertEqual(route(self.dispatcher, item, event, review, ruling, quotas=self.quotas), [item])
        installed = self.store.get_item(item)
        self.assertEqual((installed.status, installed.round_count, installed.max_rounds), ("queued", 4, 5))

    def installed_checkpoint_revision(self):
        item, event, review, ruling, warning = evidence = self.authorized_checkpoint()
        self.install_revision(item, event, review, ruling)
        return evidence

    def late_retrospective(self):
        """Reproduce the pause the round-four retrospective wrote after installation, before this repair."""
        with patch("factory.patch_recovery.covering_revision", return_value=None):
            run_retrospective_for_run(
                self.cfg, self.store, self.store.get_run("terminal-patch"),
                invoke=lambda *_args, **_kwargs: (self.split_response([]), "codex", "terra"),
            )

    def dispatch_batch(self):
        real = self.dispatcher.dispatch_one
        self.packets = getattr(self, "packets", [])

        def launch(item, **kwargs):
            run = real(item, launcher=lambda *_: (4100, 4100), **kwargs)
            self.packets.append(run.worker_packet)
            return run

        with patch.object(self.dispatcher, "dispatch_one", side_effect=launch):
            return self.dispatcher._dispatch_eligible_batch(
                quotas=self.quotas, host_overloaded=False, explicit_base_sha=self.master,
                cached_default_base=[], now=None,
            )

    def recovery_state(self):
        return [self.store._conn.execute(f"SELECT * FROM {table} ORDER BY 1, 2").fetchall()
                for table in ("work_items", "runs", "inbox_events", "retrospectives", "flat_split_patch_revisions",
                              "self_repair_recoveries")]

    def snapshot(self):
        copy = sqlite3.connect(":memory:")
        self.store._conn.backup(copy)
        self.addCleanup(copy.close)
        return copy

    def test_installed_revision_is_its_failures_recovery_disposition_and_dispatches_once(self):
        item, event, review, ruling, warning = self.installed_checkpoint_revision()
        failed = self.store.get_run("terminal-patch")
        payload = json.loads(self.store._conn.execute(
            "SELECT payload_json FROM flat_split_patch_revisions WHERE event_id=?", (event,)).fetchone()[0])
        others = [row for row in self.store.list_items() if row.item != item]
        # The recovery covers the exact failure, so no retrospective can contradict it.
        self.assertEqual(needs_retrospective(self.store, item)["run_id"], "terminal-patch")
        self.assertIsNone(needs_retrospective(self.store, item, repo=self.repo))
        with patch("factory.retrospective._default_invoke_facilitator", side_effect=AssertionError("stale diagnosis")):
            self.assertEqual(len(self.dispatch_batch()), 1)
        dispatched = self.store.get_item(item)
        self.assertEqual((dispatched.status, dispatched.round_count, dispatched.max_rounds), ("running", 5, 5))
        started = self.store.list_runs_for_item(item, limit=1)[0]
        self.assertEqual((started["round_number"], started["base_sha"]), (5, payload["base"]))
        self.assertEqual(self.store._conn.execute("SELECT COUNT(*) FROM retrospectives").fetchone()[0], 0)
        self.assertEqual(self.store._conn.execute("SELECT COUNT(*) FROM flat_split_patch_revisions").fetchone()[0], 1)
        self.assertEqual(self.store._conn.execute("SELECT COUNT(*) FROM retrospective_splits").fetchone()[0], 2)
        self.assertEqual([row for row in self.store.list_items() if row.item != item], others)
        self.assertEqual(self.store.get_run("terminal-patch"), failed)
        # The worker keeps all three ordered scopes and every upheld finding, including the Proxy warning.
        packet = self.packets[-1]
        self.assertEqual([packet.index(f'"kind": "{kind}"') for kind in ("audit", "ownership", "diagnostics")],
                         sorted(packet.index(f'"kind": "{kind}"') for kind in ("audit", "ownership", "diagnostics")))
        self.assertIn("Verify each scope in order on the same buildable candidate", packet)
        self.assertIn(warning, packet)
        self.assertEqual((payload["pins"]["review"], payload["pins"]["ruling"]), (review, ruling))
        self.assertEqual(len(payload["pins"]["upheld"]), 3)
        # Later ticks add nothing, and a later failure still gets its own retrospective.
        before = self.recovery_state()
        self.assertEqual(self.dispatch_batch(), [])
        self.assertEqual(restore_superseded_recoveries(self.store, self.repo), [])
        self.assertEqual(self.recovery_state(), before)
        self.store.finish_run_record(started["run_id"], status="failed", exit_code=1, head_sha="a" * 40,
                                     failure_class="review_reject:bug")
        self.assertEqual(needs_retrospective(self.store, item, repo=self.repo)["run_id"], started["run_id"])

    def test_late_retrospective_cannot_overwrite_an_installed_revision(self):
        item, event, review, ruling, _ = self.authorized_checkpoint()
        run = self.store.get_run("terminal-patch")
        slices = [dict(self.proposed_slice(name, 2, 3000), depends_on=[]) for name in ("nested-a", "nested-b")]
        authorized = self.snapshot()
        for disposition in ("spec_conflict", "item_fix", "split_item", "factory_or_harness_fix"):
            for arrival in ("before", "during"):
                with self.subTest(disposition=disposition, revision=arrival):
                    response = json.loads(self.split_response(slices if disposition == "split_item" else []))
                    response.update(disposition=disposition, pattern_key=f"late_{disposition}")

                    def facilitate(*_args, **_kwargs):
                        if arrival == "during":
                            self.install_revision(item, event, review, ruling)
                        return json.dumps(response), "codex", "terra"

                    if arrival == "before":
                        self.install_revision(item, event, review, ruling)
                    installed = self.store.get_item(item)
                    events = self.store.list_inbox_events()
                    with patch("factory.self_repair.execute_factory_self_repair",
                               side_effect=AssertionError("diagnosis of a recovered failure")):
                        result = run_retrospective_for_run(
                            self.cfg, self.store, run, invoke=facilitate, enable_self_repair=True, max_split_depth=2,
                        )
                    after = self.store.get_item(item)
                    self.assertEqual(result["status"], "concluded")
                    self.assertNotIn("created_slices", result)
                    self.assertEqual((after.status, after.round_count, after.max_rounds), ("queued", 4, 5))
                    self.assertTrue(after.diagnosis_note.startswith("Reviewed flat patch revision "))
                    if arrival == "before":
                        self.assertEqual(after, installed)
                    self.assertEqual([e for e in self.store.list_inbox_events() if e["category"] == "needs_you"
                                      and e["item"] == item and e["summary"].startswith("Retro")],
                                     [e for e in events if e["category"] == "needs_you"
                                      and e["item"] == item and e["summary"].startswith("Retro")])
                    self.assertEqual(self.store._conn.execute("SELECT COUNT(*) FROM retrospective_splits").fetchone()[0], 2)
                    self.assertEqual(self.store._conn.execute("SELECT COUNT(*) FROM flat_split_patch_revisions").fetchone()[0], 1)
                    self.assertIsNone(needs_retrospective(self.store, item, repo=self.repo))
                    authorized.backup(self.store._conn)

    def test_paused_revision_is_restored_once_after_validating_every_pin(self):
        item, event, review, ruling, _ = self.installed_checkpoint_revision()
        payload = json.loads(self.store._conn.execute(
            "SELECT payload_json FROM flat_split_patch_revisions WHERE event_id=?", (event,)).fetchone()[0])
        installed = self.store.get_item(item)
        self.late_retrospective()
        paused = self.store.get_item(item)
        pause, = [row for row in self.store.list_inbox_events(unresolved_only=True)
                  if row["category"] == "needs_you" and row["item"] == item
                  and row["summary"].startswith("Retrospective stopped retries")]
        self.assertEqual((paused.status, paused.max_rounds, paused.round_count), ("paused_diagnosis", 5, 4))
        self.assertEqual(self.eligible(), [])
        before_revisions = self.store._conn.execute("SELECT * FROM flat_split_patch_revisions").fetchall()
        before_other = [row for row in self.store.list_items() if row.item != item]
        self.assertEqual(self.dispatch_batch(), [self.store.list_runs_for_item(item, limit=1)[0]["run_id"]])
        run = self.store.list_runs_for_item(item, limit=1)[0]
        self.assertEqual((run["round_number"], run["base_sha"]), (5, payload["base"]))
        self.assertEqual(self.store.get_item(item).max_rounds, 5)
        resolved = self.store._conn.execute("SELECT * FROM inbox_events WHERE id=?", (pause["id"],)).fetchone()
        self.assertEqual(resolved["resolved"], 1)
        for evidence in (f"inbox #{event}", payload["pins"]["rejected_head"], f"review #{review}",
                         f"ruling #{ruling}", payload["base"], digest(payload)):
            self.assertIn(evidence, resolved["resolution"])
        self.assertEqual(self.store._conn.execute("SELECT * FROM flat_split_patch_revisions").fetchall(), before_revisions)
        self.assertEqual([row for row in self.store.list_items() if row.item != item], before_other)
        self.assertEqual(self.store.get_run("terminal-patch")["status"], "failed")
        self.assertIn(installed.diagnosis_note, self.store.get_item(item).diagnosis_note)
        # Repeated ticks and a second stale pause cannot restore it again.
        self.assertEqual(self.dispatch_batch(), [])
        self.store.finish_run_record(run["run_id"], status="stopped", exit_code=-15)
        self.store.update_item_state(item, status="paused_diagnosis", diagnosis_note=paused.diagnosis_note)
        self.store.add_inbox_event(category="needs_you", item=item, summary=pause["summary"], detail=pause["detail"])
        self.assertEqual(restore_superseded_recoveries(self.store, self.repo), [])
        self.assertEqual(self.store.get_item(item).status, "paused_diagnosis")

    def test_restore_refuses_stale_pins_intervening_holds_and_exhausted_attempts(self):
        item, event, review, ruling, _ = self.installed_checkpoint_revision()
        owner = self.store._conn.execute("SELECT target FROM flat_split_patches WHERE item=?", (item,)).fetchone()[0]
        seal = self.store.get_item(item).spec_sha256
        installed_state = self.snapshot()
        # Only the exact failure is covered, not an earlier failure of the same candidate.
        self.assertIsNotNone(covering_revision(self.store, self.repo, self.store.get_run("terminal-patch")))
        self.assertIsNone(covering_revision(self.store, self.repo, self.store.get_run("previous-patch")))
        master = self.git("rev-parse", "refs/remotes/origin/master")
        unrelated = self.git("commit-tree", f"{master}^{{tree}}", "-m", "unrelated history")

        def sql(statement, *args):
            def apply():
                with self.store._conn:
                    self.store._conn.execute(statement, args)
            return apply

        def newer_review():
            self.store.record_review(
                run_id="terminal-patch", item=item, reviewer_pool="agy", reviewer_model="astra", spec_sha256=seal,
                diff_sha256="e" * 64, verdict="reject", rejection_reason="bug", notes="Newer review.", duration_sec=1)

        def newer_ruling():
            self.store.record_chair_ruling(
                run_id="terminal-patch", item=item, stage="diff_review", spec_sha256=seal, chair_pool="codex",
                chair_model="sol", final_verdict="reject", rejection_reason="bug", upheld=[{"finding": "Newer."}],
                out_of_bounds=[], escalate_question=None, escalate_recommendation=None, chair_summary="Newer.",
                duration_sec=1)

        def newer_run():
            self.store.record_run_start(run_id="newer", item=item, worktree_slug=item, round_number=5,
                                        arm_key="standard:terra:high:codex", pid=126, pgid=126, base_sha=master)
            self.store.finish_run_record("newer", status="stopped", exit_code=-15)
            self.store.update_item_state(item, status="paused_diagnosis")

        def new_question():
            self.store.add_inbox_event(category="needs_you", item=item, summary="Doug asks", detail="Hold.")

        def master_moves():
            self.git("update-ref", "refs/remotes/origin/master", unrelated)

        lock = ("INSERT INTO worktree_locks VALUES (?,?,?,?,?,?,?)", item, item, "w", 1, 1, 1, 1.0)
        # Each entry: mutation, whether it also invalidates the revision's coverage of the failed run.
        cases = {
            "newer review": (newer_review, True),
            "newer ruling": (newer_ruling, True),
            "rewritten diff receipt": (sql("UPDATE reviews SET diff_sha256=? WHERE id=?", "f" * 64, review), True),
            "rewritten decision": (sql("UPDATE inbox_events SET detail='Changed' WHERE id=?", event), True),
            "resealed slice": (sql("UPDATE work_items SET spec_sha256=? WHERE item=?", "1" * 64, item), True),
            "changed outer spec": (sql("UPDATE work_items SET spec_sha256=? WHERE item=?", "2" * 64, PARENT), True),
            "moved predecessor": (master_moves, True),
            "released plan hold": (sql("UPDATE work_items SET status='queued' WHERE item=?", owner), False),
            "completed plan": (sql("UPDATE retrospective_splits SET completion_review_json='{}' WHERE parent=?", owner), False),
            "released outer hold": (sql("UPDATE work_items SET park_reason='moved on' WHERE item=?", PARENT), False),
            "other diagnosis": (sql("UPDATE work_items SET diagnosis_note='[Duty Officer] hold' WHERE item=?", item), False),
            "new question": (new_question, False),
            "answered pause": (sql("UPDATE inbox_events SET resolved=1, resolution='doug' WHERE item=? AND summary LIKE 'Retro%'", item), False),
            "item lock": (sql(*lock), False),
            "worktree lock": (sql("INSERT INTO worktree_locks VALUES (?,?,?,?,?,?,?)", "terminal-audit", "other", "w", 1, 1, 1, 1.0), False),
            "newer run": (newer_run, False),
            "used attempt": (sql("UPDATE work_items SET max_rounds=4 WHERE item=?", item), False),
            "different authorized attempt": (sql("UPDATE work_items SET max_rounds=6 WHERE item=?", item), False),
            "later failure count": (sql("UPDATE work_items SET consecutive_failures=1 WHERE item=?", item), False),
        }
        for name, (mutate, breaks_coverage) in cases.items():
            with self.subTest(name, stage="coverage"):
                mutate()
                covered = needs_retrospective(self.store, item, repo=self.repo)
                self.assertEqual(covered is not None, breaks_coverage, name)
                installed_state.backup(self.store._conn)
                self.git("update-ref", "refs/remotes/origin/master", master)
        self.late_retrospective()
        paused_state = self.snapshot()
        for name, (mutate, _) in cases.items():
            with self.subTest(name, stage="restore"):
                mutate()
                before = list(self.store._conn.iterdump())
                self.assertEqual(restore_superseded_recoveries(self.store, self.repo), [], name)
                self.assertEqual(list(self.store._conn.iterdump()), before, name)
                paused_state.backup(self.store._conn)
                self.git("update-ref", "refs/remotes/origin/master", master)
        self.assertEqual(restore_superseded_recoveries(self.store, self.repo), [item])

    def test_self_repair_recovery_of_an_installed_patch_requires_its_own_run_at_the_reviewed_base(self):
        item, event, *_ = self.installed_checkpoint_revision()
        base = json.loads(self.store._conn.execute(
            "SELECT payload_json FROM flat_split_patch_revisions WHERE event_id=?", (event,)).fetchone()[0])["base"]
        self.late_retrospective()
        duty = self.store.add_inbox_event(category="factory_plumbing", item="_fleet", summary="Factory bug",
                                          detail="Stale retrospective paused the installed patch.")
        record_pending_recovery(self.store, repair_id="repair", event_id=duty, item=item,
                                baseline_status="paused_diagnosis", commit_sha="c" * 40, requires_flat_patches=True,
                                now=time.time())

        def pending():
            return self.store._conn.execute("SELECT status FROM self_repair_recoveries").fetchone()[0]

        # The generic tracker waits for child patches that an installed patch never has.
        self.assertEqual(reconcile_self_repair_recoveries(self.store), [])
        reconcile_patch_recoveries(self.store, self.repo)
        self.assertEqual(pending(), "awaiting_recovery")
        waiting = self.snapshot()
        self.store.record_run_start(run_id="wrong-base", item=item, worktree_slug="wrong", round_number=5,
                                    arm_key="standard:terra:high:codex", pid=127, pgid=127, base_sha=self.master)
        reconcile_patch_recoveries(self.store, self.repo)
        self.assertEqual(pending(), "awaiting_recovery")
        waiting.backup(self.store._conn)
        real = self.dispatcher.dispatch_one
        with patch.object(self.dispatcher, "dispatch_one",
                          side_effect=lambda name, **kwargs: real(name, launcher=lambda *_: (4100, 4100), **kwargs)):
            summary = self.dispatcher.tick(base_sha=self.master, quotas=self.quotas, host_overloaded=False)
        self.assertEqual(len(summary.dispatched), 1)
        self.assertEqual(pending(), "recovered")
        resolved = self.store._conn.execute("SELECT resolved, resolution FROM inbox_events WHERE id=?", (duty,)).fetchone()
        self.assertEqual(tuple(resolved), (1, "duty_self_repair_recovered:" + "c" * 12))
        self.assertEqual(reconcile_self_repair_recoveries(self.store), [])
        self.assertEqual(self.store.get_run(summary.dispatched[0])["base_sha"], base)

    def run_terminal_multipart_audit(self, now):
        # This is the trigger and forced entry point used by the detached Duty process.
        due, trigger = should_run_duty_audit(self.cfg, self.store, now=now)
        self.assertEqual((due, trigger), (True, MULTIPART_REVIEW_RECOVERY))
        audit = run_duty_audit(self.dispatcher, force=True, trigger_reason_override=trigger,
                               quotas=self.quotas, now=now)
        self.assertEqual(audit["action"], "recover_multipart_review", audit)
        return audit["multipart_recovery"]

    def test_terminal_multipart_recovery_waits_for_disk_capacity_without_spending_an_attempt(self):
        _, _, source, _, _, _, worktree, _, _ = self.terminal_multipart_patch()
        script = worktree / "dev/scripts/check-extended-quality.py"
        script.parent.mkdir(parents=True, exist_ok=True)
        script.write_text("raise SystemExit(0)\n")
        cfg = replace(self.cfg, cargo_offload_dir=self.cfg.worktrees_root / "cargo")
        free_bytes = 16 * 1024**3
        with patch("factory.worker.shutil.disk_usage", side_effect=lambda _: SimpleNamespace(free=free_bytes)):
            self.assertIsNone(due_recovery(cfg, self.store, now=10_000))
            self.assertNotEqual(should_run_duty_audit(cfg, self.store, now=10_000)[1], MULTIPART_REVIEW_RECOVERY)
            self.assertFalse(self.store.get_flag("multipart_review_recovery:terminal-patch"))
            self.assertIsNotNone(self.store.open_landing_capacity_incident())
            free_bytes = 50 * 1024**3
            self.assertEqual(due_recovery(cfg, self.store, now=10_001)[0], source)
        self.assertIsNone(self.store.open_landing_capacity_incident())

    def test_terminal_multipart_recovery_refuses_stale_worktree(self):
        item, _, source, _, _, _, worktree, _, _ = self.terminal_multipart_patch()
        before = self.store.get_item(item)
        (worktree / "untracked").write_text("changed")
        with patch("factory.reviewer._invoke_one_cli_reviewer") as invoke:
            result = self.run_terminal_multipart_audit(10_000)
            invoke.assert_not_called()
        self.assertEqual(result["status"], "stale")
        self.assertIn("worktree no longer matches", result["detail"])
        self.assertEqual(self.store.get_item(item), before)
        self.assertEqual(self.store.latest_review_for_item(item)["id"], source)
        self.assertEqual(self.store.list_chair_rulings(run_id="terminal-patch"), [])
        self.assertNotEqual(should_run_duty_audit(self.cfg, self.store, now=12_000)[1], MULTIPART_REVIEW_RECOVERY)

    def test_terminal_multipart_recovery_excludes_active_diagnosis_and_adjudicated_candidates(self):
        item, _, _, old_ruling, _, _, _, _, _ = self.terminal_multipart_patch()
        parked = self.store.get_item(item)
        self.store.update_item_state(item, status="paused_diagnosis")
        self.assertNotEqual(should_run_duty_audit(self.cfg, self.store, now=10_000)[1], MULTIPART_REVIEW_RECOVERY)
        self.store.update_item_state(item, status=parked.status, park_reason=parked.park_reason)
        self.assertEqual(should_run_duty_audit(self.cfg, self.store, now=10_001)[1], MULTIPART_REVIEW_RECOVERY)
        with self.store._conn:
            self.store._conn.execute("UPDATE chair_rulings SET run_id='terminal-patch' WHERE id=?", (old_ruling,))
        self.assertNotEqual(should_run_duty_audit(self.cfg, self.store, now=10_002)[1], MULTIPART_REVIEW_RECOVERY)

    def test_terminal_multipart_recovery_does_not_retry_exhausted_checkpoint(self):
        item, _, _, _, _, _, _, _, _ = self.terminal_multipart_patch()
        before = self.store.get_item(item)
        events = self.store.list_inbox_events()

        def reviewer(**kwargs):
            prompt = kwargs["prompt_path"].read_text()
            if kwargs["review_stage"] == "review_chair":
                reply = {"upheld": [
                    {"finding": "[R1] Cfg exclusion consumes following production tokens.", "directive": "Bound exclusion."},
                    {"finding": "[R2] Precise capture hides imports.", "directive": "Retain imports."},
                ]}
            else:
                receipt = re.search(r'"reviewed_part":\s*"([a-f0-9]{64})"', prompt)
                reply = dict(verdict="approve", notes="Read all changes.", reviewed_part=receipt[1] if receipt else "")
            return (*kwargs["selected"][:2], "high", json.dumps(reply))

        with patch("factory.reviewer._invoke_one_cli_reviewer", side_effect=reviewer):
            evidence = self.run_terminal_multipart_audit(10_000)
        self.assertEqual(evidence["status"], "reviewed")
        with patch("factory.steward._invoke_one_cli_reviewer",
                   side_effect=subprocess.TimeoutExpired("fixture Steward", 900)) as steward:
            result = self.run_terminal_multipart_audit(10_001)
            self.assertEqual(result["status"], "checkpoint_exhausted")
            self.assertNotEqual(should_run_duty_audit(self.cfg, self.store, now=12_000)[1], MULTIPART_REVIEW_RECOVERY)
            steward.assert_called_once()
        self.assertEqual(self.store.list_inbox_events(), events)
        self.assertEqual(self.store.get_item(item), before)
        self.assertEqual(self.store.latest_review_for_item(item)["id"], result["review_id"])
        self.assertEqual(self.eligible(), [])

    def approving_reviewers(self, parts, historical, *, ruling="approve"):
        """Every raw part is read and attested; the Chair rules on the historical findings per `ruling`."""
        calls = []

        def reviewer(**kwargs):
            calls.append(kwargs["review_stage"])
            if kwargs["review_stage"] == "review_chair":
                reports = [f"[R{i}] Part {i} at {parts[i - 1][0]}: {text}" for i, text in enumerate(historical, 1)]
                if ruling == "approve":
                    reply = {"out_of_bounds": [dict(topic=f"later-{i}", finding=text, why_out_of_bounds="Later spec.")
                                               for i, text in enumerate(reports, 1)]}
                elif ruling == "escalate":
                    reply = {"escalate": dict(question_for_doug=" ".join(reports), recommendation="Ask the owner.")}
                else:
                    reply = {"upheld": [dict(finding=text, directive="Correct " + text) for text in reports]}
                return (*kwargs["selected"][:2], "high", json.dumps(reply))
            receipt = re.search(r'"reviewed_part":\s*"([a-f0-9]{64})"', kwargs["prompt_path"].read_text())
            reply = dict(verdict="approve", notes="Read all changes.", reviewed_part=receipt[1] if receipt else "")
            return (*kwargs["selected"][:2], "high", json.dumps(reply))

        self.enterContext(patch("factory.reviewer._invoke_one_cli_reviewer", side_effect=reviewer))
        return calls

    def assert_queued_for_landing(self, item, head, result):
        row = self.store.get_item(item)
        self.assertEqual(result["status"], "promoted", result)
        self.assertEqual((row.status, row.review_verdict, row.review_reason, row.park_reason, row.diagnosis_note),
                         ("ready_to_land", "approve", "none", None, None))
        self.assertEqual((row.consecutive_failures, row.round_count, row.head_sha, row.branch_ref),
                         (0, 4, head, f"refs/heads/factory/{item}"))
        run = self.store.get_run("terminal-patch")
        self.assertEqual((run["status"], run["exit_code"], run["failure_class"], run["head_sha"]),
                         ("succeeded", 0, None, head))
        self.assertEqual(self.store.landing_review(row)["id"], result["review_id"])
        state = json.loads(self.store.get_flag("multipart_review_recovery:terminal-patch"))
        self.assertEqual((state["status"], state["review_id"], state["ruling_id"]),
                         ("promoted", result["review_id"], result["ruling_id"]))

    def test_independently_approved_multipart_recovery_is_queued_for_the_normal_landing_gate(self):
        item, _, source, old_ruling, _, head, worktree, parts, historical = self.terminal_multipart_patch()
        # The live worker checks its candidate out on its Factory branch.
        subprocess.run(["git", "-C", str(worktree), "checkout", "-q", "-B", f"factory/{item}"], check=True)
        calls = self.approving_reviewers(parts, historical)
        before_run, before_items = self.store.get_run("terminal-patch"), self.store.list_items()
        due = due_recovery(self.cfg, self.store, now=10_000)
        self.assertEqual(due[0], source)

        result = self.run_terminal_multipart_audit(10_000)
        self.assert_queued_for_landing(item, head, result)
        self.assertIn("review_chair", calls)
        ruling, = self.store.list_chair_rulings(run_id="terminal-patch")
        self.assertEqual((ruling["id"], ruling["final_verdict"]), (result["ruling_id"], "approve"))
        self.assertNotEqual(ruling["id"], old_ruling)
        run = self.store.get_run("terminal-patch")
        self.assertEqual({k: v for k, v in run.items() if k not in {"status", "exit_code", "failure_class"}},
                         {k: v for k, v in before_run.items() if k not in {"status", "exit_code", "failure_class"}})
        self.assertEqual([row for row in self.store.list_items() if row.item != item],
                         [row for row in before_items if row.item != item])
        # A promoted recovery is never selected, claimed or promoted again.
        asked = len(calls)
        self.assertIsNone(due_recovery(self.cfg, self.store, now=20_000))
        self.assertNotEqual(should_run_duty_audit(self.cfg, self.store, now=20_000)[1], MULTIPART_REVIEW_RECOVERY)
        self.assertEqual(recover_multipart_review(self.dispatcher, *due, now=20_000), {"status": "not_due"})
        self.assertEqual(len(calls), asked)
        self.assert_queued_for_landing(item, head, result)

        # The ordinary landing gate then takes the exact approved patch.
        gated = []

        def gate(rows):
            gated.extend((row.item, self.store.landing_review(row)["id"]) for row in rows)
            return 0, "f" * 40, ["audit.rs"], 0, 0

        outcome = self.dispatcher.land_ready_batch(merge_and_gate_fn=gate)
        self.assertEqual((outcome.landed, gated), (True, [(item, result["review_id"])]))
        self.assertEqual(self.store.get_item(item).status, "landed")

    def test_closed_approval_is_promoted_later_without_asking_any_reviewer_again(self):
        item, _, _, _, _, head, _, parts, historical = self.terminal_multipart_patch()
        calls = self.approving_reviewers(parts, historical)
        parked, failed = self.store.get_item(item), self.store.get_run("terminal-patch")
        # No local Factory branch holds the approved head, so the approval is recorded but not promoted.
        closed = self.run_terminal_multipart_audit(10_000)
        self.assertEqual(closed["status"], "review_closed")
        self.assertIn("No local branch", closed["detail"])
        self.assertEqual((self.store.get_item(item), self.store.get_run("terminal-patch")), (parked, failed))
        self.assertIsNone(self.store.landing_review(replace(parked, head_sha=head)))
        asked = len(calls)
        self.assertGreater(asked, 0)
        self.assertNotEqual(should_run_duty_audit(self.cfg, self.store, now=10_001)[1], MULTIPART_REVIEW_RECOVERY)

        # Closed approvals recorded before promotion existed look exactly like this one.
        self.git("branch", f"factory/{item}", head)
        result = self.run_terminal_multipart_audit(10_060)
        self.assert_queued_for_landing(item, head, result)
        self.assertEqual((result["review_id"], result["ruling_id"]),
                         (closed["review_id"], closed["ruling_id"]))
        self.assertEqual(len(calls), asked)
        self.assertIsNone(due_recovery(self.cfg, self.store, now=20_000))

    def test_approved_recovery_waits_for_stop_branch_worktree_and_landing_evidence(self):
        item, _, _, _, _, head, worktree, parts, historical = self.terminal_multipart_patch()
        calls = self.approving_reviewers(parts, historical)
        base = self.store.get_run("terminal-patch")["base_sha"]
        self.git("branch", f"factory/{item}", head)
        parked, failed = self.store.get_item(item), self.store.get_run("terminal-patch")
        self.store.record_proxy_decision(
            item=item, run_id=None, source_role="factory_steward", question="Keep repairing?",
            decision_made="Do not authorize further incremental repair under the current plan until an approved "
                          "amendment or replacement lands.",
            why="Repeated failure", undo_how="Override at review", now=time.time())

        def refused(now, detail):
            result = self.run_terminal_multipart_audit(now)
            self.assertEqual(result["status"], "review_closed", result)
            self.assertIn(detail, result["detail"])
            self.assertEqual((self.store.get_item(item), self.store.get_run("terminal-patch")), (parked, failed))
            self.assertIsNone(self.store.landing_review(replace(parked, head_sha=head)))
            return json.loads(self.store.get_flag("multipart_review_recovery:terminal-patch"))

        # An active owner stop is never overridden, and waiting on it is not a failed attempt.
        self.assertNotIn("promotion_attempts", refused(10_000, "forbids further incremental repair"))
        self.assertIsNone(due_recovery(self.cfg, self.store, now=10_100))
        asked = len(calls)
        with self.store._conn:
            self.store._conn.execute("UPDATE proxy_decisions SET status='deferred'")

        (worktree / "untracked").write_text("changed")
        self.assertEqual(refused(10_100, "worktree no longer matches")["promotion_attempts"], 1)
        (worktree / "untracked").unlink()
        self.git("branch", "-f", f"factory/{item}", base)
        self.assertEqual(refused(10_160, "No local branch")["promotion_attempts"], 2)
        self.git("branch", "-f", f"factory/{item}", head)
        # An approval that the landing gate would not select is rolled back whole.
        with self.store._conn:
            self.store._conn.execute(
                "INSERT INTO reviews(run_id,item,stage,reviewer_pool,reviewer_model,spec_sha256,diff_sha256,verdict,"
                "rejection_reason,notes,duration_sec,created_at,review_base_sha,review_head_sha) "
                "VALUES('terminal-patch',?,'diff_review_coverage','agy','astra',?,?,'approve','none','Later',1,?,?,?)",
                (item, parked.spec_sha256, "c" * 64, time.time(), base, head))
        self.assertEqual(refused(10_220, "landing gate would not select")["promotion_attempts"], 3)
        # Retries are bounded, and nothing was reviewed again.
        self.assertIsNone(due_recovery(self.cfg, self.store, now=30_000))
        self.assertNotEqual(should_run_duty_audit(self.cfg, self.store, now=30_000)[1], MULTIPART_REVIEW_RECOVERY)
        self.assertEqual(len(calls), asked)

    def test_approval_closed_before_spec_change_stamps_is_reclaimed_and_lands(self):
        item, successor, _, _, _, head, worktree, parts, historical = self.terminal_multipart_patch()
        subprocess.run(["git", "-C", str(worktree), "checkout", "-q", "-B", f"factory/{item}"], check=True)
        calls = self.approving_reviewers(parts, historical)

        def alerted():
            return item in [event["item"] for event in self.store.list_open_needs_you()]

        self.assertTrue(alerted())
        # Rows sealed before the column existed hold NULL after migration.
        with self.store._conn:
            self.store._conn.execute("UPDATE work_items SET spec_changed_at=NULL")
        # Record the approval as the earlier code did: no promotion, and no `spec_changed_at` in the row pin.
        with patch("factory.multipart_recovery.asdict",
                   lambda row: {k: v for k, v in asdict(row).items() if k != "spec_changed_at"}), \
             patch("factory.multipart_recovery._promote_approved_recovery",
                   lambda *args, **_: {"status": "review_closed"}):
            self.assertEqual(self.run_terminal_multipart_audit(10_000), {"status": "review_closed"})
        asked, parked = len(calls), self.store.get_item(item)
        failed = self.store.get_run("terminal-patch")

        # The older form still pins every other fact: an owner note or a later spec change makes it stale.
        for column, value in (("diagnosis_note", "feedback(Doug): defer this"), ("spec_changed_at", 10_001.0)):
            with self.subTest(column=column):
                with self.store._conn:
                    self.store._conn.execute(f"UPDATE work_items SET {column}=? WHERE item=?", (value, item))
                self.assertIsNone(due_recovery(self.cfg, self.store, now=10_060))
                with self.store._conn:
                    self.store._conn.execute(
                        f"UPDATE work_items SET {column}=? WHERE item=?", (getattr(parked, column), item))

        result = self.run_terminal_multipart_audit(10_060)
        self.assert_queued_for_landing(item, head, result)
        self.assertEqual(len(calls), asked)
        run = self.store.get_run("terminal-patch")
        self.assertEqual({k: v for k, v in run.items() if k not in {"status", "exit_code", "failure_class"}},
                         {k: v for k, v in failed.items() if k not in {"status", "exit_code", "failure_class"}})
        self.assertFalse(alerted())

        # The real serial landing applies the approved patch, gates and pushes it, and frees the successor.
        remote = self.repo.parent / "remote.git"
        self.git("init", "-q", "--bare", str(remote))
        self.git("remote", "add", "origin", str(remote))
        self.git("push", "-q", "origin", f"{self.master}:refs/heads/master")
        self.assertNotIn(successor, self.eligible())
        gate = build_real_merge_and_gate_fn(self.cfg, self.store, gate_cmd=("true",))
        outcome = self.dispatcher.land_ready_batch(merge_and_gate_fn=gate)
        self.assertEqual((outcome.landed, outcome.items), (True, (item,)), outcome)
        self.assertEqual(self.git("--git-dir", str(remote), "show", "master:audit.rs"),
                         self.git("show", f"{head}:audit.rs"))
        self.assertEqual(self.store.get_item(item).status, "landed")
        self.assertIn(successor, self.eligible())

    def assert_rejection_is_never_promoted(self, ruling, status):
        item, _, _, _, _, head, worktree, parts, historical = self.terminal_multipart_patch()
        subprocess.run(["git", "-C", str(worktree), "checkout", "-q", "-B", f"factory/{item}"], check=True)
        self.approving_reviewers(parts, historical, ruling=ruling)
        parked, failed = self.store.get_item(item), self.store.get_run("terminal-patch")
        result = self.run_terminal_multipart_audit(10_000)
        self.assertEqual(result["status"], status)
        self.assertEqual((self.store.get_item(item), self.store.get_run("terminal-patch")), (parked, failed))
        self.assertEqual(self.store.latest_review_for_item(item)["verdict"], "reject")
        self.assertIsNone(self.store.landing_review(replace(parked, head_sha=head)))
        self.assertEqual(self.eligible(), [])
        return item

    def test_upheld_chair_rejection_still_goes_to_the_checkpoint_not_landing(self):
        self.assert_rejection_is_never_promoted("uphold", "reviewed")
        self.assertIsNotNone(due_recovery(self.cfg, self.store, now=20_000))

    def test_escalated_recovery_is_closed_without_promotion(self):
        self.assert_rejection_is_never_promoted("escalate", "review_closed")
        self.assertIsNone(due_recovery(self.cfg, self.store, now=20_000))

    def test_flat_review_timeout_reuses_pinned_plan_and_discards_partial_approval(self):
        children, base, _, event, review, ruling = self.prepare_flat_replacement()
        key = children[1], event, review, ruling
        pools = {"agy": 90, "pi": 80, "claude": 70, "codex": 60}
        cfg = replace(
            self.cfg,
            pools={pool: PoolConfig(pool, max_slots=1) for pool in pools},
            reviewer_commands={
                pool: (pool, "{model}", "{prompt_path}", "{worktree}", "{result_path}") for pool in pools
            },
        )
        quotas = {pool: PoolQuotaSnapshot(pool, pct, 4) for pool, pct in pools.items()}
        patches = [self.proposed_slice("opaque-ids", 2, 10_000), self.proposed_slice("remove-imports", 2, 10_000)]
        for index, patch_spec in enumerate(patches, 1):
            patch_spec["findings"] = [index]
        draft = {"patches": patches, "final_tests": [{"package": "compiler", "harness": "lib", "name": "refs::resolve"}]}
        attempts = []
        run_git = subprocess.run

        def invoke(argv, **kwargs):
            if argv[0] not in pools:
                return run_git(argv, **kwargs)
            pool, _, prompt, checkout, result = argv
            body = Path(prompt).read_bytes()
            self.assertEqual(kwargs["timeout"], 900)
            self.assertEqual(self.git("-C", checkout, "rev-parse", "HEAD"), base)
            if Path(prompt).stem == "draft":
                self.assertEqual(pool, "codex")
                reply = draft
            else:
                receipt = re.search(rb"exact receipt ([a-f0-9]{64})", body)[1].decode()
                reply = {"verdict": "approve", "receipt": receipt, "notes": "Checked both checkpoints."}
                attempts.append((pool, prompt, checkout, body))
                if pool == "agy":
                    partial = json.dumps(dict(reply, notes="Approval from the timed-out reviewer.")).encode()
                    Path(result).write_bytes(partial)
                    raise subprocess.TimeoutExpired(argv, 900, output=partial)
                self.assertEqual(pool, "codex")
                self.assertEqual(pool_counts(cfg)["agy"], 0)
                self.assertEqual(pool_counts(cfg)["codex"], 1)
                self.assertFalse(Path(result).with_name("review_result_agy_review.txt").exists())
            return subprocess.CompletedProcess(argv, 0, json.dumps(reply).encode(), b"")

        # Pi exposes the same Gemini Carbon model. Claude has no free slot.
        with reserve_slot(cfg, "claude") as held, patch("factory.reviewer.subprocess.run", side_effect=invoke):
            self.assertTrue(held)
            route(Dispatcher(cfg, self.store), *key, quotas=quotas, max_revisions=1)
        self.assertEqual([attempt[0] for attempt in attempts], ["agy", "codex"])
        self.assertEqual(attempts[0][1:], attempts[1][1:])
        revision, = list_revisions(self.store, *key)
        reply = json.loads(revision["review_json"])
        self.assertEqual(reply["reviewer"], ["codex", "astra"])
        self.assertEqual(reply["receipt"], revision["plan_digest"])
        self.assertEqual(revision["notes"], "Checked both checkpoints.")
        self.assertEqual(self.eligible(), ["opaque-ids"])
        self.assertFalse(any(pool_counts(cfg).values()))

    def test_flat_replacement_claim_outlives_audit_guard_and_recovers_saved_draft(self):
        children, _, _, event_id, review_id, ruling_id = self.prepare_flat_replacement()
        _, blocked, *successors = children
        key = blocked, event_id, review_id, ruling_id
        decision = {"action": "route_flat_replacement", "item": blocked, "event_id": event_id,
                    "review_id": review_id, "ruling_id": ruling_id}
        patches = [self.proposed_slice("opaque-ids", 2, 10_000), self.proposed_slice("remove-imports", 2, 10_000)]
        for index, patch_spec in enumerate(patches, 1):
            patch_spec["findings"] = [index]
        draft = {"patches": patches, "final_tests": [{"package": "compiler", "harness": "lib", "name": "refs::resolve"}]}
        ctx = multiprocessing.get_context("fork")
        parent, child = ctx.Pipe()
        self.addCleanup(parent.close)
        self.addCleanup(child.close)

        def run_owner():
            def invoke(**kwargs):
                label = kwargs["suffix"]
                pool = kwargs["selected"][0]
                prompt = kwargs["prompt_path"].read_text()
                if label == "_draft_r3":
                    child.send(label)
                    child.recv()
                if label.startswith("_draft"):
                    return pool, "planner", "high", json.dumps(draft)
                if label == "_review_r3":
                    child.send(label)
                    child.recv()
                receipt = re.search(r"exact receipt ([a-f0-9]{64})", prompt)[1]
                return pool, "reviewer", "high", json.dumps({
                    "verdict": "reject", "receipt": receipt, "notes": "Trace missing importer."})

            with closing(FactoryStore(self.cfg.state_db_path)) as store:
                with patch("factory.flat_split._invoke_one_cli_reviewer", side_effect=invoke):
                    run_duty_audit(Dispatcher(self.cfg, store), quotas=self.quotas, force=True,
                                   audit_fn=lambda *_: json.dumps(decision), now=1000)

        def no_audit(*_):
            self.fail("The existing route already has an audit decision")

        owner = ctx.Process(target=run_owner)
        owner.start()
        child.close()
        try:
            for now, label in ((1800, "_draft_r3"), (2821, "_review_r3")):
                self.assertTrue(parent.poll(10), f"Owner did not reach {label}")
                self.assertEqual(parent.recv(), label)
                self.assertEqual(should_run_duty_audit(self.cfg, self.store, now=now),
                                 (False, "flat_replacement_in_progress"))
                self.assertIsNone(run_duty_audit(self.dispatcher, audit_fn=no_audit, now=now))
                with self.assertRaisesRegex(RuntimeError, "already in progress"):
                    route(self.dispatcher, *key, quotas=self.quotas)
                self.assertEqual(self.eligible(), [])
                self.assertEqual(reconcile_idle(self.store, now=now)["state"], "investigating")
                if label == "_draft_r3":
                    parent.send("continue")
            revisions = list_revisions(self.store, *key)
            self.assertEqual([(row["revision"], row["verdict"]) for row in revisions],
                             [(1, "reject"), (2, "reject"), (3, "drafted")])
        finally:
            owner.kill()
            owner.join(timeout=10)
        self.assertEqual(owner.exitcode, -signal.SIGKILL)
        self.assertEqual(should_run_duty_audit(self.cfg, self.store, now=2822), (True, FLAT_REPLACEMENT_RECOVERY))

        saved = revisions[-1]
        payload = json.loads(saved["payload_json"])
        receipt = saved["plan_digest"]

        def approve(**kwargs):
            self.assertEqual(kwargs["suffix"], "_review")
            self.assertEqual(kwargs["worker_pool"], payload["author"][0])
            pool = kwargs["selected"][0]
            self.assertNotEqual(pool, payload["author"][0])
            prompt = kwargs["prompt_path"].read_text()
            self.assertIn(json.dumps(payload), prompt)
            self.assertIn(f"exact receipt {receipt}", prompt)
            return pool, "reviewer", "high", json.dumps({
                "verdict": "approve", "receipt": receipt, "notes": "Both findings have buildable patches."})

        with patch("factory.flat_split._invoke_one_cli_reviewer", side_effect=approve) as review:
            recovered = run_duty_audit(self.dispatcher, quotas=self.quotas, audit_fn=no_audit, now=2822,
                                       force=True, trigger_reason_override=FLAT_REPLACEMENT_RECOVERY)
        self.assertEqual(recovered["action"], "route_flat_replacement")
        review.assert_called_once()
        revisions = list_revisions(self.store, *key)
        self.assertEqual([(row["revision"], row["verdict"]) for row in revisions],
                         [(1, "reject"), (2, "reject"), (3, "approve")])
        self.assertEqual(revisions[-1]["plan_digest"], receipt)
        self.assertEqual(self.eligible(), ["opaque-ids"])
        for predecessor, successor in zip(children[1:], successors):
            self.assertIn(predecessor, self.store.get_item(successor).depends_on)

    def flat_redraft_replay(self):
        """Reconstruct the reported pins and omissions in the temporary store and repo."""
        children, base, _, event, review, ruling = self.prepare_flat_replacement()
        s2 = children[1]
        key = s2, 679, 743, 261
        seams = ("opaque-ids", "workflow-secrets", "search", "template-construction", "migration", "visibility")
        callers = ("workflow/secret_binding.rs", "search/query_adapter.rs", "templates/build_template.rs",
                   "migration/register.rs", "visibility/expand.rs")
        search_test = {"package": "compiler", "harness": "search", "name": "resolves_visible_fields"}
        original_test = {"package": "compiler", "harness": "lib", "name": "refs::resolve"}
        with self.store._conn:
            self.store._conn.execute("UPDATE inbox_events SET id=679 WHERE id=?", (event,))
            self.store._conn.execute("UPDATE reviews SET id=743 WHERE id=?", (review,))
            self.store._conn.execute("UPDATE chair_rulings SET id=261, upheld_json=? WHERE id=?",
                                     (json.dumps([{"finding": f"Repair the {seam} dependency"} for seam in seams]), ruling))
        pins = _pins(self.store, *key)
        patches = []
        for i, seam in enumerate(seams):
            part = self.proposed_slice(seam, 24, 199_999)
            part["findings"] = [i + 1]
            # 144 assignments over 115 distinct paths, as reported for revision 18.
            start = 0 if i == 0 else 19 * i - 9
            part["scope"].update(changed_paths=[f"affected_{n}.rs" for n in range(start, start + 23)] + [f"{seam}.rs"],
                                 owners=[f"{seam}.rs::build"], callers=[f"{seam}.rs::register"])
            patches.append(part)
        payload = dict(pins=pins, base=base, patches=patches, final_tests=[original_test], author=["codex", "sol"],
                       suite_requirements=[{"package": "compiler", "harness": "lib", "module": "refs"}])
        for revision, notes in ((16, "Preserve the existing exact refs test."),
                                (17, "Keep constructors with their signature changes."),
                                (18, "Assign " + ", ".join(callers) + " and the exact search test.")):
            prior = payload if revision == 18 else dict(payload, author=["codex", f"obsolete-payload-{revision}"])
            _record_revision(self.store, item=s2, event_id=679, review_id=743, ruling_id=261, revision=revision,
                             plan_digest=digest(prior), payload=prior, review={"verdict": "reject", "notes": notes},
                             verdict="reject", failure_type="reviewer_rejected_plan", notes=notes)
        return children, key, payload, callers, search_test

    def test_diagnosed_redraft_replays_s2_after_owner_exit_and_draft_timeout(self):
        children, key, prior, callers, search_test = self.flat_redraft_replay()
        guidance = "Assign each missing caller with its interface change and run the exact search test."
        decision = dict(action="route_flat_replacement", item=key[0], event_id=679, review_id=743, ruling_id=261,
                        fix_scope=guidance)
        source_digest = digest(prior)

        def start_draft_then_exit():
            with closing(FactoryStore(self.cfg.state_db_path)) as store:
                def exit_in_drafter(**_kwargs):
                    os._exit(42)

                with patch("factory.flat_split._invoke_one_cli_reviewer", side_effect=exit_in_drafter):
                    run_duty_audit(Dispatcher(self.cfg, store), quotas=self.quotas, force=True,
                                   audit_fn=lambda *_: json.dumps(decision), now=1000)

        owner = multiprocessing.get_context("fork").Process(target=start_draft_then_exit)
        owner.start()
        try:
            owner.join(timeout=10)
            self.assertEqual(owner.exitcode, 42)
        finally:
            if owner.is_alive():
                owner.kill()
                owner.join(timeout=10)
        self.assertEqual(self.store.get_flag(_diagnosis_key(key)), "18")
        saved = json.loads(self.store.get_flag(_redraft_key(key)))
        self.assertEqual((saved["pins"], saved["base"], saved["source_revision"], saved["source_digest"],
                          saved["guidance"], saved["launches"]), (prior["pins"], prior["base"], 18, source_digest, guidance, 1))
        self.assertEqual(list_revisions(self.store, *key)[-1]["revision"], 18)
        self.assertEqual(self.eligible(), [])

        def no_audit(*_):
            self.fail("Recovery should use the saved diagnosis")

        def check_prompt(kwargs):
            self.assertEqual(kwargs["suffix"], "_draft")
            prompt = kwargs["prompt_path"].read_text()
            for evidence in (guidance, source_digest, "Preserve the existing exact refs test", *callers,
                             "144 path assignments, 115 distinct paths, 29 repeat assignments"):
                self.assertIn(evidence, prompt)
            self.assertEqual(prompt.count('"author":'), 1)
            self.assertNotIn("obsolete-payload", prompt)
            pinned = subprocess.check_output(["git", "-C", str(kwargs["worktree_path"]), "rev-parse", "HEAD"], text=True)
            self.assertEqual(pinned.strip(), prior["base"])

        def timeout(**kwargs):
            check_prompt(kwargs)
            raise subprocess.TimeoutExpired("fixture-drafter", 900)

        with patch("factory.flat_split._invoke_one_cli_reviewer", side_effect=timeout):
            deferred = run_duty_audit(self.dispatcher, quotas=self.quotas, audit_fn=no_audit, now=2100)
        self.assertEqual(deferred["action"], "flat_replacement_deferred")
        self.assertIn("draft #19 timed out after 900s", deferred["applied_note"])
        context, _ = duty_route_context(self.store, self.repo)
        self.assertIn("Rejected since diagnosis: {}", context)
        self.assertIn("Draft timeouts in this diagnosis: 1", context)
        self.assertEqual(list_revisions(self.store, *key)[-1]["revision"], 18)
        self.assertEqual(self.eligible(), [])

        later = self.commit("unrelated.rs", "fn unrelated() {}\n")
        self.git("update-ref", "refs/remotes/origin/master", later)
        updates = json.loads(json.dumps(prior["patches"][1:]))
        for part, caller in zip(updates, callers):
            part["scope"]["changed_paths"].append(caller)
            part["scope"]["callers"].append(caller)
            part["scope"]["split_recommendation"] = "Keep the interface and its callers in one buildable checkpoint."
            part["spec_text"] += f"\nUpdate {caller} in the same checkpoint as its changed interface."
        search = updates[1]
        search["scope"]["changed_paths"].extend(["tests/search.rs", "tests/search/visibility.rs"])
        search["scope"]["tests"].append("tests/search/visibility.rs::resolves_visible_fields")
        search["scope"]["split_recommendation"] = "Move search, its adapter and its integration tests together."
        tests = [*prior["final_tests"], search_test]
        suite_requirements = [*prior["suite_requirements"], {"package": "compiler", "harness": "search"}]
        expected = dict(prior, patches=[prior["patches"][0], *updates], final_tests=tests,
                        suite_requirements=suite_requirements, author=["codex", "fixture"])

        def finish(**kwargs):
            pool = kwargs["selected"][0]
            if kwargs["suffix"] == "_draft":
                check_prompt(kwargs)
                reply = dict(source_digest=source_digest, patch_updates=updates, final_tests=tests,
                             suite_requirements=suite_requirements)
            else:
                prompt = kwargs["prompt_path"].read_text()
                assembled = json.loads(prompt.splitlines()[-1])
                self.assertEqual(assembled, dict(expected, author=[kwargs["worker_pool"], "fixture"]))
                self.assertNotEqual(pool, kwargs["worker_pool"])
                self.assertIn("Advisory for search", prompt)
                self.assertIn("Preserve the existing exact refs test", prompt)
                receipt = re.search(r"exact receipt ([a-f0-9]{64})", prompt)[1]
                self.assertEqual(receipt, digest(assembled))
                self.assertEqual(self.eligible(), [])
                self.assertEqual(list_revisions(self.store, *key)[-1]["verdict"], "drafted")
                reply = dict(verdict="approve", receipt=receipt, notes="Verified callers and tests at each checkpoint.")
                with self.assertRaisesRegex(ValueError, "exact replacement plan"):
                    validate_install(self.store, assembled, dict(reply, receipt=source_digest))
            return pool, "fixture", "high", json.dumps(reply)

        retry_at = json.loads(self.store.get_flag(_redraft_key(key)))["retry_at"]
        self.assertNotEqual(should_run_duty_audit(self.cfg, self.store, now=retry_at - 1),
                            (True, FLAT_REPLACEMENT_RECOVERY))
        with patch("factory.flat_split._invoke_one_cli_reviewer", side_effect=finish):
            result = run_duty_audit(self.dispatcher, quotas=self.quotas, audit_fn=no_audit, now=retry_at)
        self.assertEqual(result["action"], "route_flat_replacement", result["applied_note"])
        items = [part["item"] for part in expected["patches"]]
        self.assertEqual(self.eligible(), items[:1])
        self.assertEqual(list_revisions(self.store, *key)[-1]["verdict"], "approve")

        head = later
        for index, item in enumerate(items):
            run = self.dispatcher.dispatch_one(item, base_sha=head if index else prior["base"], quotas=self.quotas,
                                               launcher=lambda *_: (4300, 4300))
            next_head = self.commit(f"checkpoint_{index}.rs", f"fn checkpoint_{index}() {{}}\n")
            self.store.finish_run_record(run.run_id, status="succeeded", exit_code=0, head_sha=next_head)
            self.land(item, head, next_head)
            head = next_head
            self.assertEqual(self.eligible(), items[index + 1:index + 2])
        self.assertEqual(self.store.get_item(key[0]).park_reason, COMPLETION_HOLD)
        for successor in children[2:]:
            self.assertEqual(self.store.get_item(successor).status, "queued")
        fingerprint = _capture_fingerprint(self.repo)

        def cargo(_config, _checkout, candidate, required, _logs, **kwargs):
            self.assertEqual(candidate, head)
            self.assertEqual(required[-1], ("test", "-p", "compiler", "--test", "search", "--no-fail-fast",
                                            "--", "--exact", search_test["name"]))
            suites = kwargs["select_suites"]({("-p", "compiler", "--lib"): ["refs::resolve"],
                                               ("-p", "compiler", "--test", "search"): [search_test["name"]]})["suites"]
            rows = [dict(job=f"suite-{i}", args=suite["args"], head=head, exit_code=0,
                         source_fingerprint=fingerprint, suite_counts=[1, 0]) for i, suite in enumerate(suites)]
            return rows + [dict(job=f"job-{i}", args=list(args), head=head, exit_code=0, source_fingerprint=fingerprint,
                                tests=[dict(name=args[-1], status="ok")] if i else []) for i, args in enumerate(required)]

        with patch("factory.split_review.ensure_required_cargo_checks", side_effect=cargo):
            approved = self.review_decision(self.dispatcher, key[0])
        with self.assertRaisesRegex(ValueError, "focused|Cargo"):
            complete_split(self.store, self.cfg, key[0], dict(approved, cargo_results=approved["cargo_results"][:-1]))
        self.assertEqual(self.eligible(), [])
        self.assertEqual(complete_split(self.store, self.cfg, key[0], approved), head)
        self.assertEqual(self.eligible(), [children[2]])

    def test_diagnosed_redraft_timeout_budget_survives_route_restarts(self):
        _, key, _, _, _ = self.flat_redraft_replay()
        # The old controller could persist the watermark and lose the attempt entirely.
        self.store.set_flag(_diagnosis_key(key), "18")
        with self.assertRaisesRegex(ValueError, "Duty guidance required to resume the legacy diagnosis"):
            route(self.dispatcher, *key, quotas=self.quotas)

        def diagnose(_, prompt):
            self.assertIn("Rejected since diagnosis: {}", prompt)
            self.assertIn("search/query_adapter.rs", prompt)
            return json.dumps(dict(action="route_flat_replacement", item=key[0], event_id=679, review_id=743,
                                   ruling_id=261, fix_scope="Fix missing callers"))

        with patch("factory.flat_split._invoke_one_cli_reviewer", side_effect=subprocess.TimeoutExpired("drafter", 900)) as drafter:
            result = run_duty_audit(self.dispatcher, quotas=self.quotas, force=True, audit_fn=diagnose)
            self.assertIn("draft #19 timed out", result["applied_note"])
            for _ in range(2):
                with self.assertRaisesRegex(RuntimeError, "draft #19 timed out"):
                    route(self.dispatcher, *key, quotas=self.quotas)
            with self.assertRaisesRegex(ValueError, "exhausted 3 draft launches"):
                route(self.dispatcher, *key, quotas=self.quotas, guidance="Fix missing callers", diagnosed_revision=18)
        self.assertEqual(drafter.call_count, 3)
        saved = json.loads(self.store.get_flag(_redraft_key(key)))
        self.assertNotEqual(should_run_duty_audit(self.cfg, self.store, now=saved["retry_at"]),
                            (True, FLAT_REPLACEMENT_RECOVERY))
        self.assertEqual([(rev["revision"], rev["failure_type"]) for rev in list_revisions(self.store, *key)],
                         [(i, "reviewer_rejected_plan") for i in (16, 17, 18)])
        self.assertEqual(self.eligible(), [])

    def test_seven_checkpoint_install(self):
        self.check_flat_install(7)

    def test_fifteen_checkpoint_install(self):
        self.check_flat_install(15)

    def check_flat_install(self, width):
        sources = {"owner.rs": "pub fn build() {}",
                   "constructor.rs": "fn new() { build(); }",
                   "registration.rs": "fn register() { build(); }",
                   "check.rs": "#[test] #[ignore] fn check() { build(); }"}
        sources.update({f"caller_{i}.rs": "fn call() { build(); }" for i in range(21)})
        for path, body in sources.items():
            (self.repo / path).write_text(body + "\n")
        self.git("add", ".")
        children, _, _, event, review, ruling = self.prepare_flat_replacement()
        key = children[1], event, review, ruling
        patches = [self.proposed_slice(f"sample-{i}", 24, 199_995) for i in range(width)]
        for part in patches:
            part["findings"] = [1, 2]
        with self.assertRaisesRegex(ValueError, "2–5"):
            execute_split_item(self.store, key[0], patches[:6], retro_id="sample")
        patches[0]["spec_text"] += "\nChange build() to build(value: u32) and update affected uses."
        drafts = []
        interrupt_review = False

        def invoke(**kwargs):
            prompt = kwargs["prompt_path"].read_text()
            if kwargs["suffix"].startswith("_draft"):
                drafts.append(prompt)
                self.assertIn("footprint: 1 distinct paths", prompt)
                count = len(drafts)
                self.assertIn("at least 2, ordered" if count <= 3 else "JSON targeted edits", prompt)
                scope = patches[0]["scope"]
                scope.update(changed_paths=[p for p in sources if p not in ("constructor.rs", "check.rs")],
                             owners=["owner.rs::build"], tests=["Run the exact check test"],
                             split_recommendation="All build callers must adopt the new argument together.")
                scope["callers"] = [p for p in scope["changed_paths"] if p != "owner.rs"]
                reply = {"patches": (patches[:1] if count == 1 else [patches[1], patches[0], *patches[2:5]]),
                         "final_tests": [{"package": "sample", "harness": "lib", "name": "check"}]}
                if count > 3:
                    scope["estimated_diff_chars"] = 200_000
                    reply = dict(source_digest=re.search(r"with source_digest ([a-f0-9]{64})", prompt)[1],
                                 patch_updates=[patches[0], *patches[5:]], patch_order=[p["item"] for p in patches])
            else:
                if interrupt_review:
                    raise RuntimeError("simulated reviewer outage")
                receipt = re.search(r"exact receipt ([a-f0-9]{64})", prompt)[1]
                self.assertIn("no circular dependencies or reliance on a later patch", prompt)
                payload = json.loads(prompt.splitlines()[-1])
                foundation = next(p for p in payload["patches"] if p["item"] == "sample-0")
                self.assertEqual(set(sources) - set(foundation["scope"]["changed_paths"]), {"constructor.rs", "check.rs"})
                ordered = payload["patches"][0]["item"] == "sample-0"
                self.assertEqual("Advisory for sample-0" in prompt, ordered)
                reply = dict(verdict="approve" if ordered else "reject", receipt=receipt,
                             notes="Foundation checkpoint precedes its dependents." if ordered else
                                   "Move the foundation checkpoint before its dependents.")
            return kwargs["selected"][0], "sample", "high", json.dumps(reply)

        with patch("factory.flat_split._invoke_one_cli_reviewer", side_effect=invoke):
            for attempts in (6, 1):
                with self.assertRaisesRegex(ValueError, "Duty diagnosis required.*draft_validation_error.*reviewer_rejected_plan"):
                    route(self.dispatcher, *key, quotas=self.quotas, max_revisions=attempts)
            self.assertEqual(len(drafts), 3)
            occupancy = "119 path assignments, 47 distinct paths, 72 repeat assignments"
            self.assertIn(occupancy, drafts[-1])

            def audit(_, prompt):
                for evidence in (occupancy, '"distinct_paths": 24', '"estimated_diff_chars": 199995', "Move the foundation checkpoint",
                                 "footprint: 1 distinct paths", "'reviewer_rejected_plan': 2"):
                    self.assertIn(evidence, prompt)
                return json.dumps(dict(action="route_flat_replacement", item=key[0], event_id=event,
                                       review_id=review, ruling_id=ruling, fix_scope="Put the foundation checkpoint first."))

            interrupt_review = True
            result = run_duty_audit(self.dispatcher, quotas=self.quotas, force=True, audit_fn=audit)
            self.assertEqual(result["action"], "flat_replacement_deferred")
            self.assertEqual(list_revisions(self.store, *key)[-1]["verdict"], "drafted")
            # Model a pre-ratchet database with three rejections and an outstanding exact draft.
            with self.store._conn:
                self.store._conn.execute("DELETE FROM factory_flags WHERE key LIKE 'flat_split_diagnosis:%'")
                self.store._conn.execute("DELETE FROM factory_flags WHERE key LIKE 'flat_split_redraft:%'")
            interrupt_review = False
            with patch("factory.flat_split.execute_split_item", side_effect=RuntimeError("simulated restart")):
                with self.assertRaisesRegex(RuntimeError, "simulated restart"):
                    route(self.dispatcher, *key, quotas=self.quotas)
            self.assertEqual(list_revisions(self.store, *key)[-1]["verdict"], "approve")
            self.assertIn("Put the foundation checkpoint first.", drafts[-1])
            self.assertEqual(route(self.dispatcher, *key), [p["item"] for p in patches])
            self.assertEqual(len(drafts), 4)
            self.assertEqual(self.eligible(), [patches[0]["item"]])

    def test_duty_revises_existing_flat_patch_without_replacing_the_plan(self):
        children, base, rejected, *original_evidence = self.prepare_flat_replacement()
        held, downstream = children[1:3]
        first, second = "import-audit", "import-migration"
        patches = [dict(self.proposed_slice(item, 2, 3000), findings=[i])
                   for i, item in enumerate((first, second), 1)]
        original_test = {"package": "compiler", "harness": "lib", "name": "refs::resolve"}

        def approve_plan(**kwargs):
            prompt = kwargs["prompt_path"].read_text()
            reply = ({"patches": patches, "final_tests": [original_test]} if kwargs["suffix"] == "_draft" else
                     {"verdict": "approve", "notes": "Both checkpoints compile in order.",
                      "receipt": re.search(r"exact receipt ([a-f0-9]{64})", prompt)[1]})
            return kwargs["selected"][0], "planner", "high", json.dumps(reply)

        with patch("factory.flat_split._invoke_one_cli_reviewer", side_effect=approve_plan) as reviewer:
            self.assertEqual(route(self.dispatcher, held, *original_evidence, quotas=self.quotas), [first, second])
            reviewer.reset_mock()
            self.assertEqual(route(self.dispatcher, held, *original_evidence), [first, second])
            reviewer.assert_not_called()
        before_plan = tuple(self.store._conn.execute("SELECT * FROM flat_split_plans WHERE item=?", (held,)).fetchone())
        plan_receipt = json.loads(before_plan[-1])["receipt"]
        before_siblings = [self.store.get_item(item) for item in (second, held, downstream, PARENT)]
        before_count = len(self.store.list_items())
        self.assertEqual(self.eligible(), [first])

        failed = self.commit("audit.rs", "fn incomplete_audit() {}\n")
        diff = subprocess.check_output(["git", "-C", str(self.repo), "diff", "--no-renames", base, failed], text=True)
        diff_sha = hashlib.sha256(diff.encode()).hexdigest()
        self.git("checkout", "--detach", base)
        self.store.record_run_start(run_id="failed-patch", item=first, worktree_slug=first, round_number=2,
                                    arm_key="standard:terra:high:codex", pid=125, pgid=125, base_sha=base)
        self.store.finish_run_record("failed-patch", status="failed", exit_code=1, head_sha=failed)
        self.store.update_item_state(first, status="paused_diagnosis", round_count=2, consecutive_failures=2,
                                     branch_ref=f"factory/{first}", head_sha=failed)
        seal = self.store.get_item(first).spec_sha256
        review = self.store.record_review(
            run_id="failed-patch", item=first, reviewer_pool="agy", reviewer_model="astra", spec_sha256=seal,
            diff_sha256=diff_sha, verdict="reject", rejection_reason="bug", notes="Audit misses indirect imports.",
            duration_sec=1, review_base_sha=base, review_head_sha=failed,
        )
        ruling = self.store.record_chair_ruling(
            run_id="failed-patch", item=first, stage="diff_review", spec_sha256=seal,
            chair_pool="codex", chair_model="sol", final_verdict="reject", rejection_reason="bug",
            upheld=[{"finding": "Audit indirect imports."}, {"finding": "Keep finalization in its owner."}],
            out_of_bounds=[], escalate_question=None, escalate_recommendation=None,
            chair_summary="Both findings upheld.", duration_sec=1,
        )
        event = self.store.add_inbox_event(category="factory_plumbing", item=first,
                                           summary="Revise the installed flat patch", detail="Verify all audit paths.")
        promoted_resolution = "duty_self_repair_landed: fixture"
        self.store.resolve_inbox_event(event, promoted_resolution)
        key = first, event, review, ruling
        pins = _pins(self.store, *key)
        self.assertEqual(pins["installed_patch"]["receipt"], plan_receipt)
        self.assertEqual(pins["rejected_diff"], diff_sha)
        self.assertIn(f"Flat patch revision against installed plan {plan_receipt}", duty_route_context(self.store, self.repo)[0])
        self.assertEqual(self.eligible(), [])

        nested = [dict(self.proposed_slice(item, 2, 3000), findings=[index])
                  for index, item in enumerate(("nested-audit", "nested-ownership"), 1)]
        replacement = {"pins": pins, "base": base, "patches": nested, "final_tests": [original_test]}
        receipt = {"verdict": "approve", "receipt": digest(replacement), "notes": "Exact plan reviewed."}

        def assert_nested_install_refused():
            before = list(self.store._conn.iterdump())
            for install in (
                lambda: validate_install(self.store, replacement, receipt),
                lambda: execute_split_item(
                    self.store, first, install_slices(nested), retro_id="nested-plan", source_event=event,
                    rejected_head=failed, require_scope=True, _flat_receipt=(replacement, receipt),
                ),
            ):
                with self.assertRaisesRegex(ValueError, "installed flat patch cannot be replaced"):
                    install()
                self.assertEqual(list(self.store._conn.iterdump()), before)

        with self.subTest("new nested plan"):
            assert_nested_install_refused()
        with self.subTest("stored nested receipt"):
            # Model a receipt written by the rejected implementation.
            with self.store._conn:
                self.store._conn.execute(
                    "INSERT INTO flat_split_plans VALUES (?,?,?,?)",
                    (first, event, json.dumps(replacement), json.dumps(receipt)),
                )
            try:
                assert_nested_install_refused()
                before = list(self.store._conn.iterdump())
                with self.assertRaisesRegex(ValueError, "installed flat patch cannot be replaced"):
                    route(self.dispatcher, *key)
                self.assertEqual(list(self.store._conn.iterdump()), before)
            finally:
                with self.store._conn:
                    self.store._conn.execute("DELETE FROM flat_split_plans WHERE item=?", (first,))

        scopes = [
            {"kind": kind, "scope": patches[0]["scope"], "findings": findings, "acceptance": acceptance}
            for kind, findings, acceptance in (
                ("audit", [1], "Check every production import and its transitive edges."),
                ("ownership", [2], "Verify finalization has one production owner."),
                ("diagnostics", [], "Verify an illegal edge reports its originating import."),
            )
        ]
        with self.assertRaisesRegex(ValueError, "requires ordered"):
            _patch_choices(scopes[::-1], pins["finding_count"])
        for invalid in ([], [" "], ["valid", ""], ["valid", 1], [{}], None):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "acceptance evidence"):
                malformed = [dict(scopes[0], acceptance=invalid), *scopes[1:]]
                _normalize_draft_acceptance(malformed)
                _patch_choices(malformed, pins["finding_count"])
        self.store._conn.execute("SAVEPOINT stale_plan")
        try:
            self.store._conn.execute("UPDATE flat_split_plans SET review_json=? WHERE item=?",
                                     (json.dumps({"verdict": "approve", "receipt": diff_sha}), held))
            with self.assertRaisesRegex(ValueError, "installed plan receipt"):
                _pins(self.store, *key)
        finally:
            self.store._conn.execute("ROLLBACK TO stale_plan")
            self.store._conn.execute("RELEASE stale_plan")
        test = {"package": "compiler", "harness": "lib", "name": "audit::indirect_import"}
        integration_test = dict(test, harness="dependency_audit")
        decision = {"action": "route_flat_replacement", "item": first, "event_id": event,
                    "review_id": review, "ruling_id": ruling, "fix_scope": "Trace imports before moving ownership."}
        calls = []
        wrong_receipt = False
        stale_evidence = False
        receipts = {}

        def invoke(**kwargs):
            label = kwargs["suffix"]
            calls.append(label)
            prompt = kwargs["prompt_path"].read_text()
            for pin in (plan_receipt, seal, failed, diff_sha):
                self.assertIn(pin, prompt)
            self.assertEqual(self.store.get_item(first).status, "paused_diagnosis")
            if label == "_draft":
                self.assertIn("acceptance (a nonempty string", prompt)
                audit = dict(scopes[0], acceptance=[scopes[0]["acceptance"], "Reject hidden imports."])
                reply = {"scopes": [audit, *scopes[1:]], "final_tests": [test, original_test, integration_test]}
            else:
                self.assertIn(json.dumps(scopes[0]["acceptance"] + "\nReject hidden imports."), prompt)
                receipt = re.search(r"exact receipt ([a-f0-9]{64})", prompt)[1]
                receipts[label] = receipt
                self.assertTrue(kwargs["require_success"])
                self.assertEqual(kwargs["review_stage"], "design_review")
                if stale_evidence and label == "_review_diagnostics":
                    with self.store._conn:
                        self.store._conn.execute("UPDATE inbox_events SET detail=? WHERE id=?", ("Changed direction", event))
                reply = {"verdict": "approve", "notes": "Verified the scope against source.",
                         "receipt": receipts["_review_audit"] if wrong_receipt and "ownership" in label else receipt}
            return kwargs["selected"][0], "planner", "high", json.dumps(reply)

        with patch("factory.flat_split._invoke_one_cli_reviewer", side_effect=invoke) as reviewer:
            wrong_receipt = True
            with self.assertRaisesRegex(ValueError, "receipt_mismatch"):
                route(self.dispatcher, *key, quotas=self.quotas, max_revisions=1)
            self.assertEqual(calls, ["_draft", "_review_audit", "_review_ownership", "_review_ownership_retry"])
            wrong_receipt, stale_evidence = False, True
            with self.assertRaisesRegex(ValueError, "evidence or required base changed"):
                route(self.dispatcher, *key, quotas=self.quotas, max_revisions=1)
            self.assertEqual(self.eligible(), [])
            self.assertEqual(self.store._conn.execute("SELECT resolution FROM inbox_events WHERE id=?", (event,)).fetchone()[0],
                             promoted_resolution)
            duty_context, _ = duty_route_context(self.store, self.repo)
            for scope in scopes:
                self.assertIn(f'"item": "{scope["kind"]}"', duty_context)
            stale_evidence = False
            calls.clear()
            result = run_duty_audit(self.dispatcher, quotas=self.quotas, force=True,
                                    audit_fn=lambda *_: json.dumps(decision))
            self.assertEqual(result["action"], "route_flat_replacement")
            self.assertEqual(calls, ["_draft", "_review_audit", "_review_ownership", "_review_diagnostics"])
            self.assertEqual(len({receipts[label] for label in calls[1:]}), 3)
            reviewer.reset_mock()
            with self.assertRaisesRegex(ValueError, "already installed"):
                route(self.dispatcher, *key, quotas=self.quotas)
            reviewer.assert_not_called()

        self.assertTrue(self.store._conn.execute("SELECT resolved FROM inbox_events WHERE id=?", (event,)).fetchone()[0])
        installed = self.store._conn.execute(
            "SELECT item, rejected_head, payload_json, review_json FROM flat_split_patch_revisions WHERE event_id=?",
            (event,),
        ).fetchone()
        self.assertEqual((installed["item"], installed["rejected_head"]), (first, failed))
        payload = json.loads(installed["payload_json"])
        self.assertEqual(digest(payload), json.loads(installed["review_json"])["receipt"])
        self.assertEqual(payload["scopes"][0]["acceptance"], scopes[0]["acceptance"] + "\nReject hidden imports.")
        del payload["pins"]["installed_patch"]
        before = list(self.store._conn.iterdump())
        with self.assertRaisesRegex(ValueError, "requires installed patch evidence"):
            _install_patch_revision(self.store, self.repo, payload, json.loads(installed["review_json"]))
        self.assertEqual(list(self.store._conn.iterdump()), before)
        self.assertEqual(tuple(self.store._conn.execute("SELECT * FROM flat_split_plans WHERE item=?", (held,)).fetchone()),
                         before_plan)
        self.assertEqual([self.store.get_item(item) for item in (second, held, downstream, PARENT)], before_siblings)
        self.assertEqual(len(self.store.list_items()), before_count)
        self.assertEqual(split_depth(self.store, first), 1)
        self.assertIsNone(get_split(self.store, first))
        self.assertEqual(self.store.get_item(first).spec_sha256, seal)
        self.assertEqual(self.store.get_item(first).round_count, 2)
        self.assertEqual(self.git("rev-parse", f"refs/factory/recovery/{failed}"), failed)
        self.assertEqual(self.git("rev-parse", f"refs/factory/recovery/{rejected}"), rejected)
        self.assertEqual(self.eligible(), [first])

        run = self.dispatcher.dispatch_one(first, base_sha=base, quotas=self.quotas, launcher=lambda *_: (4100, 4100))
        self.assertIn(f"up to {MAX_EXACT_TESTS_PER_BATCH} names per job", run.worker_packet)
        self.assertIn("--lib --no-fail-fast -- --exact NAME1 NAME2", run.worker_packet)
        self.assertIn("Verify each scope in order on the same buildable candidate", run.worker_packet)
        self.assertIn(scopes[0]["acceptance"], run.worker_packet)
        self.assertIn("Reject hidden imports.", run.worker_packet)
        self.assertIn(scopes[1]["acceptance"], run.worker_packet)
        self.assertIn(scopes[2]["acceptance"], run.worker_packet)
        self.assertEqual(self.eligible(), [])
        fixed = self.commit("audit.rs", "fn complete_audit() {}\n")
        self.store.finish_run_record(run.run_id, status="succeeded", exit_code=0, head_sha=fixed)
        self.land(first, base, fixed)
        self.assertEqual(self.eligible(), [second])
        final = self.commit("compiler.rs", "use audit::complete_audit;\n")
        self.land(second, fixed, final)
        self.assertEqual(landed_chain(self.store, self.repo, held), ((first, fixed), (second, final)))
        self.assertEqual(self.eligible(), [])
        parent = self.store.get_item(held)
        commands = completion_requirements(self.store, parent)
        self.assertEqual(commands, (
            WORKSPACE_CHECK,
            ("test", "-p", "compiler", "--lib", "--no-fail-fast", "--", "--exact", "refs::resolve", test["name"]),
            ("test", "-p", "compiler", "--test", "dependency_audit", "--no-fail-fast", "--", "--exact", test["name"]),
        ))
        rejection = {"created_at": time.time()}
        partial = commands[1][:-1]
        self.cargo_receipt("wrong-source", final, "0" * 64, partial)
        self.assertFalse(_has_new_cargo_evidence(self.store, self.cfg, parent, final, rejection))
        self.cargo_receipt("partial", final, _capture_fingerprint(self.repo), partial)
        self.assertTrue(_has_new_cargo_evidence(self.store, self.cfg, parent, final, rejection))
        self.assertEqual(self.store.get_item(held).park_reason, COMPLETION_HOLD)
        self.assertEqual(self.store.get_item(PARENT).park_reason, COMPLETION_HOLD)

    def reject_patch(self, item, base, tag, findings, run_id=None):
        """Fail the patch's candidate and file the Chair decision that routes its next revision."""
        failed = self.commit(f"{tag}.rs", f"fn {tag}() {{}}\n")
        diff = subprocess.check_output(["git", "-C", str(self.repo), "diff", "--no-renames", base, failed], text=True)
        self.git("checkout", "--detach", base)
        if run_id is None:
            run_id = f"failed-{tag}"
            self.store.record_run_start(run_id=run_id, item=item, worktree_slug=item, round_number=2,
                                        arm_key="standard:terra:high:codex", pid=125, pgid=125, base_sha=base)
        self.store.finish_run_record(run_id, status="failed", exit_code=1, head_sha=failed)
        self.store.release_worktree_lock(item, run_id=run_id)
        self.store.update_item_state(item, status="paused_diagnosis", round_count=2, consecutive_failures=2,
                                     branch_ref=f"factory/{item}", head_sha=failed)
        seal = self.store.get_item(item).spec_sha256
        review = self.store.record_review(
            run_id=run_id, item=item, reviewer_pool="agy", reviewer_model="astra", spec_sha256=seal,
            diff_sha256=hashlib.sha256(diff.encode()).hexdigest(), verdict="reject", rejection_reason="bug",
            notes=findings[0], duration_sec=1, review_base_sha=base, review_head_sha=failed,
        )
        ruling = self.store.record_chair_ruling(
            run_id=run_id, item=item, stage="diff_review", spec_sha256=seal, chair_pool="codex", chair_model="sol",
            final_verdict="reject", rejection_reason="bug", upheld=[{"finding": text} for text in findings],
            out_of_bounds=[], escalate_question=None, escalate_recommendation=None,
            chair_summary="Upheld.", duration_sec=1,
        )
        event = self.store.add_inbox_event(category="factory_plumbing", item=item,
                                           summary="Revise the installed flat patch", detail="Verify the patch.")
        return item, event, review, ruling

    def test_schema_migration_rebuilds_stale_completion_views(self):
        children = recover_event_570(self.store)
        self.store._conn.executescript(
            "DROP VIEW split_completion_slices; DROP VIEW active_retrospective_slices;"
            "DROP TABLE flat_split_patch_replacements;"
            "CREATE VIEW active_retrospective_slices AS SELECT s.* FROM retrospective_slices s "
            "WHERE NOT EXISTS (SELECT 1 FROM split_repair_diversions d WHERE d.item=s.item);"
            "CREATE VIEW split_completion_slices AS SELECT s.item, coalesce(f.target, s.parent) AS parent, "
            "coalesce(f.position, s.position) AS position, s.spec_sha, s.depends_on_json "
            "FROM active_retrospective_slices s LEFT JOIN flat_split_patches f ON s.item=f.item;")
        self.store = FactoryStore(self.cfg.state_db_path)
        self.addCleanup(self.store.close)
        self.store._conn.execute("PRAGMA foreign_keys=OFF")
        self.store._conn.execute("INSERT INTO flat_split_patch_replacements VALUES (?, 1)", (children[0],))
        self.assertEqual([row[0] for row in self.store._conn.execute(
            "SELECT item FROM split_completion_slices WHERE parent=? ORDER BY position", (PARENT,))], children[1:])
        self.assertEqual(self.store._conn.execute("SELECT COUNT(*) FROM retrospective_slices").fetchone()[0], 5)

    def test_reviewed_sibling_replacement_keeps_depth_order_successors_and_completion(self):
        children, base, _, *evidence = self.prepare_flat_replacement()
        held = children[1]
        names = ["p1-audit", "p2-ownership", "p3-callers", "p4-cleanup"]
        siblings = ["p2a-types", "p2b-owners", "p2c-callers"]
        exact = lambda name: {"package": "compiler", "harness": "lib", "name": name}
        patches = [dict(self.proposed_slice(name, 2, 3000), findings=[1 + i % 2]) for i, name in enumerate(names)]

        def invoke(**kwargs):
            prompt = kwargs["prompt_path"].read_text()
            reply = ({"patches": patches, "final_tests": [exact("refs::resolve")]} if kwargs["suffix"] == "_draft" else
                     {"verdict": "approve", "notes": "Verified.", "receipt": re.search(r"exact receipt ([a-f0-9]{64})", prompt)[1]})
            return kwargs["selected"][0], "planner", "high", json.dumps(reply)

        with patch("factory.flat_split._invoke_one_cli_reviewer", side_effect=invoke):
            self.assertEqual(route(self.dispatcher, held, *evidence, quotas=self.quotas), names)
        first = self.commit("p1.rs", "fn p1() {}\n")
        self.land(names[0], base, first)
        key = self.reject_patch(names[1], first, "p2", ["Split owners.", "Split callers.", "Keep diagnostics."])
        pins = _pins(self.store, *key)
        replacements = [dict(self.proposed_slice(name, 2, 3000), findings=[i]) for i, name in enumerate(siblings, 1)]
        good = {"pins": pins, "base": first, "author": ["planner", "high"], "replacement_patches": replacements,
                "final_tests": [exact("audit::sibling_split")],
                "patch_specs": [{"item": names[2], "spec_text": patches[2]["spec_text"].replace("Tests pass", "Guard callers.")}]}
        revision = [10]

        def refuse(pattern, review=None, **changes):
            payload = {**good, **changes}
            receipt = digest(payload)
            review = {"verdict": "approve", "receipt": receipt, "notes": "Verified.", "reviewer": ["agy", "astra"],
                      **(review or {})}
            revision[0] += 1
            _record_revision(self.store, item=payload["pins"]["item"], event_id=pins["event"], review_id=pins["review"],
                             ruling_id=pins["ruling"], revision=revision[0], plan_digest=receipt, payload=payload,
                             review=review, verdict="approve", failure_type="", notes="Verified.")
            dump = list(self.store._conn.iterdump())
            with self.subTest(pattern=pattern), self.assertRaisesRegex(ValueError, pattern):
                _install_patch_revision(self.store, self.repo, payload, review)
            self.assertEqual(list(self.store._conn.iterdump()), dump)

        uncovered = [dict(replacements[2], findings=[1]), *replacements[:2]]
        spec = lambda item: {"item": item, "spec_text": patches[2]["spec_text"].replace(names[2], item)}
        refuse("independent approval", review={"receipt": "0" * 64})
        refuse("cover every upheld finding", replacement_patches=uncovered)
        refuse("paused slice", pins=dict(pins, item=names[0]))
        refuse("Unexpected flat replacement fields", retires=["legacy tool"])
        refuse("open, idle", patch_specs=[spec(names[0])])
        refuse("open, idle", patch_specs=[spec(held)])
        self.store._conn.execute("UPDATE work_items SET status='running' WHERE item=?", (names[2],))
        refuse("unlanded idle")
        self.store._conn.execute("UPDATE work_items SET status='queued' WHERE item=?", (names[2],))

        outer, owner = self.store.get_item(PARENT), self.store.get_item(held)
        review = {"verdict": "approve", "receipt": digest(good), "notes": "Verified.", "reviewer": ["agy", "astra"]}
        _record_revision(self.store, item=names[1], event_id=pins["event"], review_id=pins["review"],
                         ruling_id=pins["ruling"], revision=1, plan_digest=digest(good), payload=good, review=review,
                         verdict="approve", failure_type="", notes="Verified.")
        self.assertEqual(_install_patch_revision(self.store, self.repo, good, review), siblings)
        active = [*names[:1], *siblings, *names[2:]]
        self.assertEqual([tuple(row) for row in _active_flat_patch_rows(self.store, held)], list(zip(active, range(6))))
        self.assertEqual(self.store.get_item(names[1]).status, "cancelled")
        held_now = self.store.get_item(held)
        self.assertEqual((held_now.status, held_now.park_reason, held_now.spec_sha256),
                         (owner.status, owner.park_reason, owner.spec_sha256))
        self.assertEqual(self.store.get_item(PARENT), outer)
        self.assertEqual([row[0] for row in self.store._conn.execute(
            "SELECT item FROM split_completion_slices WHERE parent=? ORDER BY position", (held,))], active)
        self.assertEqual({split_depth(self.store, name) for name in active}, {1})
        self.assertFalse(admission_allowed(self.store, names[1]))
        self.assertTrue(all(admission_allowed(self.store, name) for name in active))
        gate = children[0]
        self.assertEqual([self.store.get_item(name).depends_on for name in active[1:]],
                         [(gate, names[0]), (gate, siblings[0]), (gate, siblings[1]), (gate, siblings[2]), (gate, names[2])])
        self.assertEqual(self.store.get_item(held).depends_on, (gate, *active))
        self.assertEqual(self.store.get_item(names[2]).spec_sha256, compute_spec_sha256(good["patch_specs"][0]["spec_text"]))
        self.assertEqual(dispatch_base(self.store, self.repo, get_slice(self.store, siblings[0])), first)
        self.assertTrue(seals_current(self.store, held))
        self.assertEqual(self.eligible(), [siblings[0]])
        for name in (*siblings, names[2]):
            context = patch_context(self.store, name)
            self.assertEqual(f"refs/factory/recovery/{pins['rejected_head']}" in context, name in siblings)
        self.assertIn("Keep diagnostics.", patch_context(self.store, siblings[2]))
        self.assertIn("Guard callers.", self.store.get_item(names[2]).spec_text)
        for name in (siblings[0], names[2]):
            row = self.store._conn.execute(
                "SELECT f.position, f.target, p.* FROM flat_split_patches f JOIN flat_split_plans p ON p.item=f.target "
                "WHERE f.item=?", (name,)).fetchone()
            self.assertEqual(_installed_patch_pins(self.store, self.store.get_item(name), outer, row)["target"], held)
        refuse("already installed")
        prior = first
        for name in active[1:]:
            head = self.commit(f"{name}.rs", f"fn {name.replace('-', '_')}() {{}}\n")
            self.land(name, prior, head)
            prior = head
        chain = landed_chain(self.store, self.repo, held)
        self.assertEqual([name for name, _ in chain], active)
        context = completion_context(self.store, held)
        self.assertIn(f"refs/factory/recovery/{pins['rejected_head']}", context)
        self.assertEqual(completion_requirements(self.store, self.store.get_item(held))[1], (
            "test", "-p", "compiler", "--lib", "--no-fail-fast", "--", "--exact", "refs::resolve", "audit::sibling_split"))

    def test_reviewed_amendment_retires_a_derived_mechanism_and_keeps_the_sealed_acceptance(self):
        children, base, rejected, *original_evidence = self.prepare_flat_replacement()
        held, downstream = children[1:3]
        first, second = "import-audit", "import-migration"
        tool, derived, retained = "derived_checker.py", "checker::accepts_imports", "audit::indirect_import"
        retired_strings = (tool, derived)

        def exact(name, harness="lib"):
            return {"package": "compiler", "harness": harness, "name": name}

        def spec(item, acceptance):
            return (f"item: {item}\nallowed_languages: rust\nOutcome: Audit production imports\n"
                    f"Non-goals: Change behavior\nSketch: Move the import audit\nAcceptance: {acceptance}")

        def scopes(kinds, acceptance, tests):
            scope = dict(self.proposed_slice(first, 2, 3000)["scope"], tests=tests)
            return [{"kind": kind, "scope": scope, "findings": [1, 2] if index == 0 else [],
                     "acceptance": f"{acceptance} ({kind})"} for index, kind in enumerate(kinds)]

        patches = [dict(self.proposed_slice(name, 2, 3000), findings=[index], spec_text=spec(name, acceptance))
                   for index, (name, acceptance) in enumerate(
                       ((first, f"Run {tool} and the {derived} test."), (second, f"Rerun {tool} after the move.")), 1)]
        patches[0]["scope"]["tests"] = [f"python {tool}", "cargo test audit"]
        prompts, drafts = [], []

        def invoke(**kwargs):
            prompt = kwargs["prompt_path"].read_text()
            prompts.append((kwargs["suffix"], prompt))
            if kwargs["suffix"].startswith("_draft"):
                reply = drafts.pop(0)
            else:
                reply = {"verdict": "approve", "notes": "Verified against source.",
                         "receipt": re.search(r"exact receipt ([a-f0-9]{64})", prompt)[1]}
            return kwargs["selected"][0], "planner", "high", json.dumps(reply)

        all_scopes = ("audit", "ownership", "diagnostics")
        with patch("factory.flat_split._invoke_one_cli_reviewer", side_effect=invoke):
            drafts.append({"patches": patches, "final_tests": [exact(derived)]})
            self.assertEqual(route(self.dispatcher, held, *original_evidence, quotas=self.quotas), [first, second])
            sealed_outer, sealed_held = self.store.get_item(PARENT), self.store.get_item(held)
            plan_row = tuple(self.store._conn.execute("SELECT * FROM flat_split_plans WHERE item=?", (held,)).fetchone())
            orders = [(row.item, row.depends_on, row.status, row.hold_landing)
                      for row in map(self.store.get_item, (second, held, downstream, PARENT))]
            self.assertIn(tool, self.store.get_item(first).spec_text)

            # A normal revision adds a prior exact test and cites the derived tool in its evidence.
            key1 = self.reject_patch(first, base, "first", [f"{tool} misses indirect imports.",
                                                            "Keep finalization in its owner."])
            drafts.append({"scopes": scopes(all_scopes, f"Run {tool} over every import", [f"python {tool}"]),
                           "final_tests": [exact(retained)]})
            self.assertEqual(route(self.dispatcher, *key1, quotas=self.quotas), [first])
            self.assertEqual(_focused_commands([exact(derived), exact(retained)]),
                             completion_requirements(self.store, self.store.get_item(held))[1:])
            history = [tuple(row) for row in self.store._conn.execute(
                "SELECT * FROM flat_split_patch_revisions ORDER BY event_id")]
            first_revisions = list_revisions(self.store, *key1)

            # The reviewed amendment retires the failed derived mechanism. Drafts that leave it in the active
            # sibling spec or restate it in the replacement scopes are refused before review.
            key2 = self.reject_patch(first, base, "second", [f"{tool} rejects valid re-exports, and {derived} is wrong.",
                                                             "Finalization has no single owner."])
            amendment = {
                "scopes": scopes(("audit", "diagnostics"), "Trace each production import", ["cargo test audit"]),
                "final_tests": [], "retires": [tool], "retired_tests": [exact(derived)],
                "patch_specs": [{"item": first, "spec_text": spec(first, "Trace every production import.")}],
            }
            restated = dict(amendment, scopes=scopes(("audit",), f"Still run {tool}", ["cargo test audit"]),
                            patch_specs=[*amendment["patch_specs"],
                                         {"item": second, "spec_text": spec(second, "Verify the migration.")}])
            drafts.extend([amendment, restated, dict(amendment, scopes=scopes(("audit", "diagnostics"), "Trace imports",
                           ["cargo test audit"]), patch_specs=restated["patch_specs"])])
            self.assertEqual(route(self.dispatcher, *key2, quotas=self.quotas, max_revisions=3), [first])
        self.assertEqual([(r["verdict"], r["failure_type"]) for r in list_revisions(self.store, *key2)],
                         [("reject", "draft_validation_error"), ("reject", "draft_validation_error"), ("approve", "")])
        self.assertRegex(list_revisions(self.store, *key2)[0]["notes"], "second.*import-migration|import-migration.*names")
        self.assertRegex(list_revisions(self.store, *key2)[1]["notes"], "must not name")
        self.assertEqual([suffix for suffix, _ in prompts if suffix.startswith("_review_r3")],
                         ["_review_r3_audit", "_review_r3_diagnostics"])

        def assert_retired_omitted(label, text):
            for text_retired in retired_strings:
                self.assertNotIn(text_retired, text, label)
            self.assertIn(retained, text, label)

        # Active contexts drop the retired mechanism but keep the retained test from the earlier revision.
        for label, text in (("first", patch_context(self.store, first)), ("second", patch_context(self.store, second)),
                            ("completion", completion_context(self.store, held))):
            assert_retired_omitted(label, text)
        self.assertEqual(completion_requirements(self.store, self.store.get_item(held)),
                         (WORKSPACE_CHECK, *_focused_commands([exact(retained)])))
        for item in (first, second):
            row = self.store.get_item(item)
            self.assertNotIn(tool, row.spec_text)
            self.assertEqual(row.spec_sha256, compute_spec_sha256(row.spec_text))
            self.assertEqual(self.store._conn.execute("SELECT spec_sha FROM retrospective_slices WHERE item=?",
                                                       (item,)).fetchone()[0], row.spec_sha256)
        self.assertEqual(self.store.get_item(first).status, "queued")
        # Original evidence, earlier revisions and all seals, order and holds survive untouched.
        self.assertEqual(tuple(self.store._conn.execute("SELECT * FROM flat_split_plans WHERE item=?", (held,)).fetchone()),
                         plan_row)
        self.assertEqual([tuple(row) for row in self.store._conn.execute(
            "SELECT * FROM flat_split_patch_revisions ORDER BY event_id")][:len(history)], history)
        self.assertEqual(list_revisions(self.store, *key1), first_revisions)
        self.assertEqual([(row.item, row.depends_on, row.status, row.hold_landing)
                          for row in map(self.store.get_item, (second, held, downstream, PARENT))], orders)
        self.assertEqual((self.store.get_item(PARENT), self.store.get_item(held)), (sealed_outer, sealed_held))
        # A landed patch can still cite retired verification alongside active acceptance.
        landed_spec = f"Run {tool} and {derived}.\nRun cargo test -p compiler --test sibling\n"
        active_patches = [{"spec_text": self.store.get_item(item).spec_text} for item in (first, second)]
        with patch("factory.flat_split._active_patches", return_value=[*active_patches, {"spec_text": landed_spec}]):
            self.assertEqual(completion_suite_inputs(self.store, held), (None, [
                sealed_outer.spec_text, spec(first, "Trace every production import.") + "\n",
                spec(second, "Verify the migration.") + "\n",
                "Run [retired] and [retired].\nRun cargo test -p compiler --test sibling\n",
            ]))
        self.assertEqual(self.store.get_item(PARENT).spec_sha256, self.spec.spec_sha256)
        self.assertEqual(self.store.get_item(first).depends_on, (children[0],))
        self.assertEqual(self.store.get_item(second).depends_on, (children[0], first))
        self.assertEqual(sealed_held.depends_on, (children[0], first, second))
        self.assertEqual(self.git("rev-parse", f"refs/factory/recovery/{rejected}"), rejected)
        self.assertEqual(self.eligible(), [first])
        # The installed amendment answers its own failure, so no late diagnosis can overwrite it.
        self.assertIsNone(needs_retrospective(self.store, first, repo=self.repo))

        run = self.dispatcher.dispatch_one(first, base_sha=base, quotas=self.quotas, launcher=lambda *_: (4100, 4100))
        assert_retired_omitted("worker", run.worker_packet)
        self.assertIn("Trace every production import.", run.worker_packet)
        key3 = self.reject_patch(first, base, "third", ["Diagnostics lose the originating import.",
                                                        "Finalization still lacks one owner."], run_id=run.run_id)

        # A later revision sees only the active plan: retired names are scrubbed everywhere in its prompts.
        prompts.clear()
        smuggled = {"scopes": scopes(all_scopes, "Trace imports", ["cargo test audit"]),
                    "final_tests": [exact("audit::report")],
                    "patch_specs": [{"item": held, "spec_text": spec(held, "Replace the sealed target.")}]}
        drafts.extend([smuggled, {key: smuggled[key] for key in ("scopes", "final_tests")}])
        with patch("factory.flat_split._invoke_one_cli_reviewer", side_effect=invoke):
            self.assertEqual(route(self.dispatcher, *key3, quotas=self.quotas, max_revisions=2), [first])
        self.assertEqual([r["failure_type"] for r in list_revisions(self.store, *key3)],
                         ["draft_validation_error", ""])
        self.assertIn("may propose only review scopes", list_revisions(self.store, *key3)[0]["notes"])
        self.assertEqual(len(prompts), 5)
        for label, text in prompts:
            assert_retired_omitted(label, text)
        installed_plan = json.loads(next(line for line in prompts[0][1].splitlines()
                                         if line.startswith("Installed flat plan: ")).removeprefix("Installed flat plan: "))
        self.assertEqual([test["name"] for test in installed_plan["final_tests"]], [retained])
        self.assertEqual([compute_spec_sha256(part["spec_text"]) for part in installed_plan["patches"]],
                         [self.store.get_item(item).spec_sha256 for item in (first, second)])
        for text in (patch_context(self.store, first), completion_context(self.store, held)):
            assert_retired_omitted("later revision", text)
        self.assertEqual(completion_requirements(self.store, self.store.get_item(held))[1:],
                         _focused_commands([exact(retained), exact("audit::report")]))
        self.assertEqual(self.store.get_item(held), sealed_held)
        self.assertEqual(self.store.get_item(PARENT), sealed_outer)
        self.assertEqual(self.store.get_item(first).status, "queued")

        # Retirements apply in order, so a test added again later is never hidden.
        plan = {"final_tests": [exact(derived)]}
        revisions = [{"final_tests": [exact(retained)]},
                     {"final_tests": [], "retired_tests": [exact(derived)], "retires": [tool]}]
        self.assertEqual([test["name"] for test in _active_tests(plan, revisions)], [retained])
        self.assertEqual([test["name"] for test in _active_tests(plan, [*revisions, {"final_tests": [exact(derived)]}])],
                         [retained, derived])

        # Amendment-only fields never reach the sealed parent, a sealed test or a patch outside this plan.
        key4 = self.reject_patch(first, base, "fourth", ["Report the import chain.", "Keep one finalization owner."])
        pins = _pins(self.store, *key4)
        before_sealed = (self.store.get_item(PARENT), self.store.get_item(held))
        outer_spec = spec(PARENT, "Replace the sealed parent.")
        revision = [10]

        def refused(extra, pattern, *, all_kinds=True, tests=None, reseal=None):
            payload = {"pins": pins, "base": base, "final_tests": [exact("audit::chain")] if tests is None else tests,
                       "author": ["planner", "high"],
                       "scopes": scopes(all_scopes if all_kinds else ("audit",), "Trace imports", ["cargo test audit"]),
                       **extra}
            receipt = digest(payload)
            review = {"verdict": "approve", "receipt": receipt, "reviewer": ["agy", "astra"], "scopes": [
                {"kind": part["kind"], "verdict": "approve", "receipt": _scope_receipt(receipt, part["kind"]),
                 "notes": "Verified.", "reviewer": ["agy", "astra"]} for part in payload["scopes"]]}
            revision[0] += 1
            _record_revision(self.store, item=first, event_id=key4[1], review_id=key4[2], ruling_id=key4[3],
                             revision=revision[0], plan_digest=receipt, payload=payload, review=review,
                             verdict="approve", failure_type="", notes="Verified.")
            dump = list(self.store._conn.iterdump())
            mock = {"return_value": reseal} if reseal else {"wraps": _amended_specs}
            with (self.subTest(extra=sorted(extra)), self.assertRaisesRegex(ValueError, pattern),
                  patch("factory.flat_split._amended_specs", **mock)):
                _install_patch_revision(self.store, self.repo, payload, review)
            self.assertEqual(list(self.store._conn.iterdump()), dump)
            self.assertEqual((self.store.get_item(PARENT), self.store.get_item(held)), before_sealed)

        unexpected = "Unexpected flat replacement fields"
        refused({"patch_specs": [{"item": PARENT, "spec_text": outer_spec}]}, unexpected)
        refused({"retired_tests": [exact(retained)]}, unexpected)
        refused({"retires": ["legacy_probe.py"], "retired_tests": [exact(retained)],
                 "patch_specs": [{"item": PARENT, "spec_text": outer_spec}]}, "only installed child patches",
                all_kinds=False)
        refused({"retires": ["legacy_probe.py"], "patch_specs": [{"item": held, "spec_text": spec(held, "Hold.")}]},
                "only installed child patches", all_kinds=False)
        refused({"retires": ["reverse dependencies"]}, "sealed parent spec", all_kinds=False)
        # The reseal loop holds even if validation were bypassed: the sealed parent is never rewritten.
        refused({"retires": ["legacy_probe.py"]}, "not 'compiler-layer-extraction'", all_kinds=False,
                reseal=[validate_acceptance_spec(outer_spec)])
        refused({"retires": ["legacy_probe.py"], "retired_tests": [exact(retained), exact("audit::report")]},
                "at least one exact test", all_kinds=False, tests=[])
        refused({"retires": ["legacy_probe.py"], "retired_tests": [exact(derived)]}, "currently active exact tests",
                all_kinds=False)
        smuggled_plan = {"pins": {"item": held}, "base": base, "patches": patches, "final_tests": [exact(retained)],
                         "retired_tests": [exact(retained)]}
        before = list(self.store._conn.iterdump())
        with self.assertRaisesRegex(ValueError, unexpected):
            validate_install(self.store, smuggled_plan, {"verdict": "approve", "receipt": digest(smuggled_plan)})
        self.assertEqual(list(self.store._conn.iterdump()), before)

    def test_duty_routes_reviewed_flat_plan_and_holds_successors_until_audited(self):
        children, base, rejected, event_id, review_id, ruling_id = self.prepare_flat_replacement()
        first, blocked, successor, *_ = children
        old_seal = self.store.get_item(blocked).spec_sha256
        self.store.record_run_start(
            run_id="later-failure", item=blocked, worktree_slug=blocked, round_number=4,
            arm_key="standard:terra:high:codex", pid=124, pgid=124, base_sha=base,
        )
        self.store.finish_run_record("later-failure", status="failed", exit_code=1, head_sha=base)
        self.store.update_item_state(blocked, status="paused_diagnosis")
        self.assertEqual(self.store.list_runs(item=blocked, limit=1)[0]["run_id"], "later-failure")
        self.assertIsNone(self.store.get_item(blocked).head_sha)
        self.assertEqual(_pins(self.store, blocked, event_id, review_id, ruling_id)["rejected_head"], rejected)
        for sql, args in (
            ("UPDATE reviews SET run_id=? WHERE id=?", ("missing-run", review_id)),
            ("UPDATE reviews SET review_base_sha=? WHERE id=?", (self.master, review_id)),
            ("UPDATE reviews SET review_head_sha=? WHERE id=?", (base, review_id)),
            ("UPDATE reviews SET spec_sha256=? WHERE id=?", ("e" * 64, review_id)),
            ("UPDATE runs SET item=? WHERE run_id=?", (first, "rejected")),
            ("UPDATE runs SET base_sha=? WHERE run_id=?", (self.master, "rejected")),
            ("UPDATE runs SET head_sha=? WHERE run_id=?", (base, "rejected")),
            ("UPDATE runs SET status=? WHERE run_id=?", ("succeeded", "rejected")),
            ("UPDATE work_items SET head_sha=? WHERE item=?", (base, blocked)),
        ):
            with self.subTest(evidence=sql):
                self.store._conn.execute("SAVEPOINT mismatched_evidence")
                try:
                    self.store._conn.execute(sql, args)
                    with self.assertRaisesRegex(ValueError, "must match the paused slice"):
                        _pins(self.store, blocked, event_id, review_id, ruling_id)
                finally:
                    self.store._conn.execute("ROLLBACK TO mismatched_evidence")
                    self.store._conn.execute("RELEASE mismatched_evidence")
        self.assertEqual(self.eligible(), [])
        first_patch = self.proposed_slice("opaque-ids", 24, 199_999)
        second_patch = self.proposed_slice("remove-imports", 24, 199_999)
        first_patch["findings"], second_patch["findings"] = [1], [2]
        suite_requirements = [{"package": "compiler", "harness": "lib", "module": "refs"}]
        draft = {"patches": [first_patch, second_patch],
                 "suite_requirements": suite_requirements,
                 "final_tests": [{"package": "compiler", "harness": "lib", "name": "refs::resolve"}]}
        decision = {"action": "route_flat_replacement", "item": blocked, "event_id": event_id,
                    "review_id": review_id, "ruling_id": ruling_id,
                    "fix_scope": "Repartition the oversized scope and verify the exact receipt."}
        receipt_override = None
        scopes = []
        pools = []

        def invoke(**kwargs):
            prompt = kwargs["prompt_path"].read_text()
            self.assertIn("/.claude/worktrees/", kwargs["worktree_path"].as_posix())
            self.assertIn(old_seal, prompt)
            self.assertIn(rejected, prompt)
            self.assertIn("opaque IDs first", prompt)
            pool = kwargs["selected"][0]
            pools.append(pool)
            if kwargs["suffix"].startswith("_draft"):
                self.assertIn("primary ownership cut", prompt)
                self.assertIn("directly affected callers and tests surfaced by the workspace build/typechecker gate", prompt)
                self.assertIn("every upheld review/Chair finding", prompt)
                reply = draft
            else:
                self.assertIn("Independently verify", prompt)
                self.assertIn("ordered, independently verifiable checkpoints", prompt)
                self.assertIn("coverage of the parent spec and every upheld review/Chair finding", prompt)
                self.assertIn("exact final tests, and intact pins, recovery SHA, serial prerequisites and downstream holds", prompt)
                self.assertIn("Do not reject solely because an incidental caller file, constructor call site or exact test-harness path", prompt)
                receipt = re.search(r"exact receipt ([a-f0-9]{64})", prompt)[1]
                reply = {"verdict": "approve", "notes": "Verified that both import edges have buildable checkpoints.",
                         "receipt": receipt_override or receipt}
                scopes.append(prompt)
            return pool, "planner", "high", json.dumps(reply)

        def audit():
            with patch("factory.flat_split._invoke_one_cli_reviewer", side_effect=invoke):
                return run_duty_audit(self.dispatcher, quotas=self.quotas, force=True,
                                      audit_fn=lambda *_: json.dumps(decision))

        scope = second_patch["scope"]
        paths = scope["changed_paths"][:]
        for changed, chars in (([*paths, "extra.rs"], 199_999), (paths, 200_000)):
            with self.subTest(file_count=len(changed), chars=chars):
                scope.update(changed_paths=changed, estimated_diff_chars=chars,
                             split_recommendation="Land callers with their owner.")
                rationale = scope.pop("split_recommendation")
                with self.assertRaisesRegex(ValueError, "recommendation"):
                    _plan_choices(draft["patches"], 2)
                scope["split_recommendation"] = rationale
                warnings = _plan_choices(draft["patches"], 2)
                self.assertEqual(len(warnings), 1)
                self.assertIn(scope["split_recommendation"], warnings[0])
        scope.update(changed_paths=paths, estimated_diff_chars=199_999)
        self.assertEqual(_plan_choices(draft["patches"], 2), [])
        with self.assertRaisesRegex(ValueError, "cover every upheld finding"):
            _plan_choices([first_patch, {**second_patch, "findings": [1]}], 2)
        receipt_override = "stale"
        self.assertEqual(audit()["action"], "flat_replacement_deferred")
        self.assertEqual(self.eligible(), [])
        self.store.resolve_inbox_event(event_id, "duty_self_repair_landed:factory-commit")
        receipt_override = None
        self.assertEqual(audit()["action"], "route_flat_replacement")
        self.assertEqual(pools[-2:], ["codex", "agy"] if pools[-2] == "codex" else ["agy", "codex"])
        self.assertIn("Remove closure imports", scopes[-1])
        self.assertEqual(self.git("rev-parse", f"refs/factory/recovery/{rejected}"), rejected)
        self.assertEqual(get_split(self.store, blocked)["rejected_head"], rejected)
        self.assertEqual(get_split(self.store, PARENT)["retro_id"], RETROSPECTIVE)
        self.assertEqual(self.store.get_item(PARENT).spec_sha256, self.spec.spec_sha256)
        self.assertEqual(self.store.get_item(blocked).spec_sha256, old_seal)
        self.assertEqual(split_depth(self.store, "opaque-ids"), 1)
        self.assertEqual(split_depth(self.store, "remove-imports"), 1)
        self.assertEqual(self.eligible(), ["opaque-ids"])
        calls = len(pools)
        self.assertEqual(audit()["action"], "route_flat_replacement")
        self.assertEqual(len(pools), calls)

        newer = self.commit("unrelated.rs", "fn unrelated() {}\n")
        self.git("update-ref", "refs/remotes/origin/master", newer)
        run = self.dispatcher.dispatch_one("opaque-ids", base_sha=base, quotas=self.quotas,
                                           launcher=lambda *_: (4100, 4100))
        for clause in ("planned path list represents the primary ownership cut", "callers and tests surfaced",
                       "workspace build/typechecker gate", "Independent cold code review", "lossless raw diff parts",
                       "bound receipts", "Exact passing tests", "independent parent completion review"):
            self.assertIn(clause, run.worker_packet)
        self.assertEqual(self.store.get_run(run.run_id)["base_sha"], base)
        self.git("checkout", "--detach", base)
        over = self.commit("compiler.rs", "fn oversized() {}\n" + " // large\n" * 23_000)
        size_review = review_completed_run(
            config=self.cfg, store=self.store, item=self.store.get_item("opaque-ids"),
            run_id=run.run_id, worktree_path=self.repo, base_sha=base, head_sha=over, worker_pool="codex",
            reviewer_fn=lambda *_: json.dumps(dict(verdict="reject", notes="Missing caller",
                                                   split_recommendation="Move the caller with its definition.")),
        )
        self.assertEqual(size_review.reviewer_model, "injected-cold-reviewer")
        self.git("checkout", "--detach", newer)
        opaque = self.commit("ids.rs", "pub struct PackageId(u32);\n")
        self.store.finish_run_record(run.run_id, status="succeeded", exit_code=0, head_sha=opaque)
        self.store.update_item_state("opaque-ids", status="ready_to_land", head_sha=opaque)
        self.assertEqual(self.eligible(), [])
        self.land("opaque-ids", newer, opaque)
        self.assertEqual(self.eligible(), ["remove-imports"])
        second = self.dispatcher.dispatch_one("remove-imports", base_sha=opaque, quotas=self.quotas,
                                              launcher=lambda *_: (4200, 4200))
        final = self.commit("compiler.rs", "use ids::PackageId;\n")
        self.store.finish_run_record(second.run_id, status="succeeded", exit_code=0, head_sha=final)
        self.land("remove-imports", opaque, final)
        self.assertEqual(self.eligible(), [])
        self.assertEqual(landed_chain(self.store, self.repo, blocked),
                         (("opaque-ids", opaque), ("remove-imports", final)))
        with patch("factory.split_review.launch_claimed_role", return_value=True) as launch:
            self.assertTrue(schedule_split_review(self.dispatcher, config_path=None))
            self.assertIn(blocked, launch.call_args.args[-1])

        fingerprint = _capture_fingerprint(self.repo)
        test = ("test", "-p", "compiler", "--lib", "--no-fail-fast", "--", "--exact", "refs::resolve")

        def cargo(_config, _checkout, head, required, _logs, **kwargs):
            self.assertEqual(head, final)
            self.assertEqual(required, (WORKSPACE_CHECK, test))
            target, = kwargs["listing_targets"]
            suite, = kwargs["select_suites"]({target: ["refs::resolve"]})["suites"]
            return [
                {"job": "workspace", "args": list(WORKSPACE_CHECK), "head": final, "exit_code": 0,
                 "source_fingerprint": fingerprint},
                {"job": "focused", "args": list(test), "head": final, "exit_code": 0,
                 "source_fingerprint": fingerprint, "tests": [{"name": "refs::resolve", "status": "ok"}]},
                {"job": "suite", "args": suite["args"], "head": final, "exit_code": 0,
                 "source_fingerprint": fingerprint, "suite_counts": [1, 0]},
            ]

        with patch("factory.split_review.ensure_required_cargo_checks", side_effect=cargo):
            approved = self.review_decision(self.dispatcher, blocked)
        for invalid, error in (
            ({**approved, "cargo_results": [approved["cargo_results"][0],
                {**approved["cargo_results"][1], "tests": [{"name": "refs::resolve", "status": "ignored"}]}]},
             "focused|Cargo|test"),
            ({**approved, "cargo_results": [approved["cargo_results"][0],
                {**approved["cargo_results"][1], "source_fingerprint": "0" * 64}]}, "clean landed source"),
            ({**approved, "production_import_audit": ""}, "production import audit"),
            ({**approved, "cargo_results": approved["cargo_results"][:1]}, "matching Cargo receipts"),
            ({**approved, "cargo_results": approved["cargo_results"][1:]}, "matching Cargo receipts"),
            ({**approved, "cargo_results": approved["cargo_results"][:2]}, "nonempty Cargo suite"),
            ({**approved, "suite_plan": None}, "reviewed Cargo suite plan"),
            ({**approved, "evidence_review": None}, "bound approval receipt for execution evidence"),
        ):
            with self.assertRaisesRegex(ValueError, error):
                complete_split(self.store, self.cfg, blocked, invalid)
            self.assertEqual(self.eligible(), [])
        self.store.set_flag("master_deferred_failed", "1")
        with self.assertRaisesRegex(ValueError, "green deferred checks"):
            complete_split(self.store, self.cfg, blocked, approved)
        self.assertEqual(self.eligible(), [])
        self.store.set_flag("master_deferred_failed", "0")
        self.assertEqual(complete_split(self.store, self.cfg, blocked, approved), final)
        self.assertEqual(self.eligible(), [successor])
        self.assertEqual(recover_event_570(self.store)[1], blocked)

    def test_event_570_dispatches_only_from_landed_bases_and_closes_only_after_review(self):
        self.cfg = replace(self.cfg, pools={"codex": PoolConfig("codex")}, arms=())
        self.dispatcher = Dispatcher(self.cfg, self.store)
        for item in ("html", "testgen", "stage-2", "postgres", "throughput"):
            self.store.upsert_item(item, item, requires_spec=False, hold_landing=item == "postgres")
        for item in ("html", "testgen", "stage-2"):
            self.store.set_item_edges(item, depends_on=[PARENT])
        self.store.update_item_state("stage-2", status="paused_diagnosis")
        self.store.update_item_state("postgres", status="ready_to_land")
        self.store.update_item_state("throughput", status="parked_for_doug")
        holds = {item: self.store.get_item(item) for item in ("stage-2", "postgres", "throughput")}

        children = recover_event_570(self.store)
        self.assertEqual(recover_event_570(self.store), children)
        self.assertEqual([self.store.get_item(item).title for item in children], [
            "Separate symbolic work from closure drivers", "Remove the remaining reverse dependencies",
            "Extract IR while preserving constructor authority", "Extract Stage A", "Extract closure",
        ])
        parent = self.store.get_item(PARENT)
        self.assertEqual((parent.status, parent.head_sha, parent.round_count), ("paused_escalated", REJECTED_HEAD, 2))
        self.assertEqual((get_split(self.store, PARENT)["retro_id"], get_split(self.store, PARENT)["source_event"]),
                         (RETROSPECTIVE, 570))

        review = {
            "spec_sha256": self.spec.spec_sha256, "landed_sha": self.master, "verdict": "approve",
            "full_spec_verified": True, "reviewer": "Independent reviewer",
            "verification_evidence": "Checked all parent outcomes against the final compiler and its tests.",
        }
        expected_base = self.master
        for index, child in enumerate(children):
            self.assertEqual(self.eligible(), [child])
            dispatch_one = self.dispatcher.dispatch_one

            def launch_stub(item, **kwargs):
                return dispatch_one(item, **kwargs, launcher=lambda *_: (4100 + index, 4100 + index))

            with patch.object(self.dispatcher, "dispatch_one", side_effect=launch_stub) as launch:
                run_ids = self.dispatcher._dispatch_eligible_batch(
                    quotas=self.quotas, host_overloaded=False, explicit_base_sha=REJECTED_HEAD,
                    cached_default_base=[], now=None,
                )
                self.assertEqual(launch.call_args.kwargs["base_sha"], expected_base)
            sha = self.commit(f"slice{index}.rs", f"fn extracted_{index}() {{}}\n")
            self.store.finish_run_record(run_ids[0], status="succeeded", exit_code=0, head_sha=sha)
            self.store.update_item_state(child, status="ready_to_land", head_sha=sha)
            self.assertEqual(self.eligible(), [])
            with self.assertRaisesRegex(ValueError, "final landed SHA"):
                complete_split(self.store, self.cfg, PARENT, {**review, "landed_sha": sha})

            self.store.record_landing_receipt(candidate_sha=sha, tree_sha=self.git("rev-parse", "HEAD^{tree}"),
                                              base_sha=expected_base, items=[child])
            self.store.record_landing(candidate_sha=sha, landed_sha=sha, items=[child], gate_exit_code=0, duration_sec=1)
            self.store.update_item_state(child, status="landed", head_sha=sha)
            if index < len(children) - 1:
                self.assertEqual(self.eligible(), [])
            self.git("update-ref", "refs/remotes/origin/master", sha)
            expected_base = sha
            # A newer master does not replace the pinned predecessor landing.
            later = self.commit(f"unrelated{index}.rs", f"fn unrelated_{index}() {{}}\n")
            self.git("update-ref", "refs/remotes/origin/master", later)

        self.assertEqual(self.eligible(), [])
        with self.assertRaisesRegex(ValueError, "verification evidence"):
            complete_split(self.store, self.cfg, PARENT, {**review, "full_spec_verified": False})
        with self.assertRaisesRegex(ValueError, "sealed parent spec"):
            complete_split(self.store, self.cfg, PARENT, {**review, "spec_sha256": "stale"})
        with self.assertRaisesRegex(ValueError, "final landed SHA"):
            complete_split(self.store, self.cfg, PARENT, {**review, "landed_sha": later})
        dispatcher = Dispatcher(replace(self.cfg, pools={"claude": PoolConfig("claude")}, arms=(),
                                        reviewer_commands={"claude": ("unused",)}), self.store)
        self.assertEqual(complete_split(self.store, dispatcher.config, PARENT, self.review_decision(dispatcher)), sha)
        self.assertEqual(set(self.eligible()), {"html", "testgen"})
        self.assertEqual(get_split(self.store, PARENT)["rejected_head"], REJECTED_HEAD)
        self.assertEqual({item: self.store.get_item(item) for item in holds}, holds)

    def test_rejects_invalid_plan_before_any_slice_can_dispatch(self):
        def slice_spec(item, depends_on):
            return {
                "item": item, "title": item, "task_class": "standard", "depends_on": depends_on,
                "spec_text": f"item: {item}\nallowed_languages: rust\nOutcome: Extract helper\n"
                             "Non-goals: Change behavior\nSketch: Move helper\nAcceptance: Tests pass",
            }
        before = self.store.get_item(PARENT)
        with self.assertRaisesRegex(ValueError, "missing or circular prerequisite"):
            execute_split_item(self.store, PARENT, [slice_spec("a", []), slice_spec("b", ["b"])], retro_id="bad")
        self.assertEqual(self.store.get_item(PARENT), before)
        self.assertIsNone(self.store.get_item("a"))

    def test_spot_checked_small_slice_requires_a_receipt_for_the_entire_patch(self):
        child = recover_event_570(self.store)[0]
        sha = self.commit("compiler.rs", "fn after() {}\n")
        calls = []

        def reviewer(prompt, _item, diff):
            receipt = re.search(r'"reviewed_part"\s*:\s*"([a-f0-9]{64})"', prompt)
            if receipt:
                calls.append(diff)
            # A fitting slice gets one pass; an admitted spot check escalates it to receipted parts.
            return json.dumps({"verdict": "approve", "rejection_reason": "none",
                               "notes": "Read the patch" if receipt else "Spot-checked the patch",
                               "reviewed_part": receipt.group(1) if receipt and accept_part else ""})

        for accept_part in (False, True):
            with self.subTest(accept_part=accept_part):
                result = review_completed_run(
                    config=self.cfg, store=self.store, item=self.store.get_item(child), run_id=f"run-{accept_part}",
                    worktree_path=self.repo, base_sha=self.master, head_sha=sha, worker_pool="codex", reviewer_fn=reviewer,
                )
                self.assertEqual(result.verdict, "approve" if accept_part else "reject")
        self.assertTrue(calls)
        self.assertEqual(calls[-1].strip(), self.git("diff", "--no-renames", self.master, sha))

    def landed_review_fixture(self, parent=PARENT, *, files_per_slice=(17, 17, 17)):
        self.cfg = replace(self.cfg, reviewer_commands={"codex": ("unused",), "agy": ("unused",)})
        self.dispatcher = Dispatcher(self.cfg, self.store)
        for item, status, hold in (
            ("successor", "queued", False), ("stage-2", "paused_diagnosis", False),
            ("postgres", "ready_to_land", True), ("throughput", "parked_for_doug", False),
        ):
            self.store.upsert_item(item, item, requires_spec=False, hold_landing=hold)
            self.store.update_item_state(item, status=status)
        self.store.set_item_edges("successor", depends_on=[parent])
        holds = {item: self.store.get_item(item) for item in ("stage-2", "postgres", "throughput")}
        with self.store._conn:
            self.store._conn.execute(
                """INSERT INTO inbox_events(id,category,item,summary,detail,created_at)
                   VALUES(587,'audit',?,'Split fixture','Three slices',0)""", (parent,),
            )
        slices = [self.proposed_slice(f"slice-{i}", 17, 45_000) for i in range(3)]
        children = execute_split_item(
            self.store, parent, [{**spec, "task_class": "standard"} for spec in slices], retro_id="fixture",
        )
        base = self.master
        for index, item in enumerate(children):
            self.store.record_run_start(run_id=item, item=item, worktree_slug=item, round_number=1,
                                        arm_key="standard:terra:high:codex", pool="codex", pid=123, pgid=123)
            for path in range(files_per_slice[index]):
                (self.repo / f"slice-{index}-{path:02}.rs").write_text(
                    f"// slice {index}, file {path}\n" + "// covered change\n" * 150
                )
            self.git("add", ".")
            self.git("commit", "-m", item, "-m", f"Work-Item: {item}")
            head = self.git("rev-parse", "HEAD")
            self.store.finish_run_record(item, status="succeeded", exit_code=0, head_sha=head)
            self.store.record_landing_receipt(candidate_sha=head, tree_sha=self.git("rev-parse", "HEAD^{tree}"),
                                              base_sha=base, items=[item])
            self.store.record_landing(candidate_sha=head, landed_sha=head, items=[item], gate_exit_code=0,
                                      duration_sec=1)
            self.git("update-ref", "refs/remotes/origin/master", head)
            self.store.update_item_state(item, status="ready_to_land", head_sha=head)
            with patch("factory.split_review.launch_claimed_role") as launch:
                self.assertFalse(schedule_split_review(self.dispatcher, config_path=None))
                launch.assert_not_called()
            if index < len(children) - 1:
                self.store.update_item_state(item, status="landed", head_sha=head)
            base = head
        return holds, children[-1], head

    def review_decision(self, dispatcher, parent=PARENT):
        def reviewer(**kwargs):
            schema = json.loads(kwargs["prompt_path"].read_text().rsplit("Return JSON with this schema: ", 1)[1])
            return kwargs["selected"][0], "reviewer", "high", json.dumps({
                **schema, "verdict": "approve", "rejection_reason": "none",
                "notes": "Verified the extraction, reverse dependencies and failure owners at the pinned SHA.",
            })

        chain = landed_chain(self.store, self.repo, parent)
        run_dir = dispatcher.config.effective_runs_dir / f"manual-review-{chain[-1][1]}"
        run_dir.mkdir(parents=True)
        with patch("factory.split_review._invoke_one_cli_reviewer", side_effect=reviewer):
            return _review(dispatcher, self.store.get_item(parent), chain, run_dir)

    def test_event_588_manual_completion_requires_bound_full_parent_review(self):
        item = EVENT_588_PARENT
        spec = self.install_parent(item)
        _, last, head = self.landed_review_fixture(item)
        self.store.update_item_state(last, status="landed", head_sha=head)
        legacy = {
            "verdict": "approve", "full_spec_verified": True, "reviewer": "Independent reviewer",
            "spec_sha256": spec.spec_sha256, "landed_sha": head,
            "verification_evidence": "Checked the three child reviews and inspected draft.rs.",
        }
        review_path = self.repo.parent / "review.json"

        def submit(review):
            review_path.write_text(json.dumps(review))
            with patch("factory.cli.load_config", return_value=self.cfg), redirect_stdout(io.StringIO()):
                return main(["complete-split", "--item", item, "--review", str(review_path)])

        parent = self.store.get_item(item)
        decision = self.review_decision(self.dispatcher, item)
        self.assertEqual(decision["completion_event_id"], 588)
        parts = decision["parts"]
        self.assertGreaterEqual(len(parts), 3)
        for review, error in (
            (legacy, "gated base"),
            ({**decision, "base_sha": head}, "gated base"),
            ({**decision, "diff_sha256": "0" * 64}, "diff SHA-256"),
            ({**decision, "parts": parts[:-1]}, "every patch part"),
            ({**decision, "part_files": [[] for _ in parts]}, "changed file coverage"),
            ({**decision, "parts": list(reversed(parts))}, "patch part 1"),
            ({**decision, "parts": [{**parts[0], "verdict": "reject"}, *parts[1:]]}, "approval evidence"),
            ({**decision, "parts": [{**parts[0], "reviewer": "unknown:reviewer:high"}, *parts[1:]]}, "configured"),
            ({**decision, "reviewer": "unknown:reviewer:high"}, "configured"),
            ({**decision, "receipt": parts[-1]["receipt"]}, "full-spec verdict"),
            ({**decision, "full_spec_verified": False}, "full-spec verification"),
            ({**decision, "verification_evidence": legacy["verification_evidence"]}, "final review notes"),
        ):
            with self.subTest(error=error), self.assertRaisesRegex(ValueError, error):
                submit(review)
            self.assertEqual(self.store.get_item(item), parent)
            self.assertIsNone(get_split(self.store, item)["completion_review_json"])

        self.store.set_item_hold_landing(item, True)
        with self.assertRaisesRegex(ValueError, "Parent hold"):
            submit(decision)
        self.store.set_item_hold_landing(item, False)
        self.assertEqual(submit(decision), 0)
        self.assertEqual(submit(decision), 0)
        self.assertEqual(json.loads(get_split(self.store, item)["completion_review_json"]), decision)
        self.assertEqual(self.eligible(), ["successor"])
        self.assertTrue(next(ev["resolved"] for ev in self.store.list_inbox_events() if ev["id"] == 588))

        # Resubmitting the already-stored historical approval must also fail validation.
        with self.store._conn:
            self.store._conn.execute("UPDATE retrospective_splits SET completion_review_json=? WHERE parent=?",
                                     (json.dumps(legacy), item))
        with self.assertRaisesRegex(ValueError, "gated base"):
            submit(legacy)

    def with_chair(self, reviewer, ruling=None):
        """Answer the Chair's adjudication of split findings. By default every finding is upheld verbatim."""
        self.chair_calls, self.call_log = [], []

        def route(**kwargs):
            prompt = kwargs["prompt_path"].read_text()
            self.call_log.append((kwargs["suffix"], prompt))
            if kwargs["review_stage"] != "review_chair":
                return reviewer(**kwargs)
            reports = re.findall(r"^\[F(\d+)\] \(requires=\w+\) (.*)$", prompt, re.MULTILINE)
            self.chair_calls.append({"suffix": kwargs["suffix"], "prompt": prompt, "reports": reports,
                                     "exclude_pools": kwargs["exclude_pools"]})
            reply = ruling(reports, len(self.chair_calls)) if ruling else {
                "upheld": [{"finding": f"[F{n}] {text}", "directive": text, "criterion": "Sealed parent Acceptance"}
                           for n, text in reports],
                "out_of_bounds": [], "escalate": None, "rejection_reason": "bug", "summary": "Upheld."}
            return kwargs["selected"][0], "chair", "high", json.dumps(reply)

        return route

    def run_split_review(self, dispatcher, head, reviewer, ruling=None, *, parent=PARENT):
        with _claim_path(dispatcher.store).open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertFalse(schedule_split_review(dispatcher, config_path=None))
            with patch("factory.split_review._invoke_one_cli_reviewer",
                       side_effect=self.with_chair(reviewer, ruling)):
                run_claimed_split_review(dispatcher, parent, head, os.dup(lock.fileno()))

    def cargo_receipt(self, job, head, fingerprint, args, *, checkout=None, incomplete=False, exit_code=0,
                      caller="caller"):
        path = self.cfg.cargo_offload_dir / "requests" / caller / job / "request.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({
            "phase": "terminal", "job": job, "head": head, "args": list(args), "result": exit_code,
            "fingerprint": fingerprint, "repo": str(checkout) if checkout is not None else None,
            "receipt": {
                "cleanup": "finished", "status_code": exit_code, "evidence": {"retained_at": time.time()},
                "result": {"code": exit_code, "outcome": "completed", "incomplete": incomplete},
                "submission": {"capture": job, "head": head, "args": list(args), "fingerprint": fingerprint},
            },
        }))
        return path

    def test_final_landing_and_restart_schedule_a_single_full_review(self):
        holds, last, head = self.landed_review_fixture()
        fingerprint = _capture_fingerprint(self.repo)
        args = ["test", "--locked", "-p", "compiler", "closure"]
        for job, revision, capture, incomplete in (
            ("matched", head, fingerprint, False),
            ("stale", self.master, fingerprint, False),
            ("dirty-capture", head, "0" * 64, False),
            ("interrupted", head, fingerprint, True),
        ):
            self.cargo_receipt(job, revision, capture, args, incomplete=incomplete)
        with patch("factory.split_review.launch_claimed_role", return_value=True) as launch:
            result = self.dispatcher.tick(
                quotas=self.quotas, merge_and_gate_fn=lambda rows: (0, head, [], 0, 0),
            )
            self.assertEqual(result.land_outcome.items, (last,))
            launch.assert_called_once()
            self.assertEqual(launch.call_args.args[-1], [
                "review-split", "--parent", PARENT, "--landed-sha", head, "--factory-revision", _factory_revision(),
            ])
        later = self.commit("unrelated.rs", "// after the reviewed landing\n")
        self.git("update-ref", "refs/remotes/origin/master", later)
        expected = subprocess.check_output(
            ["git", "-C", str(self.repo), "diff", "--binary", "--no-renames", self.master, head], text=True,
        )
        bodies = []

        def reviewer(**kwargs):
            self.assertEqual(kwargs["selected"][0], "agy")
            checkout = kwargs["worktree_path"]
            self.assertEqual(subprocess.check_output(["git", "-C", checkout, "rev-parse", "HEAD"], text=True).strip(),
                             head)
            self.assertFalse((checkout / "unrelated.rs").exists())
            prompt = kwargs["prompt_path"].read_text()
            self.assertIn("Completion hold inbox event: 588", prompt)
            self.assertIn(self.spec.raw_text, prompt)
            self.assertIn("Complete changed paths (51)", prompt)
            self.assertIn("Completed Cargo runner results matching landed revision and source bytes:", prompt)
            schema = json.loads(prompt.rsplit("Return JSON with this schema: ", 1)[1])
            if kwargs["suffix"] == "_full-spec":
                self.assertEqual("".join(bodies), expected)
                self.assertGreaterEqual(len(bodies), 3)
                self.assertIn("Verify every parent acceptance criterion", prompt)
                run_dir = kwargs["prompt_path"].parent
                base_checkout = run_dir / "base"
                self.assertIn(str(base_checkout), prompt)
                self.assertEqual((base_checkout / "compiler.rs").read_text(), "fn before() {}\n")
                self.assertFalse((base_checkout / "slice-0-00.rs").exists())
                self.assertIn(str(run_dir / "part-1.patch"), prompt)
                self.assertNotIn(str(run_dir / "part-1.md"), prompt)
                self.assertTrue((run_dir / "part-1.md").is_file())
                self.assertTrue((run_dir / "part-1.patch").is_file())
                cargo = next(line for line in prompt.splitlines() if line.startswith("Completed Cargo runner results"))
                self.assertEqual(json.loads(cargo.split(": ", 1)[1]), [
                    {"job": "matched", "head": head, "args": args, "exit_code": 0,
                     "source_fingerprint": fingerprint},
                ])
            else:
                bodies.append(prompt.split("final full-spec decision.\n\n", 1)[1].rsplit(
                    "\n\nReturn JSON with this schema: ", 1)[0])
            return "agy", "reviewer", "high", json.dumps({
                **schema, "verdict": "approve", "rejection_reason": "none",
                "notes": "Traced every extraction and its call sites at the pinned landing.",
            })

        with closing(FactoryStore(self.cfg.state_db_path)) as reopened:
            restarted = Dispatcher(self.cfg, reopened)
            with patch("factory.split_review.launch_claimed_role", return_value=True) as launch:
                self.assertTrue(schedule_split_review(restarted, config_path=None))
                launch.assert_called_once()
            self.run_split_review(restarted, head, reviewer)
        review = json.loads(get_split(self.store, PARENT)["completion_review_json"])
        self.assertEqual(review["landed_sha"], head)
        self.assertEqual(review["spec_sha256"], self.spec.spec_sha256)
        self.assertEqual(review["completion_event_id"], 588)
        self.assertEqual(len(review["parts"]), len(bodies))
        self.assertEqual(self.eligible(), ["successor"])
        self.assertEqual({item: self.store.get_item(item) for item in holds}, holds)
        self.assertFalse(schedule_split_review(self.dispatcher, config_path=None))
        self.assertTrue(next(ev["resolved"] for ev in self.store.list_inbox_events() if ev["id"] == 588))
        warning, = [ev for ev in self.store.list_inbox_events() if ev["summary"].startswith("Large review diff")]
        self.assertIn("51 files", warning["summary"])
        self.assertIn(f"stage={STAGE}", warning["detail"])
        self.assertIn("truncated=False", warning["detail"])

    def test_partial_part_read_without_spot_check_wording_cannot_complete_the_split_review(self):
        holds, last, head = self.landed_review_fixture()
        self.store.update_item_state(last, status="landed", head_sha=head)
        prompts = []

        def reviewer(**kwargs):
            prompt = kwargs["prompt_path"].read_text()
            prompts.append(prompt)
            schema = json.loads(prompt.rsplit("Return JSON with this schema: ", 1)[1])
            # Approves after reading only some of the part, and never says "spot-check".
            return "agy", "reviewer", "high", json.dumps({
                **schema, "verdict": "approve", "rejection_reason": "none",
                "notes": "Read the first half of this part.", "receipt": "",
            })

        self.run_split_review(self.dispatcher, head, reviewer)
        self.assertEqual(len(prompts), 1)
        self.assertIn("every added and deleted line of this part was returned to you", prompts[0])
        self.assertIsNone(get_split(self.store, PARENT)["completion_review_json"])
        self.assertEqual(self.store.get_item(PARENT).park_reason, COMPLETION_HOLD)
        unavailable, = [ev for ev in self.store.list_inbox_events()
                        if ev["summary"] == f"Split completion review unavailable at {head}"]
        self.assertIn("Missing bound review evidence for part-1", unavailable["detail"])
        self.assertEqual({item: self.store.get_item(item) for item in holds}, holds)

    def test_prose_prefixed_parts_retry_locally_then_use_an_eligible_fallback(self):
        _, last, head = self.landed_review_fixture()
        self.store.update_item_state(last, status="landed", head_sha=head)
        self.reject_for_execution(head, cases=("closure::accept",))
        self.cargo_receipt("closure", head, _capture_fingerprint(self.repo), ["test", "-p", "compiler", "--lib"])
        log = self.cfg.cargo_offload_dir / "jobs" / "caller" / "closure" / "evidence.log"
        log.parent.mkdir(parents=True)
        log.write_text("test closure::accept ... ok\n")
        routes = {}
        approve = self.completion_reviewer({})

        def reviewer(**kwargs):
            label = kwargs["suffix"]
            pool, model, _, effort, _ = kwargs["selected"]
            routes[label] = f"{pool}:{model}:{effort}"
            prompt = kwargs["prompt_path"].read_text()
            if "-json-" in label:
                self.assertIn("Return only one JSON object. Omit introductory prose", prompt)
            _, _, _, raw = approve(**kwargs)
            if label in ("_part-3", "_part-5", "_part-5-json-retry"):
                self.assertTrue(json.loads(raw)["reviewed_files"])
                raw = f"I reviewed the whole part. Here is my verdict.\n```json\n{raw}\n```"
            return pool, model, effort, raw

        with patch("factory.split_review.REVIEW_PART_CHARS", 20_000):
            self.run_split_review(self.dispatcher, head, reviewer)
        review = json.loads(get_split(self.store, PARENT)["completion_review_json"])
        labels = [label for label, _ in self.call_log]
        self.assertEqual(labels, [
            "_execution-evidence", "_part-1", "_part-2", "_part-3", "_part-3-json-retry", "_part-4", "_part-5",
            "_part-5-json-retry", "_part-5-json-fallback",
            *(f"_part-{n}" for n in range(6, len(review["parts"]) + 1)), "_full-spec",
        ])
        self.assertEqual(routes["_part-3"], routes["_part-3-json-retry"])
        self.assertEqual(routes["_part-5"], routes["_part-5-json-retry"])
        self.assertNotEqual(routes["_part-5"], routes["_part-5-json-fallback"])
        self.assertEqual(review["parts"][4]["reviewer"], routes["_part-5-json-fallback"])
        self.assertEqual([part["reviewed_files"] for part in review["parts"]], review["part_files"])
        self.assertIn("successor", self.eligible())

    def test_split_review_resume_requires_current_part_and_full_spec_evidence(self):
        _, last, head = self.landed_review_fixture()
        self.store.update_item_state(last, status="landed", head_sha=head)
        retry_flag = f"{STAGE}:{PARENT}:{self.spec.spec_sha256}:{head}"
        approve = self.completion_reviewer({})
        old_receipt = None

        def reviewer(**kwargs):
            nonlocal old_receipt
            label = kwargs["suffix"]
            pool, model, _, effort, _ = kwargs["selected"]
            _, _, _, raw = approve(**kwargs)
            reply = json.loads(raw)
            if label == "_part-3":
                old_receipt = reply["receipt"]
            if (attempt == 1 and label.startswith("_part-3")) or (attempt == 2 and label == "_part-5"):
                raw = f"Here is my review.\n```json\n{raw}\n```"
            elif attempt == 2 and label == "_part-5-json-retry":
                raw = json.dumps({**reply, "receipt": old_receipt})
            elif attempt == 3 and label == "_full-spec":
                raw = json.dumps({**reply, "full_spec_verified": False})
            return pool, model, effort, raw

        def pending():
            self.assertIsNone(get_split(self.store, PARENT)["completion_review_json"])
            self.assertEqual(self.store.get_item(PARENT).park_reason, COMPLETION_HOLD)
            self.assertNotIn("successor", self.eligible())
            self.store.set_flag(retry_flag, "0")
            return [label for label, _ in self.call_log]

        with patch("factory.split_review.REVIEW_PART_CHARS", 20_000):
            attempt = 1
            self.run_split_review(self.dispatcher, head, reviewer)
            self.assertEqual(pending(), ["_part-1", "_part-2", "_part-3", "_part-3-json-retry", "_part-3-json-fallback"])

            attempt = 2
            with closing(FactoryStore(self.cfg.state_db_path)) as reopened:
                self.run_split_review(Dispatcher(self.cfg, reopened), head, reviewer)
            self.assertEqual(pending(), ["_part-3", "_part-4", "_part-5", "_part-5-json-retry"])

            attempt = 3
            self.cargo_receipt("new-evidence", head, _capture_fingerprint(self.repo), ["check", "--workspace"])
            self.run_split_review(self.dispatcher, head, reviewer)
            labels = pending()
            self.assertEqual(labels, [*(f"_part-{n}" for n in range(1, len(labels))), "_full-spec"])
            self.assertGreater(len(labels), 5)

            # A saved reply with altered reviewer identity or notes must be reviewed again.
            run_name = f"split-review-{self.spec.spec_sha256}-{head}"
            for label, field, value in (("part-1", "reviewer", "agy:other:high"),
                                        ("part-2", "notes", "Different evidence for these changes.")):
                key = f"{STAGE}:part:{PARENT}:{run_name}:{label}"
                checksum, saved = json.loads(self.store.get_flag(key))
                self.store.set_flag(key, json.dumps([checksum, {**saved, field: value}]))

            attempt = 4
            self.run_split_review(self.dispatcher, head, reviewer)
        self.assertEqual([label for label, _ in self.call_log], ["_part-1", "_part-2", "_full-spec"])
        self.assertIn("successor", self.eligible())

    def test_split_review_timeouts_fail_over_and_resume_without_repeating_coverage(self):
        nested = self.proposed_slice("nested-review", 21, 60_000)
        nested["spec_text"] += "Run cargo check --workspace --tests.\n"
        outer_slices = [nested, self.proposed_slice("trailing", 1, 3000)]
        target, trailing = execute_split_item(
            self.store, PARENT, [dict(slice_spec, task_class="standard") for slice_spec in outer_slices],
            retro_id="outer",
        )
        _, last, head = self.landed_review_fixture(target, files_per_slice=(7, 7, 7))
        self.store.update_item_state(last, status="landed", head_sha=head)
        spec = self.store.get_item(target).spec_sha256
        self.cargo_receipt("workspace", head, _capture_fingerprint(self.repo), list(WORKSPACE_CHECK))
        cfg = replace(self.cfg,
                      arms=(ArmSpec("design_review", "carbon", "high", "agy", 3),
                            ArmSpec("design_review", "astra", "high", "codex", 3)),
                      reviewer_commands={pool: ("review-cli", pool, "{model}", "{prompt_path}",
                                                "{worktree}", "{result_path}") for pool in self.quotas})
        dispatcher = Dispatcher(cfg, self.store)
        real_run = subprocess.run
        attempts = []
        fallback_available = False

        def invoke(argv, **kwargs):
            if argv[0] != "review-cli":
                return real_run(argv, **kwargs)
            _, pool, model, prompt_path, checkout, result_path = argv
            stage = Path(prompt_path).stem
            prompt = Path(prompt_path).read_text()
            attempts.append((stage, pool, model, prompt, result_path))
            self.assertEqual(kwargs["timeout"], 900)
            self.assertEqual(self.git("-C", checkout, "rev-parse", "HEAD"), head)
            self.assertIn(self.store.get_item(target).spec_text, prompt)
            self.assertFalse(Path(result_path).exists())
            schema = json.loads(prompt.rsplit("Return JSON with this schema: ", 1)[1])
            reply = {**schema, "verdict": "approve", "rejection_reason": "none", "notes": "Verified the pinned patch."}
            output = json.dumps(reply).encode()
            if ((stage == "part-1" and pool == "agy")
                    or (stage == "full-spec" and (pool == "agy" or not fallback_available))):
                Path(result_path).write_bytes(output)
                raise subprocess.TimeoutExpired(argv, 900, output=output)
            return subprocess.CompletedProcess(argv, 0, output, b"")

        def review():
            with _claim_path(self.store).open("a") as lock:
                run_claimed_split_review(dispatcher, target, head, os.dup(lock.fileno()))

        with (patch("factory.reviewer.subprocess.run", side_effect=invoke),
              patch("factory.split_review.REVIEW_PART_CHARS", 16_000)):
            review()
            self.assertIsNone(get_split(self.store, target)["completion_review_json"])
            self.assertNotIn(trailing, self.eligible())
            self.assertEqual([(stage, pool) for stage, pool, *_ in attempts], [
                ("part-1", "agy"), ("part-1", "codex"), ("part-2", "agy"), ("part-3", "agy"),
                ("part-4", "agy"), ("full-spec", "agy"), ("full-spec", "codex"),
            ])
            for first, second in ((attempts[0], attempts[1]), (attempts[-2], attempts[-1])):
                self.assertEqual(first[3], second[3])
                self.assertNotEqual(first[2], second[2])
                self.assertNotEqual(first[4], second[4])
            final_prompt = attempts[-1][3]
            self.store.set_flag(f"{STAGE}:{target}:{spec}:{head}", "0")
            fallback_available = True
            attempts.clear()
            review()

        self.assertEqual([(stage, pool, prompt) for stage, pool, _, prompt, _ in attempts], [
            ("full-spec", "agy", final_prompt), ("full-spec", "codex", final_prompt),
        ])
        verdict = json.loads(get_split(self.store, target)["completion_review_json"])
        self.assertEqual((verdict["spec_sha256"], verdict["landed_sha"]), (spec, head))
        self.assertEqual(verdict["reviewer"], "codex:astra:high")
        self.assertEqual(verdict["parts"][0]["reviewer"], "codex:astra:high")
        self.assertEqual(len({path for files in verdict["part_files"] for path in files}), 21)
        self.assertEqual([result["job"] for result in verdict["cargo_results"]], ["workspace"])
        self.assertIn(trailing, self.eligible())

        final = self.commit("trailing.rs", "// Final outer slice\n")
        self.store.record_run_start(run_id=trailing, item=trailing, worktree_slug=trailing, round_number=1,
                                    arm_key="standard:terra:high:codex", pool="codex", pid=123, pgid=123)
        self.store.finish_run_record(trailing, status="succeeded", exit_code=0, head_sha=final)
        self.store.record_landing_receipt(candidate_sha=final, tree_sha=self.git("rev-parse", "HEAD^{tree}"),
                                          base_sha=head, items=[trailing])
        self.store.record_landing(candidate_sha=final, landed_sha=final, items=[trailing], gate_exit_code=0,
                                  duration_sec=1)
        self.store.update_item_state(trailing, status="landed", head_sha=final)
        self.git("update-ref", "refs/remotes/origin/master", final)
        with patch("factory.split_review.launch_claimed_role", return_value=True) as launch:
            self.assertTrue(schedule_split_review(dispatcher, config_path=None))
        self.assertEqual(launch.call_args.args[-1][:5], ["review-split", "--parent", PARENT, "--landed-sha", final])
        self.run_split_review(dispatcher, final, self.completion_reviewer({}))
        self.assertEqual(self.store.get_item(PARENT).status, "landed")
        outer = json.loads(get_split(self.store, PARENT)["completion_review_json"])
        self.assertEqual((outer["spec_sha256"], outer["landed_sha"]), (self.spec.spec_sha256, final))

    def test_late_part_timeout_with_execution_evidence_reuses_checkpoints_and_normalizes_notes(self):
        _, last, head = self.landed_review_fixture(files_per_slice=(7, 7, 7))
        self.store.update_item_state(last, status="landed", head_sha=head)
        self.reject_for_execution(head, cases=("closure::accept",))
        fingerprint = _capture_fingerprint(self.repo)
        self.cargo_receipt("closure", head, fingerprint, ["test", "-p", "compiler", "--lib"])
        log = self.cfg.cargo_offload_dir / "jobs" / "caller" / "closure" / "evidence.log"
        log.parent.mkdir(parents=True)
        log.write_text("test closure::accept ... ok\n")
        cfg = replace(
            self.cfg,
            arms=(ArmSpec("design_review", "carbon", "high", "agy", 3),
                  ArmSpec("design_review", "astra", "high", "codex", 3)),
            reviewer_commands={pool: ("review-cli", pool, "{model}", "{prompt_path}",
                                      "{worktree}", "{result_path}") for pool in self.quotas},
        )
        dispatcher = Dispatcher(cfg, self.store)
        real_run = subprocess.run
        attempts = []
        attempt = 1
        run_name = None

        def invoke(argv, **kwargs):
            nonlocal run_name
            if argv[0] != "review-cli":
                return real_run(argv, **kwargs)
            _, pool, _model, prompt_path, checkout, result_path = argv
            prompt_file = Path(prompt_path)
            run_name = prompt_file.parent.name
            stage = prompt_file.stem
            prompt = prompt_file.read_text()
            attempts.append((stage, pool))
            self.assertEqual(self.git("-C", checkout, "rev-parse", "HEAD"), head)
            self.assertFalse(Path(result_path).exists())
            schema = json.loads(prompt.rsplit("Return JSON with this schema: ", 1)[1])
            notes = (
                f"Verified execution evidence in attempt {attempt} via {pool}."
                if stage == "execution-evidence"
                else f"Verified {stage} against sealed criteria."
            )
            output = json.dumps({
                **schema, "verdict": "approve", "rejection_reason": "none", "notes": notes,
            }).encode()
            if (
                (attempt == 1 and ((stage == "execution-evidence" and pool == "agy") or stage == "part-3"))
                or (attempt == 2 and stage == "part-4")
            ):
                Path(result_path).write_bytes(output)
                raise subprocess.TimeoutExpired(argv, 900, output=output)
            return subprocess.CompletedProcess(argv, 0, output, b"")

        def review():
            with _claim_path(self.store).open("a") as lock:
                run_claimed_split_review(dispatcher, PARENT, head, os.dup(lock.fileno()))

        retry_flag = f"{STAGE}:{PARENT}:{self.spec.spec_sha256}:{head}"
        with (patch("factory.reviewer.subprocess.run", side_effect=invoke),
              patch("factory.split_review.REVIEW_PART_CHARS", 16_000)):
            # Attempt 1: execution-evidence fails over on timeout (agy -> codex) and checkpoints;
            # part-1..2 checkpoint; late part-3 times out on both pools.
            review()
            self.assertIsNone(get_split(self.store, PARENT)["completion_review_json"])
            self.assertEqual(attempts, [
                ("execution-evidence", "agy"), ("execution-evidence", "codex"),
                ("part-1", "agy"), ("part-2", "agy"),
                ("part-3", "agy"), ("part-3", "codex"),
            ])

            # Attempt 2: execution-evidence and part-1..2 checkpoints are reused without invalidation;
            # part-3 checkpoints and part-4 times out.
            attempt = 2
            attempts.clear()
            self.store.set_flag(retry_flag, "0")
            review()
            self.assertIsNone(get_split(self.store, PARENT)["completion_review_json"])
            self.assertEqual(attempts, [
                ("part-3", "agy"), ("part-4", "agy"), ("part-4", "codex"),
            ])

            # Attempt 3: even if execution-evidence re-runs and emits different free-form notes
            # (and reviewer pool), part-1..3 checkpoints remain valid because prompt hashing binds
            # only (verdict, receipt) on the Accepted execution evidence review line.
            attempt = 3
            attempts.clear()
            self.assertIsNotNone(run_name)
            self.store.set_flag(f"{STAGE}:part:{PARENT}:{run_name}:execution-evidence", "")
            self.store.set_flag(retry_flag, "0")
            review()
            verdict = json.loads(get_split(self.store, PARENT)["completion_review_json"])
            chain = landed_chain(self.store, self.repo, PARENT)
            validate_split_approval(self.store, cfg, PARENT, self.spec.spec_sha256, chain, verdict)

        self.assertEqual(attempts, [
            ("execution-evidence", "agy"), ("part-4", "agy"), ("full-spec", "agy"),
        ])
        self.assertEqual(verdict["verdict"], "approve")
        self.assertEqual(
            verdict["evidence_review"]["notes"],
            "Verified execution evidence in attempt 3 via agy.",
        )
        self.assertEqual(verdict["evidence_review"]["reviewer"], "agy:carbon:high")
        self.assertIn("successor", self.eligible())

    def test_large_cargo_results_compact_inline_prompt_while_preserving_receipt_verification(self):
        _, last, head = self.landed_review_fixture(files_per_slice=(1, 1, 1))
        self.store.update_item_state(last, status="landed", head_sha=head)
        big_names = [f"big_suite::module_verification_path::case_{i:03d}" for i in range(500)]
        small_names = [f"small_suite::case_{i:02d}" for i in range(20)]
        self.reject_for_execution(head, cases=(big_names[0], small_names[0]))
        fingerprint = _capture_fingerprint(self.repo)
        self.cargo_receipt("check-workspace", head, fingerprint, list(WORKSPACE_CHECK))
        for job, args, names in (
            ("big-harness", ["test", "-p", "compiler", "--lib"], big_names),
            ("small-harness", ["test", "-p", "compiler", "--test", "small"], small_names),
        ):
            self.cargo_receipt(job, head, fingerprint, args)
            log = self.cfg.cargo_offload_dir / "jobs" / "caller" / job / "evidence.log"
            log.parent.mkdir(parents=True)
            log.write_text("".join(f"test {name} ... ok\n" for name in names))

        disk_snapshots = []
        inline_snapshots = []
        approve = self.completion_reviewer({})

        def reviewer(**kwargs):
            prompt = kwargs["prompt_path"].read_text()
            run_dir = kwargs["prompt_path"].parent
            evidence_file = run_dir / "cargo-evidence.json"
            self.assertIn(f"Complete per-job test lists: {evidence_file}\n", prompt)
            cargo_line = next(
                line for line in prompt.splitlines()
                if line.startswith("Completed Cargo runner results matching landed revision and source bytes: ")
            )
            self.assertLess(len(cargo_line), 5_000)
            inline_results = json.loads(cargo_line.split(": ", 1)[1])
            by_job = {entry["job"]: entry for entry in inline_results}
            self.assertNotIn("tests", by_job["big-harness"])
            self.assertEqual(by_job["big-harness"]["tests_count"], 500)
            self.assertNotIn("tests_count", by_job["small-harness"])
            self.assertEqual(len(by_job["small-harness"]["tests"]), 20)
            self.assertNotIn("tests", by_job["check-workspace"])
            self.assertNotIn("tests_count", by_job["check-workspace"])
            disk_results = json.loads(evidence_file.read_text())
            self.assertGreater(len(json.dumps(disk_results)), 32_000)
            inline_snapshots.append(inline_results)
            disk_snapshots.append(disk_results)
            return approve(**kwargs)

        self.run_split_review(self.dispatcher, head, reviewer)
        self.assertGreaterEqual(len(disk_snapshots), 3)
        verdict = json.loads(get_split(self.store, PARENT)["completion_review_json"])
        self.assertEqual(verdict["verdict"], "approve")
        self.assertIn("successor", self.eligible())
        self.assertEqual(verdict["cargo_results"], disk_snapshots[0])
        self.assertGreater(len(json.dumps(verdict["cargo_results"])), 32_000)
        big_saved = next(entry for entry in verdict["cargo_results"] if entry["job"] == "big-harness")
        self.assertEqual(len(big_saved["tests"]), 500)

        chain = landed_chain(self.store, self.repo, PARENT)
        validate_split_approval(self.store, self.cfg, PARENT, self.spec.spec_sha256, chain, verdict)
        with self.assertRaisesRegex(ValueError, "Missing named test evidence"):
            validate_split_approval(
                self.store, self.cfg, PARENT, self.spec.spec_sha256, chain,
                {**verdict, "cargo_results": inline_snapshots[0]},
            )
        tampered = [
            {**entry, "tests": [*entry["tests"][:-1], {"name": "big_suite::tampered", "status": "ok"}]}
            if entry["job"] == "big-harness" else entry
            for entry in verdict["cargo_results"]
        ]
        with self.assertRaisesRegex(ValueError, "Missing bound approval receipt for execution evidence"):
            validate_split_approval(
                self.store, self.cfg, PARENT, self.spec.spec_sha256, chain,
                {**verdict, "cargo_results": tampered},
            )

    def test_partitioned_exact_cargo_jobs_tier2_compact_inline_line_under_32k_and_preserve_approval(self):
        from factory.split_review import _format_inline_cargo_results
        _, last, head = self.landed_review_fixture(files_per_slice=(1, 1, 1))
        self.store.update_item_state(last, status="landed", head_sha=head)
        fingerprint = _capture_fingerprint(self.repo)
        self.cargo_receipt("check-workspace", head, fingerprint, list(WORKSPACE_CHECK))

        # 135 partitioned Cargo jobs, each with <=20 tests (12 per job) and large '--exact' CLI args lists,
        # so Tier-1 (>20 tests) compacts 0 bytes and Tier-2 compaction + job truncation must engage.
        job_cases = {}
        for idx in range(135):
            job = f"partition-{idx:03d}"
            names = [
                f"canonical::nominal_equality::vocabulary_partition_{idx:03d}::"
                f"verifies_canonical_member_projection_witness_case_{case_idx:02d}"
                for case_idx in range(12)
            ]
            args = [
                "test", "--profile", "test-opt", "-p", "compiler", "--lib",
                "--no-fail-fast", "--", "--test-threads=3", "--exact", *names,
            ]
            self.cargo_receipt(job, head, fingerprint, args)
            log = self.cfg.cargo_offload_dir / "jobs" / "caller" / job / "evidence.log"
            log.parent.mkdir(parents=True)
            log.write_text("".join(f"test {name} ... ok\n" for name in names))
            job_cases[job] = names

        # Require one witness from the first job and one from the last (truncated-inline) job.
        self.reject_for_execution(head, cases=(job_cases["partition-000"][0], job_cases["partition-134"][-1]))

        # Also directly check Tier-2 without job truncation (e.g. 20 jobs + non-'--exact' >8 args) does not mutate input.
        medium_input = [
            {
                "job": f"med-{i:02d}",
                "head": head,
                "args": (
                    ["test", "-p", "compiler", "--lib", "--no-fail-fast", "--", *(f"filter_{k}_long_path" for k in range(12))]
                    if i == 0 else
                    ["test", "--profile", "test-opt", "-p", "compiler", "--lib", "--no-fail-fast", "--",
                     "--test-threads=3", "--exact", *(f"med_mod_{i:02d}::long_exact_test_case_{k:02d}" for k in range(15))]
                ),
                "exit_code": 0,
                "source_fingerprint": fingerprint,
                "tests": [{"name": f"med_mod_{i:02d}::long_exact_test_case_{k:02d}", "status": "ok"} for k in range(15)],
            }
            for i in range(20)
        ]
        medium_snapshot = json.loads(json.dumps(medium_input))
        medium_formatted = _format_inline_cargo_results(medium_input, Path("/tmp/cargo-evidence.json"))
        self.assertEqual(medium_input, medium_snapshot)
        medium_line = medium_formatted.splitlines()[0]
        self.assertLessEqual(len(medium_line), 32_000)
        medium_inline = json.loads(medium_line.split(": ", 1)[1])
        self.assertEqual(len(medium_inline), 20)
        self.assertEqual(len(medium_inline[0]["args"]), 8)
        self.assertEqual(medium_inline[0]["omitted_args_count"], 10)
        self.assertEqual(medium_inline[1]["args"][-1], "--exact")
        self.assertEqual(medium_inline[1]["omitted_args_count"], 15)
        self.assertEqual(medium_inline[1]["tests_count"], 15)
        self.assertNotIn("tests", medium_inline[1])

        disk_snapshots = []
        inline_snapshots = []
        approve = self.completion_reviewer({})

        def reviewer(**kwargs):
            prompt = kwargs["prompt_path"].read_text()
            run_dir = kwargs["prompt_path"].parent
            evidence_file = run_dir / "cargo-evidence.json"
            self.assertIn(f"Complete per-job test lists: {evidence_file}\n", prompt)
            cargo_line = next(
                line for line in prompt.splitlines()
                if line.startswith("Completed Cargo runner results matching landed revision and source bytes: ")
            )
            self.assertLessEqual(len(cargo_line), 32_000)
            inline_results = json.loads(cargo_line.split(": ", 1)[1])
            self.assertGreater(len(inline_results), 2)
            summary = inline_results[-1]
            self.assertEqual(summary["complete_evidence_path"], str(evidence_file))
            self.assertEqual(summary["omitted_jobs_count"], 136 - (len(inline_results) - 1))
            self.assertGreater(summary["omitted_jobs_count"], 0)
            partition_entries = [entry for entry in inline_results[:-1] if entry.get("job", "").startswith("partition-")]
            self.assertTrue(partition_entries)
            for entry in partition_entries:
                self.assertNotIn("tests", entry)
                self.assertEqual(entry["tests_count"], 12)
                self.assertEqual(entry["args"][-1], "--exact")
                self.assertEqual(entry["omitted_args_count"], 12)

            disk_results = json.loads(evidence_file.read_text())
            self.assertEqual(len(disk_results), 136)
            self.assertGreater(len(json.dumps(disk_results)), 300_000)
            inline_snapshots.append(inline_results)
            disk_snapshots.append(disk_results)
            return approve(**kwargs)

        self.run_split_review(self.dispatcher, head, reviewer)
        self.assertGreaterEqual(len(disk_snapshots), 3)
        verdict = json.loads(get_split(self.store, PARENT)["completion_review_json"])
        self.assertEqual(verdict["verdict"], "approve")
        self.assertEqual(verdict["cargo_results"], disk_snapshots[0])
        last_saved = next(entry for entry in verdict["cargo_results"] if entry["job"] == "partition-134")
        self.assertEqual(len(last_saved["tests"]), 12)
        self.assertEqual(len(last_saved["args"]), 22)

        chain = landed_chain(self.store, self.repo, PARENT)
        validate_split_approval(self.store, self.cfg, PARENT, self.spec.spec_sha256, chain, verdict)
        with self.assertRaisesRegex(ValueError, "Invalid Cargo evidence"):
            validate_split_approval(
                self.store, self.cfg, PARENT, self.spec.spec_sha256, chain,
                {**verdict, "cargo_results": inline_snapshots[0]},
            )

    def test_rejection_routes_precise_finding_and_keeps_parent_held(self):
        holds, last, head = self.landed_review_fixture()
        self.store.update_item_state(last, status="landed", head_sha=head)
        finding = "slice-2-00.rs::close still issues relation evidence from the draft. Move issuance to its owner."

        def reviewer(**kwargs):
            prompt = kwargs["prompt_path"].read_text()
            schema = json.loads(prompt.rsplit("Return JSON with this schema: ", 1)[1])
            self.assertNotEqual(kwargs["suffix"], "_full-spec")
            rejected = kwargs["suffix"] == "_part-2"
            reply = json.dumps({
                **schema, "verdict": "reject" if rejected else "approve",
                "rejection_reason": "bug" if rejected else "none",
                "notes": finding if rejected else "Reviewed all changes in this part.",
            })
            return "agy", "reviewer", "high", f"```json\n{reply}\n```"

        self.run_split_review(self.dispatcher, head, reviewer)
        event = next(ev for ev in self.store.list_inbox_events() if ev["summary"].startswith("Repair required by"))
        self.assertIn(finding, event["detail"])
        repair, = self.store._conn.execute("SELECT * FROM split_completion_repairs").fetchall()
        review, = self.store.list_reviews(item=PARENT)
        self.assertEqual((repair["review_id"], repair["event_id"], repair["rejected_head"]),
                         (review["id"], event["id"], head))
        self.assertIn(repair["item"], event["resolution"])
        self.assertTrue(str(self.store.get_item(repair["item"]).spec_approved_by or "").startswith("split-repair:"))
        self.assertFalse(next(ev["resolved"] for ev in self.store.list_inbox_events() if ev["id"] == 588))
        self.assertFalse(schedule_split_review(self.dispatcher, config_path=None))
        self.assertEqual(self.store.get_item(PARENT).park_reason, COMPLETION_HOLD)
        self.assertIsNone(get_split(self.store, PARENT)["completion_review_json"])
        self.assertNotIn("successor", self.eligible())
        self.assertEqual({item: self.store.get_item(item) for item in holds}, holds)

    def completion_reviewer(self, rejects):
        """Approve every call except those `rejects` queues by suffix; each queued entry is one rejection's findings."""
        def reviewer(**kwargs):
            prompt = kwargs["prompt_path"].read_text()
            schema = json.loads(prompt.rsplit("Return JSON with this schema: ", 1)[1])
            queue = rejects.get(kwargs["suffix"])
            findings = queue.pop(0) if queue else None
            reply = ({**schema, "verdict": "reject", "rejection_reason": "bug", "findings": findings,
                      "notes": findings[0]["finding"]} if findings else
                     {**schema, "verdict": "approve", "rejection_reason": "none",
                      "notes": "Verified every changed line against the sealed criteria."})
            return "codex", "reviewer", "high", json.dumps(reply)

        return reviewer

    def oob_ruling(self, reports, call):
        return {"upheld": [], "escalate": None, "rejection_reason": "none", "summary": "Not required by the spec.",
                "out_of_bounds": [{"topic": "relation-evidence-history", "why_out_of_bounds": "No sealed criterion.",
                                   "finding": " ".join(f"[F{n}]" for n, _ in reports)}]}

    def landed_review_with_part_rejection(self, rejects, ruling, *, quotas=None):
        _, last, head = self.landed_review_fixture()
        self.store.update_item_state(last, status="landed", head_sha=head)
        if quotas:
            self.store.set_flag("live_pool_quotas", json.dumps({"captured_at": time.time(), "pools": quotas}))
        self.run_split_review(self.dispatcher, head, self.completion_reviewer(rejects), ruling)
        return head, [suffix for suffix, _ in self.call_log], dict(self.call_log)

    def scope_events(self, head):
        return [ev for ev in self.store.list_inbox_events() if ev["summary"] == f"{COMPLETION_SCOPE_DECISION} {head}"]

    def test_chair_adjudicates_deduplicated_split_findings_and_repair_may_decompose(self):
        draft = "close() still issues relation evidence from the draft."
        pool = {"pool_id": "codex", "remaining_pct": 80.0, "reserve_pct": 1.0, "hours_until_reset": 5.0,
                "weekly_remaining_pct": 80.0}
        rejects = {
            "_part-1": [[{"requires": "tracked_change", "finding": draft}]],
            "_part-2": [[{"requires": "tracked_change", "finding": draft.upper()},
                         {"requires": "execution_evidence", "finding": "Run the closure checks.",
                          "cases": ["closure::accept"]}]],
            "_part-3": [[{"requires": "execution_evidence", "finding": "Run  the closure checks.",
                          "cases": ["closure::accept", "closure::refuse"]}]],
        }

        def ruling(reports, _call):
            return {"upheld": [{"finding": f"[F{n}] {text}", "directive": f"Directive for {text}",
                                "criterion": "Acceptance: verify failure owners",
                                "advice": "Prefer deleting the draft path."} for n, text in reports],
                    "out_of_bounds": [], "escalate": None, "rejection_reason": "bug", "summary": "Upheld."}

        with patch("factory.split_review.select_chair_reviewer", wraps=select_chair_reviewer) as chooser:
            head, suffixes, _ = self.landed_review_with_part_rejection(
                rejects, ruling, quotas={"codex": pool, "agy": {**pool, "pool_id": "agy", "cancelling": True}})
        self.assertEqual(suffixes[-1], "_chair-parts")
        call, = self.chair_calls
        self.assertEqual(len(call["reports"]), 2)
        self.assertIn("Cases: closure::accept, closure::refuse.", call["prompt"])
        self.assertEqual(call["exclude_pools"], {"agy"})
        self.assertEqual(chooser.call_args.kwargs["exclude_pools"], {"agy"})
        review, = self.store.list_reviews(item=PARENT)
        self.assertTrue(review["notes"].startswith("[Chair Upheld (2 in-bounds, 0 ruled out of bounds)]"))
        self.assertIn("[Criterion: Acceptance: verify failure owners] [Advice, non-binding: Prefer deleting",
                      review["notes"])
        findings = json.loads(self.store._conn.execute("SELECT findings_json FROM split_review_findings").fetchone()[0])
        self.assertEqual([(f["requires"], f.get("cases"), f["criterion"], f["advice"]) for f in findings], [
            ("tracked_change", None, "Acceptance: verify failure owners", "Prefer deleting the draft path."),
            ("execution_evidence", ["closure::accept", "closure::refuse"], "Acceptance: verify failure owners",
             "Prefer deleting the draft path."),
        ])
        ruled, = self.store.list_chair_rulings(item=PARENT)
        self.assertEqual((ruled["stage"], ruled["run_id"], ruled["final_verdict"]), (STAGE, review["run_id"], "reject"))
        self.assertEqual(ruled["upheld"][0]["criterion"], "Acceptance: verify failure owners")
        repair, = self.store._conn.execute("SELECT * FROM split_completion_repairs").fetchall()
        spec_text = self.store.get_item(repair["item"]).spec_text
        self.assertNotIn("single buildable patch", spec_text)
        self.assertIn("reviewed decomposition is allowed", spec_text)

    def test_chair_escalation_surfaces_one_scope_decision_until_the_split_completes(self):
        def escalate(reports, _call):
            return {"upheld": [], "out_of_bounds": [], "rejection_reason": "bug", "summary": "Needs the owner.",
                    "escalate": {"question_for_doug": "[F1] Must closure also own relation evidence?",
                                 "recommendation": "Keep it with the draft owner."}}

        finding = [{"requires": "tracked_change", "finding": "Closure must own relation evidence."}]
        head, suffixes, _ = self.landed_review_with_part_rejection({"_part-2": [finding]}, escalate)
        self.assertEqual(suffixes[-1], "_chair-parts")
        self.assertFalse(self.store._conn.execute("SELECT * FROM split_completion_repairs").fetchall())
        self.assertEqual(self.store.list_reviews(item=PARENT), [])
        event, = self.scope_events(head)
        self.assertEqual((event["category"], event["push_notify"], event["resolved"]), ("needs_you", 1, 0))
        self.assertIn("[Chair Escalation to Doug] [F1] Must closure also own relation evidence?", event["detail"])
        self.assertIn(event["id"], [ev["id"] for ev in self.store.list_open_needs_you(notify_only=True)])
        self.assertIn(event["id"], [ev["id"] for ev in self.store.list_open_needs_you()])
        self.assertEqual(self.store.list_chair_rulings(item=PARENT)[0]["escalate_question"],
                         "[F1] Must closure also own relation evidence?")
        with patch("factory.split_review.launch_claimed_role") as launch:
            self.assertFalse(schedule_split_review(self.dispatcher, config_path=None))
            launch.assert_not_called()
        self.assertEqual(self.store.get_item(PARENT).park_reason, COMPLETION_HOLD)

        decision = self.review_decision(self.dispatcher)
        self.assertEqual(complete_split(self.store, self.cfg, PARENT, decision), head)
        resolved, = self.scope_events(head)
        self.assertEqual((resolved["resolved"], resolved["resolution"]), (1, f"Verified at {head}"))
        self.assertEqual(self.store.list_open_needs_you(notify_only=True), [])

    def test_out_of_bounds_ruling_reasks_only_the_rejecting_part_and_approval_keeps_bound_receipts(self):
        finding = [{"requires": "tracked_change", "finding": "Closure must keep relation evidence history."}]
        head, suffixes, prompts = self.landed_review_with_part_rejection({"_part-2": [finding]}, self.oob_ruling)
        first_pass = suffixes[:suffixes.index("_chair-parts")]
        self.assertEqual(first_pass, [f"_part-{n}" for n in range(1, len(first_pass) + 1)])
        self.assertEqual(suffixes[len(first_pass):], ["_chair-parts", "_part-2", "_full-spec"])
        self.assertNotIn("Settled Out-of-Bounds Topics", prompts["_part-1"])
        for label in ("_part-2", "_full-spec"):
            self.assertIn("`relation-evidence-history`: No sealed criterion.", prompts[label])
        self.assertFalse(self.store._conn.execute("SELECT * FROM split_completion_repairs").fetchall())
        self.assertEqual(self.scope_events(head), [])
        review = json.loads(get_split(self.store, PARENT)["completion_review_json"])
        self.assertEqual([part["verdict"] for part in review["parts"]], ["approve"] * len(first_pass))
        ruled, = self.store.list_chair_rulings(item=PARENT)
        self.assertEqual((ruled["stage"], ruled["final_verdict"], ruled["upheld"]), (STAGE, "approve", []))
        self.assertEqual(self.store.settled_out_of_bounds_topics(PARENT, spec_sha256=self.spec.spec_sha256),
                         [{"topic": "relation-evidence-history", "why_out_of_bounds": "No sealed criterion."}])
        self.assertIn("successor", self.eligible())

    def test_out_of_bounds_full_spec_rejection_is_reasked_once_and_keeps_every_part_receipt(self):
        finding = [{"requires": "tracked_change", "finding": "Closure must keep relation evidence history."}]
        head, suffixes, _ = self.landed_review_with_part_rejection({"_full-spec": [finding]}, self.oob_ruling)
        self.assertEqual(suffixes[-3:], ["_full-spec", "_chair-full-spec", "_full-spec"])
        self.assertFalse(self.store._conn.execute("SELECT * FROM split_completion_repairs").fetchall())
        self.assertEqual(self.scope_events(head), [])
        review = json.loads(get_split(self.store, PARENT)["completion_review_json"])
        self.assertEqual(review["verdict"], "approve")
        self.assertTrue(all(part["verdict"] == "approve" for part in review["parts"]))

    def test_repeated_out_of_bounds_rejection_asks_the_owner_instead_of_minting_repair(self):
        finding = [{"requires": "tracked_change", "finding": "Closure must keep relation evidence history."}]
        head, suffixes, _ = self.landed_review_with_part_rejection({"_part-2": [finding, finding]}, self.oob_ruling)
        self.assertEqual([call["suffix"] for call in self.chair_calls], ["_chair-parts", "_chair-parts-reasked"])
        self.assertNotIn("_full-spec", suffixes)
        self.assertFalse(self.store._conn.execute("SELECT * FROM split_completion_repairs").fetchall())
        self.assertIsNone(get_split(self.store, PARENT)["completion_review_json"])
        event, = self.scope_events(head)
        self.assertEqual(event["push_notify"], 1)
        self.assertIn("ruled every finding out of bounds again", event["detail"])
        self.assertIn(event["id"], [ev["id"] for ev in self.store.list_open_needs_you(notify_only=True)])
        self.assertNotIn("successor", self.eligible())

    def test_unclassified_finding_never_reaches_repair_or_scope_decision(self):
        findings = [{"requires": "tracked_change", "finding": "First defect."},
                    {"requires": "tracked_change", "finding": "Second defect."}]

        def partial(reports, _call):
            return {"upheld": [{"finding": "[F1] First defect.", "directive": "Fix it."}], "out_of_bounds": [],
                    "escalate": None, "rejection_reason": "bug", "summary": "Partial."}

        head, _, _ = self.landed_review_with_part_rejection({"_part-2": [findings]}, partial)
        self.assertFalse(self.store._conn.execute("SELECT * FROM split_completion_repairs").fetchall())
        self.assertEqual(self.scope_events(head), [])
        self.assertEqual(self.store.list_chair_rulings(item=PARENT), [])
        unavailable, = [ev for ev in self.store.list_inbox_events()
                        if ev["summary"] == f"Split completion review unavailable at {head}"]
        self.assertIn("Chair must classify every split completion finding", unavailable["detail"])

    def test_both_stage_chairs_and_pre_screeners_require_a_governing_criterion(self):
        item = self.store.get_item(PARENT)
        for stage in ("design_review", "diff_review"):
            chair = build_chair_prompt(
                item=item, review_stage=stage, claude_md_text="", memory_index_text="", diff_stat="",
                worktree_path=None, settled_out_of_bounds=[], reviewer_rejections=[("agy", "m", "bug", "[R1] x")])
            for phrase in ("REQUIREMENT ADJUDICATION", "governing sealed criterion", "reviewer's proposed remedy",
                           "simpler explicit interpretation", "deleting the mechanism",
                           '"criterion": "...", "advice": "..."'):
                with self.subTest(stage=stage, phrase=phrase):
                    self.assertIn(phrase, chair)
            screen = build_cold_review_prompt(item=item, claude_md_text="", diff_stat="", unified_diff="",
                                              review_stage=stage)
            self.assertIn("governing sealed criterion", screen)
            self.assertIn("advice, not a requirement", screen)
        self.assertIn("criterion", (Path(__file__).parents[2] / "prompts" / "README.md").read_text())

    def test_chair_json_keeps_optional_criterion_and_advice_and_the_repair_brief_marks_advice_non_binding(self):
        raw = json.dumps({"upheld": [
            {"finding": "A", "directive": "Do A", "criterion": "Acceptance 1", "advice": "Try X"},
            {"finding": "B", "directive": "Do B"}, "C"], "out_of_bounds": [], "escalate": None})
        decision = parse_chair_json(raw, chair_pool="agy", chair_model="chair")
        self.assertEqual([u.to_dict() for u in decision.upheld], [
            {"finding": "A", "directive": "Do A", "criterion": "Acceptance 1", "advice": "Try X"},
            {"finding": "B", "directive": "Do B"}, {"finding": "C", "directive": "C"}])
        spec = self.spec.spec_sha256
        self.store.record_chair_ruling(
            run_id="r", item=PARENT, stage="diff_review", spec_sha256=spec, chair_pool="agy", chair_model="chair",
            final_verdict="reject", rejection_reason="bug", upheld=[u.to_dict() for u in decision.upheld],
            out_of_bounds=[], escalate_question=None, escalate_recommendation=None, chair_summary="s",
            duration_sec=1, now=1.0)
        self.store.record_review(
            run_id="r", item=PARENT, reviewer_pool="agy", reviewer_model="m", spec_sha256=spec, diff_sha256="d",
            verdict="reject", rejection_reason="bug", notes="n", duration_sec=1, stage="diff_review", now=2.0)
        item = replace(self.store.get_item(PARENT), pipeline_stage="build")
        brief = current_repair_directives(self.store, item)
        self.assertIn("criterion, finding and directive define the binding observable obligation", brief)
        self.assertIn("advice is non-binding implementation advice", brief)
        self.assertIn('"criterion": "Acceptance 1"', brief)

    def reject_for_execution(self, head, *, mixed=False, cases=("closure::accept", "closure::refuse"), parent=PARENT):
        findings = [{"requires": "execution_evidence", "finding": "Verify the requested cases",
                     "cases": list(cases)}]
        if mixed:
            findings.append({"requires": "tracked_change", "finding": "Repair the owner check"})

        def reviewer(**kwargs):
            schema = json.loads(kwargs["prompt_path"].read_text().rsplit("Return JSON with this schema: ", 1)[1])
            reject = kwargs["suffix"] == "_full-spec"
            return "agy", "reviewer", "high", json.dumps({
                **schema, "verdict": "reject" if reject else "approve",
                "rejection_reason": "bug" if reject else "none", "findings": findings,
                "notes": "Verify the closure findings." if reject else "Verified patch.",
            })

        self.run_split_review(self.dispatcher, head, reviewer, parent=parent)

    def resume_legacy_repair(self, head, *, mixed=False):
        decision = self.review_decision(self.dispatcher)
        notes = "Run closure::accept and closure::refuse and provide their passing results."
        if mixed:
            notes += " Also fix the owner check."
        rid = self.store.record_review(
            run_id="legacy", item=PARENT, stage=STAGE, reviewer_pool="agy", reviewer_model="reviewer",
            spec_sha256=self.spec.spec_sha256, diff_sha256=decision["diff_sha256"],
            review_base_sha=self.master, review_head_sha=head, verdict="reject", rejection_reason="bug",
            duration_sec=0, notes=notes, update_item_verdict=False,
        )
        event = self.store.add_inbox_event(category="needs_you", item=PARENT,
            summary=f"{COMPLETION_REPAIR} {head}", detail=f"Sealed spec {self.spec.spec_sha256}\n{notes}",
            push_notify=True)
        self.assertFalse(schedule_split_review(self.dispatcher, config_path=None))
        repair, = self.store._conn.execute("SELECT * FROM split_completion_repairs")
        item = repair["item"]
        self.cfg = replace(self.cfg, diagnosis_pause_failures=3)
        self.dispatcher = Dispatcher(self.cfg, self.store)
        first = self.rejected_run(item, head)
        payload = json.loads(self.split_response([]))
        payload.update(disposition="factory_or_harness_fix", pattern_key="evidence_only_repair_routed_to_diff_gate")
        first_payload = {**payload, "disposition": "item_fix"}
        run_retrospective_for_run(self.cfg, self.store, first,
            invoke=lambda *args, **kwargs: (json.dumps(first_payload), "codex", "reviewer"))
        self.store.record_run_start(run_id="round-2", item=item, worktree_slug=item, round_number=2,
                                    arm_key="standard:terra:high:codex", pid=123, pgid=123, base_sha=head)
        self.dispatcher.complete_run("round-2", exit_code=1, head_sha=head,
                                     failure_signature="review_reject:empty_patch")
        batch = dict(quotas=self.quotas, host_overloaded=False, explicit_base_sha=head,
                     cached_default_base=[], now=None)
        with (patch("factory.retrospective._default_invoke_facilitator",
                    return_value=(json.dumps(payload), "codex", "reviewer")),
              patch("factory.self_repair.execute_factory_self_repair", return_value={"status": "landed"}),
              patch.object(self.dispatcher, "dispatch_one") as rust):
            self.assertIn(item, self.eligible())
            with self.assertRaises(SystemExit) as stopped:
                self.dispatcher._dispatch_eligible_batch(**batch)
            self.assertEqual(stopped.exception.code, 0)
            rust.assert_not_called()
        recurrence, = self.store._conn.execute("SELECT recurrence_count FROM retrospectives WHERE run_id='round-2'")
        self.assertEqual(recurrence[0], 1)
        self.assertEqual(self.store.get_item(item).status, "paused_escalated")
        self.assertNotIn("successor", self.eligible())
        self.assertEqual((repair["review_id"], repair["event_id"]), (rid, event))
        self.assertTrue(next(e["resolved"] for e in self.store.list_inbox_events() if e["id"] == event))

        def classify(**kwargs):
            self.assertEqual(kwargs["suffix"], "_classify-findings")
            prompt = kwargs["prompt_path"].read_text()
            self.assertIn(notes, prompt)
            schema = json.loads(prompt.rsplit("Return JSON with this schema: ", 1)[1])
            findings = [{"requires": "execution_evidence", "finding": "Verify both named results",
                         "cases": ["closure::accept", "closure::refuse"]}]
            if mixed:
                findings.append({"requires": "tracked_change", "finding": "Fix the owner check"})
            return "agy", "reviewer", "high", json.dumps({
                **schema, "verdict": "reject", "rejection_reason": "bug", "notes": notes, "findings": findings,
            })
        # Reconstruct both legacy states: queued, or claimed before the old tick exited.
        with self.store._conn:
            self.store._conn.execute("DELETE FROM split_repair_diversions WHERE item=?", (item,))
            self.store._conn.execute(
                "INSERT INTO self_repairs(repair_id,retro_id,item,attempt,status,created_at) "
                "VALUES ('landed','retro-round-2',?,1,'landed',0)", (item,))
            self.store.update_item_state(item, status="queued")
        if not mixed:
            self.store.record_run_start(run_id="round-3", item=item, worktree_slug=item, round_number=3,
                arm_key="standard:terra:high:codex", pid=123, pgid=123, base_sha=head)
            self.store.update_item_state(item, status="running")
        self.dispatcher = Dispatcher(self.cfg, self.store)
        self.assertEqual(self.dispatcher._dispatch_eligible_batch(**batch), [])
        self.assertNotIn(item, self.eligible())
        if not mixed:
            from factory.worker import poll_and_advance_runs
            with patch("factory.worker._is_run_still_alive", return_value=False):
                poll_and_advance_runs(self.dispatcher, now=time.time())
            self.assertEqual(self.store.get_run("round-3")["status"], "stopped")
            def ambiguous(**kwargs):
                pool, model, effort, raw = classify(**kwargs)
                reply = json.loads(raw)
                del reply["findings"]
                return pool, model, effort, json.dumps(reply)
            self.run_split_review(self.dispatcher, head, ambiguous)
            self.assertNotIn(item, self.eligible())
            self.assertNotIn("successor", self.eligible())
            self.assertIsNone(self.store._conn.execute(
                "SELECT 1 FROM split_review_findings WHERE review_id=?", (rid,),
            ).fetchone())
            self.store.set_flag(f"{STAGE}:{PARENT}:{self.spec.spec_sha256}:{head}", "0")
        self.run_split_review(self.dispatcher, head, classify)
        self.assertEqual(self.store._conn.execute("SELECT count(*) FROM split_completion_repairs").fetchone()[0], 1)

    def test_tick_exits_before_worker_claim_after_factory_promotion(self):
        self.dispatcher = Dispatcher(replace(self.cfg, reviewer_commands={"agy": "review"}), self.store)
        self.store.update_item_state(PARENT, status="queued")
        promoted = {"disposition": "factory_or_harness_fix", "self_repair": {"status": "landed"}}
        with (patch.object(self.dispatcher, "select_dispatchable_items", return_value=[self.store.get_item(PARENT)]),
              patch("factory.retrospective.needs_retrospective", return_value={"run_id": "failed"}),
              patch("factory.retrospective.run_retrospective_for_run", return_value=promoted) as promote,
              patch.object(self.dispatcher, "dispatch_one") as launch,
              self.assertRaises(SystemExit) as stopped):
            self.dispatcher.tick(base_sha=self.master, quotas=self.quotas, host_overloaded=False)
        self.assertEqual(stopped.exception.code, 0)
        promote.assert_called_once()
        launch.assert_not_called()

    def test_legacy_execution_repair_resumes_at_independent_review(self):
        self.check_execution_receipts(legacy=True)

    def test_execution_only_receipts_precede_full_parent_review_at_rejected_sha(self):
        self.check_execution_receipts(legacy=False)

    def test_flat_execution_recovery_replays_review_1210_with_pinned_suites(self):
        children, base, _, *pins = self.prepare_flat_replacement()
        parent, successor = children[1:3]
        patches = [dict(self.proposed_slice(item, 2, 3000), findings=[i])
                   for i, item in enumerate(("first-checkpoint", "final-checkpoint"), 1)]
        patches[0]["spec_text"] += ("\nRun cargo test -p storage --test journal --no-fail-fast "
                                    "-- --exact b_restart\n")
        focused_rows = tuple(f"admitted::focused_{i}" for i in range(70))
        focused_units = tuple(f"tests::focused_{i}" for i in range(20))
        final_tests = [
            {"package": "melody-engine-drivers", "harness": harness, "name": name}
            for harness, names in (("lib", focused_units), ("checked_rows", focused_rows)) for name in names
        ]
        self.assertEqual(len(final_tests), 90)

        def plan(**kwargs):
            prompt = kwargs["prompt_path"].read_text()
            reply = ({"patches": patches, "final_tests": final_tests} if kwargs["suffix"] == "_draft" else
                     {"verdict": "approve", "notes": "Verified scoped checkpoints and focused tests.",
                      "receipt": re.search(r"exact receipt ([a-f0-9]{64})", prompt)[1]})
            return kwargs["selected"][0], "planner", "high", json.dumps(reply)

        with patch("factory.flat_split._invoke_one_cli_reviewer", side_effect=plan):
            first, final = route(self.dispatcher, parent, *pins, quotas=self.quotas)
        row = self.store.get_item(parent)
        self.assertNotIn("cargo test", row.spec_text)
        extra_paths = {f"slice_{index}.rs" for index in range(18)}
        for path in extra_paths:
            (self.repo / path).write_text("// Fixture for combined patch coverage\n" * 282)
        self.git("add", "--", *sorted(extra_paths))
        predecessor = self.commit("ids.rs", "pub struct Token(u32);\n")
        candidate = self.commit("facade.rs", "pub use crate::ids::Token;\n")
        capture = _capture_fingerprint(self.repo)
        self.git("commit", "--allow-empty", "-m", "Same tree with a different head")
        wrong_head = self.git("rev-parse", "HEAD")
        for item, start, end in ((first, base, predecessor), (final, predecessor, candidate)):
            self.store.record_run_start(run_id=item, item=item, worktree_slug=item, round_number=1,
                                        arm_key="standard:terra:high:codex", pool="codex", pid=123, pgid=123, base_sha=start)
            self.store.record_review(
                run_id=item, item=item, reviewer_pool="agy", reviewer_model="reviewer", verdict="approve",
                rejection_reason="none", notes="Verified the exact patch.", duration_sec=1,
                spec_sha256=self.store.get_item(item).spec_sha256, diff_sha256=review_diff_sha256(self.repo, start, end),
                review_base_sha=start, review_head_sha=end,
            )
            self.store.finish_run_record(item, status="succeeded", exit_code=0, head_sha=end)
        self.land(first, base, predecessor)
        self.git("checkout", "--detach", predecessor)
        advanced = self.commit("upstream.rs", "// Unrelated upstream changes\n")
        head = self.commit("facade.rs", "pub use crate::ids::Token;\n")
        self.land(final, advanced, head)
        landed_capture = _capture_fingerprint(self.repo)
        self.assertNotEqual(capture, landed_capture)

        def record(job, sha, fingerprint, args, output, **kwargs):
            self.cargo_receipt(job, sha, fingerprint, args, **kwargs)
            log = self.cfg.cargo_offload_dir / "jobs" / "caller" / job / "evidence.log"
            log.parent.mkdir(parents=True)
            log.write_bytes(output)

        def passing(names):
            return "".join(f"test {name} ... ok\n" for name in names).encode()

        required = completion_requirements(self.store, row)
        record("workspace", head, landed_capture, WORKSPACE_CHECK, b"")
        for n, args in enumerate(required[1:]):
            record(f"focused-{n}", head, landed_capture, args, passing(args[args.index("--exact") + 1:]))
        checked_rows = ("test", "-p", "melody-engine-drivers", "--test", "checked_rows")
        writes = ("test", "-p", "melody-engine-drivers", "--test", "writes")
        journal = ("test", "-p", "storage", "--test", "journal")
        unit = ("test", "-p", "melody-engine-drivers", "--lib")
        protocol = ("test", "-p", "protocol", "--lib")
        large = ("test", "-p", "large", "--lib")
        threads = ("--no-fail-fast", "--", "--test-threads=3")
        cases = ("admitted::round_trip", "b_restart", "nested::tests::empty", "tests::duplicate")
        dirty_capture = "1" * 64
        self.cargo_receipt("approved-siblings", candidate, dirty_capture, (*checked_rows, "--test", "writes", "--lib"))
        record("approved-protocol", candidate, dirty_capture, protocol, passing(cases))
        self.cargo_receipt("approved-large-module", candidate, dirty_capture, (*large, "codec::"))
        wrong_target = ("test", "-p", "alternate", "--test", "journal")
        record("wrong-head", wrong_head, capture, wrong_target, passing(cases))
        record("incomplete", candidate, capture, wrong_target, passing(cases), incomplete=True)
        record("stale-landed-capture", head, capture, journal, passing(cases[1:2]))
        listing_args = ("--no-fail-fast", "--", "--list")
        record("stale-listing", head, dirty_capture, (*writes, *listing_args), b"0 tests, 0 benchmarks\n")
        record("wrong-head-listing", wrong_head, landed_capture, (*writes, *listing_args), b"0 tests, 0 benchmarks\n")
        record("failed-melody-filter", head, landed_capture,
               ("test", "-p", "melody", "--lib", *threads, "admitted::"),
               b"test result: ok. 0 passed; 0 failed; 0 ignored; 0 measured; 1956 filtered out\n", exit_code=5)

        _record_rejection(self.store, self.repo, row, "historical-flat-review", head=head, base=base,
                          diff_sha=_patch_parts(self.repo, base, head)[0], result={
                              "reviewer": "agy:reviewer:high", "rejection_reason": "bug",
                              "notes": "Chair upheld missing execution receipts for the landed source.",
                              "findings": [{"requires": "execution_evidence", "cases": list(cases),
                                            "finding": "Verify the requested cases and their suites."}],
                          })
        self.assertIsNone(get_split(self.store, parent)["completion_review_json"])
        self.assertNotIn(successor, self.eligible())
        codec = tuple(f"codec::test_{i}" for i in range(7))
        inventories = {checked_rows: (*focused_rows, cases[0]), journal: cases[1:2], writes: ("writer::case",),
                       unit: (*focused_units, *cases[2:], *(f"nested::tests::other_{i}" for i in range(5))),
                       protocol: tuple(f"protocol::tests::case_{i}" for i in range(59)),
                       large: (*codec, *(f"unrelated::case_{i}" for i in range(658)))}
        requirements = [{"package": target[2], "harness": target[-1]} for target in (checked_rows, journal, writes)]
        requirements.extend({"package": target[2], "harness": "lib"} for target in (unit, protocol))
        requirements.append({"package": large[2], "harness": "lib", "module": "codec"})
        suites = {(*target, *threads): names for target, names in inventories.items() if target != large}
        suites[(*large, *threads, "codec::")] = codec
        listings = {(*target, *listing_args): names for target, names in inventories.items()}
        probes = [(*checked_rows, "--no-fail-fast", "--", "--exact", cases[0]),
                  (*journal, "--no-fail-fast", "--", "--exact", cases[1]),
                  (*unit, *threads, "--exact", *sorted(cases[2:]))]
        runner = self.repo.parent / "bounded-cargo"
        cfg = replace(self.cfg, cargo_runner=runner)
        dispatcher = Dispatcher(cfg, self.store)
        commands = []
        run = subprocess.run
        replay_case = (*unit, "--no-fail-fast", "--", "--exact", cases[-1])

        def submit(argv, **kwargs):
            if argv[0] != str(runner):
                return run(argv, **kwargs)
            args = tuple(argv[1:])
            commands.append(args)
            checkout = kwargs["cwd"]
            self.assertEqual(self.git("-C", str(checkout), "rev-parse", "HEAD"), head)
            self.assertEqual(_capture_fingerprint(checkout), landed_capture)
            if args in listings:
                names = listings[args]
                output = ("".join(f"{name}: test\n" for name in names) + f"{len(names)} tests, 0 benchmarks\n").encode()
            elif args in suites:
                names = suites[args]
                output = passing(names) + (f"test result: ok. {len(names)} passed; 0 failed; 0 ignored; "
                                           "0 measured; 0 filtered out\n").encode()
            elif args == probes[-1]:
                output = passing(cases[2:3]) + f"test {cases[-1]} ... ignored\n".encode()
            else:
                self.assertIn(args, (*probes, replay_case))
                output = passing(args[-1:])
            record(f"suite-{len(commands)}", head, landed_capture, args, output, checkout=checkout)
            kwargs["stdout"].write(output)
            return subprocess.CompletedProcess(argv, 0)

        approve = self.completion_reviewer({})
        stages = []

        def reviewer(**kwargs):
            self.assertNotIn(successor, self.eligible())
            stage = kwargs["suffix"]
            stages.append(stage)
            if stage == "_suite-selection":
                self.assertCountEqual(commands, listings)
                prompt = kwargs["prompt_path"].read_text()
                self.assertIn("Historical selector hints", prompt)
                self.assertNotIn("alternate", prompt)
                pool, model, effort, raw = approve(**kwargs)
                return pool, model, effort, json.dumps(dict(json.loads(raw), suite_requirements=requirements))
            self.assertCountEqual(commands, [*listings, *suites, *probes, replay_case])
            return approve(**kwargs)

        with patch("factory.split_review_cargo.subprocess.run", side_effect=submit):
            self.run_split_review(dispatcher, head, reviewer, parent=parent)
            self.assertEqual(stages, ["_suite-selection"])
            self.assertCountEqual(commands, [*listings, *suites, *probes])
            self.assertIsNone(get_split(self.store, parent)["completion_review_json"])
            self.assertNotIn(successor, self.eligible())
            self.store.set_flag(f"{STAGE}:{parent}:{row.spec_sha256}:{head}", "0")
            self.run_split_review(dispatcher, head, reviewer, parent=parent)
        self.assertCountEqual(commands, [*listings, *suites, *probes, replay_case])
        self.assertEqual(stages[1:], ["_execution-evidence", "_part-1", "_part-2", "_part-3", "_part-4", "_full-spec"])
        verdict = json.loads(get_split(self.store, parent)["completion_review_json"])
        self.assertEqual({(r["head"], r["source_fingerprint"]) for r in verdict["cargo_results"]},
                         {(head, landed_capture)})
        self.assertEqual(set(verdict["reviewed_files"]), {*extra_paths, "ids.rs", "upstream.rs", "facade.rs"})
        self.assertIn(successor, self.eligible())

    def build_and_land(self, item, path, prior):
        head = self.commit(path, f"// {item}\n")
        self.store.record_run_start(run_id=item, item=item, worktree_slug=item, round_number=1,
                                    arm_key="standard:terra:high:codex", pool="codex", pid=123, pgid=123,
                                    base_sha=prior)
        self.store.finish_run_record(item, status="succeeded", exit_code=0, head_sha=head)
        self.land(item, prior, head)
        return head

    def landed_flat_parent(self):
        """Land both patches of a flat plan, leaving only the parent completion review."""
        children, base, _, *pins = self.prepare_flat_replacement()
        parent = children[1]
        patches = [dict(self.proposed_slice(item, 2, 3000), findings=[i])
                   for i, item in enumerate(("first-checkpoint", "final-checkpoint"), 1)]
        tests = [{"package": "compiler", "harness": harness, "name": name}
                 for harness, name in (("lib", "unit::focused"), ("checks", "admitted::focused"))]

        def plan(**kwargs):
            prompt = kwargs["prompt_path"].read_text()
            reply = ({"patches": patches, "final_tests": tests} if kwargs["suffix"] == "_draft" else
                     {"verdict": "approve", "notes": "Verified scoped checkpoints.",
                      "receipt": re.search(r"exact receipt ([a-f0-9]{64})", prompt)[1]})
            return kwargs["selected"][0], "planner", "high", json.dumps(reply)

        with patch("factory.flat_split._invoke_one_cli_reviewer", side_effect=plan):
            first, final = route(self.dispatcher, parent, *pins, quotas=self.quotas)
        head = self.build_and_land(first, "ids.rs", base)
        head = self.build_and_land(final, "facade.rs", head)
        self.cfg = replace(self.cfg, cargo_runner=self.repo.parent / "bounded-cargo")
        self.dispatcher = Dispatcher(self.cfg, self.store)
        return parent, base, head

    def suite_runner(self, commands, outcomes, suites=SUITE_TESTS, ignored=()):
        """Stand in for the gate-owning runner. `outcomes` maps a suite to failing names or a broken run.

        A suite is keyed by its module filter or Cargo target, and an exact-name run by its first name.
        """
        run = subprocess.run
        self.gate_checks = 0

        def submit(argv, **kwargs):
            if argv[0] != str(self.cfg.cargo_runner):
                return run(argv, **kwargs)
            args = tuple(argv[1:])
            if args == ("--gate-check",):
                self.gate_checks += 1
                kwargs["stdout"].write(b"pc-cargo: FAILURE GATE CLOSED for review. A long run failed:\n")
                return subprocess.CompletedProcess(argv, 4)
            commands.append(args)
            checkout = kwargs["cwd"]
            code, receipt, incomplete, output = 0, True, False, ""
            if args != WORKSPACE_CHECK:
                target = next(target for target in suites if args[:len(target)] == target)
                names, outcome = suites[target], None
                if args[-1] == "--list":
                    output = "".join(f"{name}: test\n" for name in names) + f"{len(names)} tests, 0 benchmarks\n"
                elif "--exact" in args:
                    names = args[args.index("--exact") + 1:]
                    outcome = outcomes.get(names[0], ())
                else:
                    module = args[-1] if args[-1].endswith("::") else ""
                    names = tuple(name for name in names if name.startswith(module))
                    outcome = outcomes.get(module or target, ())
                skipped = tuple(name for name in names if name in ignored)
                if isinstance(outcome, tuple):
                    code, output = 101 if outcome else 0, libtest_report(names, outcome, skipped)
                elif outcome:
                    report = libtest_report(names, names[-1:])
                    code, output, receipt, incomplete = {
                        "build": (101, "error: could not compile `compiler` (lib test)\n", True, False),
                        "crash": (101, "test unit::other ... ok\nerror: test failed (signal: 6)\n", True, False),
                        "child": (101, libtest_report(names[:1], names[:1]), True, False),
                        "truncated": (101, report.rsplit("test result:", 1)[0], True, False),
                        "runner": (5, report, True, False),
                        "unreceipted": (101, report, False, False),
                        "incomplete": (101, report, True, True),
                        "timeout": (124, report, True, True),
                        "overtime": (124, f"test {names[0]} ... ok\n[pc-cargo] Test execution exceeded 900s "
                                     "post-compile cap (cancelled job slow)\n", True, True),
                        "no-receipt": (0, libtest_report(names), False, False),
                        "unfinished": (0, libtest_report(names), True, True),
                        "short": (0, libtest_report(names[:-1]), True, False),
                    }[outcome]
            if receipt:
                self.cargo_receipt(f"job-{self.submissions}", self.git("-C", str(checkout), "rev-parse", "HEAD"),
                                   _capture_fingerprint(checkout), args, checkout=checkout,
                                   incomplete=incomplete, exit_code=code)
            self.submissions += 1
            kwargs["stdout"].write(output.encode())
            return subprocess.CompletedProcess(argv, code)

        self.submissions = getattr(self, "submissions", 0)
        return submit

    def suite_reviewer(self, requirements=SUITE_REQUIREMENTS):
        approve = self.completion_reviewer({})

        def reviewer(**kwargs):
            pool, model, effort, raw = approve(**kwargs)
            reply = json.loads(raw)
            if kwargs["suffix"] == "_suite-selection":
                reply["suite_requirements"] = requirements
            elif kwargs["suffix"] == "_suite-failure":
                reply.update(verdict="reject", rejection_reason="bug", notes="The named witness no longer exists.")
            return pool, model, effort, json.dumps(reply)

        return reviewer

    def repair_rows(self):
        return self.store._conn.execute("SELECT * FROM split_completion_repairs").fetchall()

    def completion_reviews(self, parent):
        return [review for review in self.store.list_reviews(item=parent) if review["stage"] == STAGE]

    def assert_no_scheduled_review(self):
        with patch("factory.split_review.launch_claimed_role") as launch:
            self.assertFalse(schedule_split_review(self.dispatcher, config_path=None, now=time.time() + 86_400))
            launch.assert_not_called()

    def test_failed_flat_parent_suites_queue_one_repair_and_rerun_everything_at_its_head(self):
        parent, base, head = self.landed_flat_parent()
        spec = self.store.get_item(parent).spec_sha256
        self.store.record_chair_ruling(
            run_id="earlier", item=parent, stage=STAGE, spec_sha256=spec, chair_pool="codex", chair_model="sol",
            final_verdict="approve", rejection_reason="none", upheld=[], escalate_question=None,
            escalate_recommendation=None, chair_summary="Predates the patch.", duration_sec=1,
            out_of_bounds=[{"topic": "missing-witness", "finding": "Witness.", "why_out_of_bounds": "Predates."}],
        )
        plan_tables = ("flat_split_plans", "flat_split_patches")
        installed = [[tuple(row) for row in self.store._conn.execute(f"SELECT * FROM {table}")]
                     for table in plan_tables]
        commands = []
        failing = {LIB_SUITE: ("unit::witness",), CHECKS_SUITE: ("admitted::witness",)}
        with patch("factory.split_review_cargo.subprocess.run", side_effect=self.suite_runner(commands, failing)):
            self.run_split_review(self.dispatcher, head, self.suite_reviewer(), parent=parent)
        # Both required suites finish before the single diagnosis and ruling. No approval path runs.
        self.assertEqual([args for args in commands if args[-1] == "--test-threads=3"],
                         [(*LIB_SUITE, *SUITE_RUN), (*CHECKS_SUITE, *SUITE_RUN)])
        self.assertEqual([label for label, _ in self.call_log],
                         ["_suite-selection", "_suite-failure", "_chair-suite-failure"])
        for _, prompt in self.call_log:
            self.assertNotIn("Settled Out-of-Bounds Topics", prompt)

        repair, = self.repair_rows()
        item = repair["item"]
        pin = get_slice(self.store, item)
        self.assertEqual((repair["parent"], repair["rejected_head"], pin["parent"], pin["position"]),
                         (parent, head, parent, 2))
        self.assertEqual(dispatch_base(self.store, self.repo, pin), head)
        self.assertEqual(self.eligible(), [item])
        self.assertTrue(seals_current(self.store, parent))
        self.assertEqual(installed, [[tuple(row) for row in self.store._conn.execute(f"SELECT * FROM {table}")]
                                     for table in plan_tables])
        review, = self.completion_reviews(parent)
        self.assertEqual((review["id"], review["verdict"], review["review_base_sha"], review["review_head_sha"]),
                         (repair["review_id"], "reject", base, head))
        brief = slice_scope_context(self.store, item)
        for text in ("unit::witness", "admitted::witness", "unit::witness witness must execute",
                     "admitted::witness witness must execute", "panicked at src/witness.rs:7:5", head):
            self.assertIn(text, brief)
        self.assert_no_scheduled_review()
        self.assertIsNone(get_split(self.store, parent)["completion_review_json"])

        repaired = self.build_and_land(item, "witness.rs", head)
        self.assertEqual(landed_chain(self.store, self.repo, parent)[-1], (item, repaired))
        commands.clear()
        with patch("factory.split_review_cargo.subprocess.run", side_effect=self.suite_runner(commands, {})):
            # A narrower selection at the new head cannot drop a suite that rejected the old one.
            self.run_split_review(self.dispatcher, repaired, self.suite_reviewer(SUITE_REQUIREMENTS[:1]),
                                  parent=parent)
        self.assertCountEqual(commands, [
            WORKSPACE_CHECK,
            *((*suite, "--no-fail-fast", "--", "--list") for suite in SUITE_TESTS),
            *((*suite, "--no-fail-fast", "--", "--exact", names[0]) for suite, names in SUITE_TESTS.items()),
            *((*suite, *SUITE_RUN) for suite in SUITE_TESTS),
        ])
        labels = [label for label, _ in self.call_log]
        self.assertEqual((labels[:2], labels[-1]), (["_suite-selection", "_execution-evidence"], "_full-spec"))
        self.assertIn("_part-1", labels)
        verdict = json.loads(get_split(self.store, parent)["completion_review_json"])
        self.assertEqual({result["head"] for result in verdict["cargo_results"]}, {repaired})
        self.assertEqual(self.store.get_item(parent).status, "landed")

    def check_suite_repair_needs_owner(self, ruling):
        parent, _, head = self.landed_flat_parent()
        failing = {LIB_SUITE: ("unit::witness",), CHECKS_SUITE: ("admitted::witness",)}
        with patch("factory.split_review_cargo.subprocess.run", side_effect=self.suite_runner([], failing)):
            self.run_split_review(self.dispatcher, head, self.suite_reviewer(), ruling, parent=parent)
        self.assertEqual([call["suffix"] for call in self.chair_calls], ["_chair-suite-failure"])
        self.assertEqual(self.repair_rows(), [])
        self.assertIsNone(get_split(self.store, parent)["completion_review_json"])
        event, = self.scope_events(head)
        self.assertEqual((event["category"], event["push_notify"], event["resolved"]), ("needs_you", 1, 0))
        self.assertIn("admitted::witness", event["detail"])
        self.assert_no_scheduled_review()

    def test_out_of_scope_suite_repair_asks_the_owner_instead_of_waiving_the_suite(self):
        self.check_suite_repair_needs_owner(self.oob_ruling)

    def test_partly_out_of_scope_suite_repair_asks_the_owner(self):
        def partial(reports, _call):
            (first, text), (second, _) = reports
            return {"upheld": [{"finding": f"[F{first}] {text}", "directive": "Restore it."}], "escalate": None,
                    "out_of_bounds": [{"topic": "witness", "finding": f"[F{second}]", "why_out_of_bounds": "Old."}],
                    "rejection_reason": "bug", "summary": "Only one is in scope."}

        self.check_suite_repair_needs_owner(partial)

    def test_runner_build_and_timeout_failures_never_queue_a_suite_repair(self):
        parent, _, head = self.landed_flat_parent()
        spec = self.store.get_item(parent).spec_sha256
        commands, outcomes, labels = [], {}, []
        with patch("factory.split_review_cargo.subprocess.run", side_effect=self.suite_runner(commands, outcomes)):
            # A named failure does not excuse a later broken suite. The overtime case closes the gate, so it is last.
            for lib, checks in (("build", ()), ("crash", ()), ("child", ()), ("truncated", ()), ("runner", ()),
                                ("unreceipted", ()), ("incomplete", ()), (("unit::witness",), "build"),
                                ("timeout", ())):
                with self.subTest(lib=lib, checks=checks):
                    outcomes.update({LIB_SUITE: lib, CHECKS_SUITE: checks})
                    commands.clear()
                    self.store.set_flag(f"{STAGE}:{parent}:{spec}:{head}", "0")
                    self.run_split_review(self.dispatcher, head, self.suite_reviewer(), parent=parent)
                    labels += [label for label, _ in self.call_log]
                    self.assertIn((*(CHECKS_SUITE if checks else LIB_SUITE), *SUITE_RUN), commands)
                    self.assertEqual(self.repair_rows(), [])
                    self.assertEqual(self.completion_reviews(parent), [])
                    self.assertGreater(float(self.store.get_flag(f"{STAGE}:{parent}:{spec}:{head}")), time.time())
        self.assertEqual(labels, ["_suite-selection"])
        self.assertIn(f"Split review Cargo runner requires recovery at {head}",
                      [event["summary"] for event in self.store.list_inbox_events(unresolved_only=True)])

    def review_slow_suite(self, parent, head, outcomes, reviewer=None):
        """Run one claimed review of the library with a slow module, returning its Cargo submissions."""
        commands = []
        runner = self.suite_runner(commands, outcomes, SPLIT_TESTS, ignored=WALK_TESTS[-1:])
        self.store.set_flag(f"{STAGE}:{parent}:{self.store.get_item(parent).spec_sha256}:{head}", "0")
        with patch("factory.split_review_cargo.subprocess.run", side_effect=runner):
            self.run_split_review(self.dispatcher, head, reviewer or self.suite_reviewer(SPLIT_REQUIREMENTS),
                                  parent=parent)
        return commands

    def slow_suites(self, parent):
        spec = self.store.get_item(parent).spec_sha256
        return json.loads(self.store.get_flag(f"{STAGE}:slow-suites:{parent}:{spec}", "[]"))

    def recovery_notices(self):
        return [event for event in self.store.list_inbox_events(unresolved_only=True)
                if event["summary"].startswith("Split review Cargo runner requires recovery")]

    def check_recorded_failure_repair(self, parent, head):
        """One repair carries the named failure, its excerpt and the suites that never finished."""
        repair, = self.repair_rows()
        self.assertEqual((repair["parent"], repair["rejected_head"]), (parent, head))
        self.assertEqual(self.eligible(), [repair["item"]])
        self.assertEqual(len(self.completion_reviews(parent)), 1)
        brief = slice_scope_context(self.store, repair["item"])
        for text in ("unit::witness", "unit::witness witness must execute", "panicked at src/witness.rs:7:5",
                     "did not finish", shlex.join(("cargo", *WALK_RUN)), shlex.join(("cargo", *CHECKS_RUN))):
            self.assertIn(text, brief)
        self.assertEqual(self.slow_suites(parent), [{"args": list(WALK_RUN), "head": head}])
        self.assertIsNone(get_split(self.store, parent)["completion_review_json"])
        self.assert_no_scheduled_review()
        return repair["item"]

    def test_named_failure_before_a_timeout_queues_one_repair_and_splits_the_slow_suite_at_its_head(self):
        parent, _, head = self.landed_flat_parent()
        commands = self.review_slow_suite(parent, head, NAMED_THEN_OVERTIME)
        self.assertEqual([args for args in commands if args in (UNIT_RUN, WALK_RUN, CHECKS_RUN)], [UNIT_RUN, WALK_RUN])
        self.assertEqual((commands[-1], self.gate_checks), (WALK_RUN, 0))
        self.assertEqual([label for label, _ in self.call_log],
                         ["_suite-selection", "_suite-failure", "_chair-suite-failure"])
        item = self.check_recorded_failure_repair(parent, head)

        repaired = self.build_and_land(item, "witness.rs", head)
        commands = self.review_slow_suite(parent, repaired, {})
        jobs = [args for args in commands if "--exact" in args and args[-1].startswith("walk::")]
        names = [args[args.index("--exact") + 1:] for args in jobs]
        self.assertEqual([len(batch) for batch in names], [4, 4, 1])
        self.assertEqual([name for batch in names for name in batch], list(WALK_TESTS))
        self.assertEqual({args[:args.index("--exact")] for args in jobs}, {(*LIB_SUITE, *SUITE_RUN)})
        self.assertNotIn(WALK_RUN, commands)
        for args in (WORKSPACE_CHECK, UNIT_RUN, CHECKS_RUN,
                     *((*suite, "--no-fail-fast", "--", "--exact", tests[0]) for suite, tests in SUITE_TESTS.items())):
            self.assertIn(args, commands)
        labels = [label for label, _ in self.call_log]
        self.assertEqual((labels[:2], labels[-1]), (["_suite-selection", "_execution-evidence"], "_full-spec"))
        self.assertIn("every job has its own complete passing receipt", self.call_log[1][1])
        self.assertEqual(self.store.get_item(parent).status, "landed")

        verdict = json.loads(get_split(self.store, parent)["completion_review_json"])
        spec = self.store.get_item(parent).spec_sha256
        chain = landed_chain(self.store, self.repo, parent)

        def validate(results):
            validate_split_approval(self.store, self.cfg, parent, spec, chain, {**verdict, "cargo_results": results},
                                    already_recorded=True)

        validate(verdict["cargo_results"])
        job, = (result for result in verdict["cargo_results"] if tuple(result["args"]) == jobs[1])
        others = [result for result in verdict["cargo_results"] if result is not job]
        for reason, results in (("missing", others), ("failed", [*others, {**job, "exit_code": 101}]),
                                ("incomplete", [*others, {**job, "suite_counts": [3, 0]}])):
            with self.subTest(reason=reason), self.assertRaisesRegex(ValueError, "every nonempty Cargo suite"):
                validate(results)

    def check_restart_behind_closed_gate(self, *, claimed):
        parent, _, head = self.landed_flat_parent()
        spec = self.store.get_item(parent).spec_sha256
        answer = self.suite_reviewer(SPLIT_REQUIREMENTS)

        def lost(**kwargs):
            if kwargs["suffix"] == "_suite-failure":
                raise ValueError("The reviewer was interrupted")
            return answer(**kwargs)

        self.review_slow_suite(parent, head, NAMED_THEN_OVERTIME, lost)
        self.assertEqual(self.repair_rows(), [])
        # A review that stopped before slow suites were recorded has only its gate transcript.
        self.store.set_flag(f"{STAGE}:slow-suites:{parent}:{spec}", "[]")
        claim = self.cfg.effective_runs_dir / f"split-review-{spec}-{head}" / "cargo-logs" / "overtime-recovery.claim"
        if claimed:
            claim.write_text("spent\n")
        self.store.close()
        self.store = FactoryStore(self.cfg.state_db_path)
        self.addCleanup(self.store.close)
        self.dispatcher = Dispatcher(self.cfg, self.store)

        self.assertEqual(self.review_slow_suite(parent, head, {}), [])
        self.assertEqual(self.gate_checks, 1)
        self.assertEqual([label for label, _ in self.call_log], ["_suite-failure", "_chair-suite-failure"])
        self.assertEqual(claim.read_text() if claim.exists() else None, "spent\n" if claimed else None)
        self.assertEqual(list(self.cfg.cargo_runner.parent.glob("why-missed-*")), [])
        self.check_recorded_failure_repair(parent, head)
        self.assertEqual(self.recovery_notices(), [])

    def test_restart_with_a_spent_recovery_claim_queues_the_recorded_failure_without_cargo(self):
        self.check_restart_behind_closed_gate(claimed=True)

    def test_restart_with_an_unused_recovery_claim_leaves_the_gate_and_note_alone(self):
        self.check_restart_behind_closed_gate(claimed=False)

    def test_a_timeout_alone_queues_no_repair(self):
        parent, _, head = self.landed_flat_parent()
        for attempt in range(2):
            with self.subTest(attempt=attempt):
                commands = self.review_slow_suite(parent, head, {"walk::": "overtime"})
                self.assertEqual(commands[-1:], [] if attempt else [WALK_RUN])
                self.assertEqual(self.gate_checks, 1)
                self.assertEqual((self.repair_rows(), self.completion_reviews(parent)), ([], []))
                self.assertEqual(len(self.recovery_notices()), 1)
        self.assertEqual(self.slow_suites(parent), [{"args": list(WALK_RUN), "head": head}])

    def test_authorized_same_head_timeout_recovery_covers_the_complete_suite(self):
        parent, _, head = self.landed_flat_parent()
        self.review_slow_suite(parent, head, {"walk::": "overtime"})
        self.assertEqual(self.completion_reviews(parent), [])
        commands = []
        submit = self.suite_runner(commands, {}, SPLIT_TESTS, ignored=WALK_TESTS[-1:])

        def authorized(argv, **kwargs):
            if tuple(argv) == (str(self.cfg.cargo_runner), "--gate-check"):
                return subprocess.CompletedProcess(argv, 0)
            return submit(argv, **kwargs)

        spec = self.store.get_item(parent).spec_sha256
        self.store.set_flag(f"{STAGE}:{parent}:{spec}:{head}", "0")
        with patch("factory.split_review_cargo.subprocess.run", side_effect=authorized):
            self.run_split_review(self.dispatcher, head, self.suite_reviewer(SPLIT_REQUIREMENTS), parent=parent)
        jobs = [args for args in commands if "--exact" in args and args[-1].startswith("walk::")]
        names = [name for args in jobs for name in args[args.index("--exact") + 1:]]
        self.assertEqual(names, list(WALK_TESTS))
        self.assertNotIn(WALK_RUN, commands)
        self.assertEqual(self.store.get_item(parent).status, "landed")
        self.assertEqual(self.recovery_notices(), [])

    def test_a_named_failure_before_a_build_failure_still_queues_no_repair(self):
        parent, _, head = self.landed_flat_parent()
        for attempt in range(2):
            with self.subTest(attempt=attempt):
                commands = self.review_slow_suite(parent, head, {"unit::": ("unit::witness",), "walk::": "build"})
                self.assertEqual(commands[-1], WALK_RUN)
                self.assertEqual((self.repair_rows(), self.completion_reviews(parent)), ([], []))
        self.assertEqual(self.slow_suites(parent), [])

    def land_slow_suite_repair(self):
        parent, _, head = self.landed_flat_parent()
        self.review_slow_suite(parent, head, NAMED_THEN_OVERTIME)
        repair, = self.repair_rows()
        return parent, self.build_and_land(repair["item"], "witness.rs", head)

    def assert_not_approved(self, parent):
        self.assertIsNone(get_split(self.store, parent)["completion_review_json"])
        self.assertNotEqual(self.store.get_item(parent).status, "landed")

    def test_a_missing_incomplete_or_failed_job_blocks_approval(self):
        parent, repaired = self.land_slow_suite_repair()
        second_job = "walk::case_4"
        for outcome in ("no-receipt", "unfinished", "short", (second_job,)):
            with self.subTest(outcome=outcome):
                commands = self.review_slow_suite(parent, repaired, {second_job: outcome})
                self.assertIn(second_job, [name for args in commands for name in args])
                self.assert_not_approved(parent)
        # Only the job that named a failing test is a source defect.
        self.assertEqual([row["rejected_head"] for row in self.repair_rows()][1:], [repaired])

    def test_a_job_that_times_out_keeps_the_gate_and_operator_path(self):
        parent, repaired = self.land_slow_suite_repair()
        recorded = self.slow_suites(parent)
        self.review_slow_suite(parent, repaired, {"walk::case_4": "overtime"})
        self.assertEqual(self.gate_checks, 1)
        self.assert_not_approved(parent)
        self.assertEqual(len(self.repair_rows()), 1)
        self.assertEqual(len(self.recovery_notices()), 1)
        self.assertEqual(self.slow_suites(parent), recorded)

    def test_execution_only_review_seeds_exact_batch_from_sealed_spec(self):
        self.spec = validate_acceptance_spec(
            self.spec.raw_text + "Run cargo test -p melody-score-package --lib --no-fail-fast -- r510258_\n",
            approved_by="Doug",
        )
        self.store.attach_spec(self.spec)
        _, last, head = self.landed_review_fixture(files_per_slice=(22, 22, 22))
        self.store.update_item_state(last, status="landed", head_sha=head)
        module = "portable_compile::canonical_reader_build::correlation::emission::product::workflow_restricted_membership_tests"
        cases = tuple(f"{module}::{name}" for name in (
            "r510258_direct_start_run_survives_revocation_of_later_ticket",
            "r510258_parent_revocation_cancels_child_ticket_run",
            "r510258_ticket_revocation_cancels_only_dependent_run",
        ))
        self.reject_for_execution(head, cases=cases)
        prior, = self.store.list_reviews(item=PARENT)
        fingerprint = _capture_fingerprint(self.repo)
        prefix = ("test", "-p", "melody-score-package", "--lib", "--no-fail-fast", "--", "--exact")
        runner = self.repo.parent / "cargo-client"
        dispatcher = Dispatcher(replace(self.cfg, cargo_runner=runner), self.store)
        commands = []
        run = subprocess.run

        def submit(argv, **kwargs):
            if argv[0] != str(runner):
                return run(argv, **kwargs)
            args = tuple(argv[1:])
            commands.append(args)
            checkout = kwargs["cwd"]
            self.assertEqual(self.git("-C", str(checkout), "rev-parse", "HEAD"), head)
            self.assertEqual(self.git("-C", str(checkout), "status", "--porcelain"), "")
            self.assertEqual(_capture_fingerprint(checkout), fingerprint)
            self.cargo_receipt(f"batch-{len(commands)}", head, fingerprint, args, checkout=checkout)
            for case in args[args.index("--exact") + 1:]:
                status = "ignored" if len(commands) == 1 and case == cases[-1] else "ok"
                kwargs["stdout"].write(f"test {case} ... {status}\n".encode())
            return subprocess.CompletedProcess(argv, 0)

        approve = self.completion_reviewer({})

        def review_evidence(**kwargs):
            self.assertNotIn("successor", self.eligible())
            prompt = kwargs["prompt_path"].read_text()
            self.assertIn(f"Prior rejected review #{prior['id']}", prompt)
            self.assertIn(f"Landed SHA: {head}", prompt)
            self.assertIn(f"Sealed spec SHA-256: {self.spec.spec_sha256}", prompt)
            return approve(**kwargs)

        with patch("factory.split_review_cargo.subprocess.run", side_effect=submit):
            self.assertEqual(list(self.cfg.cargo_offload_dir.glob("requests/*/*/request.json")), [])
            self.run_split_review(dispatcher, head, lambda **kw: self.fail("Ignored case reached review"))
            bounded = (*prefix[:-1], "--test-threads=3", "--exact", *cases)
            self.assertEqual(commands, [bounded])
            self.assertIsNone(get_split(self.store, PARENT)["completion_review_json"])
            self.assertNotIn("successor", self.eligible())

            self.git("commit", "--allow-empty", "-m", "Same tree, other revision")
            for job, revision, capture in (
                ("stale-head", self.git("rev-parse", "HEAD"), fingerprint),
                ("stale-source", head, "0" * 64),
            ):
                self.cargo_receipt(job, revision, capture, (*prefix, cases[-1]))
                log = self.cfg.cargo_offload_dir / "jobs" / "caller" / job / "evidence.log"
                log.parent.mkdir(parents=True)
                log.write_text(f"test {cases[-1]} ... ok\n")

            self.store.set_flag(f"{STAGE}:{PARENT}:{self.spec.spec_sha256}:{head}", "0")
            self.run_split_review(dispatcher, head, review_evidence)

        self.assertEqual(commands, [bounded, (*prefix, cases[-1])])
        stages = [label for label, _ in self.call_log]
        self.assertEqual(stages, ["_execution-evidence", "_part-1", "_part-2", "_part-3", "_part-4", "_full-spec"])
        review = json.loads(get_split(self.store, PARENT)["completion_review_json"])
        self.assertEqual(review["landed_sha"], head)
        self.assertEqual({result["job"] for result in review["cargo_results"]}, {"batch-1", "batch-2"})
        self.assertEqual(set(review["reviewed_files"]), set(self.git("diff", "--name-only", self.master, head).splitlines()))
        self.assertIn("successor", self.eligible())

    def test_prose_only_split_lists_its_harness_and_shows_the_gate_records_to_the_full_spec_reviewer(self):
        self.master = self.commit("Cargo.toml", '[package]\nname = "compiler"\n[lib]\npath = "compiler.rs"\n')
        self.git("update-ref", "refs/remotes/origin/master", self.master)
        self.spec = validate_acceptance_spec(
            self.spec.raw_text + "Focused validation in compiler (closure --profile test-opt) and check-code-quality.py pass.\n",
            approved_by="Doug",
        )
        self.store.attach_spec(self.spec)
        _, last, head = self.landed_review_fixture()
        self.store.update_item_state(last, status="landed", head_sha=head)
        with self.store._conn:
            self.store._conn.execute("UPDATE landings SET step_timings_json=? WHERE landed_sha=?",
                                     (json.dumps({"code-quality": 12.5}), head))
        cases = ("closure::accept", "closure::refuse")
        self.reject_for_execution(head, cases=cases)
        fingerprint = _capture_fingerprint(self.repo)
        runner = self.repo.parent / "cargo-client"
        dispatcher = Dispatcher(replace(self.cfg, cargo_runner=runner), self.store)
        target = ("test", "--profile", "test-opt", "-p", "compiler", "--lib", "--no-fail-fast", "--")
        commands, run = [], subprocess.run

        def submit(argv, **kwargs):
            if argv[0] != str(runner):
                return run(argv, **kwargs)
            commands.append(tuple(argv[1:]))
            self.cargo_receipt(f"job-{len(commands)}", head, fingerprint, argv[1:], checkout=kwargs["cwd"])
            lines = ([f"{case}: test" for case in cases] + ["", "2 tests, 0 benchmarks"] if argv[-1] == "--list"
                     else [f"test {case} ... ok" for case in cases])
            kwargs["stdout"].write(("\n".join(lines) + "\n").encode())
            return subprocess.CompletedProcess(argv, 0)

        with patch("factory.split_review_cargo.subprocess.run", side_effect=submit):
            self.run_split_review(dispatcher, head, self.completion_reviewer({}))
        self.assertEqual(commands, [(*target, "--list"), (*target, "--test-threads=3", "--exact", *cases)])

        prompts = dict(self.call_log)
        self.assertIn("Tests listed per harness: " + json.dumps({"--profile test-opt -p compiler --lib": 2}),
                      prompts["_execution-evidence"])
        gates = json.loads(re.search(r"they name no tests:\n(.*)\n", prompts["_full-spec"])[1])
        chain = landed_chain(self.store, self.repo, PARENT)
        self.assertEqual([(gate["item"], gate["candidate_sha"], gate["gate_exit_code"]) for gate in gates],
                         [(item, sha, 0) for item, sha in chain])
        self.assertEqual([gate["base_sha"] for gate in gates], [self.master, *(sha for _, sha in chain[:-1])])
        self.assertEqual([gate["check-code-quality.py"] for gate in gates],
                         ["not recorded: this record does not show that the check ran"] * 2 + ["ran for 12.5s in this gate"])
        self.assertIn("do not claim that it passed", prompts["_full-spec"])

        review = json.loads(get_split(self.store, PARENT)["completion_review_json"])
        self.assertEqual([result["job"] for result in review["cargo_results"]], ["job-2"])
        default = [{**result, "args": [arg for arg in result["args"] if arg not in ("--profile", "test-opt")]}
                   for result in review["cargo_results"]]
        with self.assertRaisesRegex(ValueError, "Missing named test evidence"):
            validate_split_approval(self.store, self.cfg, PARENT, self.spec.spec_sha256, chain,
                                    {**review, "cargo_results": default})

    def test_overtime_recovery_resumes_review_1201_with_fresh_passing_probes(self):
        self.check_overtime_recovery("success")

    def test_malformed_overtime_diagnosis_notifies_once_across_restarts(self):
        self.check_overtime_recovery("malformed")

    def test_incomplete_overtime_diagnosis_keeps_gate_closed(self):
        self.check_overtime_recovery("incomplete")

    def test_repeat_overtime_cannot_reopen_automatically_across_restarts(self):
        self.check_overtime_recovery("repeat")

    def test_diagnosis_cannot_override_the_runners_refusal(self):
        self.check_overtime_recovery("runner-refuses")

    def test_overtime_diagnosis_preserves_existing_note(self):
        self.check_overtime_recovery("existing-note")

    def test_recovery_without_all_three_passes_cannot_reach_approval(self):
        self.check_overtime_recovery("missing-probe")

    def check_overtime_recovery(self, outcome):
        self.spec = validate_acceptance_spec(
            self.spec.raw_text + "Run cargo test -p melody-score-package --lib --no-fail-fast -- r510258_\n",
            approved_by="Doug",
        )
        self.store.attach_spec(self.spec)
        _, last, head = self.landed_review_fixture()
        self.store.update_item_state(last, status="landed", head_sha=head)
        module = "portable_compile::canonical_reader_build::correlation::emission::product::workflow_restricted_membership_tests"
        cases = tuple(f"{module}::{name}" for name in (
            "r510258_direct_start_run_survives_revocation_of_later_ticket",
            "r510258_parent_revocation_cancels_child_ticket_run",
            "r510258_ticket_revocation_cancels_only_dependent_run",
        ))
        with self.store._conn:
            self.store._conn.execute("INSERT INTO sqlite_sequence(name, seq) VALUES ('reviews', 1200)")
        self.reject_for_execution(head, cases=cases)
        prior, = self.store.list_reviews(item=PARENT)
        self.assertEqual(prior["id"], 1201)
        spec = self.spec.spec_sha256
        slug = f"split-review-{spec}-{head}-after-1201"
        logs = self.cfg.runs_dir / slug / "cargo-logs"
        log_failure = logs / "step-1.log"
        fingerprint = _capture_fingerprint(self.repo)
        runner = self.repo.parent / "pc-cargo.sh"
        launcher = runner.with_name("astra-design.sh")
        runner.touch()
        launcher.touch(mode=0o700)
        note = runner.with_name(f"why-missed-{slug}.md")
        gate = runner.with_name(f"{slug}.failed")
        cfg = replace(self.cfg, cargo_runner=runner)
        dispatcher = Dispatcher(cfg, self.store)
        batch = ("test", "-p", "melody-score-package", "--lib", "--no-fail-fast", "--", "--test-threads=3", "--exact", *cases)
        headings = ("Why the passing tests missed it", "Same cause elsewhere", "Class fix",
                    "Fast test at the failing entry point", "All remaining failures on the test path",
                    "Why the test is slow and how to make it fast")
        gate_check = ("--gate-check",)
        calls, diagnoses = [], []
        summary = f"Split review Cargo runner requires recovery at {head}"
        old_event = self.store.add_inbox_event(category="factory_plumbing", item=PARENT, summary=summary,
                                               detail="Legacy recovery event.")
        endpoint = "https://example.test/recovery-push"
        self.store.upsert_push_subscription(endpoint=endpoint, p256dh="test", auth="test", max_subscriptions=1)
        real_run = subprocess.run

        def close_gate(job):
            gate.write_text(f"  kind: overtime\n  job: {job}\n")

        def gate_message():
            return (f"pc-cargo: FAILURE GATE CLOSED for {slug}. A long run failed:\n{gate.read_text()}"
                    f"Stop. Do not rerun or patch the next symptom. Write {note} (newer than the failure) with:\n"
                    + "".join(f"  ## {heading}\n" for heading in headings)
                    + f"  ## Independent review: cite {runner.parent}/result-<name>.md from astra-design.sh, "
                    "finished after the failure\n")

        def submit(argv, **kwargs):
            if argv[0] == str(launcher):
                _, name = argv
                diagnoses.append(name)
                task = runner.with_name(f"task-{name}.md").read_text()
                for binding in (head, spec, "#1201", "no blanket test execution deadline", "read-only", "--test-threads=3", *cases):
                    self.assertIn(binding, task)
                failure = logs / "step-1-gate.log" if outcome == "repeat" else log_failure
                self.assertIn(f"Failed execution transcript: {failure}\n", task)
                self.assertIn("c6f9f70e", failure.read_text())
                self.assertIn(f"Runner refusal: {logs / 'gate-refusal.log'}\n", task)
                self.assertTrue(gate.exists())
                sections = {heading: f"Diagnosis for {heading}" for heading in headings}
                if outcome == "incomplete":
                    sections.pop(headings[-1])
                reply = json.dumps({"retry_at_pinned_head": True, "sections": sections})
                result = runner.with_name(f"result-{name}.md")
                result.write_text("Unstructured preamble\n" + reply if outcome == "malformed"
                                  else f"```json\n{reply}\n```\n")
                runner.with_name(f"log-{name}.txt").write_text("exit=0\n")
                return subprocess.CompletedProcess(argv, 0)
            if argv[0] != str(runner):
                return real_run(argv, **kwargs)
            args = tuple(argv[1:])
            calls.append(args)
            checkout = kwargs["cwd"]
            self.assertEqual(self.git("-C", str(checkout), "rev-parse", "HEAD"), head)
            self.assertEqual(_capture_fingerprint(checkout), fingerprint)
            stream = kwargs["stdout"]
            if args == gate_check:
                if gate.exists() and note.is_file() and note.stat().st_mtime_ns > gate.stat().st_mtime_ns:
                    result = runner.with_name(f"result-{diagnoses[0]}.md")
                    self.assertGreater(result.stat().st_mtime_ns, gate.stat().st_mtime_ns)
                    text = note.read_text()
                    self.assertIn(f"## Independent review\n\n{result}\n", text)
                    for heading in headings:
                        self.assertIn(f"## {heading}\n\nDiagnosis for {heading}", text)
                    if outcome != "runner-refuses":
                        gate.unlink()
                if gate.exists():
                    stream.write(gate_message().encode())
                    return subprocess.CompletedProcess(argv, 4)
                return subprocess.CompletedProcess(argv, 0)
            self.assertEqual(args, batch)
            self.assertFalse(gate.exists(), "Cargo submission preceded runner authorization")
            if outcome == "repeat":
                job = "c6f9f70e" if calls == [batch] else "repeat-overtime"
                close_gate(job)
                self.cargo_receipt(job, head, fingerprint, args, checkout=checkout, incomplete=True, exit_code=124)
                stream.write(f"test {cases[0]} ... ok\n[pc-cargo] Test execution exceeded 900s post-compile cap "
                             f"(cancelled job {job})\n".encode())
                return subprocess.CompletedProcess(argv, 124)
            self.assertTrue(note.is_file())
            stack = ("--config", 'env.RUST_MIN_STACK.value="16777216"')
            self.cargo_receipt("recovered", head, fingerprint, ("test", *stack, *args[1:]), checkout=checkout)
            for case in cases[:-1] if outcome == "missing-probe" else cases:
                stream.write(f"test {case} ... ok\n".encode())
            return subprocess.CompletedProcess(argv, 0)

        if outcome != "repeat":
            now = time.time()
            logs.mkdir(parents=True)
            log_failure.write_text("[pc-cargo] Test execution exceeded 900s post-compile cap (cancelled job c6f9f70e)\n")
            os.utime(log_failure, (now - 30, now - 30))
            if outcome == "existing-note":
                note.write_text("Existing operator note\n")
                os.utime(note, (now - 40, now - 40))
            close_gate("c6f9f70e")
            legacy_refusal = logs / "step-11.log"
            legacy_refusal.write_text(gate_message())
            os.utime(legacy_refusal, (now - 10, now - 10))
            self.git("commit", "--allow-empty", "-m", "Same tree, other revision")
            for job, revision, retained_at in (
                ("pass-before-refusal", head, now - 20),
                ("other-head", self.git("rev-parse", "HEAD"), now),
            ):
                receipt_path = self.cargo_receipt(job, revision, fingerprint, batch)
                receipt = json.loads(receipt_path.read_text())
                receipt["receipt"]["evidence"]["retained_at"] = retained_at
                receipt_path.write_text(json.dumps(receipt))
                log = self.cfg.cargo_offload_dir / "jobs" / "caller" / job / "evidence.log"
                log.parent.mkdir(parents=True)
                log.write_text("".join(f"test {case} ... ok\n" for case in cases))

        def independent_approval(**kwargs):
            self.assertEqual(outcome, "success", "Unsuccessful Cargo recovery reached independent approval")
            self.assertFalse(gate.exists())
            self.assertNotIn("successor", self.eligible())
            self.assertEqual(kwargs["selected"][0], "agy")
            _, model, effort, raw = self.completion_reviewer({})(**kwargs)
            return "agy", model, effort, raw

        with patch("factory.split_review_cargo.subprocess.run", side_effect=submit):
            self.run_split_review(dispatcher, head, independent_approval)
            if outcome == "success":
                self.assertEqual(calls, [gate_check, gate_check, batch])
                self.assertEqual(self.call_log[0][0], "_execution-evidence")
                self.assertEqual(self.call_log[-1][0], "_full-spec")
                review = json.loads(get_split(self.store, PARENT)["completion_review_json"])
                self.assertEqual(review["landed_sha"], head)
                self.assertTrue(review["full_spec_verified"])
                self.assertTrue(review["reviewer"].startswith("agy:"))
                receipt, = review["cargo_results"]
                self.assertEqual(receipt["job"], "recovered")
                self.assertEqual({test["name"] for test in receipt["tests"] if test["status"] == "ok"}, set(cases))
                self.assertIn("successor", self.eligible())
                self.assertEqual(self.store.list_pending_decision_pushes(endpoint), [])
            else:
                expected = {
                    "malformed": "Malformed independent diagnosis JSON",
                    "incomplete": "omitted a required runner section",
                    "repeat": "overtime during",
                    "runner-refuses": "gate check refused recovery",
                    "existing-note": "Existing note preserved",
                    "missing-probe": "did not produce passing results",
                }[outcome]
                notice, = self.store.list_pending_decision_pushes(endpoint)
                self.assertNotEqual(notice["id"], old_event)
                self.assertEqual((notice["summary"], notice["push_notify"]), (summary, 1))
                for binding in ("independent, read-only", "why-missed-", "current runner policy", head, "#1201"):
                    self.assertIn(binding, notice["detail"])
                self.assertIn(expected, notice["detail"])
                prior_note = note.read_text() if note.exists() else None
                if outcome == "repeat":
                    self.assertEqual(calls, [batch, gate_check, gate_check, batch])
                    self.assertIn("repeat-overtime", (logs / "step-2-gate.log").read_text())
                if outcome == "existing-note":
                    self.assertEqual(prior_note, "Existing operator note\n")
                if outcome in ("malformed", "incomplete"):
                    self.assertIsNone(prior_note)
                    self.assertEqual(calls, [gate_check])
                if outcome != "missing-probe":
                    # A new store at the same pin may check the gate. The pinned claim prevents relaunch.
                    with closing(FactoryStore(cfg.state_db_path)) as restarted:
                        restarted.set_flag(f"{STAGE}:{PARENT}:{spec}:{head}", "0")
                        before = list(calls)
                        self.run_split_review(Dispatcher(cfg, restarted), head, independent_approval)
                        self.assertEqual(calls, [*before, gate_check])
                        self.assertEqual(restarted.list_pending_decision_pushes(endpoint), [notice])
                    self.assertEqual(note.read_text() if note.exists() else None, prior_note)
                self.assertIsNone(get_split(self.store, PARENT)["completion_review_json"])
                self.assertNotIn("successor", self.eligible())

        self.assertEqual(len(diagnoses), 1)
        self.assertTrue((logs / "overtime-recovery.claim").is_file())
        self.assertNotIn(old_event, {ev["id"] for ev in self.store.list_inbox_events(unresolved_only=True)})

    def test_factory_promotion_between_submissions_resumes_pinned_review_with_missing_tests(self):
        _, last, head = self.landed_review_fixture(files_per_slice=(9, 9, 10))
        self.store.update_item_state(last, status="landed", head_sha=head)
        cases = ("closure::accept", "closure::refuse", "closure::reject", "ir::accept", "ir::refuse")
        self.reject_for_execution(head, cases=cases)
        prior, = self.store.list_reviews(item=PARENT)
        spec = self.spec.spec_sha256
        run_dir = self.cfg.runs_dir / f"split-review-{spec}-{head}-after-{prior['id']}"
        logs = run_dir / "cargo-logs"
        logs.mkdir(parents=True)
        (logs / "step-80.log").write_text("original detached review log\n")
        factory_checkout = self.repo.parent / "factory-checkout"
        self.git("worktree", "add", "--detach", str(factory_checkout), self.master)
        runner = self.repo.parent / "cargo-client"
        cfg = replace(self.cfg, cargo_runner=runner)
        fingerprint = _capture_fingerprint(self.repo)
        closure = ("test", "-p", "compiler", "--lib")
        legacy = ("test", "ir::accept", "--no-fail-fast", "--", "--exact")
        for job, args, case, capture in (
            ("seed-closure", (*closure, "closure::accept"), "closure::accept", fingerprint),
            ("seed-ir", legacy, "ir::accept", fingerprint),
            ("wrong-source", (*closure, "closure::reject"), "closure::reject", "0" * 64),
        ):
            self.cargo_receipt(job, head, capture, args)
            (logs / f"{job}.log").write_text(f"test {case} ... ok\n")

        run = subprocess.run
        commands = []
        stages = []
        before_promotion = ("test", "--no-fail-fast", "--", "--exact", "ir::refuse")
        after_promotion = (*closure, "--no-fail-fast", "--", "--test-threads=3", "--exact",
                           "closure::refuse", "closure::reject")

        def simulate(argv, **kwargs):
            if argv[0] != str(runner):
                return run(argv, **kwargs)
            args = tuple(argv[1:])
            commands.append(args)
            self.assertTrue(split_review_in_flight(self.store))
            checkout = kwargs["cwd"]
            self.assertEqual(self.git("-C", str(checkout), "rev-parse", "HEAD"), head)
            job = "before-promotion" if args == before_promotion else "after-promotion"
            self.cargo_receipt(job, head, fingerprint, args, checkout=checkout)
            for case in args[args.index("--exact") + 1:]:
                kwargs["stdout"].write(f"test {case} ... ok\n".encode())
            if args == before_promotion:
                self.git("-C", str(factory_checkout), "commit", "--allow-empty", "-m", "Promote Factory")
            return subprocess.CompletedProcess(argv, 0)

        def approve(**kwargs):
            stages.append(kwargs["suffix"])
            prompt = kwargs["prompt_path"].read_text()
            self.assertIn(f"Sealed spec SHA-256: {spec}", prompt)
            self.assertIn(f"Landed SHA: {head}", prompt)
            self.assertIn("Complete changed paths (28)", prompt)
            schema = json.loads(prompt.rsplit("Return JSON with this schema: ", 1)[1])
            return "agy", "reviewer", "high", json.dumps({
                **schema, "verdict": "approve", "rejection_reason": "none", "notes": "Verified the pinned change.",
            })

        with (patch("factory.split_review._FACTORY_ROOT", factory_checkout),
              patch("factory.split_review_cargo.subprocess.run", side_effect=simulate),
              patch("factory.cli.load_config", return_value=cfg),
              patch("factory.split_review._invoke_one_cli_reviewer", side_effect=approve),
              patch("factory.split_review.launch_claimed_role", return_value=True) as launch):
            dispatcher = Dispatcher(cfg, self.store)

            def run_scheduled():
                self.assertTrue(schedule_split_review(dispatcher, config_path=None))
                launch.assert_called_once()
                args = launch.call_args.args[-1]
                self.assertEqual(args, [
                    "review-split", "--parent", PARENT, "--landed-sha", head, "--factory-revision",
                    self.git("-C", str(factory_checkout), "rev-parse", "HEAD"),
                ])
                launch.reset_mock()
                fd = os.open(_claim_path(self.store), os.O_WRONLY | os.O_CREAT, 0o600)
                self.assertEqual(main([*args, "--claim-fd", str(fd)]), 0)
                self.assertFalse(split_review_in_flight(self.store))

            run_scheduled()
            self.assertEqual(commands, [before_promotion])
            self.assertEqual(stages, [])
            self.assertEqual(self.store.list_reviews(item=PARENT), [prior])
            self.assertIsNone(get_split(self.store, PARENT)["completion_review_json"])
            self.assertEqual(self.store.get_flag(f"{STAGE}:{PARENT}:{spec}:{head}", "0"), "0")
            self.assertFalse(any(ev["summary"] == f"Split completion review unavailable at {head}"
                                 for ev in self.store.list_inbox_events()))
            self.assertEqual((logs / "before-promotion.log").read_text(), "test ir::refuse ... ok\n")
            retained = {path: path.read_bytes() for path in logs.iterdir()}
            receipts = {path: path.read_bytes() for path in self.cfg.cargo_offload_dir.glob("requests/*/*/request.json")}

            run_scheduled()
            self.assertEqual(commands, [before_promotion, after_promotion])
            self.assertEqual(stages, ["_execution-evidence", "_part-1", "_part-2", "_full-spec"])
            self.assertFalse(schedule_split_review(dispatcher, config_path=None))
            launch.assert_not_called()

        self.assertEqual({path: path.read_bytes() for path in retained}, retained)
        self.assertEqual({path: path.read_bytes() for path in receipts}, receipts)
        review = json.loads(get_split(self.store, PARENT)["completion_review_json"])
        self.assertEqual((review["spec_sha256"], review["landed_sha"]), (spec, head))
        self.assertEqual(len(review["reviewed_files"]), 28)
        self.assertEqual(set(review["reviewed_files"]), set(self.git("diff", "--name-only", self.master, head).splitlines()))
        self.assertEqual({result["job"] for result in review["cargo_results"]},
                         {"seed-closure", "seed-ir", "before-promotion", "after-promotion"})
        self.assertEqual(self.git("rev-parse", "refs/remotes/origin/master"), head)
        self.assertIn("successor", self.eligible())

    def test_factory_promotion_during_final_review_leaves_verdict_pending(self):
        _, last, head = self.landed_review_fixture(files_per_slice=(1, 1, 1))
        self.store.update_item_state(last, status="landed", head_sha=head)
        factory_checkout = self.repo.parent / "factory-checkout"
        self.git("worktree", "add", "--detach", str(factory_checkout), self.master)

        def approve(**kwargs):
            if kwargs["suffix"] == "_full-spec":
                self.git("-C", str(factory_checkout), "commit", "--allow-empty", "-m", "Promote Factory")
            schema = json.loads(kwargs["prompt_path"].read_text().rsplit("Return JSON with this schema: ", 1)[1])
            return "agy", "reviewer", "high", json.dumps({
                **schema, "verdict": "approve", "rejection_reason": "none", "notes": "Verified the pinned change.",
            })

        with patch("factory.split_review._FACTORY_ROOT", factory_checkout):
            self.run_split_review(self.dispatcher, head, approve)
        self.assertFalse(split_review_in_flight(self.store))
        self.assertFalse(self.store.list_reviews(item=PARENT))
        self.assertIsNone(get_split(self.store, PARENT)["completion_review_json"])
        self.assertNotIn("successor", self.eligible())

    def test_unrelated_automatic_promotions_wait_until_final_review_completes(self):
        _, last, head = self.landed_review_fixture(files_per_slice=(1, 1, 1))
        self.store.update_item_state(last, status="landed", head_sha=head)
        self.store.upsert_item("other", "Unrelated failure", requires_spec=False)
        dispatcher = Dispatcher(replace(self.cfg, self_repair_auto_merge=True), self.store)
        approve = self.completion_reviewer({})

        def diagnose(**_):
            return "agy", "carbon", "high", json.dumps({
                "action": "flag_factory_bug", "item": "other", "diagnosis": "Unrelated Factory bug",
                "fix_scope": "Repair unrelated dispatch behavior.",
            })

        def check_promotion_guard(*_, **__):
            with patch("factory.split_review._pending") as pending:
                self.assertFalse(schedule_split_review(dispatcher, config_path=None))
                pending.assert_not_called()
            return {"status": "landed", "commit_sha": "a" * 40}

        def dispatch():
            return dispatcher._dispatch_eligible_batch(quotas=self.quotas, host_overloaded=False,
                                                       explicit_base_sha=self.master, cached_default_base=[], now=None)

        def reviewer(**kwargs):
            if kwargs["suffix"] == "_full-spec":
                self.assertTrue(split_review_in_flight(self.store))
                audit = run_duty_audit(dispatcher, force=True, quotas=self.quotas)
                self.assertEqual(audit["action"], SELF_REPAIR_DEFERRED)
                self.assertIsNone(audit["self_repair"])
                self.assertEqual(should_run_duty_audit(dispatcher.config, self.store), (False, "split_review_in_progress"))
                self.assertEqual(dispatch(), [])
                duty_repair.assert_not_called()
                retrospective.assert_not_called()
            return approve(**kwargs)

        with (patch.object(dispatcher, "select_dispatchable_items", return_value=[self.store.get_item("other")]),
              patch("factory.retrospective.needs_retrospective", return_value={"run_id": "failed"}),
              patch("factory.retrospective.run_retrospective_for_run") as retrospective,
              patch.object(dispatcher, "dispatch_one") as launch,
              patch("factory.duty_officer._invoke_one_cli_reviewer", side_effect=diagnose),
              patch("factory.self_repair.execute_factory_self_repair", side_effect=check_promotion_guard) as duty_repair):
            retrospective.side_effect = lambda *a, **kw: {"self_repair": check_promotion_guard()}
            self.run_split_review(dispatcher, head, reviewer)
            self.assertEqual(self.store.get_item(PARENT).status, "landed")
            self.assertIn("successor", self.eligible())
            self.assertEqual(should_run_duty_audit(dispatcher.config, self.store), (True, "manual_force"))
            audit = run_duty_audit(dispatcher, quotas=self.quotas)
            self.assertEqual(audit["self_repair"]["status"], "landed")
            duty_repair.assert_called_once()
            with self.assertRaises(FactoryRepairPromoted):
                dispatch()
            retrospective.assert_called_once()
            launch.assert_not_called()

    def test_promotion_drains_a_reviewer_launched_without_revision_checks(self):
        _, last, head = self.landed_review_fixture(files_per_slice=(9, 9, 10))
        self.store.update_item_state(last, status="landed", head_sha=head)
        cases = tuple(f"closure::case_{number:03}" for number in range(129))
        self.reject_for_execution(head, cases=cases)
        prior, = self.store.list_reviews(item=PARENT)
        spec = self.spec.spec_sha256
        run_dir = self.cfg.runs_dir / f"split-review-{spec}-{head}-after-{prior['id']}"
        logs = run_dir / "cargo-logs"
        logs.mkdir(parents=True)
        checkout = run_dir / ".claude" / "worktrees" / run_dir.name
        checkout.parent.mkdir(parents=True)
        self.git("worktree", "add", "--detach", str(checkout), head)
        root = self.repo.parent / "factory-checkout"
        self.git("worktree", "add", "--detach", str(root), self.master)
        (root / "factory").mkdir()
        (root / "factory" / "__init__.py").touch()
        # Emulate the old CLI: it holds the inherited flock and submits each
        # exact test separately in a blocking subprocess with a step log.
        (root / "factory" / "cli.py").write_text(textwrap.dedent(f"""\
            import os
            from pathlib import Path
            import subprocess
            import sys

            os.set_inheritable(int(sys.argv[-1]), False)
            for step, case in enumerate({cases[:2]!r}, 1):
                with (Path({str(logs)!r}) / f"step-{{step}}.log").open("wb") as out:
                    subprocess.run([sys.executable, "-B", {str(root / "cargo_client.py")!r}, case],
                                   cwd={str(checkout)!r}, stdout=out, stderr=out, check=True)
            """))
        release = root / "finish-cargo"
        finished = root / "finished-cargo"
        (root / "cargo_client.py").write_text(textwrap.dedent(f"""\
            from pathlib import Path
            import sys
            import time

            print("test " + sys.argv[1] + " ... ok", flush=True)
            while not Path({str(release)!r}).exists():
                time.sleep(0.01)
            Path({str(finished)!r}).touch()
            """))

        def wait_for(predicate):
            deadline = time.monotonic() + 5
            while not predicate():
                self.assertLess(time.monotonic(), deadline, "Detached review did not reach expected state")
                time.sleep(0.01)

        with _claim_path(self.store).open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            legacy = subprocess.Popen(
                [sys.executable, "-B", "-m", "factory.cli", "--state-db", str(self.store.db_path),
                 "review-split", "--parent", PARENT, "--landed-sha", head, "--claim-fd", str(lock.fileno())],
                cwd=root, env={**os.environ, "PYTHONPATH": str(root)}, pass_fds=(lock.fileno(),),
                start_new_session=True,
            )

        def cleanup():
            release.touch()
            if legacy.poll() is None:
                os.killpg(legacy.pid, signal.SIGKILL)
                legacy.wait(timeout=5)

        self.addCleanup(cleanup)
        first_log = logs / "step-1.log"
        wait_for(lambda: first_log.exists() and cases[0] in first_log.read_text())
        self.assertTrue(split_review_in_flight(self.store))
        runner = root / "replacement-cargo"
        cfg = replace(self.cfg, cargo_runner=runner)
        dispatcher = Dispatcher(cfg, self.store)
        commands, stages = [], []
        real_run = subprocess.run
        fingerprint = _capture_fingerprint(self.repo)
        batch_prefix = ("test", "--no-fail-fast", "--", "--test-threads=3", "--exact")
        expected_batches = [(*batch_prefix, *cases[start:start + MAX_EXACT_TESTS_PER_BATCH])
                            for start in range(1, len(cases), MAX_EXACT_TESTS_PER_BATCH)]

        def promote(*_):
            self.git("-C", str(root), "commit", "--allow-empty", "-m", "Promote Factory")
            return {"status": "landed", "commit_sha": self.git("-C", str(root), "rev-parse", "HEAD")}

        def batch(argv, **kwargs):
            if argv[0] != str(runner):
                return real_run(argv, **kwargs)
            args = tuple(argv[1:])
            commands.append(args)
            self.assertTrue(split_review_in_flight(self.store))
            self.assertEqual(self.git("-C", str(kwargs["cwd"]), "rev-parse", "HEAD"), head)
            self.cargo_receipt(f"batch-{len(commands)}", head, fingerprint, args, checkout=kwargs["cwd"])
            for case in args[len(batch_prefix):]:
                kwargs["stdout"].write(f"test {case} ... ok\n".encode())
            return subprocess.CompletedProcess(argv, 0)

        def approve(**kwargs):
            stages.append(kwargs["suffix"])
            prompt = kwargs["prompt_path"].read_text()
            self.assertIn("Complete changed paths (28)", prompt)
            self.assertIn(f"Sealed spec SHA-256: {spec}", prompt)
            self.assertIn(f"Landed SHA: {head}", prompt)
            schema = json.loads(prompt.rsplit("Return JSON with this schema: ", 1)[1])
            return "agy", "reviewer", "high", json.dumps({
                **schema, "verdict": "approve", "rejection_reason": "none", "notes": "Verified the pinned change.",
            })

        with (patch("factory.split_review._FACTORY_ROOT", root),
              patch("factory.cli.load_config", return_value=cfg),
              patch("factory.split_review_cargo.subprocess.run", side_effect=batch),
              patch("factory.split_review._invoke_one_cli_reviewer", side_effect=approve),
              patch("factory.split_review.launch_claimed_role", return_value=True) as launch):
            run_duty_audit(dispatcher, force=True, self_repair_fn=promote, audit_fn=lambda *_: json.dumps({
                "action": "flag_factory_bug", "item": PARENT, "diagnosis": "Legacy reviewer keeps the claim",
                "fix_scope": "Recover split-review claims after promotion.",
            }))
            incident, = [ev for ev in self.store.list_inbox_events(unresolved_only=True)
                         if ev["summary"].startswith("Duty Officer flagged Factory bug")]
            self.assertFalse(schedule_split_review(dispatcher, config_path=None))
            self.assertTrue(drain_in_progress(self.store))
            self.assertFalse(schedule_split_review(dispatcher, config_path=None))
            self.assertIsNone(legacy.poll())
            self.assertFalse(finished.exists())
            launch.assert_not_called()

            # The independent runner retains evidence even when the reviewer
            # never returns from wait() to rename its local step log.
            legacy_args = ("test", cases[0], "--no-fail-fast", "--", "--exact")
            receipt = self.cargo_receipt("legacy", head, fingerprint, legacy_args, checkout=checkout)
            evidence = self.cfg.cargo_offload_dir / "jobs" / "caller" / "legacy" / "evidence.log"
            evidence.parent.mkdir(parents=True)
            evidence.write_bytes(first_log.read_bytes())
            retained = receipt.read_bytes()
            release.touch()
            wait_for(finished.exists)

            def retired():
                schedule_split_review(dispatcher, config_path=None)
                return legacy.poll() is not None

            wait_for(retired)
            self.assertEqual(legacy.returncode, -signal.SIGKILL)
            self.assertFalse((logs / "step-2.log").exists())
            self.assertIn(incident["id"], {ev["id"] for ev in self.store.list_inbox_events(unresolved_only=True)})
            if not launch.called:
                self.assertTrue(schedule_split_review(dispatcher, config_path=None))
            launch.assert_called_once()
            launch_args = launch.call_args.args[-1]
            self.assertEqual(launch_args, ["review-split", "--parent", PARENT, "--landed-sha", head,
                                           "--factory-revision", _factory_revision(), "--spec-sha", spec])
            fd = os.open(_claim_path(self.store), os.O_WRONLY)
            self.assertEqual(main([*launch_args[:-1], "0" * 64, "--claim-fd", str(fd)]), 0)
            self.assertIn(incident["id"], {ev["id"] for ev in self.store.list_inbox_events(unresolved_only=True)})
            self.assertEqual(commands, [])
            fd = os.open(_claim_path(self.store), os.O_WRONLY)
            self.assertEqual(main([*launch_args, "--claim-fd", str(fd)]), 0)
            self.assertFalse(schedule_split_review(dispatcher, config_path=None))
            launch.assert_called_once()

        self.assertEqual(receipt.read_bytes(), retained)
        self.assertEqual(commands, expected_batches)
        self.assertEqual(stages, ["_execution-evidence", "_part-1", "_part-2", "_full-spec"])
        verdict = json.loads(get_split(self.store, PARENT)["completion_review_json"])
        self.assertEqual(set(verdict["reviewed_files"]),
                         set(self.git("diff", "--name-only", self.master, head).splitlines()))
        self.assertEqual(len(verdict["reviewed_files"]), 28)
        self.assertEqual({result["job"] for result in verdict["cargo_results"]},
                         {"legacy", *(f"batch-{i}" for i in range(1, len(expected_batches) + 1))})
        closed = next(ev for ev in self.store.list_inbox_events() if ev["id"] == incident["id"])
        self.assertEqual(closed["resolution"], "Replacement claimed sealed split review")

    def check_execution_receipts(self, *, legacy):
        _, last, head = self.landed_review_fixture(files_per_slice=(9, 9, 10) if legacy else (1, 1, 1))
        self.store.update_item_state(last, status="landed", head_sha=head)
        fingerprint = _capture_fingerprint(self.repo)

        def receipt(job, revision, case):
            self.cargo_receipt(job, revision, fingerprint, ["test", "-p", "compiler", "--lib", "closure"])
            log = self.cfg.cargo_offload_dir / "jobs" / "caller" / job / "evidence.log"
            log.parent.mkdir(parents=True)
            log.write_text(f"test closure::{case} ... ok\n")

        receipt("accepted", head, "accept")
        self.git("commit", "--allow-empty", "-m", "Same tree, other revision")
        receipt("other", self.git("rev-parse", "HEAD"), "refuse")
        if legacy:
            self.resume_legacy_repair(head)
        else:
            self.reject_for_execution(head)
            self.assertFalse(self.store._conn.execute("SELECT * FROM split_completion_repairs").fetchall())
        self.run_split_review(self.dispatcher, head, lambda **kw: self.fail("Incomplete receipts reached review"))
        self.assertTrue(any("cargo test -p compiler --lib --no-fail-fast -- --exact closure::refuse" in e["detail"]
                            for e in self.store.list_inbox_events()))
        self.assertEqual(self.store.get_item(PARENT).park_reason, COMPLETION_HOLD)
        self.assertNotIn("successor", self.eligible())
        self.store.set_flag(f"{STAGE}:{PARENT}:{self.spec.spec_sha256}:{head}", "0")
        receipt("refused", head, "refuse")
        def reject_evidence(**kwargs):
            self.assertEqual(kwargs["suffix"], "_execution-evidence")
            schema = json.loads(kwargs["prompt_path"].read_text().rsplit("Return JSON with this schema: ", 1)[1])
            return "agy", "reviewer", "high", json.dumps({
                **schema, "verdict": "reject", "rejection_reason": "bug", "notes": "Insufficient case coverage.",
            })

        self.run_split_review(self.dispatcher, head, reject_evidence)
        self.assertNotIn("successor", self.eligible())
        self.assertEqual(self.store.get_item(PARENT).park_reason, COMPLETION_HOLD)
        self.store.set_flag(f"{STAGE}:{PARENT}:{self.spec.spec_sha256}:{head}", "0")
        self.run_split_review(self.dispatcher, head, lambda **kw: self.fail("Rejected receipts were resubmitted"))
        self.store.set_flag(f"{STAGE}:{PARENT}:{self.spec.spec_sha256}:{head}", "0")
        receipt("rerun", head, "refuse")
        stages = []

        def approve(**kwargs):
            stages.append(kwargs["suffix"])
            self.assertNotIn("successor", self.eligible())
            prompt = kwargs["prompt_path"].read_text()
            self.assertIn(head, prompt)
            schema = json.loads(prompt.rsplit("Return JSON with this schema: ", 1)[1])
            return "agy", "reviewer", "high", json.dumps({
                **schema, "verdict": "approve", "rejection_reason": "none", "notes": "Verified both closure cases.",
            })

        def omit_file(**kwargs):
            pool, model, effort, raw = approve(**kwargs)
            reply = json.loads(raw)
            if "reviewed_files" in reply:
                reply["reviewed_files"].pop()
            return pool, model, effort, json.dumps(reply)

        self.run_split_review(self.dispatcher, head, omit_file)
        self.assertEqual(stages, ["_execution-evidence", "_part-1"])
        self.assertNotIn("successor", self.eligible())
        self.store.set_flag(f"{STAGE}:{PARENT}:{self.spec.spec_sha256}:{head}", "0")
        stages.clear()
        self.run_split_review(self.dispatcher, head, approve)
        parts = ["_part-1", "_part-2"] if legacy else ["_part-1"]
        self.assertEqual(stages, [*parts, "_full-spec"])
        review = json.loads(get_split(self.store, PARENT)["completion_review_json"])
        self.assertEqual(review["evidence_review"]["verdict"], "approve")
        self.assertEqual(len(review["reviewed_files"]), 28 if legacy else 3)
        self.assertEqual(set(review["reviewed_files"]),
                         {name for part in review["parts"] for name in part["reviewed_files"]})
        self.assertIn("successor", self.eligible())
        self.assertEqual(self.store.get_item(PARENT).head_sha, head)
        if legacy:
            repair, = self.store._conn.execute("SELECT item FROM split_completion_repairs")
            self.assertEqual(self.store.get_item(repair["item"]).status, "cancelled")
            self.assertNotIn(repair["item"], self.store.get_item(PARENT).depends_on)

    def test_mixed_completion_findings_require_nonempty_repair_diff(self):
        _, last, head = self.landed_review_fixture(files_per_slice=(1, 1, 1))
        self.store.update_item_state(last, status="landed", head_sha=head)
        self.check_mixed_patch(head, legacy=False)

    def test_mixed_legacy_repair_requires_nonempty_diff_after_classification(self):
        _, last, head = self.landed_review_fixture(files_per_slice=(1, 1, 1))
        self.store.update_item_state(last, status="landed", head_sha=head)
        self.check_mixed_patch(head, legacy=True)

    def check_mixed_patch(self, head, *, legacy):
        if legacy:
            self.resume_legacy_repair(head, mixed=True)
        else:
            self.reject_for_execution(head, mixed=True)
        repair, = self.store._conn.execute("SELECT item FROM split_completion_repairs")
        child = self.store.get_item(repair["item"])
        self.store.record_run_start(run_id=child.item, item=child.item, worktree_slug=child.item, round_number=1,
                                    arm_key="standard:terra:high:codex", pool="codex", pid=123, pgid=123)
        outcome = review_completed_run(config=self.cfg, store=self.store, item=child, run_id=child.item,
                                       worktree_path=self.repo, base_sha=head, head_sha=head, worker_pool="codex")
        self.assertEqual(outcome.verdict, "reject")
        self.assertEqual(self.store.list_reviews(item=child.item)[0]["reviewer_model"], "sealed-diff-gate")
        self.assertNotIn("successor", self.eligible())

    def test_legacy_split_rejection_routes_once_and_requires_review_at_repaired_head(self):
        _, last, head = self.landed_review_fixture(files_per_slice=(1, 1, 1))
        self.store.update_item_state(last, status="landed", head_sha=head)
        old_decision = self.review_decision(self.dispatcher)
        finding = "Move the downstream refusal probes to a public item in canonical/ and verify their names ran."
        review_id = self.store.record_review(
            run_id="original", item=PARENT, stage=STAGE, reviewer_pool="agy", reviewer_model="reviewer",
            spec_sha256=self.spec.spec_sha256, diff_sha256=old_decision["diff_sha256"],
            review_base_sha=self.master, review_head_sha=head, verdict="reject", rejection_reason="bug",
            duration_sec=0, notes=finding, update_item_verdict=False,
        )
        summary = f"{COMPLETION_REPAIR} {head}"
        stale = self.store.add_inbox_event(category="needs_you", item=PARENT, summary=summary,
                                           detail=f"Sealed spec stale\n{finding}", push_notify=True)
        self.assertFalse(schedule_split_review(self.dispatcher, config_path=None))
        self.assertEqual(self.store._conn.execute("SELECT count(*) FROM split_completion_repairs").fetchone()[0], 0)
        source = self.store.add_inbox_event(category="needs_you", item=PARENT, summary=summary,
                                            detail=f"Sealed spec {self.spec.spec_sha256}\n{finding}"
                                                   "\nSource-matched Cargo evidence: cargo-evidence.json",
                                            push_notify=True)
        fingerprint = _capture_fingerprint(self.repo)
        self.cargo_receipt("new-docs", head, fingerprint, ["test", "-p", "compiler", "--doc"])
        with patch("factory.split_review.launch_claimed_role", return_value=True) as launch:
            for _ in range(2):
                self.assertFalse(schedule_split_review(self.dispatcher, config_path=None))
            launch.assert_not_called()
        repair, = self.store._conn.execute("SELECT * FROM split_completion_repairs").fetchall()
        self.assertEqual((repair["parent"], repair["spec_sha"], repair["rejected_head"], repair["review_id"],
                          repair["event_id"]), (PARENT, self.spec.spec_sha256, head, review_id, source))
        events = {event["id"]: event for event in self.store.list_inbox_events()}
        self.assertTrue(events[source]["resolved"])
        self.assertFalse(events[stale]["resolved"])
        child = self.store.get_item(repair["item"])
        self.assertIn(child.item, self.eligible())
        self.assertNotIn("successor", self.eligible())
        with self.assertRaisesRegex(ValueError, "final landed SHA"):
            complete_split(self.store, self.cfg, PARENT, old_decision)

        with self.assertRaisesRegex(ValueError, "exact pinned split repair spec"):
            self.store.attach_spec(validate_acceptance_spec(child.spec_text + "Allow unrelated edits.\n", approved_by="Doug"))
        child = self.store.get_item(child.item)
        self.assertIn(child.item, self.eligible())
        self.assertEqual(self.dispatcher.resolve_item_base_sha(child, {}, "wrong-base"), head)
        repaired_head = self.commit("slice-2-00.rs", "// refusal checks restored\n")
        checked = []

        def reviewer(prompt, _item, _diff):
            self.assertIn(self.spec.raw_text, prompt)
            self.assertIn(finding, prompt)
            self.assertIn(f"review #{review_id} (inbox #{source}) at {head}", prompt)
            self.assertIn(self.master, prompt)
            receipt = re.search(r'"reviewed_part"\s*:\s*"([a-f0-9]{64})"', prompt)
            checked.append(bool(receipt))
            return json.dumps({"verdict": "approve", "rejection_reason": "none", "notes": "Verified scope and tests.",
                               "reviewed_part": receipt.group(1) if receipt else ""})

        self.store.record_run_start(run_id=child.item, item=child.item, worktree_slug=child.item, round_number=1,
                                    arm_key="standard:terra:high:codex", pool="codex", pid=123, pgid=123)
        outcome = review_completed_run(config=self.cfg, store=self.store, item=child, run_id=child.item,
                                       worktree_path=self.repo, base_sha=head, head_sha=repaired_head,
                                       worker_pool="codex", reviewer_fn=reviewer)
        self.assertEqual(outcome.verdict, "approve")
        self.assertEqual(checked, [False])
        self.store.finish_run_record(child.item, status="succeeded", exit_code=0, head_sha=repaired_head)
        self.store.record_landing_receipt(candidate_sha=repaired_head, tree_sha=self.git("rev-parse", "HEAD^{tree}"),
                                          base_sha=head, items=[child.item])
        self.store.record_landing(candidate_sha=repaired_head, landed_sha=repaired_head, items=[child.item],
                                  gate_exit_code=0, duration_sec=1)
        self.store.update_item_state(child.item, status="landed", head_sha=repaired_head)
        self.git("update-ref", "refs/remotes/origin/master", repaired_head)
        with patch("factory.split_review.launch_claimed_role", return_value=True) as launch:
            self.assertTrue(schedule_split_review(self.dispatcher, config_path=None))
            self.assertEqual(launch.call_args.args[-1][-4:-2], ["--landed-sha", repaired_head])
        decision = self.review_decision(self.dispatcher)
        self.assertEqual(decision["landed_sha"], repaired_head)
        self.assertEqual(decision["gated_ranges"][-1]["item"], child.item)
        self.assertEqual(complete_split(self.store, self.cfg, PARENT, decision), repaired_head)
        self.assertIn("successor", self.eligible())

    def test_new_source_matched_evidence_permits_one_fresh_review_of_all_28_files(self):
        holds, last, head = self.landed_review_fixture(files_per_slice=(9, 9, 10))
        self.store.update_item_state(last, status="landed", head_sha=head)
        args = ["test", "-p", "compiler", "--doc"]
        fingerprint = _capture_fingerprint(self.repo)
        self.cargo_receipt("old", head, fingerprint, args)
        prior = self.store.record_review(
            run_id="original", item=PARENT, stage=STAGE, reviewer_pool="agy", reviewer_model="reviewer",
            spec_sha256=self.spec.spec_sha256, diff_sha256="original-diff", review_base_sha=self.master,
            review_head_sha=head, verdict="reject", rejection_reason="unverified_claim", duration_sec=0,
            notes="The compile-fail example was unverified.", update_item_verdict=False,
        )
        original, = self.store.list_reviews(item=PARENT)
        self.cargo_receipt("wrong-capture", head, "0" * 64, args)
        self.cargo_receipt("interrupted", head, fingerprint, args, incomplete=True)
        self.cargo_receipt("failed", head, fingerprint, args, exit_code=101)
        with patch("factory.split_review.launch_claimed_role", return_value=True) as launch:
            self.assertFalse(schedule_split_review(self.dispatcher, config_path=None))
            launch.assert_not_called()
            self.cargo_receipt("new-docs", head, fingerprint, args)
            self.assertTrue(schedule_split_review(self.dispatcher, config_path=None))
            launch.assert_called_once()

        log = self.cfg.cargo_offload_dir / "jobs" / "caller" / "new-docs" / "evidence.log"
        log.parent.mkdir(parents=True)
        log.write_text("test canonical::refs (line 8) - compile fail ... ok\n")
        expected = self.git("diff", "--binary", "--no-renames", self.master, head)
        bodies = []

        def reviewer(**kwargs):
            self.assertEqual(self.store.get_item(PARENT).park_reason, COMPLETION_HOLD)
            self.assertNotIn("successor", self.eligible())
            self.assertIn(f"-after-{prior}", kwargs["run_dir"].name)
            prompt = kwargs["prompt_path"].read_text()
            self.assertIn(f"Prior rejected review #{prior}", prompt)
            self.assertIn("Complete changed paths (28)", prompt)
            body, raw_schema = prompt.rsplit("\n\nReturn JSON with this schema: ", 1)
            schema = json.loads(raw_schema)
            if kwargs["suffix"] == "_full-spec":
                coverage = json.loads(re.search(r"Files covered by each patch part, in order: (.*)", prompt)[1])
                expected_files = self.git("diff", "--name-only", self.master, head).splitlines()
                self.assertEqual(sorted({path for files in coverage for path in files}), sorted(expected_files))
                self.assertEqual(len(coverage), len(bodies))
                self.assertEqual(len(bodies), 2)
                self.assertEqual("".join(bodies).rstrip(), expected)
                self.assertIn('"name": "canonical::refs (line 8) - compile fail", "status": "ok"', prompt)
                schema.update(verdict="reject", rejection_reason="bug", full_spec_verified=False,
                              notes="The existing doctest passed. A sibling occurrence-ID probe is still absent.")
            else:
                bodies.append(body.split("final full-spec decision.\n\n", 1)[1])
                schema.update(verdict="approve", rejection_reason="none", notes="Reviewed all changes in this part.")
            return "agy", "reviewer", "high", json.dumps(schema)

        self.run_split_review(self.dispatcher, head, reviewer)
        followup, preserved = self.store.list_reviews(item=PARENT)
        self.assertEqual(preserved, original)
        self.assertIn("sibling occurrence-ID probe", followup["notes"])
        self.assertIsNone(get_split(self.store, PARENT)["completion_review_json"])
        self.assertNotIn("successor", self.eligible())
        self.assertEqual({item: self.store.get_item(item) for item in holds}, holds)
        self.cargo_receipt("another-result", head, fingerprint, args)
        with patch("factory.split_review.launch_claimed_role", return_value=True) as launch:
            self.assertFalse(schedule_split_review(self.dispatcher, config_path=None))
            launch.assert_not_called()

    def test_saved_fenced_rejection_replays_against_pins_and_resolves_parse_error(self):
        _, last, head = self.landed_review_fixture()
        self.store.update_item_state(last, status="landed", head_sha=head)
        decision = self.review_decision(self.dispatcher)
        spec = self.spec.spec_sha256
        self.store.set_flag(f"{STAGE}:{PARENT}:{spec}:{head}", "9999999999")
        parse_error = self.store.add_inbox_event(
            category="factory_plumbing", item=PARENT, summary=f"Split completion review unavailable at {head}",
            detail="Expecting value: line 1 column 1 (char 0)",
        )
        saved = self.repo.parent / "saved-replies.json"

        def response(review):
            return {"reviewer": review["reviewer"], "raw": f"```json\n{json.dumps(review)}\n```"}

        def replay(final, *, landed_sha=head, parts=decision["parts"]):
            saved.write_text(json.dumps({
                "parts": [response(part) for part in parts], "full_spec": response(final),
            }))
            with (patch("factory.cli.load_config", return_value=self.cfg),
                  patch("factory.split_review._invoke_one_cli_reviewer") as launch):
                try:
                    return main(["replay-split-rejection", "--parent", PARENT, "--landed-sha", landed_sha,
                                 "--responses", str(saved)])
                finally:
                    launch.assert_not_called()

        finding = "The Cargo closure check and comparison to the original validation code remain unverified."
        rejected = {**decision, "verdict": "reject", "rejection_reason": "unverified_claim",
                    "full_spec_verified": False, "notes": finding}
        for final, revision, error in (
            (rejected, self.master, "pinned landed SHA"),
            ({**rejected, "receipt": "0" * 64}, head, "Missing bound review evidence"),
            ({**rejected, "verdict": "unknown"}, head, "invalid reviewer verdict"),
            ({**rejected, "reviewer": "unknown:reviewer:high"}, head, "configured"),
            ({**decision, "full_spec_verified": False}, head, "Incomplete verification"),
            (decision, head, "requires a full-spec rejection"),
        ):
            with self.subTest(error=error), self.assertRaisesRegex(ValueError, error):
                replay(final, landed_sha=revision)
            self.assertEqual(self.store.list_reviews(item=PARENT), [])
        first, *remaining = decision["parts"]
        with self.assertRaisesRegex(ValueError, "Missing bound review evidence for full-spec"):
            replay(rejected, parts=[{**first, "notes": "Different review notes."}, *remaining])

        self.assertEqual(replay(rejected), 0)
        review, = self.store.list_reviews(item=PARENT)
        self.assertEqual((review["verdict"], review["rejection_reason"], review["notes"]),
                         ("reject", "unverified_claim", finding))
        self.assertEqual((review["spec_sha256"], review["review_base_sha"], review["review_head_sha"],
                          review["diff_sha256"]), (spec, self.master, head, decision["diff_sha256"]))
        events = self.store.list_inbox_events()
        self.assertTrue(next(ev["resolved"] for ev in events if ev["id"] == parse_error))
        self.assertEqual(sum(ev["summary"].startswith("Large review diff") for ev in events), 1)
        self.assertEqual(self.store.get_item(PARENT).park_reason, COMPLETION_HOLD)
        self.assertIsNone(get_split(self.store, PARENT)["completion_review_json"])
        self.assertNotIn("successor", self.eligible())
        with self.assertRaisesRegex(ValueError, "pending split review"):
            replay(rejected)

    def test_unbound_review_output_cannot_close_split_or_count_as_a_finding(self):
        _, last, head = self.landed_review_fixture()
        self.store.update_item_state(last, status="landed", head_sha=head)
        self.run_split_review(self.dispatcher, head, lambda **_: (
            "agy", "reviewer", "high", '{"verdict":"approve","notes":"Reviewed"}',
        ))
        self.assertFalse(self.store.list_reviews(item=PARENT))
        self.assertIsNone(get_split(self.store, PARENT)["completion_review_json"])
        self.assertFalse(schedule_split_review(self.dispatcher, config_path=None))
        events = self.store.list_inbox_events()
        self.assertTrue(any(ev["category"] == "factory_plumbing" and "Missing bound review" in ev["detail"]
                            for ev in events))

    def test_required_cargo_runs_through_configured_pc_cargo_and_binds_named_results(self):
        root = self.repo.parent
        config_file = root / "runner-test.json"
        config_file.write_text(json.dumps({"cargo_runner": "coordination/pc-cargo.sh",
                                           "cargo_offload_dir": str(self.cfg.cargo_offload_dir)}))
        config = load_config(config_file)
        runner = root / "coordination" / "pc-cargo.sh"
        focused = ("test", "-p", "compiler", "closure")
        required = (WORKSPACE_CHECK, focused)
        logs = root / "cargo-logs"
        fingerprint = _capture_fingerprint(self.repo)
        self.cargo_receipt("dirty", self.master, "0" * 64, WORKSPACE_CHECK)
        self.cargo_receipt("other-run", self.master, fingerprint, focused)
        run = subprocess.run
        commands = []

        def simulate(argv, **kwargs):
            if argv[0] != str(runner):
                return run(argv, **kwargs)
            args = tuple(argv[1:])
            commands.append(args)
            self.assertEqual(kwargs["cwd"], self.repo)
            self.assertEqual(self.git("status", "--porcelain"), "")
            self.cargo_receipt(f"job-{args[0]}", self.master, fingerprint, args, checkout=self.repo)
            if args == focused:
                kwargs["stdout"].write(b"test canonical::closure::rewrites_occurrence ... ok\n")
            return subprocess.CompletedProcess(argv, 0)

        with patch("factory.split_review_cargo.subprocess.run", side_effect=simulate):
            results = ensure_required_cargo_checks(config, self.repo, self.master, required, logs)
            self.assertEqual(commands, list(required))
            named, = [result for result in results if result["job"] == "job-test"]
            self.assertEqual(named["tests"], [{"name": "canonical::closure::rewrites_occurrence", "status": "ok"}])
            self.assertEqual(named["source_fingerprint"], fingerprint)
            self.assertEqual(results, ensure_required_cargo_checks(config, self.repo, self.master, required, logs))
            self.assertEqual(commands, list(required))

    def test_focused_batches_reuse_only_selected_passing_names_on_the_pinned_source(self):
        root = self.repo.parent
        runner = root / "cargo-client"
        config = replace(self.cfg, cargo_runner=runner)
        logs = root / "cargo-logs"
        logs.mkdir()
        fingerprint = _capture_fingerprint(self.repo)
        head = self.master
        lib_names = [f"unit::case_{i}" for i in range(40)]
        integration_names = [lib_names[37], *(f"integration_case_{i}" for i in range(36))]
        required = (WORKSPACE_CHECK, *_focused_commands([
            {"package": "compiler", "harness": harness, "name": name}
            for harness, names in (("lib", lib_names), ("integration", integration_names)) for name in names
        ]))
        self.assertEqual([len(args[args.index("--exact") + 1:]) for args in required[1:]], [32, 8, 32, 5])
        lib = ("test", "-p", "compiler", "--lib", "--no-fail-fast", "--", "--exact")
        integration = ("test", "-p", "compiler", "--test", "integration", "--no-fail-fast", "--", "--exact")

        def record(job, args, *, passed=(), ignored=(), capture=fingerprint, exit_code=0):
            self.cargo_receipt(job, head, capture, args, exit_code=exit_code)
            (logs / f"{job}.log").write_text(
                "".join(f"test {name} ... ok\n" for name in passed)
                + "".join(f"test {name} ... ignored, slow\n" for name in ignored)
            )

        record("workspace", WORKSPACE_CHECK)
        record("partial", (*lib, *lib_names[:36]), passed=[*lib_names[:34], lib_names[36]], ignored=[lib_names[34]])
        record("integration", (*integration, *integration_names), passed=integration_names)
        record("other-package", ("test", "-p", "other", *lib[3:], lib_names[35]), passed=[lib_names[35]])
        record("wrong-source", (*lib, lib_names[38]), passed=[lib_names[38]], capture="0" * 64)
        record("failed", (*lib, lib_names[38]), passed=[lib_names[38]], exit_code=101)
        record("singleton", ("test", "--config", 'env.RUST_MIN_STACK.value="16777216"', *lib[1:], lib_names[39]),
               passed=[lib_names[39]])

        commands = []
        run = subprocess.run

        def simulate(argv, **kwargs):
            if argv[0] != str(runner):
                return run(argv, **kwargs)
            args = tuple(argv[1:])
            commands.append(args)
            self.cargo_receipt(f"retry-{len(commands)}", head, fingerprint, args, checkout=kwargs["cwd"])
            for name in args[args.index("--exact") + 1:]:
                status = "ignored" if len(commands) == 1 and name == lib_names[38] else "ok"
                kwargs["stdout"].write(f"test {name} ... {status}\n".encode())
            return subprocess.CompletedProcess(argv, 0)

        with patch("factory.split_review_cargo.subprocess.run", side_effect=simulate):
            with self.assertRaisesRegex(ValueError, f"passing results for .*{lib_names[38]}"):
                ensure_required_cargo_checks(config, self.repo, head, required, logs)
            results = ensure_required_cargo_checks(config, self.repo, head, required, logs)
            self.assertEqual(results, ensure_required_cargo_checks(config, self.repo, head, required, logs))
        self.assertEqual(commands, [(*lib[:-1], "--test-threads=3", "--exact", *lib_names[34:39]),
                                    (*lib, lib_names[38])])
        self.assertNotIn("wrong-source", {result["job"] for result in results})

    def execution_rejection_reviewer(self, findings):
        approve = self.suite_reviewer()
        def reviewer(**kwargs):
            pool, model, effort, raw = approve(**kwargs)
            reply = json.loads(raw)
            if kwargs["suffix"] == "_execution-evidence":
                reply.update(verdict="reject", rejection_reason="bug", notes="Candidate defects remain.")
                if findings is not None:
                    reply["findings"] = findings
            return pool, model, effort, json.dumps(reply)
        return reviewer

    def retry_execution_review(self, parent, head, reviewer, ruling=None):
        self.store.set_flag(f"{STAGE}:{parent}:{self.store.get_item(parent).spec_sha256}:{head}", "0")
        self.run_split_review(self.dispatcher, head, reviewer, ruling, parent=parent)

    def test_first_mixed_execution_rejection_creates_one_scoped_repair(self):
        parent, _, head = self.landed_flat_parent()
        findings = [{"requires": "tracked_change", "finding": "Active constructor planning and argument admission recurse before checked evaluation.",
                     "cases": None},
                    {"requires": "execution_evidence", "finding": "Verify the complete compiled boundary.",
                     "cases": ["admitted::witness"]}]
        with patch("factory.split_review_cargo.subprocess.run", side_effect=self.suite_runner([], {})):
            self.run_split_review(self.dispatcher, head, self.execution_rejection_reviewer(findings), parent=parent)
        repairs = self.store._conn.execute("SELECT * FROM split_completion_repairs WHERE parent=?", (parent,)).fetchall()
        self.assertEqual(len(repairs), 1)
        brief = slice_scope_context(self.store, repairs[0]["item"])
        self.assertIn("Active constructor planning and argument admission", brief)
        self.assertIn("admitted::witness", brief)
        self.assertEqual(self.store.get_item(parent).park_reason, COMPLETION_HOLD)
        self.assertIsNone(get_split(self.store, parent)["completion_review_json"])
        required = json.loads(self.store.get_flag(f"{STAGE}:required-suites:{parent}:{self.store.get_item(parent).spec_sha256}"))
        self.assertTrue(any(r["harness"] != "lib" for r in required))
        self.retry_execution_review(parent, head, lambda **kw: self.fail("Duplicate adjudication"))
        self.assertEqual(len(self.store._conn.execute("SELECT * FROM split_completion_repairs WHERE parent=?", (parent,)).fetchall()), 1)

    def test_execution_evidence_prompt_enforces_stage_boundary_and_preserves_mixed_rejection(self):
        parent, _, head = self.landed_flat_parent()
        findings = [
            {"requires": "tracked_change",
             "finding": "Test receipt log shows constructor admission panicked before checked evaluation.",
             "cases": None},
            {"requires": "execution_evidence",
             "finding": "Verify the complete compiled boundary.",
             "cases": ["admitted::witness"]},
        ]
        base_reviewer = self.execution_rejection_reviewer(findings)
        prompts_by_stage = {}

        def reviewer(**kwargs):
            prompts_by_stage[kwargs["suffix"]] = kwargs["prompt_path"].read_text()
            return base_reviewer(**kwargs)

        with patch("factory.split_review_cargo.subprocess.run", side_effect=self.suite_runner([], {})):
            self.run_split_review(self.dispatcher, head, reviewer, parent=parent)

        self.assertNotIn("STAGE BOUNDARY (execution-evidence sub-stage ONLY)", prompts_by_stage["_suite-selection"])
        exec_prompt = prompts_by_stage["_execution-evidence"]
        self.assertTrue(exec_prompt.startswith("STAGE BOUNDARY (execution-evidence sub-stage ONLY):"))
        self.assertIn("cargo-evidence.json", exec_prompt)
        self.assertIn("cargo-listings.json", exec_prompt)
        self.assertIn("python3 or targeted reads", exec_prompt)
        self.assertIn("return your JSON verdict immediately", exec_prompt)
        self.assertIn("open-ended source-tree code or production-import audit", exec_prompt)
        self.assertIn("part-1..N and full-spec", exec_prompt)
        self.assertIn("report tracked_change here only if a defect is directly evident", exec_prompt)

        repairs = self.store._conn.execute(
            "SELECT * FROM split_completion_repairs WHERE parent=?", (parent,),
        ).fetchall()
        self.assertEqual(len(repairs), 1)
        brief = slice_scope_context(self.store, repairs[0]["item"])
        self.assertIn("constructor admission panicked before checked evaluation", brief)
        self.assertIn("admitted::witness", brief)
        self.assertEqual(self.store.get_item(parent).park_reason, COMPLETION_HOLD)
        self.assertIsNone(get_split(self.store, parent)["completion_review_json"])

    def test_execution_rejection_survives_atomic_publication_failure_before_cargo(self):
        from factory.split_review import _execution_key
        parent, _, head = self.landed_flat_parent()
        findings = [{"requires": "tracked_change", "finding": "Argument validation bypasses the checked boundary."}]
        with patch("factory.split_review_cargo.subprocess.run", side_effect=self.suite_runner([], {})):
            with patch("factory.split_review._record_rejection", side_effect=ValueError("publication failed")):
                self.run_split_review(self.dispatcher, head, self.execution_rejection_reviewer(findings), parent=parent)
        self.assertFalse([r for r in self.store.list_chair_rulings(item=parent) if r["stage"] == STAGE])
        pending = self.store.get_flag(_execution_key(parent, self.store.get_item(parent).spec_sha256, head))
        self.assertTrue(pending)
        with patch("factory.split_review.ensure_required_cargo_checks", side_effect=AssertionError("Collection before disposition")):
            self.retry_execution_review(parent, head, lambda **kw: self.fail("Discarded original finding"))
        self.assertEqual([label for label, _ in self.call_log], ["_chair-execution-evidence"])
        self.assertEqual(len([r for r in self.store.list_chair_rulings(item=parent) if r["stage"] == STAGE]), 1)
        self.assertEqual(len(self.store._conn.execute("SELECT * FROM split_completion_repairs WHERE parent=?", (parent,)).fetchall()), 1)

    def test_pending_execution_rejection_blocks_manual_completion_and_replay(self):
        from factory.split_review import replay_split_rejection
        parent, _, head = self.landed_flat_parent()
        findings = [{"requires": "tracked_change", "finding": "Incorrect validation."}]
        def interrupted(reports, count):
            raise ValueError("Chair interrupted")
        with patch("factory.split_review_cargo.subprocess.run", side_effect=self.suite_runner([], {})):
            self.run_split_review(self.dispatcher, head, self.execution_rejection_reviewer(findings), interrupted, parent=parent)
        with self.assertRaisesRegex(ValueError, "awaits Chair"):
            validate_split_approval(self.store, self.cfg, parent, self.store.get_item(parent).spec_sha256,
                                    landed_chain(self.store, self.repo, parent), {})
        with self.assertRaises(ValueError):
            replay_split_rejection(self.dispatcher, parent, head, {})

    def test_interrupted_execution_reask_resumes_reviewer_then_chair(self):
        parent, _, head = self.landed_flat_parent()
        findings = [{"requires": "tracked_change", "finding": "Incorrect argument validation."}]
        reject = self.execution_rejection_reviewer(findings)
        count = 0
        def interrupted(**kwargs):
            nonlocal count
            if kwargs["suffix"] == "_execution-evidence":
                count += 1
                if count == 2:
                    raise ValueError("Reviewer reask interrupted")
            return reject(**kwargs)
        with patch("factory.split_review_cargo.subprocess.run", side_effect=self.suite_runner([], {})):
            self.run_split_review(self.dispatcher, head, interrupted, self.oob_ruling, parent=parent)
        with patch("factory.split_review.ensure_required_cargo_checks", side_effect=AssertionError("Unexpected collection")):
            self.retry_execution_review(parent, head, reject)
        self.assertEqual([label for label, _ in self.call_log], ["_execution-evidence", "_chair-execution-evidence-reasked"])
        self.assertEqual(len(self.store._conn.execute("SELECT * FROM split_completion_repairs WHERE parent=?", (parent,)).fetchall()), 1)

    def test_interrupted_reasked_execution_chair_keeps_the_new_rejection(self):
        parent, _, head = self.landed_flat_parent()
        findings = [{"requires": "tracked_change", "finding": "Incorrect argument validation."}]
        def ruling(reports, count):
            if count == 1:
                return self.oob_ruling(reports, count)
            raise ValueError("Reasked Chair interrupted")
        with patch("factory.split_review_cargo.subprocess.run", side_effect=self.suite_runner([], {})):
            self.run_split_review(self.dispatcher, head, self.execution_rejection_reviewer(findings), ruling, parent=parent)
        with patch("factory.split_review.ensure_required_cargo_checks", side_effect=AssertionError("Unexpected collection")):
            self.retry_execution_review(parent, head, lambda **kw: self.fail("Saved rejection replaced"))
        self.assertEqual([label for label, _ in self.call_log], ["_chair-execution-evidence-reasked"])
        self.assertEqual(len(self.store._conn.execute("SELECT * FROM split_completion_repairs WHERE parent=?", (parent,)).fetchall()), 1)

    def test_reviewer_approval_after_resolved_execution_scope_resumes_full_validation(self):
        parent, _, head = self.landed_flat_parent()
        findings = [{"requires": "tracked_change", "finding": "An additional guarantee outside the sealed scope."}]
        with patch("factory.split_review_cargo.subprocess.run", side_effect=self.suite_runner([], {})):
            self.run_split_review(self.dispatcher, head, self.execution_rejection_reviewer(findings), self.oob_ruling, parent=parent)
        event = self.store._conn.execute("SELECT id FROM inbox_events WHERE item=? AND summary=? AND resolved=0",
            (parent, f"{COMPLETION_SCOPE_DECISION} {head}")).fetchone()
        self.assertIsNotNone(event)
        self.store.resolve_inbox_event(event[0], "Scope guidance supplied")
        with patch("factory.split_review.ensure_required_cargo_checks", side_effect=AssertionError("Unnecessary recollection")):
            self.retry_execution_review(parent, head, self.suite_reviewer())
        self.assertEqual(self.store.get_item(parent).status, "landed")
        self.assertFalse(self.chair_calls)
        self.assertIn("Accepted execution evidence review:", self.call_log[-1][1])

    def test_notes_only_execution_rejection_never_mints_a_code_repair(self):
        parent, _, head = self.landed_flat_parent()
        with patch("factory.split_review_cargo.subprocess.run", side_effect=self.suite_runner([], {})):
            self.run_split_review(self.dispatcher, head, self.execution_rejection_reviewer(None), parent=parent)
        self.assertFalse(self.chair_calls)
        self.assertFalse(self.store._conn.execute("SELECT 1 FROM split_completion_repairs WHERE parent=?", (parent,)).fetchone())
        self.assertIsNone(get_split(self.store, parent)["completion_review_json"])

    def check_execution_reask_receipt_refusal(self, *, named):
        from factory.split_review import _execution_key, _pending
        parent, base, head = self.landed_flat_parent()
        if named:
            _record_rejection(self.store, self.repo, self.store.get_item(parent), "prior-evidence", head=head, base=base,
                diff_sha=_patch_parts(self.repo, base, head)[0], result={
                    "reviewer": "agy:reviewer:high", "rejection_reason": "bug", "notes": "Verify named evidence.",
                    "findings": [{"requires": "execution_evidence", "finding": "Verify named evidence.",
                                  "cases": ["admitted::witness"]}]})
        prior_reviews = self.store._conn.execute("SELECT count(*) FROM reviews WHERE item=? AND stage=?", (parent, STAGE)).fetchone()[0]
        code = [{"requires": "tracked_change", "finding": "An additional unsealed guarantee."}]
        receipt = [{"requires": "execution_evidence", "finding": "Missing receipt.", "cases": ["admitted::witness"]}] if named else None
        first, second = self.execution_rejection_reviewer(code), self.execution_rejection_reviewer(receipt)
        seen = 0
        def reviewer(**kwargs):
            nonlocal seen
            if kwargs["suffix"] == "_execution-evidence":
                seen += 1
            return (second if seen > 1 else first)(**kwargs)
        with patch("factory.split_review_cargo.subprocess.run", side_effect=self.suite_runner([], {})):
            self.retry_execution_review(parent, head, reviewer, self.oob_ruling)
        self.assertEqual(seen, 2)
        self.assertEqual(len(self.chair_calls), 1)
        self.assertFalse(self.store.get_flag(_execution_key(parent, self.store.get_item(parent).spec_sha256, head)))
        self.assertEqual(self.store._conn.execute("SELECT count(*) FROM reviews WHERE item=? AND stage=?", (parent, STAGE)).fetchone()[0], prior_reviews)
        self.assertEqual(self.store._conn.execute("SELECT count(*) FROM split_evidence_rejections").fetchone()[0], int(named))
        self.store.set_flag(f"{STAGE}:{parent}:{self.store.get_item(parent).spec_sha256}:{head}", "0")
        self.assertIsNotNone(next(_pending(self.dispatcher, time.time(), parent_id=parent), None))
        self.assertIsNone(get_split(self.store, parent)["completion_review_json"])

    def test_notes_only_execution_reask_returns_to_receipt_refusal(self):
        self.check_execution_reask_receipt_refusal(named=False)

    def test_named_execution_reask_does_not_mint_second_completion_rejection(self):
        self.check_execution_reask_receipt_refusal(named=True)

    def check_hold_preserves_execution_rejection(self, *, reask, item_hold=False):
        from factory.split_review import _execution_key
        parent, _, head = self.landed_flat_parent()
        first = self.execution_rejection_reviewer([{"requires": "tracked_change", "finding": "First defect."}])
        second = self.execution_rejection_reviewer([{"requires": "tracked_change", "finding": "New defect."}])
        seen = 0
        def reviewer(**kwargs):
            nonlocal seen
            if kwargs["suffix"] == "_execution-evidence":
                seen += 1
                if seen == (2 if reask else 1):
                    if item_hold:
                        self.store.set_item_hold_landing(parent, True)
                    else:
                        self.dispatcher.set_global_hold(True)
            return (second if seen > 1 else first)(**kwargs)
        with patch("factory.split_review_cargo.subprocess.run", side_effect=self.suite_runner([], {})):
            self.run_split_review(self.dispatcher, head, reviewer, self.oob_ruling if reask else None, parent=parent)
        saved = json.loads(self.store.get_flag(_execution_key(parent, self.store.get_item(parent).spec_sha256, head)))
        self.assertEqual(saved["review"]["findings"][0]["finding"], "New defect." if reask else "First defect.")
        self.assertEqual(len(self.chair_calls), int(reask))
        self.assertFalse(self.store._conn.execute("SELECT 1 FROM split_completion_repairs WHERE parent=?", (parent,)).fetchone())
        self.dispatcher.set_global_hold(False)
        if item_hold:
            self.store.set_item_hold_landing(parent, False)
        with patch("factory.split_review.ensure_required_cargo_checks", side_effect=AssertionError("Recollected rejected evidence")):
            self.retry_execution_review(parent, head, lambda **kw: self.fail("Lost returned rejection"))
        self.assertEqual([label for label, _ in self.call_log], ["_chair-execution-evidence-reasked" if reask else "_chair-execution-evidence"])
        self.assertEqual(len(self.store._conn.execute("SELECT * FROM split_completion_repairs WHERE parent=?", (parent,)).fetchall()), 1)

    def test_hold_preserves_first_execution_rejection_before_chair(self):
        self.check_hold_preserves_execution_rejection(reask=False)

    def test_hold_preserves_reasked_execution_rejection_before_chair(self):
        self.check_hold_preserves_execution_rejection(reask=True)

    def test_item_hold_preserves_first_execution_rejection(self):
        self.check_hold_preserves_execution_rejection(reask=False, item_hold=True)

    def test_item_hold_preserves_reasked_execution_rejection(self):
        self.check_hold_preserves_execution_rejection(reask=True, item_hold=True)

    def test_chair_receipt_only_uphold_preserves_fresh_evidence_retry(self):
        from factory.split_review import _execution_key, _pending
        parent, base, head = self.landed_flat_parent()
        evidence = {"requires": "execution_evidence", "finding": "Verify named evidence.", "cases": ["admitted::witness"]}
        _record_rejection(self.store, self.repo, self.store.get_item(parent), "prior-evidence", head=head, base=base,
            diff_sha=_patch_parts(self.repo, base, head)[0], result={"reviewer": "agy:reviewer:high",
                "rejection_reason": "bug", "notes": "Verify named evidence.", "findings": [evidence]})
        findings = [{"requires": "tracked_change", "finding": "Unsealed extra guarantee."}, evidence]
        def ruling(reports, count):
            return {"upheld": [{"finding": "[F2] Missing receipt", "directive": "Verify the named evidence.", "criterion": "Acceptance"}],
                "out_of_bounds": [{"topic": "extra-guarantee", "finding": "[F1] Extra guarantee", "why_out_of_bounds": "Unsealed."}],
                "escalate": None, "rejection_reason": "bug", "summary": "Only the receipt is required."}
        with patch("factory.split_review_cargo.subprocess.run", side_effect=self.suite_runner([], {})):
            self.retry_execution_review(parent, head, self.execution_rejection_reviewer(findings), ruling)
        self.assertEqual(len(self.chair_calls), 1)
        self.assertEqual(self.store._conn.execute("SELECT count(*) FROM reviews WHERE item=? AND stage=?", (parent, STAGE)).fetchone()[0], 1)
        self.assertEqual(self.store._conn.execute("SELECT count(*) FROM split_evidence_rejections").fetchone()[0], 1)
        self.assertFalse(self.store.get_flag(_execution_key(parent, self.store.get_item(parent).spec_sha256, head)))
        self.assertIsNotNone(next(_pending(self.dispatcher, time.time(), parent_id=parent), None))
        self.assertIsNone(get_split(self.store, parent)["completion_review_json"])

    def test_chair_grouped_prefix_ids_exclude_prose_cross_references(self):
        from factory.split_review import _disposition_ids, _require_every_finding
        findings = [{"requires": "tracked_change", "finding": "Defect"}] * 2
        decision = parse_chair_json(json.dumps({
            "upheld": [{"finding": "[F1], [F2] Both are one defect", "directive": "Fix it.", "criterion": "Acceptance"}],
            "out_of_bounds": [], "escalate": None, "rejection_reason": "bug", "summary": "Upheld."}),
            chair_pool="codex", chair_model="chair", chair_effort="high", fallback_reason="bug")
        _require_every_finding(decision, findings)
        self.assertEqual(_disposition_ids(SimpleNamespace(finding="[F2] This is independent of [F1].")), {2})

    def test_stack_config_receipt_matches_only_the_requested_filter(self):
        case = ("canonical::accepted_context::source_closure::hook_bindings::tests::"
                "hook_bindings_cannot_construct_source_occurrence_issuer")
        args = ("test", case, "--no-fail-fast", "--", "--exact")
        recorded = ["test", "--config", 'env.RUST_MIN_STACK.value="16777216"', *args[1:]]
        runner = self.repo.parent / "pc-cargo.sh"
        config = replace(self.cfg, cargo_runner=runner)
        logs = self.repo.parent / "logs"
        fingerprint = _capture_fingerprint(self.repo)
        run = subprocess.run
        commands = []
        submitted = recorded.copy()
        submitted[3] = "another_filter"

        def simulate(argv, **kwargs):
            if argv[0] != str(runner):
                return run(argv, **kwargs)
            commands.append(tuple(argv[1:]))
            self.cargo_receipt(f"job-{len(commands)}", self.master, fingerprint, submitted, checkout=self.repo)
            kwargs["stdout"].write(f"test {case} ... ok\n".encode())
            return subprocess.CompletedProcess(argv, 0)

        def collect():
            return ensure_required_cargo_checks(config, self.repo, self.master, (args,), logs)

        with patch("factory.split_review_cargo.subprocess.run", side_effect=simulate):
            with self.assertRaisesRegex(ValueError, "unique source-matched receipt"):
                collect()
            logs.joinpath("job-1.log").write_text(f"test {case} ... ok\n")
            submitted = recorded
            results = collect()
            self.assertEqual(results[-1]["args"], recorded)
            self.assertEqual(results[-1]["tests"], [{"name": case, "status": "ok"}])
            self.assertEqual(collect(), results)
            self.assertEqual(commands, [args, args])

    def test_local_receipt_reuses_remote_runner_evidence_and_batches_missing_names(self):
        root = self.repo.parent
        runner = root / "cargo-client"
        log_dir = root / "retry-logs"
        log_dir.mkdir()
        (log_dir / "step-51.log").write_text("unfinished attempt\n")
        (log_dir / "resume.log").write_text("test module::resume ... ok\n")
        config = replace(self.cfg, cargo_runner=runner)
        caller = "cargo-offload-test-caller"
        fingerprint = _capture_fingerprint(self.repo)
        args = ["test", "-p", "compiler", "--lib"]
        self.cargo_receipt("resume", self.master, fingerprint,
                           ["test", "module::resume", "--", "--exact"])

        installed = root / "installed-runner"
        installed.write_text('#!/bin/sh\n[ "$1" = receipt ] || exit 1\n'
                             f'exec cat {shlex.quote(str(root))}/"$2-$3.json"\n')
        installed.chmod(0o700)
        hosts = config.cargo_offload_dir / "hosts-selected.json"
        hosts.write_text(json.dumps({
            "selected": {"address": "runner@example.invalid", "port": 2234, "host_key_alias": "verified-runner",
                         "known_hosts": str(root / "host-keys"), "runner": str(installed)},
            "other": {"address": "other@example.invalid", "runner": str(installed)},
        }))

        for job in ("prior", "outside-root", "wrong-args", "symlink", "wrong-id"):
            request = self.cargo_receipt(job, self.master, fingerprint, args, caller=caller)
            directory = root / "remote cache" / "jobs" / caller / job
            log = directory / "evidence.log"
            directory.mkdir(parents=True)
            content = "test module::one ... ok\n" if job == "prior" else "test module::two ... ok\n"
            if job == "symlink":
                log.symlink_to(log_dir / "resume.log")
            else:
                log.write_text(content)
            data = json.loads(request.read_text())
            data.update(host="selected", hosts_config=str(hosts))
            data["receipt"]["evidence"]["log"] = str(log)
            if job == "outside-root":
                wrong_log = root / "unrelated cache" / "jobs" / caller / job / "evidence.log"
                wrong_log.parent.mkdir(parents=True)
                wrong_log.write_text(content)
                data["receipt"]["evidence"]["log"] = str(wrong_log)
            if job == "wrong-id":
                data["job"] = "other"
            request.write_text(json.dumps(data))
            remote = data["receipt"]
            remote["evidence_path"] = str(directory)
            remote["evidence"]["log"] = str(log)
            if job == "wrong-args":
                remote["submission"]["args"] = ["test", "something_else"]
            (root / f"{caller}-{job}.json").write_text(json.dumps(remote))

        cases = ["module::one", "module::two", "module::three", "module::resume"]
        run = subprocess.run
        calls = []

        def simulate(argv, **kwargs):
            if argv[0] == "ssh":
                self.assertEqual(argv[:-1], [
                    "ssh", "-n", "-p", "2234", "-o", "BatchMode=yes", "-o", "ConnectTimeout=2",
                    "-o", "HostKeyAlias=verified-runner", "-o", f"UserKnownHostsFile={root / 'host-keys'}",
                    "-o", "StrictHostKeyChecking=yes", "--", "runner@example.invalid",
                ])
                return run(shlex.split(argv[-1]), **kwargs)
            if argv[0] == str(runner):
                calls.append(argv[1:])
                self.cargo_receipt("rest", self.master, fingerprint, argv[1:], checkout=self.repo)
                kwargs["stdout"].write(b"test module::two ... ok\ntest module::three ... ok\n")
                return subprocess.CompletedProcess(argv, 0)
            return run(argv, **kwargs)

        with patch("factory.split_review_cargo.subprocess.run", side_effect=simulate):
            first = ensure_required_cargo_checks(config, self.repo, self.master, (), log_dir, cases=cases)
            second = ensure_required_cargo_checks(config, self.repo, self.master, (), log_dir, cases=cases)
        self.assertEqual(first, second)
        self.assertEqual(calls, [["test", "-p", "compiler", "--lib", "--no-fail-fast", "--", "--test-threads=3", "--exact",
                                 "module::three", "module::two"]])
        self.assertEqual([result["job"] for result in first if result.get("tests")], ["prior", "rest", "resume"])
        self.assertEqual((log_dir / "step-51.log").read_text(), "unfinished attempt\n")
        self.assertEqual((log_dir / "resume.log").read_text(), "test module::resume ... ok\n")

    def test_cargo_failure_and_exit_zero_without_receipt_block_review(self):
        root = self.repo.parent
        runner = root / "pc-cargo.sh"
        cfg = replace(self.cfg, cargo_runner=runner)
        logs = root / "cargo-logs"
        for outcome, message in [(101, r"runner failed .*exit 101"), (0, "unique source-matched receipt")]:
            with self.subTest(outcome=outcome):
                runner.write_text(f"#!/bin/sh\necho runner-detail >&2\nexit {outcome}\n")
                runner.chmod(0o700)
                with self.assertRaisesRegex(ValueError, message):
                    ensure_required_cargo_checks(cfg, self.repo, self.master, (WORKSPACE_CHECK,), logs)
                self.assertEqual((logs / "step-1.log").read_text(), "runner-detail\n")

    def test_auto_split_caps_at_depth_one_and_allows_first_round_review_fix(self):
        child, *_ = recover_event_570(self.store)
        run = self.rejected_run(child, self.master)
        # Depth-1 child cannot auto-split further by default (max_split_depth=1).
        slices = [self.proposed_slice("nested-a", 2, 5_000), self.proposed_slice("nested-b", 2, 5_000)]
        res = run_retrospective_for_run(
            self.cfg, self.store, run,
            invoke=lambda *_a, **_kw: (self.split_response(slices), "codex", "terra"),
        )
        self.assertNotIn("created_slices", res)
        self.assertIn("Automatic split depth limit (1)", self.store.get_item(child).diagnosis_note)
        self.assertIsNone(get_split(self.store, child))

        # First-round review_reject on another slice allows item_fix even with >=2 cross-item pattern matches.
        sibling = recover_event_570(self.store)[1]
        for idx in range(2):
            with self.store._conn:
                self.store._conn.execute(
                    "INSERT INTO retrospectives(retro_id,run_id,item,round_number,failure_class,root_cause_class,"
                    "pattern_key,timeline_json,local_rationality,whys_json,recurrence_count,prior_retro_ids_json,"
                    "disposition,disposition_note,actions_json,synthesized_guidance_json,facilitator_pool,"
                    "facilitator_model,status,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (f"prior-{idx}", f"pr-{idx}", f"other-{idx}", 1, "review_reject:bug", "item_code",
                     "shared_key", '["t"]', "concrete local context", '["w1","w2","w3"]', idx, "[]",
                     "item_fix", "Fix concrete defect", '[{"category":"mitigation","owner":"worker","description":"fix defect"}]',
                     "[]", "codex", "astra", "concluded", 1.0 + idx),
                )
        self.store.record_run_start(
            run_id="sib-r1", item=sibling, worktree_slug=sibling, round_number=1,
            arm_key="standard:terra:high:codex", pid=124, pgid=124, base_sha=self.master,
        )
        self.dispatcher.complete_run("sib-r1", exit_code=1, head_sha=self.master, failure_signature="review_reject:bug")
        sib_run = self.store.get_run("sib-r1")
        fix_reply = json.dumps({
            "timeline": ["First-round review caught a local bug."],
            "local_rationality": "The worker missed a constructor privacy check in one module.",
            "whys": ["W1", "W2", "W3"],
            "root_cause_class": "item_code",
            "pattern_key": "shared_key",
            "disposition": "item_fix",
            "disposition_note": "Apply the concrete review finding directly in round 2.",
            "actions": [{"category": "mitigation", "owner": "worker", "description": "Tighten visibility in round 2."}],
        })
        sib_res = run_retrospective_for_run(
            self.cfg, self.store, sib_run,
            invoke=lambda *_a, **_kw: (fix_reply, "codex", "astra"),
        )
        self.assertEqual(sib_res["disposition"], "item_fix")

    def test_future_split_review_does_not_reserve_the_preferred_worker(self):
        cfg = replace(
            self.cfg,
            pools={"codex": PoolConfig("codex"), "agy": PoolConfig("agy")},
            reviewer_commands={"codex": ("unused",), "agy": ("unused",)},
            arms=(),
        )
        disp = Dispatcher(cfg, self.store)
        children = recover_event_570(self.store)
        first, second = children[0], children[1]
        self.store.record_run_start(
            run_id="r-first", item=first, worktree_slug=first, round_number=1,
            arm_key="standard:sol:high:codex", pool="codex", pid=125, pgid=125, base_sha=self.master,
        )
        self.store.finish_run_record("r-first", status="succeeded", exit_code=0, head_sha=self.master)
        row = replace(self.store.get_item(second), task_class="single_module_rust",
                      title="Update callers", spec_text="Apply settled change")
        self.assertEqual(disp.worker_choice(row, self.quotas).arm.pool, "agy")

    def test_split_review_falls_back_to_same_vendor_when_cross_vendor_exhausted(self):
        _, last, head = self.landed_review_fixture(files_per_slice=(1, 1, 1))
        self.store.update_item_state(last, status="landed", head_sha=head)
        # Only codex (the slice worker pool) has quota; agy is exhausted.
        self.store.set_flag("live_pool_quotas", json.dumps({
            "captured_at": time.time(),
            "pools": {
                "codex": {"pool_id": "codex", "remaining_pct": 80.0, "reserve_pct": 1.0,
                          "hours_until_reset": 5.0, "weekly_remaining_pct": 80.0},
                "agy": {"pool_id": "agy", "remaining_pct": 0.0, "reserve_pct": 5.0,
                        "hours_until_reset": 5.0, "weekly_remaining_pct": 0.0},
            },
        }))

        def reviewer(**kwargs):
            self.assertEqual(kwargs["selected"][0], "codex")
            schema = json.loads(kwargs["prompt_path"].read_text().rsplit("Return JSON with this schema: ", 1)[1])
            return "codex", "astra", "high", json.dumps({
                **schema, "verdict": "approve", "rejection_reason": "none",
                "notes": "Verified full split cleanly in a cold same-vendor fallback session.",
            })

        self.run_split_review(self.dispatcher, head, reviewer)
        review = json.loads(get_split(self.store, PARENT)["completion_review_json"])
        self.assertEqual(review["reviewer"], "codex:astra:high")
        self.assertEqual(review["verdict"], "approve")

    def test_full_spec_reads_headerless_patch_files_while_keeping_part_prompts_and_receipts(self):
        _, last, head = self.landed_review_fixture()
        self.store.update_item_state(last, status="landed", head_sha=head)
        _, expected_chunks = _patch_parts(self.repo, self.master, head)
        self.assertGreaterEqual(len(expected_chunks), 3)
        full_spec_checked = False

        def reviewer(**kwargs):
            nonlocal full_spec_checked
            prompt = kwargs["prompt_path"].read_text()
            schema = json.loads(prompt.rsplit("Return JSON with this schema: ", 1)[1])
            if kwargs["suffix"] == "_full-spec":
                full_spec_checked = True
                run_dir = kwargs["prompt_path"].parent
                listed_paths = json.loads(
                    re.search(r"Read the complete base-to-landed comparison in these patch files: (.*)", prompt)[1]
                )
                self.assertEqual(
                    listed_paths,
                    [str(run_dir / f"part-{n}.patch") for n in range(1, len(expected_chunks) + 1)],
                )
                for n, (offset, location, body) in enumerate(expected_chunks, 1):
                    patch_file = run_dir / f"part-{n}.patch"
                    md_file = run_dir / f"part-{n}.md"
                    self.assertTrue(patch_file.is_file())
                    self.assertTrue(md_file.is_file())
                    patch_text = patch_file.read_text()
                    md_text = md_file.read_text()
                    self.assertEqual(
                        patch_text,
                        f"# Raw patch part {n}/{len(expected_chunks)}, offset {offset}. "
                        f"Preceding file and hunk: {location}\n{body}\n",
                    )
                    self.assertNotIn("Untouched parent acceptance spec:", patch_text)
                    self.assertIn("Untouched parent acceptance spec:", md_text)
            return "agy", "reviewer", "high", json.dumps({
                **schema, "verdict": "approve", "rejection_reason": "none",
                "notes": "Verified full split across headerless patch files.",
            })

        self.run_split_review(self.dispatcher, head, reviewer)
        self.assertTrue(full_spec_checked)
        review = json.loads(get_split(self.store, PARENT)["completion_review_json"])
        self.assertEqual(len(review["parts"]), len(expected_chunks))
        validate_split_approval(
            self.store, self.cfg, PARENT, self.spec.spec_sha256,
            landed_chain(self.store, self.repo, PARENT), review, already_recorded=True,
        )

    def test_schedule_split_review_yields_while_deferred_self_repair_wakeup_is_pending(self):
        cfg = replace(self.cfg, reviewer_commands={"codex": ("unused",), "agy": ("unused",)})
        dispatcher = Dispatcher(cfg, self.store)
        _, last, head = self.landed_review_fixture(files_per_slice=(1, 1, 1))
        self.store.update_item_state(last, status="landed", head_sha=head)
        self.store.set_flag("last_duty_audit_at", "0")
        self.store.set_flag("last_duty_audit_json", json.dumps({
            "at": 100.0,
            "action": SELF_REPAIR_DEFERRED,
            "trigger": "retro_escalation",
        }))
        with patch("factory.split_review.launch_claimed_role", return_value=True) as launch:
            self.assertFalse(schedule_split_review(dispatcher, config_path=None, now=200.0))
            launch.assert_not_called()

        # Once the waking Duty audit records a non-deferred outcome, split review scheduling resumes.
        self.store.set_flag("last_duty_audit_json", json.dumps({
            "at": 210.0,
            "action": "factory_self_repair",
            "self_repair": {"status": "landed"},
        }))
        with patch("factory.split_review.launch_claimed_role", return_value=True) as launch:
            self.assertTrue(schedule_split_review(dispatcher, config_path=None, now=220.0))
            launch.assert_called_once()
