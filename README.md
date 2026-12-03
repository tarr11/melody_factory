# Melody Software Factory

Deterministic SQLite-backed autonomous software factory, cross-vendor adversarial review pipeline,
Thompson-sampling model bandit, release plan/debt registry, WAL-safe Cloudflare R2 backup engine,
and read-only Tailscale observability UI (`:8780`).

Licensed under Apache-2.0. Zero private hostnames, IPs, credentials, or account paths are stored in-tree;
supply host-specific paths via an external `factory.toml` (see `config.example.toml`).

## Quick Commands

```bash
# Run full unit test suite (~5s)
python3 -B test.py

# Import Melody release plan, debt register, obligations, and plan reviews into SQLite
python3 -B -m factory.cli --config /path/to/factory.toml import-plan

# Create WAL-safe online SQLite snapshot (+ Cloudflare R2 upload & round-trip check when configured)
python3 -B -m factory.cli --config /path/to/factory.toml backup-state --verify-r2

# Check live factory status
python3 -B -m factory.cli --config /path/to/factory.toml status
```
