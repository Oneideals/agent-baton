#!/bin/sh
set -u
DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
python3 "$DIR/_common.py" session_end 2>/dev/null || echo "baton: session_end context captured; run baton status and baton checkpoints before continuing."
exit 0
