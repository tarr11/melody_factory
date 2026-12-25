"""Cold review timeouts on a large but untruncated, pinned worker diff."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import asdict, replace
import json
import os
from pathlib import Path
import subprocess
import tempfile
from threading import Barrier, Lock
import time
import unittest
from unittest.mock import patch

from factory.bandit import BanditRouter, ModelCardSpec, PoolQuotaSnapshot
from factory.config import FactoryConfig, PoolConfig
from factory.dispatcher import Dispatcher
from factory.pool_slots import NoPoolSlot, pool_counts, reserve_slot
from factory.reviewer import (
    MAX_REVIEW_DIFF_CHARS,
    REVIEW_PART_CHARS,
    _review_parts,
    can_resume_timeout_exhausted_review,
    review_completed_run,
    review_diff_sha256,
    sealed_review_spec_identity,
    select_cross_vendor_reviewer,
)
from factory.spec import validate_acceptance_spec
from factory.state import FactoryStore
from factory.steward import detect_steward_incidents
from factory.tests.chair_test import _init_repo, _spec_text
from factory.tests.multipart_review_resume_test import _start_run
from factory.tests.review_coverage_test import RECEIPT_RE, attest_patch
from factory.worker import poll_and_advance_runs, restore_timeout_exhausted_reviews, run_claimed_review


class ColdReviewTimeoutTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        repo, self.base, _ = _init_repo(root)
        for i in range(47):
            (repo / "docs" / f"section-{i}.md").write_text(f"Section {i}\n")
        git = ["git", "-C", str(repo)]
        subprocess.run([*git, "add", "docs"], check=True)
        subprocess.run([*git, "commit", "-qm", "Complete the document"], check=True)
        self.head = subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip()
        self.diff = subprocess.check_output([*git, "diff", "--no-renames", self.base, self.head], text=True)
        commands = {pool: ("fixture", pool, "{model}", "{prompt_path}", "{result_path}")
                    for pool in ("agy", "pi", "codex", "claude")}
        self.cfg = FactoryConfig(root / "state.db", root, root / "gaps", repo_root=repo,
            pools={p: PoolConfig(p, max_slots=1, disabled_models=("fable",)) for p in commands},
            reviewer_commands=commands)
        self.quotas = {p: PoolQuotaSnapshot(p, n, 4) for p, n in (("agy", 90), ("pi", 80), ("codex", 38))}
        self.store = FactoryStore(self.cfg.state_db_path)
        self.addCleanup(lambda: self.store.close())
        self.store.upsert_item("s1", "Architectural boundary", hold_landing=True)
        self.store.attach_spec(validate_acceptance_spec(_spec_text().replace("item: eng", "item: s1"), approved_by="Doug"))
        self.seal = sealed_review_spec_identity(self.store.get_item("s1"))
        _start_run(self.store, self.cfg, self.base)
        self.calls, self.paths, self.prompts = [], [], []
        self.responses = []
        self.real_run = subprocess.run
        cli = patch("factory.reviewer.subprocess.run", side_effect=self.launch)
        cli.start()
        self.addCleanup(cli.stop)

    def launch(self, argv, **kwargs):
        if argv[0] != "fixture":
            return self.real_run(argv, **kwargs)
        _, pool, model, prompt_file, result_file = argv
        prompt, result = Path(prompt_file).read_text(), Path(result_file)
        self.assertEqual(kwargs["timeout"], 900)
        self.assertNotIn(result, self.paths)
        self.assertFalse(result.exists())
        self.calls.append((pool, model))
        self.paths.append(result)
        self.prompts.append(prompt)
        response = self.responses.pop(0)
        reply = attest_patch(prompt, dict(verdict="approve", notes=response, split_recommendation="One contract."))
        if response == "timeout":
            partial = json.dumps(reply).encode()
            result.write_bytes(partial)
            raise subprocess.TimeoutExpired(argv, 900, output=partial)
        if response == "interrupted":
            raise SystemExit("detached review interrupted")
        if response == "late":
            self.paths[0].write_text(json.dumps(reply))
            return subprocess.CompletedProcess(argv, 0, b"", b"")
        if response == "no rationale":
            del reply["split_recommendation"]
        if response == "unattested":
            del reply["reviewed_patch"]
        if response == "part":
            reply["reviewed_part"] = RECEIPT_RE.search(prompt)[1]
        if response == "part missing receipt":
            pass
        if response == "part no rationale":
            reply["reviewed_part"] = RECEIPT_RE.search(prompt)[1]
            del reply["split_recommendation"]
        if response == "part reject":
            reply.update(
                verdict="reject",
                rejection_reason="bug",
                notes="Missed a caller",
                reviewed_part=RECEIPT_RE.search(prompt)[1],
            )
        if response == "reject":
            reply.update(verdict="reject", rejection_reason="bug", notes="Missed a caller")
        if response == "chair":
            self.assertIn("Missed a caller", prompt)
            reply = dict(upheld=[dict(finding="Missed a caller", directive="Update the caller")])
        return subprocess.CompletedProcess(argv, 0, json.dumps(reply).encode(), b"")

    def poll(self, now, **kwargs):
        return poll_and_advance_runs(Dispatcher(self.cfg, self.store), quotas=self.quotas, now=now, **kwargs)

    def restart(self):
        self.store.close()
        self.store = FactoryStore(self.cfg.state_db_path)

    def prior_timeout(self, run, now, *, role="diff_review", detail="error:TimeoutExpired"):
        self.store.record_role_arm_outcome(run_id=run, item=f"item-{run}", melody_class=role,
            pool="agy", model="carbon", effort="medium", succeeded=False, duration_sec=900,
            detail=detail, now=now)

    def pick(self, now, **kwargs):
        return select_cross_vendor_reviewer(self.cfg, "codex", quotas=self.quotas, level=3, now=now, **kwargs)

    def test_sparse_batches_1258_through_1260_keep_the_healthy_reviewer_first(self):
        self.quotas.pop("pi")
        # Twelve timeouts on nine runs. Use synthetic offsets so the old
        # rolling hour contains two runs at 1258, one at 1259 and only 1259 at 1260.
        for review in range(1251, 1258):
            end = (review - 1250) * 1800
            if review <= 1253:
                self.prior_timeout(str(review), end - 900)
            self.prior_timeout(str(review), end)
        last = 7 * 1800
        self.assertEqual(self.pick(last + 300)[:2], ("codex", "astra"))  # 1258
        for run, start, duration in (("1259", last + 2400, 157), ("1260", last + 4200, 181)):
            self.restart()
            self.assertEqual(self.pick(start)[:2], ("codex", "astra"), run)
            # Replay the original failure and fallback after checking the new choice.
            latest = start + 900
            self.prior_timeout(run, latest, detail="error:TimeoutExpired:" + "b" * 64)
            self.store.record_role_arm_outcome(run_id=run, item=f"item-{run}", melody_class="diff_review",
                pool="codex", model="astra", effort="high", succeeded=True, duration_sec=duration,
                detail="chair_upheld", now=latest + duration)
        self.assertEqual(self.pick(latest + 8 * 3600 - 1)[:2], ("codex", "astra"))
        self.assertEqual(self.pick(latest + 8 * 3600)[:2], ("agy", "carbon"))

    def test_one_probe_per_role_across_concurrent_selections_and_restart(self):
        self.quotas.pop("pi")
        for role in ("diff_review", "design_review"):
            self.prior_timeout("a", 10, role=role)
            self.prior_timeout("b", 20, role=role)
        ready = Barrier(8)

        def choose(_):
            ready.wait(timeout=10)
            return self.pick(3620)[:2]

        with ThreadPoolExecutor(max_workers=ready.parties) as executor:
            choices = list(executor.map(choose, range(ready.parties)))
        self.assertCountEqual(choices, [("agy", "carbon")] + [("codex", "astra")] * 7)
        self.restart()
        self.assertEqual(self.pick(3621)[:2], ("codex", "astra"))
        self.assertEqual(self.pick(3621, review_stage="design_review")[:2], ("agy", "carbon"))
        self.assertEqual(self.pick(3622, review_stage="design_review")[:2], ("codex", "astra"))
        self.assertEqual(self.pick(3622, tried={"codex:astra"})[:2], ("agy", "carbon"))
        # An abandoned claim expires. A published success ends the streak immediately.
        self.assertEqual(self.pick(3620 + 1199)[:2], ("codex", "astra"))
        self.responses = ["fresh"]
        self.assertEqual(self.poll(3620 + 1200)[0]["review_verdict"], "approve")
        self.assertEqual([pool for pool, _ in self.calls], ["agy"])
        self.restart()
        self.assertEqual(self.pick(4821)[:2], ("agy", "carbon"))
        self.assertEqual(self.pick(4822)[:2], ("agy", "carbon"))
        self.assertFalse(self.store.active_model_cooldowns(now=4822))

    def test_failed_probe_extends_cooldown_from_latest_timeout_across_sparse_runs(self):
        self.quotas.pop("pi")
        self.prior_timeout("a", 10)
        self.prior_timeout("b", 7210)
        self.assertEqual(self.pick(10809)[:2], ("codex", "astra"))
        self.responses = ["timeout", "fresh"]
        self.assertEqual(self.poll(10810)[0]["review_verdict"], "approve")
        self.assertEqual([pool for pool, _ in self.calls], ["agy", "codex"])
        self.restart()
        self.assertEqual(self.pick(10810 + 7199)[:2], ("codex", "astra"))
        self.assertEqual(self.pick(10810 + 7200)[:2], ("agy", "carbon"))

    def test_probe_contention_and_candidate_exclusions_do_not_spend_a_probe(self):
        self.quotas.pop("pi")
        self.prior_timeout("a", 10)
        self.prior_timeout("b", 20)
        self.assertEqual(self.pick(3620, tried={"agy:carbon"})[:2], ("codex", "astra"))
        with self.store._conn:
            self.store._conn.execute("BEGIN IMMEDIATE")
            self.assertEqual(self.pick(3621)[:2], ("codex", "astra"))
            self.assertEqual(self.pick(3621, tried={"codex:astra"})[:2], ("agy", "carbon"))
        self.assertEqual(self.pick(3622)[:2], ("agy", "carbon"))
        self.assertEqual(self.pick(3623)[:2], ("codex", "astra"))

    def test_repeated_timeouts_across_runs_precede_vendor_preference_after_restart(self):
        self.quotas.pop("pi")
        self.prior_timeout("a", 10)
        self.prior_timeout("b", 20, detail="error:TimeoutExpired:" + "b" * 64)
        self.restart()
        self.responses = ["unattested", "part"]
        self.assertEqual(self.poll(100)[0]["review_verdict"], "approve")
        self.assertEqual([pool for pool, _ in self.calls], ["codex", "codex"])
        review = self.store.landing_review(self.store.get_item("s1"))
        self.assertIn("approved all 1 raw patch parts", review["notes"])
        self.assertEqual((review["review_base_sha"], review["review_head_sha"]), (self.base, self.head))
        self.assertEqual(len(self.store.list_runs()), 1)

    def test_distinct_runs_expiry_and_role_and_route_isolation(self):
        self.quotas.pop("pi")
        pick = self.pick
        self.prior_timeout("a", 10)
        self.prior_timeout("a", 11, detail="error:TimeoutExpired:" + "a" * 64)
        self.prior_timeout("b", 12, role="review_chair")
        self.prior_timeout("c", 13, role="diagnosis", detail="steward_error:TimeoutExpired")
        self.prior_timeout("d", 14, detail="error:RuntimeError")
        self.assertEqual(pick(20)[:2], ("agy", "carbon"))
        self.prior_timeout("e", 30)
        self.assertEqual(pick(30)[:2], ("codex", "astra"))
        self.assertEqual(pick(30, review_stage="design_review")[:2], ("agy", "carbon"))
        self.assertEqual(pick(30, tried={"codex:astra"})[:2], ("agy", "carbon"))
        self.assertIsNone(pick(30, tried={"codex:astra", "agy:carbon"}))
        self.assertEqual(pick(3629)[:2], ("codex", "astra"))
        self.assertEqual(pick(3630)[:2], ("agy", "carbon"))
        self.quotas["pi"] = PoolQuotaSnapshot("pi", 80, 4)
        self.assertEqual(pick(30)[:2], ("pi", "carbon"))

    def test_after_alternative_times_out_chair_can_verify_a_fallback_finding(self):
        self.quotas.pop("pi")
        self.prior_timeout("a", 10)
        self.prior_timeout("b", 20)
        self.responses = ["timeout", "reject", "chair"]
        self.assertEqual(self.poll(100)[0]["review_verdict"], "reject")
        self.assertEqual([pool for pool, _ in self.calls], ["codex", "agy", "codex"])
        ruling, = self.store.list_chair_rulings(run_id="run")
        self.assertEqual(ruling["final_verdict"], "reject")
        self.assertIsNone(self.store.landing_review(self.store.get_item("s1")))
        self.assertEqual(select_cross_vendor_reviewer(
            self.cfg, "codex", quotas=self.quotas, level=3, now=110)[:2], ("agy", "carbon"))

    def test_only_the_published_dual_approval_clears_design_timeouts(self):
        self.quotas.pop("pi")
        self.prior_timeout("a", 10, role="design_review")
        self.prior_timeout("b", 20, role="design_review")
        decision = dict(run_id="design", item="design", stage="design_review", verdict="approve",
            rejection_reason="none", spec_sha256="s", diff_sha256="d", notes="Read the design",
            duration_sec=1, update_item_verdict=False)
        self.store.record_review(**decision, reviewer_pool="agy", reviewer_model="carbon", now=30)
        self.assertEqual(select_cross_vendor_reviewer(self.cfg, "codex", quotas=self.quotas,
            review_stage="design_review", now=35)[:2], ("codex", "astra"))
        self.store.record_review(**decision, reviewer_pool="codex+agy", reviewer_model="astra+carbon",
            review_base_sha=self.base, review_head_sha=self.head, now=40)
        self.assertEqual(select_cross_vendor_reviewer(self.cfg, "codex", quotas=self.quotas,
            review_stage="design_review", now=45)[:2], ("agy", "carbon"))

    def test_busy_alternative_allows_fallback_and_published_success_resets_history(self):
        self.quotas.pop("pi")
        self.prior_timeout("a", 10)
        self.prior_timeout("b", 20)
        self.responses = ["fresh"]
        with reserve_slot(self.cfg, "codex") as acquired:
            self.assertTrue(acquired)
            self.assertEqual(self.poll(100)[0]["review_verdict"], "approve")
        self.assertEqual(self.calls, [("agy", "gemini-4-carbon-high")])
        self.restart()
        self.prior_timeout("c", 110)
        self.assertEqual(select_cross_vendor_reviewer(
            self.cfg, "codex", quotas=self.quotas, level=3, now=120)[:2], ("agy", "carbon"))
        self.assertFalse(self.store.active_model_cooldowns(now=120))

    def test_fresh_same_vendor_fallback_reviews_the_exact_diff(self):
        # Both the second carbon card and a local alias on that CLI must be excluded.
        self.cfg = replace(self.cfg, arms=(),
            model_cards=(*self.cfg.model_cards, ModelCardSpec("pi", "alias", ("high",), 3)),
            model_cli_ids={"pi:alias": self.cfg.resolve_cli_model("carbon", "high", pool="pi")})
        self.responses = ["timeout", "fresh"]
        self.assertEqual(self.poll(100)[0]["state"], "ready_to_land")
        self.assertEqual(self.calls, [("agy", "gemini-4-carbon-high"), ("codex", "gpt-6.3-astra")])
        self.assertEqual(self.prompts[0], self.prompts[1])
        self.assertIn(self.diff, self.prompts[1])
        self.assertFalse(self.paths[0].exists())
        item = self.store.get_item("s1")
        self.assertEqual(sealed_review_spec_identity(item), self.seal)
        self.assertTrue(item.hold_landing)
        review = self.store.landing_review(item)
        self.assertEqual((review["review_base_sha"], review["review_head_sha"]), (self.base, self.head))
        self.assertEqual((review["reviewer_pool"], review["reviewer_model"]), ("codex", "astra"))
        self.assertIn("fresh", review["notes"])
        self.assertIn("One contract.", review["notes"])
        self.assertFalse(self.store.active_model_cooldowns())
        self.assertFalse(any(pool_counts(self.cfg).values()))

    def test_both_timeouts_survive_restart_and_backoff_before_detached_retry(self):
        self.quotas["claude"] = PoolQuotaSnapshot("claude", 60, 4)
        self.responses = ["timeout", "timeout", "fresh"]
        first = self.poll(100)[0]
        self.assertEqual([pool for pool, _ in self.calls], ["agy", "claude"])
        self.assertEqual((first["state"], first["retry_at"]), ("reviewing", 160))
        self.restart()
        errors = self.store._conn.execute(
            "SELECT pool,model FROM role_arm_outcomes WHERE run_id='run' AND succeeded=0 ORDER BY id")
        self.assertEqual(list(map(tuple, errors)), [("agy", "carbon"), ("claude", "opus")])
        self.assertFalse(self.store.list_reviews())
        self.assertEqual(self.store.get_run("run")["head_sha"], self.head)
        with patch("factory.worker._launch_review", return_value=True) as launch:
            self.assertEqual(self.poll(159, background_reviews=True)[0]["retry_at"], 160)
            launch.assert_not_called()
            self.poll(160, background_reviews=True)
            claim = launch.call_args.args[1]
        self.restart()
        self.store.set_flag("live_pool_quotas", json.dumps({p: asdict(q) for p, q in self.quotas.items()}))
        fd = os.open(claim.lock_path(self.cfg), os.O_CREAT | os.O_WRONLY)
        run_claimed_review(Dispatcher(self.cfg, self.store), claim, fd)
        self.assertEqual([pool for pool, _ in self.calls], ["agy", "claude", "codex"])
        self.assertEqual(self.store.get_item("s1").status, "ready_to_land")
        self.assertEqual(len(self.store.list_reviews()), 1)

    def test_timeout_is_durable_before_the_fallback_finishes(self):
        self.responses = ["timeout", "interrupted", "fresh"]
        with self.assertRaisesRegex(SystemExit, "interrupted"):
            self.poll(100)
        self.restart()
        self.assertFalse(self.store.list_reviews())
        self.assertEqual(self.poll(101)[0]["review_verdict"], "approve")
        self.assertEqual([pool for pool, _ in self.calls], ["agy", "codex", "codex"])

    def test_outstanding_handoff_uses_legacy_timeouts_only_for_this_run_and_role(self):
        with patch("factory.worker._launch_review", return_value=False):
            self.poll(100, background_reviews=True)
        for run, role, model in (("run", "diff_review", "carbon"), ("run", "diff_review", "carbon"),
                                 ("other", "diff_review", "astra"), ("run", "review_chair", "astra")):
            self.store.record_role_arm_outcome(run_id=run, item="s1", melody_class=role,
                pool="agy" if model == "carbon" else "codex", model=model, effort="high",
                succeeded=False, duration_sec=900, detail="error:TimeoutExpired")
        self.store.record_role_arm_outcome(run_id="run", item="s1", melody_class="diff_review",
            pool="codex", model="astra", effort="xhigh", succeeded=False, duration_sec=900,
            detail="error:TimeoutExpired:" + "0" * 64)
        self.restart()
        self.responses = ["fresh"]
        self.assertEqual(self.poll(101)[0]["review_verdict"], "approve")
        self.assertEqual(self.calls, [("codex", "gpt-6.3-astra")])

    def test_exhaustion_pauses_once_without_a_worker_or_a_verdict(self):
        self.quotas["codex"] = PoolQuotaSnapshot("codex", 0, 4)
        self.responses = ["timeout"]
        self.assertEqual(self.poll(100)[0]["retry_at"], 160)
        self.restart()
        self.assertEqual(self.poll(160)[0]["retry_at"], 280)
        self.assertEqual(self.poll(279)[0]["retry_at"], 280)
        self.assertEqual(self.poll(280)[0]["state"], "paused_diagnosis")
        self.assertFalse(self.poll(500))
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(len(self.store.list_runs()), 1)
        run, item = self.store.get_run("run"), self.store.get_item("s1")
        self.assertEqual((run["status"], run["head_sha"], run["failure_class"]),
                         ("reviewer_error", self.head, "review_timeout_exhausted"))
        self.assertEqual((item.status, item.round_count, item.consecutive_failures), ("paused_diagnosis", 4, 0))
        self.assertFalse(detect_steward_incidents(self.cfg, self.store))
        self.assertFalse(self.store.list_reviews())
        self.assertIsNone(item.review_verdict)
        events = [e for e in self.store.list_inbox_events() if "timeout" in e["summary"]]
        self.assertEqual(len(events), 1)
        self.assertIn(self.head, events[0]["summary"])

    def test_late_approval_and_missing_split_rationale_cannot_replace_a_verdict(self):
        self.responses = ["timeout", "late", "no rationale", "fresh"]
        self.assertEqual(self.poll(100)[0]["state"], "reviewing")
        self.assertFalse(self.store.list_reviews())
        self.restart()
        self.assertEqual(self.poll(160)[0]["state"], "reviewing")
        self.assertFalse(self.store.list_reviews())
        self.assertEqual(self.poll(280)[0]["review_verdict"], "approve")
        self.assertEqual([pool for pool, _ in self.calls], ["agy", "codex", "codex", "codex"])

    def test_fallback_rejection_still_goes_to_chair(self):
        self.responses = ["timeout", "reject", "chair"]
        self.assertEqual(self.poll(100)[0]["review_verdict"], "reject")
        ruling, = self.store.list_chair_rulings(run_id="run")
        self.assertEqual(ruling["final_verdict"], "reject")
        self.assertIsNone(self.store.landing_review(self.store.get_item("s1")))

    def test_fallback_without_patch_token_still_requires_part_coverage(self):
        self.responses = ["timeout", "unattested", "part"]
        self.assertEqual(self.poll(100)[0]["review_verdict"], "approve")
        self.assertEqual([pool for pool, _ in self.calls], ["agy", "codex", "codex"])
        self.assertIn(self.diff, self.prompts[-1])
        self.assertIn("approved all 1 raw patch parts", self.store.landing_review(self.store.get_item("s1"))["notes"])

    def grow_diff_above_part_limit(self):
        repo = self.cfg.repo_root
        git = ["git", "-C", str(repo)]
        subprocess.run([*git, "reset", "--hard", self.base], check=True)
        block = "".join(f"Section line {j}: architectural contract narrative detail.\n" for j in range(60))
        for i in range(47):
            (repo / "docs" / f"section-{i}.md").write_text(f"# Section {i}\n{block}")
        subprocess.run([*git, "add", "docs"], check=True)
        subprocess.run([*git, "commit", "-qm", "Expand the architectural sections"], check=True)
        self.head = subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip()
        self.diff = subprocess.check_output([*git, "diff", "--no-renames", self.base, self.head], text=True)
        self.assertGreater(len(self.diff), REVIEW_PART_CHARS * 2)

    def test_large_diff_single_pool_whole_patch_timeout_falls_back_to_multipart_review(self):
        self.grow_diff_above_part_limit()
        self.quotas.pop("pi")
        self.quotas["codex"] = PoolQuotaSnapshot("codex", 0, 4)
        # Whole-patch times out on sole active pool agy:carbon; fallback reviews 3 parts (including Part 1 reask
        # that still enforces split_recommendation on large_review).
        self.responses = ["timeout", "part no rationale"]
        first = self.poll(100)[0]
        self.assertEqual(first["state"], "reviewing")
        self.assertFalse(self.store.list_reviews(item="s1"))

        # Next pass skips whole-patch (carbon is already in timed_out_models) and runs Parts 1..3 directly.
        self.calls.clear()
        self.prompts.clear()
        self.responses = ["part missing receipt", "part", "part", "part"]
        outcome = self.poll(101)[0]
        self.assertEqual((outcome["state"], outcome["review_verdict"]), ("ready_to_land", "approve"))
        self.assertEqual([pool for pool, _ in self.calls], ["agy", "agy", "agy", "agy"])
        self.assertIn("split_recommendation", self.prompts[0])
        self.assertIn("split_recommendation", self.prompts[1])
        self.assertNotIn("split_recommendation", self.prompts[2])
        review = self.store.landing_review(self.store.get_item("s1"))
        self.assertEqual((review["reviewer_pool"], review["reviewer_model"]), ("agy", "carbon"))
        self.assertIn("Split recommendation: One contract.", review["notes"])
        self.assertIn("approved all 3 raw patch parts", review["notes"])
        spans = [
            s for s in self.store._conn.execute(
                "SELECT phase, detail FROM phase_spans WHERE run_id='run' AND phase='adversarial_review' ORDER BY id"
            ).fetchall()
        ]
        self.assertEqual(spans[-1]["detail"], "agy:carbon:approve:none")

    def test_large_diff_multipart_fallback_handles_chair_rejection_and_bounds_part_timeouts(self):
        self.grow_diff_above_part_limit()
        self.quotas.pop("pi")
        self.quotas["codex"] = PoolQuotaSnapshot("codex", 0, 4)
        # Whole-patch timeout -> Part 1 timeout still raises ColdReviewExhausted and bounds retries to 3 passes.
        self.responses = ["timeout", "timeout"]
        self.assertEqual(self.poll(100)[0]["retry_at"], 160)
        self.responses = ["timeout"]
        self.assertEqual(self.poll(160)[0]["retry_at"], 280)
        # On Pass 3, parts complete with a rejection and Chair upholds it on the single active pool.
        self.responses = ["part", "part reject", "part", "chair"]
        outcome = self.poll(280)[0]
        self.assertEqual((outcome["review_verdict"], outcome["rejection_reason"]), ("reject", "bug"))
        ruling, = self.store.list_chair_rulings(run_id="run")
        self.assertEqual((ruling["chair_pool"], ruling["final_verdict"]), ("agy", "reject"))

    def test_tick_reopens_timeout_exhausted_large_diff_and_resolves_plumbing_event(self):
        self.grow_diff_above_part_limit()
        # Exhaust 3 passes while all reviewer pools have 0% quota, parking in paused_diagnosis.
        self.quotas = {p: PoolQuotaSnapshot(p, 0, 4) for p in ("agy", "codex")}
        with patch("factory.worker._launch_review", return_value=False):
            self.poll(90, background_reviews=True)
        handoff = dict(self.store.review_handoff("run"))
        for now, expected_state in ((100, "reviewing"), (160, "reviewing"), (280, "paused_diagnosis")):
            self.store.record_role_arm_outcome(
                run_id="run", item="s1", melody_class="diff_review",
                pool="agy", model="carbon", effort="high", succeeded=False, duration_sec=900,
                detail="error:TimeoutExpired", now=now,
            )
            res = self.poll(now)[0]
            self.assertEqual(res["state"], expected_state)
        self.assertEqual(self.store.get_item("s1").status, "paused_diagnosis")
        self.assertFalse(
            can_resume_timeout_exhausted_review(
                self.cfg, self.store, None,
                run=self.store.get_run("run"), row=self.store.get_item("s1"), handoff=handoff,
                worktree_path=self.cfg.repo_root, quotas=self.quotas, now=300,
            )
        )
        # Restore only agy:carbon (the timed-out whole-patch model); large diff is now eligible via multipart fallback.
        self.quotas["agy"] = PoolQuotaSnapshot("agy", 55, 4)
        self.assertTrue(
            can_resume_timeout_exhausted_review(
                self.cfg, self.store, None,
                run=self.store.get_run("run"), row=self.store.get_item("s1"), handoff=handoff,
                worktree_path=self.cfg.repo_root, quotas=self.quotas, now=310,
            )
        )
        # Standalone poll_and_advance_runs remains unchanged and does not reopen paused_diagnosis items.
        self.assertFalse(self.poll(315))
        self.assertEqual(self.store.get_item("s1").status, "paused_diagnosis")

        # Dispatcher.tick atomically reopens the run, executes multipart review, and resolves the timeout inbox event.
        self.responses = ["part", "part", "part"]
        summary = Dispatcher(self.cfg, self.store).tick(quotas=self.quotas, host_overloaded=False, now=320)
        self.assertEqual(summary.reaped[0]["state"], "ready_to_land")
        item = self.store.get_item("s1")
        self.assertEqual((item.status, item.round_count, item.consecutive_failures, item.park_reason),
                         ("ready_to_land", 4, 0, None))
        reopen_spans = self.store._conn.execute(
            "SELECT detail FROM phase_spans WHERE run_id='run' AND phase='adversarial_review_reopened'"
        ).fetchall()
        self.assertEqual([r["detail"] for r in reopen_spans], ["capacity_restored"])
        timeout_events = [
            e for e in self.store.list_inbox_events()
            if e["summary"].startswith("Cold review incomplete after reviewer timeout")
        ]
        self.assertEqual(len(timeout_events), 1)
        self.assertEqual(timeout_events[0]["resolved"], 1)

    def test_small_diff_reopens_only_when_untried_reviewer_returns_and_caps_at_two_reopens(self):
        self.quotas.pop("pi")
        self.quotas["codex"] = PoolQuotaSnapshot("codex", 0, 4)
        self.responses = ["timeout"]
        self.assertEqual(self.poll(100)[0]["retry_at"], 160)
        self.assertEqual(self.poll(160)[0]["retry_at"], 280)
        self.assertEqual(self.poll(280)[0]["state"], "paused_diagnosis")

        # Small diff (<= REVIEW_PART_CHARS) stays paused while only the timed-out model has capacity.
        disp = Dispatcher(self.cfg, self.store)
        self.assertEqual(restore_timeout_exhausted_reviews(disp, quotas=self.quotas, now=300), [])
        self.assertEqual(self.store.get_item("s1").status, "paused_diagnosis")

        # Refilling untried codex capacity reopens once; if codex also times out and exhausts 3 passes,
        # _timeout_retries counts only post-reopen spans and re-parks cleanly.
        self.quotas["codex"] = PoolQuotaSnapshot("codex", 50, 4)
        self.responses = ["timeout"]
        first_reopen = disp.tick(quotas=self.quotas, host_overloaded=False, now=400)
        self.assertEqual((first_reopen.reaped[0]["state"], first_reopen.reaped[0]["retry_at"]), ("reviewing", 460))
        self.assertEqual(self.poll(460)[0]["retry_at"], 580)
        self.assertEqual(self.poll(580)[0]["state"], "paused_diagnosis")

        # Refilling claude allows the 2nd reopen; a 3rd reopen is refused once 2 reopen spans exist.
        self.quotas["claude"] = PoolQuotaSnapshot("claude", 60, 4)
        self.responses = ["timeout"]
        second_reopen = disp.tick(quotas=self.quotas, host_overloaded=False, now=700)
        self.assertEqual((second_reopen.reaped[0]["state"], second_reopen.reaped[0]["retry_at"]), ("reviewing", 760))
        self.assertEqual(self.poll(760)[0]["retry_at"], 880)
        self.assertEqual(self.poll(880)[0]["state"], "paused_diagnosis")

        self.quotas["pi"] = PoolQuotaSnapshot("pi", 80, 4)
        self.assertEqual(restore_timeout_exhausted_reviews(disp, quotas=self.quotas, now=1000), [])
        self.assertEqual(self.store.get_item("s1").status, "paused_diagnosis")
        reopen_count = self.store._conn.execute(
            "SELECT COUNT(*) FROM phase_spans WHERE run_id='run' AND phase='adversarial_review_reopened'"
        ).fetchone()[0]
        self.assertEqual(reopen_count, 2)

    def grow_diff_above_overview_truncation_limit(self) -> str:
        repo = self.cfg.repo_root
        git = ["git", "-C", str(repo)]
        subprocess.run([*git, "reset", "--hard", self.base], check=True)
        sentinel = "Tail contract sentinel beyond overview truncation window."
        block = "".join(
            f"Section line {j}: extended architectural invariant and caller contract narrative.\n"
            for j in range(115)
        )
        for i in range(50):
            tail = f"{sentinel}\n" if i == 49 else ""
            (repo / "docs" / f"section-{i:02d}.md").write_text(f"# Section {i}\n{block}{tail}")
        subprocess.run([*git, "add", "docs"], check=True)
        subprocess.run([*git, "commit", "-qm", "Expand architectural sections past overview cap"], check=True)
        self.head = subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip()
        self.diff = subprocess.check_output([*git, "diff", "--no-renames", self.base, self.head], text=True)
        self.assertGreater(len(self.diff), MAX_REVIEW_DIFF_CHARS + 15_000)
        return sentinel

    def test_truncated_diff_above_max_review_chars_falls_back_to_lossless_multipart_review(self):
        sentinel = self.grow_diff_above_overview_truncation_limit()
        part_count = len(list(_review_parts(self.diff, REVIEW_PART_CHARS)))
        self.assertGreaterEqual(part_count, 7)
        self.quotas.pop("pi")
        self.quotas["codex"] = PoolQuotaSnapshot("codex", 0, 4)

        # Single active pool times out on the >400k overview prompt and falls back in the same pass
        # to lossless <=64k multipart review instead of looping on the truncated overview prompt.
        self.responses = ["timeout", *(["part"] * part_count)]
        outcome = self.poll(100)[0]
        self.assertEqual((outcome["state"], outcome["review_verdict"]), ("ready_to_land", "approve"))
        self.assertEqual(len(self.calls), 1 + part_count)
        self.assertNotIn(sentinel, self.prompts[0])
        self.assertNotIn("reviewed_patch", self.prompts[0])
        self.assertIn(sentinel, self.prompts[-1])
        for idx, part_prompt in enumerate(self.prompts[1:], 1):
            self.assertTrue(
                part_prompt.startswith(f"[MULTIPART SUB-STAGE: Raw patch part {idx} of {part_count}, offset "),
                part_prompt[:140],
            )
            self.assertIn(f"\nRaw patch part {idx}, character offset ", part_prompt)
        self.assertIn("split_recommendation", self.prompts[1])
        self.assertNotIn("split_recommendation", self.prompts[2])
        timeout_rows = self.store._conn.execute(
            "SELECT detail FROM role_arm_outcomes WHERE run_id='run' AND succeeded=0"
        ).fetchall()
        self.assertEqual(len(timeout_rows), 1)
        self.assertRegex(timeout_rows[0]["detail"], r"^error:TimeoutExpired:[0-9a-f]{64}$")
        review = self.store.landing_review(self.store.get_item("s1"))
        self.assertIn("Split recommendation: One contract.", review["notes"])
        self.assertIn(f"approved all {part_count} raw patch parts", review["notes"])

    def test_truncated_diff_preserves_overview_plus_parts_when_untried_reviewer_succeeds(self):
        sentinel = self.grow_diff_above_overview_truncation_limit()
        part_count = len(list(_review_parts(self.diff, REVIEW_PART_CHARS)))
        self.quotas.pop("pi")

        # When a second untried reviewer has capacity, overview fails over to it first and preserves
        # existing overview + lossless parts coverage.
        self.responses = ["timeout", "fresh", *(["part"] * part_count)]
        outcome = self.poll(100)[0]
        self.assertEqual((outcome["state"], outcome["review_verdict"]), ("ready_to_land", "approve"))
        self.assertEqual([pool for pool, _ in self.calls], ["agy", *(["codex"] * (1 + part_count))])
        self.assertIn(sentinel, self.prompts[-1])
        coverage_rows = self.store._conn.execute(
            "SELECT COUNT(*) FROM reviews WHERE run_id='run' AND stage='diff_review_coverage'"
        ).fetchone()[0]
        self.assertEqual(coverage_rows, 1 + part_count)

    def test_pool_saturation_raises_no_pool_slot_without_burning_timeout_passes_or_penalizing_router(self):
        self.grow_diff_above_part_limit()
        self.quotas.pop("pi")
        self.quotas["codex"] = PoolQuotaSnapshot("codex", 0, 4)

        # ignore_saturation sees eligible capacity without claiming a role timeout probe.
        self.prior_timeout("p1", 10)
        self.prior_timeout("p2", 20)
        with reserve_slot(self.cfg, "agy") as acquired:
            self.assertTrue(acquired)
            self.assertIsNone(self.pick(3620))
            self.assertEqual(self.pick(3620, ignore_saturation=True)[:2], ("agy", "carbon"))
            self.assertEqual(self.store.get_flag("role_timeout_probe:diff_review:agy:carbon", ""), "")

            # Saturated pool before any timeout on this run stays reviewing with zero arm errors.
            first_sat = self.poll(3625)[0]
            self.assertEqual(first_sat["state"], "reviewing")
            self.assertNotIn("retry_at", first_sat)
            self.assertIn("busy", first_sat["reviewer_error"])
        self.assertEqual(
            self.store._conn.execute("SELECT COUNT(*) FROM role_arm_outcomes WHERE run_id='run'").fetchone()[0],
            0,
        )

        # Pass 1 times out on overview and blocks on missing part receipt so carbon is in timed_out_models.
        self.responses = ["timeout", "part missing receipt", "part missing receipt", "part", "part"]
        after_overview = self.poll(3700)[0]
        self.assertEqual(after_overview["state"], "reviewing")
        outcomes_after_timeout = self.store._conn.execute(
            "SELECT COUNT(*) FROM role_arm_outcomes WHERE run_id='run'"
        ).fetchone()[0]
        self.assertEqual(outcomes_after_timeout, 1)

        # Four consecutive slot-saturated ticks (> 3 timeout passes) must raise NoPoolSlot every time,
        # never recording role_arm_outcomes errors, never burning timeout passes, and never parking.
        with reserve_slot(self.cfg, "agy") as acquired:
            self.assertTrue(acquired)
            for tick_ts in (3705, 3710, 3715, 3720):
                sat = self.poll(tick_ts)[0]
                self.assertEqual(sat["state"], "reviewing")
                self.assertNotIn("retry_at", sat)
                self.assertIn("busy", sat["reviewer_error"])
                self.assertEqual(self.store.get_run("run")["status"], "running")
                self.assertNotEqual(self.store.get_item("s1").status, "paused_diagnosis")

            # Also verify _invoke_tracked_reviewer never converts a late slot-race NoPoolSlot into
            # ColdReviewExhausted or a bandit/role_arm_outcomes failure.
            router = BanditRouter(self.cfg.arms)
            agy_route = ("agy", "carbon", "gemini-4-carbon-high", "high", self.cfg.reviewer_commands["agy"])
            with patch.object(router, "record_outcome") as record_router, patch(
                "factory.reviewer.select_cross_vendor_reviewer",
                side_effect=[agy_route, None],
            ):
                with self.assertRaises(NoPoolSlot):
                    review_completed_run(
                        config=self.cfg,
                        store=self.store,
                        run_id="run",
                        item=self.store.get_item("s1"),
                        base_sha=self.base,
                        head_sha=self.head,
                        worktree_path=self.cfg.repo_root,
                        worker_pool="codex",
                        router=router,
                        quotas=self.quotas,
                        now=3722,
                    )
                record_router.assert_not_called()

        self.assertEqual(
            self.store._conn.execute("SELECT COUNT(*) FROM role_arm_outcomes WHERE run_id='run'").fetchone()[0],
            outcomes_after_timeout,
        )
        exhausted_spans = self.store._conn.execute(
            """SELECT COUNT(*) FROM phase_spans
               WHERE run_id='run' AND phase='adversarial_review'
                 AND detail='reviewer_error:review_timeout_exhausted'"""
        ).fetchone()[0]
        self.assertEqual(exhausted_spans, 0)

        # Once the pool slot opens, the pending part completes cleanly and lands.
        self.responses = ["part"]
        final = self.poll(3730)[0]
        self.assertEqual((final["state"], final["review_verdict"]), ("ready_to_land", "approve"))

    def test_zero_cli_reopens_do_not_consume_reopen_cap_and_reopens_bound_to_free_slots(self):
        self.quotas.pop("pi")
        self.quotas["codex"] = PoolQuotaSnapshot("codex", 0, 4)
        self.responses = ["timeout"]
        self.assertEqual(self.poll(100)[0]["retry_at"], 160)
        self.assertEqual(self.poll(160)[0]["retry_at"], 280)
        self.assertEqual(self.poll(280)[0]["state"], "paused_diagnosis")

        # Two historical 0-CLI reopen spans (no role_arm_outcomes after started_at) must not consume
        # MAX_TIMEOUT_REVIEW_REOPENS=2.
        for empty_ts in (300, 340):
            self.store.record_phase_span(
                run_id="run",
                item="s1",
                phase="adversarial_review_reopened",
                started_at=empty_ts,
                ended_at=empty_ts,
                detail="capacity_restored",
            )
        disp = Dispatcher(self.cfg, self.store)
        self.quotas["codex"] = PoolQuotaSnapshot("codex", 50, 4)
        self.responses = ["timeout"]
        first_real = disp.tick(quotas=self.quotas, host_overloaded=False, now=400)
        self.assertEqual((first_real.reaped[0]["state"], first_real.reaped[0]["retry_at"]), ("reviewing", 460))
        self.assertEqual(self.poll(460)[0]["retry_at"], 580)
        self.assertEqual(self.poll(580)[0]["state"], "paused_diagnosis")

        self.quotas["claude"] = PoolQuotaSnapshot("claude", 60, 4)
        self.responses = ["timeout"]
        second_real = disp.tick(quotas=self.quotas, host_overloaded=False, now=700)
        self.assertEqual((second_real.reaped[0]["state"], second_real.reaped[0]["retry_at"]), ("reviewing", 760))
        self.assertEqual(self.poll(760)[0]["retry_at"], 880)
        self.assertEqual(self.poll(880)[0]["state"], "paused_diagnosis")

        # Third real CLI-backed reopen is still capped once 2 CLI-backed reopens have executed.
        self.quotas["pi"] = PoolQuotaSnapshot("pi", 80, 4)
        self.assertEqual(restore_timeout_exhausted_reviews(disp, quotas=self.quotas, now=1000), [])

        # Verify per-tick reopen count is bounded to available free slots across eligible review pools.
        self.grow_diff_above_part_limit()
        multi_cfg = replace(
            self.cfg,
            pools={p: PoolConfig(p, max_slots=2, disabled_models=("fable",)) for p in self.cfg.pools},
        )
        single_pool_quotas = {"agy": PoolQuotaSnapshot("agy", 70, 4), "codex": PoolQuotaSnapshot("codex", 0, 4)}
        root = multi_cfg.worktrees_root
        diff_sha = review_diff_sha256(multi_cfg.repo_root, self.base, self.head)
        for idx, tier in ((1, 1), (2, 2), (3, 3)):
            cid = f"cand-{idx}"
            slug = f"wt-cand-{idx}"
            wt = root / slug
            subprocess.run(
                ["git", "-C", str(multi_cfg.repo_root), "worktree", "add", "-q", "-b", f"factory/{slug}", str(wt), self.head],
                check=True,
            )
            self.store.upsert_item(cid, f"Candidate {idx}", tier=tier, hold_landing=True)
            self.store.attach_spec(
                validate_acceptance_spec(_spec_text().replace("item: eng", f"item: {cid}"), approved_by="Doug")
            )
            row = self.store.get_item(cid)
            run_id = f"run-{cid}"
            self.store.record_run_start(
                run_id=run_id, item=cid, worktree_slug=slug, stage="build", round_number=1,
                arm_key="standard:terra:high:codex", pool="codex", pid=999999, pgid=999999,
                proc_start_ticks=1, base_sha=self.base,
            )
            run_dir = multi_cfg.effective_runs_dir / run_id
            run_dir.mkdir(parents=True, exist_ok=True)
            (run_dir / "exit.json").write_text('{"exit_code": 0}')
            self.store.record_review_handoff(
                run_id,
                head_sha=self.head,
                quota_delta_pct=0.0,
                input_tokens=0,
                cached_tokens=0,
                cache_write_tokens=0,
                output_tokens=0,
                est_cost_usd=0.0,
                now=1100 + idx,
            )
            self.store.bind_review_range_tx(
                run_id,
                dispatch_base_sha=self.base,
                base_sha=self.base,
                head_sha=self.head,
                branch_ref=f"refs/heads/factory/{slug}",
                spec_identity=sealed_review_spec_identity(row),
                diff_sha256=diff_sha,
            )
            self.store.record_role_arm_outcome(
                run_id=run_id, item=cid, melody_class="diff_review", pool="agy", model="carbon",
                effort="high", succeeded=False, duration_sec=900, detail="error:TimeoutExpired", now=1100 + idx,
            )
            self.store.finish_run_record(
                run_id, status="reviewer_error", exit_code=-2, head_sha=self.head,
                failure_class="review_timeout_exhausted", now=1110 + idx,
            )
            self.store.update_item_state(
                cid,
                status="paused_diagnosis",
                round_count=1,
                park_reason="[Factory Plumbing] Cold review incomplete after reviewer timeout on pinned head",
                now=1110 + idx,
            )

        multi_disp = Dispatcher(multi_cfg, self.store)
        with ExitStack() as stack:
            s_a = stack.enter_context(reserve_slot(multi_cfg, "agy"))
            s_b = stack.enter_context(reserve_slot(multi_cfg, "agy"))
            self.assertTrue(s_a and s_b)
            self.assertEqual(restore_timeout_exhausted_reviews(multi_disp, quotas=single_pool_quotas, now=1200), [])

        with reserve_slot(multi_cfg, "agy") as held_one:
            self.assertTrue(held_one)
            # Only 1 of 2 agy slots is free -> only highest-priority cand-1 is reopened in this tick.
            self.assertEqual(
                restore_timeout_exhausted_reviews(multi_disp, quotas=single_pool_quotas, now=1210),
                ["cand-1"],
            )
        self.assertEqual(self.store.get_item("cand-2").status, "paused_diagnosis")
        self.assertEqual(self.store.get_item("cand-3").status, "paused_diagnosis")

    def test_single_pool_multipart_batch_size_caps_at_two_and_leaves_slot_headroom(self):
        repo = self.cfg.repo_root
        git = ["git", "-C", str(repo)]
        subprocess.run([*git, "reset", "--hard", self.base], check=True)
        block = "".join(f"Line {j}: bounded concurrency multipart review fixture.\n" for j in range(110))
        for i in range(52):
            (repo / "docs" / f"part-cap-{i:02d}.md").write_text(f"# Part Cap {i}\n{block}")
        subprocess.run([*git, "add", "docs"], check=True)
        subprocess.run([*git, "commit", "-qm", "Create five-part diff"], check=True)
        self.head = subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip()
        self.diff = subprocess.check_output([*git, "diff", "--no-renames", self.base, self.head], text=True)
        part_count = len(list(_review_parts(self.diff, REVIEW_PART_CHARS)))
        self.assertGreaterEqual(part_count, 5)

        self.cfg = replace(
            self.cfg,
            pools={p: PoolConfig(p, max_slots=6, disabled_models=("fable",)) for p in self.cfg.pools},
        )
        self.quotas.pop("pi")
        self.quotas["codex"] = PoolQuotaSnapshot("codex", 0, 4)

        lock = Lock()
        in_flight = 0
        peak_in_flight = 0
        peak_slots = 0
        base_launch = self.launch

        def tracked_launch(argv, **kwargs):
            nonlocal in_flight, peak_in_flight, peak_slots
            if argv[0] != "fixture":
                return base_launch(argv, **kwargs)
            with lock:
                in_flight += 1
                peak_in_flight = max(peak_in_flight, in_flight)
                peak_slots = max(peak_slots, pool_counts(self.cfg)["agy"])
            try:
                time.sleep(0.03)
                return base_launch(argv, **kwargs)
            finally:
                with lock:
                    in_flight -= 1

        with patch("factory.reviewer.subprocess.run", side_effect=tracked_launch):
            # 0 pre-held slots on 6-slot single active pool -> free=6 -> batch_size=max(1, min(2, 5))=2.
            self.responses = ["timeout", *(["part"] * part_count)]
            outcome = self.poll(100)[0]
            self.assertEqual((outcome["state"], outcome["review_verdict"]), ("ready_to_land", "approve"))
            self.assertEqual(peak_in_flight, 2)
            self.assertEqual(peak_slots, 2)

            # With 4 of 6 slots already busy (free=2) -> batch_size=max(1, min(2, 1))=1, leaving 1 slot free.
            peak_in_flight = 0
            peak_slots = 0
            wt2 = self.cfg.worktrees_root / "repo-2"
            subprocess.run(
                ["git", "-C", str(repo), "worktree", "add", "-q", "-b", "factory/repo-2", str(wt2), self.head],
                check=True,
            )
            self.store.upsert_item("s2", "Second candidate", hold_landing=True)
            self.store.attach_spec(
                validate_acceptance_spec(_spec_text().replace("item: eng", "item: s2"), approved_by="Doug")
            )
            self.store.record_run_start(
                run_id="run-2", item="s2", worktree_slug="repo-2", stage="build", round_number=1,
                arm_key="standard:terra:high:codex", pool="codex", pid=999999, pgid=999999,
                proc_start_ticks=1, base_sha=self.base,
            )
            self.store.acquire_worktree_lock(
                worktree_slug="repo-2", item="s2", run_id="run-2", pid=999999, pgid=999999, proc_start_ticks=1,
            )
            run2_dir = self.cfg.effective_runs_dir / "run-2"
            run2_dir.mkdir(parents=True, exist_ok=True)
            (run2_dir / "exit.json").write_text('{"exit_code": 0}')
            self.store.record_role_arm_outcome(
                run_id="run-2", item="s2", melody_class="diff_review", pool="agy", model="carbon",
                effort="high", succeeded=False, duration_sec=900, detail="error:TimeoutExpired", now=150,
            )
            self.responses = ["part"] * part_count
            with ExitStack() as stack:
                for _ in range(4):
                    self.assertTrue(stack.enter_context(reserve_slot(self.cfg, "agy")))
                second = self.poll(200)[0]
                self.assertEqual((second["state"], second["review_verdict"]), ("ready_to_land", "approve"))
                self.assertEqual(peak_in_flight, 1)
                self.assertEqual(peak_slots, 5)
