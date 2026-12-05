This is the software factory that I'm using to build https://runmelody.dev 

# Melody Software Factory

A deterministic, SQLite-backed autonomous software factory that turns short, human-approved **Acceptance Specs** into verified commits on `master` — combining isolated git worktrees, cross-vendor adversarial review, a scope-enforcing Review Chair, closed-loop Thompson-sampling model routing, autonomous failure diagnosis, and a strictly read-only Tailscale observability UI.

---

## What It Does

Most multi-agent setups put an LLM "coordinator" in a chat loop paraphrasing instructions, polling workers, and merging branches by hand. Over long runs, that pattern suffers from paraphrase drift, reviewer ping-pong, orphan processes, and constant human interruptions.

**Melody Software Factory** replaces the LLM coordinator with a deterministic Python + SQLite state machine (`factory/dispatcher.py`) and invokes specialized models **only** at bounded, auditable decision points:

```mermaid
flowchart LR
    Spec["Sealed Acceptance Spec<br/>(SHA-256 in SQLite)"] --> Disp["Deterministic Dispatcher<br/>& Bandit Router"]
    Disp --> Worker["Isolated Git Worktree<br/>(setsid Session)"]
    Worker --> PyGates["<0.1s Python Gates<br/>(Languages, Stubs, Links)"]
    PyGates --> ColdRev["Cross-Vendor Cold Review<br/>(Different Model Pool)"]
    ColdRev -->|Clean Pass| Land["Async Batch Land<br/>& Push-Gate"]
    ColdRev -->|Flagged| Chair["Review Chair<br/>(Scope & Altitude Arbiter)"]
    Chair -->|All Out-of-Bounds| Land
    Chair -->|In-Scope Defect| Worker
    Chair -->|Product Fork| Proxy["Product Proxy<br/>(Decide-by-Default)"]
    Proxy -->|Reversible| Worker
    Proxy -->|Red-Line| Human["Milestone Review"]
```

1. **Sealed Acceptance Specs (`factory/spec.py`):** Every item starts from a concise spec (`Outcome`, `Non-goals`, concrete code/CLI `Sketch`, and `allowed_languages`), sealed by `SHA-256` in SQLite and passed **verbatim** to the implementor, cold reviewer, and Review Chair.
2. **Deterministic Slot, DAG & Session Lifecycle (`factory/dispatcher.py`, `factory/worker.py`, `factory/runner_shim.py`):**
   - Launches each worker in its own `setsid` process group with `/proc` starttime-verified SQLite worktree locks (stopping runs strictly by session PGID, never `pkill`/`pgrep`).
   - Automatically backs off concurrency (`12 -> 8 -> 6`) on host RAM/disk/load pressure or error-budget dips, while enforcing per-pool `max_slots` and 1% quota reserves.
   - Pipelines `depends_on` successors immediately onto `ready_to_land` predecessor commits (extracting exact per-item commit deltas at squash time) and runs `push-gate` asynchronously in a detached `land-batch` session so gate runs never block dispatch or reviews.
3. **Mechanical Gates + Cross-Vendor Adversarial Review (`factory/reviewer.py`):**
   - Fast (`<0.1s`) Python checks enforce clean worktrees, sealed `allowed_languages`, zero production stubs (`todo!()`, `unimplemented!()`, `/bin/true`), design conciseness ceilings, and valid Markdown links/line-anchors/cited repo paths before spending reviewer tokens.
   - Cold diff/design review is routed to a **different model vendor** than the author (`codex` vs `claude` vs `agy`) using four first-principles checks: *Multiply by N & RTT*, *Interleave 2 Callers + 1 Crash*, *Collapse Duplicate Representations*, and *Spec/Thesis Invariants*.
4. **Review Chair (`factory/chair.py`):**
   - Zero cost on clean passes; invoked only when a cold reviewer rejects.
   - Classifies every finding into `upheld` (real in-scope correctness/architecture defect, rewritten as a concise subtractive directive), `out_of_bounds` (wrong stage altitude, scope creep, or Spec Non-goal conflict), or `escalate`.
   - Persists `out_of_bounds` rulings in SQLite so neither workers nor subsequent reviewers re-litigate settled topics, and flips weed-only rejections directly to `approve`.
5. **Closed-Loop Multi-Role Bandit (`factory/bandit.py`, `factory/usage.py`):**
   - Thompson-sampling router across model pools, model tiers, and effort levels for **every** role (`architectural_design`, `compiler_k3_core`, `cross_crate_plumbing`, `single_module_rust`, `score_workflow`, `score_ui`, `diff_review`, `design_review`, `review_chair`, `diagnosis`, `product_proxy`).
   - Normalizes cost in API-equivalent USD (`Passes / $1`) alongside wall-clock minutes, explores models with the least distinct-item coverage on every round, keeps all eligible models available for retries, credits diagnosis only from the first subsequent run after a rerun recommendation, and closes the feedback loop on reviewers (penalizing reviewers overruled by the Chair or approvals that later fail `push-gate`).
