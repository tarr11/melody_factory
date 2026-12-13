"""Reviewed, run-bound development plans; operational progress never grants authority."""
from __future__ import annotations

import argparse
import hashlib
import json
import math
from pathlib import Path
import subprocess
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS development_plans (
 run_id TEXT PRIMARY KEY, item TEXT NOT NULL, spec_sha TEXT NOT NULL,
 context_sha TEXT NOT NULL, context_json TEXT NOT NULL, inspected_head TEXT NOT NULL, plan_sha TEXT,
 plan_json TEXT, progress_json TEXT, state TEXT NOT NULL,
 author_pool TEXT, reviewer_pool TEXT, review_notes TEXT NOT NULL DEFAULT '',
 error TEXT NOT NULL DEFAULT '', retrospective INTEGER NOT NULL DEFAULT 0,
 created_at REAL NOT NULL, updated_at REAL NOT NULL, progress_at REAL,
 progress_source TEXT, observer_started REAL
);
CREATE INDEX IF NOT EXISTS development_plans_item ON development_plans(item, created_at);
CREATE TABLE IF NOT EXISTS development_plan_revisions (
 id INTEGER PRIMARY KEY AUTOINCREMENT, item TEXT NOT NULL, run_id TEXT NOT NULL,
 record_json TEXT NOT NULL, created_at REAL NOT NULL
);
"""
STATUSES = {'waiting', 'working', 'verifying', 'done', 'blocked'}

def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False)

def digest(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()

def obj(text):
    raw = text.strip()
    if raw.startswith('```'):
        raw = '\n'.join(raw.splitlines()[1:-1]).strip()
    try:
        value = json.loads(raw)
        if isinstance(value, dict):
            return value
    except json.JSONDecodeError:
        pass
    decoder = json.JSONDecoder()
    idx = raw.find('{')
    while idx != -1:
        try:
            value, end = decoder.raw_decode(raw, idx)
            if isinstance(value, dict) and not raw[end:].strip().startswith('{'):
                return value
        except json.JSONDecodeError:
            pass
        idx = raw.find('{', idx + 1)
    raise ValueError('Expected a JSON object')

def text(value, name, limit=2000):
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise ValueError(f'{name} must be nonempty text, at most {limit} characters')
    return value.strip()

def minutes(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= 10080 or not math.isfinite(value):
        raise ValueError('remaining_minutes must be a finite estimate between 0 and 10080')
    return value

def validate_plan(value):
    text(value.get('approach'), 'approach', 12000)
    steps = value.get('steps')
    if not isinstance(steps, list) or not 1 <= len(steps) <= 12:
        raise ValueError('A development plan needs 1–12 bounded steps')
    seen = set()
    for step in steps:
        if not isinstance(step, dict) or set(step) != {'id','title','deliverable','acceptance','depends_on','estimate_minutes'}:
            raise ValueError('Each step needs exactly id/title/deliverable/acceptance/depends_on/estimate_minutes')
        identity = text(step['id'], 'id', 40)
        if identity != step['id']:
            raise ValueError('Step IDs cannot contain surrounding whitespace')
        if identity in seen:
            raise ValueError('Duplicate step id')
        for key in ('title','deliverable','acceptance'):
            text(step[key], key, 4000)
        deps = step['depends_on']
        if not isinstance(deps, list) or any(not isinstance(d,str) or d not in seen for d in deps) or len(set(deps)) != len(deps):
            raise ValueError('Dependencies must name earlier steps; cycles and unknown dependencies refuse')
        minutes(step['estimate_minutes'])
        seen.add(identity)
    if set(value) != {'approach','steps'}:
        raise ValueError('Unknown plan fields')
    return value

def context(store, item):
    row = store.get_item(item)
    if row is None:
        raise ValueError('Unknown item')
    return {'item':item, 'spec_sha':row.spec_sha256 or digest(row.spec_text or ''),
            'spec':row.spec_text or '', 'design_sha':row.design_sha256,
            'spec_approved_by':row.spec_approved_by, 'design_approved_by':row.design_approved_by,
            'stage':row.pipeline_stage, 'allowed_languages':list(row.allowed_languages),
            'engineering_diagnosis':row.diagnosis_note or '',
            'adjacent_specs':[{'item':it.item,'spec':it.spec_text,'spec_sha':it.spec_sha256,
                               'depends_on':list(it.depends_on)} for it in sorted(store.list_items(), key=lambda entry: entry.item)
                              if it.spec_approved_by and (it.item in row.depends_on or row.item in it.depends_on)],
            'dependencies':[{'item':d, 'spec_sha':getattr(store.get_item(d),'spec_sha256',None),
                             'head_sha':getattr(store.get_item(d),'head_sha',None)} for d in row.depends_on]}

def get_plan(store, run_id):
    row = store._conn.execute('SELECT * FROM development_plans WHERE run_id=?',(run_id,)).fetchone()
    return dict(row) if row else None

def current(store, record, *, active=True):
    row = store.get_item(record['item'])
    run = store.get_run(record['run_id'])
    if record.get('reviewer_pool') == 'worker_self':
        return bool(row and run and run['item'] == row.item
            and (row.spec_sha256 or digest(row.spec_text or '')) == record['spec_sha']
            and (not active or (row.status == 'running' and run['status'] == 'running'))
            and run['round_number'] == row.round_count)
    snapshot=context(store,row.item) if row else {}
    captured=json.loads(record['context_json'])
    # Existing runs keep their original context contract; newly planned runs pin scope evidence.
    for key in ('engineering_diagnosis','adjacent_specs'):
        if key not in captured:snapshot.pop(key,None)
    return bool(row and run and run['item']==row.item
        and digest(snapshot)==record['context_sha']
        and (not active or (row.status=='running' and run['status']=='running'))
        and run['round_number']==row.round_count)

def validate_progress(value, record):
    if value.get('run_id')!=record['run_id'] or value.get('plan_sha')!=record['plan_sha']:
        raise ValueError('Progress belongs to a different run or reviewed plan')
    if type(value.get('sequence')) is not int or value['sequence'] < 0:
        raise ValueError('Progress requires a nonnegative integer sequence')
    plan=json.loads(record['plan_json']); steps=value.get('steps')
    if not isinstance(steps,list) or len(steps)!=len(plan['steps']):
        raise ValueError('Progress must cover every reviewed step')
    states={}
    for step, defined in zip(steps,plan['steps']):
        if not isinstance(step,dict) or set(step)!={'id','status','remaining_minutes','evidence','blocker','owner','next_action'}:
            raise ValueError('Progress cannot change the reviewed plan structure')
        if step['id']!=defined['id'] or not isinstance(step['status'],str) or step['status'] not in STATUSES:
            raise ValueError('Unknown step or status')
        minutes(step['remaining_minutes'])
        for key in ('evidence','blocker','owner','next_action'):
            if not isinstance(step[key],str) or len(step[key])>2000:
                raise ValueError('Progress fields must be bounded text')
        if step['status']=='done' and (not step['evidence'].strip() or step['remaining_minutes']!=0):
            raise ValueError('Done requires evidence and zero remaining estimate')
        if step['status']=='blocked' and not all(step[k].strip() for k in ('blocker','owner','next_action')):
            raise ValueError('Blocked requires cause, owner and next action')
        if step['status'] in {'working','verifying','done'} and any(states[d]!='done' for d in defined['depends_on']):
            raise ValueError('A step cannot advance before its dependencies')
        states[step['id']]=step['status']
    reason=value.get('replan_reason','')
    if not isinstance(reason,str) or len(reason)>2000:
        raise ValueError('Invalid replan reason')
    if set(value)-{'run_id','plan_sha','steps','replan_reason','sequence'}:
        raise ValueError('Unknown progress fields')
    return value

def _ingest_worker_authored_progress(store, record, raw, run_id):
    value = obj(raw)
    raw_steps = value.get('steps')
    if not isinstance(raw_steps, list) or not (1 <= len(raw_steps) <= 12):
        return
    plan_steps = []
    prog_steps = []
    for idx, st in enumerate(raw_steps, 1):
        if not isinstance(st, dict):
            continue
        sid = str(st.get('id') or f's{idx}').strip()[:40] or f's{idx}'
        title = str(st.get('title') or sid).strip()[:2000]
        status = str(st.get('status') or 'waiting').strip().lower()
        if status not in STATUSES:
            status = 'working' if status in {'in_progress', 'active'} else 'waiting'
        plan_steps.append({
            'id': sid,
            'title': title,
            'deliverable': str(st.get('deliverable') or title).strip()[:2000],
            'acceptance': str(st.get('acceptance') or 'Verified by focused tests').strip()[:2000],
            'depends_on': [],
            'estimate_minutes': 0,
        })
        prog_steps.append({
            'id': sid,
            'status': status,
            'remaining_minutes': 0,
            'evidence': str(st.get('evidence') or '').strip()[:2000],
            'blocker': str(st.get('blocker') or '').strip()[:2000],
            'owner': str(st.get('owner') or '').strip()[:2000],
            'next_action': str(st.get('next_action') or '').strip()[:2000],
        })
    if not plan_steps:
        return
    plan_obj = {'approach': str(value.get('approach') or 'Worker-authored execution plan').strip()[:4000], 'steps': plan_steps}
    plan_sha = digest(plan_obj)
    prog_obj = {'sequence': int(value.get('sequence') or 1), 'run_id': run_id, 'plan_sha': plan_sha, 'steps': prog_steps}
    enc_plan = canonical(plan_obj)
    enc_prog = canonical(prog_obj)
    if enc_plan == record.get('plan_json') and enc_prog == record.get('progress_json'):
        return
    with store._conn:
        store._conn.execute(
            "UPDATE development_plans SET plan_json=?, plan_sha=?, progress_json=?, progress_at=?, error='', progress_source='worker', updated_at=? WHERE run_id=?",
            (enc_plan, plan_sha, enc_prog, time.time(), time.time(), run_id),
        )


def ingest_progress(store, config, run_id):
    record=get_plan(store,run_id)
    if not record or record['retrospective'] or record['state']!='approved' or not current(store,record,active=False):
        return
    path=config.effective_runs_dir/run_id/'development-progress.json'
    try:
        if path.is_symlink() or not path.is_file():
            return
        if path.stat().st_size>65536:
            raise ValueError('Progress report exceeds 64 KiB')
        raw=path.read_text()
        if record.get('reviewer_pool') == 'worker_self':
            _ingest_worker_authored_progress(store, record, raw, run_id)
            return
        value=validate_progress(obj(raw),record)
        encoded=canonical(value)
        if value['sequence']==0 and not record['progress_json']:
            return # Factory template is not a worker report.
        if encoded==record['progress_json']:
            return
        if record['progress_json'] and value['sequence'] <= json.loads(record['progress_json'])['sequence']:
            raise ValueError('Stale or repeated progress sequence')
        with store._conn:
            store._conn.execute('BEGIN IMMEDIATE')
            fresh=get_plan(store,run_id)
            if fresh!=record or not current(store,fresh,active=False):
                return
            store._conn.execute("UPDATE development_plans SET progress_json=?,progress_at=?,error=?,state=?,progress_source='worker' WHERE run_id=?",
                (encoded,time.time(),'', 'replan' if value.get('replan_reason') else 'approved',run_id))
    except (ValueError,OSError,RecursionError) as exc:
        with store._conn:
            store._conn.execute('UPDATE development_plans SET error=? WHERE run_id=?',(f'Progress update rejected: {exc}',run_id))

def review_context(store, config, run_id):
    ingest_progress(store,config,run_id)
    record=get_plan(store,run_id)
    if not record:
        return '' # Runs already executing before rollout retain their original gates.
    if record['retrospective'] and (record['state']!='approved' or not current(store,record,active=False)):
        return '\nA development plan is being added retrospectively; existing code review requirements still apply.\n'
    if record['state']=='replan':
        raise ValueError('Development plan needs replanning as requested by worker')
    if record['state']!='approved' or not current(store,record,active=False):
        raise ValueError('Development plan is unreviewed, changed, or needs replanning')
    if record.get('reviewer_pool') == 'worker_self':
        if not record.get('plan_json') or record.get('plan_json') == '{}':
            return ''
        return ('\nWORKER-AUTHORED PLAN (observability only, not implementation approval):\n' + record['plan_json'] +
                '\nWORKER-REPORTED PROGRESS (verify completion evidence against the candidate):\n' + (record['progress_json'] or 'No progress report supplied.'))
    notes=[]
    if not record['retrospective']:
        path=config.effective_runs_dir/run_id/'development-progress.json'
        if path.is_symlink() or not path.is_file() or path.stat().st_size>65536:
            notes.append('Final progress report is missing or unsafe.')
        else:
            try:
                final=canonical(validate_progress(obj(path.read_text()),record))
                if final!=record['progress_json']:
                    notes.append('Final progress report was not ingested cleanly.')
            except (ValueError,OSError,RecursionError) as exc:
                notes.append(f'Final progress report invalid: {exc}')
        if record['error']:
            notes.append(record['error'])
        progress=json.loads(record['progress_json'] or '{}')
        if not progress.get('steps') or any(s['status']!='done' for s in progress['steps']):
            notes.append('Not all development-plan steps were marked done in development-progress.json; verify completion against the actual diff and test results.')
    report_label='OBSERVER-REPORTED' if record.get('progress_source')=='observer' else 'WORKER-REPORTED'
    warning_block=('\nPROGRESS BOOKKEEPING NOTE (non-blocking): '+' '.join(notes)) if notes else ''
    return ('\nREVIEWED DEVELOPMENT PLAN (not implementation approval):\n'+record['plan_json']+
            '\n'+report_label+' PROGRESS (verify completion evidence against the candidate):\n'+(record['progress_json'] or 'No progress report supplied.')+
            warning_block)

def role(config,store,stage,prompt,run,author=None):
    from .dispatcher import Dispatcher
    from .quota import collect_live_quotas
    from .reviewer import select_cross_vendor_reviewer,_invoke_one_cli_reviewer,_vendor_family_pools
    from .usage import unwrap_cli_output_and_usage
    dispatcher=Dispatcher(config,store); quotas=collect_live_quotas(config,store)
    role_class={'draft':'architectural_design','review':'design_review','observe':'diagnosis'}[stage]
    selected=select_cross_vendor_reviewer(config,author,router=dispatcher.router,quotas=quotas,review_stage=role_class)
    if selected is None or (author and selected[0] in _vendor_family_pools(author)):
        raise RuntimeError('An independent development-plan reviewer is unavailable')
    quota=quotas.get(selected[0])
    if quota and (quota.remaining_pct<=0 or (quota.weekly_remaining_pct is not None and quota.weekly_remaining_pct<=0)):
        raise RuntimeError('Development-plan role quota exhausted')
    run_dir=config.effective_runs_dir/run['run_id'];run_dir.mkdir(parents=True,exist_ok=True)
    path=run_dir/f'development-{stage}-prompt.md';path.write_text(prompt)
    wt=config.worktrees_root/run['worktree_slug'];before=time.time()
    pool,model,effort,raw=_invoke_one_cli_reviewer(selected=selected,run_dir=run_dir,prompt_path=path,
        worktree_path=wt,git_common=str(config.repo_root/'.git'),run_id=run['run_id'],item_id=run['item'],
        suffix=f'_development_{stage}',config=config,store=store,router=dispatcher.router,
        quotas=quotas,worker_pool=author,require_success=True)
    if author and pool in _vendor_family_pools(author):
        raise RuntimeError('Development-plan failover lost reviewer independence')
    result,usage=unwrap_cli_output_and_usage(raw,pool=pool,model=model,cards=config.model_cards)
    store.record_role_arm_outcome(run_id=run['run_id'],item=run['item'],melody_class=role_class,
        pool=pool,model=model,effort=effort,succeeded=True,duration_sec=time.time()-before,
        input_tokens=usage.uncached_input_tokens,cached_tokens=usage.cached_tokens,
        output_tokens=usage.output_tokens,est_cost_usd=usage.est_cost_usd,detail=f'development_plan:{stage}')
    return result,pool

def checkout_identity(path):
    return subprocess.check_output(['git','-C',str(path),'rev-parse','HEAD'],text=True).strip()+ '\n'+subprocess.check_output(
        ['git','-C',str(path),'status','--porcelain'],text=True)

def _prepare_once(config,store,run_id,*,retrospective=False,invoke=role,allow_advisory=False):
    run=store.get_run(run_id)
    if not run:
        raise ValueError('Run has not been admitted')
    snapshot=context(store,run['item']);ts=time.time()
    wt=config.worktrees_root/run['worktree_slug'];head=checkout_identity(wt)
    inspected_head=head.splitlines()[0]
    with store._conn:
        store._conn.execute('INSERT INTO development_plans(run_id,item,spec_sha,context_sha,context_json,inspected_head,state,retrospective,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)',
            (run_id,run['item'],snapshot['spec_sha'],digest(snapshot),canonical(snapshot),inspected_head,'drafting',int(retrospective),ts,ts))
    try:
        record=get_plan(store,run_id)
        if not current(store,record):
            raise ValueError('Run no longer active under the same spec')
        from .chair import current_repair_directives
        from .prompts import render_prompt
        row=store.get_item(run['item'])
        previous=store._conn.execute('SELECT plan_json,progress_json,review_notes FROM development_plans WHERE item=? AND run_id<>? ORDER BY created_at DESC LIMIT 1',(row.item,run_id)).fetchone()
        revision=store._conn.execute('SELECT record_json FROM development_plan_revisions WHERE run_id=? ORDER BY id DESC LIMIT 1',(run_id,)).fetchone()
        if revision:previous=json.loads(revision['record_json'])
        prompt=render_prompt('development_plan',spec=snapshot['spec'],design=row.design_text or '',
            scope_context=canonical({'adjacent_specs':snapshot['adjacent_specs'],'engineering_diagnosis':snapshot['engineering_diagnosis']}),
            repairs=current_repair_directives(store,row),previous=canonical(dict(previous)) if previous else 'None',
            retrospective=retrospective,worktree=str(wt),inspected_head=inspected_head)
        print('Factory: preparing development plan',flush=True)
        raw,author=invoke(config,store,'draft',prompt,run)
        plan=validate_plan(obj(raw));plan_sha=digest(plan)
        with store._conn:
            store._conn.execute('UPDATE development_plans SET plan_json=?,plan_sha=?,author_pool=?,state=?,updated_at=? WHERE run_id=?',
                (canonical(plan),plan_sha,author,'reviewing',time.time(),run_id))
        review_prompt=render_prompt('development_plan_review',spec=snapshot['spec'],plan=canonical(plan),
            scope_context=canonical({'adjacent_specs':snapshot['adjacent_specs'],'engineering_diagnosis':snapshot['engineering_diagnosis']}),
            plan_sha=plan_sha,spec_sha=snapshot['spec_sha'],repairs=current_repair_directives(store,row),worktree=str(wt),inspected_head=inspected_head)
        print('Factory: independently reviewing development plan',flush=True)
        raw,reviewer=invoke(config,store,'review',review_prompt,run,author)
        decision=obj(raw)
        if (decision.get('plan_sha')!=plan_sha or decision.get('spec_sha')!=snapshot['spec_sha']
                or decision.get('inspected_head')!=inspected_head):
            raise ValueError('Review receipt does not match this exact plan and spec')
        notes=text(decision.get('notes'),'review notes',12000)
        if decision.get('verdict') not in {'approve','reject'}:
            raise ValueError('Review requires explicit approve/reject')
        config.ensure_current_source()
        advisory_warning = decision['verdict']!='approve' and allow_advisory
        stored_notes = ('[Advisory plan-review warnings — proceeding to implementation] ' + notes) if advisory_warning else notes
        with store._conn:
            store._conn.execute('BEGIN IMMEDIATE')
            record=get_plan(store,run_id)
            if not current(store,record) or (not retrospective and checkout_identity(wt)!=head):
                raise ValueError('Plan context changed during review; refusing implementation')
            store._conn.execute('UPDATE development_plans SET state=?,reviewer_pool=?,review_notes=?,updated_at=? WHERE run_id=?',
                ('approved' if (decision['verdict']=='approve' or advisory_warning) else 'rejected',reviewer,stored_notes,time.time(),run_id))
        if decision['verdict']!='approve' and not advisory_warning:
            raise ValueError('Development plan rejected: '+notes)
        _append_plan_to_brief(config, run_id, plan, plan_sha, retrospective=retrospective, advisory_notes=notes if advisory_warning else '')
        return get_plan(store,run_id)
    except Exception as exc:
        with store._conn:
            store._conn.execute("UPDATE development_plans SET state=CASE WHEN state='rejected' THEN state ELSE 'failed' END,error=?,updated_at=? WHERE run_id=?",
                (str(exc)[:12000],time.time(),run_id))
        raise

def _append_plan_to_brief(config, run_id, plan, plan_sha, *, retrospective=False, advisory_notes=''):
    progress={'sequence':0,'run_id':run_id,'plan_sha':plan_sha,'steps':[{'id':s['id'],'status':'waiting',
        'remaining_minutes':s['estimate_minutes'],'evidence':'','blocker':'','owner':'','next_action':''} for s in plan['steps']]}
    path=config.effective_runs_dir/run_id/'development-progress.json'
    path.write_text(json.dumps(progress,indent=2)+'\n')
    if not retrospective:
        brief=config.effective_runs_dir/run_id/'brief.md'
        advisory_block=('\n--- PLAN REVIEW WARNINGS (ADVISORY) ---\n'+advisory_notes+'\n') if advisory_notes else ''
        with brief.open('a') as stream:
            stream.write('\n--- REVIEWED DEVELOPMENT PLAN ---\n'+json.dumps(plan,indent=2)+advisory_block+
                '\nMaintain '+str(path)+' with atomic file replacement after each step/status change and at least every 5 minutes. '+
                'This is operational reporting, not code or scope approval. Preserve run_id, plan_sha and step IDs; increment sequence with every report. '+
                'Use waiting/working/verifying/done/blocked; remaining_minutes is your current remaining effort estimate, not a deadline. '+
                'Done needs specific test/artifact evidence and zero remaining. Blocked needs blocker, owner and next_action. '+
                'Dependencies must be done before work starts. Do not mark done just because code was written. '+
                'The current initial report is a template, not an assertion that prior work was discarded. Inspect retained code and update evidence. '+
                'Adapt step ordering or internal implementation details in place as you inspect the real code — do NOT exit 1 to replan over minor step-order or design-detail adjustments. '+
                'Only set replan_reason and exit 1 if the sealed acceptance spec itself is genuinely contradicted or impossible without a scope change. '+
                'Do not edit the reviewed plan or claim code review/merge has passed.\n')


def _try_reuse_approved_plan(config, store, run_id, *, retrospective=False):
    """Reuse an identical-context approved plan when a prior run died before coding (e.g. 429/stopped)."""
    if retrospective or get_plan(store, run_id) is not None:
        return None
    run = store.get_run(run_id)
    if not run:
        return None
    snapshot = context(store, run['item'])
    ctx_sha = digest(snapshot)
    wt = config.worktrees_root / run['worktree_slug']
    head = checkout_identity(wt)
    if len(head.splitlines()) != 1:
        return None
    inspected_head = head.splitlines()[0]
    prior = store._conn.execute(
        "SELECT dp.* FROM development_plans dp "
        "JOIN runs r ON r.run_id = dp.run_id "
        "WHERE dp.item=? AND dp.run_id<>? AND dp.state='approved' AND dp.retrospective=0 "
        "AND dp.context_sha=? AND dp.inspected_head=? "
        "AND (r.status IN ('quota_exhausted','stopped') OR r.round_number=? OR r.failure_class IN ('worker_quota_429','worker_timeout','worker_infra')) "
        "ORDER BY dp.created_at DESC LIMIT 1",
        (run['item'], run_id, ctx_sha, inspected_head, run['round_number']),
    ).fetchone()
    if not prior or not prior['plan_json'] or not prior['plan_sha']:
        return None
    newer_rev = store._conn.execute(
        "SELECT 1 FROM reviews WHERE item=? AND created_at > ? AND reviewer_pool != 'mechanical' LIMIT 1",
        (run['item'], prior['created_at']),
    ).fetchone()
    if newer_rev is not None:
        return None
    try:
        plan = validate_plan(json.loads(prior['plan_json']))
    except (ValueError, json.JSONDecodeError):
        return None
    if digest(plan) != prior['plan_sha']:
        return None
    ts = time.time()
    with store._conn:
        store._conn.execute(
            "INSERT INTO development_plans(run_id,item,spec_sha,context_sha,context_json,inspected_head,plan_sha,plan_json,state,author_pool,reviewer_pool,review_notes,retrospective,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,0,?,?)",
            (run_id, run['item'], snapshot['spec_sha'], ctx_sha, canonical(snapshot), inspected_head,
             prior['plan_sha'], prior['plan_json'], 'approved', prior['author_pool'], prior['reviewer_pool'],
             prior['review_notes'], ts, ts),
        )
    advisory_notes = prior['review_notes'] if str(prior['review_notes'] or '').startswith('[Advisory plan-review warnings') else ''
    _append_plan_to_brief(config, run_id, plan, prior['plan_sha'], retrospective=False, advisory_notes=advisory_notes)
    print(f"Factory: reusing approved development plan from {prior['run_id']}", flush=True)
    return get_plan(store, run_id)


def prepare(config,store,run_id,*,retrospective=False,invoke=role):
    """Feed one independent rejection back to the planner; after one revision, proceed with advisory warnings."""
    reused = _try_reuse_approved_plan(config, store, run_id, retrospective=retrospective)
    if reused is not None:
        return reused
    for attempt in range(2):
        with store._conn:
            store._conn.execute('BEGIN IMMEDIATE')
            old=get_plan(store,run_id)
            if old:
                if old['state'] not in {'rejected','failed'} or not current(store,old):
                    raise ValueError('A current plan already owns this run, or its admission changed')
                store._conn.execute('INSERT INTO development_plan_revisions(item,run_id,record_json,created_at) VALUES(?,?,?,?)',
                    (old['item'],run_id,canonical(old),time.time()))
                store._conn.execute('DELETE FROM development_plans WHERE run_id=?',(run_id,))
        try:
            return _prepare_once(config,store,run_id,retrospective=retrospective,invoke=invoke,allow_advisory=(attempt==1))
        except Exception:
            record=get_plan(store,run_id)
            if attempt==0 and record and record['state']=='rejected':
                print('Factory: revising development plan against independent review',flush=True)
                continue
            raise

def monitor(config_path, run_id, state_db=None):
    """Publish progress while the worker runs, independently of a slow Factory tick."""
    from .config import load_config
    from .state import FactoryStore
    from dataclasses import replace
    config=load_config(config_path)
    if state_db is not None: config=replace(config,state_db_path=Path(state_db))
    store=FactoryStore(config.state_db_path)
    try:
        ingest_progress(store,config,run_id)
        record=get_plan(store,run_id)
        return bool(record and record['state']=='approved' and current(store,record))
    finally:
        store.close()

def init_worker_authored_plan(config, store, run_id):
    """Initialize a zero-delay worker-authored progress slot (no pre-coding LLM planner/reviewer)."""
    run = store.get_run(run_id)
    if not run:
        raise ValueError('Run has not been admitted')
    if get_plan(store, run_id) is not None:
        return get_plan(store, run_id)
    snapshot = context(store, run['item'])
    ts = time.time()
    wt = config.worktrees_root / run['worktree_slug']
    inspected_head = checkout_identity(wt).splitlines()[0]
    with store._conn:
        store._conn.execute(
            "INSERT INTO development_plans(run_id,item,spec_sha,context_sha,context_json,inspected_head,plan_sha,plan_json,state,author_pool,reviewer_pool,review_notes,retrospective,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,0,?,?)",
            (run_id, run['item'], snapshot['spec_sha'], digest(snapshot), canonical(snapshot), inspected_head,
             '', '{}', 'approved', run.get('pool') or 'worker', 'worker_self',
             'Worker-authored execution checklist (no pre-coding plan review delay).', ts, ts),
        )
    path = config.effective_runs_dir / run_id / 'development-progress.json'
    brief = config.effective_runs_dir / run_id / 'brief.md'
    with brief.open('a') as stream:
        stream.write(
            '\n--- PROGRESS CHECKLIST (OBSERVABILITY) ---\n'
            f'After reading the relevant code, write your concise 3-8 step plan and update step statuses in {path} '
            '(JSON: {"approach":"...", "steps":[{"id":"s1","title":"...","status":"waiting|working|verifying|done|blocked","evidence":"..."}]}). '
            'Update it as you complete steps so progress is visible in the UI. This is observability only, not a blocking gate.\n'
        )
    return get_plan(store, run_id)


def preflight(config_path,run_id,state_db=None):
    from .config import load_config
    from .state import FactoryStore
    from dataclasses import replace
    config=load_config(config_path)
    if state_db is not None: config=replace(config,state_db_path=Path(state_db))
    store=FactoryStore(config.state_db_path)
    try:
        for _ in range(100):
            if store.get_run(run_id):break
            time.sleep(.1)
        init_worker_authored_plan(config,store,run_id)
        config.ensure_current_source()
        record=get_plan(store,run_id)
        if not current(store,record) or record['state']!='approved' or store.get_flag('global_hold')=='1':
            raise ValueError('Run admission changed before implementation')
    finally:
        store.close()

def page_payload(store,config,item):
    row=store._conn.execute('SELECT * FROM development_plans WHERE item=? ORDER BY created_at DESC LIMIT 1',(item,)).fetchone()
    if not row:return None
    record=dict(row)
    record['stale_context']=not current(store,record,active=False)
    record['item_status']=store.get_item(item).status
    return record

def observe(config,store,run_id,*,invoke=role):
    record=get_plan(store,run_id)
    if (not record or record['state']!='approved' or not record['retrospective']
            or not record['observer_started'] or not current(store,record)):
        return
    run=store.get_run(run_id);wt=config.worktrees_root/run['worktree_slug']
    inspected_head=checkout_identity(wt).splitlines()[0]
    progress=json.loads(record['progress_json'] or '{}');sequence=progress.get('sequence',0)+1
    prompt=("Read-only development progress observation. Do not edit or run builds. "
        "Inspect the captured git revision and existing test/result artifacts. Never infer done just from code existing; "
        "cite specific existing completion evidence. If evidence is missing use waiting/working/verifying and explain "
        "the uncertainty in evidence. This is an observer estimate, not the worker's report. "
        "Keep reviewed steps and dependencies unchanged. Return ONLY JSON with run_id, plan_sha, sequence and steps. "
        "Each step has exactly id,status (waiting/working/verifying/done/blocked),remaining_minutes,evidence,blocker,owner,next_action. "
        "Done requires zero remaining and test/artifact evidence. Blocked requires cause, owner and next_action. "
        "Do not mark dependent steps active before prerequisites done. Do not invent a blocker from missing evidence. "
        "Use evidence to explain any uncertainty. No replan_reason: observation grants no scope or approach change.\n"
        +canonical({'run_id':run_id,'plan_sha':record['plan_sha'],'sequence':sequence,'worktree':str(wt),
                    'inspected_head':inspected_head,'run_dir':str(config.effective_runs_dir/run_id),
                    'plan':json.loads(record['plan_json']),'prior_progress':progress}))
    try:
        raw,pool=invoke(config,store,'observe',prompt,run)
        value=validate_progress(obj(raw),record)
        if value['sequence']!=sequence or value.get('replan_reason'):
            raise ValueError('Observer report changed identity or approach')
        with store._conn:
            store._conn.execute('BEGIN IMMEDIATE')
            fresh=get_plan(store,run_id)
            if not current(store,fresh) or fresh['plan_sha']!=record['plan_sha'] or fresh['progress_json']!=record['progress_json'] or fresh['observer_started']!=record['observer_started']:
                return
            store._conn.execute("UPDATE development_plans SET progress_json=?,progress_at=?,progress_source='observer',error='',observer_started=NULL WHERE run_id=?",
                (canonical(value),time.time(),run_id))
    except Exception as error:
        with store._conn:
            store._conn.execute('UPDATE development_plans SET error=? WHERE run_id=? AND observer_started IS ?',('Progress observer: '+str(error)[:2000],run_id,record['observer_started']))
        raise

def launch_observers(config,store):
    """One bounded background observer per existing run, at most every ten minutes."""
    if config._source_path is None or store.get_flag('global_hold')=='1':return
    import sys
    now=time.time()
    for row in store._conn.execute("SELECT * FROM development_plans WHERE retrospective=1 AND state='approved'").fetchall():
        record=dict(row)
        if not current(store,record):continue
        if record['progress_at'] and now-record['progress_at']<600:continue
        if record['observer_started'] and now-record['observer_started']<1200:continue
        with store._conn:
            claimed=store._conn.execute('UPDATE development_plans SET observer_started=? WHERE run_id=? AND observer_started IS ?',
                (now,record['run_id'],record['observer_started'])).rowcount
        if not claimed:continue
        path=config.effective_runs_dir/record['run_id']/'development-observer.log'
        try:
            with path.open('ab') as out:
                subprocess.Popen([sys.executable,'-B',str(Path(__file__).with_name('runner_shim.py')),
                    '--exit-file',str(path.with_name('observer-exit.json')),'--wall-seconds','900','--',
                    sys.executable,'-B','-m','factory.development_plans','--config',str(config._source_path),
                    '--state-db',str(config.state_db_path),'--run',record['run_id'],'--observe-once'],
                    cwd=str(Path(__file__).resolve().parent.parent),stdin=subprocess.DEVNULL,stdout=out,stderr=out,
                    start_new_session=True,close_fds=True)
        except OSError as error:
            with store._conn:
                store._conn.execute('UPDATE development_plans SET error=? WHERE run_id=? AND observer_started=?',
                    ('Could not start progress observer: '+str(error),record['run_id'],now))

def main():
    parser=argparse.ArgumentParser();parser.add_argument('--config',required=True);parser.add_argument('--run',required=True)
    parser.add_argument('--state-db');parser.add_argument('--observe-once',action='store_true')
    parser.add_argument('--retrospective',action='store_true');args=parser.parse_args()
    if not args.retrospective and not args.observe_once:
        preflight(args.config,args.run,args.state_db)
    else:
        from .config import load_config
        from .state import FactoryStore
        from dataclasses import replace
        config=load_config(args.config)
        if args.state_db:config=replace(config,state_db_path=Path(args.state_db))
        store=FactoryStore(config.state_db_path)
        try:
            if args.observe_once:observe(config,store,args.run)
            else:
                prepare(config,store,args.run,retrospective=True)
                launch_observers(config,store)
        finally:store.close()

if __name__=='__main__':main()
