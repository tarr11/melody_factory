"""Small, mobile-friendly operational plan view; never treats reports as code approval."""
import html
import json

def esc(value):
    return html.escape(str(value or ''))

def render_plan(record, *, now):
    if not record:
        return '<div class="card"><h2>Development plan</h2><p>No reviewed development plan has been recorded for this attempt yet.</p></div>'
    labels={'drafting':'Preparing plan','reviewing':'Independent plan review','approved':'Plan reviewed',
            'rejected':'Plan needs revision','failed':'Plan preparation failed','replan':'Revised approach needs review'}
    parts=['<div class="card"><h2>Development plan</h2><p><strong>'+esc(labels.get(record['state'],record['state']))+'</strong></p>']
    if record.get('stale_context'):
        parts.append('<p>Previous attempt or changed scope: this plan is historical, not current progress.</p>')
    if record.get('item_status')=='landed':
        parts.append('<p>This task has merged. Below is the last recorded step report.</p>')
    if record.get('retrospective'):
        parts.append('<p class="muted">Plan added during implementation; it was not a prerequisite for this attempt.</p>')
    if record.get('error'):
        parts.append('<details class="fold"><summary>Plan issue — view details</summary><p>'+esc(record['error'])+'</p></details>')
    plan=json.loads(record['plan_json'] or '{}')
    progress=json.loads(record['progress_json'] or '{}')
    reports={s['id']:s for s in progress.get('steps',[])}
    if progress.get('replan_reason'):
        parts.append('<p><strong>Approach change:</strong> '+esc(progress['replan_reason'])+'</p>')
    if plan:
        parts.append('<details class="fold"><summary>Implementation approach</summary><p>'+esc(plan['approach'])+'</p></details>')
        steps=plan['steps']
        done_cnt=sum(1 for s in steps if reports.get(s['id'],{}).get('status')=='done')
        working_cnt=sum(1 for s in steps if reports.get(s['id'],{}).get('status') in {'working','verifying'})
        blocked_cnt=sum(1 for s in steps if reports.get(s['id'],{}).get('status')=='blocked')
        summary_bits=[f'<strong>{done_cnt} of {len(steps)} steps done</strong>']
        if working_cnt:
            summary_bits.append(f'{working_cnt} in progress')
        if blocked_cnt:
            summary_bits.append(f'{blocked_cnt} blocked')
        if record.get('created_at') and record.get('item_status','running')=='running':
            elapsed_m=max(0,int((now-float(record['created_at']))/60))
            summary_bits.append(f'{elapsed_m}m elapsed')
        parts.append('<p>'+' &middot; '.join(summary_bits)+'</p>')
        stamp=record.get('progress_at')
        if stamp:
            age=max(0,int((now-stamp)/60))
            source='Read-only observer' if record.get('progress_source')=='observer' else 'Worker report'
            parts.append(f'<p class="muted">{source} updated {age} min ago.'+(' Update overdue; progress may be stale.' if age>=10 and record.get('item_status','running')=='running' else '')+'</p>')
        else:
            parts.append('<p class="muted">Awaiting a progress report.</p>')
        for index,step in enumerate(steps,1):
            report=reports.get(step['id'],{})
            status=report.get('status','waiting')
            label='Reported done' if status=='done' else status.capitalize()
            parts.append(f'<div class="lane-block"><strong>{index}. {esc(step["title"])}</strong><p>{label}</p>')
            if report.get('blocker'):
                parts.append('<p><strong>Blocked:</strong> '+esc(report['blocker'])+'<br>Owner: '+esc(report.get('owner'))+'<br>Next: '+esc(report.get('next_action'))+'</p>')
            parts.append('<details class="fold"><summary>Deliverable and completion checks</summary><p>'+esc(step['deliverable'])+'</p><p>'+esc(step['acceptance'])+'</p>')
            if step['depends_on']:
                parts.append('<p>After: '+esc(', '.join(step['depends_on']))+'</p>')
            if report.get('evidence'):
                parts.append('<p><strong>Reported evidence:</strong> '+esc(report['evidence'])+'</p>')
            parts.append('</details></div>')
    if record.get('review_notes'):
        parts.append('<details class="fold"><summary>Plan review</summary><p>'+esc(record['review_notes'])+'</p></details>')
    parts.append('<p class="muted">Step completion is reported, not independently accepted. Code review and merge checks still apply.</p></div>')
    return ''.join(parts)
