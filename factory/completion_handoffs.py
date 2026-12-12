"""A design landing owes an explicit next step; it is not feature completion.

Reuses work-item dependencies and owner inbox notifications. This owner never
approves a spec, starts a worker, or expands the authorized product scope.
"""
from __future__ import annotations
import time


def _design(row):
    return bool(row and row.status == 'landed' and row.design_sha256 and row.design_approved_by
                and tuple(row.allowed_languages) == ('docs',) and row.spec_sha256 and row.head_sha)


def _successor(store, item):
    handoff = store._conn.execute('SELECT * FROM completion_handoffs WHERE item=?', (item,)).fetchone()
    if not handoff or not handoff['next_item']:
        return None
    row = store.get_item(handoff['next_item'])
    return row if (row and row.spec_approved_by and row.spec_sha256 == handoff['next_spec_sha']
        and item in row.depends_on and row.status not in {'cancelled', 'abandoned'}) else None


def decision_is_current(store, event_id):
    handoff = store._conn.execute('SELECT * FROM completion_handoffs WHERE event_id=?', (event_id,)).fetchone()
    if not handoff:
        return None
    row = store.get_item(handoff['item'])
    return bool(handoff['outcome'] == 'needs_owner' and _design(row)
                and row.spec_sha256 == handoff['spec_sha'] and row.head_sha == handoff['head_sha']
                and row.design_sha256 == handoff['design_sha']
                and _successor(store, row.item) is None)


def register_design(store, item, *, now=None):
    ts = time.time() if now is None else now
    with store._conn:
        store._conn.execute('BEGIN IMMEDIATE')
        row = store.get_item(item)
        if not _design(row):
            return
        old = store._conn.execute('SELECT * FROM completion_handoffs WHERE item=?', (item,)).fetchone()
        same = old and old['spec_sha'] == row.spec_sha256 and old['head_sha'] == row.head_sha and old['design_sha'] == row.design_sha256
        if same and old['outcome'] == 'complete':
            return
        successor = _successor(store, item) if same else None
        if same and ((successor and old['outcome'] == 'continue' and old['next_item'] == successor.item)
                     or (not successor and old['outcome'] == 'needs_owner' and old['event_id']
                         and store._conn.execute('SELECT 1 FROM inbox_events WHERE id=? AND resolved=0', (old['event_id'],)).fetchone())):
            return
        if old and old['event_id']:
            store._conn.execute("UPDATE inbox_events SET resolved=1,resolution=?,resolved_at=? WHERE id=?",
                ('Next step authorized or design superseded', ts, old['event_id']))
        event = None
        if successor:
            outcome, next_item = 'continue', successor.item
            evidence = 'Continuing through approved work item ' + successor.item
        else:
            outcome, next_item = 'needs_owner', None
            evidence = ('The reviewed design has landed; implementation has not been authorized by this design item. '
                'Approve preparation of a reviewed implementation plan, or confirm that the design document is the final deliverable. '
                'Planning means documenting bounded build tasks, prerequisites, estimates and acceptance specs; it does not authorize construction.')
            question = 'Design ready: approve implementation planning or close as design-only?'
            # Optional next-stage wording belongs to the exact approved source spec.
            for line in (row.spec_text or '').splitlines():
                if line.startswith('completion_question:') and line.partition(':')[2].strip():
                    question = line.partition(':')[2].strip()
                if line.startswith('completion_detail:') and line.partition(':')[2].strip():
                    evidence = line.partition(':')[2].strip()
            event = store._add_inbox_event_tx(category='needs_you', item=item,
                summary=question, detail=evidence, push_notify=True, now=ts)
        store._conn.execute("""INSERT INTO completion_handoffs VALUES(?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(item) DO UPDATE SET spec_sha=excluded.spec_sha,head_sha=excluded.head_sha,
            design_sha=excluded.design_sha,outcome=excluded.outcome,next_item=excluded.next_item,next_spec_sha=excluded.next_spec_sha,event_id=excluded.event_id,
            evidence=excluded.evidence,updated_at=excluded.updated_at""",
            (item,row.spec_sha256,row.head_sha,row.design_sha256,outcome,next_item,successor.spec_sha256 if successor else None,event,evidence,ts))


