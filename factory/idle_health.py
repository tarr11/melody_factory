"""Zero productive activity with unfinished work is an owned Factory incident."""
from __future__ import annotations
import hashlib
import json
import time
from .state import is_landing_capacity_notice, is_proc_zombie, read_proc_start_ticks

IDLE_GRACE_SEC = 60
AUDIT_DEADLINE_SEC = 17 * 60
REPAIR_GRACE_SEC = 5 * 60
_FLAG = 'idle_health'


def read(store):
    return json.loads(store.get_flag(_FLAG) or '{}')


def active_investigation(store):
    """A request for diagnosis is not evidence that an investigator is running."""
    for key in ('steward_activity', 'duty_activity'):
        activity = json.loads(store.get_flag(key) or '{}')
        pid, ticks = activity.get('pid'), activity.get('proc_start_ticks')
        if (pid and ticks is not None and read_proc_start_ticks(pid) == ticks
                and not is_proc_zombie(pid)):
            return activity
    return None


def _snapshot(store, ts):
    if store.get_flag("sleep_mode", "off") in {"draining", "sleeping"}:
        return None
    items = store.list_items()
    unfinished = [r for r in items if r.status in {
        'queued','running','reviewing','ready_to_land','paused_diagnosis','paused_spec_feedback',
        'paused_escalated','parked_score_gap','parked_for_doug'
    } or (r.status == 'parked' and r.on_milestone)]
    followups = {r['item'] for r in store._conn.execute("SELECT item FROM completion_handoffs WHERE outcome='needs_owner'")}
    unfinished += [r for r in items if r.status == 'landed' and r.item in followups]
    linked = {r['next_item'] for r in store._conn.execute("SELECT next_item FROM completion_handoffs WHERE outcome='continue'")}
    present = {r.item for r in unfinished}
    unfinished += [r for r in items if r.item in linked and r.item not in present
                   and r.status not in {'landed', 'cancelled', 'abandoned'}]
    if not unfinished or store.list_active_runs():
        return None
    from .split_review import split_review_in_flight
    if split_review_in_flight(store):
        return None
    lock = store._conn.execute("SELECT * FROM worktree_locks WHERE worktree_slug='_batch_land'").fetchone()
    if (lock and lock['proc_start_ticks'] is not None
            and read_proc_start_ticks(lock['pid']) == lock['proc_start_ticks'] and not is_proc_zombie(lock['pid'])):
        return None
    if store._conn.execute('SELECT 1 FROM gap_recoveries WHERE lease_token IS NOT NULL AND lease_until>? LIMIT 1',(ts,)).fetchone():
        return None
    by_id = {r.item:r for r in items}
    from .dispatcher import Dispatcher
    root_ids, visited = set(), set()
    def visit(row, path):
        if row.item in path:
            root_ids.update(path[path.index(row.item):])
            return
        if row.item in visited:
            return
        blockers = []
        for dep in row.depends_on:
            target = by_id.get(dep)
            satisfied = (target is not None and target.status == 'landed') if row.requires_landed_dependencies else Dispatcher._is_dep_satisfied_for_start(target)
            if satisfied:
                continue
            if target is None or target.status in {'cancelled','abandoned'}:
                root_ids.add(row.item)
            else:
                blockers.append(target)
        if not blockers:
            root_ids.add(row.item)
        for target in blockers:
            visit(target, path + [row.item])
        visited.add(row.item)
    for row in unfinished:
        visit(row, [])
    roots = [by_id[i] for i in sorted(root_ids)]
    facts = [(r.item,r.status,r.spec_sha256,r.hold_landing,r.park_reason,list(r.depends_on)) for r in roots]
    key = hashlib.sha256(json.dumps(facts,sort_keys=True).encode()).hexdigest()
    return key, [r.item for r in roots]


def decision_is_current(store, event_id, *, now=None):
    incident = read(store)
    if incident.get('event_id') != event_id:
        return None
    snapshot = _snapshot(store,time.time() if now is None else now)
    return bool(snapshot and snapshot[0] == incident.get('key') and incident.get('state') == 'needs_owner')


def _save(store, incident, ts):
    store._conn.execute('''INSERT INTO factory_flags(key,value,updated_at) VALUES(?,?,?)
        ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at''',
        (_FLAG,json.dumps(incident,sort_keys=True),ts))


