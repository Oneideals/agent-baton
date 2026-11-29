#!/bin/sh
set -u
DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
python3 "$DIR/_common.py" post_compact 2>/dev/null || echo "baton: post_compact context captured; run baton status and baton checkpoints before continuing."
exit 0
