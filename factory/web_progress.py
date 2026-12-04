"""Descriptive progress from durable observations; independent of bandit rewards."""
from __future__ import annotations

import html
import json
import math
from statistics import median
from typing import Any

from .bandit import normalize_melody_class


def _interval(passed: int, total: int) -> tuple[float, float] | None:
    """Wilson 95% interval using tasks, never attempts."""
    if not total:
        return None
    z = 1.96
    rate = passed / total
    center = (rate + z*z/(2*total)) / (1 + z*z/total)
    margin = z * math.sqrt(rate*(1-rate)/total + z*z/(4*total*total)) / (1 + z*z/total)
    return max(0, center-margin), min(1, center+margin)


def build_progress(periods: list[dict], records: dict) -> list[dict[str, Any]]:
    periods = sorted(periods, key=lambda p: p["started_at"])
    if not periods:
        return []
    def period_for(at):
        return next(p["id"] for p in reversed(periods) if at >= p["started_at"])
    landings: dict[str, list[float]] = {}
    for landing in records["landings"]:
        for item in json.loads(landing["items_json"]):
            landings.setdefault(item, []).append(landing["created_at"])
    tasks: dict[str, list[dict]] = {}
    for run in records["runs"]:
        tasks.setdefault(run["item"], []).append(run)
    cohorts = []
    for item, runs in tasks.items():
        runs = sorted(runs, key=lambda r: (r["started_at"], r["run_id"]))
        first = runs[0]
        landed_at = min((t for t in landings.get(item, []) if t >= runs[-1]["started_at"]), default=None)
        completed = first["item_status"] == "landed"
        # Do not infer completion from worker success or stale receipts after reopening.
        relevant = runs
        mixed = len({period_for(r["started_at"]) for r in relevant}) > 1
        costs_known = all(r.get("ended_at") is not None and (r.get("est_cost_usd") or 0) > 0 for r in relevant)
        cohorts.append({
            "period": period_for(first["started_at"]),
            "class": normalize_melody_class(first.get("task_class") or first["arm_key"].split(":")[0]),
            "mixed": mixed, "completed": completed,
            "first_pass": completed and len(relevant) == 1,
            "cost": sum(r.get("est_cost_usd") or 0 for r in relevant) if costs_known else None,
            "hours": (landed_at-first["started_at"])/3600 if completed and landed_at is not None else None,
        })
    result = []
    for cls in ["all"] + sorted({t["class"] for t in cohorts}):
        rows = []
        for p in periods:
            assigned = [t for t in cohorts if t["period"] == p["id"] and (cls == "all" or t["class"] == cls)]
            usable = [t for t in assigned if not t["mixed"]]
            done = [t for t in usable if t["completed"]]
            first_pass = sum(t["first_pass"] for t in done)
            hours = [t["hours"] for t in done if t["hours"] is not None]
            missing_cost = sum(t["cost"] is None for t in usable)
            rows.append({
                "id": p["id"], "name": p["name"], "reason": p["reason"],
                "current": p.get("ended_at") is None,
                "tasks": len(usable), "completed": len(done), "unfinished": len(usable)-len(done),
                "mixed": len(assigned)-len(usable),
                "completion_rate": len(done)/len(usable) if usable else None,
                "completion_interval": _interval(len(done), len(usable)),
                "first_pass_rate": first_pass/len(done) if done else None,
                "first_pass_interval": _interval(first_pass, len(done)),
                "first_pass": first_pass,
                "cost_per_completion": sum(t["cost"] for t in usable)/len(done) if done and not missing_cost else None,
                "missing_cost": missing_cost, "timed_completions": len(hours),
                "median_hours": median(hours) if hours and len(hours) == len(done) else None,
            })
        result.append({"task_class": cls, "periods": rows})
    return result


