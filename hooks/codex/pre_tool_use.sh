#!/bin/sh
set -u
DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
PAYLOAD=$(cat)
TOOL=$(printf '%s' "$PAYLOAD" | python3 -c 'import json,sys; d=json.load(sys.stdin); print(str(d.get("tool") or d.get("tool_name") or "").strip().lower())' 2>/dev/null || true)
case "$TOOL" in
  write_file|edit_file|apply_patch|replace|delete_file|write|edit|multiedit|notebookedit|create_file|patch) ;;
  *) exit 0 ;;
esac
PROJECT=${BATON_PROJECT:-$PWD}
CUR_TOOL=${BATON_TOOL:-codex}
BATON_CLI=""
for cand in "${BATON_BIN:-}" "$DIR/../../bin/baton" "$DIR/../../../bin/baton" "$HOME/.local/bin/baton" "$(command -v baton 2>/dev/null || true)"; do
  if [ -n "$cand" ] && [ -x "$cand" ]; then
    BATON_CLI="$cand"
    break
  fi
done
CUR_SESSION=$(printf '%s' "$PAYLOAD" | python3 -c 'import json,sys; d=json.load(sys.stdin); print(str(d.get("session_id") or d.get("sessionId") or "").strip())' 2>/dev/null || true)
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
LEASE_STATE=$(BATON_CLI="$BATON_CLI" TOUCHED_PATH="$TOUCHED" CUR_TOOL="$CUR_TOOL" CUR_SESSION="$CUR_SESSION" python3 - "$PROJECT" <<'PY' 2>/dev/null || echo "NONE"
import json, os, pathlib, subprocess, sys
ALIASES = {"claude-code": "claude", "cc": "claude", "agy": "antigravity", "gemini": "antigravity", "oh-my-pi": "omp", "alam": "alma"}
def canon(t):
    s = str(t or "").strip().casefold()
    return ALIASES.get(s, s)

try:
    project = pathlib.Path(sys.argv[1]).expanduser().resolve()
    cli = os.environ.get("BATON_CLI", "")
    touched_list = [x.strip() for x in os.environ.get("TOUCHED_PATH", "").splitlines() if x.strip()]
    cur_tool = canon(os.environ.get("CUR_TOOL", "codex"))
    cur_session = (os.environ.get("CUR_SESSION") or "").strip()
    if not cli:
        print("NONE")
        raise SystemExit(0)
    result = subprocess.run(
        [cli, "status", str(project), "--json"],
        capture_output=True, text=True, env=dict(os.environ), timeout=5,
    )
    if result.returncode != 0:
        print("NONE")
        raise SystemExit(0)
    data = json.loads(result.stdout or "{}")
    leases = data.get("active_leases") or []
    if not leases:
        print("NONE")
        raise SystemExit(0)

    root_str = data.get("project") or str(project)
    root = pathlib.Path(root_str).resolve()

    OUTSIDE = object()

    def resolve_rel(raw_path):
        tp = pathlib.Path(raw_path).expanduser()
        tp_res = tp.resolve() if tp.is_absolute() else (project / tp).resolve()
        try:
            rel = str(tp_res.relative_to(root))
            return pathlib.PurePosixPath(rel.casefold())
        except ValueError:
            return OUTSIDE

    if touched_list:
        resolved = [resolve_rel(t) for t in touched_list]
        rel_paths = [rp for rp in resolved if rp is not OUTSIDE]
        if not rel_paths:
            print("OUTSIDE")
            raise SystemExit(0)
    else:
        rel_paths = [None]

    def overlaps_one(lfiles, rel_p):
        if not lfiles or rel_p is None:
            return True
        for lf in lfiles:
            lp = pathlib.PurePosixPath(str(lf).casefold())
            if rel_p == lp or rel_p in lp.parents or lp in rel_p.parents:
                return True
        return False

    def is_other_owner(lease):
        lt = canon(lease.get("tool"))
        ls = str(lease.get("session_id") or "").strip()
        if lt != cur_tool:
            return True
        if cur_session and ls and ls != cur_session:
            return True
        return False

    for rel_p in rel_paths:
        for lease in leases:
            if is_other_owner(lease) and overlaps_one(lease.get("files") or [], rel_p):
                print(f"CONFLICT:{lease.get('tool','')}:{lease.get('session_id','')}")
                raise SystemExit(0)

    if all(any(not is_other_owner(l) and overlaps_one(l.get("files") or [], rp) for l in leases) for rp in rel_paths):
        print("ACTIVE")
        raise SystemExit(0)

    print("NONE")
except SystemExit:
    raise
except Exception:
    print("NONE")
PY
)
case "$LEASE_STATE" in
  OUTSIDE)
    exit 0
    ;;
  ACTIVE)
    echo "baton: write tool invoked; verify lease covers touched files."
    exit 0
    ;;
  CONFLICT:*)
    OWNER=${LEASE_STATE#CONFLICT:}
    echo "baton: lease conflict — active lease held by $OWNER"
    if [ "${BATON_STRICT_LEASE:-0}" = "1" ]; then
      echo "baton: blocked by strict lease policy (cross-tool conflict)"
      exit 2
    fi
    exit 0
    ;;
  *)
    echo "baton: no active lease for write tool"
    if [ "${BATON_STRICT_LEASE:-0}" = "1" ]; then
      echo "baton: blocked by strict lease policy"
      exit 2
    fi
    exit 0
    ;;
esac
