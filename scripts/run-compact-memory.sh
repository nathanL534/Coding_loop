#!/bin/bash
# run-compact-memory.sh — launchd entrypoint for nightly memory compaction.
# Invokes compact_memory.py inside the agent container via bind-mounted path.
set -euo pipefail
export PATH="$HOME/.orbstack/bin:/opt/homebrew/bin:/usr/bin:/bin"

REPO="/Users/nathan_mini/claude/nathan_harness/projects/personal_agent/Coding_loop"
cd "$REPO"

# Copy via bind-mounted /projects so container can read it (container FS is read-only).
SCRATCH="${REPO}/projects/_compact_memory.py"
cp "${REPO}/scripts/compact_memory.py" "$SCRATCH"
trap 'rm -f "$SCRATCH"' EXIT

docker compose exec -T agent python3 /projects/_compact_memory.py --days 2 2>&1 \
  | sed 's/^/compact-memory: /'
