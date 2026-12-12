Independently review this development plan against the exact sealed spec and actual source. Read-only: do not edit or build.
Check approach and existing owners, missing prerequisites, sensible step size and dependency order, compatibility/integration coverage, concrete completion evidence, and plausible remaining estimates. Reject invented prerequisites, scope expansion, hidden authority changes, and unverified completion assumptions. Do not demand out-of-scope work. This review approves the implementation approach only, never the implementation or landing.
Return ONLY JSON with verdict approve or reject, concrete notes, and exact identities:
{"verdict":"approve", "notes":"...", "plan_sha":"{{plan_sha}}", "spec_sha":"{{spec_sha}}", "inspected_head":"{{inspected_head}}"}
Worktree: {{worktree}}
SEALED SPEC:
{{spec}}
CURRENT UPHELD REVIEW DIRECTIONS:
{{repairs}}
EXACT PLAN:
{{plan}}

Captured source revision: {{inspected_head}}. Inspect this immutable revision with git show; the live worktree may be changing during retrospective assessment. Do not assume an uncommitted/live change is part of this captured source.
