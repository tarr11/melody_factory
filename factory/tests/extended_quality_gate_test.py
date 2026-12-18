"""The pre-review extended-quality gate fails closed: a gate that cannot run never passes a diff to cold review."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from factory.config import FactoryConfig, PoolConfig
from factory.reviewer import review_completed_run
from factory.state import FactoryStore

_REAL_RUN = subprocess.run
_SCRIPT = "dev/scripts/check-extended-quality.py"


def _git(repo: Path, *args: str) -> str:
    return _REAL_RUN(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()


class ExtendedQualityGateTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.repo = root / "repo"
        self.repo.mkdir()
        _git(self.repo, "init", "-q")
        _git(self.repo, "config", "user.email", "t@example.com")
        _git(self.repo, "config", "user.name", "T")
        (self.repo / "lib.rs").write_text("fn a() {}\n", encoding="utf-8")
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-q", "-m", "base")
        self.base_sha = _git(self.repo, "rev-parse", "HEAD")
        (self.repo / "lib.rs").write_text("fn a() { let _x = 1; }\n", encoding="utf-8")
        _git(self.repo, "commit", "-q", "-am", "edit")
        self.head_sha = _git(self.repo, "rev-parse", "HEAD")
        self.script = self.repo / _SCRIPT
        cfg = FactoryConfig(
            state_db_path=root / "factory.sqlite3",
            worktrees_root=root / "wts",
            score_gaps_dir=root / "gaps",
            runs_dir=root / "runs",
            repo_root=root,
            pools={"claude": PoolConfig("claude")},
            reviewer_commands={"claude": ("claude", "-p")},
        )
        self.cfg = cfg
        self.store = FactoryStore(cfg.state_db_path)
        self.addCleanup(self.store.close)
        self.store.upsert_item("EQ-1", "Quality gate", tier=2, requires_spec=False)
        self.store.record_run_start(
            run_id="run-eq", item="EQ-1", round_number=1, worktree_slug="factory-eq-1", pid=10, pgid=10,
            arm_key="rust:sonnet:high:claude", model="sonnet", effort="high", pool="claude",
        )
        self.cold_calls: list[str] = []

    def install_script(self) -> None:
        self.script.parent.mkdir(parents=True, exist_ok=True)
        self.script.write_text("raise SystemExit(0)\n", encoding="utf-8")
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-q", "-m", "gate script")
        self.head_sha = _git(self.repo, "rev-parse", "HEAD")

    def cold_reviewer(self, _prompt: str, _item: object, _diff: str) -> str:
        self.cold_calls.append("cold")
        return json.dumps({"verdict": "approve", "rejection_reason": "none", "notes": "ok"})

    def review(self, *, stage: str = "diff_review", script_run=None):
        item = self.store.get_item("EQ-1")
        assert item is not None

        def run(cmd, *args, **kwargs):
            if str(self.script) in [str(part) for part in cmd]:
                return script_run(cmd, *args, **kwargs)
            return _REAL_RUN(cmd, *args, **kwargs)

        with patch("factory.reviewer.subprocess.run", side_effect=run):
            return review_completed_run(
                config=self.cfg, store=self.store, item=item, run_id="run-eq", worktree_path=self.repo,
                base_sha=self.base_sha, head_sha=self.head_sha, worker_pool="claude", review_stage=stage,
                reviewer_fn=self.cold_reviewer,
            )

    def gate_span(self) -> list[str]:
        return [s["detail"] for s in self.store.list_phase_spans(run_id="run-eq") if s["phase"] == "extended_quality_gate"]

    def assert_mechanical_rejection(self, outcome, *needles: str, rc: int) -> None:
        self.assertEqual(outcome.verdict, "reject")
        self.assertEqual(outcome.reviewer_pool, "mechanical")
        self.assertEqual(outcome.reviewer_model, "extended-quality-gate")
        for needle in needles:
            self.assertIn(needle, outcome.notes)
        self.assertEqual(self.cold_calls, [])
        self.assertEqual(self.gate_span(), [f"rejected:rc={rc}"])
        saved = self.store.latest_review_for_item("EQ-1")
        assert saved is not None
        self.assertEqual((saved["reviewer_pool"], saved["reviewer_model"], saved["verdict"]),
                         ("mechanical", "extended-quality-gate", "reject"))
        self.assertEqual(saved["notes"], outcome.notes)

    def test_timeout_is_a_mechanical_rejection_with_captured_output(self) -> None:
        self.install_script()

        def timed_out(cmd, *_a, **_k):
            raise subprocess.TimeoutExpired(cmd, 30, output=b"partial stdout", stderr=b"slow check \xff stalled")

        outcome = self.review(script_run=timed_out)
        self.assert_mechanical_rejection(outcome, "TimeoutExpired", "timed out after 30", "slow check", "stalled", rc=1)

    def test_timeout_without_captured_output_still_rejects(self) -> None:
        self.install_script()

        def timed_out(cmd, *_a, **_k):
            raise subprocess.TimeoutExpired(cmd, 30)

        outcome = self.review(script_run=timed_out)
        self.assert_mechanical_rejection(outcome, "TimeoutExpired", rc=1)

    def test_launch_failures_are_mechanical_rejections(self) -> None:
        self.install_script()
        for exc in (PermissionError(13, "Permission denied"), FileNotFoundError(2, "No such file or directory"),
                    subprocess.SubprocessError("interpreter crashed")):
            with self.subTest(exc=type(exc).__name__):
                self.store._conn.execute("DELETE FROM phase_spans")
                self.store._conn.execute("DELETE FROM reviews")

                def broken(*_a, _exc=exc, **_k):
                    raise _exc

                outcome = self.review(script_run=broken)
                self.assert_mechanical_rejection(outcome, type(exc).__name__, str(exc), rc=1)

    def test_ordinary_nonzero_refusal_reports_script_output(self) -> None:
        self.install_script()

        def refused(cmd, *_a, **_k):
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="extended-quality: REFUSED: too long\n")

        outcome = self.review(script_run=refused)
        self.assert_mechanical_rejection(outcome, "REFUSED: too long", rc=1)

    def test_clean_success_proceeds_to_cold_review(self) -> None:
        self.install_script()
        outcome = self.review(script_run=lambda cmd, *_a, **_k: subprocess.CompletedProcess(cmd, 0, "", ""))
        self.assertEqual(outcome.verdict, "approve")
        self.assertEqual(self.cold_calls, ["cold"])
        self.assertEqual(self.gate_span(), ["pass"])

    def test_absent_script_skips_gate_and_proceeds_to_cold_review(self) -> None:
        self.assertFalse(self.script.exists())
        outcome = self.review(script_run=lambda *_a, **_k: self.fail("The absent gate script was launched"))
        self.assertEqual(outcome.verdict, "approve")
        self.assertEqual(self.cold_calls, ["cold"])
        self.assertEqual(self.gate_span(), [])

    def test_design_review_skips_gate_even_when_script_exists(self) -> None:
        self.install_script()
        outcome = self.review(
            stage="design_review", script_run=lambda *_a, **_k: self.fail("Design review launched the quality gate"),
        )
        self.assertNotEqual(outcome.reviewer_model, "extended-quality-gate")
        self.assertEqual(self.cold_calls, ["cold"])
        self.assertEqual(self.gate_span(), [])


if __name__ == "__main__":
    unittest.main()
