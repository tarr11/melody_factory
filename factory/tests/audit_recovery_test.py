"""Regression witnesses for the December 11 factory audit."""
from pathlib import Path
import fcntl
import json
import signal
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from factory.tests import duty_officer_test
from factory.duty_officer import run_duty_audit, should_run_duty_audit
from factory.steward import detect_steward_incidents, run_steward_sweep
from factory.proxy import adjudicate_escalation_via_proxy, build_milestone_review_digest

class RecoveryAuditTests(unittest.TestCase):
    def test_duty_pause_hands_evidence_to_steward_without_active_work(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg, store, disp = duty_officer_test.DutyOfficerTests()._make_env(Path(tmp))
            self.addCleanup(store.close)
            store.upsert_item("task", "Task", requires_spec=False, now=1)
            store.update_item_state("task", status="paused_diagnosis", last_failure_sig="gate_rc:1",
                diagnosis_note="[Duty Officer] Split oversized review; evidence: unread appendix", now=2)
            incidents = detect_steward_incidents(cfg, store, now=5000)
            self.assertEqual([i.kind for i in incidents], ['paused_diagnosis'])
            self.assertTrue(should_run_duty_audit(cfg, store, now=5000)[0])
            prompts = []
            def diagnose(incident, prompt):
                prompts.append(prompt)
                return json.dumps(dict(action="rerun", diagnosis="Reviewed appendix", fix_scope="Bounded correction"))
            run_steward_sweep(disp, steward_fn=diagnose, now=5000)
            self.assertIn('Split oversized review; evidence: unread appendix', prompts[0])
            self.assertEqual(store.get_item('task').status, 'queued')

    def test_stale_proxy_escalation_is_not_actionable(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg, store, disp = duty_officer_test.DutyOfficerTests()._make_env(Path(tmp))
            self.addCleanup(store.close)
            store.upsert_item('task', 'Task', requires_spec=False, now=1)
            def proxy(**kwargs):
                def decide(*_):
                    store.update_item_state('task', status='landed', now=12)
                    return json.dumps(dict(action='decide_and_continue', decision_made='Retry task', why='routine', undo_how='revert'))
                return adjudicate_escalation_via_proxy(**kwargs, proxy_fn=decide)
            with patch('factory.proxy.adjudicate_escalation_via_proxy', side_effect=proxy):
                result = run_duty_audit(disp, force=True, now=10, audit_fn=lambda *_: json.dumps(dict(
                    action='escalate_to_doug', item='task', diagnosis='retry', evidence='old run',
                    question_for_doug='Retry?', recommendation='Retry task')))
            self.assertEqual(store.get_item('task').status, 'landed')
            self.assertEqual(result['action'], 'escalation_deferred')
            self.assertFalse(build_milestone_review_digest(store)['unreviewed_proxy_guesses'])
            self.assertEqual(store.list_proxy_decisions()[0]['status'], 'deferred')

    def test_distinct_gap_and_same_prefix_bugs_keep_evidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg, store, disp = duty_officer_test.DutyOfficerTests()._make_env(Path(tmp))
            self.addCleanup(store.close)
            for gap, suffix in ((30, 'A'), (31, 'A'), (31, 'B')):
                run_duty_audit(disp, force=True, now=10000,
                    trigger_reason_override=f'gap_recovery_paused_diagnosis:gap_id={gap}',
                    audit_fn=lambda *_, suffix=suffix: json.dumps(dict(action='flag_factory_bug',
                        diagnosis='same prefix ' * 20 + suffix, evidence=suffix, fix_scope=suffix)))
            events = store.list_inbox_events(unresolved_only=True)
            self.assertEqual(len(events), 3)
            self.assertTrue(all(e['category']=='factory_plumbing' and not e['push_notify'] for e in events))

    def test_cli_starts_without_optional_crypto(self):
        code = """
import sys, importlib.abc
class NoCrypto(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname.startswith('cryptography'):
            raise ModuleNotFoundError('optional crypto unavailable')
sys.meta_path.insert(0, NoCrypto())
from factory.cli import main
main(['--help'])
"""
        result = subprocess.run([sys.executable, '-B', '-c', code],
            cwd=Path(__file__).resolve().parents[2], capture_output=True, text=True, timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_stalled_delivery_dies_and_releases_its_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            code = """
import signal, time, sys
from pathlib import Path
from unittest.mock import patch
from factory import push
alarm = signal.alarm
with patch.object(signal, 'alarm', side_effect=lambda seconds: alarm(1 if seconds else 0)), patch.object(push, 'notify_landings', side_effect=lambda *_: time.sleep(60)):
    push.deliver_pending(Path(sys.argv[1]))
"""
            result = subprocess.run([sys.executable, '-B', '-c', code, str(Path(tmp)/'state.db')],
                cwd=Path(__file__).resolve().parents[2], capture_output=True, timeout=5)
            self.assertEqual(result.returncode, -signal.SIGALRM)
            with (Path(tmp)/'push.lock').open('a') as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_proxy_publication_failure_rolls_back_item_transition(self):
        from types import SimpleNamespace
        from factory.duty_officer import _apply_audited_escalation
        from factory.proxy import ProxyDecision
        import sqlite3
        with tempfile.TemporaryDirectory() as tmp:
            cfg, store, disp = duty_officer_test.DutyOfficerTests()._make_env(Path(tmp))
            self.addCleanup(store.close)
            store.upsert_item('task', 'Task', requires_spec=False)
            store.update_item_state('task', status='paused_diagnosis')
            before = store.get_item('task')
            record = store.record_proxy_decision(item='task', run_id=None, source_role='duty_officer',
                question='retry?', decision_made='retry', why='routine', undo_how='revert', status='deferred')
            with store._conn:
                store._conn.execute("CREATE TRIGGER refuse_publication BEFORE UPDATE ON proxy_decisions BEGIN SELECT RAISE(ABORT, 'injected failure'); END")
            proxy = ProxyDecision(action='decide_and_continue', decision_made='retry', why='routine', undo_how='revert', record_id=record)
            with self.assertRaises(sqlite3.IntegrityError):
                _apply_audited_escalation(disp, SimpleNamespace(item='task'), proxy, {'task': before}, {}, now=100)
            self.assertEqual(store.get_item('task'), before)
            self.assertEqual(store.list_proxy_decisions()[0]['status'], 'deferred')
