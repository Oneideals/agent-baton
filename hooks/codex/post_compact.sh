#!/bin/sh
set -u
DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
PAYLOAD=$(cat)
EVENT=$(printf '%s' "$PAYLOAD" | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d.get("hook_event_name") or d.get("event") or "post_compact")' 2>/dev/null || echo "post_compact")
BATON_CLI=""
for cand in "${BATON_BIN:-}" "$DIR/../../bin/baton" "$DIR/../../../bin/baton" "$HOME/.local/bin/baton" "$(command -v baton 2>/dev/null || true)"; do
  if [ -n "$cand" ] && [ -x "$cand" ]; then
    BATON_CLI="$cand"
    break
  fi
done
printf '%s' "$PAYLOAD" | EVENT_NAME="$EVENT" BATON_CLI="$BATON_CLI" python3 -c '
import json, os, pathlib, subprocess, sys
try:
    data = json.loads(sys.stdin.read() or "{}")
except Exception:
    data = {}
cwd = os.environ.get("BATON_PROJECT") or data.get("cwd") or os.getcwd()
try:
    root = subprocess.run(["git", "-C", cwd, "rev-parse", "--show-toplevel"], capture_output=True, text=True, timeout=2).stdout.strip() or cwd
except Exception:
    root = cwd
ev_name = os.environ.get("EVENT_NAME", "post_compact")
parts = [f"baton: {ev_name} context captured; run baton status and baton checkpoints before continuing."]
anchor_file = pathlib.Path(root) / ".agent-baton" / "last-anchor.json"
if anchor_file.exists():
    try:
        anc = json.loads(anchor_file.read_text(encoding="utf-8"))
        t_val = anc.get("tool", "?")
        s_val = anc.get("session_id", "?")
        h_val = anc.get("git_head", "?")
        d_val = anc.get("dirty_count", "?")
        parts.append(f"last-anchor: tool={t_val} session={s_val} head={h_val} dirty={d_val}")
    except Exception:
        pass
cli = os.environ.get("BATON_CLI", "")
if cli and root:
    try:
        st = json.loads(subprocess.run([cli, "status", root, "--json"], capture_output=True, text=True, timeout=3).stdout or "{}")
        leases = st.get("active_leases") or []
        handoffs = st.get("pending_handoffs") or []
        if leases:
            parts.append("active-leases: " + ", ".join(str(l.get("tool", "?")) + ":" + str(l.get("session_id", "?")) for l in leases[:3]))
        if handoffs:
            parts.append("pending-handoffs: " + ", ".join(str(h.get("handoff_id", "?")) + "(" + str(h.get("summary", "")) + ")" for h in handoffs[:3]))
    except Exception:
        pass
print("\n".join(parts))
' 2>/dev/null || echo "baton: $EVENT context captured; run baton status and baton checkpoints before continuing."
exit 0
