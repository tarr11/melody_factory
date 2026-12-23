"""Cold review timeouts on a large but untruncated, pinned worker diff."""

from dataclasses import asdict, replace
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from factory.bandit import ModelCardSpec, PoolQuotaSnapshot
from factory.config import FactoryConfig, PoolConfig
from factory.dispatcher import Dispatcher
from factory.pool_slots import pool_counts
from factory.reviewer import sealed_review_spec_identity
from factory.spec import validate_acceptance_spec
from factory.state import FactoryStore
from factory.steward import detect_steward_incidents
from factory.tests.chair_test import _init_repo, _spec_text
from factory.tests.multipart_review_resume_test import _start_run
from factory.tests.review_coverage_test import RECEIPT_RE, attest_patch
from factory.worker import poll_and_advance_runs, run_claimed_review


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
