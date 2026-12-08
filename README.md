# Melody Software Factory

*The autonomous software factory used to build [runmelody.dev](https://runmelody.dev).*

A deterministic, SQLite-backed software factory that turns short, human-approved **Acceptance Specs** into verified commits on `master` — combining isolated git worktrees, cross-vendor adversarial review, a scope-enforcing Review Chair, closed-loop Thompson-sampling model routing, automatic Best-of-2 racing on serial bottlenecks, a Whole-Factory Duty Officer, autonomous gap recovery, and a strictly read-only Tailscale observability UI.

---

## How It Works

Most multi-agent setups put an LLM "coordinator" in a chat loop paraphrasing instructions, polling workers, and merging branches by hand. Over long runs, that suffers from intent drift, reviewer ping-pong, orphan processes, and constant human interruptions.

**Melody Software Factory** replaces the LLM coordinator with a deterministic Python + SQLite state machine (`factory/dispatcher.py`) and invokes models **only** at bounded, auditable decision points:

```mermaid
flowchart LR
    Spec["Sealed Acceptance Spec<br/>(SHA-256 in SQLite)"] --> Disp["Deterministic Dispatcher<br/>& Bandit Router"]
    Disp --> Worker["Isolated Git Worktree<br/>(setsid Session)"]
    Worker --> PyGates["<1s Mechanical Gates<br/>(Languages, Stubs, Links, Quality)"]
    PyGates --> ColdRev["Cross-Vendor Cold Review<br/>(Different Model Pool)"]
    ColdRev -->|Clean Pass| Land["Async Batch Land<br/>& Push-Gate"]
    ColdRev -->|Flagged| Chair["Review Chair<br/>(Scope & Altitude Arbiter)"]
    Chair -->|All Out-of-Bounds| Land
    Chair -->|In-Scope Defect| Worker
    Chair -->|Product Fork| Proxy["Product Proxy<br/>(Decide-by-Default)"]
    Proxy -->|Reversible| Worker
    Proxy -->|Red-Line| Human["Human Review"]
```

### Core Capabilities

1. **Sealed Acceptance Specs (`factory/spec.py`):** Concise specs (`Outcome`, `Non-goals`, `Sketch`, `allowed_languages`) are sealed by `SHA-256` in SQLite and passed verbatim to the implementor, cold reviewer, and Review Chair.
2. **Deterministic Lifecycle, DAG Pipelining & Racing (`factory/dispatcher.py`, `factory/worker.py`, `factory/runner_shim.py`):**
   - Launches workers in `setsid` process groups with `/proc` starttime-verified SQLite locks (stops strictly by PGID, auto-checkpointing WIP commits before stop).
   - Pipelines `depends_on` successors onto `ready_to_land` commits, runs `push-gate` asynchronously in detached `land-batch` sessions, and backs off concurrency on host RAM/disk/load pressure or error-budget dips.
   - **Serial-bottleneck acceleration:** When a single blocking item holds up downstream work with idle slots and healthy quota (`>=20%` weekly), the Factory switches to **wall-time bandit mode** (trading token cost for first-pass speed) and automatically launches a **Best-of-2 parallel racer** in an isolated `<slug>-race2` worktree; the first to pass review lands and cleanly stops its sibling.
   - **Bounded Cargo offload (`factory/pc_cargo.py`):** Enforces a 15-minute post-compile test execution cap while leaving compilation uncapped.
3. **Mechanical Gates & Cross-Vendor Adversarial Review (`factory/reviewer.py`):**
   - Sub-second mechanical gates enforce clean worktrees, sealed `allowed_languages`, zero production stubs, design conciseness ceilings, valid Markdown links/anchors/paths, and extended quality ratchets before spending LLM review tokens.
   - Cold diff/design reviews run on a **different vendor pool** than the author, with transitive downstream DAG context injected so reviewers never demand work scoped to later slices.
4. **Review Chair (`factory/chair.py`):** Zero cost on clean passes; invoked only on rejections to separate `upheld` in-scope defects from `out_of_bounds` scope creep (persisted so settled topics are never re-litigated).
5. **Closed-Loop Multi-Role Bandit & Learning Periods (`factory/bandit.py`, `factory/usage.py`):**
   - Open-pool Thompson sampling across model pools, tiers, and effort levels for every role (`compiler_k3_core`, `score_workflow`, `diff_review`, `review_chair`, `diagnosis`, `product_proxy`, etc.), normalizing cost in API-equivalent USD (`Passes / $1`) alongside wall-clock minutes.
   - Discounts cross-arm relay wins (`0.5` credit), avoids immediate back-to-back retries on a just-failed arm, and auto-prunes stale multi-hour cooldowns when live quota refills.
   - **Learning periods:** Start a fresh named period (`start-learning-period`) whenever prompts or routing rules change materially so active routing uses only clean observations while `/telemetry` compares progress across periods.
6. **Steward, Whole-Factory Duty Officer & Product Proxy (`factory/steward.py`, `factory/duty_officer.py`, `factory/proxy.py`):**
   - **Steward** (`0` tokens when healthy) wakes on repeated failures or **20-minute inactivity** (checking `worker.log`, git edits/commits, Cargo offload jobs, and live CLI JSONL transcripts).
   - **Duty Officer** runs periodic read-only frontier audits to catch silent stalls, red `master` without a repair item, or orchestration bugs (`flag_factory_bug`).
   - **Product Proxy** resolves reversible technical/UX forks immediately (logged with rationale and undo instructions), escalating to a human only on 5 reserved red-lines (product scope, loosening gates/security, raising test timeouts, spending money, or irreversible external actions).
7. **Autonomous Gap Recovery (`factory/gap_recovery.py`, `factory/score_gaps.py`):**
   - Missing-construct exits (`SCORE_GAP`, exit `42`) trigger Steward triage and a durable **draft → Product Proxy → independent cross-vendor spec review → materialize** pipeline bound to exact authority hashes, sweeping co-occurring subsystem gaps together when possible.
8. **SQLite Plan Registry, R2 Backups & Read-Only Web UI (`factory/plan_registry.py`, `factory/backup.py`, `factory/web.py`):**
   - Stores roadmap plans, debt records, and review history in SQLite; creates online WAL-safe backups verified and uploaded to **Cloudflare R2**.
   - Serves a strictly read-only (`405` on all `POST`s) loopback/Tailscale UI covering `Moving`, `Specs`, `Plan`, `Debt`, `Proxy`, `Builds`, `Models` (`/telemetry`), and `Milestone`.

---

## Agent Prompts (`prompts/`)

Every agent prompt lives as a standalone Markdown template in [`prompts/`](prompts/README.md) (rendered fail-closed via `factory/prompts.py`):
- [`worker_design.md`](prompts/worker_design.md) & [`worker_build.md`](prompts/worker_build.md) — Worker execution & physics contracts
- [`worker_prior_rejection.md`](prompts/worker_prior_rejection.md) — Sanity-filtered repair preamble
- [`reviewer_design.md`](prompts/reviewer_design.md) & [`reviewer_diff.md`](prompts/reviewer_diff.md) — Cold cross-vendor red-teamers
- [`review_chair_design.md`](prompts/review_chair_design.md) & [`review_chair_diff.md`](prompts/review_chair_diff.md) — Scope & altitude arbiters
- [`steward.md`](prompts/steward.md) & [`duty_officer.md`](prompts/duty_officer.md) — Exception Steward & Whole-Factory Duty Officer
- [`product_proxy.md`](prompts/product_proxy.md) — Decide-by-default Product Proxy
- [`gap_repair_draft.md`](prompts/gap_repair_draft.md), [`gap_repair_proxy.md`](prompts/gap_repair_proxy.md), [`gap_repair_review.md`](prompts/gap_repair_review.md) — Autonomous gap-recovery pipeline

---

## Repository Layout

| Path | Responsibility |
| --- | --- |
| `factory/cli.py` | CLI entrypoint (`tick`, `land-batch`, `duty-audit`, `gap-recovery`, `start-learning-period`, `backup-state`, `serve-web`, ...) |
| `factory/dispatcher.py` | Deterministic state machine, DAG pipelining, Best-of-2 serial racing, `setsid` launcher, and async batch lander |
| `factory/worker.py` | Linked git worktree setup, disallowed-path pruning, brief generation, log reaper, parallel review runner, and `push-gate` |
| `factory/pc_cargo.py` | Bounded Cargo offload wrapper enforcing the 15-minute post-compile test execution cap |
| `factory/reviewer.py` | Sub-second mechanical gates (languages, stubs, links, extended quality) + cold cross-vendor review |
| `factory/chair.py` | Review Chair scope & altitude arbiter (`upheld` / `out_of_bounds` / `escalate`) |
| `factory/bandit.py` | Model cards, open-pool Thompson sampling, and serial-bottleneck wall-time routing |
| `factory/steward.py` | Transcript-aware inactivity detector and exception-triggered failure diagnostician |
| `factory/duty_officer.py` | Periodic read-only Whole-Factory shipping & health auditor |
| `factory/gap_recovery.py` | Autonomous `SCORE_GAP` draft → Proxy → cold spec review → materialization pipeline |
| `factory/proxy.py` | Decide-by-default Product Proxy + 5-red-line guardrail + Milestone Review Digest |
| `factory/plan_registry.py` | SQLite release plan, debt register, and DAG validator |
| `factory/backup.py` | Online `sqlite3.Connection.backup()` snapshotter + Cloudflare R2 upload & restore verification |
| `factory/web.py` | Read-only loopback/Tailscale observability UI and `/api/status` JSON API |
| `factory/state.py` | Transactional SQLite WAL store, learning periods, and failure-scaled clock-hour estimator |
| `factory/tests/` | Hermetic unit & integration test suite (`128` tests, ~14s) |

Design proposals: [Versioned factory strategy experiments](docs/strategy-experiments.md) *(proposal, not active policy)*.

---

## Quick Start

Zero private hostnames, IPs, tokens, or account paths are stored in-tree. Copy `config.example.toml` outside the repository and pass `--config` (or set `MELODY_FACTORY_CONFIG`):

```bash
# 1. Run the hermetic test suite + link/hygiene gates
python3 -B test.py

# 2. Check live status & telemetry
python3 -B -m factory.cli --config /path/to/factory.toml status
python3 -B -m factory.cli --config /path/to/factory.toml telemetry

# 3. Start a new bandit learning period after material prompt/routing changes
python3 -B -m factory.cli --config /path/to/factory.toml start-learning-period \
  --name "Period name" --reason "Describe the material change"

# 4. Run one non-blocking dispatcher tick (or continuous daemon)
python3 -B -m factory.cli --config /path/to/factory.toml tick

# 5. Snapshot SQLite and verify round-trip restore on Cloudflare R2
python3 -B -m factory.cli --config /path/to/factory.toml backup-state --require-r2 --verify-r2

# 6. Serve the read-only observability UI (loopback or Tailscale IP only)
python3 -B -m factory.cli --config /path/to/factory.toml serve-web
```

## License

Apache-2.0.
