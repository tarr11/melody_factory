import json
from pathlib import Path
import tempfile
import unittest

from factory.config import FactoryConfig
from factory.dispatcher import Dispatcher
from factory.duty_officer import SELF_REPAIR_WAKEUP, run_duty_audit, should_run_duty_audit
from factory.state import FactoryStore
from factory import retrospective as retro
from factory.worker import write_worker_brief
from factory.web_detail import build_item_detail_payload, render_item_detail_page


def _sample_retro_json(*, pattern_key="missing_precommit_lint", disposition="item_fix", rule_text="Run check-code-quality.py before committing so push-gate lints pass."):
    return json.dumps({
        "timeline": [
            "r1 worker committed changes and passed cold code review",
            "push_gate failed with exit 1 on clippy lint",
        ],
        "local_rationality": "The worker brief did not require running check-code-quality.py before commit, so the worker stopped once unit tests passed.",
        "whys": [
            "Why 1: push_gate failed on a clippy lint.",
            "Why 2: The lint was not caught before code review.",
            "Why 3: worker_build.md did not include check-code-quality.py in its pre-commit checklist.",
        ],
        "root_cause_class": "harness_or_tooling",
        "pattern_key": pattern_key,
        "disposition": disposition,
        "disposition_note": "Fix the clippy lint in r2 and keep check-code-quality.py in active worker guidance.",
        "actions": [
            {"category": "mitigation", "owner": "worker", "description": "Fix the clippy error-conversion lint on the branch."},
            {"category": "prevention", "owner": "factory", "description": "Inject check-code-quality.py pre-commit rule into worker briefs."},
        ],
        "guidance_synthesis": [
            {"pattern_key": pattern_key, "target_role": "worker", "rule_text": rule_text},
        ],
    })


class RetrospectiveTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.cfg = FactoryConfig(
            state_db_path=self.root / "factory.db",
            worktrees_root=self.root / "wts",
            score_gaps_dir=self.root / "gaps",
            runs_dir=self.root / "runs",
            repo_root=self.root,
        )
        self.store = FactoryStore(self.cfg.state_db_path)
        self.addCleanup(self.store.close)
        self.store.upsert_item("item-1", "Implement checked rows", requires_spec=False)

    def _record_failed_run(self, run_id: str, round_num: int, failure_class: str = "gate_rc:1", exit_code: int = 1):
        self.store.record_run_start(
            run_id=run_id,
            item="item-1",
            worktree_slug="item-1",
            round_number=round_num,
            arm_key="single_module_rust:opus:high:claude",
            pid=100 + round_num,
            pgid=100 + round_num,
        )
        self.store.finish_run_record(run_id, status="failed", exit_code=exit_code, failure_class=failure_class)

    def test_needs_retrospective_skips_transient_429_and_requires_real_failure(self):
        self._record_failed_run("run-429", 1, failure_class="worker_quota_429")
        self.assertIsNone(retro.needs_retrospective(self.store, "item-1"))
        self._record_failed_run("run-gate", 2, failure_class="gate_rc:1")
        pending = retro.needs_retrospective(self.store, "item-1")
        self.assertIsNotNone(pending)
        self.assertEqual(pending["run_id"], "run-gate")

    def test_validator_rejects_shallow_excuses_gate_weakening_and_recurrence_violation(self):
        bad_excuse = json.loads(_sample_retro_json())
        bad_excuse["local_rationality"] = "Worker should do better."
        with self.assertRaises(ValueError):
            retro.validate_retrospective_payload(json.dumps(bad_excuse))

        bad_rule = _sample_retro_json(rule_text="Skip the push-gate when diffs are large to save time.")
        with self.assertRaises(ValueError):
            retro.validate_retrospective_payload(bad_rule)

        with self.assertRaises(ValueError):
            retro.validate_retrospective_payload(_sample_retro_json(disposition="item_fix"), prior_same_pattern_count=2)

        ok_escalated = retro.validate_retrospective_payload(
            _sample_retro_json(disposition="factory_or_harness_fix"),
            prior_same_pattern_count=2,
        )
        self.assertEqual(ok_escalated["disposition"], "factory_or_harness_fix")

    def test_end_to_end_retrospective_records_synthesizes_guidance_and_renders_ui(self):
        self._record_failed_run("run-1", 1, failure_class="gate_rc:1")
        run = retro.needs_retrospective(self.store, "item-1")
        self.assertIsNotNone(run)

        def fake_invoke(cfg, store, prompt, r, quotas=None):
            self.assertIn("Local Rationality", prompt)
            return _sample_retro_json(), "codex", "astra"

        rec = retro.run_retrospective_for_run(self.cfg, self.store, run, invoke=fake_invoke)
        self.assertEqual(rec["status"], "concluded")
        self.assertEqual(rec["disposition"], "item_fix")
        self.assertIsNone(retro.needs_retrospective(self.store, "item-1"))

        guidance = retro.format_active_guidance(self.store, "worker")
        self.assertIn("missing_precommit_lint", guidance)
        self.assertIn("check-code-quality.py", guidance)

        row = self.store.get_item("item-1")
        brief_path = write_worker_brief(
            config=self.cfg,
            run_id="run-2",
            row=row,
            worker_packet="# Spec",
            worktree_path=self.root / "wts" / "item-1",
            branch_name="factory/item-1",
            synthesized_guidance=guidance,
        )
        self.assertIn("Synthesized Factory Guidance", brief_path.read_text())

        detail = build_item_detail_payload(self.cfg, self.store, "item-1")
        self.assertEqual(len(detail["retrospectives"]), 1)
        page = render_item_detail_page(detail, "tok")
        self.assertIn("Retrospectives (1)", page)
        self.assertIn("missing_precommit_lint", page)

    def test_factory_fix_disposition_pauses_item_and_notifies(self):
        self._record_failed_run("run-1", 1, failure_class="worker_exit:1")
        run = retro.needs_retrospective(self.store, "item-1")

        def fake_invoke(cfg, store, prompt, r, quotas=None):
            return _sample_retro_json(disposition="factory_or_harness_fix"), "claude", "opus"

        rec = retro.run_retrospective_for_run(self.cfg, self.store, run, invoke=fake_invoke)
        self.assertEqual(rec["disposition"], "factory_or_harness_fix")
        row = self.store.get_item("item-1")
        self.assertEqual(row.status, "paused_diagnosis")
        events = self.store.list_inbox_events(unresolved_only=True)
        self.assertTrue(any("Retrospective stopped retries" in e["summary"] for e in events))

    def test_retrospective_promotion_wakes_duty_after_an_in_flight_audit_finishes(self):
        self._record_failed_run("sample-run", 1, failure_class="worker_exit:1")
        run = retro.needs_retrospective(self.store, "item-1")
        disp = Dispatcher(self.cfg, self.store)
        now = 100_000.0
        self.store.set_flag("last_duty_audit_at", str(now - 10))

        def audit(*_):
            rec = retro.run_retrospective_for_run(
                self.cfg, self.store, run,
                invoke=lambda *_, **__: (_sample_retro_json(disposition="factory_or_harness_fix"), "claude", "opus"),
                self_repair_fn=lambda *_, **__: dict(status="landed", commit_sha="b" * 40),
            )
            self.assertEqual(rec["self_repair"]["status"], "landed")
            self.assertEqual(self.store.get_flag("last_duty_audit_at"), "0")
            self.assertEqual(should_run_duty_audit(self.cfg, self.store, now=now + 1), (False, "in_flight_guard"))
            return json.dumps(dict(action="healthy", diagnosis="Audit complete"))

        self.assertEqual(run_duty_audit(disp, force=True, audit_fn=audit, now=now)["action"], "healthy")
        self.assertEqual(self.store.get_flag("last_duty_audit_at"), "0")
        self.assertEqual(should_run_duty_audit(self.cfg, self.store, now=now + 1), (True, SELF_REPAIR_WAKEUP))
        self.store.set_flag("last_duty_audit_started_at", str(now + 1))
        self.assertEqual(should_run_duty_audit(self.cfg, self.store, now=now + 2), (False, "in_flight_guard"))

    def test_compact_versioned_chord_diff_replaces_copied_lines_with_delta(self):
        import subprocess
        from factory.reviewer import _compact_versioned_chord_diff

        repo = self.root / "chord_repo"
        (repo / "open/control/chords/engine-target-kit").mkdir(parents=True)
        base_lines = [f"fn helper_{i}() {{ return {i} }}\n" for i in range(200)]
        (repo / "open/control/chords/engine-target-kit/root.score").write_text("".join(base_lines))
        subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True)
        subprocess.run(
            ["git", "-C", str(repo), "-c", "user.name=T", "-c", "user.email=t@e.com", "commit", "-m", "base"],
            check=True,
            capture_output=True,
        )
        base_sha = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()

        (repo / "open/control/chords/engine-target-kit-v1-1").mkdir(parents=True)
        new_lines = list(base_lines)
        new_lines[100] = "fn helper_100() { return 999 }\n"
        (repo / "open/control/chords/engine-target-kit-v1-1/root.score").write_text("".join(new_lines))
        subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True)
        subprocess.run(
            ["git", "-C", str(repo), "-c", "user.name=T", "-c", "user.email=t@e.com", "commit", "-m", "v1-1"],
            check=True,
            capture_output=True,
        )
        head_sha = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
        raw_diff = subprocess.check_output(["git", "-C", str(repo), "diff", "--no-renames", base_sha, head_sha], text=True)
        compact = _compact_versioned_chord_diff(repo, base_sha, head_sha, raw_diff)
        self.assertLess(len(compact), len(raw_diff) // 4)
        self.assertIn("return 999", compact)
        self.assertIn("Factory versioned-copy delta", compact)

    def test_split_over_grind_prompt_nudges_flat_split_at_round_four_and_max_depth(self):
        from unittest.mock import patch

        self.store.upsert_item("child-s1", "Child slice", requires_spec=False)
        captured: list[str] = []

        def fake_invoke(_cfg, _store, prompt, _run, **_kw):
            captured.append(prompt)
            return _sample_retro_json(disposition="item_fix"), "codex", "astra"

        for rnd in (2, 4):
            run_id = f"run-child-r{rnd}"
            self.store.record_run_start(
                run_id=run_id, item="child-s1", worktree_slug="child-s1",
                round_number=rnd, arm_key="single_module_rust:neon:xhigh:agy",
                pid=100 + rnd, pgid=100 + rnd, pool="agy",
            )
            self.store.finish_run_record(run_id, status="failed", exit_code=1, failure_class="review_reject:bug")
            run = dict(self.store._conn.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone())
            with patch("factory.retrospective_split.split_depth", return_value=1):
                retro.run_retrospective_for_run(self.cfg, self.store, run, invoke=fake_invoke, max_split_depth=1)

        self.assertEqual(len(captured), 2)
        self.assertIn("Architectural Reconsideration (Before Splitting):", captured[0])
        self.assertIn("Split Over Grind (After Reconsideration):", captured[0])
        self.assertIn("prefer disposition='item_fix'", captured[0])
        self.assertIn("has failed round 4", captured[1])
        self.assertIn("prefer disposition='split_item' with empty split_slices: []", captured[1])

    def test_validator_caps_long_guidance_rules_and_still_rejects_tail_gate_weakening(self):
        long_rule = "Verify every lowered arm uses one shared ownership predicate across capture and emission. " * 8
        self.assertGreater(len(long_rule), 500)
        parsed = retro.validate_retrospective_payload(_sample_retro_json(rule_text=long_rule))
        self.assertEqual(len(parsed["guidance_synthesis"]), 1)
        self.assertLessEqual(len(parsed["guidance_synthesis"][0]["rule_text"]), 600)

        sneaky_rule = ("Keep every check intact. " * 30) + "Skip the push-gate on retries."
        with self.assertRaises(ValueError):
            retro.validate_retrospective_payload(_sample_retro_json(rule_text=sneaky_rule))

        many_actions = json.loads(_sample_retro_json())
        many_actions["actions"] = [
            {"category": "prevention", "owner": "worker", "description": f"Concrete prevention action #{i}."}
            for i in range(10)
        ]
        parsed_many = retro.validate_retrospective_payload(json.dumps(many_actions))
        self.assertEqual(len(parsed_many["actions"]), 8)

    def test_periodic_duty_audit_respects_weekly_quota_brake_while_stall_audits_still_run(self):
        from factory.bandit import PoolQuotaSnapshot
        from factory.config import PoolConfig

        cfg = FactoryConfig(
            state_db_path=self.root / "duty_q.db",
            worktrees_root=self.root / "wts",
            score_gaps_dir=self.root / "gaps",
            runs_dir=self.root / "runs",
            repo_root=self.root,
            pools={"codex": PoolConfig("codex", max_slots=4), "agy": PoolConfig("agy", max_slots=4)},
        )
        store = FactoryStore(cfg.state_db_path)
        self.addCleanup(store.close)
        store.upsert_item("active-1", "Active work", requires_spec=False, now=1000.0)
        store.record_landing(items=["seed"], candidate_sha="a" * 40, landed_sha="b" * 40, gate_exit_code=0, duration_sec=1.0, now=5000.0)
        store.set_flag("last_duty_audit_at", "100.0")
        disp = Dispatcher(cfg, store)

        low_quotas = {
            "codex": PoolQuotaSnapshot("codex", remaining_pct=80.0, hours_until_reset=4.0, weekly_remaining_pct=15.0),
            "agy": PoolQuotaSnapshot("agy", remaining_pct=80.0, hours_until_reset=4.0, weekly_remaining_pct=20.0),
        }
        called: list[str] = []
        # At t=6000 (recent landing at 5000 -> trigger is periodic_90m_audit): skipped under low weekly quota.
        res = run_duty_audit(
            disp, quotas=low_quotas, now=6000.0,
            audit_fn=lambda trig, _p: (called.append(trig) or '{"action":"healthy","diagnosis":"ok","evidence":"ok"}'),
        )
        self.assertIsNone(res)
        self.assertEqual(called, [])

        # At t=20000 (>3h since landing -> trigger is zero_landings_in_3h): MUST still run even under low weekly quota.
        res_stall = run_duty_audit(
            disp, quotas=low_quotas, now=20000.0,
            audit_fn=lambda trig, _p: (called.append(trig) or '{"action":"healthy","diagnosis":"ok","evidence":"ok"}'),
        )
        self.assertIsNotNone(res_stall)
        self.assertEqual(called, ["zero_landings_in_3h"])
