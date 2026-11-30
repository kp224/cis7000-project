#!/usr/bin/env bash
# Install the pinned Linux recorder and validator locally; no global packages.
set -euo pipefail
project_root=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)
exec python3 -B "$project_root/scripts/setup_tracing.py" "$@"