def close_design_only(store, item, *, spec_sha, head_sha, evidence, now=None):
    """Trusted operator records the user's explicit decision that design is the goal."""
    if not evidence.strip():
        raise ValueError('Explicit completion decision evidence required')
    ts = time.time() if now is None else now
    with store._conn:
        store._conn.execute('BEGIN IMMEDIATE')
        row = store.get_item(item)
        handoff = store._conn.execute('SELECT * FROM completion_handoffs WHERE item=?', (item,)).fetchone()
        if (not _design(row) or not handoff or row.spec_sha256 != spec_sha or row.head_sha != head_sha
                or handoff['spec_sha'] != spec_sha or handoff['head_sha'] != head_sha
                or handoff['design_sha'] != row.design_sha256):
            raise ValueError('Stale design completion decision')
        if _successor(store, item):
            raise ValueError('Authorized continuation already exists')
        store._conn.execute("UPDATE completion_handoffs SET outcome='complete',evidence=?,updated_at=? WHERE item=?",
            (evidence,ts,item))
        if handoff['event_id']:
            store._conn.execute("UPDATE inbox_events SET resolved=1,resolution=?,resolved_at=? WHERE id=?",
                (evidence,ts,handoff['event_id']))


def continue_with(store, item, next_item, *, spec_sha, head_sha, next_spec_sha, evidence, now=None):
    """Explicit authorized continuation, not an inference from arbitrary DAG edges."""
    if not evidence.strip() or item == next_item:
        raise ValueError('Explicit continuation authorization required')
    ts = time.time() if now is None else now
    with store._conn:
        store._conn.execute('BEGIN IMMEDIATE')
        source, target = store.get_item(item), store.get_item(next_item)
        handoff = store._conn.execute('SELECT * FROM completion_handoffs WHERE item=?', (item,)).fetchone()
        if (not _design(source) or not handoff or source.spec_sha256 != spec_sha or source.head_sha != head_sha
                or handoff['spec_sha'] != spec_sha or handoff['head_sha'] != head_sha
                or handoff['design_sha'] != source.design_sha256 or not target or not target.spec_approved_by
                or not next_spec_sha or target.spec_sha256 != next_spec_sha or item not in target.depends_on
                or target.status in {'cancelled', 'abandoned'}):
            raise ValueError('Stale or unauthorized design continuation')
        store._conn.execute("UPDATE completion_handoffs SET outcome='continue',next_item=?,next_spec_sha=?,evidence=?,updated_at=? WHERE item=?",
            (next_item,target.spec_sha256,evidence,ts,item))
        if handoff['event_id']:
            store._conn.execute("UPDATE inbox_events SET resolved=1,resolution=?,resolved_at=? WHERE id=?",
                (evidence,ts,handoff['event_id']))


def reconcile(store, *, now=None):
    ts = time.time() if now is None else now
    cutoff = store.get_flag('completion_handoff_cutover')
    if not cutoff:
        store.set_flag('completion_handoff_cutover', str(ts), now=ts)
        cutoff = str(ts)
    # Recover a crash between landing finalization and notification registration.
    ids = {r['item'] for r in store._conn.execute('SELECT item FROM completion_handoffs')}
    ids.update(r['item'] for r in store._conn.execute("SELECT item FROM work_items WHERE status='landed' AND updated_at>=?", (float(cutoff),)))
    for item in sorted(ids):
        register_design(store, item, now=ts)


def page_payload(store, item):
    row = store._conn.execute('SELECT * FROM completion_handoffs WHERE item=?', (item,)).fetchone()
    if not row:
        return None
    result = dict(row)
    successor = store.get_item(result['next_item']) if result['next_item'] else None
    result['next_title'] = (successor.human_summary or successor.title) if successor else None
    result['next_status'] = successor.status if successor else None
    return result
