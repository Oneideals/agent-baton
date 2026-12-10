#!/bin/sh
set -u
DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
PY=$(command -v python3 2>/dev/null || true)
[ -n "$PY" ] || [ ! -x /opt/homebrew/bin/python3 ] || PY=/opt/homebrew/bin/python3
if [ -n "$PY" ] && "$PY" "$DIR/_common.py" post_compact; then
  exit 0
fi
echo "baton: warning: post_compact hook failed; run baton status and baton checkpoints manually." >&2
printf '%s\n' '{"continue": true, "systemMessage": "baton: warning: post_compact hook failed; run baton status and baton checkpoints manually."}'
exit 0
