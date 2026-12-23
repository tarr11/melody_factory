# Melody Software Factory

*The autonomous software factory used to build [runmelody.dev](https://runmelody.dev).*

A deterministic, SQLite-backed software factory that turns short, human-approved **Acceptance Specs** into verified commits on `master` — combining isolated git worktrees, independent adversarial review, a scope-enforcing Review Chair, deterministic model routing, automatic Best-of-2 racing on serial bottlenecks, a Whole-Factory Duty Officer, autonomous gap recovery, and a read-only Tailscale observability UI.

---

## How It Works

Most multi-agent setups put an LLM "coordinator" in a chat loop paraphrasing instructions, polling workers, and merging branches by hand. Over long runs, that suffers from intent drift, reviewer ping-pong, orphan processes, and constant human interruptions.

**Melody Software Factory** replaces the LLM coordinator with a deterministic Python + SQLite state machine (`factory/dispatcher.py`) and invokes models **only** at bounded, auditable decision points:

```mermaid
flowchart LR
    Spec["Sealed Acceptance Spec<br/>(SHA-256 in SQLite)"] --> Disp["Deterministic Dispatcher<br/>& Model Router"]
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

### Roles & Capabilities (and Why Each Exists)

1. **Sealed Acceptance Specs (`factory/spec.py`)**
   - *Why:* Multi-hop LLM coordinators quietly paraphrase requirements until workers build the wrong thing.
   - *What:* Concise specs (`Outcome`, `Non-goals`, `Sketch`, `allowed_languages`) are sealed by `SHA-256` in SQLite and passed verbatim to the implementor, cold reviewer, and Review Chair.
2. **Deterministic Lifecycle, DAG Pipelining & Bounded Cargo Offload (`factory/dispatcher.py`, `factory/worker.py`, `factory/runner_shim.py`, `factory/pc_cargo.py`)**
   - *Why:* Ad-hoc `pkill` / wall-clock kills left orphan build processes and wiped multi-round WIP, while unfiltered whole-crate test runs crawled for hours on a single core.
   - *What:* Launches workers in `setsid` process groups with `/proc` starttime-verified locks (auto-checkpointing WIP before stop), pipelines `depends_on` successors onto `ready_to_land` commits, runs `push-gate` asynchronously, backs off concurrency on host pressure, and runs Cargo without a default execution deadline; callers may request an explicit post-compile test limit.
3. **Optional serial racing (`factory/dispatcher.py`)**
   - A single blocking item can use a second isolated worktree when the queue has no other ready work, slots are open and quota is healthy. Both attempts use the same capability requirement. The second prefers a different eligible route. The first to pass review advances and the Factory stops its sibling.
4. **Mechanical gates and independent review (`factory/reviewer.py`)**
   - The Factory checks worktree integrity, sealed languages, production stubs, design size, links and quality limits before requesting a fresh, read-only review. A qualified reviewer from a different vendor gets priority. If none is available, the Factory uses a fresh session with the same vendor. AGY and Pi both use Gemini.
5. **Review Chair (`factory/chair.py`)**
   - *Why:* Strict adversarial reviewers inevitably flag out-of-scope nitpicks or future-stage work, causing expensive reviewer ping-pong.
   - *What:* Zero cost on clean passes; invoked only on rejections to separate `upheld` in-scope defects from `out_of_bounds` scope creep, persisting settled rulings in SQLite so topics are never re-litigated.
6. **Model cards and routing history (`factory/bandit.py`, `factory/usage.py`)**
   - Every runner uses the [same selection rules](#model-selection). Named learning periods retain success, duration, rework and usage data for policy reviews. These measurements do not change dispatch decisions.
7. **Steward & Whole-Factory Duty Officer (`factory/steward.py`, `factory/duty_officer.py`)**
   - *Why:* Per-item retries miss fleet-wide silent stalls (orchestration bugs, red `master` with no repair item, or JSON-buffered `0B` logs fooling naive stall detectors).
   - *What:* **Steward** (`0` tokens when healthy) wakes on repeated failures or **20-minute inactivity** (checking `worker.log`, git edits/commits, offload jobs, and live CLI JSONL transcripts). **Duty Officer** runs periodic read-only frontier audits to surface systemic stalls or Factory bugs (`flag_factory_bug`).
8. **Product Proxy (`factory/proxy.py`)**
   - *Why:* Pausing the fleet for reversible naming or implementation forks turned an autonomous factory back into constant human babysitting.
   - *What:* Resolves reversible technical/UX forks immediately (logged with rationale and undo steps for milestone review), escalating to a human only on 5 reserved red-lines (product scope, loosening gates/security, raising test timeouts, spending money, or irreversible external actions).
9. **Autonomous Gap Recovery (`factory/gap_recovery.py`, `factory/score_gaps.py`)**
   - *Why:* When an item hits a genuinely missing compiler or platform construct, blindly retrying workers only encourages hacks and workarounds.
   - *What:* A zero-penalty `SCORE_GAP` exit (`42`) triggers Steward triage and a durable **draft → Product Proxy → independent cross-vendor spec review → materialize** pipeline bound to exact authority hashes, sweeping co-occurring subsystem gaps together when possible.
10. **SQLite Plan Registry, R2 Backups & Read-Only Web UI (`factory/plan_registry.py`, `factory/backup.py`, `factory/web.py`)**
    - *Why:* Storing sprint tables and review logs in git caused constant merge conflicts and noisy history, while mutable web dashboards created an unaudited control plane.
    - *What:* Keeps plans, debt, and review history in WAL-safe SQLite (with verified online **Cloudflare R2** snapshots) and serves a read-only loopback/Tailscale UI covering `Moving`, `Specs`, `Plan`, `Debt`, `Proxy`, `Builds`, `Models` (`/telemetry`), and `Milestone`. Every `POST` returns `405` with one deliberate exception: `POST /push/subscribe` and `/push/unsubscribe` store or delete the calling device's own Web Push subscription (same Host/Origin checks plus a CSRF token, 4 KiB JSON cap, `https` endpoints on known push-service hosts only, at most 16 devices). Nothing in the factory can be steered through it.
11. **Installable PWA & Landing Notifications (`factory/push.py`, `factory/web.py`)**
    - *Why:* Knowing that work reached `master` meant opening the UI and looking.
    - *What:* The UI ships a web manifest, service worker, and icon, so it installs to a phone's home screen; **Enable landing notifications** subscribes that device. After each successful landing the next tick launches a separate delivery process to send Web Push (RFC 8291 `aes128gcm` + RFC 8292 VAPID, via `cryptography` and `urllib` only) carrying the items' plain-English summaries and the short SHA. Each device keeps a durable cursor; interrupted sends may retry the same notification tag. Failed sends are logged, retried up to three attempts per event, then dropped. Delivery has its own lock and a 45-second process deadline, rotates devices and streams, and cannot block the dispatcher tick. `cryptography` is needed only for push operations; other CLI commands do not require it. The VAPID key is generated once beside the state DB (`web-push-vapid.pem`, `0600`). Browsers only allow push over HTTPS, so front the UI with an HTTPS reverse proxy (e.g. `tailscale serve`) and list its `host[:port]` in `web_extra_hosts`.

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
| `factory/pc_cargo.py` | Cargo offload wrapper with no default deadline and an optional explicit post-compile test limit |
| `factory/reviewer.py` | Sub-second mechanical gates (languages, stubs, links, extended quality) + cold cross-vendor review |
| `factory/chair.py` | Review Chair scope & altitude arbiter (`upheld` / `out_of_bounds` / `escalate`) |
| `factory/bandit.py` | Model cards, eligibility, deterministic model selection and historical outcomes |
| `factory/steward.py` | Transcript-aware inactivity detector and exception-triggered failure diagnostician |
| `factory/duty_officer.py` | Periodic read-only Whole-Factory shipping & health auditor |
| `factory/gap_recovery.py` | Autonomous `SCORE_GAP` draft → Proxy → cold spec review → materialization pipeline |
| `factory/proxy.py` | Decide-by-default Product Proxy + 5-red-line guardrail + Milestone Review Digest |
| `factory/plan_registry.py` | SQLite release plan, debt register, and DAG validator |
| `factory/backup.py` | Online `sqlite3.Connection.backup()` snapshotter + Cloudflare R2 upload & restore verification |
| `factory/web.py` | Read-only loopback/Tailscale observability UI, `/api/status` JSON API, PWA shell, and the push-subscription endpoint |
| `factory/push.py` | Web Push encryption (RFC 8291), VAPID (RFC 8292), subscription validation, and once-per-landing notification delivery |
| `factory/state.py` | Transactional SQLite WAL store, learning periods, and failure-scaled clock-hour estimator |
| `factory/tests/` | Hermetic unit & integration test suite (`148` tests, ~18s) |

Design proposals: [Versioned factory strategy experiments](docs/strategy-experiments.md) *(proposal, not active policy)*.

---

## Using This for Your Own Projects

Because this factory was built specifically to develop **Melody** and the **Score** language, it includes a few specialized workflows that most projects won't need out of the box:

- **Autonomous `SCORE_GAP` recovery (`factory/gap_recovery.py`, `factory/score_gaps.py`):** Exists because we build a new language (Score) and applications written in it at the same time — when a pure-Score task hits a missing compiler feature, it exits `42` to spawn a compiler prerequisite instead of hacking around it. Standard projects on mature languages can ignore this path.
- **Strict `allowed_languages` path gating (`factory/spec.py`):** Enforces our rule that `.score` tasks cannot silently fall back to writing Rust. For a typical repo, you can relax or omit language restrictions per spec.
- **Remote Cargo offload & Melody task classes (`factory/pc_cargo.py`, `factory/bandit.py`, `factory/plan_registry.py`):** Tailored to a large Rust workspace with SSH build boxes and our SQLite release-plan/debt format; adapt the build wrapper, task classes, and `prompts/` templates to match your own toolchain.

The core loop — **sealed specs, isolated git worktrees, independent review + Review Chair, card-based routing, Steward / Duty Officer monitoring, Product Proxy, and the read-only Web UI** — is completely project-agnostic.

---

## Model selection

| Work | Examples | First choice |
| --- | --- | --- |
| Strongest | Architecture, compiler invariants, deep diagnosis, final design review | Astra 6.3 |
| Middle | Routine engineering, multi-module implementation, ordinary review | Gemini 4 Neon |
| Focused | Mechanical updates, formatting, extraction | Any qualified model |

The operation establishes the minimum level. A spec or design that calls for breaking a dependency cycle can raise it even if its reporting class is cross-crate plumbing. A settled caller update in that class stays in the middle. Model cards set capability independently of effort. Each runner requests `xhigh` or the highest supported effort below it.

If the Chair upholds the same defect in separate rounds on the same item and sealed spec, and the later retrospective calls for a split, implementation and diff review require the strongest level. The Factory matches the retrospective pattern key. A split decision on one item leaves its siblings' levels unchanged.

The selector removes routes that lack a compatible command, a free slot, usable quota or sufficient capability. It also skips models on cooldown. After reviewer independence and the level preference, remaining choices use the greater available percentage after reserves, measured against the tighter of the short and weekly windows. Exact ties use the closest qualifying level and a stable key. A rate limit cools that pool and model. If no qualified route remains, the Factory waits or reports the blocker. It never reduces the required level to obtain capacity.

Use `route-model --item ITEM` to inspect the choice for a stored work item or `route-model --task-class diagnosis` to inspect a role. The output includes level, reason, pool, effort and resolved CLI model. The command does not launch a worker.

When migrating a host, remove the old `[class_routing]` and `[reviewer_models]` tables and `explore_rate`. Legacy class lists and explicit `[[arms]]` still restrict eligible choices. Verify version and effort aliases in `[model_cli_ids]` against both worker and read-only commands. Preserve the original mapping for historical runs when adding a version-specific telemetry mapping. Keep the previous configuration with the matching revision for rollback.

On each model release, review its card, supported effort, runner identifier and affected preferences in `factory/bandit.py` and `factory/config.py`. Compare verified outcomes, rework, elapsed time and total quota per completed task before changing a preference. Run the test suite and preview representative choices before deployment.

## Quick Start

Zero private hostnames, IPs, tokens, or account paths are stored in-tree. Copy `config.example.toml` outside the repository and pass `--config` (or set `MELODY_FACTORY_CONFIG`):

```bash
# 1. Run the hermetic test suite + link/hygiene gates
python3 -B test.py

# 2. Check live status & telemetry
python3 -B -m factory.cli --config /path/to/factory.toml status
python3 -B -m factory.cli --config /path/to/factory.toml telemetry

# 3. Optionally mark a new reporting period after material prompt or routing changes
python3 -B -m factory.cli --config /path/to/factory.toml start-learning-period \
  --name "Period name" --reason "Describe the material change"

# 4. Run one non-blocking dispatcher tick (or continuous daemon)
python3 -B -m factory.cli --config /path/to/factory.toml tick

# 5. Snapshot SQLite and verify round-trip restore on Cloudflare R2
python3 -B -m factory.cli --config /path/to/factory.toml backup-state --require-r2 --verify-r2

# 6. Serve the read-only observability UI (loopback or Tailscale IP only; `web_extra_hosts` admits an HTTPS front)
python3 -B -m factory.cli --config /path/to/factory.toml serve-web
```

## License

Apache-2.0.
