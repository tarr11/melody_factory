# Versioned factory strategy experiments

Status: proposed design; no runtime policy changes are authorized by this document.
Owner: factory repository. Baseline inspected: c58fe2f.
Purpose: improve end-to-end delivery while keeping most work on a stable, reviewed default.

## Product contract

The factory should answer: “Does this way of doing the work produce acceptable
results at lower total cost or in less time?” It must not mistake more attempts,
more subtasks, weaker checks, or unfinished work for improvement.

A strategy is an immutable version of how the factory does work. An experiment
compares one candidate strategy with a pinned default on eligible original tasks.
The bandit allocates a bounded experimental share among reviewed candidates.
It cannot edit or promote a strategy, change the evaluator, or increase its budget.

Initial proposed allocation: at least 90% of new original-task assignments use
the default; at most 10% use experimental strategies, with separate absolute
spend and concurrency caps. Review the concrete caps before activation.
Existing production work is not automatically reassigned.

## Current code and the gap

- factory/bandit.py: ArmSpec describes task class, model, effort and pool.
  select_arm explores under-sampled models, but its normal path also randomizes
  choices through Thompson sampling. Reducing explore_rate does not create a
  stable production default.
- factory/dispatcher.py: dispatch_one selects a model and launches an attempt.
  The same owner manages eligibility, retries, worktrees and serial landing.
- factory/reviewer.py, factory/proxy.py and factory/steward.py also select models.
  Changing the implementer alone would leave other role policies mutable.
- factory/state.py holds tasks, attempts, reviews, outcomes and learning periods.
  Attempts are not independent original-task outcomes.
- factory/web_progress.py derives descriptive cohorts from first build attempts.
  That is insufficient for experiments that change specification or planning
  before the first build, and role-level costs do not yet form a complete ledger.

Retain the existing execution and state owners. Extract strategy decisions from
them incrementally. Do not run two full dispatchers against the production DB.

## Boundary: strategy versus infrastructure

| A strategy may propose | Infrastructure remains authoritative |
| --- | --- |
| Prompts, model/effort mappings and ordered fallbacks | Credential access, provider calls and quota admission |
| Planning, decomposition and prototype steps | Original task identity and approved acceptance contract |
| Internal reviewers, chairs, ordering and retries | Independent final acceptance and required safety gates |
| Workflow decisions and integration plans | Durable state transitions, locks, leases and recovery |
| Strategy implementation code | Accounting, assignment, limits, scheduling and landing |
| Stop or request recovery | Audit records, experiment lifecycle and default activation |

Internal review is part of the treatment; independent evaluation is not.
An experiment can remove a redundant internal review only if all mandatory
acceptance checks and authority boundaries still hold. It cannot declare its
own artifact accepted or land code directly.

“Whole repository experimentation” means strategy code can evolve broadly.
Changes to the host, evaluator or accounting are separate infrastructure changes,
reviewed and deployed independently. A candidate that needs a new host capability
waits for that capability; it cannot patch the host as part of its treatment.

## Immutable strategy package

A strategy package identifies:

- Strategy ID and version; exact source commit and packaged content digest.
- Protocol version, entrypoint, dependency lock and runtime image digest.
- Prompt assets, model/effort assignments, ordered fallbacks and retry rules.
- Allowed workflow operations and permissions.
- Rationale, known limitations and required host capabilities.

The host loads only the packaged strategy surface, not arbitrary factory modules
from the candidate checkout. A fix to an active strategy creates a new version.
Provider aliases are recorded together with resolved model identifiers when
available; a digest cannot freeze an external provider’s behavior.

The default pins models and efforts for each role. Fallbacks are explicit and
reviewed: a quota shortage uses the next allowed fallback or waits. It does not
silently restore unrestricted model search. Fallback use is recorded.

For the first release, a strategy has no nested adaptive model bandit.
A cheaper implementer, lower effort, prototype-first flow or decomposition is an
explicit candidate. Later, an adaptive subpolicy can itself be versioned as the
treatment, with its algorithm, initial state and decision history recorded.
Its work still consumes the same experimental budget; no second 10% allowance.

## Execution protocol and isolation

The host gives a strategy a read-only snapshot of its assigned task and prior
events. It receives one proposed next action, not direct database mutations.

Proposed actions: request a worker step; create bounded child work; request an
internal review; integrate artifacts; submit an artifact for final acceptance;
wait; or abandon with a reason. Each action includes an idempotency key, inputs,
artifact references, dependencies and maximum resource reservation.

