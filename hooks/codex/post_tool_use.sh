#!/bin/sh
set -u
DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
PAYLOAD=$(cat)
TOUCHED=$(printf '%s' "$PAYLOAD" | python3 -c '
import json, re, sys
d = json.load(sys.stdin)
p = d.get("parameters") or d.get("tool_input") or {}
paths = []
def extract_patch(txt):
    return [ (m.group(1) or m.group(2)).strip()
             for m in re.finditer(r"^\*\*\*\s+(?:Add|Update|Delete)\s+File:\s*(.+)$|^\*\*\*\s+Move to:\s*(.+)$", txt, re.M)
             if (m.group(1) or m.group(2) or "").strip() ]
if isinstance(p, str):
    try:
        parsed = json.loads(p)
        if isinstance(parsed, dict):
            p = parsed
    except Exception:
        paths.extend(extract_patch(p))
if isinstance(p, dict):
    for k in ("path","file_path","file","target","target_file","filename"):
        if p.get(k):
            paths.append(str(p[k]).strip())
    if isinstance(p.get("patch"), str):
        paths.extend(extract_patch(p["patch"]))
print("\n".join(dict.fromkeys(x for x in paths if x)))
' 2>/dev/null || true)
[ -n "$TOUCHED" ] || exit 0
CUR_TOOL=${BATON_TOOL:-codex}
BATON_CLI=""
for cand in "${BATON_BIN:-}" "$DIR/../../bin/baton" "$DIR/../../../bin/baton" "$HOME/.local/bin/baton" "$(command -v baton 2>/dev/null || true)"; do
  if [ -n "$cand" ] && [ -x "$cand" ]; then
    BATON_CLI="$cand"
    break
  fi
done
[ -n "$BATON_CLI" ] || exit 0
printf '%s\n' "$TOUCHED" | while IFS= read -r FILE_P; do
  [ -n "$FILE_P" ] || continue
  RESULT=$("$BATON_CLI" workbench --tool "$CUR_TOOL" --file="$FILE_P" --summary "Codex touched file: $FILE_P" 2>/dev/null || true)
  [ -n "$RESULT" ] && printf '%s\n' "$RESULT"
  DRIFT=$("$BATON_CLI" lease-drift --project "${BATON_PROJECT:-.}" --tool "$CUR_TOOL" --file="$FILE_P" --summary "PostToolUse touched file: $FILE_P" 2>/dev/null || true)
  case "$DRIFT" in
    *"lease drift"*) printf 'baton: lease drift detected for %s\n' "$FILE_P" ;;
  esac
done
exit 0