def _chart(rows: list[dict], key: str, title: str, unit: str) -> str:
    esc = html.escape
    values = [r[key] for r in rows if r[key] is not None]
    maximum = 1 if unit == "%" else max(values, default=1) or 1
    lines = []
    for row in rows:
        value = row[key]
        label = ("Unavailable" if value is None else
                 f"{value:.0%}" if unit == "%" else
                 "$" + f"{value:.2f}" if unit == "$" else f"{value:.1f} h")
        interval_key = {"completion_rate": "completion_interval", "first_pass_rate": "first_pass_interval"}.get(key)
        interval = row.get(interval_key) if interval_key else None
        uncertainty = f" · 95% range {interval[0]:.0%}–{interval[1]:.0%}" if interval else ""
        if key == "completion_rate":
            sample = f"{row['completed']}/{row['tasks']} tasks"
        elif key == "first_pass_rate":
            sample = f"{row['first_pass']}/{row['completed']} completed tasks"
        elif key == "median_hours":
            sample = f"{row['timed_completions']}/{row['completed']} completions have timing"
        else:
            sample = f"{row['completed']} completed; {row['missing_cost']} tasks missing full worker costs"
        width = 100*value/maximum if value is not None else 0
        lines.append(
            f"<div class='progress-row'><a class='item-link' href='/telemetry?period={row['id']}'>"
            f"{esc(row['name'])}{' (current)' if row['current'] else ''}</a>"
            f"<div><strong>{label}</strong><span class='muted'>{uncertainty}</span></div>"
            f"<div class='progress-track' aria-hidden='true'><div style='width:{width:.3f}%'></div></div>"
            f"<small class='muted'>{sample}</small></div>"
        )
    return f"<article class='progress-chart'><h3>{esc(title)}</h3>{''.join(lines)}</article>"


def render_progress(groups: list[dict], task_names: dict[str, str]) -> str:
    if not groups:
        return ""
    def group_body(group):
        rows = group["periods"]
        charts = "".join(_chart(rows, key, title, unit) for key, title, unit in (
            ("completion_rate", "Tasks completed so far ↑", "%"),
            ("cost_per_completion", "Recorded worker cost per completion ↓", "$"),
            ("median_hours", "Median time to completion ↓", "h"),
            ("first_pass_rate", "Completed without a worker retry ↑", "%"),
        ))
        samples = "".join(
            f"<li><strong>{html.escape(r['name'])}:</strong> {r['tasks']} tasks, "
            f"{r['unfinished']} unfinished or parked, {r['mixed']} spanning periods excluded."
            f" <span class='muted'>{html.escape(r['reason'])}</span></li>" for r in rows
        )
        return f"<div class='progress-grid'>{charts}</div><ul>{samples}</ul>"
    current = groups[0]["periods"][-1]
    early = ("<p><strong>Too early to judge improvement.</strong> The current period has "
             f"{current['completed']} completed tasks out of {current['tasks']} eligible tasks. "
             "Let more work finish before interpreting differences.</p>"
             if current["completed"] < 5 else "")
    overall = group_body(groups[0])
    classes = "".join(
        f"<details><summary>{html.escape(task_names.get(g['task_class'], g['task_class']))}</summary>"
        f"{group_body(g)}</details>" for g in groups[1:]
    )
    return (
        "<section class='card bandit-story'><h2>Are we improving?</h2>"
        "<p>Progress across learning periods, oldest first. ↑ Higher is better; ↓ lower is better.</p>" + early +
        "<p class='muted'>These are observations, not proof that a methodology caused improvement. "
        "Newer periods have had less time to finish. Overall results also change with the task mix; "
        "open a task type below for a closer comparison.</p>" + overall +
        "<h3>Compare the same kind of work</h3>" + (classes or "<p>No worker tasks recorded yet.</p>") +
        "<details class='bandit-method'><summary>How these comparisons are measured</summary>"
        "<p>Each task is counted once, in the period of its first recorded build attempt, using that attempt’s task type. "
        "Tasks with build attempts across periods are shown as mixed and excluded from the charts. "
        "Completion means the task is marked landed, not merely that a worker passed its checks. "
        "Unfinished and parked tasks remain in the completion denominator; they are not declared failures.</p>"
        "<p>Worker cost includes recorded build retries and unsuccessful tasks, divided by completed tasks. "
        "It excludes reviews, design, diagnosis, infrastructure and subscription billing. "
        "Missing or zero cost records make that period’s cost unavailable, not free. "
        "Time runs from the first recorded build attempt to a successful landing receipt, including waiting; "
        "missing receipts make timing unavailable. First-attempt success is measured among completed tasks.</p>"
        "<p>The same definitions are applied to all periods without using historical bandit reward scores. "
        "95% ranges describe task-level sampling uncertainty, not differences in task difficulty or incomplete history. "
        "Only recorded attempts are available; imported tasks may have earlier unrecorded work. "
        "Historical cohorts can still change as their tasks finish. These charts do not affect model routing.</p>"
        "</details></section>"
    )
