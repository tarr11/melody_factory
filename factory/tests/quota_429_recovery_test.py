"""Regression tests for structured CLI 429 parsing, reaping, failover, reconciliation, and worktree recovery."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from factory import recovery_material, retrospective as retro
from factory.bandit import (
    BanditRouter,
    PoolQuotaSnapshot,
    build_arms_from_model_cards,
    is_cli_error_output,
    parse_429_cooldown_seconds,
)
from factory.config import FactoryConfig, PoolConfig
from factory.dispatcher import Dispatcher, reconcile_worker_quota_429_runs
from factory.reviewer import _invoke_one_cli_reviewer, select_cross_vendor_reviewer
from factory.spec import validate_acceptance_spec
from factory.state import FactoryStore
from factory.tests.factory_live_test import _init_git_repo_with_origin, _python_spec_text
from factory.worker import build_worker_429_probe, poll_and_advance_runs, prepare_git_worktree


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True).stdout


def _done(rc: int, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess[bytes]:
    return subprocess.CompletedProcess([], rc, stdout.encode("utf-8"), stderr.encode("utf-8"))


class Structured429ParsingTests(unittest.TestCase):
    def test_recognizes_agy_error_json_cli_envelopes_and_plain_lines_with_durations(self) -> None:
        agy_json = (
            'AGY_ERROR: {"status": "RESOURCE_EXHAUSTED", "error_code": 429, '
            '"message": "Individual quota reached for Gemini Carbon. Resets in 27m57s"}'
        )
        self.assertEqual(parse_429_cooldown_seconds(agy_json), 1677.0)
        self.assertEqual(parse_429_cooldown_seconds(json.dumps({
            "status": "RESOURCE_EXHAUSTED", "error_code": 429,
            "details": [{"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "425s"}],
        })), 425.0)
        self.assertEqual(parse_429_cooldown_seconds(json.dumps({
            "status": "ERROR",
            "error": {"code": 429, "status": "RESOURCE_EXHAUSTED", "details": [{"retryDelay": {"seconds": 310}}]},
            "response": "partial output " * 2000,
            "stats": {"input_tokens": 500, "output_tokens": 120},
        })), 310.0)
        self.assertEqual(parse_429_cooldown_seconds(json.dumps({
            "type": "result", "is_error": True, "api_error_status": 429,
            "result": "You've hit your plan's limit · Resets in 15m",
        })), 900.0)
        codex_stream = '{"type":"thread.started"}\n' + json.dumps({
            "type": "turn.failed", "error": {"message": "Quota exceeded (code 429), retry after 3m30s"},
        })
        self.assertEqual(parse_429_cooldown_seconds(codex_stream), 210.0)
        self.assertEqual(parse_429_cooldown_seconds("ERROR: Individual quota reached (code 429). Resets in 12m10s"), 730.0)
        self.assertEqual(parse_429_cooldown_seconds("RESOURCE_EXHAUSTED: Quota exceeded. retryDelay=180s"), 180.0)

    def test_ignores_model_prose_verdicts_fenced_blocks_diffs_and_quoted_literals(self) -> None:
        cases = (
            ("ok_envelope", False, json.dumps({
                "status": "OK",
                "response": "Handled AGY_ERROR RESOURCE_EXHAUSTED (code 429) Individual quota reached. Resets in 27m57s.\n" + ("x" * 24_000),
                "stats": {"input_tokens": 1000, "output_tokens": 400},
            })),
            ("non_429_error_envelope", True, json.dumps({
                "status": "ERROR", "error": "Tool subprocess timed out",
                "response": "Inspected Individual quota reached (code 429) and RESOURCE_EXHAUSTED. Resets in 20m",
                "stats": {"input_tokens": 800, "output_tokens": 200},
            })),
            ("verdict", False, json.dumps({
                "verdict": "reject", "rejection_reason": "bug",
                "notes": "ERROR: Individual quota reached (code 429)\nRESOURCE_EXHAUSTED: Resets in 27m57s",
            }, indent=2)),
            ("chair_quoting", False, '{"upheld": [], "summary": "quoted"}\nThe report was:\n' + json.dumps({
                "type": "result", "is_error": True, "api_error_status": 429, "result": "usage_limit_reached",
            })),
            ("fenced", False, (
                "The CLI printed:\n```json\n"
                'AGY_ERROR: {"status": "RESOURCE_EXHAUSTED", "error_code": 429, "message": "Individual quota reached"}\n'
                "```\nand exited."
            )),
            ("diff_and_quotes", False, "\n".join([
                "diff --git a/factory/bandit.py b/factory/bandit.py",
                "+ERROR: Individual quota reached (code 429). Resets in 27m57s",
                "-HTTP 429 rate_limit_error",
                "factory/bandit.py:420: RESOURCE_EXHAUSTED (code 429) Individual quota reached",
                'The worker checked "Individual quota reached. Resets in 27m57s" and \'RESOURCE_EXHAUSTED\'.',
                "Verified `AGY_ERROR: quota exceeded (code 429)` in unit tests.",
                '"HTTP 429 rate_limit_error"',
            ])),
        )
        for label, expected_cli_err, sample in cases:
            with self.subTest(label):
                self.assertIsNone(parse_429_cooldown_seconds(sample))
                self.assertEqual(is_cli_error_output(sample), expected_cli_err)


class Quota429IntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo, self.origin, self.base = _init_git_repo_with_origin(self.root / "repo_env")
        worker_script = self.root / "sleep_worker.py"
        worker_script.write_text("import time\ntime.sleep(30)\n", encoding="utf-8")
        pools = ("agy", "claude", "codex")
        self.quotas = {p: PoolQuotaSnapshot(p, 90.0, 4.0) for p in pools}
        self.cfg = FactoryConfig(
            state_db_path=self.root / "state.sqlite3",
            repo_root=self.repo,
            worktrees_root=self.root / "wts",
            score_gaps_dir=self.root / "gaps",
            runs_dir=self.root / "runs",
            pools={p: PoolConfig(p) for p in pools},
            worker_commands={p: (sys.executable, "-B", str(worker_script), "{worktree}") for p in pools},
            reviewer_commands={p: (f"fixture-{p}", "{model}", "{prompt_path}", "{result_path}") for p in pools},
            cargo_offload_dir=self.root / "offload",
            fetch_origin_on_worktree_setup=False,
        )
        self.store = FactoryStore(self.cfg.state_db_path)
        self.addCleanup(self.store.close)
        self.disp = Dispatcher(self.cfg, self.store)
        self.addCleanup(self._stop_active_workers)

    def _stop_active_workers(self) -> None:
        for run in self.store.list_active_runs():
            self.disp.stop_run_by_session_id(str(run["run_id"]), requeue_item=False)
            try:
                os.waitpid(int(run["pid"]), 0)
            except ChildProcessError:
                pass

    def _write_429_log(self, run_id: str) -> Path:
        run_dir = self.cfg.effective_runs_dir / run_id
        run_dir.mkdir(parents=True, exist_ok=True)
        log_path = run_dir / "worker.log"
        log_path.write_text(
            'AGY_ERROR: {"status": "RESOURCE_EXHAUSTED", "error_code": 429, '
            '"message": "Individual quota reached, Resets in 27m57s"}\n'
            + json.dumps({"status": "ERROR", "response": "Verified suite. " * 1600, "stats": {"input_tokens": 100}}) + "\n",
            encoding="utf-8",
        )
        return log_path

    def _start_run(self, run_id: str, item: str, rnd: int, *, arm: str = "single_module_rust:carbon:high:agy",
                   slug: str | None = None, pid: int = 101, base: str | None = None,
                   log_path: Path | None = None, now: float = 0.0, **extra) -> None:
        self.store.record_run_start(
            run_id=run_id, item=item, worktree_slug=slug or item, round_number=rnd,
            arm_key=arm, pid=pid, pgid=pid, base_sha=base or self.base,
            log_path=str(log_path) if log_path else None, now=now, **extra,
        )

    def test_worker_reaps_agy_error_preceding_over_20kb_response_and_rejects_negative_control(self) -> None:
        now = 1_800_000_000.0
        self.store.upsert_item("timer-work", "Timer bindings", requires_spec=False, now=now)
        prepare_git_worktree(repo_root=self.repo, worktree_path=self.cfg.worktrees_root / "timer-work",
                             branch_name="factory/timer-work", base_sha=self.base)
        run_id = "run-timer-work-r1"
        log_path = self._write_429_log(run_id)
        self.assertGreater(log_path.stat().st_size, 20_000)
        self._start_run(run_id, "timer-work", 1, arm="compiler_k3_core:carbon:high:agy", pid=910001, log_path=log_path, now=now)
        (log_path.parent / "exit.json").write_text(json.dumps({"exit_code": 3, "ended_at": now + 60.0}), encoding="utf-8")
        self.assertEqual(parse_429_cooldown_seconds(build_worker_429_probe("", log_path.read_text()), now=now + 60.0), 1677.0)

        reaper = Dispatcher(self.cfg, self.store, is_pgid_alive=lambda _: False, read_proc_ticks=lambda _: None)
        (out,) = poll_and_advance_runs(reaper, now=now + 60.0)
        self.assertEqual((out.get("quota_429"), out["state"]), (True, "queued"))
        self.assertEqual((self.store.get_run(run_id)["status"], self.store.get_run(run_id)["failure_class"]),
                         ("quota_exhausted", "worker_quota_429"))
        it = self.store.get_item("timer-work")
        self.assertEqual((it.status, it.round_count, it.consecutive_failures), ("queued", 0, 0))
        self.assertIn("agy:carbon", self.store.active_model_cooldowns(now=now + 100.0))
        self.assertIn("agy:carbon", reaper.router.cooled_models())

        # Negative control: >20 KB log with quoted 429 prose, fenced AGY_ERROR, and diff lines records worker_exit:1.
        self.store.upsert_item("compile-fail", "Compile fail", requires_spec=False, now=now)
        prepare_git_worktree(repo_root=self.repo, worktree_path=self.cfg.worktrees_root / "compile-fail",
                             branch_name="factory/compile-fail", base_sha=self.base)
        neg_id = "run-compile-fail-r1"
        neg_dir = self.cfg.effective_runs_dir / neg_id
        neg_dir.mkdir(parents=True, exist_ok=True)
        self._start_run(neg_id, "compile-fail", 1, arm="compiler_k3_core:neon:high:agy", pid=910002,
                        log_path=neg_dir / "worker.log", now=now + 70, pool="agy", model="neon")
        (neg_dir / "worker.log").write_text(
            'Checked "AGY_ERROR: RESOURCE_EXHAUSTED (code 429) Individual quota reached, Resets in 27m57s".\n'
            "```\nAGY_ERROR: {\"status\": \"RESOURCE_EXHAUSTED\", \"error_code\": 429}\n```\n"
            "+ERROR: Individual quota reached (code 429)\n"
            + json.dumps({"status": "OK", "response": 'Quoted `HTTP 429 rate_limit_error`. ' * 700, "stats": {"input_tokens": 50}}),
            encoding="utf-8",
        )
        (neg_dir / "exit.json").write_text(json.dumps({"exit_code": 1, "ended_at": now + 90.0}), encoding="utf-8")
        (neg_out,) = poll_and_advance_runs(reaper, now=now + 90.0)
        self.assertFalse(neg_out.get("quota_429", False))
        self.assertEqual((self.store.get_run(neg_id)["status"], self.store.get_run(neg_id)["failure_class"]), ("failed", "worker_exit:1"))
        self.assertNotIn("agy:neon", self.store.active_model_cooldowns(now=now + 91.0))

    def test_reviewer_outer_status_error_with_usage_stats_and_embedded_json_fails_over_on_429(self) -> None:
        now = 1_800_020_000.0
        router = BanditRouter(build_arms_from_model_cards())
        prompt_path = self.root / "review_prompt.md"
        prompt_path.write_text("Review diff", encoding="utf-8")
        agy_outer_err = json.dumps({
            "status": "ERROR",
            "error": "RESOURCE_EXHAUSTED (code 429): Individual quota reached. Resets in 27m57s",
            "response": 'Inspecting hunk 1: {"verdict": "approve", "notes": "embedded snippet"}',
            "usage": {"input_tokens": 900, "output_tokens": 45},
            "stats": {"input_tokens": 900, "output_tokens": 45},
        })
        clean_verdict = json.dumps({"verdict": "approve", "rejection_reason": "none", "notes": "Verified."})
        selected = ("agy", "carbon", "carbon", "high", self.cfg.reviewer_commands["agy"])
        with patch("factory.reviewer.subprocess.run",
                   side_effect=[_done(0, agy_outer_err), _done(0, agy_outer_err), _done(0, clean_verdict)]) as mocked:
            pool, _model, _eff, raw = _invoke_one_cli_reviewer(
                selected=selected, run_dir=self.root, prompt_path=prompt_path, worktree_path=self.repo,
                git_common=str(self.repo / ".git"), run_id="run-rev-1", item_id="item-rev-1",
                config=self.cfg, store=self.store, router=router, quotas=self.quotas, worker_pool="claude", now=now,
            )
        self.assertEqual((mocked.call_count, pool, raw), (3, "codex", clean_verdict))
        self.assertTrue({"agy:carbon", "agy:neon"} <= self.store.active_model_cooldowns(now=now + 60.0))
        self.assertTrue({"agy:carbon", "agy:neon"} <= set(router.cooled_models()))
        self.assertEqual(select_cross_vendor_reviewer(self.cfg, "claude", router=router, quotas=self.quotas, now=now + 60.0)[0], "codex")

    def test_reconcile_earlier_429_before_active_or_failed_round2_and_race_preserves_invariants(self) -> None:
        t0 = 1_800_100_000.0
        self.store.upsert_item("item-active", "Active round 2", requires_spec=False, now=t0)
        self._start_run("run-active-r1", "item-active", 1, pid=101, log_path=self._write_429_log("run-active-r1"), now=t0 + 10)
        self.store.finish_run_record("run-active-r1", status="failed", exit_code=3, failure_class="worker_exit:3", now=t0 + 20)
        self.store.update_item_state("item-active", status="queued", consecutive_failures=1, last_failure_sig="worker_exit:3", now=t0 + 20)
        self._start_run("run-active-r2", "item-active", 2, arm="single_module_rust:astra:high:codex", pid=102, now=t0 + 30)
        self.store.record_review_handoff("run-active-r2", head_sha="a" * 40, quota_delta_pct=1.0,
                                         input_tokens=10, cached_tokens=0, cache_write_tokens=0, output_tokens=5, est_cost_usd=0.01, now=t0 + 40)
        self.store.update_item_state("item-active", status="reviewing", now=t0 + 40)

        self.store.upsert_item("item-failed-r2", "Failed round 2", requires_spec=False, now=t0)
        self._start_run("run-failed-r1", "item-failed-r2", 1, pid=201, log_path=self._write_429_log("run-failed-r1"), now=t0 + 10)
        self.store.finish_run_record("run-failed-r1", status="failed", exit_code=3, failure_class="worker_exit:3", now=t0 + 20)
        self._start_run("run-failed-r2", "item-failed-r2", 2, arm="single_module_rust:astra:high:codex", pid=202, now=t0 + 30)
        self.store.finish_run_record("run-failed-r2", status="failed", exit_code=1, failure_class="review_reject:bug", now=t0 + 50)
        self.store.update_item_state("item-failed-r2", status="paused_diagnosis", round_count=2, consecutive_failures=1,
                                     last_failure_sig="review_reject:bug", diagnosis_note="Real round 2 failure", now=t0 + 50)

        self.store.upsert_item("item-race", "Serial race", requires_spec=False, now=t0)
        self._start_run("run-race-primary", "item-race", 1, arm="single_module_rust:astra:high:codex", pid=301, now=t0 + 10)
        self._start_run("run-race-2", "item-race", 1, slug="item-race-race2", pid=302, log_path=self._write_429_log("run-race-2"), now=t0 + 15)
        self.store.finish_run_record("run-race-2", status="failed", exit_code=3, failure_class="worker_exit:3", now=t0 + 25)

        self.assertEqual(set(reconcile_worker_quota_429_runs(self.store, self.cfg, now=t0 + 60)),
                         {"run-active-r1", "run-failed-r1", "run-race-2"})
        r_act, r_fail, r_race = (self.store.get_item(k) for k in ("item-active", "item-failed-r2", "item-race"))
        self.assertEqual((r_act.status, r_act.round_count, r_act.consecutive_failures, r_act.last_failure_sig), ("reviewing", 2, 0, None))
        self.assertEqual((r_fail.status, r_fail.round_count, r_fail.consecutive_failures, r_fail.last_failure_sig),
                         ("paused_diagnosis", 2, 1, "review_reject:bug"))
        self.assertEqual((r_race.status, r_race.round_count, r_race.consecutive_failures), ("running", 1, 0))

    def test_reconcile_paused_pattern_records_ahead_head_resolves_alerts_and_respects_other_holds(self) -> None:
        t0 = 1_800_200_000.0
        self.store.upsert_item("paused-429", "Paused on misclassified 429", requires_spec=False, now=t0)
        wt = self.cfg.worktrees_root / "paused-429"
        prepare_git_worktree(repo_root=self.repo, worktree_path=wt, branch_name="factory/paused-429", base_sha=self.base)
        (wt / "committed.py").write_text("READY = True\n", encoding="utf-8")
        _git(wt, "add", "committed.py")
        _git(wt, "-c", "user.name=T", "-c", "user.email=t@e.com", "commit", "-m", "ahead commit")
        ahead_sha = _git(wt, "rev-parse", "HEAD").strip()

        run_id = "run-paused-429-r1"
        self._start_run(run_id, "paused-429", 1, arm="compiler_k3_core:carbon:high:agy", pid=401, log_path=self._write_429_log(run_id), now=t0 + 10)
        self.store.finish_run_record(run_id, status="failed", exit_code=3, failure_class="worker_exit:3", now=t0 + 40)
        self.store.update_item_state("paused-429", status="queued", consecutive_failures=1, last_failure_sig="worker_exit:3", now=t0 + 40)
        retro_payload = json.dumps({
            "timeline": ["Worker ran tests and exited 3 when AGY hit HTTP 429 RESOURCE_EXHAUSTED."],
            "local_rationality": "poll_and_advance_runs truncated worker.log to 16 KB and missed AGY_ERROR 429.",
            "whys": ["Why 1: Marked worker_exit:3.", "Why 2: Missed AGY_ERROR JSON before >16 KB response.", "Why 3: No structured CLI 429 parser."],
            "root_cause_class": "factory_bug",
            "pattern_key": "provider_quota_429_misclassified_as_worker_exit",
            "disposition": "factory_or_harness_fix",
            "disposition_note": "Recognize structured AGY_ERROR 429 and reconcile misclassified runs.",
            "actions": [{"category": "prevention", "owner": "factory", "description": "Parse AGY_ERROR JSON and reconcile 429 runs."}],
            "guidance_synthesis": [],
        })
        retro.run_retrospective_for_run(
            self.cfg, self.store, self.store.get_run(run_id),
            invoke=lambda *_, **__: (retro_payload, "codex", "astra"),
            self_repair_fn=lambda *_, **__: {"status": "rejected", "error": "prior round_count bug"},
            enable_self_repair=True, now=t0 + 50,
        )
        self.assertEqual(self.store.get_item("paused-429").status, "paused_diagnosis")

        self.store.upsert_item("held-429", "Held item", requires_spec=False, now=t0)
        self._start_run("run-held-r1", "held-429", 1, arm="compiler_k3_core:carbon:high:agy", pid=451, log_path=self._write_429_log("run-held-r1"), now=t0 + 10)
        self.store.finish_run_record("run-held-r1", status="failed", exit_code=3, failure_class="worker_exit:3", now=t0 + 20)
        self.store.update_item_state("held-429", status="paused_diagnosis", consecutive_failures=1,
                                     park_reason="[Factory Plumbing] Steward hold", diagnosis_note="[Steward] Inspect", now=t0 + 25)
        self.store.add_inbox_event(category="needs_you", item="held-429", summary="Unrelated owner hold", detail="keep", now=t0 + 26)

        router = BanditRouter(build_arms_from_model_cards())
        self.assertEqual(set(reconcile_worker_quota_429_runs(self.store, self.cfg, router=router, now=t0 + 100)), {run_id, "run-held-r1"})
        self.assertEqual(reconcile_worker_quota_429_runs(self.store, self.cfg, router=router, now=t0 + 101), [])

        run_after = self.store.get_run(run_id)
        self.assertEqual((run_after["status"], run_after["failure_class"], run_after["head_sha"]),
                         ("quota_exhausted", "worker_quota_429", ahead_sha))
        it = self.store.get_item("paused-429")
        self.assertEqual((it.status, it.round_count, it.consecutive_failures, it.last_failure_sig), ("queued", 0, 0, None))
        self.assertEqual([e for e in self.store.list_inbox_events(unresolved_only=True) if e["item"] == "paused-429"], [])
        self.assertIn("agy:carbon", router.cooled_models())

        held_after = self.store.get_item("held-429")
        self.assertEqual((held_after.status, held_after.round_count, held_after.consecutive_failures, held_after.park_reason),
                         ("paused_diagnosis", 0, 0, "[Factory Plumbing] Steward hold"))
        self.assertEqual(len([e for e in self.store.list_inbox_events(unresolved_only=True) if e["item"] == "held-429"]), 1)

    def test_preserves_uncommitted_edits_across_quota_exhausted_redispatch_and_chain(self) -> None:
        t0 = 1_800_300_000.0
        for name, content in (
            ("mod_a.py", "A = 1\n"), ("shared.py", "".join(f"# line {i:02d}\n" for i in range(1, 21))),
            ("conflict.py", "VAL = 1\n"), ("obsolete.py", "OLD = True\n"), ("engine.rs", "fn main() {}\n"),
        ):
            (self.repo / name).write_text(content, encoding="utf-8")
        _git(self.repo, "add", ".")
        _git(self.repo, "-c", "user.name=T", "-c", "user.email=t@e.com", "commit", "-m", "seed fixtures")
        _git(self.repo, "push", "origin", "master")
        seed_base = _git(self.repo, "rev-parse", "HEAD").strip()

        self.store.upsert_item("app", "Python timer slice", requires_spec=True, now=t0)
        self.store.attach_spec(validate_acceptance_spec(_python_spec_text("app"), approved_by="Doug"))
        wt = self.cfg.worktrees_root / "app"
        prepare_git_worktree(repo_root=self.repo, worktree_path=wt, branch_name="factory/app", base_sha=seed_base)
        r1_id = "run-app-r1-quota"
        self._start_run(r1_id, "app", 1, pid=501, base=seed_base, now=t0 + 10, pool="agy", model="carbon")
        (wt / "mod_a.py").write_text("A = 2  # verified\n", encoding="utf-8")
        (wt / "shared.py").write_text((wt / "shared.py").read_text().replace("# line 02\n", "# line 02 updated\n"), encoding="utf-8")
        (wt / "conflict.py").write_text("VAL = 2  # worker edit\n", encoding="utf-8")
        (wt / "added_mod.py").write_text("ADDED = 42\n", encoding="utf-8")
        (wt / "obsolete.py").unlink()
        (wt / "engine.rs").write_text("fn main() { forbidden_lang(); }\n", encoding="utf-8")

        self.store.finish_run_record(r1_id, status="quota_exhausted", exit_code=3, failure_class="worker_quota_429", now=t0 + 20)
        self.store.update_item_state("app", status="queued", round_count=0, now=t0 + 20)
        self.store.record_model_cooldown("agy", "carbon", 1600.0, now=t0 + 20)
        self.disp.router.set_model_cooldowns(self.store.active_model_cooldowns(now=t0 + 21))

        (self.repo / "shared.py").write_text((self.repo / "shared.py").read_text().replace("# line 19\n", "# line 19\n# master addition\n"), encoding="utf-8")
        (self.repo / "conflict.py").write_text("VAL = 99  # master conflict\n", encoding="utf-8")
        _git(self.repo, "add", ".")
        _git(self.repo, "-c", "user.name=T", "-c", "user.email=t@e.com", "commit", "-m", "advance master")
        _git(self.repo, "push", "origin", "master")
        new_base = _git(self.repo, "rev-parse", "HEAD").strip()

        dispatched = self.disp.dispatch_one("app", base_sha=new_base, quotas=self.quotas, now=t0 + 30)
        self.assertEqual((dispatched.round_number, _git(wt, "rev-parse", "HEAD").strip()), (1, new_base))

        pinned_ref = f"refs/factory/recovery/{r1_id}"
        self.assertEqual(_git(self.repo, "show", f"{pinned_ref}:conflict.py"), "VAL = 2  # worker edit\n")
        self.assertEqual((wt / "mod_a.py").read_text(encoding="utf-8"), "A = 2  # verified\n")
        self.assertEqual((wt / "added_mod.py").read_text(encoding="utf-8"), "ADDED = 42\n")
        self.assertFalse((wt / "obsolete.py").exists())
        self.assertIn("# line 02 updated\n", (wt / "shared.py").read_text(encoding="utf-8"))
        self.assertIn("# master addition\n", (wt / "shared.py").read_text(encoding="utf-8"))
        self.assertEqual((wt / "conflict.py").read_text(encoding="utf-8"), "VAL = 99  # master conflict\n")
        self.assertEqual((wt / "engine.rs").read_text(encoding="utf-8"), "fn main() {}\n")

        brief_txt = (self.cfg.effective_runs_dir / dispatched.run_id / "brief.md").read_text(encoding="utf-8")
        self.assertIn("BEGIN UNVERIFIED RECOVERY MATERIAL", brief_txt)
        self.assertIn("HTTP 429 / quota limit", brief_txt)
        self.assertIn(pinned_ref, brief_txt)

        self._stop_active_workers()
        self.store._conn.execute(
            "UPDATE runs SET status='quota_exhausted', failure_class='worker_quota_429', exit_code=3 WHERE run_id=?",
            (dispatched.run_id,),
        )
        self.store.update_item_state("app", status="queued", round_count=0, now=t0 + 40)
        self.assertEqual(recovery_material.trailing_quota_exhausted_chain(self.store, "app", "build", "app"),
                         [r1_id, dispatched.run_id])
        dispatched_r3 = self.disp.dispatch_one("app", base_sha=new_base, quotas=self.quotas, now=t0 + 50)
        brief_r3 = (self.cfg.effective_runs_dir / dispatched_r3.run_id / "brief.md").read_text(encoding="utf-8")
        self.assertIn(pinned_ref, brief_r3)
        self.assertEqual(_git(self.repo, "show", f"{pinned_ref}:conflict.py"), "VAL = 2  # worker edit\n")


if __name__ == "__main__":
    unittest.main()
