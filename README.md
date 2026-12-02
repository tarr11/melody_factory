# Melody Software Factory

Standalone Python + SQLite orchestrator and Tailscale Web UI (`:8780`) for Melody.
Decoupled from `/home/doug/dev/db` for ~3-second edit-test-deploy cycles.

## Quick Iteration

```bash
# Run full 19-test suite (~2.9s)
python3 -B test.py

# Run tests and restart live Tailscale Web UI
./deploy.sh

# CLI usage
python3 -B -m factory.cli --config /home/doug/melody-landing/factory.toml status
```
