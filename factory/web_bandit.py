"""Plain-language explanations of recorded model experiments, without LLM calls."""
from __future__ import annotations

import html
from datetime import datetime
from typing import Any

from .bandit import normalize_melody_class
from .config import FactoryConfig
from .state import FactoryStore
from .web_detail import run_href
from .web_progress import build_progress, render_progress

TASK_NAMES = {
    "compiler_k3_core": "Compiler work",
    "cross_crate_plumbing": "Changes across modules",
    "diff_review": "Code review",
    "architectural_design": "Architecture design",
    "design_review": "Design review",
    "diagnosis": "Failure diagnosis",
    "review_chair": "Review arbitration",
    "single_module_rust": "Focused Rust changes",
    "mechanical_sync": "Mechanical updates",
    "score_workflow": "Score workflows",
    "score_ui": "Score interfaces",
    "scoped_spec_draft": "Writing specs",
    "product_proxy": "Product decisions",
}
EFFORT_NAMES = {"low": "low", "medium": "medium", "high": "high", "xhigh": "extra high", "max": "maximum"}


def task_name(value: str) -> str:
    return TASK_NAMES.get(value, value.replace("_", " ").capitalize())


def model_name(row: dict[str, Any]) -> str:
    return f"{str(row['model']).capitalize()} · {EFFORT_NAMES.get(row.get('effort'), row.get('effort') or 'unspecified')} reasoning"


def build_bandit_payload(config: FactoryConfig, store: FactoryStore, *, period_id: int | None = None) -> dict[str, Any]:
    period = store.learning_period(period_id)
    period_id = period['id']
    trials = store.query_arm_trial_items(period_id)
    stats = store.query_live_arm_stats(period_id)
    evidence = []
    for row in stats:
        key = f"{row['melody_class']}:{row['model']}:{row['effort']}:{row['pool']}"
        evidence.append({**row, "arm_key": key, "distinct_tasks": len(trials.get(key, set())),
                         "evaluated": row['passes'] + row['failures']})

    # Coverage uses configured candidates, not the number of graded outcomes.
    # An attempted but unresolved model is not described as untried.
    families: dict[tuple[str, str, str], set[str]] = {}
    for arm in config.arms:
        key = (normalize_melody_class(arm.task_class), arm.pool, arm.model)
        families.setdefault(key, set()).update(trials.get(arm.arm_key, set()))
    coverage = [{"task_class": cls, "pool": pool, "model": model, "distinct_tasks": len(items)}
                for (cls, pool, model), items in sorted(families.items())]
    items = {row.item: row for row in store.list_items()}
    recent = []
    for run in store.list_learning_runs(period_id, limit=8):
        item = items.get(run['item'])
        recent.append({"run_id": run['run_id'], "item": run['item'],
                       "title": item.title if item else run['item'],
                       "model": run.get('cli_model') or run.get('model') or 'unknown', "effort": run.get('effort'),
                       "pool": run.get('pool'), "round": run['round_number'],
                       "mode": run.get('routing_mode'), "status": run['status'],
                       "phase": run.get('current_phase'), "exit_code": run.get('exit_code')})
    return {"period": period, "periods": store.list_learning_periods(), "evidence": evidence, "coverage": coverage, "recent": recent,
            "progress": build_progress(store.list_learning_periods(), store.learning_progress_records())}


def _evidence_text(row: dict[str, Any]) -> str:
    text = f"{model_name(row)}: {row['passes']}/{row['evaluated']} successful"
    if row.get('avg_cost_usd') is not None:
        text += f", ${row['avg_cost_usd']:.2f} per attempt"
    return text + f"; {row['distinct_tasks']} distinct tasks tried."


