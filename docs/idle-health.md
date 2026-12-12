# Idle Factory health

Each tick records a durable idle incident when unfinished work has no active
run, live batch landing or leased gap recovery. Finished work and deliberately
deferred projects are excluded. Paused feedback/escalations, broken dependencies
and cycles are not excluded.

The existing Duty Officer is requested after 60 seconds. Its existing typed
recovery actions retain authority. The monitor never releases an owner hold,
approves scope, changes a spec or grants a new code-execution capability.

A recovery must resume work within five minutes of diagnosis. Otherwise the
incident routes to Doug. Unsupported fixes, failed diagnosis and a false healthy
verdict route on the next tick. A missing result routes after 17 minutes; an
absent diagnosis configuration routes after the one-minute idle grace.

The current failure appears on the overview and in the decision feed/push,
with the diagnosed cause, affected roots and attempted action. Current owner
decisions cover their own blockers, including all targets of a reviewed handoff;
they cannot mask independent idle branches. Starting work or changing blocking
state makes the old escalation ineligible immediately. Acknowledging an incident
without resuming work restarts diagnosis.

This runs within the Factory tick and does not detect a stopped tick service.
Service supervision remains an external operational responsibility. The existing
Steward still owns per-run stall and diagnosis checks.
