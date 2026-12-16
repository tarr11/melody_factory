"""Regression tests for Tier-1 Factory audit fixes."""
from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path

from factory.config import PoolConfig
from factory.duty_officer import should_run_duty_audit
from factory.quota import read_codex_session_quota
from factory.retrospective_split import COMPLETION_HOLD, COMPLETION_REPAIR
from factory.reviewer import _part_receipt_state
from factory.self_repair import check_self_repair_diff_safety
from factory.state import FactoryStore


class Tier1AuditFixesTest(unittest.TestCase):
    def test_codex_session_quota_tail_reads_large_jsonl(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            sdir = root / "sessions" / "2026" / "12" / "15"
            sdir.mkdir(parents=True)
            big = sdir / "rollout-big.jsonl"
            ts = 1_797_385_000.0
            # Write > 400 KiB of noise followed by a valid rate_limits event at the tail
            noise = json.dumps({"type": "event", "payload": {"msg": "x" * 1024}}) + "\n"
            tail_event = json.dumps({
                "timestamp": "2026-12-15T18:00:00Z",
                "payload": {
                    "rate_limits": {
                        "primary": {"used_percent": 22.0, "window_minutes": 300, "resets_at": ts + 7200},
                        "secondary": {"used_percent": 17.0, "window_minutes": 10080, "resets_at": ts + 360000},
                    }
                },
            }) + "\n"
            big.write_text(noise * 450 + tail_event, encoding="utf-8")

            pool = PoolConfig(
                pool_id="codex",
                session_dir=root,
                reserve_pct=1.0,
                weekly_reserve_pct=0.0,
                reset_window_hours=5.0,
            )
            snap = read_codex_session_quota(pool, now=ts)
            self.assertIsNotNone(snap)
            assert snap is not None
            self.assertAlmostEqual(snap.remaining_pct, 78.0, places=1)
            self.assertAlmostEqual(snap.weekly_remaining_pct, 83.0, places=1)

    def test_part_receipt_state_unwraps_markdown_fences(self) -> None:
        receipt = "abc123receipt"
        fenced = f"Here is my review:\n```json\n{{\"verdict\": \"approve\", \"rejection_reason\": \"none\", \"notes\": \"ok\", \"reviewed_part\": \"{receipt}\"}}\n```\n"
        self.assertEqual(_part_receipt_state(fenced, receipt), "ok")
        empty_fenced = "```json\n{\"verdict\": \"approve\", \"reviewed_part\": \"\"}\n```"
        self.assertEqual(_part_receipt_state(empty_fenced, receipt), "empty")

    def test_decision_is_blocking_surfaces_split_repair_duty_paused_and_master_red(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = FactoryStore(Path(td) / "factory.sqlite3")
            ts = time.time()
            # 1. Split completion rejection on paused_escalated parent
            store.upsert_item("parent-split", "Parent split", now=ts)
            store.update_item_state("parent-split", status="paused_escalated", park_reason=COMPLETION_HOLD, now=ts)
            ev_split = store.add_inbox_event(
                category="needs_you",
                item="parent-split",
                summary=f"{COMPLETION_REPAIR} deadbeef",
                detail="Missing probe",
                push_notify=True,
                now=ts,
            )
            # 2. Duty Officer _fleet staged self-repair alert
            ev_duty = store.add_inbox_event(
                category="needs_you",
                item="_fleet",
                summary="Duty Officer staged Factory self-repair (123456) for promotion",
                detail="Review branch",
                push_notify=True,
                now=ts,
            )
            # 3. Retrospective paused_diagnosis needs_you alert
            store.upsert_item("diag-item", "Diag item", now=ts)
            store.update_item_state("diag-item", status="paused_diagnosis", park_reason="Auto-split refused at depth 1", now=ts)
            ev_diag = store.add_inbox_event(
                category="needs_you",
                item="diag-item",
                summary="Retrospective stopped diag-item",
                detail="Needs decision",
                push_notify=True,
                now=ts,
            )
            # 4. Master-red budget_trip alert
            store.set_flag("master_deferred_failed", "1", now=ts)
            ev_master = store.add_inbox_event(
                category="budget_trip",
                item="master",
                summary="Master deferred suite failed",
                detail="post-landing red",
                push_notify=True,
                now=ts,
            )

            open_ids = {ev["id"] for ev in store.list_open_needs_you()}
            self.assertIn(ev_split, open_ids)
            self.assertIn(ev_duty, open_ids)
            self.assertIn(ev_diag, open_ids)

            master_row = dict(store._conn.execute("SELECT * FROM inbox_events WHERE id=?", (ev_master,)).fetchone())
            self.assertTrue(store._decision_is_blocking(master_row))
            store.set_flag("master_deferred_failed", "0", now=ts)
            self.assertFalse(store._decision_is_blocking(master_row))
            store.close()

    def test_self_repair_diff_safety_blocks_private_project_hardcodes(self) -> None:
        bad_diff = (
            "--- a/factory/split_review.py\n"
            "+++ b/factory/split_review.py\n"
            "@@ -1,1 +1,2 @@\n"
            "+SPECIAL_ITEM = 'debt-score-split-ir-stage-a-closure'\n"
        )
        err = check_self_repair_diff_safety(["factory/split_review.py", "factory/tests/x_test.py"], bad_diff)
        self.assertIsNotNone(err)
        assert err is not None
        self.assertIn("hardcoded target-project work item", err)

    def test_duty_officer_respects_sleep_mode(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = FactoryStore(Path(td) / "factory.sqlite3")
            store.set_flag("sleep_mode", "sleeping")
            due, reason = should_run_duty_audit(None, store)  # type: ignore[arg-type]
            self.assertFalse(due)
            self.assertEqual(reason, "sleep_mode")
            store.close()


if __name__ == "__main__":
    unittest.main()
