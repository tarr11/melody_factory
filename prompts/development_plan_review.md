Independently review this development plan against the exact sealed spec and actual source. Read-only: do not edit or build.
Check approach and existing owners, missing prerequisites, sensible step size and dependency order, compatibility/integration coverage, concrete completion evidence, and plausible remaining estimates. Reject invented prerequisites, scope expansion, hidden authority changes, unverified completion assumptions, and plans that hand-roll a cross-language parser, lexer, or static analyzer instead of using the existing native compiler, AST, or linter tool (narrow assertions over known fixture output are permitted; retain the veto for production, compiler, enforcement tooling, and general interpreters/oracles). Do not demand out-of-scope work. This review approves the implementation approach only, never the implementation or landing.
Return ONLY JSON with verdict approve or reject, concrete notes, and exact identities:
{"verdict":"approve", "notes":"...", "plan_sha":"{{plan_sha}}", "spec_sha":"{{spec_sha}}", "inspected_head":"{{inspected_head}}"}
Worktree: {{worktree}}
SEALED SPEC:
{{spec}}
APPROVED ADJACENT TASK SCOPES AND ENGINEERING DIAGNOSIS:
{{scope_context}}
The current sealed acceptance remains authoritative. Adjacent approved scopes identify where later work belongs; they do not add acceptance to this task. Engineering diagnosis is evidence to verify, not permission to weaken acceptance. Address its concrete scope findings explicitly. Preserve every requirement in the current sealed acceptance without importing responsibilities assigned exclusively to a dependent successor. Preserve already verified work and plan only remaining evidence or repairs.
CURRENT UPHELD REVIEW DIRECTIONS:
{{repairs}}
EXACT PLAN:
{{plan}}

Captured source revision: {{inspected_head}}. Inspect this immutable revision with git show; the live worktree may be changing during retrospective assessment. Do not assume an uncommitted/live change is part of this captured source.
