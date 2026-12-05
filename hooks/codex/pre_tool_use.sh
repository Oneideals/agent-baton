#!/bin/sh
set -u
DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
PY=$(command -v python3 2>/dev/null || true)
[ -n "$PY" ] || [ ! -x /opt/homebrew/bin/python3 ] || PY=/opt/homebrew/bin/python3
[ -n "$PY" ] || { echo "baton: python3 not found in PATH" >&2; exit 2; }
exec "$PY" "$DIR/_common.py" pre_tool_use
