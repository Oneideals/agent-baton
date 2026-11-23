#!/bin/sh
set -eu
PAYLOAD=$(cat)
EVENT=$(printf '%s' "$PAYLOAD" | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d.get("hook_event_name") or d.get("event") or "post_compact")')
echo "baton: $EVENT context captured; run baton status and baton checkpoints before continuing."
