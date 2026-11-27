#!/bin/bash
# reset-wake-budget.sh — Periodic workaround for bug: BudgetState.reset_wake()
# is defined but never called. Without this, spent_this_wake_usd accumulates
# until UTC midnight and effectively caps daily spend at per_wake_cap=$5
# instead of daily_cap=$10. This script resets it hourly by:
#   1. Stopping the bridge cleanly
#   2. Editing ~/.claude-bridge/budget.json: spent_this_wake_usd → 0
#   3. Starting the bridge fresh (loads the patched state from disk)
#
# Wired via launchd com.nathan.reset-wake-budget (every hour at :15).
# Does NOT touch safety/-protected files.
set -euo pipefail
export PATH="$HOME/.orbstack/bin:/opt/homebrew/bin:/usr/bin:/bin"

LOG_TAG="reset-wake-budget"
log() { echo "$(date -u +%FT%TZ) $LOG_TAG: $*"; }

BUDGET_JSON="$HOME/.claude-bridge/budget.json"
[[ -f "$BUDGET_JSON" ]] || { log "no budget.json yet — skipping"; exit 0; }

# Stop bridge cleanly. Use bootout if loaded; SIGTERM the runtime as a backup.
launchctl bootout "gui/$(id -u)/com.nathan.claude-bridge" 2>/dev/null || true
for i in 1 2 3 4 5; do
    pgrep -f 'bridge\.runtime' >/dev/null || break
    sleep 0.4
done
pkill -TERM -f 'bridge\.runtime' 2>/dev/null || true
sleep 1

# Patch budget.json (preserves daily totals; only zeroes wake counter).
python3 -c "
import json, pathlib
p = pathlib.Path('$BUDGET_JSON')
d = json.loads(p.read_text())
prev = d.get('spent_this_wake_usd', 0)
d['spent_this_wake_usd'] = 0.0
p.write_text(json.dumps(d))
print(f'reset spent_this_wake_usd from {prev} -> 0.0; daily total unchanged: {d.get(\"spent_today_usd\", 0)}')"

# Re-bootstrap bridge (idempotent: if already loaded the bootout above did nothing).
launchctl bootstrap "gui/$(id -u)" "$HOME/Library/LaunchAgents/com.nathan.claude-bridge.plist" 2>&1 \
    | sed "s/^/$LOG_TAG: /" || true
launchctl kickstart "gui/$(id -u)/com.nathan.claude-bridge" 2>&1 \
    | sed "s/^/$LOG_TAG: /" || true
log "bridge restarted"
