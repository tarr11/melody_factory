"""Idle backlog must get recovery ownership or a current owner intervention."""
import fcntl
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from factory.config import FactoryConfig, load_config, StaleConfigurationError
from factory.dispatcher import Dispatcher
from factory.duty_officer import CONFIG_RELOAD_DEFERRED, run_duty_audit, should_run_duty_audit
from factory.idle_health import reconcile, read, audit_due, AUDIT_DEADLINE_SEC, REPAIR_GRACE_SEC
from factory.split_review import _claim_path
from factory.state import FactoryStore,read_proc_start_ticks


class IdleHealthTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.cfg=FactoryConfig.default_for_root(Path(self.tmp.name))
        self.store=FactoryStore(self.cfg.state_db_path);self.addCleanup(self.store.close)
        self.disp=Dispatcher(self.cfg,self.store)
        self.store.upsert_item('task','Unfinished work',requires_spec=False,now=100)

    def result(self,action,at=170):
        incident=read(self.store)
        self.store.set_flag('last_duty_audit_json',json.dumps({'trigger':'idle:'+incident['key'],
            'at':at,'action':action,'diagnosis':'Exact blocker','fix_scope':'Supported recovery'}))

    def test_idle_gets_prompt_audit_even_after_recent_successful_audit(self):
        reconcile(self.store,now=100)
        self.assertFalse(audit_due(self.store,now=159)[0])
        self.store.set_flag('last_duty_audit_started_at','120')
        self.store.set_flag('last_duty_audit_at','120')
        self.assertTrue(should_run_duty_audit(self.cfg,self.store,now=160)[0])
        self.assertTrue(should_run_duty_audit(self.cfg,self.store,now=160)[1].startswith('idle:'))
        self.store.set_flag('last_duty_audit_started_at','161')
        self.assertEqual(should_run_duty_audit(self.cfg,self.store,now=162),(False,'in_flight_guard'))

    def test_no_progress_healthy_verdict_is_not_accepted_as_resolution(self):
        reconcile(self.store,now=100)
        reason=audit_due(self.store,now=160)[1]
        run_duty_audit(self.disp,force=True,trigger_reason_override=reason,now=160,
            audit_fn=lambda *_:json.dumps({'action':'healthy','diagnosis':'Rows look valid','evidence':'DB read'}))
        state=reconcile(self.store,now=161)
        self.assertEqual(state['state'],'needs_owner')
        self.assertIn('no work resumed',state['summary'])
        self.assertEqual(len(self.store.list_open_needs_you()),1)
        reconcile(self.store,now=162)
        self.assertEqual(len(self.store.list_open_needs_you()),1)

    def test_supported_repair_gets_time_then_routes_if_still_idle(self):
        reconcile(self.store,now=100);self.result('retry_gap_recovery')
        self.assertEqual(reconcile(self.store,now=171)['state'],'repairing')
        self.assertEqual(self.store.list_open_needs_you(),[])
        self.assertEqual(reconcile(self.store,now=170+REPAIR_GRACE_SEC)['state'],'needs_owner')

    def test_progress_clears_incident_and_stale_push_immediately(self):
        reconcile(self.store,now=100);self.result('flag_factory_bug')
        state=reconcile(self.store,now=171)
        self.store.record_run_start(run_id='worker',item='task',worktree_slug='task',round_number=1,
                                    arm_key='test',pid=os.getpid(),pgid=os.getpgrp(),now=172)
        self.assertEqual(self.store.list_open_needs_you(),[])
        self.assertEqual(reconcile(self.store,now=173)['state'],'clear')
        event=self.store._conn.execute('SELECT resolved FROM inbox_events WHERE id=?',(state['event_id'],)).fetchone()
        self.assertEqual(event['resolved'],1)

    def test_existing_decision_covers_only_its_own_root_not_all_idle_work(self):
        self.store.update_item_state('task',status='parked_for_doug',park_reason='Choose storage')
        self.store.add_inbox_event(category='needs_you',item='task',summary='Choose storage',detail='Current question')
        self.assertEqual(reconcile(self.store,now=100)['state'],'awaiting_decision')
        self.assertFalse(audit_due(self.store,now=1000)[0])
        self.store.upsert_item('unexplained','No known blocker',requires_spec=False)
        self.assertEqual(reconcile(self.store,now=1001)['state'],'investigating')
        self.assertTrue(audit_due(self.store,now=1061)[0])

    def test_changed_blocker_invalidates_old_escalation_and_restarts_diagnosis(self):
        reconcile(self.store,now=100);self.result('flag_factory_bug');reconcile(self.store,now=171)
        self.store.update_item_state('task',status='paused_diagnosis',park_reason='New failure')
        self.assertEqual(self.store.list_open_needs_you(),[])
        self.assertEqual(reconcile(self.store,now=172)['state'],'investigating')

    def test_lost_diagnosis_and_unavailable_role_route_instead_of_silent_idle(self):
        reconcile(self.store,now=100)
        self.assertEqual(reconcile(self.store,now=100+AUDIT_DEADLINE_SEC)['state'],'needs_owner')
        self.store.update_item_state('task',status='paused_diagnosis')
        reconcile(self.store,now=2000,diagnosis_available=False)
        result=reconcile(self.store,now=2060,diagnosis_available=False)
        self.assertEqual(result['state'],'needs_owner')
        self.assertIn('No autonomous diagnosis',result['summary'])

    def test_live_landing_is_progress_and_finished_or_deferred_queue_is_not_failure(self):
        self.store.acquire_worktree_lock('_batch_land',item='_batch_land',run_id='landing',pid=os.getpid(),
            pgid=os.getpgrp(),proc_start_ticks=read_proc_start_ticks(os.getpid()),is_pgid_alive=lambda _:True,
            read_proc_ticks=read_proc_start_ticks)
        self.assertEqual(reconcile(self.store,now=100)['state'],'clear')
        self.store.release_worktree_lock('_batch_land')
        self.store.update_item_state('task',status='landed')
        self.store.upsert_item('future','Deferred future project',requires_spec=False)
        self.store.update_item_state('future',status='parked')
        self.assertEqual(reconcile(self.store,now=200)['state'],'clear')

    def test_split_review_only_counts_as_progress_while_claim_is_held(self):
        self.store.update_item_state('task', status='paused_escalated')
        reconcile(self.store, now=100)
        claim = _claim_path(self.store)
        with claim.open('a') as lock:
            self.assertTrue(audit_due(self.store, now=160)[0])
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertFalse(audit_due(self.store, now=160)[0])
            self.assertEqual(reconcile(self.store, now=160)['state'], 'clear')
        self.assertEqual(reconcile(self.store, now=161)['state'], 'investigating')
        self.assertTrue(audit_due(self.store, now=221)[0])

    def test_diagnosis_failure_routes_its_exact_cause(self):
        reconcile(self.store,now=100)
        reason=audit_due(self.store,now=160)[1]
        def fail(*_):raise RuntimeError('reviewer unavailable')
        result=run_duty_audit(self.disp,force=True,trigger_reason_override=reason,now=160,audit_fn=fail)
        self.assertEqual(result['action'],'audit_error')
        self.assertIn('reviewer unavailable',reconcile(self.store,now=161)['summary'])

    def test_feedback_and_escalated_pauses_are_unfinished_work(self):
        for status in ('paused_spec_feedback','paused_escalated'):
            self.store.update_item_state('task',status=status)
            self.assertEqual(reconcile(self.store,now=100)['state'],'investigating')

    def test_ready_predecessor_does_not_hide_dispatchable_successor(self):
        self.store.update_item_state('task',status='ready_to_land',head_sha='reviewed')
        self.store.upsert_item('successor','Can start from reviewed candidate',requires_spec=False)
        self.store.set_item_edges('successor',depends_on=['task'])
        result=reconcile(self.store,now=100)
        self.assertIn('successor',result['roots'])
        with self.store._conn:
            self.store._conn.execute("UPDATE work_items SET requires_landed_dependencies=1 WHERE item='successor'")
        self.assertNotIn('successor',reconcile(self.store,now=101)['roots'])

    def test_orphan_and_cycle_branches_cannot_hide_behind_covered_root(self):
        self.store.update_item_state('task',status='parked_for_doug',park_reason='Choose storage')
        self.store.add_inbox_event(category='needs_you',item='task',summary='Choose storage',detail='Question')
        for item in ('cancelled','orphan','cycle-a','cycle-b'):
            self.store.upsert_item(item,item,requires_spec=False)
        self.store.update_item_state('cancelled',status='cancelled')
        self.store.set_item_edges('orphan',depends_on=['cancelled'])
        self.store.set_item_edges('cycle-a',depends_on=['cycle-b'])
        self.store.set_item_edges('cycle-b',depends_on=['cycle-a'])
        result=reconcile(self.store,now=100)
        self.assertEqual(result['state'],'investigating')
        self.assertTrue({'orphan','cycle-a','cycle-b'}.issubset(result['roots']))

    def test_acknowledging_escalation_without_progress_restarts_diagnosis(self):
        reconcile(self.store,now=100);self.result('flag_factory_bug')
        incident=reconcile(self.store,now=171)
        self.store.resolve_inbox_event(incident['event_id'],'Investigate again')
        self.assertEqual(reconcile(self.store,now=172)['state'],'investigating')
        self.assertEqual(self.store.list_open_needs_you(),[])
        self.assertTrue(audit_due(self.store,now=232)[0])

    def test_one_current_handoff_decision_covers_its_multiple_roots(self):
        from factory.tests.reviewed_handoffs_test import ReviewedHandoffTests
        from factory.reviewed_handoffs import digest
        fixture=ReviewedHandoffTests();fixture.setUp();self.addCleanup(fixture.doCleanups)
        fixture.land('role');fixture.land('timer')
        fixture.store.update_item_state('repair-1',status='cancelled')
        fixture.store.set_item_edges('continuation',depends_on=[])
        for amendment in fixture.payload['amendments']:
            if amendment['item']=='continuation':amendment['depends_on']=[]
        fixture.review_evidence['payload_sha256']=digest(fixture.payload)
        fixture.register()
        result=reconcile(fixture.store,now=100)
        self.assertIn('continuation',result['roots'])
        self.assertEqual(result['state'],'awaiting_decision')

    def test_completed_result_is_consumed_before_another_audit_is_scheduled(self):
        reconcile(self.store,now=100)
        for action in ('healthy','flag_factory_bug','audit_error'):
            self.result(action)
            self.store.set_flag('last_duty_audit_started_at','170')
            self.store.set_flag('last_duty_audit_at','170')
            self.assertFalse(should_run_duty_audit(self.cfg,self.store,now=171)[0])
        self.assertEqual(reconcile(self.store,now=172)['state'],'needs_owner')

    def test_stale_config_during_flat_replacement_retries_after_reload_instead_of_escalating(self):
        cfg_path = Path(self.tmp.name) / "factory.json"
        cfg_path.write_text(json.dumps({
            "repo_root": self.tmp.name,
            "state_db_path": str(self.cfg.state_db_path),
            "pools": {"codex": {}},
        }))
        stale_cfg = load_config(cfg_path)
        disp = Dispatcher(stale_cfg, self.store)
        reconcile(self.store, now=100)
        reason = audit_due(self.store, now=160)[1]

        def route_stale(*_, **__):
            cfg_path.write_text(json.dumps({
                "repo_root": self.tmp.name,
                "state_db_path": str(self.cfg.state_db_path),
                "pools": {"codex": {}, "claude": {"cancelling": True}},
            }))
            stale_cfg.ensure_current_source()

        with patch("factory.flat_split.route", side_effect=route_stale):
            result = run_duty_audit(
                disp,
                force=True,
                trigger_reason_override=reason,
                now=160,
                audit_fn=lambda *_: json.dumps({
                    "action": "route_flat_replacement",
                    "item": "task",
                    "event_id": 1,
                    "review_id": 2,
                    "ruling_id": 3,
                    "diagnosis": "Needs flat replacement",
                    "evidence": "test",
                    "fix_scope": "Split cleanly",
                }),
            )
        self.assertEqual(result["action"], CONFIG_RELOAD_DEFERRED)
        self.assertEqual(self.store.get_flag("last_duty_audit_at"), "0")
        self.assertEqual(reconcile(self.store, now=161)["state"], "repairing")
        self.assertEqual(self.store.list_open_needs_you(), [])
        # Before reload, stale config does not waste a retry.
        self.assertEqual(should_run_duty_audit(stale_cfg, self.store, now=161), (False, "config_reload_pending"))
        # After reload, next tick retries immediately with the original idle trigger.
        reloaded_cfg = load_config(cfg_path)
        self.assertEqual(should_run_duty_audit(reloaded_cfg, self.store, now=162), (True, reason))
        # If reload never recovers within grace, idle health still escalates rather than staying silent.
        self.assertEqual(reconcile(self.store, now=160 + REPAIR_GRACE_SEC)["state"], "needs_owner")
