#!/usr/bin/env bash
# Back up Book Tracker's code and database (see BackupBookTracker.py).
# Linux and macOS. Windows: use BackupBookTracker.ps1. All options are passed on:
#   ./BackupBookTracker.sh --help
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# The app's own venv if there is one, else any Python 3.11+.
PY=""
for cand in "$HERE/venv/bin/python" python3.14 python3.13 python3.12 python3.11 python3; do
    if command -v "$cand" >/dev/null 2>&1 &&
       "$cand" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' 2>/dev/null; then
        PY="$cand"; break
    fi
done
if [ -z "$PY" ]; then
    echo "ERROR: Python 3.11 or newer is required (see README.md > Setup)." >&2
    exit 1
fi
exec "$PY" "$HERE/BackupBookTracker.py" "$@"
