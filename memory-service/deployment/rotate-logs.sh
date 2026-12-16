#!/bin/sh
# Copy-truncate log rotation for the memory-service stack (macOS launchd).
# launchd opens StandardOut/ErrorPath with O_APPEND, so truncating an active
# file in place keeps subsequent writes at offset 0.  Rotated archives are
# private (0600) because Hindsight output can contain query text.
set -eu
umask 077

MAX_BYTES="${MAX_BYTES:-5242880}"
KEEP="${KEEP:-3}"

if [ "$#" -eq 0 ]; then
  set -- \
    "$HOME/.local/state/agent-baton/memory-service.out.log" \
    "$HOME/.local/state/agent-baton/memory-service.err.log" \
    "$HOME/.local/state/memory-service/projection-worker.out.log" \
    "$HOME/.local/state/memory-service/projection-worker.err.log" \
    "$HOME/.local/state/memory-service/hindsight-api.out.log" \
    "$HOME/.local/state/memory-service/hindsight-api.err.log"
fi

for file in "$@"; do
  [ -f "$file" ] || continue
  chmod 600 "$file" 2>/dev/null || true
  size=$(stat -f%z "$file" 2>/dev/null || echo 0)
  [ "$size" -ge "$MAX_BYTES" ] || continue

  i="$KEEP"
  while [ "$i" -gt 1 ]; do
    prev=$((i - 1))
    if [ -f "$file.$prev.gz" ]; then
      mv -f "$file.$prev.gz" "$file.$i.gz"
    fi
    i=$((i - 1))
  done

  tmp="${file}.rotate.$$"
  cp -p "$file" "$tmp"
  chmod 600 "$tmp" 2>/dev/null || true
  : > "$file"
  chmod 600 "$file" 2>/dev/null || true
  gzip -c "$tmp" > "${file}.1.gz.tmp"
  chmod 600 "${file}.1.gz.tmp"
  mv -f "${file}.1.gz.tmp" "$file.1.gz"
  rm -f "$tmp"
  printf '{"rotated":"%s","bytes":%s}\n' "$file" "$size"
done