The host validates the action against the approved package, task contract,
resource envelope and graph limits, durably accepts it, then executes it through
existing worker/reviewer paths. A strategy crash is not authority to mark success.
Malformed or over-budget actions are rejected and recorded.

Strategy processes have no production DB, host credentials, Docker socket,
approval store, or writable evaluator mount. Provider and worker access occurs
through scoped host requests. Ordinary git worktrees are reproducibility aids,
not a security boundary. Code-bearing candidates require an actual restricted
process/container identity and filesystem/network capabilities before activation.
Workers must inherit those restrictions; a prompt instruction is insufficient.

Host command IDs and leases make retries idempotent: persist intent and reservation
before spawning, record session identity, then reconcile surviving sessions after
restart. External calls without idempotency cannot be promised exactly-once;
record uncertain calls, retain reservations and reconcile rather than blindly
launching a duplicate. Host kills use verified session identities.

## Unit of assignment: the original outcome

Create a durable root assignment before any strategy-controlled planning.
It pins the original acceptance contract, product scope, baseline code, task
stratum, strategy digest, default digest, evaluator version and experiment policy.
Strategies may refine instructions, but cannot rewrite that acceptance contract.

Every child, prototype, implementation, review, integration and recovery step
inherits the assignment ID. Children use existing work-item dependencies plus a
root link; they cannot become independent experimental successes or assignments.
The host bounds child count, depth, concurrent steps and total resource use.

Assignment persists through retries, restarts and learning-period changes.
Splitting one requested outcome into five pieces still yields one outcome.
Dependent work with substantial interference is assigned as one group, or excluded
from the first experiments. Cross-arm batch landing is disabled initially; later
shared gate costs require a predetermined allocation rule.

If a candidate fails and the default rescues the task, record a recovery segment
under the original assignment. Report candidate completion before rescue and
eventual completion separately; charge all rescue work to the original treatment.
Do not turn rescue into a fresh default success or erase the candidate failure.

## Admission and allocation

Before assignment the host records eligibility and stratum using stable metadata:
task type, coarse size/risk, repository and required capabilities. Candidates do
not classify their own tasks. Compare only control tasks that met the same
candidate eligibility rules.

The host transaction first applies the global hold, capacity/quota checks and
experiment lifecycle. It then reserves assignment and budget atomically:

1. Consider a candidate only if a reviewed experiment is active and eligible.
2. Experimental assignment probability is no greater than 0.10.
3. Also require E + 1 <= floor((N + 1) / 10), where N and E are durable admitted
   original tasks and experimental tasks since activation. Thus the first nine
   assignments are defaults and the cumulative share never exceeds 10%.
4. Apply the same cap per configured task stratum, plus active experimental root
   and worker slot caps. A candidate cannot monopolize a small task category.
5. Reserve a reviewed per-root maximum spend against a fixed-window experiment
   budget. Include provider/API-equivalent estimates and separate compute limits.
   Missing metering makes experimental admission unavailable.
6. Within the allowed experimental share, choose among eligible approved arms.
   Initially run one challenger with randomized admission. Enable adaptive
   candidate allocation only when more than one approved candidate has evidence.
7. Persist eligible alternatives, actual conditional assignment probability,
   algorithm/version, random draw, cap decisions and pre-assignment features.

Caps apply to admitted root assignments, not attempts. Unused exploration slots
need not be filled and never increase future sampling probability to catch up.
Random draws can still cluster; concurrency and spend caps bound their impact.
This is not a guarantee of 90/10 in every short window. Counter rollover must not
create new capacity; policy changes preserve ledger history.

Per-step reservations come from the root budget. Cap provider output and worker
runtime before launching; settle actual usage and release unused reservations.
Reserve for recovery separately but charge it to the experiment’s total economics.
If execution cannot be reliably bounded, use a reserved worst-case allowance or
do not admit that experimental step. Conservative reserves can underutilize quota.

Candidate timeouts stop new steps and trigger host-controlled recovery.
Exhausting the experimental budget routes future eligible roots to the default.
Stopping experiments must never hold ordinary default work unnecessarily.

## Measurement and evidence

The host emits append-only usage and outcome events, uniquely keyed to avoid
counting the same provider call in both a review record and role outcome.
Use provider receipts where available; reconcile estimates without deleting raw
observations. Record missing data explicitly, never as zero.

