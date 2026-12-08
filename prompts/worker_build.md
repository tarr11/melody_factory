## Factory Execution Context
- Worktree: `{{worktree_path}}` (branch `{{branch_name}}`)
{{memory_bullet}}- Sealed SQLite `allowed_languages`: `{{allowed_languages}}`
- Commit changes on this worktree branch without pushing; cold reviews and landing receipts are recorded in Factory SQLite.
- Before finishing, check `git diff --name-only {{base_sha}}..HEAD` matches `allowed_languages` (`{{allowed_languages}}`), and if `./dev/scripts/check-extended-quality.py` exists, run `python3 -B ./dev/scripts/check-extended-quality.py --base {{base_sha}} --head HEAD` and fix any function-length/duplication/quality ratchet violations.
- Missing Score construct exit: `./dev/scripts/score-gap-exit.sh --item {{item_id}} ...` (exit 42).
- Cargo offload: Run Cargo builds/tests via `PYTHONPATH={{factory_pythonpath}} python3 -B -m factory.pc_cargo ...` (wraps `./dev/scripts/cargo-on-pc.sh` with `MELODY_CARGO_HOSTS` and enforces the 15-minute post-compile test cap; run `cargo fmt --all` locally). NEVER run unfiltered whole-crate test suites (e.g. unfiltered `-p melody-score --lib` or `-p melody-score-package --lib`, which crawl 1,700–3,400+ tests at `--test-threads 1`); always pass focused module/test filters matching the spec's Validation line (use `-- --test-threads=3` when batching multiple slow tests).
