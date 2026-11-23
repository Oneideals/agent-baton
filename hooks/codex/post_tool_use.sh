#!/bin/sh
set -eu
DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
PAYLOAD=$(cat)
TOUCHED=$(printf '%s' "$PAYLOAD" | python3 -c 'import json,sys; p=json.load(sys.stdin).get("parameters") or {}; print(next((p[k] for k in ("path","file_path","file","target") if p.get(k)), ""))')
[ -n "$TOUCHED" ] || exit 0
BATON_CLI="$DIR/../../bin/baton"
RESULT=$("$BATON_CLI" workbench --tool codex --file "$TOUCHED" --summary "Codex touched file: $TOUCHED")
echo "$RESULT"
DRIFT=$("$BATON_CLI" lease-drift --project "${BATON_PROJECT:-.}" --tool codex --file "$TOUCHED" --summary "PostToolUse touched file: $TOUCHED")
case "$DRIFT" in
  *"lease drift"*) echo "baton: lease drift detected for $TOUCHED" ;;
esac
