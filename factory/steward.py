"""Autonomous Factory Steward (Duty Officer) for the Melody Software Factory.

Dormant (zero tokens, zero latency) on healthy ticks. Wakes ONLY on anomalies:
  1. `runaway_lane`: Running worker is idle with no progress (`build` idle >= 20m) or exceeds hard ceiling (`design`: 25m, `build`: 180m).
  2. `paused_diagnosis`: Item hit `>= diagnosis_pause_failures` consecutive failures without diagnosis.
  3. `reviewer_error_loop`: Item hit `>= 2` consecutive `reviewer_error` runs without advancing.
  4. `coupled_gate_failure`: Item failed `push-gate.sh` while sibling items in the same `group_id`
     are still unfinished and `atomic_group` is unset.

Inspects logs, reviews, Chair rulings, and worktree state READ-ONLY (routed via BanditRouter
`diagnosis` class) and emits strictly validated typed DB actions (`rerun`, `stop_and_requeue`,
`group_coupled_items`, `park`, `escalate`) — never raw shell commands or kill lists.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, replace
import json
import os
from pathlib import Path
import re
import subprocess
import time
from typing import Any, Callable

from .bandit import BanditRouter, PoolQuotaSnapshot
from .cargo_placement import find_local_cargo_bypass
from .config import FactoryConfig
from .prompts import render_prompt
from .pool_slots import NoPoolSlot
from .reviewer import _invoke_one_cli_reviewer, _model_routes
from .score_gaps import COMPLETION_NOTE, paused_gap_completion
from .state import FactoryStore, WorkItemRow
from .usage import UsageMetrics, unwrap_cli_output_and_usage

_FORBIDDEN_SHELL_RE = re.compile(r"\b(?:killall|pkill|pgrep|rm\s+-rf)\b")
VALID_STEWARD_ACTIONS: frozenset[str] = frozenset(
    {"wait_for_prerequisites", "reject_gap", "request_gap_spec", "rerun", "promote_to_build", "stop_and_requeue", "group_coupled_items", "park", "flag_factory_bug", "escalate"}
)
FLAT_PATCH_CHECKPOINT = "flat_patch_checkpoint"
PROGRESS_CHECKPOINT_SECONDS = 900
PAUSED_DIAGNOSIS_TIMEOUT_SECONDS = 900
STEWARD_COOLDOWN_SECONDS = 120


@dataclass(frozen=True)
class StewardIncident:
    kind: str  # "runaway_lane" | "paused_diagnosis" | "reviewer_error_loop" | "coupled_gate_failure"
    item: str
    run_id: str | None
    summary: str
    severity_round: int = 2
    elapsed_min: float = 0.0
    sibling_items: tuple[str, ...] = ()
    failed_route: tuple[str, str] | None = None


@dataclass(frozen=True)
class StewardDecision:
    action: str
    diagnosis: str
    evidence: str = ""
    fix_scope: str = ""
    atomic_group: str | None = None
    coupled_items: tuple[str, ...] = ()
    depends_on: tuple[str, ...] = ()
    park_reason: str = ""
    queue_compiler_item: str | None = None
    question_for_doug: str = ""
    recommendation: str = ""
    steward_pool: str = "injected-steward"
    steward_model: str = "steward"
    steward_effort: str = "high"


def _latest_worker_activity_ts(
    config: FactoryConfig,
    run: dict[str, Any],
    *,
    started_at: float,
) -> float:
    """Return latest observed progress timestamp (log write, worktree edit/commit, or Cargo offload job)."""
    latest = float(started_at)

    log_path_raw = run.get("log_path")
    if log_path_raw:
        lp = Path(str(log_path_raw))
        try:
            st = lp.stat()
            if st.st_size > 0 and st.st_mtime > latest:
                latest = st.st_mtime
        except OSError:
            pass

    slug = str(run.get("worktree_slug") or "").strip()
    wt = (config.worktrees_root / slug) if slug else None
    if wt is not None and wt.is_dir():
        if (wt / ".git").exists():
            try:
                ct = subprocess.run(
                    ["git", "-C", str(wt), "log", "-n", "1", "--format=%ct"],
                    capture_output=True,
                    text=True,
                    timeout=3,
                    check=False,
                )
                if ct.returncode == 0 and ct.stdout.strip():
                    latest = max(latest, float(ct.stdout.strip()))
            except (OSError, ValueError, subprocess.SubprocessError):
                pass
            try:
                st_proc = subprocess.run(
                    ["git", "-C", str(wt), "status", "--porcelain"],
                    capture_output=True,
                    text=True,
                    timeout=3,
                    check=False,
                )
                if st_proc.returncode == 0:
                    for ln in st_proc.stdout.splitlines()[:40]:
                        rel = ln[3:].strip().split(" -> ")[-1].strip('"')
                        if not rel:
                            continue
                        try:
                            mt = (wt / rel).stat().st_mtime
                            if mt > latest:
                                latest = mt
                        except OSError:
                            continue
            except (OSError, subprocess.SubprocessError):
                pass

        offload_dir = getattr(config, "cargo_offload_dir", None) or (Path.home() / ".cache" / "melody-cargo-offload")
        req_root = Path(offload_dir) / "requests"
        if req_root.is_dir():
            wt_str = str(wt)
            try:
                for rj in req_root.glob("*/*/request.json"):
                    try:
                        st_r = rj.stat()
                        if st_r.st_mtime <= latest:
                            continue
                        rec = json.loads(rj.read_text(encoding="utf-8", errors="replace"))
                        if isinstance(rec, dict) and str(rec.get("repo") or "") == wt_str:
                            latest = max(latest, st_r.st_mtime)
                            for child in rj.parent.iterdir():
                                try:
                                    cm = child.stat().st_mtime
                                    if cm > latest:
                                        latest = cm
                                except OSError:
                                    continue
                    except (OSError, json.JSONDecodeError):
                        continue
            except OSError:
                pass

    # JSON-buffered CLI pools (claude / agy) hold stdout until exit, so worker.log can stay 0B
    # while the agent is actively streaming tool calls to its local JSONL transcript.
    pool = str(run.get("pool") or "").strip().lower()
    run_id = str(run.get("run_id") or "").strip()
    if pool == "claude" and slug:
        claude_projects = Path.home() / ".claude" / "projects"
        if claude_projects.is_dir():
            try:
                for proj_dir in claude_projects.iterdir():
                    if slug not in proj_dir.name or not proj_dir.is_dir():
                        continue
                    for tf in proj_dir.glob("*.jsonl"):
                        try:
                            mt = tf.stat().st_mtime
                            if mt > latest:
                                latest = mt
                        except OSError:
                            continue
            except OSError:
                pass
    elif pool == "agy" and (slug or run_id):
        agy_brain = Path.home() / ".gemini" / "antigravity-cli" / "brain"
        if agy_brain.is_dir():
            try:
                for tf in agy_brain.glob("*/.system_generated/logs/transcript.jsonl"):
                    try:
                        mt = tf.stat().st_mtime
                        if mt <= latest:
                            continue
                        with tf.open("r", encoding="utf-8", errors="replace") as fh:
                            head_txt = fh.read(8192)
                        if (run_id and run_id in head_txt) or (slug and slug in head_txt):
                            latest = mt
                    except OSError:
                        continue
            except OSError:
                pass

    return latest


def _current_gate_failure_run(store: FactoryStore, row: WorkItemRow) -> str | None:
    """Bind coupling evidence to a completed candidate with no replacement admission."""
    if not row.head_sha or not (row.last_failure_sig or "").startswith("gate_rc:"):
        return None
    if any(run["item"] == row.item for run in store.list_active_runs()):
        return None
    runs = store.list_runs_for_item(row.item)
    failed = next((run for run in runs if run["status"] == "failed"
        and run.get("head_sha") == row.head_sha
        and run.get("failure_class") == row.last_failure_sig), None)
    if failed is None or failed.get("ended_at") is None:
        return None
    # Landing retains the successful run's completion time. Racers were admitted
    # before completion; a subsequent worker invalidates this failure's authority,
    # even when quota/stop recovery preserves the item's old head and signature.
    if any(run["run_id"] != failed["run_id"]
           and run["started_at"] >= failed["ended_at"] for run in runs):
        return None
    return str(failed["run_id"])


def detect_steward_incidents(
    config: FactoryConfig,
    store: FactoryStore,
    *,
    now: float | None = None,
    design_max_min: float = 25.0,
    build_max_min: float = 180.0,
    build_idle_max_min: float = 20.0,
) -> list[StewardIncident]:
    """Find anomalies requiring Steward intervention in Factory state and local process evidence."""
    ts = time.time() if now is None else now
    incidents: list[StewardIncident] = []
    seen_items: set[str] = set()

    # Cooldown guard: do not re-trigger Steward on the exact same run_id or item within 120s
    recent_actions = store.list_steward_actions(limit=40)
    # Fleet actions use a separate cooldown even when they cite a particular run.
    recently_handled_runs = {
        str(a["run_id"])
        for a in recent_actions
        if a.get("run_id") and a["item"] != "_fleet" and (ts - float(a.get("created_at") or 0.0)) < 600.0
    }
    recently_handled_items = {
        (str(a["item"]), str(a["incident_kind"]))
        for a in recent_actions
        if (ts - float(a.get("created_at") or 0.0)) < STEWARD_COOLDOWN_SECONDS
    }

    # 1. Runaway / wedged active lanes (inactivity-based for build + hard ceiling backstop)
    reviewing_items = set()
    for run in store.list_active_runs():
        rid = str(run["run_id"])
        item_id = str(run["item"])
        if run.get("head_sha"):
            reviewing_items.add(item_id)
            continue
        if rid in recently_handled_runs:
            continue
        if (config.effective_runs_dir / rid / "exit.json").is_file():
            continue
        started = float(run.get("started_at") or ts)
        elapsed_m = max(0.0, (ts - started) / 60.0)
        stage = str(run.get("stage") or "build")
        if stage == "design":
            if elapsed_m >= design_max_min:
                incidents.append(
                    StewardIncident(
                        kind="runaway_lane",
                        item=item_id,
                        run_id=rid,
                        summary=f"Run {rid} ({run.get('pool')}:{run.get('model')}) exceeded design wall limit ({elapsed_m:.1f}m >= {design_max_min:.0f}m)",
                        severity_round=2,
                        elapsed_min=elapsed_m,
                    )
                )
                seen_items.add(item_id)
            continue

        last_act = _latest_worker_activity_ts(config, run, started_at=started)
        idle_m = max(0.0, (ts - last_act) / 60.0)
        if elapsed_m >= build_max_min:
            incidents.append(
                StewardIncident(
                    kind="runaway_lane",
                    item=item_id,
                    run_id=rid,
                    summary=f"Run {rid} ({run.get('pool')}:{run.get('model')}) exceeded build hard ceiling ({elapsed_m:.1f}m >= {build_max_min:.0f}m; idle {idle_m:.1f}m)",
                    severity_round=2,
                    elapsed_min=elapsed_m,
                )
            )
            seen_items.add(item_id)
        elif elapsed_m >= build_idle_max_min and idle_m >= build_idle_max_min:
            incidents.append(
                StewardIncident(
                    kind="runaway_lane",
                    item=item_id,
                    run_id=rid,
                    summary=f"Run {rid} ({run.get('pool')}:{run.get('model')}) stalled with no worktree/Cargo/log activity for {idle_m:.1f}m >= {build_idle_max_min:.0f}m (elapsed {elapsed_m:.1f}m)",
                    severity_round=2,
                    elapsed_min=elapsed_m,
                )
            )
            seen_items.add(item_id)

    all_items = store.list_items()
    by_group: dict[str, list[WorkItemRow]] = {}
    for it in all_items:
        if it.group_id:
            by_group.setdefault(it.group_id, []).append(it)

    # The fleet's 40-action window can roll over during a single cooldown.
    # Keep both decisions and the one retry per pause durable across sweeps.
    already_diagnosed_paused_runs = set()
    last_attempt = {}
    if any(row.status == "paused_diagnosis" for row in all_items):
        for a in store._conn.execute(
            """SELECT item, run_id, action, steward_pool, steward_model, created_at
               FROM steward_actions WHERE incident_kind='paused_diagnosis'
               AND item IN (SELECT item FROM work_items WHERE status='paused_diagnosis')
               ORDER BY id"""
        ):
            if ts - a["created_at"] < STEWARD_COOLDOWN_SECONDS:
                recently_handled_items.add((a["item"], "paused_diagnosis"))
            if a["run_id"] and a["action"] not in {"steward_error", "steward_exhausted"}:
                already_diagnosed_paused_runs.add(a["run_id"])
            last_attempt[a["item"], a["run_id"]] = a

    already_diagnosed_coupled_items = {
        str(a["item"])
        for a in recent_actions
        if str(a.get("incident_kind")) == "coupled_gate_failure" and (ts - float(a.get("created_at") or 0.0)) < 3600.0
    }

    for row in all_items:
        if row.item in seen_items:
            continue

        if row.status == "parked_score_gap":
            gap = store.latest_score_gap(row.item)
            resolution = store.score_gap_resolution(gap["id"]) if gap else None
            from .score_gaps import resolution_current
            if gap and (resolution is None or not resolution_current(store, row.item, resolution)) and (row.item, "score_gap") not in recently_handled_items:
                recent = store.list_runs_for_item(row.item, limit=8)
                gap_run = next((r for r in recent if str(r.get("status") or "") == "score_gap"), None) or (recent[0] if recent else None)
                incidents.append(StewardIncident(
                    kind="score_gap", item=row.item,
                    run_id=str(gap_run["run_id"]) if gap_run else None,
                    summary="Verify Score gap before retry or prerequisite assignment: " + json.dumps(gap),
                    severity_round=max(2, row.round_count)))
            continue

        # A recovery stop (owner/Proxy prohibition or unresolved Retrospective split_item) leaves nothing for
        # Steward to renew; waking it would spend tokens on a decision the store must refuse.
        if row.status in {"paused_diagnosis", "queued"} and store.recovery_stop(row.item) is not None:
            continue

        # 2. Paused whole-path diagnosis (2nd+ consecutive failure)
        # Never re-run Steward on an item already parked for `[Factory Plumbing]` or whose latest run_id was already diagnosed.
        if row.status == "paused_diagnosis":
            if (row.item in reviewing_items or (row.park_reason or "").startswith("[Factory Plumbing]")
                    or (row.item, "paused_diagnosis") in recently_handled_items):
                continue  # Do not fall through to a coupled gate diagnosis during cooldown.
            latest_runs = store.list_runs_for_item(row.item, limit=1)
            last_rid = str(latest_runs[0]["run_id"]) if latest_runs else None
            reopened = (row.diagnosis_note or "").startswith(("[Duty Officer]", COMPLETION_NOTE))
            if last_rid in already_diagnosed_paused_runs and not reopened:
                continue
            prior = last_attempt.get((row.item, last_rid))
            if prior and (reopened or not last_rid) and row.updated_at > prior["created_at"]:
                prior = None
            if prior and prior["action"] == "steward_exhausted":
                continue
            if paused_gap_completion(store, config, row.item) is not None:
                continue  # An independent completion review is due and will decide this pause.
            incidents.append(
                StewardIncident(
                    kind="paused_diagnosis",
                    item=row.item,
                    run_id=last_rid,
                    summary=(f"{row.item} paused after {row.consecutive_failures} failures ({row.last_failure_sig or 'unknown'}). "
                             f"Retained diagnosis and intervention evidence: {row.diagnosis_note or 'none'}"),
                    severity_round=max(2, row.round_count),
                    failed_route=((prior["steward_pool"], prior["steward_model"])
                                  if prior and prior["action"] == "steward_error" else None),
                )
            )
            seen_items.add(row.item)
            continue

        # 3. Coupled push-gate failure with unfinished siblings in the same group
        if (
            row.status == "queued"
            and not (row.diagnosis_note or "").startswith("[Duty Officer]")
            and not (row.park_reason or "").startswith("[Factory Plumbing]")
            and row.item not in already_diagnosed_coupled_items
            and (row.last_failure_sig or "").startswith("gate_rc:")
            and row.group_id
            and not row.atomic_group
            and (row.item, "coupled_gate_failure") not in recently_handled_items
        ):
            sibs = [
                s.item
                for s in by_group.get(row.group_id, [])
                if s.item != row.item and s.status not in {"landed", "parked"}
            ]
            gate_run_id = _current_gate_failure_run(store, row)
            if sibs and gate_run_id:
                incidents.append(
                    StewardIncident(
                        kind="coupled_gate_failure",
                        item=row.item,
                        run_id=gate_run_id,
                        summary=(f"{row.item} failed push-gate ({row.last_failure_sig}) in run {gate_run_id} "
                                 f"at {row.head_sha} while siblings {sibs} are unfinished"),
                        severity_round=2,
                        sibling_items=tuple([row.item, *sibs]),
                    )
                )
                seen_items.add(row.item)
                continue

        # 4. Consecutive reviewer_error loop (>= 2 back-to-back reviewer_error runs)
        if row.status == "queued" and (row.item, "reviewer_error_loop") not in recently_handled_items:
            recent_r = store.list_runs_for_item(row.item, limit=2)
            if len(recent_r) >= 2 and all(str(r.get("status")) == "reviewer_error" for r in recent_r):
                rid0 = str(recent_r[0]["run_id"])
                if rid0 not in recently_handled_runs:
                    incidents.append(
                        StewardIncident(
                            kind="reviewer_error_loop",
                            item=row.item,
                            run_id=rid0,
                            summary=f"{row.item} hit 2 consecutive reviewer_error runs ({recent_r[0].get('failure_class')})",
                            severity_round=2,
                        )
                    )
                    seen_items.add(row.item)

    # 5. Fleet & Build-Host Infrastructure Anomalies (`item="_fleet"`, 1h cooldown)
    recently_handled_fleet = {
        str(a["incident_kind"])
        for a in recent_actions
        if str(a.get("item")) == "_fleet" and (ts - float(a.get("created_at") or 0.0)) < 3600.0
    }
    host_samples = store.latest_host_samples()
    if host_samples:
        from .hosts import discover_build_hosts, is_any_build_host_overloaded

        eff_offload = getattr(config, "cargo_offload_dir", None)
        ssh_specs = [s for s in discover_build_hosts(config, offload_root=eff_offload) if s.mode == "ssh"]
        active_runs = store.list_active_runs()
        live_worker_runs = [
            r for r in active_runs
            if not r.get("head_sha")
            and not (config.effective_runs_dir / str(r["run_id"]) / "exit.json").is_file()
        ]
        reachable_ssh = [
            s for s in ssh_specs
            if s.hosts_file
            and host_samples.get(s.host_id, {}).get("reachable")
            and not is_any_build_host_overloaded([host_samples[s.host_id]])
        ]

        # 5a. Configured SSH build host unreachable while live workers are running.
        # Suppress repeat hourly wakes across the same contiguous secondary-host outage epoch
        # while at least one healthy non-overloaded SSH host continues serving builds.
        if live_worker_runs and "build_host_unreachable" not in recently_handled_fleet:
            down_specs = [
                s for s in ssh_specs
                if s.host_id in host_samples and not host_samples[s.host_id].get("reachable")
            ]
            if down_specs:
                suppress_repeat = False
                if reachable_ssh:
                    last_row = store._conn.execute(
                        "SELECT MAX(created_at) FROM steward_actions "
                        "WHERE item='_fleet' AND incident_kind='build_host_unreachable'"
                    ).fetchone()
                    last_unreach_ts = float(last_row[0]) if last_row and last_row[0] is not None else 0.0
                    if last_unreach_ts > 0.0:
                        def _already_down_continuously(host_id: str) -> bool:
                            was_down = store._conn.execute(
                                "SELECT 1 FROM host_samples WHERE host_id=? AND reachable=0 AND sampled_at<=? LIMIT 1",
                                (host_id, last_unreach_ts),
                            ).fetchone() is not None
                            recovered_since = store._conn.execute(
                                "SELECT 1 FROM host_samples WHERE host_id=? AND reachable=1 AND sampled_at>? LIMIT 1",
                                (host_id, last_unreach_ts),
                            ).fetchone() is not None
                            return was_down and not recovered_since

                        suppress_repeat = all(_already_down_continuously(s.host_id) for s in down_specs)
                if not suppress_repeat:
                    down_hosts = [f"{s.host_id} ({s.hosts_file or s.ssh_port})" for s in down_specs]
                    incidents.append(
                        StewardIncident(
                            kind="build_host_unreachable",
                            item="_fleet",
                            run_id=None,
                            summary=f"Configured SSH offload host(s) unreachable during active runs: {', '.join(down_hosts)}",
                            severity_round=2,
                        )
                    )

        # 5b. Multi-host starvation (e.g. >= 6 jobs in 2h all hitting one host while another reachable 32-core host got 0)
        if len(reachable_ssh) >= 2 and "build_host_starvation" not in recently_handled_fleet:
            off_dir = eff_offload or (Path.home() / ".cache" / "melody-cargo-offload")
            req_root = off_dir / "requests"
            counts_by_file = {s.hosts_file: 0 for s in reachable_ssh}
            distinct_repos: set[str] = set()
            if req_root.is_dir():
                default_hfile = str(off_dir / "hosts.json")
                for rj in req_root.glob("*/*/request.json"):
                    try:
                        if (ts - rj.stat().st_mtime) > 7200.0:
                            continue
                        rec = json.loads(rj.read_text(encoding="utf-8", errors="replace"))
                    except (OSError, json.JSONDecodeError):
                        continue
                    if not isinstance(rec, dict):
                        continue
                    cap_at = float(rec.get("captured_at") or 0.0)
                    if cap_at > 0 and (ts - cap_at) > 7200.0:
                        continue
                    hcfg = str(rec.get("hosts_config") or default_hfile)
                    if hcfg in counts_by_file:
                        counts_by_file[hcfg] += 1
                        wt_key = str(rec.get("repo") or rj.parent.parent.name or "").strip()
                        if wt_key:
                            distinct_repos.add(wt_key)
            total_jobs = sum(counts_by_file.values())
            starved = [s for s in reachable_ssh if counts_by_file.get(s.hosts_file, 0) == 0]
            if total_jobs >= 6 and len(distinct_repos) >= 2 and starved:
                dist_str = ", ".join(f"{Path(k).name}={v}" for k, v in sorted(counts_by_file.items()))
                starved_names = ", ".join(f"{s.host_id} ({Path(s.hosts_file).name})" for s in starved)
                incidents.append(
                    StewardIncident(
                        kind="build_host_starvation",
                        item="_fleet",
                        run_id=None,
                        summary=f"Reachable SSH build host(s) {starved_names} received 0 of {total_jobs} Cargo jobs in last 2h ({dist_str})",
                        severity_round=2,
                    )
                )

        # 5c. Confirm an SSH-assigned worker is compiling on the overloaded coordinator.
        local_samp = host_samples.get("local")
        if (
            active_runs
            and local_samp
            and reachable_ssh
            and "local_cargo_bleed" not in recently_handled_fleet
        ):
            l_cpus = max(1.0, float(local_samp.get("cpus") or 1.0))
            l_load = float(local_samp.get("load_1m") or 0.0)
            idle_ssh = [
                s.host_id
                for s in reachable_ssh
                if float(host_samples[s.host_id].get("load_1m") or 0.0) < 2.0
            ]
            if l_load >= max(8.0, l_cpus * 0.75) and idle_ssh:
                bypass = find_local_cargo_bypass(config.effective_runs_dir, active_runs)
                if bypass is not None:
                    incidents.append(
                        StewardIncident(
                            kind="local_cargo_bleed",
                            item="_fleet",
                            run_id=bypass.run_id,
                            summary=(f"rustc PID {bypass.compiler_pid} is compiling on the coordinator for "
                                     f"{bypass.item} (run {bypass.run_id}). Its placement receipt "
                                     f"{bypass.placement_receipt} specifies SSH-only via {bypass.hosts_config}. "
                                     f"Local load_1m={l_load:.1f} ({int(l_cpus)} CPUs), idle SSH hosts {idle_ssh}"),
                            severity_round=2,
                        )
                    )

    # 5d. Systemic wall-limit churn (>= 4 runaway_lane stops in 6h across the fleet, with >=1 new since last churn)
    if "wall_limit_churn" not in recently_handled_fleet:
        last_churn_ts = max(
            (
                float(a.get("created_at") or 0.0)
                for a in recent_actions
                if str(a.get("incident_kind") or "") == "wall_limit_churn"
            ),
            default=0.0,
        )
        recent_runaways = [
            a for a in recent_actions
            if str(a.get("incident_kind") or "") == "runaway_lane"
            and (ts - float(a.get("created_at") or 0.0)) < 21600.0
        ]
        has_new_runaway = any(float(a.get("created_at") or 0.0) > last_churn_ts for a in recent_runaways)
        if len(recent_runaways) >= 4 and has_new_runaway:
            by_item: dict[str, int] = {}
            for a in recent_runaways:
                it_name = str(a.get("item") or "?")
                by_item[it_name] = by_item.get(it_name, 0) + 1
            breakdown = ", ".join(f"{k}={v}" for k, v in sorted(by_item.items(), key=lambda kv: (-kv[1], kv[0]))[:5])
            incidents.append(
                StewardIncident(
                    kind="wall_limit_churn",
                    item="_fleet",
                    run_id=None,
                    summary=f"{len(recent_runaways)} runaway_lane wall-limit stops in last 6h ({breakdown}) — systemic build/test duration or wall-limit bottleneck",
                    severity_round=2,
                )
            )

    return incidents


def select_steward_arm(
    config: FactoryConfig,
    *,
    router: BanditRouter | None = None,
    quotas: dict[str, PoolQuotaSnapshot] | None = None,
    round_number: int = 2,
    exclude_pools: set[str] | None = None,
    tried: set[str] | frozenset[str] = frozenset(),
    now: float | None = None,
) -> tuple[str, str, str, str, tuple[str, ...]] | None:
    from .reviewer import select_cross_vendor_reviewer

    return select_cross_vendor_reviewer(
        config, None, router=router, quotas=quotas, review_stage="diagnosis",
        avoid_pools=(exclude_pools or set(),), tried=tried, now=now, steward=True,
    )


def build_steward_prompt(
    *,
    config: FactoryConfig,
    store: FactoryStore,
    incident: StewardIncident,
    row: WorkItemRow,
    worktree_path: Path,
) -> str:
    runs = store.list_runs_for_item(row.item, limit=4)
    reviews = store.list_reviews(item=row.item, limit=4)
    chairs = store.list_chair_rulings(item=row.item, limit=3)

    wt_status = ""
    wt_log = ""
    if (worktree_path / ".git").exists():
        wt_status = subprocess.run(
            ["git", "-C", str(worktree_path), "status", "-s"],
            capture_output=True,
            text=True,
            check=False,
        ).stdout.strip()
        wt_log = subprocess.run(
            ["git", "-C", str(worktree_path), "log", "-3", "--oneline"],
            capture_output=True,
            text=True,
            check=False,
        ).stdout.strip()

    wlog_tail = ""
    if incident.run_id:
        wlog_p = config.effective_runs_dir / incident.run_id / "worker.log"
        if wlog_p.is_file():
            try:
                wlog_tail = wlog_p.read_text(encoding="utf-8", errors="replace")[-3500:]
            except OSError:
                wlog_tail = ""

    adjacent = [it for it in store.list_items()
                if it.item in row.depends_on or row.item in it.depends_on]
    wlog_tail += "\nAdjacent approved task boundaries (do not make a successor a prerequisite):\n" + json.dumps([
        {"item": it.item, "depends_on": it.depends_on, "spec": it.spec_text,
         "approved": bool(it.spec_approved_by)} for it in adjacent])
    if incident.kind == "score_gap":
        related = [{"item": it.item, "title": it.title, "status": it.status,
                    "depends_on": it.depends_on, "spec_sha256": it.spec_sha256,
                    "approved": bool(it.spec_approved_by)} for it in store.list_items()]
        wlog_tail += "\nPrerequisite candidates (read their sealed specs before linking):\n" + json.dumps(related)

    runs_summary = "\n".join(
        f"- {r['run_id']}: status={r['status']} pool={r.get('pool')}:{r.get('model')} fail={r.get('failure_class')}"
        for r in runs
    )
    rev_summary = "\n".join(
        f"- {rv['run_id']} ({rv['reviewer_pool']}:{rv['reviewer_model']} -> {rv['verdict']}:{rv['rejection_reason']}): {str(rv.get('notes') or '')}"
        for rv in reviews
    )
    from .chair import current_repair_directives, format_proxy_decisions_context
    chair_summary = current_repair_directives(store, row) + "\n" + "\n".join(
        f"- {cr['run_id']} -> {cr['final_verdict']}: {cr.get('chair_summary', '')}"
        for cr in chairs
    )

    fleet_lines: list[str] = []
    for hid, hs in sorted(store.latest_host_samples().items()):
        fleet_lines.append(
            f"- {hid} ({hs.get('hostname')}): reachable={hs.get('reachable')} "
            f"cpus={hs.get('cpus')} load_1m={hs.get('load_1m')} mem_pct={hs.get('mem_pct')}% "
            f"disk_free_gib={hs.get('disk_free_gib')} sources={hs.get('config_sources')}"
        )

    from .repair_history import build_repair_history_context

    repair_history = ("(fleet incident: no single item's repair history)" if row.item == "_fleet"
                      else build_repair_history_context(config.repo_root, store, row))
    prompt = render_prompt(
        "steward",
        incident_kind=incident.kind,
        incident_summary=incident.summary,
        item_id=row.item,
        status=row.status,
        pipeline_stage=row.pipeline_stage,
        round_count=row.round_count,
        max_rounds=row.max_rounds,
        sibling_items=list(incident.sibling_items),
        worktree_path=worktree_path,
        wt_log=wt_log or "(none)",
        wt_status=wt_status or "(clean)",
        spec_text=(row.spec_text or "").strip(),
        runs_summary=runs_summary or "(none)",
        rev_summary=rev_summary or "(none)",
        chair_summary=chair_summary or "(none)",
        wlog_tail=wlog_tail or "(empty)",
        fleet_telemetry="\n".join(fleet_lines) if fleet_lines else "(no host samples)",
        repair_history=repair_history,
    )
    proxy_context = format_proxy_decisions_context(store.effective_proxy_decisions(row.item))
    return f"{prompt}\n{proxy_context}" if proxy_context else prompt


def parse_steward_json(
    raw_text: str,
    *,
    incident: StewardIncident,
    steward_pool: str = "injected-steward",
    steward_model: str = "steward",
    steward_effort: str = "high",
    checkpoint_receipt: str | None = None,
) -> StewardDecision:
    text = raw_text.strip()
    decoder = json.JSONDecoder(strict=False)
    parsed: dict[str, Any] | None = None
    for idx in range(len(text) - 1, -1, -1):
        if text[idx] == "{":
            try:
                obj, _ = decoder.raw_decode(text, idx)
                if isinstance(obj, dict) and "action" in obj:
                    parsed = obj
                    break
            except json.JSONDecodeError:
                continue
    if parsed is None:
        raise ValueError(f"Steward output did not contain valid JSON action: {text[:240]!r}")

    # Steward has zero shell execution and returns typed DB actions only; diagnostic prose may freely
    # mention commands like `pgrep` or `pkill` when explaining why a repo script hung.

    action = str(parsed.get("action") or "").strip()
    if checkpoint_receipt:
        if (incident.kind != FLAT_PATCH_CHECKPOINT or action not in {"route_flat_patch", "park", "flag_factory_bug"}
                or parsed.get("receipt") != checkpoint_receipt):
            raise ValueError("Flat patch checkpoint decision must match its exact candidate receipt")
    elif action not in VALID_STEWARD_ACTIONS:
        raise ValueError(f"invalid Steward action {action!r}; expected {sorted(VALID_STEWARD_ACTIONS)}")
    gap_actions = {"wait_for_prerequisites", "reject_gap", "request_gap_spec"}
    if incident.kind == "score_gap" and action not in gap_actions:
        raise ValueError("Score gaps require an explicit gap resolution")
    if incident.kind != "score_gap" and action in gap_actions:
        raise ValueError("Gap resolutions require a Score gap incident")
    evidence = str(parsed.get("evidence") or "").strip()
    if action in {"reject_gap", "request_gap_spec"} and not str(parsed.get("fix_scope") or "").strip():
        raise ValueError("Gap rejection/spec request requires an explicit fix_scope")
    if action in gap_actions and not evidence:
        raise ValueError("Gap resolution requires concrete verification evidence")
    if action == "stop_and_requeue" and (not incident.run_id or incident.kind == "coupled_gate_failure"):
        action = "rerun"

    diagnosis = str(parsed.get("diagnosis") or incident.summary).strip()
    fix_scope = str(parsed.get("fix_scope") or "").strip()
    if action == "route_flat_patch" and (not evidence or not fix_scope):
        raise ValueError("Flat patch checkpoint requires progress evidence and a concrete repair scope")
    atomic_group = str(parsed["atomic_group"]).strip() if parsed.get("atomic_group") else None
    coupled = tuple(str(x).strip() for x in (parsed.get("coupled_items") or []) if str(x).strip())
    deps = tuple(str(x).strip() for x in (parsed.get("depends_on") or []) if str(x).strip())
    park_reason = str(parsed.get("park_reason") or diagnosis).strip()
    q_comp = str(parsed["queue_compiler_item"]).strip() if parsed.get("queue_compiler_item") else None
    q_doug = str(parsed.get("question_for_doug") or "").strip()
    rec = str(parsed.get("recommendation") or "Follow Sealed Spec.").strip()

    if action == "escalate" and not q_doug:
        q_doug = diagnosis

    return StewardDecision(
        action=action,
        evidence=evidence,
        diagnosis=diagnosis,
        fix_scope=fix_scope,
        atomic_group=atomic_group,
        coupled_items=coupled,
        depends_on=deps,
        park_reason=park_reason,
        queue_compiler_item=q_comp,
        question_for_doug=q_doug,
        recommendation=rec,
        steward_pool=steward_pool,
        steward_model=steward_model,
        steward_effort=steward_effort,
    )


def assess_flat_patch_checkpoint(dispatcher, row, run, worktree, *, review, ruling, receipt,
                                 quotas=None):
    """Use Steward diagnosis authority for one reviewed flat patch revision."""
    cfg, store = dispatcher.config, dispatcher.store
    incident = StewardIncident(
        kind=FLAT_PATCH_CHECKPOINT, item=row.item, run_id=run["run_id"],
        summary=(f"Fresh review #{review['id']} and Chair ruling #{ruling['id']} on {run['head_sha']} "
                 f"(base {run['base_sha']}, full diff {review['diff_sha256']}). "
                 f"Upheld findings and directives: {ruling['upheld_json']}"),
        severity_round=max(2, row.round_count),
    )
    prompt = build_steward_prompt(config=cfg, store=store, incident=incident, row=row, worktree_path=worktree)
    prompt += (
        "\nFor flat_patch_checkpoint, return only a JSON object with action (route_flat_patch, park, or "
        "flag_factory_bug), diagnosis, evidence, fix_scope, and receipt. "
        "Assess convergence using the fresh review and ruling identified in the incident. "
        "Cite concrete progress or a changed approach in evidence, and specify a bounded way to address "
        "every upheld finding in fix_scope. Authorize route_flat_patch only if one attempt via the existing "
        "independently reviewed flat patch revision is warranted. No direct rerun or cap reset is available. "
        f"Include receipt {receipt} verbatim in the JSON receipt field.\n"
    )
    started = time.monotonic()
    avoid = {run["pool"]} if run["pool"] else set()
    selected = select_steward_arm(cfg, router=dispatcher.router, quotas=quotas,
                                  round_number=incident.severity_round, exclude_pools=avoid)
    if selected is None:
        raise NoPoolSlot("no Steward available for the flat patch checkpoint")
    run_dir = cfg.effective_runs_dir / run["run_id"]
    path = run_dir / f"flat_patch_checkpoint_{review['id']}.md"
    path.write_text(prompt, encoding="utf-8")
    git_common = subprocess.check_output(
        ["git", "-C", str(worktree), "rev-parse", "--path-format=absolute", "--git-common-dir"], text=True,
    ).strip()
    codex_log: list[str] = []
    pool, model, effort, raw = _invoke_one_cli_reviewer(
        selected=selected, run_dir=run_dir, prompt_path=path, worktree_path=worktree,
        git_common=git_common, run_id=run["run_id"], item_id=row.item, config=cfg, store=store,
        router=dispatcher.router, quotas=quotas, review_stage="diagnosis", steward=True, avoid_pools=(avoid,),
        suffix=f"_flat_patch_checkpoint_{review['id']}", require_success=True,
        deadline=started + PROGRESS_CHECKPOINT_SECONDS,
        codex_log=codex_log,
    )
    if time.monotonic() - started >= PROGRESS_CHECKPOINT_SECONDS:
        raise subprocess.TimeoutExpired("Steward checkpoint", PROGRESS_CHECKPOINT_SECONDS)
    codex_sdir = cfg.pools["codex"].session_dir if "codex" in cfg.pools else None
    unwrapped, usage = unwrap_cli_output_and_usage(
        raw, log_text="".join(codex_log), pool=pool, model=model,
        cards=cfg.model_cards, codex_session_dir=codex_sdir,
    )
    return parse_steward_json(
        unwrapped, incident=incident, steward_pool=pool, steward_model=model, steward_effort=effort,
        checkpoint_receipt=receipt,
    ), usage


def _record_steward_failure(
    store: FactoryStore, row: WorkItemRow, inc: StewardIncident, failure: str, *,
    now: float | None, pool: str = "mechanical", model: str = "unavailable",
    effort: str = "", duration_sec: float = 0.0,
) -> None:
    """Publish exhaustion and its notice together, without authorizing worker recovery."""
    with store.review_application():
        if inc.failed_route:
            if store.get_item(row.item) != row or store.recovery_stop(row.item) is not None:
                return
            failure = (f"Steward could not diagnose {inc.run_id or inc.item}. "
                       f"The first attempt failed on {':'.join(inc.failed_route)}. {failure}")
            store.add_inbox_event(category="factory_plumbing", item=row.item,
                summary=f"Steward diagnosis retries exhausted for {row.item}",
                detail=failure, now=now)
        store.record_steward_action(
            item=row.item, run_id=inc.run_id, incident_kind=inc.kind,
            action="steward_exhausted" if inc.failed_route else "steward_error",
            diagnosis=failure, steward_pool=pool, steward_model=model,
            steward_effort=effort, duration_sec=duration_sec, now=now,
        )


def run_steward_sweep(
    dispatcher: Any,
    *,
    quotas: dict[str, PoolQuotaSnapshot] | None = None,
    steward_fn: Callable[[StewardIncident, str], str] | None = None,
    now: float | None = None,
) -> list[dict[str, Any]]:
    """Detect anomalies and apply validated Steward decisions. Zero cost when `incidents == []`."""
    cfg: FactoryConfig = dispatcher.config
    store: FactoryStore = dispatcher.store
    router: BanditRouter = dispatcher.router

    # Per-item deadline also runs when no assessment provider is configured/available.
    checkpoint_now = time.time() if now is None else now
    for pending in store.list_items():
        if (pending.status == "paused_diagnosis" and not pending.on_milestone
                and pending.round_count >= pending.max_rounds
                and checkpoint_now - pending.updated_at >= PROGRESS_CHECKPOINT_SECONDS
                and store.recovery_stop(pending.item) is None
                # A due, running or retrying completion review decides this pause; its rejection restarts the deadline.
                and paused_gap_completion(store, cfg, pending.item) is None):
            store.expire_progress_checkpoint(pending, now=checkpoint_now)

    if steward_fn is None and not cfg.reviewer_commands:
        return []

    incidents = detect_steward_incidents(cfg, store, now=now)
    if not incidents:
        return []

    codex_sdir = cfg.pools["codex"].session_dir if "codex" in cfg.pools else None
    applied: list[dict[str, Any]] = []

    for inc in incidents:
        is_fleet_incident = inc.item == "_fleet"
        if is_fleet_incident:
            row = WorkItemRow(
                item="_fleet",
                title="Fleet & Build-Host Health",
                tier=1,
                task_class="diagnosis",
                requires_spec=False,
                on_milestone=False,
                status="running",
                spec_text="Fleet-level build-host reachability, load balancing, and Cargo offload health.",
                spec_sha256=None,
                allowed_languages=(),
                spec_approved_by="system",
                spec_approved_at=None,
                round_count=1,
                max_rounds=4,
                cap_lifted=False,
                consecutive_failures=1,
                last_failure_sig=inc.kind,
                diagnosis_note=None,
                park_reason=None,
                branch_ref=None,
                head_sha=None,
            )
        else:
            row = store.get_item(inc.item)
            if row is None:
                continue
        gap_snapshot = store.latest_score_gap(row.item) if inc.kind == "score_gap" else None
        from .score_gaps import gap_context
        prior_resolution = store.score_gap_resolution(gap_snapshot["id"]) if gap_snapshot else None
        context_snapshot = gap_context(store, row.item,
            prior_resolution["kind"] if prior_resolution else "needs_spec",
            json.loads(prior_resolution["depends_on_json"]) if prior_resolution else ()) if gap_snapshot else None
        prerequisite_snapshot = {it.item: it.spec_sha256 for it in store.list_items()} if gap_snapshot else None
        slug = row.item.lower().replace(".", "-")
        if inc.run_id:
            inc_run = store.get_run(inc.run_id)
            if inc_run and inc_run.get("worktree_slug"):
                slug = str(inc_run["worktree_slug"])
        wt_path = cfg.worktrees_root / slug
        prompt = build_steward_prompt(
            config=cfg,
            store=store,
            incident=inc,
            row=row,
            worktree_path=wt_path,
        )
        t0 = time.time()
        usage = UsageMetrics()

        # If a runaway lane wedged on pool P, prefer diagnosing from a different pool
        wedged_pool: set[str] = set()
        if inc.run_id and inc.kind != "coupled_gate_failure":
            r_rec = store.get_run(inc.run_id)
            if r_rec and r_rec.get("pool"):
                wedged_pool = {str(r_rec["pool"])}

        from .state import read_proc_start_ticks
        activity = json.dumps({"item": row.item, "title": row.human_summary or row.title,
            "kind": inc.kind, "started_at": t0, "pid": os.getpid(),
            "proc_start_ticks": read_proc_start_ticks(os.getpid())})
        sel = None

        @contextmanager
        def track_attempt(route, _started):
            # Slot contention or a quota response can change the route after selection.
            nonlocal sel
            sel = route
            yield

        store.set_flag("steward_activity", activity)
        try:
            if steward_fn is not None:
                raw_out = steward_fn(inc, prompt)
                unwrapped, usage = unwrap_cli_output_and_usage(
                    raw_out,
                    pool="injected-steward",
                    model="steward",
                    cards=cfg.model_cards,
                )
                decision = parse_steward_json(unwrapped, incident=inc)
            else:
                tried = _model_routes(cfg, {inc.failed_route[1]}) if inc.failed_route else set()
                sel = select_steward_arm(
                    cfg,
                    router=router,
                    quotas=quotas,
                    round_number=inc.severity_round,
                    exclude_pools=wedged_pool,
                    tried=tried,
                    now=now,
                )
                if sel is None:
                    # Temporary quota or slot pressure must not spend the retry.
                    pools = cfg.runner_pools(review=True)
                    alt_arms = [
                        arm for arm in cfg.arms
                        if arm.task_class == "diagnosis" and arm.pool in pools
                        and f"{arm.pool}:{arm.model}" not in tried
                    ] if inc.failed_route else []
                    if inc.failed_route and not alt_arms:
                        _record_steward_failure(store, row, inc,
                            "No alternative Steward diagnosis model is configured.", now=now)
                        continue
                    # When every configured alternative pool is disabled or weekly-exhausted
                    # (a multi-day outage, not a short 5h window pause), fall back once to the
                    # sole quota-eligible model so the single bounded retry can proceed.
                    def _pool_has_weekly_headroom(pool_id: str) -> bool:
                        pc = cfg.pools.get(pool_id)
                        if pc is not None and pc.max_slots <= 0:
                            return False
                        q = quotas.get(pool_id) if quotas else None
                        if q is None:
                            return True
                        if q.cancelling and q.exhausted:
                            return False
                        floor = 0.0 if q.cancelling else max(0.0, q.reserve_pct)
                        weekly = q.weekly_remaining_pct if q.weekly_remaining_pct is not None else 100.0
                        return weekly > floor

                    if inc.failed_route and not any(_pool_has_weekly_headroom(a.pool) for a in alt_arms):
                        sel = select_steward_arm(
                            cfg,
                            router=router,
                            quotas=quotas,
                            round_number=inc.severity_round,
                            exclude_pools=wedged_pool,
                            tried=set(),
                            now=now,
                        )
                        if sel is not None:
                            tried = set()
                if sel is None:
                    continue
                s_dir = cfg.effective_runs_dir / (inc.run_id or f"steward-{row.item}-{int(t0)}")
                s_dir.mkdir(parents=True, exist_ok=True)
                p_path = s_dir / "steward_prompt.md"
                p_path.write_text(prompt, encoding="utf-8")
                git_common = str(cfg.repo_root / ".git")
                if (wt_path / ".git").exists():
                    gc = subprocess.run(
                        ["git", "-C", str(wt_path), "rev-parse", "--path-format=absolute", "--git-common-dir"],
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    if gc.returncode == 0 and gc.stdout.strip():
                        git_common = gc.stdout.strip()
                exec_cwd = wt_path if wt_path.is_dir() else cfg.repo_root
                codex_log: list[str] = []
                s_pool, s_model, s_eff, raw_out = _invoke_one_cli_reviewer(
                    review_stage="diagnosis", steward=True, avoid_pools=(wedged_pool or set(),),
                    selected=sel,
                    run_dir=s_dir,
                    prompt_path=p_path,
                    worktree_path=exec_cwd,
                    git_common=git_common,
                    run_id=inc.run_id or f"steward-{row.item}",
                    item_id=row.item,
                    suffix="_steward_retry" if inc.failed_route else "_steward",
                    config=cfg,
                    store=store,
                    router=router,
                    quotas=quotas,
                    now=now,
                    codex_log=codex_log,
                    _tried=tried,
                    track_attempt=track_attempt,
                    deadline=(time.monotonic() + PAUSED_DIAGNOSIS_TIMEOUT_SECONDS
                              if inc.kind == "paused_diagnosis" else None),
                )
                unwrapped, usage = unwrap_cli_output_and_usage(
                    raw_out,
                    log_text="".join(codex_log),
                    pool=s_pool,
                    model=s_model,
                    cards=cfg.model_cards,
                    codex_session_dir=codex_sdir,
                    started_at=t0,
                )
                decision = parse_steward_json(
                    unwrapped,
                    incident=inc,
                    steward_pool=s_pool,
                    steward_model=s_model,
                    steward_effort=s_eff,
                )
        except (subprocess.TimeoutExpired, RuntimeError, ValueError, OSError) as exc:
            if inc.kind == "paused_diagnosis" and isinstance(exc, NoPoolSlot):
                continue  # The slot was claimed between selection and launch.
            dur_err = max(0.01, time.time() - t0)
            if sel is not None:
                store.record_role_arm_outcome(
                    run_id=inc.run_id or f"steward-{row.item}",
                    item=row.item,
                    melody_class="diagnosis",
                    pool=sel[0],
                    model=sel[1],
                    effort=sel[3],
                    succeeded=False,
                    duration_sec=dur_err,
                    detail=f"steward_error:{type(exc).__name__}",
                    now=now,
                )
            pool, model, effort = (sel[0], sel[1], sel[3]) if sel else ("steward", "steward", "medium")
            _record_steward_failure(store, row, inc,
                f"Steward failed on {pool}:{model} ({type(exc).__name__}). {exc}",
                pool=pool, model=model, effort=effort, duration_sec=dur_err, now=now)
            continue

        finally:
            if store.get_flag("steward_activity") == activity:
                store.set_flag("steward_activity", "")

        # Coupling cannot act on a Duty pause, changed candidate, or superseded run.
        fresh = store.get_item(row.item) if not is_fleet_incident else None
        if inc.kind == "coupled_gate_failure" and (
            fresh is None or fresh != row or _current_gate_failure_run(store, fresh) != inc.run_id
        ):
            continue
        dur = max(0.01, time.time() - t0)
        note_str = f"[Steward] {decision.diagnosis}" + (f" | fix: {decision.fix_scope}" if decision.fix_scope else "")

        # Guard against clobbering concurrent `approve-diagnosis` or state transitions during Steward LLM execution
        if not is_fleet_incident and inc.kind == "paused_diagnosis":
            fresh_row = store.get_item(row.item)
            if fresh_row != row or fresh_row.status != "paused_diagnosis":
                continue

        # A stop recorded while Steward deliberated binds the whole decision. Only reporting a Factory bug and
        # stopping a wedged worker leave the stopped approach unrenewed.
        if (not is_fleet_incident and inc.kind != "score_gap" and decision.action != "flag_factory_bug"
                and not (inc.kind == "runaway_lane" and decision.action == "stop_and_requeue")
                and store.recovery_stop(row.item) is not None):
            continue

        checkpoint = (inc.kind == "paused_diagnosis" and not row.on_milestone
                      and row.round_count >= row.max_rounds)
        if checkpoint and decision.action not in {"rerun", "park", "flag_factory_bug"}:
            decision = replace(decision, action="park", park_reason=(
                decision.question_for_doug or
                f"No bounded recovery authorized: {decision.action}. {decision.diagnosis}"))
        if checkpoint and decision.action == "rerun":
            if decision.evidence.strip() and decision.fix_scope.strip():
                try:
                    store.continue_after_checkpoint(row, evidence=decision.evidence,
                                                    fix_scope=decision.fix_scope, now=now)
                except ValueError:
                    continue
                store.record_steward_action(item=row.item, run_id=inc.run_id,
                    incident_kind=inc.kind, steward_pool=decision.steward_pool,
                    steward_model=decision.steward_model, steward_effort=decision.steward_effort,
                    action="rerun", diagnosis=decision.evidence, fix_scope=decision.fix_scope,
                    duration_sec=dur, input_tokens=usage.uncached_input_tokens,
                    cached_tokens=usage.cached_tokens, output_tokens=usage.output_tokens,
                    est_cost_usd=usage.est_cost_usd, cost_reliable=usage.cost_reliable, now=now)
                applied.append({"item": row.item, "run_id": inc.run_id, "incident": inc.kind,
                                "action": "rerun", "diagnosis": decision.evidence})
                continue
            # No evidence is not permission to spend another attempt.
            store.update_item_state(row.item, status="parked",
                park_reason=f"reached {row.max_rounds}-round cap (no evidenced recovery plan)",
                diagnosis_note=note_str, now=now)
            continue

        # Apply validated typed action
        if is_fleet_incident:
            store.add_inbox_event(
                category="factory_plumbing",
                item="_fleet",
                summary=f"Fleet health ({inc.kind}): {decision.diagnosis}",
                detail=f"Fix scope: {decision.fix_scope}",
                push_notify=False,
                now=now,
            )
        elif inc.kind == "score_gap":
            from .score_gaps import resolve_gap
            if gap_snapshot is None:
                continue
            try:
                resolve_gap(store, row.item, gap_id=gap_snapshot["id"],
                    spec_sha256=row.spec_sha256,
                    kind={"wait_for_prerequisites": "wait", "reject_gap": "false_gap",
                          "request_gap_spec": "needs_spec"}[decision.action],
                    dependencies=decision.depends_on, expected_context=context_snapshot,
                    expected_prerequisites=prerequisite_snapshot,
                    evidence=note_str + " | Evidence: " + decision.evidence, now=now)
            except ValueError as error:
                store.add_inbox_event(category="factory_plumbing", item=row.item,
                    summary="Rejected unsafe or stale gap resolution", detail=str(error), now=now)
                continue
        elif decision.action == "stop_and_requeue" and inc.run_id:
            stopped_run = store.get_run(inc.run_id)
            dispatcher.stop_run_by_session_id(inc.run_id, now=now)
            if stopped_run and stopped_run.get("arm_key"):
                arm_k = str(stopped_run["arm_key"])
                try:
                    post = router.record_outcome(
                        arm_k,
                        learning_eligible=store.run_in_active_learning_period(inc.run_id),
                        clean_land=False,
                        zero_penalty=False,
                        quota_delta_pct=max(1.0, float(stopped_run.get("quota_delta_pct") or 2.0)),
                        wall_minutes=max(1.0, float(inc.elapsed_min or 40.0)),
                    )
                    store.save_bandit_posterior(post, now=now)
                except KeyError:
                    pass
            if not store.update_item_state(
                row.item,
                status="queued",
                consecutive_failures=0,
                diagnosis_note=note_str,
                now=now,
            ):
                continue
        elif decision.action == "rerun":
            if not store.update_item_state(
                row.item,
                status="queued",
                consecutive_failures=0,
                diagnosis_note=note_str,
                now=now,
            ):
                continue
        elif decision.action == "promote_to_build":
            code_langs = set(row.allowed_languages) - {"docs"}
            doc_chunks: list[str] = []
            if (wt_path / "docs" / "designs").is_dir():
                for dp in sorted((wt_path / "docs" / "designs").glob(f"*{slug}*.md")):
                    try:
                        doc_chunks.append(dp.read_text(encoding="utf-8", errors="replace").strip())
                    except OSError:
                        pass
            combined_doc = "\n\n---\n\n".join(c for c in doc_chunks if c) or (row.design_text or "").strip()
            if row.pipeline_stage == "design" and code_langs and combined_doc:
                store.attach_design(
                    row.item,
                    combined_doc,
                    approved_by="steward:promote_to_build",
                    reset_for_build=True,
                    now=now,
                )
                if not store.update_item_state(
                    row.item,
                    status="queued",
                    consecutive_failures=0,
                    park_reason=None,
                    diagnosis_note=f"[Steward -> Build Test Requirements] {decision.diagnosis} | Mandatory tests: {decision.fix_scope}",
                    now=now,
                ):
                    continue
            elif not store.update_item_state(
                row.item,
                status="queued",
                consecutive_failures=0,
                diagnosis_note=note_str,
                now=now,
            ):
                continue
        elif decision.action == "group_coupled_items":
            grp = decision.atomic_group or f"batch-{row.group_id or row.item}"
            targets = decision.coupled_items or inc.sibling_items or (row.item,)
            # One write transaction: no member is grouped or requeued unless none of them is stopped.
            with store.review_application():
                stopped = any(store.recovery_stop(name) is not None for name in dict.fromkeys((row.item, *targets)))
                if not stopped:
                    for t_item in targets:
                        if store.get_item(t_item) is not None:
                            store.set_item_edges(t_item, atomic_group=grp, now=now)
                    store.update_item_state(
                        row.item,
                        status="queued",
                        consecutive_failures=0,
                        diagnosis_note=note_str,
                        now=now,
                    )
            if stopped:
                continue
        elif decision.action == "park" and not checkpoint:
            # `park` means a suspected compiler prerequisite, not a product decision.
            # Reuse verified gap recovery: no implementation or scope is authorized here.
            try:
                store.park_steward_gap(row, construct=decision.park_reason,
                    evidence=decision.evidence or "Steward hypothesis; reproduce against the sealed acceptance before accepting this gap.",
                    diagnosis=note_str, now=now)
            except ValueError:
                continue
        elif decision.action == "park":
            if decision.queue_compiler_item:
                store.enqueue_compiler_item_if_absent(
                    decision.queue_compiler_item,
                    f"Compiler prerequisite for {row.item}: {decision.park_reason}",
                    now=now,
                )
            store.update_item_state(
                row.item,
                status="parked",
                park_reason=(f"reached {row.max_rounds}-round cap ({decision.park_reason})"
                             if checkpoint else decision.park_reason),
                diagnosis_note=note_str,
                now=now,
            )
            blocked_downstream = [
                it.item
                for it in store.list_items()
                if it.status in {"queued", "running", "reviewing", "ready_to_land"}
                and row.item in it.depends_on
            ]
            if row.on_milestone or blocked_downstream:
                dep_note = f" (blocking downstream: {', '.join(blocked_downstream[:5])})" if blocked_downstream else ""
                store.add_inbox_event(
                    category="needs_you",
                    item=row.item,
                    summary=f"Milestone/blocker item parked: {row.item}{dep_note}",
                    detail=f"Reason: {decision.park_reason}\n{note_str}",
                    push_notify=True,
                    now=now,
                )
        elif decision.action == "flag_factory_bug":
            store.update_item_state(
                row.item,
                status="paused_diagnosis",
                park_reason=f"[Factory Plumbing] {decision.diagnosis}",
                diagnosis_note=note_str,
                now=now,
            )
            store.add_inbox_event(
                category="factory_plumbing",
                item=row.item,
                summary=f"Factory plumbing issue: {decision.diagnosis}",
                detail=f"Fix scope: {decision.fix_scope}",
                push_notify=False,
                now=now,
            )
        elif decision.action == "escalate":
            from .proxy import adjudicate_escalation_via_proxy

            p_dec = adjudicate_escalation_via_proxy(
                config=cfg,
                store=store,
                router=router,
                quotas=quotas,
                item=row,
                run_id=inc.run_id,
                source_role="factory_steward",
                question=decision.question_for_doug,
                recommendation=decision.recommendation,
                now=now,
            )
            if p_dec.action == "decide_and_continue":
                if not store.update_item_state(
                    row.item,
                    status="queued",
                    consecutive_failures=0,
                    park_reason=None,
                    diagnosis_note=f"[Doug's Proxy — unreviewed guess]: {p_dec.decision_made} (Why: {p_dec.why})",
                    now=now,
                ):
                    continue
            else:
                store.update_item_state(
                    row.item,
                    status="parked_for_doug",
                    park_reason=p_dec.decision_made,
                    diagnosis_note=f"[Parked for Doug via agy ({p_dec.reserved_reason})]: {p_dec.decision_made}",
                    now=now,
                )

        store.record_steward_action(
            item=row.item,
            run_id=inc.run_id,
            incident_kind=inc.kind,
            steward_pool=decision.steward_pool,
            steward_model=decision.steward_model,
            steward_effort=decision.steward_effort,
            action=decision.action,
            diagnosis=decision.diagnosis,
            fix_scope=decision.fix_scope,
            duration_sec=dur,
            input_tokens=usage.uncached_input_tokens,
            cached_tokens=usage.cached_tokens,
            output_tokens=usage.output_tokens,
            est_cost_usd=usage.est_cost_usd,
            cost_reliable=usage.cost_reliable,
            now=now,
        )
        # Reward is derived from the next run, not from returning an action.

        applied.append(
            {
                "item": row.item,
                "run_id": inc.run_id,
                "incident": inc.kind,
                "action": decision.action,
                "diagnosis": decision.diagnosis,
            }
        )

    return applied