For each assigned original outcome report:

- Acceptance before rescue, acceptance after rescue, and acceptance by a fixed
  experiment observation deadline; ongoing tasks remain pending until that deadline.
- Total API-equivalent cost, worker/compute consumption, wall-clock elapsed time
  and human intervention, including failed work and recovery.
- Acceptance defects, post-landing regressions and reopenings over a declared
  follow-up window. Absence of a reported defect is not proof of correctness.

Evaluation runs on the original contract with an independently versioned harness.
Strategy-created tests can supplement it but cannot replace it. Required semantic
or human judgment uses independent, preferably blinded review with a fixed rubric.

A root contributes one end-to-end observation. Role outcomes remain diagnostic
information, not causal proof that a particular role’s model caused the result.

Each experiment preregisters its target population, primary objective, maximum
quality loss allowed, observation/follow-up windows, minimum meaningful benefit,
budget, minimum sample, maximum duration and stopping rules. These fields must
have concrete reviewed values before activation; this design does not invent a
universal safe quality threshold.

Compare within strata using contemporaneous, gate-open randomized assignments:
the host must establish that either candidate or default could actually run before
drawing the assignment. Controls admitted when caps, budget, quota or compatibility
made the candidate impossible have zero candidate probability and are excluded from
that candidate's comparison population. They remain in operational totals.
Persist this gate-open analysis population for each candidate, including controls.

Use the same observation duration from assignment for each root, and the same
follow-up duration from acceptance. Unmatured roots are pending, not omitted
selectively or scored as failures. Report eligible, excluded and pending counts.

Record conditional assignment probabilities even with one challenger; gating can
bias comparisons regardless of arm count. Initial single-challenger experiments
simplify the first implementation but do not eliminate that issue. Later adaptive
allocation needs a separately reviewed analysis method that handles changing
probabilities, population differences and delayed outcomes. Results apply to the
observed gate-open population; wider rollout needs evidence of applicability.

Prefer quality constraints followed by cost/time comparisons over one opaque
weighted score. Budget-limited or underpowered experiments may conclude
“inconclusive.” Do not promote merely because a posterior ranks an arm first.
For adaptive allocation, use a separately versioned, preregistered utility;
quality-uncertain candidates get bounded exploration, not production promotion.

Use a stable task suite for preflight checks, with held-out tasks for confirmation.
Offline results are separate from production evidence. Check for task contamination,
environment changes and provider drift; exact task replay alone is not sufficient.

## Experiment lifecycle, review and defaults document

Lifecycle: draft -> reviewed -> active -> draining -> evaluated -> retired.
Promotion is a separate reviewed activation of a new default. Before promotion,
rollback, or a materially different evaluator/host deployment, stop admission to
affected experiments and drain their pinned assignments. New comparisons receive
new experiment IDs against the new baseline; do not pool controls across defaults.
The activation transaction atomically changes the default and closes affected
admission. Old assignments can finish afterward under their pinned versions.
Pausing admission does not cancel running work. Emergency revocation can stop unsafe execution and
launch recovery without waiting for a normal promotion review.

Store reviews against exact package, policy, evaluator and document digests.
Editing any of these invalidates the applicable approval. Review must be performed
by an independent identity, not the candidate author or candidate process.
Record reviewer identity, verdict, rationale, scope and evidence references.

Maintain docs/factory-defaults.md in the same repository. It documents:

- Active default per task category, strategy digest and model/effort per role.
- Ordered fallbacks, exploration share and spend/concurrency limits.
- Why each choice exists: measured evidence versus provisional judgment.
- Active experiments, hypotheses, evidence links and last review.
- Previous default and rollback eligibility.

Runtime policy is machine-readable and authoritative; the document has a generated
current-policy table plus reviewed rationale. CI rejects mismatches. A policy change
must include the document update and its independent approval in the same candidate.
The activation transaction verifies the approved digests, changes the active pointer,
and records a receipt. The UI displays both desired and actually active revisions,
so a merged but undeployed document does not falsely describe runtime behavior.

Rollback uses a pre-approved compatible previous default for new assignments.
Existing roots finish pinned or enter explicit recovery. Emergency operator actions
are audited and the document is reconciled; emergencies do not grant candidates
permission to promote themselves. Return to a previously approved configuration is
not permission to activate arbitrary unreviewed code.

## Durable additions and ownership

