"""Exact owner decisions connect reviewed deliverables to existing dispatch/landing.

The manifest is data, never commands. An independent reviewer attests its full
hash (including replacement specs) before registration. This trusted operator
interface records that evidence; neither a review nor a proxy grants approval.
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from dataclasses import replace

from .spec import compute_spec_sha256, validate_acceptance_spec


def encoded(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def digest(value):
    return hashlib.sha256(encoded(value).encode()).hexdigest()


def _record(store, identity, action, evidence, now):
    store._conn.execute("INSERT INTO handoff_transitions(handoff_id,action,evidence_json,created_at) VALUES(?,?,?,?)",
                        (identity, action, encoded(evidence), now))


def _active(store, item):
    return store._conn.execute("SELECT 1 FROM runs WHERE item=? AND status IN ('running','reviewing') LIMIT 1",
                               (item,)).fetchone() is not None


def _landing(store, item):
    for r in store._conn.execute("SELECT * FROM landings WHERE gate_exit_code=0 AND landed_sha IS NOT NULL ORDER BY id DESC"):
        if item in json.loads(r['items_json']):
            return dict(r)
    return None


def _pin(store, pin, *, landed=False):
    row = store.get_item(pin['item'])
    review = store._conn.execute("SELECT * FROM reviews WHERE id=?", (pin['review_id'],)).fetchone()
    run = store._conn.execute("SELECT * FROM runs WHERE run_id=?", (pin['run_id'],)).fetchone()
    latest = store._conn.execute("SELECT id FROM reviews WHERE item=? ORDER BY id DESC LIMIT 1", (pin['item'],)).fetchone()
    if (not row or not review or not run or not latest
            or review['run_id'] != pin['run_id'] or review['item'] != row.item
            or review['verdict'] != 'approve' or review['spec_sha256'] != pin['spec_sha256']
            or run['item'] != row.item or run['head_sha'] != pin['head_sha']
            or run['status'] != 'succeeded' or row.review_verdict != 'approve'
            or row.spec_sha256 != pin['spec_sha256'] or not row.spec_approved_by
            or list(row.depends_on) != pin['depends_on'] or _active(store, row.item)):
        raise ValueError(f"Reviewed candidate changed: {pin['item']}")
    if latest['id'] != pin['review_id']:
        # Only Factory's recorded re-review of this very approval can extend
        # the immutable manifest. The pushed squash has a different head.
        link = store._conn.execute(
            "SELECT 1 FROM landing_review_recoveries WHERE source_review_id=? AND final_review_id=?",
            (pin['review_id'], latest['id'])).fetchone()
        fresh = link and store.landing_review(replace(row, head_sha=pin['head_sha']))
        if (not fresh or fresh['id'] != latest['id'] or fresh['run_id'] != pin['run_id']
                or None not in (review['review_base_sha'], review['review_head_sha'])
                or review['review_base_sha'] not in (None, fresh['review_base_sha'])
                or review['review_head_sha'] not in (None, fresh['review_head_sha'])
                or fresh['diff_sha256'] != review['diff_sha256'] or fresh['stage'] != review['stage']):
            raise ValueError(f"Reviewed candidate changed: {pin['item']}")
    if landed:
        receipt = _landing(store, row.item)
        if (row.status != 'landed' or not receipt or receipt['landed_sha'] != row.head_sha
                or ('landing_id' in pin and receipt['id'] != pin['landing_id'])
                or ('landed_sha' in pin and receipt['landed_sha'] != pin['landed_sha'])):
            raise ValueError(f"No successful landing receipt: {row.item}")
    elif row.status != 'ready_to_land' or row.head_sha != pin['head_sha']:
        raise ValueError(f"Reviewed candidate is not ready: {row.item}")


def _old_amendments(store, payload):
    for amendment in payload['amendments']:
        row = store.get_item(amendment['item'])
        if (not row or row.status != amendment['status'] or _active(store, row.item)
                or row.spec_sha256 != compute_spec_sha256(amendment['old_text'])
                or row.spec_text != amendment['old_text']
                or list(row.depends_on) != amendment['depends_on']
                or row.hold_landing != amendment['hold_landing']
                or not row.requires_landed_dependencies):
            raise ValueError(f"Amendment inputs changed: {amendment['item']}")
        spec = validate_acceptance_spec(amendment['new_text'])
        if spec.item != row.item or tuple(spec.allowed_languages) != tuple(sorted(row.allowed_languages)):
            raise ValueError(f"Amendment identity/languages changed: {row.item}")
    gap = payload.get('gap')
    if gap:
        current = store.score_gap_resolution(gap['gap_id'])
        from .score_gaps import resolution_current
        if (not current or current['id'] != gap['resolution_id'] or current['kind'] != 'wait'
                or current['context_json'] != gap['context_json']
                or json.loads(current['depends_on_json']) != gap['dependencies']
                or not resolution_current(store, gap['item'], current)):
            raise ValueError('Gap resolution changed')


def _validate_shape(payload):
    if payload.get('version') != 1 or not re.fullmatch(r'[a-z0-9-]+', payload.get('id', '')):
        raise ValueError('Invalid handoff version/id')
    if not payload.get('question') or not payload.get('choices') or not payload.get('document'):
        raise ValueError('Explicit decision, choices and reviewed document required')
    candidates, amendments = payload['candidates'], payload['amendments']
    ids = [p['item'] for p in candidates + amendments]
    if not candidates or len(set(ids)) != len(ids) or payload['source']['item'] in ids:
        raise ValueError('Handoff requires distinct candidates and amendment targets')
    if any(a['status'] not in {'queued', 'parked_score_gap'} for a in amendments):
        raise ValueError('Only idle, unbuilt specifications can be amended')
    if any(not isinstance(a['hold_landing'], bool) for a in amendments):
        raise ValueError('Explicit hold state required')
    prefix = payload.get('landed_prefix', 0)
    if type(prefix) is not int or prefix < 0 or prefix > len(candidates) or (prefix and not payload.get('supersedes')):
        raise ValueError('Invalid previously landed prefix')
    gap = payload.get('gap')
    parked = [a['item'] for a in amendments if a['status'] == 'parked_score_gap']
    if parked != ([gap['item']] if gap else []):
        raise ValueError('Every parked amendment needs its exact wait receipt')
    # Disallow impossible serial order rather than installing a permanent hold.
    order = [p['item'] for p in candidates]
    for index, pin in enumerate(candidates):
        if set(pin['depends_on']) & set(order[index:]):
            raise ValueError('Candidate order conflicts with dependencies')


def _pending_valid(store, payload):
    _pin(store, payload['source'], landed=True)
    for index, pin in enumerate(payload['candidates']):
        _pin(store, pin, landed=index < payload.get('landed_prefix', 0))
    _old_amendments(store, payload)


def register(store, payload, review, *, now=None):
    """Import a checked manifest; no approval, hold release or spec change here."""
    ts = time.time() if now is None else now
    sha = digest(payload)
    _validate_shape(payload)
    if (review.get('payload_sha256') != sha or review.get('verdict') != 'approve'
            or not review.get('reviewer') or not review.get('notes')
            or not review.get('exact_specs_reviewed')):
        raise ValueError('Independent approval of this exact manifest and complete specs required')
    with store._conn:
        store._conn.execute('BEGIN IMMEDIATE')
        prior = store._conn.execute('SELECT * FROM reviewed_handoffs WHERE id=?', (payload['id'],)).fetchone()
        if prior:
            if prior['payload_sha256'] != sha:
                raise ValueError('Immutable handoff already exists with different contents')
            return dict(prior)
        _pending_valid(store, payload)
        targets = {p['item'] for p in payload['candidates'] + payload['amendments']}
        supersedes = payload.get('supersedes')
        transferred = False
        for other in store._conn.execute("SELECT * FROM reviewed_handoffs WHERE state NOT IN ('done','superseded')"):
            other_payload = json.loads(other['payload_json'])
            other_targets = {p['item'] for p in other_payload['candidates'] + other_payload['amendments']}
            if targets & other_targets:
                if (other['id'] != supersedes or other['state'] not in {'blocked','rejected','awaiting_owner'}
                        or other['applied'] or targets != other_targets):
                    raise ValueError('Another handoff owns these targets')
                prefix = payload.get('landed_prefix', 0)
                if (prefix != other['progress']
                        or payload['candidates'][:prefix] != other_payload['candidates'][:prefix]):
                    raise ValueError('Replacement must preserve the previously landed prefix')
                transferred = True
                store._conn.execute("UPDATE reviewed_handoffs SET state='superseded' WHERE id=?", (other['id'],))
                store._conn.execute("UPDATE inbox_events SET resolved=1,resolution=?,resolved_at=? WHERE id=?",
                                    (f"Superseded by {payload['id']}", ts, other['event_id']))
                _record(store, other['id'], 'superseded', {'replacement': payload['id'], 'review': review}, ts)
        if supersedes and not transferred:
            raise ValueError('Superseded handoff was not found')
        for pin in payload['candidates'][payload.get('landed_prefix', 0):]:
            if not store.get_item(pin['item']).hold_landing:
                raise ValueError('Register before releasing candidate holds')
        event = store._add_inbox_event_tx(category='needs_you', item=payload['candidates'][0]['item'],
            summary=payload['question'], detail=f"Reviewed decision: /handoff/{payload['id']}\n{sha}",
            push_notify=True, now=ts)
        store._conn.execute('INSERT INTO reviewed_handoffs(id,payload_json,payload_sha256,review_json,event_id,created_at,progress) VALUES(?,?,?,?,?,?,?)',
                            (payload['id'], encoded(payload), sha, encoded(review), event, ts, payload.get('landed_prefix', 0)))
        for pin in payload['candidates'][payload.get('landed_prefix', 0):]:
            store._conn.execute('UPDATE work_items SET park_reason=?,updated_at=? WHERE item=?',
                (f"Review passed. Waiting for your decision: {payload['question']} See /handoff/{payload['id']}", ts, pin['item']))
        _record(store, payload['id'], 'registered', {'sha256': sha, 'review': review}, ts)
    return {'id': payload['id'], 'sha256': sha, 'state': 'awaiting_owner'}


def decide(store, identity, sha, decision, direction, *, now=None):
    """Trusted owner interface: call only for explicit Doug approval, never a proxy."""
    if decision not in {'approve', 'reject'} or not direction.strip():
        raise ValueError('An explicit owner decision and direction are required')
    ts = time.time() if now is None else now
    with store._conn:
        store._conn.execute('BEGIN IMMEDIATE')
        row = store._conn.execute('SELECT * FROM reviewed_handoffs WHERE id=?', (identity,)).fetchone()
        if not row or row['payload_sha256'] != sha:
            raise ValueError('Decision does not match this exact handoff')
        approval = {'actor': 'Doug', 'decision': decision, 'direction': direction, 'sha256': sha}
        if row['approval_json']:
            if json.loads(row['approval_json']) != approval:
                raise ValueError('Conflicting owner decision; prepare a new reviewed revision')
            return {'id': identity, 'state': row['state']}
        if row['state'] != 'awaiting_owner':
            raise ValueError('Handoff is not awaiting approval')
        _pending_valid(store, json.loads(row['payload_json']))
        state = 'approved' if decision == 'approve' else 'rejected'
        store._conn.execute('UPDATE reviewed_handoffs SET state=?,approval_json=? WHERE id=?', (state, encoded(approval), identity))
        store._conn.execute('UPDATE inbox_events SET resolved=1,resolution=?,resolved_at=? WHERE id=?', (direction, ts, row['event_id']))
        _record(store, identity, 'owner_decision', approval, ts)
    return {'id': identity, 'state': state}


def decision_is_current(store, event_id):
    row = store._conn.execute('SELECT * FROM reviewed_handoffs WHERE event_id=?', (event_id,)).fetchone()
    if not row:
        return None
    if row['state'] != 'awaiting_owner':
        return False
    try:
        _pending_valid(store, json.loads(row['payload_json']))
        return True
    except ValueError:
        return False


def _approved_build(store, current):
    review = store._conn.execute("""SELECT r.*,u.head_sha,u.status AS run_status FROM reviews r
        JOIN runs u ON u.run_id=r.run_id WHERE r.item=? AND r.stage='diff_review'
        ORDER BY r.id DESC LIMIT 1""", (current.item,)).fetchone()
    if (current.status != 'ready_to_land' or current.review_verdict != 'approve'
            or not review or review['verdict'] != 'approve' or review['run_status'] != 'succeeded'
            or review['spec_sha256'] != current.spec_sha256 or review['head_sha'] != current.head_sha):
        return None
    return review


def admission_allowed(store, item, *, landing):
    """Managed authority is additional to ordinary holds, review and DAG gates."""
    from .retrospective_split import admission_allowed as split_allows
    if not split_allows(store, item):
        return False
    for row in store._conn.execute("SELECT * FROM reviewed_handoffs WHERE state NOT IN ('done','superseded')"):
        payload = json.loads(row['payload_json'])
        candidate_ids = [p['item'] for p in payload['candidates']]
        amendments = {a['item']: a for a in payload['amendments']}
        if item not in candidate_ids and item not in amendments:
            continue
        if row['state'] != 'approved':
            return False
        try:
            _pin(store, payload['source'], landed=True)
            if not row['applied']:
                _old_amendments(store, payload)
        except ValueError:
            return False
        if item in candidate_ids:
            index = candidate_ids.index(item)
            if index != row['progress']:
                return False
            try:
                if landing:
                    _pin(store, payload['candidates'][index])
                else:
                    current = store.get_item(item)
                    if not current or current.spec_sha256 != payload['candidates'][index]['spec_sha256']:
                        return False
                for pin in payload['candidates'][:index]:
                    _pin(store, pin, landed=True)
            except ValueError:
                return False
        else:
            if not row['applied']:
                return False
            current = store.get_item(item)
            if not current or current.spec_sha256 != compute_spec_sha256(amendments[item]['new_text']):
                return False
            if landing and amendments[item]['hold_landing'] and not _approved_build(store, current):
                return False
    return True


def _apply(store, row, payload, ts):
    """One transaction owns archival, current approval invalidation and gap rebinding."""
    _old_amendments(store, payload)
    evidence = []
    for amendment in payload['amendments']:
        item = amendment['item']
        old = dict(store._conn.execute('SELECT * FROM work_items WHERE item=?', (item,)).fetchone())
        spec = validate_acceptance_spec(amendment['new_text'])
        evidence.append({'old': old, 'new_text': spec.raw_text, 'new_sha256': spec.spec_sha256})
        store._conn.execute('''UPDATE work_items SET spec_text=?,spec_sha256=?,spec_approved_by=?,spec_approved_at=?,
            review_verdict=NULL,review_reason=NULL,branch_ref=NULL,head_sha=NULL,updated_at=? WHERE item=?''',
            (spec.raw_text, spec.spec_sha256, f"Doug;handoff:{row['id']}@{row['payload_sha256']}", ts, ts, item))
    gap = payload.get('gap')
    if gap:
        from .score_gaps import resolve_gap_tx
        resolve_gap_tx(store, gap['item'], gap_id=gap['gap_id'], spec_sha256=store.get_item(gap['item']).spec_sha256,
            kind='wait', dependencies=tuple(gap['dependencies']), evidence=f"Approved handoff {row['id']}@{row['payload_sha256']}; preserve all prerequisites",
            expected_prerequisites={i: store.get_item(i).spec_sha256 for i in gap['dependencies']}, now=ts)
    store._conn.execute('UPDATE reviewed_handoffs SET applied=1 WHERE id=?', (row['id'],))
    _record(store, row['id'], 'amendments_applied', evidence, ts)


def _advance(store, row, ts):
    payload = json.loads(row['payload_json'])
    _pin(store, payload['source'], landed=True)
    candidates = payload['candidates']
    for pin in candidates[:row['progress']]:
        _pin(store, pin, landed=True)
    if row['progress'] < len(candidates):
        pin = candidates[row['progress']]
        item = store.get_item(pin['item'])
        if item and item.status == 'landed':
            _pin(store, pin, landed=True)
            store._conn.execute('UPDATE reviewed_handoffs SET progress=progress+1 WHERE id=?', (row['id'],))
            _record(store, row['id'], 'candidate_landed', _landing(store, item.item), ts)
        else:
            if item and item.status in {'queued', 'running', 'reviewing', 'paused_diagnosis'}:
                # Ordinary landing failures retain the existing repair owner. A
                # changed repaired candidate still needs a newly reviewed handoff.
                if item.spec_sha256 != pin['spec_sha256']:
                    raise ValueError(f"Repair spec changed: {item.item}")
                return
            _pin(store, pin)
            _old_amendments(store, payload)
            if item.hold_landing:
                store.audit_landing_review_tx(item, now=ts)
                store._conn.execute('UPDATE work_items SET hold_landing=0,park_reason=NULL,updated_at=? WHERE item=?', (ts, item.item))
                _record(store, row['id'], 'release_candidate', pin, ts)
        return
    if not row['applied']:
        _apply(store, row, payload, ts)
        return
    # Hold an amended existing candidate until its new-spec build review passes.
    waiting = False
    for amendment in payload['amendments']:
        current = store.get_item(amendment['item'])
        if not current or current.spec_sha256 != compute_spec_sha256(amendment['new_text']):
            raise ValueError(f"Approved amendment changed: {amendment['item']}")
        if amendment['hold_landing']:
            if current.status == 'landed':
                continue
            review = _approved_build(store, current)
            if not review:
                waiting = True
                continue
            if current.hold_landing:
                store.audit_landing_review_tx(current, now=ts)
                store._conn.execute('UPDATE work_items SET hold_landing=0,park_reason=NULL,updated_at=? WHERE item=?', (ts, current.item))
                _record(store, row['id'], 'release_amended_candidate', {'item': current.item, 'review_id': review['id']}, ts)
    if not waiting:
        store._conn.execute("UPDATE reviewed_handoffs SET state='done' WHERE id=?", (row['id'],))
        _record(store, row['id'], 'completed', {'owner': 'normal dispatch and landing'}, ts)


def reconcile(store, *, now=None):
    ts = time.time() if now is None else now
    ids = [r['id'] for r in store._conn.execute("SELECT id FROM reviewed_handoffs WHERE state IN ('approved','awaiting_owner')")]
    for identity in ids:
        try:
            with store._conn:
                store._conn.execute('BEGIN IMMEDIATE')
                row = store._conn.execute('SELECT * FROM reviewed_handoffs WHERE id=?', (identity,)).fetchone()
                if row['state'] == 'awaiting_owner':
                    _pending_valid(store, json.loads(row['payload_json']))
                elif row['state'] == 'approved':
                    _advance(store, row, ts)
        except ValueError as error:
            with store._conn:
                store._conn.execute("UPDATE reviewed_handoffs SET state='blocked',error=? WHERE id=?", (str(error), identity))
                payload = json.loads(row['payload_json'])
                for pin in payload['candidates']:
                    store._conn.execute("UPDATE work_items SET hold_landing=1,park_reason=? WHERE item=? AND status!='landed'",
                        (f"Factory handoff needs repair: {error}", pin['item']))
                _record(store, identity, 'blocked', {'error': str(error)}, ts)
                store._add_inbox_event_tx(category='factory_plumbing', item=payload['source']['item'],
                    summary=f"Reviewed handoff {identity} needs repair", detail=str(error), push_notify=False, now=ts)
