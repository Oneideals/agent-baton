#!/bin/sh
set -u
DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
PY=$(command -v python3 2>/dev/null || true)
[ -n "$PY" ] || [ ! -x /opt/homebrew/bin/python3 ] || PY=/opt/homebrew/bin/python3
[ -n "$PY" ] || exit 0
exec "$PY" "$DIR/_common.py" post_tool_use
