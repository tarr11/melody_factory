"""Tests for SQLite Release Plan/Debt Registry, WAL-safe + R2 SigV4 Backup, /plan & /debt UI, and GitHub cleanliness."""

from __future__ import annotations

from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import re
import subprocess
import tempfile
import threading
import unittest
from urllib.request import Request, urlopen

from factory.backup import run_backup_cycle, verify_snapshot_gzip
from factory.config import FactoryConfig
from factory.plan_registry import import_repo_plan_and_debt, validate_plan_registry
from factory.state import FactoryStore
from factory.web import create_web_server
from factory.worker import _ensure_delivery_plan_citation


class PlanRegistryAndR2BackupTests(unittest.TestCase):
    def test_lossless_plan_debt_import_validation_and_readonly_web_tabs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "melody"
            (repo / "docs" / "plan-reviews").mkdir(parents=True)
            (repo / "docs" / "application-platform-delivery.md").write_text(
                "\n".join(
                    [
                        "# Melody capability release plan",
                        "## Releases and current status",
                        "| Release | What someone can do | Status |",
                        "| --- | --- | --- |",
                        "| R1 — Local developer preview | Build and run locally. | Complete. |",
                        "| R5 — Tooling and product | Bind Postgres and Sqlite. | In progress. |",
                        "## R1 — Local developer preview",
                        "| Batch | Outcome | Depends on | State | Remaining changes | Confidence |",
                        "| --- | --- | --- | --- | --- | --- |",
                        "| R1-01 | Base contracts | — | done | 0-0 | low |",
                        "| Item | Change | Owner | Depends on | Done when | State | Remaining | Confidence | Difficulty | Role | Routing reason | Plan review |",
                        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
                        "| R1-01.01 | Initial contract | Owner: open/melody | — | Unit test passes | done | 0-0 | low | routine | implementor | clear | pre-rule |",
                        "## R5 — Tooling and product",
                        "| R5-90 | Engine interface v0 | R1-01 | active | 1-2 | medium |",
                        "| R5-90.01 | Add `A | B` union check | Adapts: [x](../open/x.rs). Owner: open/melody | R1-01.01 | Cargo test passes | active | 1-2 | medium | complex | implementor | core | [astra 2026-12-03](plan-reviews/R5-90.01.md) |",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            (repo / "docs" / "application-platform-debt.md").write_text(
                "\n".join(
                    [
                        "# Debt",
                        "APD-NEW-10 is closed (`Plan-Review: docs/plan-reviews/R5-90.01.md`). Verified by unit test.",
                        "",
                        "| ID | Area | Evidence | Impact | Status |",
                        "| --- | --- | --- | --- | --- |",
                        "| APD-001 | Engine `2 | 6` pipe | `open/melody/src/lib.rs:10` | Minor | Open. Owner: R5-90.01. Removal test: t1 |",
                        "| APD-NEW-10 | Old table entry | `open/x.rs` | None | Open |",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            (repo / "docs" / "release-obligations.json").write_text(
                json.dumps({"allocations": [{"id": "CAT-D01", "release": "R1", "destination": "R1-01"}]}),
                encoding="utf-8",
            )
            (repo / "docs" / "plan-reviews" / "R5-90.01.md").write_text(
                "item: R5-90.01\nreviewer: codex-astra\nbase: " + ("a" * 40) + "\nverdict: approve\nallowed_languages: rust\n\n# Review\n",
                encoding="utf-8",
            )

            cfg = FactoryConfig.default_for_root(root / "factory", repo_root=repo)
            store = FactoryStore(cfg.state_db_path)
            try:
                summary = import_repo_plan_and_debt(store, repo)
                self.assertEqual(summary["releases_count"], 2)
                self.assertEqual(summary["batches_count"], 2)
                self.assertEqual(summary["plan_items_count"], 2)
                self.assertEqual(summary["debt_items_count"], 2)
                self.assertEqual(summary["open_debt_count"], 1)
                self.assertEqual(summary["closed_debt_count"], 1)
                self.assertEqual(summary["obligations_count"], 1)
                self.assertEqual(summary["plan_reviews_count"], 1)

                # Verify backticked pipe `A | B` and `2 | 6` did NOT corrupt cell parsing!
                p_items = {x["item_id"]: x for x in store.list_plan_items()}
                self.assertIn("`A | B`", p_items["R5-90.01"]["change_summary"])
                d_items = {x["debt_id"]: x for x in store.list_debt_items()}
                self.assertIn("`2 | 6`", d_items["APD-001"]["area"])
                self.assertTrue(d_items["APD-NEW-10"]["is_closed"])

                chk = validate_plan_registry(store)
                self.assertTrue(chk["ok"], chk["errors"])

                # Verify _ensure_delivery_plan_citation updates ONLY the final Plan review cell
                cited = _ensure_delivery_plan_citation(
                    repo,
                    item_id="R1-01.01",
                    review_stem="R1-01.01",
                    reviewer_label="codex-astra",
                    review_date="2026-12-03",
                )
                self.assertTrue(cited)
                updated_plan = (repo / "docs" / "application-platform-delivery.md").read_text(encoding="utf-8")
                r1_line = next(ln for ln in updated_plan.splitlines() if ln.startswith("| R1-01.01 |"))
                self.assertTrue(r1_line.endswith("| [codex-astra 2026-12-03](plan-reviews/R1-01.01.md) |"))
                self.assertIn("| clear | [codex-astra 2026-12-03]", r1_line)
            finally:
                store.close()

            server = create_web_server(cfg, host="127.0.0.1", port=0)
            port = server.server_address[1]
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            try:
                for path in ("/plan", "/debt", "/api/plan", "/api/debt"):
                    req = Request(f"http://127.0.0.1:{port}{path}", headers={"Host": f"127.0.0.1:{port}"})
                    with urlopen(req, timeout=5) as resp:
                        self.assertEqual(resp.status, 200)
                        body = resp.read().decode("utf-8")
                        if not path.startswith("/api/"):
                            self.assertNotIn("<form", body.lower())
                        if path == "/plan":
                            self.assertIn("R5-90.01", body)
                        elif path == "/debt":
                            self.assertIn("APD-001", body)
            finally:
                server.shutdown()
                server.server_close()

    def test_wal_safe_snapshot_and_r2_sigv4_upload_and_roundtrip_verify(self) -> None:
        stored_objects: dict[str, bytes] = {}
        seen_auth_headers: list[str] = []

        class FakeR2Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args: object) -> None:
                return

            def do_PUT(self) -> None:  # noqa: N802
                auth = self.headers.get("Authorization", "")
                seen_auth_headers.append(auth)
                length = int(self.headers.get("Content-Length", "0"))
                data = self.rfile.read(length)
                stored_objects[self.path] = data
                self.send_response(HTTPStatus.OK)
                self.end_headers()

            def do_GET(self) -> None:  # noqa: N802
                seen_auth_headers.append(self.headers.get("Authorization", ""))
                if self.path not in stored_objects:
                    self.send_response(HTTPStatus.NOT_FOUND)
                    self.end_headers()
                    return
                blob = stored_objects[self.path]
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Length", str(len(blob)))
                self.end_headers()
                self.wfile.write(blob)

        r2_srv = HTTPServer(("127.0.0.1", 0), FakeR2Handler)
        r2_port = r2_srv.server_address[1]
        t = threading.Thread(target=r2_srv.serve_forever, daemon=True)
        t.start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                cfg = FactoryConfig.default_for_root(root)
                store = FactoryStore(cfg.state_db_path)
                store.upsert_item("BKP-1", "Backup test item", requires_spec=False)
                store.close()

                # 1. Unconfigured R2 still creates & verifies WAL-safe local snapshot cleanly
                res_local = run_backup_cycle(
                    state_db_path=cfg.state_db_path,
                    backup_dir=cfg.effective_backup_dir,
                    env_file=root / "missing.env",
                    require_r2=False,
                )
                self.assertTrue(res_local["local_restore_verified"])
                self.assertEqual(res_local["r2_status"], "skipped_unconfigured")
                self.assertEqual(res_local["table_counts"]["work_items"], 1)

                # 2. Configured R2 signs with AWS4-HMAC-SHA256, uploads 3 objects, and verifies GET round-trip!
                env_file = root / "cloudflare-r2.env"
                secret_val = "super-secret-r2-test-token-do-not-leak"
                env_file.write_text(
                    f"R2_ENDPOINT=http://127.0.0.1:{r2_port}\n"
                    "R2_BUCKET=melody-factory-backups\n"
                    "R2_ACCESS_KEY_ID=AKIATESTKEY123\n"
                    f"R2_SECRET_ACCESS_KEY={secret_val}\n"
                    "R2_PREFIX=prod-factory\n",
                    encoding="utf-8",
                )
                res_r2 = run_backup_cycle(
                    state_db_path=cfg.state_db_path,
                    backup_dir=cfg.effective_backup_dir,
                    env_file=env_file,
                    require_r2=True,
                    verify_r2=True,
                )
                self.assertEqual(res_r2["r2_status"], "uploaded")
                self.assertTrue(res_r2["r2_roundtrip_verified"])
                self.assertIn("/melody-factory-backups/prod-factory/latest.sqlite3.gz", stored_objects)
                self.assertIn("/melody-factory-backups/prod-factory/latest.manifest.json", stored_objects)
                self.assertTrue(any(h.startswith("AWS4-HMAC-SHA256 Credential=AKIATESTKEY123/") for h in seen_auth_headers))
                # Ensure secret key never appears in returned JSON or manifest!
                self.assertNotIn(secret_val, json.dumps(res_r2))
                self.assertNotIn(
                    secret_val,
                    stored_objects["/melody-factory-backups/prod-factory/latest.manifest.json"].decode("utf-8"),
                )
                chk = verify_snapshot_gzip(cfg.effective_backup_dir / "latest.sqlite3.gz")
                self.assertTrue(chk["ok"])
        finally:
            r2_srv.shutdown()
            r2_srv.server_close()

    def test_repository_contains_zero_private_paths_or_embedded_secrets(self) -> None:
        repo_root = Path(__file__).resolve().parents[2]
        if not (repo_root / ".git").exists():
            return
        files = subprocess.run(
            ["git", "-C", str(repo_root), "ls-files"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.splitlines()
        private_re = re.compile(r"(/(?:home|Users)/[A-Za-z0-9._-]+|@gmail\.com|[0-9a-f]{32}\.r2\.cloudflarestorage\.com|R2_SECRET_ACCESS_KEY\s*=\s*['\"]?[A-Za-z0-9]{12,}|CLOUDFLARE_API_TOKEN\s*=\s*['\"]?[A-Za-z0-9_-]{12,}|sk-[A-Za-z0-9_-]{16,}|ghp_[A-Za-z0-9]{20,})")
        leaks: list[str] = []
        for rel in files:
            if rel.endswith("plan_and_backup_test.py"):
                continue
            p = repo_root / rel
            if not p.is_file():
                continue
            for line_no, ln in enumerate(p.read_text(encoding="utf-8", errors="ignore").splitlines(), 1):
                if private_re.search(ln):
                    leaks.append(f"{rel}:{line_no}: {ln.strip()[:120]}")
        self.assertEqual(leaks, [], f"Found private path/secret leak in tracked files: {leaks}")



    def test_all_extracted_prompt_templates_render_cleanly(self) -> None:
        from factory.prompts import list_prompt_files, render_prompt
        files = list_prompt_files()
        self.assertEqual(len(files), 18)
        sample_vars = {
            "scope_context": "{}",
            "recent_retros_text": "(none)",
            "recent_signals_text": "(none)",
            "memory_inventory_text": "(none)",
            "prompt_summary_text": "{}",
            "plan": "plan", "plan_sha": "c"*64, "design": "design",
            "repairs": "none", "previous": "none", "retrospective": False, "inspected_head": "d"*40,
            "repair_item": "GAP-app-1", "gap": "gap", "parent_spec": "parent",
            "parent_diagnosis": "diagnosis", "feedback": "feedback", "authority_specs": "specs",
            "worktree": "/tmp/wt", "proxy_prompt": "proxy", "spec_sha": "a"*64,
            "authority_sha": "b"*64, "spec": "draft", "authority_spec": "parent",
            "item_title": "title", "run_id": "run-1", "round_number": 1, "pool": "codex",
            "model": "astra", "effort": "high", "failure_class": "gate_rc:1", "exit_code": 1,
            "reviews_text": "none", "evidence_text": "none", "prior_retros_text": "none",
            "active_guidance_text": "none",
            "authority_clause": "outcome", "evidence": "receipt", "directions": "directions",
            "rejected_spec": "rejected", "rejections": "rejections",
            "worktree_path": "/tmp/wt",
            "branch_name": "factory/sample",
            "memory_bullet": "",
            "slug": "r5-90-01",
            "max_non_empty_lines": 450,
            "max_bytes": "64,000",
            "factory_pythonpath": "/tmp/factory",
            "allowed_languages": "score, rust",
            "item_id": "R5-90.01",
            "item_title": "Sample item",
            "rejection_reason": "bug",
            "body": "Fix off-by-one.",
            "reason_enum": '"none" | "bug"',
            "receipt_field": "",
            "review_stage": "diff_review",
            "spec_sha256": "a" * 64,
            "spec_block": "item: R5-90.01",
            "atomic_group_context": "",
            "out_of_bounds_ledger": "",
            "design_section": "",
            "claude_md_text": "# rules",
            "memory_section": "",
            "worktree_header": "",
            "diff_stat": "1 file changed",
            "clipped_diff": "+fn ok() {{}}",
            "worktree_line": "",
            "atomic_section": "",
            "oob_section": "",
            "memory_index_text": "",
            "unified_diff": "+fn ok() {{}}",
            "joined_reviews": "[Reviewer #1] bug",
            "incident_kind": "paused_diagnosis",
            "incident_summary": "2 rejections",
            "status": "paused_diagnosis",
            "pipeline_stage": "build",
            "round_count": 2,
            "max_rounds": 4,
            "sibling_items": [],
            "wt_log": "(none)",
            "wt_status": "(clean)",
            "spec_text": "item: R5-90.01",
            "runs_summary": "(none)",
            "rev_summary": "(none)",
            "chair_summary": "(none)",
            "wlog_tail": "(empty)",
            "fleet_telemetry": "(healthy)",
            "repair_history": "## Repair History for demo",
            "source_role": "chair",
            "question": "Which default?",
            "recommendation": "Option A",
            "product_context": "Principles",
            "state_db_path": "/tmp/factory.sqlite3",
            "repo_root": "/tmp/repo",
            "runs_dir": "/tmp/runs",
            "deferred_failed_file": "/tmp/post-landing.failed",
            "factory_repo_root": "/tmp/factory",
            "trigger_reason": "periodic_90m_audit",
            "base_sha": "deadbeef",
            "recurrence_rule_text": "Recurrence rule generated from validator.",
            "item": "R5-90.01", "head_sha": "e" * 40, "binding_rulings": "", "gap_block": "gap",
            "prerequisites": "repair", "worker_report": "nothing left to change", "test_logs": "(none)",
            "receipt": "f" * 64,
        }
        for p in files:
            rendered = render_prompt(p.stem, **sample_vars)
            self.assertTrue(len(rendered) > 80)
        with self.assertRaises(KeyError):
            render_prompt("worker_build", worktree_path="/tmp/wt")


if __name__ == "__main__":
    unittest.main()
