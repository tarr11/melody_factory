## Factory Execution Context
- Worktree: `{{worktree_path}}` (branch `{{branch_name}}`)
{{memory_bullet}}- Sealed SQLite `allowed_languages`: `{{allowed_languages}}`
- Commit changes on this worktree branch without pushing; cold reviews and landing receipts are recorded in Factory SQLite.
- Before finishing, check `git diff --name-only {{base_sha}}..HEAD` matches `allowed_languages` (`{{allowed_languages}}`), and if `./dev/scripts/check-extended-quality.py` exists, run `python3 -B ./dev/scripts/check-extended-quality.py --base {{base_sha}} --head HEAD` and fix any function-length/duplication/quality ratchet violations.
- Missing Score construct exit: `./dev/scripts/score-gap-exit.sh --item {{item_id}} ...` (exit 42).
- Cargo offload: Run Cargo builds/tests via `./dev/scripts/cargo-on-pc.sh` (uses `MELODY_CARGO_HOSTS` automatically; run `cargo fmt --all` locally).
