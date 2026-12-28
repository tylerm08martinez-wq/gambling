#!/bin/bash
# install-mac-jobs — schedule the betting jobs on the Mac. Safe to run again: it replaces
# what is there. The plists in scripts/launchd/ are the source; don't edit the copies.
set -euo pipefail
[ "$(uname -s)" = "Darwin" ] || { echo "macOS only"; exit 1; }
SRC="$(cd "$(dirname "$0")" && pwd)/launchd"
DEST="$HOME/Library/LaunchAgents"
for plist in "$SRC"/*.plist; do
  label="$(basename "$plist" .plist)"
  plutil -lint -s "$plist"
  launchctl bootout "gui/$UID/$label" 2>/dev/null || true
  cp "$plist" "$DEST/$label.plist"
  # bootout finishes in the background, so the first bootstrap can be refused.
  for _ in 1 2 3 4 5; do
    launchctl bootstrap "gui/$UID" "$DEST/$label.plist" 2>/dev/null && break
    sleep 1
  done
  launchctl list "$label" >/dev/null && echo "✅ $label scheduled"
done
