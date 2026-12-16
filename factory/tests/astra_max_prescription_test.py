"""Regression tests for Astra Max's 5-point Factory prescription."""
from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path

from factory.config import FactoryConfig
from factory.duty_officer import _duty_bug_key, should_run_duty_audit
from factory.flat_split import (
    _classify_review,
    _format_prior_revisions,
    _record_revision,
    list_revisions,
)
from factory.idle_health import AUDIT_DEADLINE_SEC, reconcile as reconcile_idle
from factory.retrospective import run_retrospective_for_run
from factory.self_repair import reconcile_self_repair_recoveries, record_pending_recovery
from factory.state import FactoryStore


class AstraMaxPrescriptionTests(unittest.TestCase):
    def test_flat_split_revisions_persist_across_restart_and_feed_next_prompt(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "factory.sqlite3"
            store = FactoryStore(db)
            payload = {"pins": {"item": "DEMO-S2"}, "patches": [{"item": "DEMO-S2-P1"}, {"item": "DEMO-S2-P2"}]}
            review = {"verdict": "reject", "receipt": "abc123", "notes": ["P2 exceeds 200k chars", "P3 misses 2 callers."]}
            v_cls, f_type, norm_notes = _classify_review(review, "abc123")
            self.assertEqual((v_cls, f_type), ("reject", "reviewer_rejected_plan"))
            self.assertIn("P2 exceeds 200k chars", norm_notes)
            self.assertEqual(_classify_review({"verdict": "approve", "receipt": "wrong", "notes": "ok"}, "abc123")[:2], ("malformed", "receipt_mismatch"))

            _record_revision(
                store,
                item="DEMO-S2",
                event_id=101,
                review_id=201,
                ruling_id=301,
                revision=1,
                plan_digest="abc123",
                payload=payload,
                review=review,
                verdict="reject",
                failure_type="reviewer_rejected_plan",
                notes=norm_notes,
                now=100.0,
            )
            store.close()

            # Reopen store to simulate controller restart
            reopened = FactoryStore(db)
            revs = list_revisions(reopened, "DEMO-S2", 101, 201, 301)
            self.assertEqual(len(revs), 1)
            self.assertEqual(revs[0]["verdict"], "reject")
            prompt_block = _format_prior_revisions(revs, guidance="Split P2 along module boundary.")
            self.assertIn("P2 exceeds 200k chars", prompt_block)
            self.assertIn("DEMO-S2-P2", prompt_block)
            self.assertIn("Split P2 along module boundary.", prompt_block)
            reopened.close()

    def test_self_repair_recovery_holds_incident_open_until_item_resumes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = FactoryStore(Path(td) / "factory.sqlite3")
            ts = 1000.0
            store.upsert_item("DEMO-S2", "Slice 2", now=ts)
            store.update_item_state("DEMO-S2", status="paused_diagnosis", park_reason="needs flat plan", now=ts)
            ev_id = store.add_inbox_event(
                category="factory_plumbing",
                item="_fleet",
                summary="Duty Officer flagged Factory bug",
                detail="DEMO-S2 blocked",
                push_notify=False,
                now=ts,
            )
            record_pending_recovery(
                store,
                repair_id="sr-1",
                event_id=ev_id,
                item="DEMO-S2",
                baseline_status="paused_diagnosis",
                commit_sha="deadbeef1234",
                now=ts,
            )
            # Merely changing status to paused_escalated (e.g., installing a plan) is NOT recovery proof yet
            store.update_item_state("DEMO-S2", status="paused_escalated", park_reason="hold", now=ts + 30)
            self.assertEqual(reconcile_self_repair_recoveries(store, now=ts + 60), [])
            ev = store._conn.execute("SELECT resolved FROM inbox_events WHERE id=?", (ev_id,)).fetchone()
            self.assertEqual(ev["resolved"], 0)

            # Once a real post-promotion run starts on DEMO-S2 -> recovery completes & resolves incident
            store.record_run_start(
                run_id="run-demo-s2-r2", item="DEMO-S2", worktree_slug="demo-s2", round_number=2,
                arm_key="standard:astra:high:codex", pid=42, pgid=42, base_sha="b" * 40, now=ts + 120,
            )
            outcomes = reconcile_self_repair_recoveries(store, now=ts + 125)
            self.assertEqual(len(outcomes), 1)
            self.assertEqual(outcomes[0]["status"], "recovered")
            ev2 = store._conn.execute("SELECT resolved, resolution, resolved_at FROM inbox_events WHERE id=?", (ev_id,)).fetchone()
            self.assertEqual(ev2["resolved"], 1)
            self.assertIn("duty_self_repair_recovered:deadbeef1234", ev2["resolution"])
            self.assertAlmostEqual(ev2["resolved_at"], ts + 125, places=1)
            store.close()

    def test_duty_bug_key_stable_across_reworded_prose_for_same_item(self) -> None:
        k1 = _duty_bug_key("DEMO-S2 is stuck on flat split", "Fix flat_split.py", item="DEMO-S2", trigger="zero_landings_in_3h")
        k2 = _duty_bug_key("Completely different wording about DEMO-S2 stall", "Repair flat replacement", item="DEMO-S2", trigger="zero_landings_in_3h")
        self.assertEqual(k1, k2)

    def test_zero_landings_in_3h_uses_landings_table_even_when_empty(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = FactoryStore(Path(td) / "factory.sqlite3")
            ts = 20_000.0
            store.upsert_item("DEMO-S1", "Parent S1", now=ts - 60)
            store.update_item_state("DEMO-S1", status="landed", now=ts - 60)
            store.upsert_item("DEMO-S2", "Active S2", now=ts - 60)
            # Empty landings table must still trigger zero_landings_in_3h (no false fallback to work_items.updated_at)
            due, reason = should_run_duty_audit(None, store, now=ts)  # type: ignore[arg-type]
            self.assertTrue(due)
            self.assertEqual(reason, "zero_landings_in_3h")
            store.close()

    def test_idle_health_respects_active_duty_activity(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = FactoryStore(Path(td) / "factory.sqlite3")
            ts = 5000.0
            store.upsert_item("DEMO-S2", "Paused S2", now=ts)
            store.update_item_state("DEMO-S2", status="paused_diagnosis", park_reason="needs plan", now=ts)
            inc1 = reconcile_idle(store, now=ts, diagnosis_available=True)
            self.assertEqual(inc1["state"], "investigating")
            # Fresh duty_activity within guard window prevents false missed-diagnosis alarm
            store.set_flag("last_duty_audit_started_at", str(ts + AUDIT_DEADLINE_SEC), now=ts + AUDIT_DEADLINE_SEC)
            store.set_flag("duty_activity", "Duty Officer repairing DEMO-S2", now=ts + AUDIT_DEADLINE_SEC)
            inc2 = reconcile_idle(store, now=ts + AUDIT_DEADLINE_SEC + 60, diagnosis_available=True)
            self.assertEqual(inc2["state"], "investigating")
            self.assertIn("currently active", inc2["summary"])
            store.close()

    def test_facilitator_prompt_matches_validator_at_depth_cap(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            store = FactoryStore(root / "factory.sqlite3")
            cfg = FactoryConfig(
                repo_root=root,
                state_db_path=root / "factory.sqlite3",
                worktrees_root=root / "wt",
                score_gaps_dir=root / "gaps",
            )
            ts = 1000.0
            store.upsert_item("S2", "Slice 2", now=ts)
            store.record_run_start(
                run_id="r1", item="S2", worktree_slug="s2", round_number=1,
                arm_key="standard:astra:high:codex", pid=1, pgid=1, base_sha="a" * 40, now=ts,
            )
            store.finish_run_record("r1", status="failed", exit_code=1, failure_class="review_reject:bug", now=ts + 10)
            run = store.get_run("r1")
            seen_prompts: list[str] = []

            def fake_invoke(_cfg, _store, prompt, _run, **_kw):
                seen_prompts.append(prompt)
                return (
                    json.dumps({
                        "timeline": ["Review rejected round 1"],
                        "local_rationality": "Worker missed one caller edge.",
                        "whys": ["W1", "W2", "W3"],
                        "root_cause_class": "item_code",
                        "pattern_key": "missing_caller_edge",
                        "disposition": "item_fix",
                        "disposition_note": "Fix the missing caller edge in round 2.",
                        "actions": [{"category": "mitigation", "owner": "worker", "description": "Update caller edge."}],
                    }),
                    "codex",
                    "astra",
                )

            res = run_retrospective_for_run(cfg, store, run, invoke=fake_invoke)
            self.assertEqual(res["disposition"], "item_fix")
            self.assertEqual(len(seen_prompts), 1)
            self.assertIn("`item_fix` IS permitted", seen_prompts[0])
            self.assertNotIn("mechanically forbidden", seen_prompts[0])
            store.close()


if __name__ == "__main__":
    unittest.main()
