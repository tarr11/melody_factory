"""Tests for Review Chair (Scope & Altitude Arbiter): overruling weeds, upholding real bugs, and persisting out-of-bounds ledger."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from factory.config import FactoryConfig, PoolConfig
from factory.reviewer import review_completed_run
from factory.spec import validate_acceptance_spec
from factory.state import FactoryStore
from factory.web_detail import build_item_detail_payload, render_item_detail_page
from factory.worker import write_worker_brief


def _init_repo(root: Path) -> tuple[Path, str, str]:
    repo = root / "repo"
    subprocess.run(["git", "init", "-b", "master", str(repo)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.com"], check=True)
    (repo / "CLAUDE.md").write_text("# Rules\n", encoding="utf-8")
    (repo / "docs" / "designs").mkdir(parents=True)
    (repo / "docs" / "designs" / "eng.md").write_text("# Draft v0\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "base"], check=True)
    base_sha = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()

    (repo / "docs" / "designs" / "eng.md").write_text("# Clean Architecture\n\n## Back-of-the-Envelope & Concurrency\n| A | B |\n|---|---|\n| 1 | 1 |\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "update"], check=True)
    head_sha = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
    return repo, base_sha, head_sha


def _spec_text() -> str:
    return "\n".join(
        [
            "item: eng",
            "melody_class: architectural_design",
            "allowed_languages: docs",
            "## Outcome",
            "Define Public Engine Interface v0 seven-method trait.",
            "Specify Score release operator boundaries.",
            "Document Stage 1-5 deletion exit criteria.",
            "## Non-goals",
            "- Never put SQL ASTs in the public engine interface.",
            "- Never add `.rs` files under `open/control/`.",
            "- Never invent pre-launch state migrations.",
            "## Sketch",
            "```score",
            "release Prod for App {",
            "  use { Sqlite, LocalServer }",
            "}",
            "```",
        ]
    )


class ReviewChairTests(unittest.TestCase):
    def test_chair_flips_all_out_of_bounds_weeds_to_immediate_approve(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, base_sha, head_sha = _init_repo(root)
            cfg = FactoryConfig(
                state_db_path=root / "factory.sqlite3",
                worktrees_root=root / "wts",
                score_gaps_dir=root / "gaps",
                runs_dir=root / "runs",
                repo_root=repo,
                pools={"codex": PoolConfig("codex"), "claude": PoolConfig("claude")},
            )
            store = FactoryStore(cfg.state_db_path)
            try:
                store.upsert_item("eng", "Engine v0", pipeline_stage="design")
                spec = validate_acceptance_spec(_spec_text(), approved_by="Doug")
                store.attach_spec(spec)
                row = store.get_item("eng")
                assert row is not None

                # Cold reviewer nitpicks internal SQLite PRAGMA weeds -> Chair rules out_of_bounds -> flips to approve!
                out = review_completed_run(
                    config=cfg,
                    store=store,
                    run_id="run-eng-1",
                    item=row,
                    base_sha=base_sha,
                    head_sha=head_sha,
                    worktree_path=repo,
                    worker_pool="codex",
                    review_stage="design_review",
                    reviewer_fn=lambda *_: json.dumps(
                        {
                            "multiply_n_and_rtt_flaws": [],
                            "concurrency_and_crash_bugs": ["SQLite PRAGMA checkpoint_fullfsync flag order not listed."],
                            "redundant_layers_or_stepping_stones": [],
                            "spec_or_thesis_conflicts": [],
                            "verdict": "reject",
                            "rejection_reason": "bug",
                            "notes": "PRAGMA checkpoint_fullfsync order missing.",
                        }
                    ),
                    chair_fn=lambda *_: json.dumps(
                        {
                            "upheld": [],
                            "out_of_bounds": [
                                {
                                    "topic": "sqlite-pragma-micro-flags",
                                    "finding": "PRAGMA checkpoint_fullfsync order missing",
                                    "why_out_of_bounds": "Driver implementation detail belonging to Stage 2 sqlite.rs and melody engine test, not the v0 interface design.",
                                }
                            ],
                            "escalate": None,
                            "rejection_reason": "none",
                            "summary": "All reviewer findings were Stage 2 driver PRAGMA weeds; architecture is sound.",
                        }
                    ),
                )
                self.assertTrue(out.approved)
                self.assertEqual(out.verdict, "approve")
                self.assertEqual(out.rejection_reason, "none")

                settled = store.settled_out_of_bounds_topics("eng", spec_sha256=spec.spec_sha256)
                self.assertEqual(len(settled), 1)
                self.assertEqual(settled[0]["topic"], "sqlite-pragma-micro-flags")
            finally:
                store.close()

    def test_chair_filters_mixed_findings_persists_oob_to_brief_and_renders_in_ui(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, base_sha, head_sha = _init_repo(root)
            cfg = FactoryConfig(
                state_db_path=root / "factory.sqlite3",
                worktrees_root=root / "wts",
                score_gaps_dir=root / "gaps",
                runs_dir=root / "runs",
                repo_root=repo,
                pools={"codex": PoolConfig("codex"), "claude": PoolConfig("claude")},
            )
            store = FactoryStore(cfg.state_db_path)
            try:
                store.upsert_item("eng", "Engine v0", pipeline_stage="design")
                spec = validate_acceptance_spec(_spec_text(), approved_by="Doug")
                store.attach_spec(spec)
                store.record_run_start(
                    run_id="run-eng-mix",
                    item="eng",
                    worktree_slug="eng",
                    round_number=1,
                    arm_key="architectural_design:codex:astra:xhigh",
                    pid=12345,
                    pgid=12345,
                    stage="design",
                    model="astra",
                    effort="xhigh",
                    pool="codex",
                    base_sha=base_sha,
                )
                row = store.get_item("eng")
                assert row is not None

                out = review_completed_run(
                    config=cfg,
                    store=store,
                    run_id="run-eng-mix",
                    item=row,
                    base_sha=base_sha,
                    head_sha=head_sha,
                    worktree_path=repo,
                    worker_pool="codex",
                    review_stage="design_review",
                    reviewer_fn=lambda *_: json.dumps(
                        {
                            "multiply_n_and_rtt_flaws": ["Guarded roots excluded from internal 64-savepoint optimization."],
                            "concurrency_and_crash_bugs": ["Schema migration has no init intent on EngineSessionV0."],
                            "redundant_layers_or_stepping_stones": [],
                            "spec_or_thesis_conflicts": [],
                            "verdict": "reject",
                            "rejection_reason": "bug",
                            "notes": "Two issues.",
                        }
                    ),
                    chair_fn=lambda *_: json.dumps(
                        {
                            "upheld": [
                                {
                                    "finding": "Schema migration has no init intent",
                                    "directive": "Add Migrate to InitRequestV0 so Operator applies sealed migrations through EngineSessionV0::init.",
                                }
                            ],
                            "out_of_bounds": [
                                {
                                    "topic": "sqlite-guarded-savepoint-batching",
                                    "finding": "Guarded roots excluded from 64-savepoint batching",
                                    "why_out_of_bounds": "Internal driver batching optimization inside sqlite.rs; does not change EngineSessionV0.",
                                }
                            ],
                            "escalate": None,
                            "rejection_reason": "bug",
                            "summary": "Upheld missing Migrate init intent; overruled internal savepoint batching optimization.",
                        }
                    ),
                )
                self.assertFalse(out.approved)
                self.assertIn("Add Migrate to InitRequestV0", out.notes)
                self.assertNotIn("64-savepoint", out.notes)

                # Next round's worker brief receives ONLY the upheld directive + the settled out-of-bounds ledger!
                settled = store.settled_out_of_bounds_topics("eng", spec_sha256=spec.spec_sha256)
                brief = write_worker_brief(
                    config=cfg,
                    run_id="run-eng-r2",
                    row=store.get_item("eng"),
                    worker_packet="role: architect_design\n",
                    worktree_path=repo,
                    branch_name="factory/eng",
                    prior_review=store.latest_review_for_item("eng"),
                    settled_out_of_bounds=settled,
                ).read_text(encoding="utf-8")
                self.assertIn("Settled Out-of-Bounds Topics", brief)
                self.assertIn("sqlite-guarded-savepoint-batching", brief)
                self.assertIn("Add Migrate to InitRequestV0", brief)

                # Verify :8780 UI attempt card renders Chair summary and ruled-out-of-bounds list
                store.finish_run_record("run-eng-mix", status="failed", exit_code=1, head_sha=head_sha)
                detail = build_item_detail_payload(cfg, store, "eng")
                assert detail is not None
                html_page = render_item_detail_page(detail, csrf_token="tok")
                self.assertIn("Chair ruled out of bounds:", html_page)
                self.assertIn("sqlite-guarded-savepoint-batching", html_page)
            finally:
                store.close()



    def test_reject_preserves_all_structured_findings_into_chair_prompt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, base_sha, head_sha = _init_repo(root)
            cfg = FactoryConfig(
                state_db_path=root / "factory.sqlite3",
                worktrees_root=root / "wts",
                score_gaps_dir=root / "gaps",
                runs_dir=root / "runs",
                repo_root=repo,
                pools={"codex": PoolConfig("codex"), "claude": PoolConfig("claude")},
            )
            store = FactoryStore(cfg.state_db_path)
            try:
                store.upsert_item("eng", "Engine v0", pipeline_stage="design")
                spec = validate_acceptance_spec(_spec_text(), approved_by="Doug")
                store.attach_spec(spec)
                row = store.get_item("eng")
                assert row is not None

                seen_chair_prompts: list[str] = []

                def capture_chair(prompt_txt: str, _it: object) -> str:
                    seen_chair_prompts.append(prompt_txt)
                    return json.dumps(
                        {
                            "upheld": [
                                {"finding": "Finding B", "directive": "Fix B"},
                                {"finding": "Finding C", "directive": "Fix C"},
                            ],
                            "out_of_bounds": [
                                {"topic": "finding-a-oob", "finding": "Finding A", "why_out_of_bounds": "Stage 2 detail"}
                            ],
                            "escalate": None,
                            "rejection_reason": "bug",
                            "summary": "Ruled on all 3 structured findings in one pass.",
                        }
                    )

                out = review_completed_run(
                    config=cfg,
                    store=store,
                    run_id="run-eng-holistic",
                    item=row,
                    base_sha=base_sha,
                    head_sha=head_sha,
                    worktree_path=repo,
                    worker_pool="codex",
                    review_stage="design_review",
                    reviewer_fn=lambda *_: json.dumps(
                        {
                            "multiply_n_and_rtt_flaws": ["Finding A: N+1 query inside loop."],
                            "concurrency_and_crash_bugs": ["Finding B: Proof consumed before fallible render."],
                            "redundant_layers_or_stepping_stones": [],
                            "spec_or_thesis_conflicts": ["Finding C: <web-markdown> blocked by hyphen rule."],
                            "verdict": "reject",
                            "rejection_reason": "bug",
                            "notes": "Summary headline only.",
                        }
                    ),
                    chair_fn=capture_chair,
                )
                self.assertEqual(len(seen_chair_prompts), 1)
                self.assertIn("Finding A: N+1 query inside loop.", seen_chair_prompts[0])
                self.assertIn("Finding B: Proof consumed before fallible render.", seen_chair_prompts[0])
                self.assertIn("Finding C: <web-markdown> blocked by hyphen rule.", seen_chair_prompts[0])
                self.assertFalse(out.approved)
                self.assertIn("Fix B", out.notes)
                self.assertIn("Fix C", out.notes)
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