def learning_notes(evidence: list[dict[str, Any]]) -> list[dict[str, str]]:
    """Conservative descriptive findings; never turn repeated calls into confidence."""
    notes = []
    for cls in TASK_NAMES:
        rows = [r for r in evidence if r['melody_class'] == cls and r['evaluated'] > 0]
        if not rows:
            continue
        # Use more than a single task before presenting a cost comparison.
        comparable = [r for r in rows if r['evaluated'] >= 3 and r['distinct_tasks'] >= 2
                      and (r.get('avg_cost_usd') or 0) > 0 and r['passes'] > 0]
        pairs = [(a, b) for a in comparable for b in comparable
                 if a['model'] != b['model'] and b['avg_cost_usd'] >= 1.5 * a['avg_cost_usd']
                 and abs(a['passes'] / a['evaluated'] - b['passes'] / b['evaluated']) <= 0.15]
        if pairs:
            a, b = max(pairs, key=lambda pair: min(pair[0]['evaluated'], pair[1]['evaluated']))
            title = f"{task_name(cls)}: {a['model'].capitalize()} costs less in this sample"
            body = _evidence_text(a) + ' ' + _evidence_text(b)
            caveat = 'Early cost signal from different tasks. Similar success rates do not establish equal quality.'
        else:
            row = max(rows, key=lambda r: (r['distinct_tasks'], r['evaluated']))
            title = f"{task_name(cls)}: {row['model'].capitalize()} has {row['passes']}/{row['evaluated']} successful attempts"
            body = _evidence_text(row)
            caveat = ('Too little evidence to choose a winner.' if row['distinct_tasks'] < 3 or row['evaluated'] < 5
                      else 'Early evidence. More comparisons on different tasks are needed.')
        notes.append({"title": title, "body": body, "caveat": caveat})
        if len(notes) == 3:
            break
    return notes