6. **Autonomous Steward & Product Proxy (`factory/steward.py`, `factory/proxy.py`):**
   - **Steward** (`0` tokens when healthy) wakes only on repeated failures, stalled heartbeats, or CLI plumbing errors to diagnose root causes and re-queue or park cleanly.
   - **Product Proxy** resolves reversible technical/UX forks immediately (logged transparently as `"Proxy guess · unreviewed"`, with rationale and how to undo at milestone review), parking for human input **only** on 5 hard red-lines (product scope changes, loosening gates/security, raising test timeouts, spending money, or irreversible external actions).
7. **SQLite Release Plan, Debt Register & Cloudflare R2 Backups (`factory/plan_registry.py`, `factory/backup.py`):**
   - Stores roadmap releases, batches, items, `APD-*` debt records, capability obligations, and review history directly in SQLite instead of multi-thousand-line git Markdown tables.
   - Creates online WAL-safe snapshots via `sqlite3.Connection.backup()`, verifies `PRAGMA integrity_check`, deduplicates by `SHA-256`, and uploads/verifies compressed snapshots on **Cloudflare R2** (via Cloudflare v4 Bearer API token or S3 SigV4, zero external CLI dependencies).
8. **Strictly Read-Only Tailscale Web UI (`factory/web.py`, `factory/web_detail.py`, `factory/web_builds.py`):**
   - Binds exclusively to loopback (`127.0.0.1`) or Tailscale CGNAT/ULA addresses (`100.64.0.0/10`) and rejects all `POST` requests (`405 Method Not Allowed`).
   - Surfaces live Moving lanes, GFM-rendered Sealed Specs, Release Plan (`/plan`), Debt Register (`/debt`), Proxy Decisions (`/decisions`), Build Host CPU/RAM/Disk timelines (`/builds`), Model learning (`/telemetry`: evidence-based findings, comparison gaps, recent worker choices with recorded reasons, and expandable detailed results), and per-item **first-pass vs. failure/gate-scaled clock-hour estimates**.

---

## Key Benefits

- **Zero Intent Drift:** The exact human-approved spec (`spec_sha256`) reaches the worker, adversarial reviewer, and Chair without multi-hop summarization.
- **High Bar Without Reviewer Ping-Pong:** Cross-vendor red-teaming catches subtle concurrency, crash-recovery, and `O(N)` latency bugs, while the Review Chair prevents nitpicks and scope creep from burning retry rounds.
- **Empirical Cost & Speed Optimization:** Instead of hardcoding favorite models, the bandit continuously measures actual first-pass yield per dollar (`Passes / $1`) and wall-clock minutes per task class.
- **Review at Milestones, Not Every Hour:** Reversible design/spelling forks are decided, logged, and reversible at milestone checkpoints; humans are interrupted only on true scope/security/spend red-lines.
- **Clean Git History & Crash-Safe Durability:** No sprint-table merge conflicts or AI review clutter in the target repository, no orphan background build processes, and verified point-in-time SQLite backups on Cloudflare R2.

---

## Learning periods

Model routing and the Models page use only the active learning period, including
success, cost, speed, and exploration coverage. Start a named period when worker
prompts, review methodology, or other working conditions change materially:

~~~bash
python3 -B -m factory.cli --config /path/to/factory.toml start-learning-period \
  --name "Revised review methodology" --reason "Describe the material change"
python3 -B -m factory.cli --config /path/to/factory.toml learning-periods
~~~

Starting a period waits for the dispatcher tick lock. It does not delete records,
stop workers, reset work-item rounds, or relax gates. Attempts and linked reviews,
Chair decisions, and diagnoses belong to the period where the worker attempt
started, including late completions. Roles without a worker run use their own
recorded decision timestamp. New periods start with model priors, not old cached
scores. Scoring-only corrections recalculate the existing period without a reset.

Use the period selector on /telemetry (or /api/status?period=<id>) to compare
earlier periods. Viewing history never changes active routing. Factory health,
release estimates, and error-budget gates continue to use their existing evidence
windows; they are not reset along with model learning.

## Score gap recovery

A SCORE_GAP receipt triggers independent Steward diagnosis: disprove it with a
passing check, wait for an approved prerequisite, or request a repair spec.
The last option now advances through a durable draft → Product Proxy → independent
cross-vendor spec review → repair worker → normal review and landing workflow.
Proxy must cite an exact clause in existing approved scope; dependency reachability
alone grants no authority. Reserved product decisions still go to Doug.

Each repair has a distinct identity and exact spec/authority hashes. Materialization
atomically records both approvals, creates runnable work, and makes the parent wait.
Changed authority, cancellation, newer diagnoses and process restarts cannot reuse
stale approval. Model failures retry with backoff without erasing diagnostic evidence.
Repeated spec rejection pauses after the configured off-milestone round limit.
After a new diagnosis, use `retry-gap-recovery --gap-id N --note "..."` to redraft;
this command grants no approval and never revives a cancelled repair.

The parent and its downstream contract consumers require landed dependencies.
A disk-capacity-only landing refusal retains the reviewed candidate for a later
gate attempt. Existing admission, quota, code review and landing gates still apply.
Item details show the recovery stage and latest execution error.