Extend the existing SQLite store with additive tables; names below are proposed.

| Record | Minimum content |
| --- | --- |
| strategy_versions | Immutable package digest, source/runtime/protocol, manifest |
| experiment_policies | Candidate/default/evaluator digests, hypothesis, eligibility, analysis and caps |
| experiment_reviews | Reviewed digest set, independent reviewer, verdict, evidence |
| active_policy | Revision and atomic activation receipt |
| root_assignments | Root/group, pinned versions, original contract, stratum, probabilities, status |
| assignment_steps | Parent/root links, action key, leases, inputs/outputs, recovery flag |
| resource_reservations | Root/step/window, reserved, settled, released quantities |
| usage_events | Unique call identity, measured/estimated resources, provenance |
| evaluation_events | Root, evaluator, acceptance, defects, deadline, follow-up status |

Runs and existing role records reference root_assignment_id and step_id.
Budget reservation, assignment and approval checks are one transaction with unique
constraints; events have idempotency keys. Host reconciliation owns orphan leases.
Keep derived statistics in queries, not a second source of outcome truth.

dispatcher.py remains the host state-machine owner. Extract strategy decision code
behind the protocol; worker launch, quota, DB writes and landing stay host-owned.
reviewer.py separates optional strategy reviews from mandatory final evaluation.
A strategy allocator is separate from the existing model ArmSpec and posterior
tables; do not reinterpret old model scores as strategy scores.

## Learning periods and existing data

Learning periods remain named reporting boundaries, not arm identities.
An experiment spans a period only when its pinned treatment and evaluator remain
compatible. Starting a period never erases or reassigns roots.

Old runs lack complete strategy identity, original-root ancestry and cost records.
Retain them as legacy descriptive evidence; do not fabricate assignments or seed
new strategy posteriors from their role scores. Existing running tasks drain under
legacy behavior, visibly labeled; the 90/10 guarantee starts with newly admitted
roots after activation. Do not claim that migration instantly changes all work.

## User experience

The Models page should become a factory-learning view while keeping capacity
visible. Lead with one supported statement: “Collecting evidence,” “Inconclusive,”
or a specific reviewed finding about comparable outcomes.

Show the current default and why, experimental allocation and budget, candidate
hypotheses, and changes awaiting review. Keep counts and raw evidence expandable.
Never present completion of older work versus unfinished new work as improvement.
A promotion entry explains what changed, evidence, tradeoffs, reviewer and rollback.

## Delivery plan and acceptance checks

1. Inventory and document actual role defaults, prompts, fallbacks and authority
   boundaries. Review the proposed fixed default; do not silently call the current
   randomized router a fixed default.
2. Add root identity, complete cost attribution, immutable version capture and
   reviewed activation records. Run with experiments disabled. Validate accounting
   and crash reconciliation against existing execution.
3. Extract the strategy protocol and wrap current workflow as the first package.
   Prove behavior parity and enforce real isolation before executing candidate code.
4. Complete hard allocation/resource limits, evidence capture, independent
   admission and promotion review, and the defaults-document consistency gate.
   Prove that stale/missing approvals or mismatched documents block activation.
5. Introduce one reviewed challenger, first on a stable test suite, then within
   the bounded production share. Enable multiple candidate arms only after the
   full attribution, evaluation and reviewed promotion path works.

Required tests: children cannot multiply outcomes; retries retain assignment;
rescue costs remain attributed; duplicate/replayed events do not duplicate work or
cost; concurrent admission cannot exceed caps; restarts preserve reservations;
candidate code cannot write host policy or evaluator state; unknown costs prevent
experimental admission; invalid approvals and stale document digests reject
activation; quota fallback is recorded; draining/revocation/rollback preserve
running-task identity; an experiment cannot weaken final acceptance; pending
outcomes never become failures merely because a dashboard is queried.

Before first activation, independent review must accept the exact default,
candidate, task eligibility, quality threshold, measurement windows, budget,
isolation evidence and rollback plan. This design authorizes none of those runtime
changes by itself.

## Independent design review

Reviewer: separate read-only agent, review_strategy_design.
Disposition: ready as a proposed design; no remaining material findings.
The review required explicit baseline transitions, gate-open randomized controls
with equal observation windows, document/review gates before production activation,
and a precise cumulative allocation guarantee without a false no-clustering claim.
All four were resolved and rechecked. This is not approval to activate experiments
or change production policy.