def render_bandit_story(data: dict[str, Any]) -> str:
    esc = html.escape
    period = data.get('period')
    historical = bool(period and period.get('ended_at') is not None)
    banner = ''
    if period:
        options = ''.join(
            f"<option value='{p['id']}'{' selected' if p['id'] == period['id'] else ''}>"
            f"{esc(p['name'])}{' (current)' if p.get('ended_at') is None else ''}</option>"
            for p in data.get('periods', [])
        )
        started = (datetime.fromtimestamp(period['started_at']).astimezone().strftime('%b %d, %Y %H:%M %Z')
                   if period['started_at'] else 'Before the first recorded boundary')
        scope = ('Historical comparison only. These results do not drive current routing.'
                 if historical else 'Only evidence from this period drives current model choices.')
        banner = (
            '<section class="card bandit-story"><h2>Learning period</h2>'
            f"<p><strong>{esc(period['name'])}</strong></p><p>{esc(scope)}</p>"
            f"<p class='muted'>{esc(started)} · {esc(period['reason'])}</p>"
            '<form class="period-picker" method="get" action="/telemetry">'
            f'<select name="period" aria-label="Learning period">{options}</select>'
            '<button class="btn btn-secondary" type="submit">View period</button></form>'
            '<p class="muted">Attempts and their reviews stay with the period where the attempt started, '
            'even if they finish later. Scoring corrections recalculate a period without erasing history.</p></section>'
        )
    notes = learning_notes(data.get('evidence', []))
    lessons = ''.join(
        f"<article class='bandit-note'><h3>{esc(n['title'])}</h3><p>{esc(n['body'])}</p>"
        f"<p class='muted'>{esc(n['caveat'])}</p></article>" for n in notes
    ) or '<p>No evaluated results yet. We are collecting evidence before comparing models.</p>'
    learned = (
        '<section class="card bandit-story"><h2>What we’ve learned</h2>'
        '<p>We are learning which models work well for each kind of task, and what they cost.</p>'
        + lessons + '<details class="bandit-method"><summary>What counts as success?</summary><p class="muted">Repeated attempts on one task are not independent trials. '
        'Worker success means passing that attempt’s checks; review success reflects later review or landing evidence. '
        'Diagnosis is judged by the next run after a rerun recommendation. Unresolved outcomes are not failures. Costs are API-equivalent estimates, not subscription bills.</p></details></section>'
    )
    coverage = data.get('coverage', [])
    cls_names = list(dict.fromkeys(r['melody_class'] for r in data.get('evidence', []) if r['evaluated']))
    # Show breadth gaps for the same kinds of work explained above.
    priority = [cls for cls in TASK_NAMES if cls in cls_names][:3]
    gaps = []
    for cls in priority:
        rows = [r for r in coverage if r['task_class'] == cls]
        if not rows:
            continue
        least = min(r['distinct_tasks'] for r in rows)
        models = ', '.join(r['model'].capitalize() for r in rows if r['distinct_tasks'] == least)
        task_word = "task" if least == 1 else "tasks"
        gaps.append(f"<li><strong>{esc(task_name(cls))}:</strong> {esc(models)} — tried on {least} distinct {task_word} each.</li>")
    doing = (
        '<section class="card bandit-story"><h2>How models are chosen</h2>'
        '<p>Strongest work prefers Astra. Middle work prefers Neon. Focused work uses available capacity. '
        'The Factory requests xhigh where supported and prefers a different vendor for review. '
        'Past results inform policy reviews. They have no effect on individual assignments.</p>'
        + ('<h3>Where we need more comparisons</h3><ul>' + ''.join(gaps) + '</ul>' if gaps else
           '<p class="muted">Comparison gaps will appear as work is attempted.</p>')
        + '<p class="muted">These are gaps in our evidence, not a scheduled queue. Task eligibility, '
        'available quota, temporary cooldowns and independent-review rules still determine who can run.</p></section>'
    )
    if historical:
        doing = ('<section class="card bandit-story"><h2>Historical comparison</h2>'
                 '<p>These observations are preserved for comparison, not used to choose today’s models.</p>'
                 '<a class="item-link" href="/telemetry">View the current learning period</a></section>')
    reasons = {
        'strongest_preferred': 'Strongest work selected Astra.',
        'strongest_capacity': 'Strongest work used another qualified model with available capacity.',
        'middle_preferred': 'Middle work selected Neon.',
        'middle_capacity': 'Middle work used another qualified model with available capacity.',
        'focused_capacity': 'Focused work used available capacity.',
        'wall_time': 'Previous policy prioritized elapsed time for a serial dependency.',
        'explore': 'Exploration — selected from models tried on fewer distinct tasks.',
        'thompson': 'Learned choice — randomized selection using success, cost and speed.',
        'escalate': 'Previous policy — restricted this retry to the highest model tier.',
    }
    outcomes = {'running': 'Still waiting for a result', 'succeeded': 'Passed this attempt’s checks',
                'plumbing_ready': 'Passed checks; landing preparation needed', 'failed': 'Attempt failed',
                'cancelled': 'Cancelled', 'abandoned': 'Abandoned'}
    choices = []
    for row in data.get('recent', []):
        result = outcomes.get(row['status'], row['status'].replace('_', ' ').capitalize())
        if row.get('exit_code') == 42:
            result = 'Missing Score capability — not scored'
        elif row.get('exit_code') in (137, -15, -2):
            result = 'Interrupted — not scored'
        reason = reasons.get(row.get('mode'), 'Reason not recorded for this older attempt.')
        choices.append(
            '<article class="bandit-choice">'
            f'<h3>{esc(model_name(row))} <span class="muted">· attempt {row["round"]}</span></h3>'
            f'<a class="item-link" href="{esc(run_href(row["run_id"]))}">{esc(row["title"])}</a>'
            f'<p>{esc(reason)}</p><p class="muted">{esc(result)}</p></article>'
        )
    recent = ('<section class="card bandit-story"><h2>Recent model choices</h2>'
              '<p class="muted">Latest worker attempts, newest first. Open a task for its full record.</p>'
              + (''.join(choices) or '<p>No worker attempts recorded yet.</p>') + '</section>')
    return banner + render_progress(data.get('progress', []), TASK_NAMES) + learned + doing + recent