## Agent Prompts (`prompts/`)

Every prompt used by the Factory lives as a standalone Markdown template in [`prompts/`](prompts/README.md) (rendered fail-closed via `factory/prompts.py`):
- [`prompts/worker_design.md`](prompts/worker_design.md) & [`prompts/worker_build.md`](prompts/worker_build.md) — Worker execution & physics contracts
- [`prompts/worker_prior_rejection.md`](prompts/worker_prior_rejection.md) — Sanity-filtered subtractive repair preamble
- [`prompts/reviewer_design.md`](prompts/reviewer_design.md) & [`prompts/reviewer_diff.md`](prompts/reviewer_diff.md) — Cold cross-vendor red-teamers
- [`prompts/review_chair_design.md`](prompts/review_chair_design.md) & [`prompts/review_chair_diff.md`](prompts/review_chair_diff.md) — Scope & altitude arbiters
- [`prompts/steward.md`](prompts/steward.md) — Exception-only Duty Officer
- [`prompts/product_proxy.md`](prompts/product_proxy.md) — Decide-by-default Product Proxy

## Repository Layout

| Path | Responsibility |
| --- | --- |
| `factory/cli.py` | CLI entrypoint (`tick`, `land-batch`, `enqueue`, `attach-spec`, `import-plan`, `backup-state`, `serve-web`, `milestone-digest`, ...) |
| `factory/dispatcher.py` | Deterministic state machine, DAG pipelining, slot/pool admission, `setsid` launcher, and serial/isolated batch lander |
| `factory/worker.py` | Linked git worktree setup, worker brief generation, log/heartbeat reaper, parallel review runner, and `push-gate` integration |
| `factory/reviewer.py` | Mechanical diff/stub/citation/conciseness gates + cross-vendor adversarial cold review |
| `factory/chair.py` | Review Chair scope & altitude arbiter (`upheld` / `out_of_bounds` / `escalate`) |
| `factory/bandit.py` | Model cards, task-class routing, and Thompson-sampling posteriors across all roles |
| `factory/steward.py` | Incident-triggered failure diagnostician and runaway-session reaper |
| `factory/proxy.py` | Decide-by-default Product Proxy + 5-red-line guardrail + Milestone Review Digest |
| `factory/plan_registry.py` | Lossless release plan, batch, item, obligation, and `APD-*` debt SQLite registry & DAG validator |
| `factory/backup.py` | Online `sqlite3.Connection.backup()` snapshotter + Cloudflare R2 (v4 Bearer & S3 SigV4) uploader and restore verifier |
| `factory/web.py` | Read-only Tailscale/loopback web server (`Moving`, `Specs`, `Plan`, `Debt`, `Proxy`, `Builds`, `Telemetry`, `Milestone`) |
| `factory/state.py` | Transactional SQLite WAL store and failure-scaled clock-hour estimator |
| `factory/tests/` | Hermetic unit & integration test suite (`60+` tests, ~6s) |

---

## Quick Start

Zero private hostnames, IPs, tokens, or account paths are stored in-tree. Copy `config.example.toml` to an external config path (outside the repository) and point `MELODY_FACTORY_CONFIG` or `--config` to it:

```bash
# 1. Run the full hermetic test suite (~6s)
python3 -B test.py

# 2. Check live factory status & quantified telemetry
python3 -B -m factory.cli --config /path/to/factory.toml status
python3 -B -m factory.cli --config /path/to/factory.toml telemetry

# 3. Import release plan & debt register into SQLite and validate the DAG
python3 -B -m factory.cli --config /path/to/factory.toml import-plan
python3 -B -m factory.cli --config /path/to/factory.toml verify-plan

# 4. Run one non-blocking deterministic dispatcher tick (or continuous daemon)
python3 -B -m factory.cli --config /path/to/factory.toml tick

# 5. Create a WAL-safe SQLite snapshot and verify round-trip restore on Cloudflare R2
python3 -B -m factory.cli --config /path/to/factory.toml backup-state --require-r2 --verify-r2

# 6. Serve the read-only observability UI (loopback or Tailscale IP only)
python3 -B -m factory.cli --config /path/to/factory.toml serve-web
```

## License

Apache-2.0.

### Progress across learning periods

The Models page answers “Are we improving?” in plain language. Until comparable
completed work exists, it says it is too early to tell. Supporting evidence is
collapsed by default and shows completed and unfinished task counts, completion
time, recorded worker cost and retries by task type. Completion percentages are
not presented as performance comparisons.

Early descriptive comparisons require five completions of the same task type in
each of the latest two periods; this display threshold is not statistical proof.
Tasks belong to their first recorded build period and task class. Tasks spanning
periods are excluded. Missing costs and landing timestamps remain unavailable.
Worker costs include retries and unsuccessful tasks but exclude other roles and
infrastructure. Unfinished work and task difficulty can explain differences.
This view never changes model routing.

### Proposed strategy experiments

[Versioned factory strategy experiments](docs/strategy-experiments.md) describes
reviewed workflow variants, stable defaults, bounded experimental allocation,
independent evaluation and promotion. It is a design proposal, not active policy.
