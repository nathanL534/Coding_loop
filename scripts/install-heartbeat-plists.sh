#!/bin/bash
# install-heartbeat-plists.sh — installs launchd agents for heartbeat jobs.
# Run from the repo root: bash Coding_loop/scripts/install-heartbeat-plists.sh
set -euo pipefail
DEST="$HOME/Library/LaunchAgents"
mkdir -p "$DEST"
REPO_ROOT="$(cd "$(dirname "$0")/../.." && pwd)"

# AI scan: 5am ET (morning) + 11pm ET (evening)
for f in com.nathan.ai-scan-morning com.nathan.ai-scan-evening; do
  launchctl unload "$DEST/$f.plist" 2>/dev/null || true
  cp "$REPO_ROOT/Coding_loop/launchd/$f.plist" "$DEST/$f.plist"
  launchctl load "$DEST/$f.plist"
  echo "loaded: $f"
done

# Self-review: 8am ET daily (issue discovery)
for f in com.nathan.self-review; do
  launchctl unload "$DEST/$f.plist" 2>/dev/null || true
  cp "$REPO_ROOT/Coding_loop/launchd/$f.plist" "$DEST/$f.plist"
  launchctl load "$DEST/$f.plist"
  echo "loaded: $f"
done

# Improve: 6am, 12pm, 6pm, midnight ET (4x daily — picks and fixes top open issue)
for f in com.nathan.improve; do
  launchctl unload "$DEST/$f.plist" 2>/dev/null || true
  cp "$REPO_ROOT/Coding_loop/launchd/$f.plist" "$DEST/$f.plist"
  launchctl load "$DEST/$f.plist"
  echo "loaded: $f"
done

# Project-work: every 30 minutes (autonomous project progress)
for f in com.nathan.project-work; do
  launchctl unload "$DEST/$f.plist" 2>/dev/null || true
  cp "$REPO_ROOT/Coding_loop/launchd/$f.plist" "$DEST/$f.plist"
  launchctl load "$DEST/$f.plist"
  echo "loaded: $f"
done

echo ""
launchctl list | grep -E "ai-scan|self-review|improve|project-work" || echo "(no heartbeat jobs listed yet — normal if not yet fired)"
