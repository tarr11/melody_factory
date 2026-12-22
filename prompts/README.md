# Factory Prompts

Every agent prompt used by the Melody Software Factory lives in this directory as a plain Markdown file with `{{variable}}` placeholders rendered by [`factory/prompts.py`](../factory/prompts.py).

Literal JSON braces (`{ ... }`) in output schemas are preserved verbatim; `render_prompt()` substitutes `{{variable}}` tokens and fails closed if any placeholder is left unreplaced.

Requirement authority: only a governing sealed criterion and the observable behavior it requires bind a repair. The Chair rules unapproved additional guarantees out of bounds, and `advice` is never binding. Cold pre-screeners tie each defect to such a criterion.

Workers, Stewards, and Facilitators can challenge a derived obligation with evidence via `factory.chair.reconsider_ruling`. Workers, cold reviewers, and the Chair see active withdrawals and replacement contracts. A newer same-stage withdrawal can restart a failed run from base, with the rejected commit pinned under `refs/factory/recovery/`.

| File | Stage / Role | Caller | Output Contract |
| --- | --- | --- | --- |
| [`worker_design.md`](worker_design.md) | `design` worker execution contract & 5 first-principles physics moves | `factory/worker.py` (`write_worker_brief`) | Commits `docs/designs/<slug>.md` on worktree branch |
| [`worker_build.md`](worker_build.md) | `build` worker execution contract | `factory/worker.py` (`write_worker_brief`) | Commits scoped code + focused tests (or exit `42` via `score-gap-exit.sh`) |
| [`worker_prior_rejection.md`](worker_prior_rejection.md) | Premise-filtered prior rejection & subtractive-first repair preamble | `factory/worker.py` (`filter_and_frame_prior_rejection`) | Prepended to valid prior reviewer/Chair directives |
| [`reviewer_design.md`](reviewer_design.md) | Cold cross-vendor Principal Systems Pre-Screener (`design_review`) | `factory/reviewer.py` (`build_cold_review_prompt`) | Strict JSON (`4` first-principles arrays + `verdict` + `rejection_reason` + `notes`) |
| [`reviewer_diff.md`](reviewer_diff.md) | Cold cross-vendor Principal Code Pre-Screener (`diff_review`) | `factory/reviewer.py` (`build_cold_review_prompt`) | Strict JSON (`4` first-principles arrays + `verdict` + `rejection_reason` + `notes`) |
| [`review_chair_design.md`](review_chair_design.md) | Review Chair scope, altitude & requirement arbiter (`design_review`) | `factory/chair.py` (`build_chair_prompt`) | Strict JSON (`upheld` with optional `criterion`/`advice`, `out_of_bounds`, optional `supersedes`, `escalate`, `rejection_reason`, `summary`) |
| [`review_chair_diff.md`](review_chair_diff.md) | Review Chair scope, altitude & requirement arbiter (`diff_review`) | `factory/chair.py` (`build_chair_prompt`), `factory/split_review.py` (split completion) | Strict JSON (`upheld` with optional `criterion`/`advice`, `out_of_bounds`, `escalate`, `rejection_reason`, `summary`) |
| [`steward.md`](steward.md) | Factory Steward whole-path exception diagnosis | `factory/steward.py` (`build_steward_prompt`) | Strict JSON (`rerun`, `stop_and_requeue`, `group_coupled_items`, `park`, `flag_factory_bug`, `escalate`) |
| [`duty_officer.md`](duty_officer.md) | Whole-Factory Duty Officer periodic shipping & health audit | `factory/duty_officer.py` (`build_duty_prompt`) | Strict JSON (`healthy`, `enqueue_master_fix`, `pause_and_flag_item`, `retry_gap_recovery`, `flag_factory_bug`, `escalate_to_doug`) |
| [`product_proxy.md`](product_proxy.md) | Product Proxy (`product_proxy`) decide-by-default vs. 5 reserved red-lines | `factory/proxy.py` (`build_proxy_prompt`) | Strict JSON (`decide_and_continue` or `park_for_doug`) |
| [`gap_repair_draft.md`](gap_repair_draft.md) | Gap repair draft | `factory/gap_recovery.py` | Exact repair spec and quoted approved authority |
| [`gap_repair_proxy.md`](gap_repair_proxy.md) | Gap repair proxy | `factory/gap_recovery.py` | Explicit delegated authorization bound to exact hashes |
| [`gap_repair_review.md`](gap_repair_review.md) | Gap repair review | `factory/gap_recovery.py` | Independent verdict bound to exact hashes |
| [`gap_completion_review.md`](gap_completion_review.md) | Independent full-spec check of a parent its landed gap repair left nothing to change | `factory/reviewer.py` (`_review_gap_completion`) | Strict JSON (`verdict`, `full_spec_verified`, evidence for every criterion) |

| [development_plan.md](development_plan.md) | Read-only development planner | factory/development_plans.py | Bounded steps, dependencies, acceptance checks and remaining estimates |
| [development_plan_review.md](development_plan_review.md) | Independent approach review | factory/development_plans.py | Verdict bound to exact plan, spec and captured revision |
