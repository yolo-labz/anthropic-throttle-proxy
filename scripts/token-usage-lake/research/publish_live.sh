#!/usr/bin/env bash
# Existing entry point; the package pins the reviewed interpreter and modules.
set -euo pipefail
RESEARCH=$(cd "$(dirname "$0")" && pwd)
if [ -z "$(printenv PY)" ]; then
  PY="$RESEARCH/../../../.venv/bin/python"
fi
exec "$PY" "$RESEARCH/publish_live.py" "$@"
