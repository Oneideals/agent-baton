#!/bin/sh
set -eu
DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
PAYLOAD=$(cat)
TOOL=$(printf '%s' "$PAYLOAD" | python3 -c 'import json,sys; print(json.load(sys.stdin).get("tool",""))')
case "$TOOL" in
  write_file|edit_file|apply_patch|replace|delete_file) ;;
  *) exit 0 ;;
esac
PROJECT=${BATON_PROJECT:-$PWD}
ACTIVE=$(python3 - "$PROJECT" <<'PY'
import json, os, pathlib, subprocess, sys
project = pathlib.Path(sys.argv[1])
cli = pathlib.Path(__file__).resolve().parents[1] / "baton"
env = dict(os.environ)
result = subprocess.run(
    [sys.executable, str(cli), "status", str(project), "--json"],
    capture_output=True, text=True, env=env,
)
if result.returncode != 0:
    print("0")
else:
    data = json.loads(result.stdout or "{}")
    print("1" if data.get("active_leases") else "0")
PY
)
if [ "$ACTIVE" = "1" ]; then
  echo "baton: write tool invoked; verify lease covers touched files."
  exit 0
fi
echo "baton: no active lease for write tool"
if [ "${BATON_STRICT_LEASE:-0}" = "1" ]; then
  echo "baton: blocked by strict lease policy"
  exit 2
fi
exit 0
