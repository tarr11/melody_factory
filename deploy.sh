#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
python3 -B test.py
systemctl --user restart melody-factory-web.service
echo "deployed and restarted melody-factory-web.service"