def reconcile(store, *, now=None, diagnosis_available=True):
    """Called after normal tick work; never releases a hold or changes product scope."""
    ts = time.time() if now is None else now
    snapshot = _snapshot(store,ts)
    old = read(store)
    with store._conn:
        store._conn.execute('BEGIN IMMEDIATE')
        if not snapshot or old.get('key') != snapshot[0]:
            if old.get('event_id'):
                store._conn.execute('UPDATE inbox_events SET resolved=1,resolution=?,resolved_at=? WHERE id=?',
                    ('Productive work resumed or blocking state changed',ts,old['event_id']))
            old = {}
        if not snapshot:
            incident = {'state':'clear','summary':'Productive work is running or no unfinished work remains.'}
            _save(store,incident,ts)
            return incident
        key, roots = snapshot
        events = [e for e in store.list_open_needs_you() if e['id'] != old.get('event_id')]
        covered = {e['item'] for e in events}
        for event in events:
            handoff = store._conn.execute('SELECT payload_json FROM reviewed_handoffs WHERE event_id=?', (event['id'],)).fetchone()
            if handoff:
                payload = json.loads(handoff['payload_json'])
                covered.update(p['item'] for p in payload['candidates'] + payload['amendments'])
        if any(is_landing_capacity_notice(e) for e in events):
            covered.update(row.item for row in store.list_items()
                           if row.item in roots and row.status == 'ready_to_land'
                           and not row.hold_landing and store.landing_review(row))
        incident = old or {'key':key,'since':ts,'roots':roots,'state':'investigating',
                          'summary':'Factory is idle with unfinished work. Diagnosis is requested from the Duty Officer.'}
        if incident.get('state') == 'needs_owner':
            event = store._conn.execute('SELECT resolved FROM inbox_events WHERE id=?', (incident.get('event_id'),)).fetchone()
            if not event or event['resolved']:
                incident = {'key':key,'since':ts,'roots':roots,'state':'investigating',
                            'summary':'Factory is still idle after the intervention was acknowledged. Diagnosis is restarting.'}
        if set(roots).issubset(covered):
            incident.update(state='awaiting_decision',summary='Factory is idle, blocked on the decisions shown below.')
            _save(store,incident,ts)
            return incident
        if incident['state'] == 'awaiting_decision':
            incident.update(state='investigating',since=ts,summary='Factory is idle. Diagnosis is requested for the remaining blockers.')
        audit = json.loads(store.get_flag('last_duty_audit_json') or '{}')
        duty_started = float(store.get_flag('last_duty_audit_started_at') or 0)
        duty_act_raw = (store.get_flag('duty_activity') or '').strip()
        duty_busy = False
        if duty_act_raw and (ts - duty_started) < 1020.0:
            try:
                act_obj = json.loads(duty_act_raw)
            except ValueError:
                act_obj = None
            if isinstance(act_obj, dict) and act_obj.get('pid'):
                from .state import is_proc_zombie, read_proc_start_ticks
                d_pid = int(act_obj['pid'])
                d_ticks = act_obj.get('proc_start_ticks')
                cur_ticks = read_proc_start_ticks(d_pid)
                duty_busy = (
                    cur_ticks is not None
                    and (d_ticks is None or cur_ticks == int(d_ticks))
                    and not is_proc_zombie(d_pid)
                )
            else:
                duty_busy = True
        from .duty_officer import FLAT_REPLACEMENT_RECOVERY
        from .flat_split import route_in_flight
        same_audit = (
            audit.get('at', 0) >= incident['since']
            and (
                audit.get('trigger') == 'idle:' + key
                or (
                    str(audit.get('trigger') or '').startswith(('zero_landings_in_3h', 'paused_items_without_progress'))
                    and audit.get('item') in roots
                )
                or (audit.get('trigger') == FLAT_REPLACEMENT_RECOVERY and audit.get('item') in roots)
            )
        )
        reason = None
        if route_in_flight(store):
            if incident['state'] != 'needs_owner':
                incident.update(state='investigating', summary='Factory is idle. A flat replacement plan is in progress.')
        elif same_audit:
            action = audit.get('action')
            if action in {'enqueue_master_fix', 'retry_gap_recovery', 'pause_and_flag_item', 'route_flat_replacement'}:
                if ts - audit['at'] < REPAIR_GRACE_SEC:
                    incident.update(state='repairing', summary='Factory is idle. Waiting for the attempted recovery to resume work.')
                else:
                    reason = 'The attempted repair did not resume work. ' + audit.get('diagnosis', '')
            else:
                reason = (audit.get('diagnosis') or 'The Duty Officer could not resume work.')
                if action == 'healthy':
                    reason = 'The Duty Officer reported healthy, but no work resumed. ' + reason
        elif duty_busy:
            incident.update(state='investigating', summary='Factory is idle. Duty Officer diagnosis/repair is currently active.')
        elif ts - incident['since'] >= AUDIT_DEADLINE_SEC:
            reason = 'The Duty Officer did not complete a diagnosis within its deadline.'
        elif not diagnosis_available and ts - incident['since'] >= IDLE_GRACE_SEC:
            reason = 'No autonomous diagnosis worker is configured.'
        if reason and incident.get('state') != 'needs_owner':
            summary = 'Factory is idle and needs intervention: ' + reason[:240]
            event = store._add_inbox_event_tx(category='needs_you',item='_fleet',summary=summary,
                detail=json.dumps({'incident':key,'blocked_items':roots,'diagnosis':reason,
                                   'audit':audit if same_audit else None},sort_keys=True),push_notify=True,now=ts)
            incident.update(state='needs_owner',summary=summary,event_id=event)
        elif reason and same_audit and incident.get('state') == 'needs_owner' and 'did not complete a diagnosis' in str(incident.get('summary') or ''):
            summary = 'Factory is idle and needs intervention: ' + reason[:240]
            incident['summary'] = summary
            if incident.get('event_id'):
                store._conn.execute(
                    'UPDATE inbox_events SET summary=?, detail=? WHERE id=? AND resolved=0',
                    (summary, json.dumps({'incident': key, 'blocked_items': roots, 'diagnosis': reason, 'audit': audit}, sort_keys=True), incident['event_id']),
                )
        _save(store,incident,ts)
        return incident


def audit_due(store, *, now=None):
    ts = time.time() if now is None else now
    incident = read(store)
    snapshot = _snapshot(store,ts)
    if (not snapshot or snapshot[0] != incident.get('key')
            or incident.get('state') != 'investigating'
            or ts - incident.get('since',ts) < IDLE_GRACE_SEC):
        return False, ''
    result = json.loads(store.get_flag('last_duty_audit_json') or '{}')
    if result.get('trigger') == 'idle:' + snapshot[0] and result.get('at',0) >= incident['since']:
        return False, ''
    return True, 'idle:' + snapshot[0]
