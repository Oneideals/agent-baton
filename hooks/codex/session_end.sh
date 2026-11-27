#!/bin/sh
set -u
DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
PAYLOAD=$(cat)
EVENT=$(printf '%s' "$PAYLOAD" | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d.get("hook_event_name") or d.get("event") or "session_end")' 2>/dev/null || echo "session_end")
BATON_CLI=""
for cand in "${BATON_BIN:-}" "$DIR/../../bin/baton" "$DIR/../../../bin/baton" "$HOME/.local/bin/baton" "$(command -v baton 2>/dev/null || true)"; do
  if [ -n "$cand" ] && [ -x "$cand" ]; then
    BATON_CLI="$cand"
    break
  fi
done
printf '%s' "$PAYLOAD" | EVENT_NAME="$EVENT" BATON_CLI="$BATON_CLI" python3 -c '
import datetime, json, os, pathlib, subprocess, sys, tempfile
try:
    data = json.loads(sys.stdin.read() or "{}")
except Exception:
    data = {}
if not isinstance(data, dict):
    data = {}
cwd = os.environ.get("BATON_PROJECT") or data.get("cwd") or os.getcwd()
root = ""
head = ""
branch = ""
dirty_count = 0
try:
    rv = subprocess.run(["git", "-C", cwd, "rev-parse", "--show-toplevel"], capture_output=True, text=True, timeout=2)
    if rv.returncode == 0 and rv.stdout.strip():
        root = rv.stdout.strip()
        head = subprocess.run(["git", "-C", root, "rev-parse", "--short", "HEAD"], capture_output=True, text=True, timeout=2).stdout.strip()
        branch = subprocess.run(["git", "-C", root, "rev-parse", "--abbrev-ref", "HEAD"], capture_output=True, text=True, timeout=2).stdout.strip()
        st_out = subprocess.run(["git", "-C", root, "-c", "core.quotepath=false", "status", "--porcelain"], capture_output=True, text=True, timeout=2).stdout
        def is_meta(p):
            p = p.rstrip("/")
            return p == "PROGRESS.md" or p == ".agent-baton" or p.startswith(".agent-baton/")
        dirty_count = sum(1 for ln in st_out.splitlines() if len(ln) > 3 and not is_meta(ln[3:].split(" -> ")[-1]))
except Exception:
    root = ""

ev_val = os.environ.get("EVENT_NAME", "session_end")
if root:
    anchor_dir = pathlib.Path(root) / ".agent-baton"
    anchor_dir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(anchor_dir, 0o700)
    except OSError:
        pass
    anchor = {
        "tool": os.environ.get("BATON_TOOL") or data.get("tool") or "codex",
        "event": ev_val,
        "ts": datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "session_id": data.get("session_id") or data.get("sessionId") or "",
        "branch": branch,
        "git_head": head,
        "head": head,
        "dirty_count": dirty_count,
    }
    p = anchor_dir / "last-anchor.json"
    fd, tmp = tempfile.mkstemp(prefix=".last-anchor-", suffix=".tmp", dir=str(anchor_dir))
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(anchor, ensure_ascii=False, indent=2) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, p)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)

warnings = []
cli = os.environ.get("BATON_CLI", "")
if cli and root:
    try:
        st = json.loads(subprocess.run([cli, "status", root, "--json"], capture_output=True, text=True, timeout=3).stdout or "{}")
        leases = st.get("active_leases") or []
        if leases:
            warnings.append(f"baton: WARNING {len(leases)} active lease(s) still open; run baton finish or baton handoff before exiting.")
    except Exception:
        pass
if dirty_count > 0:
    warnings.append(f"baton: WARNING {dirty_count} uncheckpointed modified file(s); run baton checkpoint before exiting.")
warnings.append(f"baton: {ev_val} context captured; run baton status and baton checkpoints before continuing.")
print("\n".join(warnings))
' 2>/dev/null || echo "baton: $EVENT context captured; run baton status and baton checkpoints before continuing."
exit 0
