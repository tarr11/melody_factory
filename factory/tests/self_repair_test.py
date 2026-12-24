from dataclasses import replace
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from factory.bandit import ArmSpec, PoolQuotaSnapshot
from factory.config import FactoryConfig, PoolConfig
from factory.pool_slots import pool_counts
from factory.state import FactoryStore
from factory.spec import validate_acceptance_spec
from factory import retrospective as retro
from factory import self_repair as sr


class SelfRepairAndSplitTests(unittest.TestCase):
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

        # Create a real temporary git repo simulating the Factory repo
        self.fake_factory = self.root / "fake_factory"
        (self.fake_factory / "factory" / "tests").mkdir(parents=True)
        (self.fake_factory / "factory" / "helper.py").write_text("def parse(x):\n    return x\n")
        (self.fake_factory / "factory" / "tests" / "helper_test.py").write_text("assert True\n")
        subprocess.run(["git", "init", str(self.fake_factory)], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(self.fake_factory), "add", "."], check=True, capture_output=True)
        subprocess.run(
            ["git", "-C", str(self.fake_factory), "-c", "user.name=Test", "-c", "user.email=t@example.com", "commit", "-m", "init"],
            check=True,
            capture_output=True,
        )

    def test_safety_guard_blocks_protected_files_skips_and_missing_tests(self):
        self.assertIsNotNone(sr.check_self_repair_diff_safety(["factory/self_repair.py"], "+x"))
        self.assertIsNotNone(sr.check_self_repair_diff_safety(["factory/helper.py"], "+def f(): pass"))
        self.assertIsNotNone(
            sr.check_self_repair_diff_safety(
                ["factory/helper.py", "factory/tests/helper_test.py"],
                "+@unittest.skip('flaky')",
            )
        )
        self.assertIsNone(
            sr.check_self_repair_diff_safety(
                ["factory/helper.py", "factory/tests/helper_test.py"],
                "+def parse(x): return x.strip()",
            )
        )

    def test_self_repair_end_to_end_merges_only_after_tests_and_cross_vendor_review(self):
        self.store.upsert_item("item-1", "Build feature", requires_spec=False)
        retro_rec = {
            "retro_id": "retro-run-1",
            "item": "item-1",
            "pattern_key": "prose_json_crash",
            "disposition_note": "Strip whitespace in helper.parse and add a regression test.",
            "whys_json": json.dumps(["Why 1", "Why 2", "Why 3"]),
            "actions_json": json.dumps([
                {"category": "mitigation", "owner": "factory", "description": "Hold queued retry in live SQLite DB"},
                {"category": "prevention", "owner": "factory", "description": "Fix helper.parse"},
            ]),
        }

        seen_brief: list[str] = []

        def fake_worker(cfg, store, wt, prompt_path, quotas=None):
            seen_brief.append(prompt_path.read_text(encoding="utf-8"))
            (wt / "factory" / "helper.py").write_text("def parse(x):\n    return x.strip()\n")
            (wt / "factory" / "tests" / "helper_test.py").write_text("from factory.helper import parse\nassert parse(' a ') == 'a'\n")
            subprocess.run(["git", "-C", str(wt), "add", "."], check=True, capture_output=True)
            subprocess.run(
                ["git", "-C", str(wt), "-c", "user.name=Test", "-c", "user.email=t@example.com", "commit", "-m", "Fix parse"],
                check=True,
                capture_output=True,
            )
            return "codex", "astra"

        def fake_reviewer(cfg, store, wt, review_prompt_path, **kw):
            self.assertEqual(kw["worker_pool"], "codex")
            return "approve", "Clean fix with regression test", "claude", "opus"

        result = sr.execute_factory_self_repair(
            self.cfg,
            self.store,
            retro_rec,
            factory_repo=self.fake_factory,
            worker_fn=fake_worker,
            reviewer_fn=fake_reviewer,
            test_fn=lambda wt: (0, "OK"),
            merge_enabled=True,
        )
        self.assertEqual(result["status"], "landed")
        self.assertEqual(result["review_verdict"], "approve")
        self.assertIn("x.strip()", (self.fake_factory / "factory" / "helper.py").read_text())
        self.assertEqual(len(seen_brief), 1)
        self.assertIn("CODE-ONLY", seen_brief[0])
        self.assertIn("NEVER touch, query, migrate, or mutate any live Factory SQLite DB", seen_brief[0])
        self.assertIn("Fix helper.parse", seen_brief[0])
        self.assertNotIn("Hold queued retry in live SQLite DB", seen_brief[0])

    def test_self_repair_stages_branch_without_merging_when_auto_merge_disabled(self):
        self.store.upsert_item("item-stage", "Build feature", requires_spec=False)
        base_head = subprocess.check_output(["git", "-C", str(self.fake_factory), "rev-parse", "HEAD"], text=True).strip()
        retro_rec = {
            "retro_id": "retro-staged-1",
            "item": "item-stage",
            "pattern_key": "staged_fix",
            "disposition_note": "Strip whitespace in helper.parse and add a regression test.",
            "whys_json": json.dumps(["Why 1", "Why 2", "Why 3"]),
            "actions_json": json.dumps([
                {"category": "prevention", "owner": "factory", "description": "Fix helper.parse"},
            ]),
        }

        def fake_worker(cfg, store, wt, prompt_path, quotas=None):
            (wt / "factory" / "helper.py").write_text("def parse(x):\n    return x.strip()\n")
            (wt / "factory" / "tests" / "helper_test.py").write_text("from factory.helper import parse\nassert parse(' a ') == 'a'\n")
            subprocess.run(["git", "-C", str(wt), "add", "."], check=True, capture_output=True)
            subprocess.run(
                ["git", "-C", str(wt), "-c", "user.name=Test", "-c", "user.email=t@example.com", "commit", "-m", "Staged fix"],
                check=True,
                capture_output=True,
            )
            return "codex", "astra"

        result = sr.execute_factory_self_repair(
            self.cfg,  # default self_repair_auto_merge=False
            self.store,
            retro_rec,
            factory_repo=self.fake_factory,
            worker_fn=fake_worker,
            reviewer_fn=lambda *a, **kw: ("approve", "Clean fix", "claude", "opus"),
            test_fn=lambda wt: (0, "OK"),
        )
        self.assertEqual(result["status"], "staged")
        self.assertEqual(result["review_verdict"], "approve")
        # Live master MUST NOT have advanced
        now_head = subprocess.check_output(["git", "-C", str(self.fake_factory), "rev-parse", "HEAD"], text=True).strip()
        self.assertEqual(now_head, base_head)
        # Staged branch MUST exist and point to the reviewed commit
        branch_sha = subprocess.check_output(
            ["git", "-C", str(self.fake_factory), "rev-parse", "self-repair/retro-staged-1-a1"], text=True
        ).strip()
        self.assertEqual(branch_sha, result["commit_sha"])

    def test_independent_review_timeout_failover_is_bounded_and_requires_a_fresh_verdict(self):
        models = {"agy": "neon", "claude": "sonnet", "codex": "sol"}
        cfg = replace(
            self.cfg,
            pools={pool: PoolConfig(pool, max_slots=1) for pool in models},
            arms=tuple(ArmSpec("diff_review", model, "high", pool, 2) for pool, model in models.items()),
            reviewer_commands={pool: (pool, "{worktree}", "{result_path}") for pool in models},
        )
        prompt = self.root / "review-prompt.md"
        review_body = b"Independently review the tested self-repair diff"
        prompt.write_bytes(review_body)
        stale = b'{"verdict":"approve","notes":"Stale approval"}'
        for scenario in ("approve", "reject", "initial_reject", "stale", "no_alternative", "second_timeout"):
            with self.subTest(scenario=scenario):
                quotas = {pool: PoolQuotaSnapshot(pool, 90, 4) for pool in models}
                if scenario == "no_alternative":
                    quotas = {"agy": quotas["agy"]}
                stale_path = self.root / "review_result_claude_self_repair_review_timeout_retry.txt"
                stale_path.write_bytes(stale)
                attempts = []
                timeouts = []

                def invoke(argv, *, stdin, timeout, **kwargs):
                    pool, worktree, result = argv
                    attempts.append(pool)
                    self.assertEqual(Path(worktree), self.fake_factory)
                    self.assertEqual(stdin.read(), review_body)
                    self.assertEqual(timeout, 900)
                    self.assertEqual(pool_counts(cfg)[pool], 1)
                    self.assertFalse(Path(result).exists())
                    if pool != "agy":
                        self.assertEqual(pool_counts(cfg)["agy"], 0)
                    if (pool == "agy" and scenario != "initial_reject") or scenario == "second_timeout":
                        Path(result).write_bytes(stale)
                        timeouts.append(subprocess.TimeoutExpired(argv, timeout, output=stale))
                        raise timeouts[-1]
                    verdict = "approve" if scenario == "approve" else "reject"
                    output = b"" if scenario == "stale" else json.dumps({"verdict": verdict, "notes": "Checked diff"}).encode()
                    return subprocess.CompletedProcess(argv, 0, output, b"")

                def review():
                    return sr._default_review_repair_diff(
                        cfg, self.store, self.fake_factory, prompt,
                        worker_pool="codex", run_id="repair", item_id="item", quotas=quotas,
                    )

                with patch("factory.reviewer.subprocess.run", side_effect=invoke):
                    if scenario in {"no_alternative", "second_timeout"}:
                        with self.assertRaises(subprocess.TimeoutExpired) as raised:
                            review()
                        self.assertIs(raised.exception, timeouts[-1])
                    elif scenario == "stale":
                        with self.assertRaises(ValueError):
                            review()
                    elif scenario == "initial_reject":
                        self.assertEqual(review(), ("reject", "Checked diff", "agy", "neon"))
                    else:
                        self.assertEqual(review(), (scenario, "Checked diff", "claude", "sonnet"))
                if scenario != "initial_reject":
                    self.assertFalse((self.root / "review_result_agy_self_repair_review.txt").exists())
                self.assertEqual(attempts, ["agy"] if scenario in {"no_alternative", "initial_reject"} else ["agy", "claude"])
                self.assertFalse(any(pool_counts(cfg).values()))
                self.assertFalse(self.store.active_model_cooldowns())

    def test_same_pool_failover_ignores_a_late_result_from_the_timed_out_launcher(self):
        cfg = replace(
            self.cfg, pools={"agy": PoolConfig("agy", max_slots=1)},
            reviewer_commands={"agy": ("agy", "{result_path}")},
        )
        prompt = self.root / "review-prompt.md"
        prompt.write_text("Review this repair")
        attempted_paths = []
        stale = b'{"verdict":"approve","notes":"Late reply from the timed-out reviewer"}'

        def invoke(argv, **kwargs):
            result = Path(argv[1])
            attempted_paths.append(result)
            if len(attempted_paths) == 1:
                raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
            attempted_paths[0].write_bytes(stale)
            return subprocess.CompletedProcess(argv, 0, b'{"verdict":"reject","notes":"Missing test"}', b"")

        with patch("factory.reviewer.subprocess.run", side_effect=invoke):
            result = sr._default_review_repair_diff(
                cfg, self.store, self.fake_factory, prompt, worker_pool="codex",
                run_id="repair", item_id="item", quotas={"agy": PoolQuotaSnapshot("agy", 90, 4)},
            )
        self.assertEqual(result, ("reject", "Missing test", "agy", "carbon"))
        first, alternate = attempted_paths
        self.assertNotEqual(first, alternate)
        self.assertEqual(pool_counts(cfg)["agy"], 0)

    def test_autonomous_split_item_enqueues_slices_and_rejects_language_escalation(self):
        self.store.upsert_item("big-item", "Big multi-layer feature", requires_spec=True)
        parent_spec = validate_acceptance_spec(
            "item: big-item\nallowed_languages: rust\nOutcome: Big feature\nNon-goals: none\nSketch: do A and B\nAcceptance: A and B work",
            approved_by="Doug",
        )
        self.store.attach_spec(parent_spec)

        # Language escalation (score not in parent rust) must be refused
        bad_slices = [
            {"item": "big-item-S1", "title": "Part 1", "task_class": "single_module_rust", "depends_on": [],
             "spec_text": "item: big-item-S1\nallowed_languages: rust, score\nOutcome: Part 1\nNon-goals: P2\nSketch: P1\nAcceptance: P1 passes"},
            {"item": "big-item-S2", "title": "Part 2", "task_class": "single_module_rust", "depends_on": ["big-item-S1"],
             "spec_text": "item: big-item-S2\nallowed_languages: rust\nOutcome: Part 2\nNon-goals: P1\nSketch: P2\nAcceptance: P2 passes"},
        ]
        with self.assertRaises(ValueError):
            retro.execute_split_item(self.store, "big-item", bad_slices, retro_id="retro-1")

        # Valid subset slices succeed, wire parent dependencies, and inherit requires_landed_dependencies
        with self.store._conn:
            self.store._conn.execute("UPDATE work_items SET requires_landed_dependencies=1 WHERE item='big-item'")
        good_slices = [
            {"item": "big-item-S1", "title": "Part 1", "task_class": "single_module_rust", "depends_on": [],
             "spec_text": "item: big-item-S1\nallowed_languages: rust\nOutcome: Part 1\nNon-goals: P2\nSketch: P1\nAcceptance: P1 passes"},
            {"item": "big-item-S2", "title": "Part 2", "task_class": "single_module_rust", "depends_on": ["big-item-S1"],
             "spec_text": "item: big-item-S2\nallowed_languages: rust\nOutcome: Part 2\nNon-goals: P1\nSketch: P2\nAcceptance: P2 passes"},
        ]
        created = retro.execute_split_item(self.store, "big-item", good_slices, retro_id="retro-1")
        self.assertEqual(created, ["big-item-S1", "big-item-S2"])
        parent = self.store.get_item("big-item")
        self.assertEqual(parent.status, "paused_escalated")
        self.assertIn("big-item-S1", parent.depends_on)
        self.assertIn("big-item-S2", parent.depends_on)
        s1 = self.store.get_item("big-item-S1")
        self.assertEqual(s1.spec_approved_by, "retro-split:retro-1")
        self.assertTrue(s1.requires_landed_dependencies)

    def test_duty_officer_flag_factory_bug_triggers_self_repair_and_resolves(self) -> None:
        from factory.dispatcher import Dispatcher
        from factory.duty_officer import run_duty_audit

        disp = Dispatcher(self.cfg, self.store)
        calls: list[dict] = []

        def fake_audit(_trigger: str, _prompt: str) -> str:
            return json.dumps({
                "action": "flag_factory_bug",
                "diagnosis": "Review chair can accept partial-read approval.",
                "fix_scope": "Tighten factory/chair.py to reject partial-read approvals.",
                "evidence": "chair_rulings row #1",
            })

        def fake_repair(_cfg, store, retro_rec: dict) -> dict:
            calls.append(retro_rec)
            with store._conn:
                store._conn.execute(
                    "INSERT INTO self_repairs(repair_id, retro_id, item, attempt, status, commit_sha, created_at, finished_at) "
                    "VALUES(?, ?, ?, 1, 'landed', 'abc123456789', 100.0, 101.0)",
                    (f"rep-{len(calls)}", retro_rec["retro_id"], retro_rec["item"]),
                )
            return {"status": "landed", "commit_sha": "abc123456789"}

        res = run_duty_audit(disp, force=True, audit_fn=fake_audit, self_repair_fn=fake_repair, now=1000.0)
        self.assertIsNotNone(res)
        self.assertEqual(len(calls), 1)
        self.assertIn("Self-Repair Landed abc123456789", res["applied_note"])
        self.assertEqual(self.store.get_flag("last_duty_audit_at"), "0")
        # The factory_plumbing inbox event should be auto-resolved
        self.assertEqual(self.store.list_inbox_events(unresolved_only=True), [])

        # Re-running the same bug flag does NOT re-invoke self-repair
        res2 = run_duty_audit(disp, audit_fn=fake_audit, self_repair_fn=fake_repair, now=1001.0)
        self.assertEqual(len(calls), 1)
        self.assertIn("already self-repaired", res2["applied_note"])
        self.assertEqual(self.store.get_flag("last_duty_audit_at"), "1001.0")

    def test_duty_officer_promotion_wakes_once_and_preserves_pending_recovery(self):
        from factory.dispatcher import Dispatcher
        from factory.duty_officer import run_duty_audit, should_run_duty_audit

        disp = Dispatcher(self.cfg, self.store)
        now = 100_000.0
        trigger = "paused_items_without_progress"
        self.store.upsert_item("sample-item", "Sample item", requires_spec=False)
        self.store.update_item_state("sample-item", status="paused_diagnosis")
        self.store.set_flag("last_duty_audit_at", str(now - 10))
        self.assertFalse(should_run_duty_audit(self.cfg, self.store, now=now)[0])

        def audit(reason, _prompt):
            self.assertEqual(reason, trigger)
            return json.dumps(dict(action="flag_factory_bug", item="sample-item", diagnosis="Parser stalls",
                                   fix_scope="Repair factory/helper.py", evidence="Recorded parser failure"))

        def promote(_cfg, store, record):
            self.assertEqual(should_run_duty_audit(self.cfg, store, now=now + 1), (False, "in_flight_guard"))
            self.assertTrue(store.get_flag("duty_activity"))
            with store._conn:
                store._conn.execute(
                    "INSERT INTO self_repairs(repair_id, retro_id, item, attempt, status, commit_sha, created_at) "
                    "VALUES('sample-repair', ?, ?, 1, 'landed', ?, ?)",
                    (record["retro_id"], record["item"], "a" * 40, now),
                )
            return dict(status="landed", repair_id="sample-repair", commit_sha="a" * 40)

        run_duty_audit(disp, force=True, trigger_reason_override=trigger, audit_fn=audit, self_repair_fn=promote, now=now)
        self.assertEqual(self.store.get_flag("last_duty_audit_at"), "0")
        self.assertEqual(self.store.get_flag("duty_activity"), "")
        self.assertEqual(should_run_duty_audit(self.cfg, self.store, now=now + 1), (True, trigger))
        pending, = self.store._conn.execute("SELECT * FROM self_repair_recoveries").fetchall()
        self.assertEqual(pending["repair_id"], "sample-repair")
        self.assertEqual(pending["status"], "awaiting_recovery")
        self.assertEqual(self.store.list_inbox_events(unresolved_only=True)[0]["id"], pending["event_id"])

        result = run_duty_audit(disp, audit_fn=audit, self_repair_fn=promote, now=now + 1)
        self.assertIn("already self-repaired", result["applied_note"])
        self.assertEqual(self.store._conn.execute("SELECT status FROM self_repair_recoveries").fetchone()[0],
                         "awaiting_recovery")
        failed, = sr.reconcile_self_repair_recoveries(self.store, now=pending["created_at"] + 1, timeout_sec=1)
        self.assertEqual(failed["status"], "recovery_failed")
        self.assertFalse(should_run_duty_audit(self.cfg, self.store, now=now + 2)[0])

    def test_duty_officer_self_repair_escalates_after_two_failures_and_skips_external(self) -> None:
        from factory.dispatcher import Dispatcher
        from factory.duty_officer import run_duty_audit

        disp = Dispatcher(self.cfg, self.store)
        calls = 0

        def fake_audit(_trigger: str, _prompt: str) -> str:
            return json.dumps({
                "action": "flag_factory_bug",
                "diagnosis": "Broken parser in factory/reviewer.py.",
                "fix_scope": "Fix factory/reviewer.py JSON parser.",
                "evidence": "crash log",
            })

        def failing_repair(_cfg, store, retro_rec: dict) -> dict:
            nonlocal calls
            calls += 1
            with store._conn:
                store._conn.execute(
                    "INSERT INTO self_repairs(repair_id, retro_id, item, attempt, status, error, created_at, finished_at) "
                    "VALUES(?, ?, ?, ?, 'failed_tests', 'boom', 100.0, 101.0)",
                    (f"rep-fail-{calls}", retro_rec["retro_id"], retro_rec["item"], calls),
                )
            return {"status": "failed_tests", "error": "boom"}

        run_duty_audit(disp, force=True, audit_fn=fake_audit, self_repair_fn=failing_repair, now=1000.0)
        self.assertEqual(calls, 2)
        self.assertEqual(self.store.get_flag("last_duty_audit_at"), "1000.0")
        # Both bounded attempts happen under one audit; a later audit cannot add a third.
        run_duty_audit(disp, force=True, audit_fn=fake_audit, self_repair_fn=failing_repair, now=2000.0)
        self.assertEqual(calls, 2)
        needs_you2 = [e for e in self.store.list_inbox_events(unresolved_only=True) if e["category"] == "needs_you"]
        self.assertEqual(len(needs_you2), 1)
        self.assertTrue(needs_you2[0]["push_notify"])

        # External host script bug does NOT trigger Factory repo self-repair
        ext_calls = 0

        def ext_audit(_trigger: str, _prompt: str) -> str:
            return json.dumps({
                "action": "flag_factory_bug",
                "diagnosis": "Host wrapper drops args.",
                "fix_scope": "Repair stack_args in /opt/host/pc-cargo.sh.",
                "evidence": "zero tests ran",
            })

        def ext_repair(_cfg, _store, _retro_rec: dict) -> dict:
            nonlocal ext_calls
            ext_calls += 1
            return {"status": "landed", "commit_sha": "deadbeef"}

        res_ext = run_duty_audit(disp, force=True, audit_fn=ext_audit, self_repair_fn=ext_repair, now=3000.0)
        self.assertEqual(ext_calls, 0)
        self.assertIn("External Host Bug", res_ext["applied_note"])

    def test_compact_whole_file_deletions_preserves_modified_and_small_deletes(self) -> None:
        from factory.reviewer import _compact_whole_file_deletions

        big_body = "".join(f"-line {i}\n" for i in range(100))
        small_body = "".join(f"-small {i}\n" for i in range(10))
        diff = (
            "diff --git a/big_dead.rs b/big_dead.rs\n"
            "deleted file mode 100644\n"
            "index 1111111..0000000\n"
            "--- a/big_dead.rs\n"
            "+++ /dev/null\n"
            "@@ -1,100 +0,0 @@\n"
            + big_body
            + "diff --git a/tiny_dead.rs b/tiny_dead.rs\n"
            "deleted file mode 100644\n"
            "index 2222222..0000000\n"
            "--- a/tiny_dead.rs\n"
            "+++ /dev/null\n"
            "@@ -1,10 +0,0 @@\n"
            + small_body
            + "diff --git a/src/lib.rs b/src/lib.rs\n"
            "index 3333333..4444444 100644\n"
            "--- a/src/lib.rs\n"
            "+++ b/src/lib.rs\n"
            "@@ -1,2 +1,1 @@\n"
            "-mod big_dead;\n"
            " pub fn live() {}\n"
        )
        compacted = _compact_whole_file_deletions("abcdef1234567890", diff)
        self.assertIn("whole file deleted: 100 lines omitted", compacted)
        self.assertIn("git show abcdef123456:big_dead.rs", compacted)
        self.assertNotIn("-line 50\n", compacted)
        # Small deletion and modified caller file remain verbatim
        self.assertIn("-small 5\n", compacted)
        self.assertIn("-mod big_dead;\n", compacted)
        self.assertIn(" pub fn live() {}\n", compacted)

    def test_rate_limit_retries_clean_repair_only_on_sandboxed_runners(self):
        from unittest.mock import patch
        from factory.bandit import PoolQuotaSnapshot

        quota = {p: PoolQuotaSnapshot(p, 80, 4) for p in ("codex", "pi")}
        limited = subprocess.CalledProcessError(1, ["stub"], stderr="HTTP 429 rate_limit_error")
        with patch.object(sr, "_launch_repair_worker", side_effect=[limited, None]) as launch:
            result = sr._default_run_repair_worker(
                self.cfg, self.store, self.fake_factory, self.root / "brief", quotas=quota,
            )
        self.assertEqual(result, ("codex", "astra"))
        self.assertEqual([c.args[-1].model for c in launch.call_args_list], ["sol", "astra"])
        self.assertEqual(self.store.active_model_cooldowns(), {"codex:sol"})

    def test_default_run_repair_worker_uses_sandboxed_runners(self) -> None:
        from unittest.mock import patch
        from factory.bandit import PoolQuotaSnapshot

        brief = self.root / "brief.md"
        brief.write_text("Fix bug\n", encoding="utf-8")
        quotas = {
            "codex": PoolQuotaSnapshot("codex", 80.0, 4.0, 80.0),
            "pi": PoolQuotaSnapshot("pi", 95.0, 4.0, 95.0),
        }
        seen_cmds: list[list[str]] = []
        seen_envs: list[dict[str, str]] = []
        orig_run = subprocess.run

        def fake_subproc_run(cmd, **kwargs):
            if cmd and cmd[0] == "git":
                return orig_run(cmd, **kwargs)
            seen_cmds.append(list(cmd))
            seen_envs.append(dict(kwargs.get("env") or {}))
            class _R:
                returncode = 0
                stdout = ""
                stderr = ""
            return _R()

        env_override = {
            "MELODY_FACTORY_CONFIG": "/tmp/fake-factory.toml",
            "MELODY_FACTORY_STATE_DIR": str(self.root),
        }
        with patch.dict(os.environ, env_override, clear=False), patch(
            "factory.self_repair.subprocess.run", side_effect=fake_subproc_run
        ):
            pool, model = sr._default_run_repair_worker(
                self.cfg,
                self.store,
                self.fake_factory,
                brief,
                quotas=quotas,
            )
        self.assertEqual((pool, model), ("codex", "sol"))
        self.assertEqual(len(seen_cmds), 1)
        self.assertIn("gpt-6.2-sol", seen_cmds[0])
        self.assertIn("model_reasoning_effort=xhigh", seen_cmds[0])
        cmd = seen_cmds[0]
        self.assertTrue(Path(cmd[0]).name == "bwrap", f"expected bwrap wrapper, got {cmd[:3]}")
        self.assertIn("--tmpfs", cmd)
        self.assertIn(str(self.cfg.state_db_path.resolve().parent), cmd)
        self.assertIn(str((self.fake_factory / ".git").resolve()), cmd)
        self.assertIn("--", cmd)
        sep = cmd.index("--")
        self.assertIn(Path(cmd[sep + 1]).name, {"codex", "claude", "agy"})
        self.assertNotIn("MELODY_FACTORY_CONFIG", seen_envs[0])
        self.assertNotIn("MELODY_FACTORY_STATE_DIR", seen_envs[0])

        # Fail closed when bwrap is missing
        with patch("factory.self_repair.shutil.which", return_value=None):
            with self.assertRaises(RuntimeError):
                sr._build_self_repair_bwrap_prefix(
                    self.cfg,
                    worktree=self.fake_factory,
                    factory_git_dir=self.fake_factory / ".git",
                    pool="codex",
                )

    def test_agy_self_repair_worker_runs_sandboxed_when_codex_exhausted(self) -> None:
        from unittest.mock import patch
        from factory.bandit import PoolQuotaSnapshot

        brief = self.root / "brief.md"
        brief.write_text("Fix bug\n", encoding="utf-8")
        quotas = {
            "codex": PoolQuotaSnapshot("codex", 0.0, 4.0, weekly_remaining_pct=0.0),
            "agy": PoolQuotaSnapshot("agy", 95.0, 4.0, weekly_remaining_pct=95.0),
        }
        seen_cmds: list[list[str]] = []
        orig_run = subprocess.run

        def fake_subproc_run(cmd, **kwargs):
            if cmd and cmd[0] == "git":
                return orig_run(cmd, **kwargs)
            seen_cmds.append(list(cmd))
            class _R:
                returncode = 0
                stdout = ""
                stderr = ""
            return _R()

        with patch("factory.self_repair.subprocess.run", side_effect=fake_subproc_run):
            pool, model = sr._default_run_repair_worker(
                self.cfg,
                self.store,
                self.fake_factory,
                brief,
                quotas=quotas,
            )
        self.assertEqual(pool, "agy")
        self.assertIn(model, {"neon", "carbon"})
        self.assertEqual(len(seen_cmds), 1)
        cmd = seen_cmds[0]
        self.assertEqual(Path(cmd[0]).name, "bwrap")
        self.assertIn("--tmpfs", cmd)
        self.assertIn(str(self.cfg.state_db_path.resolve().parent), cmd)
        sep = cmd.index("--")
        self.assertEqual(Path(cmd[sep + 1]).name, "agy")
        self.assertIn("--output-format", cmd)
        self.assertIn("--dangerously-skip-permissions", cmd)
        self.assertIn("--print-timeout", cmd)
        self.assertIn(str(brief.parent), cmd)

    def test_self_repair_bwrap_sandbox_isolates_live_state_and_readonly_host(self) -> None:
        if not shutil.which("bwrap"):
            self.skipTest("bwrap not available in environment")
        state_dir = self.root / "live_state"
        state_dir.mkdir(parents=True)
        live_db = state_dir / "factory.sqlite3"
        conn = sqlite3.connect(live_db)
        conn.execute("CREATE TABLE sentinel(val TEXT)")
        conn.execute("INSERT INTO sentinel VALUES ('untouched')")
        conn.commit()
        conn.close()

        wt = self.root / "repair_wt"
        wt.mkdir()
        git_dir = self.fake_factory / ".git"
        cfg = FactoryConfig(
            state_db_path=live_db,
            worktrees_root=self.root / "wts",
            score_gaps_dir=self.root / "gaps",
            runs_dir=state_dir / "runs",
            repo_root=self.root,
        )
        prefix = sr._build_self_repair_bwrap_prefix(
            cfg,
            worktree=wt,
            factory_git_dir=git_dir,
            pool="codex",
        )
        ro_host_dir = Path("/etc")
        probe_code = (
            "import errno, os, pathlib, sys\n"
            f"live_db = pathlib.Path({str(live_db)!r})\n"
            f"wt = pathlib.Path({str(wt)!r})\n"
            f"ro_dir = pathlib.Path({str(ro_host_dir)!r})\n"
            "# 1. Live state DB must be invisible inside tmpfs-masked state_dir\n"
            "assert not live_db.exists(), f'live DB leaked into sandbox: {live_db}'\n"
            "# Writing a rogue file inside masked state_dir must stay in tmpfs only\n"
            "live_db.write_text('rogue-from-sandbox')\n"
            "# 2. Worktree must be writable\n"
            "(wt / 'ok.txt').write_text('from-sandbox')\n"
            "# 3. Host filesystem outside /tmp/worktree/git_dir must be read-only (EROFS)\n"
            "assert bool(os.statvfs(ro_dir).f_flag & os.ST_RDONLY), f'{ro_dir} not mounted read-only'\n"
            "try:\n"
            "    (ro_dir / '.sandbox_ro_probe').write_text('x')\n"
            "except OSError as exc:\n"
            "    assert exc.errno == errno.EROFS, f'expected EROFS, got {exc}'\n"
            "else:\n"
            "    raise AssertionError('unexpectedly wrote to read-only host path')\n"
        )
        proc = subprocess.run(
            prefix + [sys.executable, "-c", probe_code],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, f"bwrap sandbox probe failed:\nSTDOUT: {proc.stdout}\nSTDERR: {proc.stderr}")
        self.assertEqual((wt / "ok.txt").read_text(encoding="utf-8"), "from-sandbox")
        # Verify host live DB is completely untouched and still contains original SQLite row
        conn2 = sqlite3.connect(live_db)
        rows = conn2.execute("SELECT val FROM sentinel").fetchall()
        conn2.close()
        self.assertEqual(rows, [("untouched",)])

    def test_reviewer_passes_compacted_diff_to_chair_and_warns_on_raw_size(self) -> None:
        from factory.reviewer import review_completed_run

        repo = self.root / "diff_repo"
        repo.mkdir()
        subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
        # Create a >400k dead file + small live caller file
        (repo / "big_dead.rs").write_text("".join(f"fn dead_{i}() {{ /* {'x' * 70} */ }}\n" for i in range(6000)))
        (repo / "caller.rs").write_text("mod big_dead;\npub fn live() {}\n")
        subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True)
        subprocess.run(
            ["git", "-C", str(repo), "-c", "user.name=Test", "-c", "user.email=t@example.com", "commit", "-m", "base"],
            check=True,
            capture_output=True,
        )
        base_sha = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
        (repo / "big_dead.rs").unlink()
        (repo / "caller.rs").write_text("pub fn live() { /* updated */ }\n")
        subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True, capture_output=True)
        subprocess.run(
            ["git", "-C", str(repo), "-c", "user.name=Test", "-c", "user.email=t@example.com", "commit", "-m", "delete"],
            check=True,
            capture_output=True,
        )
        head_sha = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()

        self.store.upsert_item("big-del", "Delete dead file", requires_spec=True)
        spec = validate_acceptance_spec(
            "item: big-del\nallowed_languages: rust\n## Outcome\nDelete big_dead.rs.\n## Non-goals\nNone.\n## Sketch\nRemove dead module.\n",
            approved_by="Doug",
        )
        self.store.attach_spec(spec)
        item = self.store.get_item("big-del")

        chair_prompts: list[str] = []

        def fake_reviewer(_prompt, _item, _diff):
            return json.dumps({"verdict": "reject", "rejection_reason": "bug", "notes": "Check caller.rs",
                               "split_recommendation": "Remove the module and its declaration together."})

        def fake_chair(prompt_text, _item):
            chair_prompts.append(prompt_text)
            return json.dumps({
                "upheld": [],
                "out_of_bounds": [{"topic": "check", "finding": "Check caller.rs", "why_out_of_bounds": "Verified"}],
                "summary": "OK",
            })

        review_completed_run(
            config=self.cfg,
            store=self.store,
            item=item,
            run_id="run-big-del-1",
            worktree_path=repo,
            base_sha=base_sha,
            head_sha=head_sha,
            worker_pool="codex",
            reviewer_fn=fake_reviewer,
            chair_fn=fake_chair,
        )
        # Chair prompt must receive compacted diff (not raw >400k diff) so caller.rs stays visible
        self.assertEqual(len(chair_prompts), 1)
        self.assertIn("whole file deleted: 6000 lines omitted", chair_prompts[0])
        self.assertIn("pub fn live() { /* updated */ }", chair_prompts[0])
        # Large diff warning must still fire based on raw diff size (>200k) even when compacted <200k and <25 files
        warnings = [e for e in self.store.list_inbox_events(unresolved_only=True) if e["item"] == "big-del"]
        self.assertEqual(len(warnings), 1)
        self.assertIn("raw /", warnings[0]["summary"])

    def test_compact_exact_renames_collapses_r100_moves_and_keeps_edited_moves(self) -> None:
        from factory.reviewer import _compact_exact_renames

        repo = self.root / "rename_repo"
        (repo / "old").mkdir(parents=True)
        (repo / "old" / "gen.rs").write_text("".join(f"pub const X_{i}: u32 = {i};\n" for i in range(120)))
        (repo / "old" / "mod_edit.rs").write_text("pub fn f() -> u32 { 1 }\n")
        subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True)
        subprocess.run(
            ["git", "-C", str(repo), "-c", "user.name=Test", "-c", "user.email=t@example.com", "commit", "-m", "base"],
            check=True,
            capture_output=True,
        )
        base_sha = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()

        (repo / "new").mkdir(parents=True)
        (repo / "new" / "gen.rs").write_text((repo / "old" / "gen.rs").read_text())
        (repo / "old" / "gen.rs").unlink()
        (repo / "new" / "mod_edit.rs").write_text("pub fn f() -> u32 { 2 }\n")
        (repo / "old" / "mod_edit.rs").unlink()
        subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True, capture_output=True)
        subprocess.run(
            ["git", "-C", str(repo), "-c", "user.name=Test", "-c", "user.email=t@example.com", "commit", "-m", "move"],
            check=True,
            capture_output=True,
        )
        head_sha = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
        raw_diff = subprocess.check_output(
            ["git", "-C", str(repo), "diff", "--no-renames", base_sha, head_sha],
            text=True,
        )
        compacted = _compact_exact_renames(repo, base_sha, head_sha, raw_diff)
        self.assertIn("exact byte-identical move (R100, blob ", compacted)
        self.assertIn("rename from old/gen.rs", compacted)
        self.assertIn("rename to new/gen.rs", compacted)
        self.assertNotIn("pub const X_50: u32 = 50;", compacted)
        # Non-identical moved file stays completely verbatim
        self.assertIn("+pub fn f() -> u32 { 2 }", compacted)
        self.assertIn("-pub fn f() -> u32 { 1 }", compacted)
