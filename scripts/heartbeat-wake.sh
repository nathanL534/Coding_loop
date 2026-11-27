#!/bin/bash
# heartbeat-wake.sh — single launchd entrypoint for ALL heartbeat tasks.
#
# Usage (from a launchd plist):
#   ProgramArguments → ["/bin/bash", "<repo>/scripts/heartbeat-wake.sh", "<task>"]
#
# Currently dispatched tasks (set as AGENT_TASK env var inside the container):
#   ai_scan               — twice daily web scan, posts digest to Telegram
#   self_review           — daily codebase audit, files issues to the board
#   improve               — picks an open issue, proposes + verifies + commits a fix
#   project_work          — runs one work unit on the next active project
#   research_synthesize   — weekly Sunday digest of recent experiment findings
#
# Optional env vars (set by the launchd plist; passed through to the container):
#   PROJECT_SLUG=<slug>   — target a specific project (project_work / synthesize)
#   SINCE_DAYS=<n>        — look-back window for synthesizer (default 7)
#   IMPROVE_AUTO_PUSH=1   — auto-push branch + open draft PR (improve)
#
# Behaviour:
#   Prefers `docker compose exec` so it piggybacks the running listen container.
#   Falls back to `docker compose run --rm` if the container is stopped/restarting.
set -euo pipefail

TASK="${1:?usage: $0 <task>}"
export PATH="$HOME/.orbstack/bin:/opt/homebrew/bin:/usr/bin:/bin"

cd /Users/nathan_mini/claude/nathan_harness/projects/personal_agent/Coding_loop

# Propagate only the optional env vars that are actually set.
EXTRA_ENV=()
[[ -n "${PROJECT_SLUG:-}" ]]      && EXTRA_ENV+=(-e "PROJECT_SLUG=$PROJECT_SLUG")
[[ -n "${SINCE_DAYS:-}" ]]        && EXTRA_ENV+=(-e "SINCE_DAYS=$SINCE_DAYS")
[[ -n "${IMPROVE_AUTO_PUSH:-}" ]] && EXTRA_ENV+=(-e "IMPROVE_AUTO_PUSH=$IMPROVE_AUTO_PUSH")

# Hard wall-clock timeout: 10 min covers the longest legit heartbeat
# (project_work with a slow bridge call). If the container deadlocks or
# OrbStack is misbehaving, this guarantees launchd won't be blocked from
# firing the next interval.
run_with_timeout() {
    local seconds="$1"; shift
    if command -v gtimeout >/dev/null 2>&1; then
        gtimeout --kill-after=30s "$seconds" "$@"
    else
        # macOS portable: spawn child, kill it after $seconds.
        ( "$@" ) &
        local pid=$!
        ( sleep "$seconds" && kill -TERM "$pid" 2>/dev/null && sleep 30 && kill -KILL "$pid" 2>/dev/null ) &
        local watchdog=$!
        wait "$pid"
        local rc=$?
        kill "$watchdog" 2>/dev/null
        return $rc
    fi
}

run_with_timeout 600 docker compose exec -T \
    -e AGENT_MODE=heartbeat \
    -e AGENT_TASK="$TASK" \
    "${EXTRA_ENV[@]+"${EXTRA_ENV[@]}"}" \
    agent python -m agent.main \
  || run_with_timeout 600 docker compose run --rm \
    -e AGENT_MODE=heartbeat \
    -e AGENT_TASK="$TASK" \
    "${EXTRA_ENV[@]+"${EXTRA_ENV[@]}"}" \
    agent python -m agent.main
