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


def render_progress(groups: list[dict], task_names: dict[str, str]) -> str:
    if not groups:
        return ""
    esc = html.escape
    comparable = []
    for group in groups[1:]:
        rows = group["periods"]
        if len(rows) < 2:
            continue
        previous, current = rows[-2:]
        # A display threshold, not statistical proof of improvement.
        if min(previous["completed"], current["completed"]) >= 5:
            comparable.append((group["task_class"], previous, current))
    if comparable:
        answer = "We have early comparisons, but cannot yet say the new approach is better overall."
        explanation = ("Some task types now have completed work in both periods. "
                       "The evidence below compares their time, worker cost and retries. "
                       "Different task difficulty and unfinished work can still explain differences.")
    else:
        answer = "Too early to tell whether the new approach is better."
        explanation = ("We need more completed tasks of the same kind under both approaches. "
                       "Work still underway is not a failure.")
    findings = []
    for cls, previous, current in comparable:
        facts = []
        if previous["median_hours"] is not None and current["median_hours"] is not None:
            facts.append(f"Median completion time: {current['median_hours']:.1f} hours now, "
                         f"{previous['median_hours']:.1f} hours previously.")
        if previous["cost_per_completion"] is not None and current["cost_per_completion"] is not None:
            facts.append("Recorded worker cost per completion: "
                         + "$" + f"{current['cost_per_completion']:.2f} now, "
                         + "$" + f"{previous['cost_per_completion']:.2f} previously.")
        facts.append(f"Completed without a worker retry: {current['first_pass']}/{current['completed']} now, "
                     f"{previous['first_pass']}/{previous['completed']} previously.")
        findings.append(f"<h3>{esc(task_names.get(cls, cls))}</h3><p>{esc(' '.join(facts))}</p>")
    evidence = []
    for group in groups:
        rows = []
        for row in group["periods"]:
            name = esc(row["name"])
            timing = f"{row['median_hours']:.1f} h" if row["median_hours"] is not None else "Unavailable"
            cost = "$" + f"{row['cost_per_completion']:.2f}" if row["cost_per_completion"] is not None else "Unavailable"
            rows.append(
                f"<article class='bandit-note'><h4><a class='item-link' href='/telemetry?period={row['id']}'>"
                f"{name}</a></h4><p>{row['completed']} completed · {row['unfinished']} unfinished or parked</p>"
                f"<p class='muted'>Median completion time: {timing}. Recorded worker cost per completion: {cost}. "
                f"Completed without a worker retry: {row['first_pass']}/{row['completed']}.</p>"
                f"<p class='muted'>{row['mixed']} tasks spanning periods excluded. "
                f"{row['missing_cost']} tasks missing full worker costs; "
                f"{row['timed_completions']}/{row['completed']} completions have timing.</p></article>"
            )
        title = "All task types (different work mixes)" if group["task_class"] == "all" else task_names.get(group["task_class"], group["task_class"])
        evidence.append(f"<details><summary>{esc(title)}</summary>{''.join(rows)}</details>")
    return (
        "<section class='card bandit-story'><h2>Are we improving?</h2>"
        f"<p><strong>{esc(answer)}</strong></p><p>{esc(explanation)}</p>"
        "<p class='muted'>The question is whether similar work costs less, finishes sooner, "
        "and needs fewer retries—not whether older work has finished.</p>"
        "<details class='bandit-method'><summary>See supporting evidence</summary>"
        + "".join(findings) + "".join(evidence) +
        "<p class='muted'>Each task belongs to its first recorded build period and task type. "
        "Completed means landed. Tasks with attempts in multiple periods are excluded. "
        "Early comparisons appear after at least five completions of the same type in each of the latest two periods; "
        "that is a minimum sample for display, not proof of improvement.</p>"
        "<p class='muted'>Time includes waiting from first build to landing. Worker cost includes retries "
        "and unsuccessful tasks, divided by completions; it excludes other roles and infrastructure. "
        "Missing records are unavailable, not zero. Unfinished work can change these numbers. "
        "Only recorded attempts are included. These observations do not establish causation "
        "or change model routing.</p></details></section>"
    )
