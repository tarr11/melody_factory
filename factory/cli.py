"""Command-line entrypoint for the single-home Software Factory (#6, #8, #9, #11)."""

from __future__ import annotations

import argparse
from dataclasses import asdict, replace
import json
import os
from pathlib import Path
import subprocess
import sys
import time

from .bandit import MELODY_CLASS_STAGE, normalize_melody_class
from .config import load_config
from .dispatcher import Dispatcher, FactoryRepairPromoted, _default_is_pgid_alive
from .pool_slots import saturated_pools
from .quota import collect_live_quotas
from .spec import validate_acceptance_spec
from .state import FactoryStore, dispatch_lock, read_proc_start_ticks
from .web import build_status_payload, create_web_server


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Melody single-home Software Factory")
    parser.add_argument("--config", help="Path to external JSON/TOML factory config")
    parser.add_argument("--state-db", help="Override SQLite state DB path")
    sub = parser.add_subparsers(dest="command", required=True)

    handoff_p = sub.add_parser("register-handoff", help="Register an independently reviewed, immutable approval handoff")
    handoff_p.add_argument("--manifest", required=True)
    handoff_p.add_argument("--review", required=True)
    approve_handoff_p = sub.add_parser("decide-handoff", help="Record Doug's explicit decision on the exact reviewed handoff")
    approve_handoff_p.add_argument("--id", required=True)
    approve_handoff_p.add_argument("--sha256", required=True)
    approve_handoff_p.add_argument("--decision", choices=("approve", "reject"), required=True)
    approve_handoff_p.add_argument("--direction", required=True, help="Doug's actual direction, not a proxy inference")

    recovery_p = sub.add_parser("retry-gap-recovery", help="Resume diagnosed repair preparation with fresh approvals")
    recovery_p.add_argument("--gap-id", type=int, required=True)
    recovery_p.add_argument("--note", required=True)
    recovery_p.add_argument("--authority", help="Pin the repair's authority item (an approved related spec)")

    sub.add_parser("status", help="Print live factory status, telemetry, and mobile inbox JSON")
    sub.add_parser("telemetry", help="Print quantified ETA, rejection breakdown, phase %%, and ROI JSON")

    sub.add_parser("learning-periods", help="List learning periods without changing routing")
    period_p = sub.add_parser("start-learning-period", help="Start fresh model learning; preserve historical evidence")
    period_p.add_argument("--name", required=True)
    period_p.add_argument("--reason", required=True, help="Material methodology change, not a scoring correction")

    add_p = sub.add_parser("enqueue", help="Enqueue a work item")
    add_p.add_argument("--item", required=True)
    add_p.add_argument("--title", required=True)
    add_p.add_argument("--tier", type=int, default=2)
    add_p.add_argument("--task-class", default="standard")
    add_p.add_argument("--stage", default="build", choices=("design", "build"))
    add_p.add_argument("--estimated-hours", type=float, default=1.0)
    add_p.add_argument("--no-spec-required", action="store_true")
    add_p.add_argument("--on-milestone", action="store_true")
    add_p.add_argument("--hold-landing", action="store_true", help="Run worker + review in Factory but pause at ready_to_land")
    add_p.add_argument("--group", default=None, help="Parent epic/batch slug")
    add_p.add_argument("--group-title", default=None, help="Parent epic/batch human title")

    hold_p = sub.add_parser("hold-landing", help="Hold or release auto-push at ready_to_land without bypassing Factory")
    hold_p.add_argument("--item", required=True)
    hold_p.add_argument("--release", action="store_true", help="Clear hold_landing so next tick lands the item")

    cit_p = sub.add_parser("check-citations", help="Run 1-second deterministic markdown link/citation check on a worktree")
    cit_p.add_argument("--worktree", required=True)
    cit_p.add_argument("--base", default="origin/master")

    diag_p = sub.add_parser("approve-diagnosis", help="Record whole-path diagnosis and re-queue a paused_diagnosis item")
    diag_p.add_argument("--item", required=True)
    diag_p.add_argument("--note", required=True)

    split_p = sub.add_parser("complete-split", help="Close a split after independent verification of the full parent spec")
    split_p.add_argument("--item", required=True)
    split_p.add_argument(
        "--review", required=True,
        help="Independent parent review JSON with the sealed spec, gated base and head, combined diff hash, "
             "every patch-part receipt, and a bound full-spec approval",
    )
    flat_p = sub.add_parser("route-flat-replacement", help="Draft, review and queue a flat replacement for a paused slice")
    flat_p.add_argument("--item", required=True)
    flat_p.add_argument("--event-id", required=True, type=int)
    flat_p.add_argument("--review-id", required=True, type=int)
    flat_p.add_argument("--ruling-id", required=True, type=int)

    edge_p = sub.add_parser("set-edges", help="Set depends_on and/or atomic_group DAG edges on a work item")
    edge_p.add_argument("--item", required=True)
    edge_p.add_argument("--depends-on", default=None, help="Comma-separated prerequisite item IDs")
    edge_p.add_argument("--atomic-group", default=None, help="Group slug whose members must batch-land together")

    sub.add_parser("milestone-digest", help="Print plain-English Milestone Review List & Doug's Proxy guesses")

    ov_p = sub.add_parser("override-proxy", help="Override an unreviewed Doug's Proxy guess and re-queue the item")
    ov_p.add_argument("--id", type=int, required=True, help="proxy_decisions ID")
    ov_p.add_argument("--direction", required=True, help="Doug's correction in plain English")

    spec_p = sub.add_parser("attach-spec", help="Validate and attach a 15-25 line Acceptance Spec")
    spec_p.add_argument("--spec-file", required=True)
    spec_p.add_argument("--approved-by", default=None)

    des_p = sub.add_parser("attach-design", help="Attach an approved design/plan document to a work item")
    des_p.add_argument("--item", required=True)
    des_p.add_argument("--design-file", required=True)
    des_p.add_argument("--approved-by", default=None)

    sub.add_parser("reclassify", help="Re-label stored items using current Melody task classifier")

    app_p = sub.add_parser("approve-spec", help="Mark a draft Acceptance Spec approved")
    app_p.add_argument("--item", required=True)
    app_p.add_argument("--approved-by", required=True)

    route_p = sub.add_parser("route-model", help="Explain the model choice for an item or task class")
    route_target = route_p.add_mutually_exclusive_group()
    route_target.add_argument("--item")
    route_target.add_argument("--task-class", default="standard")

    stop_p = sub.add_parser("stop-run", help="Stop a running lane strictly by recorded session run_id")
    stop_p.add_argument("--run-id", required=True)

    def_p = sub.add_parser("record-deferred-result", help="Record post-landing deferred suite pass/fail on master")
    def_p.add_argument("--exit-code", type=int, required=True)

    tick_p = sub.add_parser("tick", help="Run one deterministic reap/review + batch-land + dispatch cycle")
    tick_p.add_argument("--base-sha", default=None)
    tick_p.add_argument("--host-overloaded", action=argparse.BooleanOptionalAction, default=None)
    tick_p.add_argument("--sync-land", action="store_true", help="Run batch landing inline instead of backgrounding")

    review_p = sub.add_parser("review-run")
    review_p.add_argument("--claim-fd", type=int, required=True)
    review_p.add_argument("--claim", required=True)

    split_review_p = sub.add_parser("review-split")
    split_review_p.add_argument("--parent", required=True)
    split_review_p.add_argument("--landed-sha", required=True)
    split_review_p.add_argument("--factory-revision")
    split_review_p.add_argument("--spec-sha")
    split_review_p.add_argument("--claim-fd", type=int, required=True)

    replay_split_p = sub.add_parser("replay-split-rejection", help="Record a saved independent split-review rejection")
    replay_split_p.add_argument("--parent", required=True)
    replay_split_p.add_argument("--landed-sha", required=True)
    replay_split_p.add_argument(
        "--responses", required=True,
        help="JSON file with 'parts' (ordered list) and 'full_spec'. Each reply has "
             "'reviewer' (pool:model:effort) and 'raw' (saved reviewer output).",
    )

    land_p = sub.add_parser("land-batch", help="Run serial batch merge + push-gate under SQLite _batch_land lock")
    land_p.add_argument("--lock-run-id", default=None)

    imp_p = sub.add_parser("import-plan", help="Losslessly import delivery plan, debt register, obligations, and plan reviews into SQLite")
    imp_p.add_argument("--repo-root", default=None, help="Path to Melody repo root (defaults to config.repo_root)")

    sub.add_parser("verify-plan", help="Validate SQLite release plan DAG, release ranks, and debt owners")

    bkp_p = sub.add_parser("backup-state", help="Create WAL-safe SQLite snapshot and upload to Cloudflare R2 if configured")
    bkp_p.add_argument("--env-file", default=None, help="Path to R2 env file (defaults to ~/.config/melodydb/cloudflare-r2.env)")
    bkp_p.add_argument("--require-r2", action="store_true", help="Fail if R2 credentials are not configured")
    bkp_p.add_argument("--verify-r2", action="store_true", help="Download latest.sqlite3.gz back from R2 and verify PRAGMA integrity_check")

    vbkp_p = sub.add_parser("verify-backup", help="Decompress and integrity-verify a .sqlite3.gz backup file")
    vbkp_p.add_argument("--snapshot-file", default=None, help="Path to .sqlite3.gz (defaults to <backup_dir>/latest.sqlite3.gz)")

    loop_p = sub.add_parser("daemon", help="Run continuous deterministic tick loop")
    loop_p.add_argument("--interval-sec", type=float, default=15.0)
    loop_p.add_argument("--max-ticks", type=int, default=0, help="0 = run indefinitely")

    web_p = sub.add_parser("serve-web", help="Serve mobile-first Tailscale Factory Web UI over SQLite")
    web_p.add_argument("--host", default=None, help="Bind address (127.0.0.1 or Tailscale IPv4)")
    web_p.add_argument("--port", type=int, default=None, help="TCP port (default from config: 8780)")

    duty_p = sub.add_parser("duty-audit", help="Run Whole-Factory Duty Officer shipping & health audit")
    duty_p.add_argument("--force", action="store_true", help="Run immediately regardless of periodic interval")
    duty_p.add_argument("--trigger-reason", default=None, help="Preserve the trigger reason when spawned by tick()")

    sub.add_parser("gap-recovery", help="Advance one pending Score gap recovery stage (draft/proxy/review)")

    piql_p = sub.add_parser("share-piql", help="Share pending terminal runs to configured Piql MCP endpoint")
    piql_p.add_argument("--limit", type=int, default=5, help="Maximum unshared runs to post")

    sleep_p = sub.add_parser("sleep", help="Enter Sleep / Consolidation Mode (drain active runs, pause features)")
    sleep_p.add_argument("--reason", default="manual:going_to_bed", help="Reason for entering Sleep Mode")
    sleep_p.add_argument("--run-now", action="store_true", help="Run the sleep consolidation cycle immediately if idle")

    wake_p = sub.add_parser("wake", help="Wake the Factory from Sleep Mode and resume feature work")
    wake_p.add_argument("--reason", default="manual:morning", help="Reason for waking")

    sub.add_parser("sleep-status", help="Print Sleep Mode state and latest Morning Briefing JSON")

    rc_p = sub.add_parser("run-sleep-cycle", help="Execute a bounded 5-phase Sleep / Consolidation cycle")
    rc_p.add_argument("--cycle-id", default=None, help="Existing sleep cycle ID to execute")

    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    cfg = load_config(args.config)
    if args.state_db:
        cfg = replace(cfg, state_db_path=Path(args.state_db).resolve())

    if args.command == "check-citations":
        from .reviewer import verify_changed_markdown_citations

        wt = Path(args.worktree).resolve()
        diff_p = subprocess.run(
            ["git", "-C", str(wt), "diff", "--name-only", "--no-renames", args.base, "HEAD"],
            capture_output=True,
            text=True,
            check=True,
        )
        changed = tuple(ln.strip() for ln in diff_p.stdout.splitlines() if ln.strip())
        errs = verify_changed_markdown_citations(
            worktree_path=wt,
            changed_paths=changed,
        )
        if errs:
            for e in errs:
                print(f"FAIL: {e}", file=sys.stderr)
            return 1
        print(f"OK: {len(changed)} changed file(s) passed citation & link gate")
        return 0

    if args.command == "serve-web":
        server = create_web_server(cfg, host=args.host, port=args.port)
        addr = server.server_address
        print(f"serving factory web UI on http://{addr[0]}:{addr[1]}/", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            server.server_close()
        return 0

    resolved_cfg_path = Path(args.config).resolve() if args.config else cfg._source_path
    if args.command == "daemon":
        from .split_review import _factory_revision

        try:
            loaded_revision = _factory_revision()
        except (OSError, subprocess.SubprocessError):
            loaded_revision = None
        ticks = 0
        while args.max_ticks <= 0 or ticks < args.max_ticks:
            if ticks:
                cfg = load_config(args.config)
                if args.state_db:
                    cfg = replace(cfg, state_db_path=Path(args.state_db).resolve())
            restart = False
            store = FactoryStore(cfg.state_db_path)
            try:
                disp = Dispatcher(cfg, store)
                with dispatch_lock(cfg.state_db_path):
                    summary = disp.tick(async_land=True, background_reviews=True, config_path=resolved_cfg_path)
                print(json.dumps(asdict(summary), sort_keys=True), flush=True)
            except FactoryRepairPromoted:
                restart = True
            finally:
                store.close()
            ticks += 1
            if args.max_ticks > 0 and ticks >= args.max_ticks:
                break
            time.sleep(max(1.0, args.interval_sec))
            if not restart and loaded_revision is not None:
                try:
                    restart = _factory_revision() != loaded_revision
                except (OSError, subprocess.SubprocessError):
                    pass
            if restart:
                command = [sys.executable, "-m", "factory.cli", *(sys.argv[1:] if argv is None else argv)]
                if args.max_ticks > 0:
                    command.extend(["--max-ticks", str(args.max_ticks - ticks)])
                os.execv(sys.executable, command)
        return 0

    store = FactoryStore(cfg.state_db_path)
    try:
        if args.command == "learning-periods":
            print(json.dumps(store.list_learning_periods(), indent=2))
            return 0
        if args.command == "start-learning-period":
            # Serialize the boundary with the deployed dispatcher tick.
            with dispatch_lock(cfg.state_db_path, legacy_tick=True):
                period = store.start_learning_period(args.name, args.reason)
            print(json.dumps(period, indent=2))
            return 0
        dispatcher = Dispatcher(cfg, store)
        if args.command == "status":
            payload = build_status_payload(cfg, store)
            print(json.dumps(payload, indent=2, sort_keys=True))
            return 0

        if args.command in {"register-handoff", "decide-handoff"}:
            from .reviewed_handoffs import register, decide
            with dispatch_lock(cfg.state_db_path, legacy_tick=True):
                if args.command == "register-handoff":
                    result = register(store, json.loads(Path(args.manifest).read_text()),
                                      json.loads(Path(args.review).read_text()))
                else:
                    result = decide(store, args.id, args.sha256, args.decision, args.direction)
            print(json.dumps(result, indent=2))
            return 0

        if args.command == "retry-gap-recovery":
            from .gap_recovery_state import restart
            with dispatch_lock(cfg.state_db_path, legacy_tick=True):
                restart(store, args.gap_id, args.note, authority_item=args.authority)
            print(f"recovery {args.gap_id} returned to drafting; fresh approvals required")
            return 0

        if args.command == "telemetry":
            print(json.dumps(asdict(dispatcher.telemetry_report()), indent=2, sort_keys=True))
            return 0

        if args.command == "enqueue":
            store.upsert_item(
                args.item,
                args.title,
                tier=args.tier,
                task_class=args.task_class,
                pipeline_stage=args.stage,
                estimated_hours=args.estimated_hours,
                requires_spec=not args.no_spec_required,
                on_milestone=args.on_milestone,
                max_rounds=cfg.max_rounds_off_milestone,
                group_id=args.group,
                group_title=args.group_title,
                hold_landing=args.hold_landing,
            )
            print(f"enqueued: {args.item}")
            return 0

        if args.command == "hold-landing":
            store.set_item_hold_landing(args.item, not args.release)
            print(f"hold_landing={not args.release} for {args.item}")
            return 0

        if args.command == "complete-split":
            from .retrospective_split import complete_split
            with dispatch_lock(cfg.state_db_path, legacy_tick=True):
                result = complete_split(store, cfg, args.item, json.loads(Path(args.review).read_text()))
            print(json.dumps(result))
            return 0

        if args.command == "route-flat-replacement":
            from .flat_split import route
            patches = route(dispatcher, args.item, args.event_id, args.review_id, args.ruling_id,
                            quotas=collect_live_quotas(cfg))
            print(json.dumps(patches))
            return 0

        if args.command == "approve-diagnosis":
            from .retrospective_split import get_split
            with dispatch_lock(cfg.state_db_path, legacy_tick=True):
                if get_split(store, args.item):
                    raise ValueError("A split parent requires reviewed completion")
                store.update_item_state(
                    args.item,
                    status="queued",
                    consecutive_failures=0,
                    diagnosis_note=args.note,
                )
            print(f"re-queued {args.item} with diagnosis_note")
            return 0

        if args.command == "milestone-digest":
            from .proxy import build_milestone_review_digest

            print(json.dumps(build_milestone_review_digest(store), indent=2, sort_keys=True))
            return 0

        if args.command == "override-proxy":
            rec = store.override_proxy_decision(args.id, args.direction)
            print(f"overrode proxy decision #{args.id} on {rec['item']} and re-queued")
            return 0

        if args.command == "set-edges":
            deps = [x.strip() for x in args.depends_on.split(",") if x.strip()] if args.depends_on is not None else None
            grp_kwargs = {"atomic_group": (args.atomic_group or None)} if args.atomic_group is not None else {}
            store.set_item_edges(args.item, depends_on=deps, **grp_kwargs)
            print(f"updated edges for {args.item}: depends_on={deps} {grp_kwargs}")
            return 0

        if args.command == "attach-spec":
            raw = Path(args.spec_file).read_text(encoding="utf-8")
            spec = validate_acceptance_spec(raw, approved_by=args.approved_by)
            with dispatch_lock(cfg.state_db_path):
                store.attach_spec(spec)
            row = store.get_item(spec.item)
            print(
                f"attached spec: item={spec.item} class={row.task_class if row else spec.melody_class} "
                f"sha256={spec.spec_sha256} approved={spec.is_approved}"
            )
            return 0

        if args.command == "attach-design":
            raw_design = Path(args.design_file).read_text(encoding="utf-8")
            with dispatch_lock(cfg.state_db_path):
                d_sha = store.attach_design(args.item, raw_design, approved_by=args.approved_by)
            row = store.get_item(args.item)
            print(
                f"attached design: item={args.item} class={row.task_class if row else ''} "
                f"stage={row.pipeline_stage if row else ''} sha256={d_sha}"
            )
            return 0

        if args.command == "reclassify":
            changes = store.reclassify_items()
            print(json.dumps({"changed_count": len(changes), "changes": changes}, indent=2, sort_keys=True))
            return 0

        if args.command == "approve-spec":
            with dispatch_lock(cfg.state_db_path):
                spec = store.approve_spec(args.item, args.approved_by)
            print(f"approved spec: item={spec.item} by={spec.approved_by} sha256={spec.spec_sha256}")
            return 0

        if args.command == "route-model":
            quotas = collect_live_quotas(cfg)
            blockers: set[str] = set()
            if args.item:
                row = store.get_item(args.item)
                if row is None:
                    raise ValueError(f"unknown item {args.item!r}")
                if not cfg.worker_commands:
                    raise ValueError("No worker commands configured")
                choice = dispatcher.worker_choice(row, quotas, blockers=blockers)
            else:
                stage = MELODY_CLASS_STAGE.get(normalize_melody_class(args.task_class))
                allowed = cfg.runner_pools(review=stage not in {"design", "build"})
                if args.task_class == "factory_repair":
                    from .self_repair import REPAIR_WORKER_POOLS
                    allowed = set(REPAIR_WORKER_POOLS)
                choice = dispatcher.router.choose(
                    args.task_class, quotas, allowed_pools=allowed,
                    saturated_pools=saturated_pools(cfg), blockers=blockers,
                )
            if choice is None:
                raise ValueError("No eligible model — " + ", ".join(sorted(blockers)))
            arm = choice.arm
            cli_model = cfg.resolve_cli_model(arm.model, arm.effort, pool=arm.pool)
            print(json.dumps({**asdict(choice), "cli_model": cli_model}, indent=2, sort_keys=True))
            return 0

        if args.command == "stop-run":
            stopped = dispatcher.stop_run_by_session_id(args.run_id)
            print(f"stopped={stopped} run_id={args.run_id}")
            return 0 if stopped else 1

        if args.command == "record-deferred-result":
            failed = int(args.exit_code) != 0
            dispatcher.set_master_deferred_failed(failed)
            print(f"master_green={not failed} exit_code={args.exit_code}")
            return 0

        if args.command == "land-batch":
            from .worker import build_real_merge_and_gate_fn

            lock_id = args.lock_run_id
            acquired_here = False
            if not lock_id:
                lock_id = f"land-batch-cli-{os.getpid()}"
                if not store.acquire_worktree_lock(
                    "_batch_land",
                    item="_batch_land",
                    run_id=lock_id,
                    pid=os.getpid(),
                    pgid=os.getpgrp(),
                    proc_start_ticks=read_proc_start_ticks(os.getpid()),
                    is_pgid_alive=_default_is_pgid_alive,
                    read_proc_ticks=read_proc_start_ticks,
                ):
                    print(json.dumps({"landed": False, "reason": "async_land_already_running"}))
                    return 0
                acquired_here = True
            try:
                outcome = dispatcher.land_ready_batch(
                    merge_and_gate_fn=build_real_merge_and_gate_fn(cfg, store)
                )
                if outcome.landed:
                    from .split_review import schedule_split_review

                    schedule_split_review(dispatcher, config_path=resolved_cfg_path)
                    try:
                        from .backup import run_backup_cycle

                        run_backup_cycle(
                            state_db_path=cfg.state_db_path,
                            backup_dir=cfg.effective_backup_dir,
                            env_file=cfg.effective_backup_env_file,
                            require_r2=False,
                        )
                    except Exception as b_exc:
                        print(f"warning: post-land backup failed: {b_exc}", file=sys.stderr)
                print(json.dumps(asdict(outcome), indent=2, sort_keys=True))
                return 0
            finally:
                if lock_id and (acquired_here or args.lock_run_id):
                    store.release_worktree_lock("_batch_land", run_id=lock_id)

        if args.command == "import-plan":
            from .plan_registry import import_repo_plan_and_debt, validate_plan_registry

            target_repo = Path(args.repo_root).resolve() if args.repo_root else cfg.repo_root
            summary = import_repo_plan_and_debt(store, target_repo)
            check = validate_plan_registry(store)
            print(json.dumps({"import": summary, "validation": check}, indent=2, sort_keys=True))
            return 0 if check["ok"] else 1

        if args.command == "verify-plan":
            from .plan_registry import validate_plan_registry

            check = validate_plan_registry(store)
            print(json.dumps(check, indent=2, sort_keys=True))
            return 0 if check["ok"] else 1

        if args.command == "backup-state":
            from .backup import run_backup_cycle

            env_p = Path(args.env_file).expanduser().resolve() if args.env_file else cfg.effective_backup_env_file
            res = run_backup_cycle(
                state_db_path=cfg.state_db_path,
                backup_dir=cfg.effective_backup_dir,
                env_file=env_p,
                require_r2=bool(args.require_r2),
                verify_r2=bool(args.verify_r2),
            )
            print(json.dumps(res, indent=2, sort_keys=True))
            return 0

        if args.command == "verify-backup":
            from .backup import verify_snapshot_gzip

            snap_p = Path(args.snapshot_file).expanduser().resolve() if args.snapshot_file else (cfg.effective_backup_dir / "latest.sqlite3.gz")
            res = verify_snapshot_gzip(snap_p)
            print(json.dumps(res, indent=2, sort_keys=True))
            return 0

        if args.command == "tick":
            with dispatch_lock(cfg.state_db_path):
                summary = dispatcher.tick(
                    base_sha=args.base_sha,
                    host_overloaded=args.host_overloaded,
                    async_land=not args.sync_land,
                    background_reviews=True,
                    config_path=resolved_cfg_path,
                )
            if cfg.piql is not None and cfg.piql.enabled:
                try:
                    from .piql_share import share_pending_runs_to_piql

                    share_pending_runs_to_piql(
                        cfg,
                        store,
                        max_per_tick=3,
                        min_ended_at=cfg.piql.min_ended_at,
                    )
                except Exception as p_exc:
                    print(f"warning: piql share failed: {p_exc}", file=sys.stderr)
            print(json.dumps(asdict(summary), indent=2, sort_keys=True))
            return 0

        if args.command == "review-run":
            from .worker import ReviewClaim, run_claimed_review

            run_claimed_review(dispatcher, ReviewClaim(**json.loads(args.claim)), args.claim_fd)
            return 0

        if args.command == "review-split":
            from .split_review import run_claimed_split_review

            run_claimed_split_review(dispatcher, args.parent, args.landed_sha, args.claim_fd,
                                     factory_revision=args.factory_revision, spec_sha=args.spec_sha)
            return 0

        if args.command == "replay-split-rejection":
            from .split_review import replay_split_rejection

            replay_split_rejection(dispatcher, args.parent, args.landed_sha,
                                   json.loads(Path(args.responses).read_text(encoding="utf-8")))
            return 0

        if args.command == "share-piql":
            from .piql_share import share_pending_runs_to_piql

            min_end = cfg.piql.min_ended_at if cfg.piql is not None else None
            res = share_pending_runs_to_piql(
                cfg,
                store,
                max_per_tick=max(1, int(args.limit)),
                min_ended_at=min_end,
            )
            print(json.dumps([asdict(r) for r in res], indent=2, sort_keys=True))
            return 0

        if args.command == "duty-audit":
            from .duty_officer import run_duty_audit

            quotas = collect_live_quotas(cfg, store)
            res = run_duty_audit(
                dispatcher,
                force=bool(args.force),
                trigger_reason_override=args.trigger_reason,
                quotas=quotas,
            )
            print(json.dumps(res or {"skipped": True}, indent=2, sort_keys=True))
            return 0

        if args.command == "gap-recovery":
            from .gap_recovery import advance_gap_recovery

            quotas = collect_live_quotas(cfg, store)
            res = advance_gap_recovery(dispatcher, quotas=quotas)
            store.set_flag("last_gap_recovery_started_at", "0")
            print(json.dumps({"stage_result": res}, indent=2, sort_keys=True))
            return 0

        if args.command == "sleep":
            from .sleep_mode import request_sleep, run_sleep_cycle

            res = request_sleep(store, reason=args.reason)
            if args.run_now and res.get("sleep_mode") == "sleeping" and not res.get("already_sleeping"):
                res["cycle_result"] = run_sleep_cycle(cfg, store, cycle_id=res.get("cycle_id"))
            print(json.dumps(res, indent=2, sort_keys=True))
            return 0

        if args.command == "wake":
            from .sleep_mode import wake_factory

            res = wake_factory(store, reason=args.reason)
            print(json.dumps(res, indent=2, sort_keys=True))
            return 0

        if args.command == "sleep-status":
            from .sleep_mode import build_sleep_status_payload

            print(json.dumps(build_sleep_status_payload(cfg, store), indent=2, sort_keys=True))
            return 0

        if args.command == "run-sleep-cycle":
            from .sleep_mode import run_sleep_cycle

            res = run_sleep_cycle(cfg, store, cycle_id=args.cycle_id)
            print(json.dumps(res, indent=2, sort_keys=True))
            return 0

        return 2
    finally:
        store.close()


if __name__ == "__main__":
    sys.exit(main())
