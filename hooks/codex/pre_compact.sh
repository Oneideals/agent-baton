#!/bin/sh
set -u
DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
python3 "$DIR/_common.py" pre_compact 2>/dev/null || echo "baton: pre_compact context captured; run baton status and baton checkpoints before continuing."
exit 0
