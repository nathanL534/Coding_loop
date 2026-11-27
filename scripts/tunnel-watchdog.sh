#!/usr/bin/env bash
# tunnel-watchdog.sh
# Health-checks the current TryCloudflare tunnel URL. If unreachable, rotates
# the tunnel: kickstart cloudflared → wait for new URL → update .env →
# re-point Twilio webhooks → restart bridge.
#
# Idempotent + cheap: skip-and-exit fast when the tunnel is healthy.
# Wired via launchd com.nathan.tunnel-watchdog (every 5 min).
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
ENV_FILE="${REPO_ROOT}/.env"
LOG_TAG="tunnel-watchdog"
LOG_DATE() { date -u +"%Y-%m-%dT%H:%M:%SZ"; }
log() { echo "$(LOG_DATE) ${LOG_TAG}: $*"; }

export PATH="$HOME/.orbstack/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"

# 1. Read current URL from .env
if [[ ! -f "$ENV_FILE" ]]; then
    log "ERROR: $ENV_FILE not found"
    exit 1
fi
CURRENT_URL=$(grep '^TWILIO_WEBHOOK_BASE=' "$ENV_FILE" | head -1 | cut -d= -f2-)

# 2. Health-check the tunnel. 8s timeout, 2s connect, accept any 2xx/3xx.
if [[ -n "$CURRENT_URL" ]] && curl -fsSL -m 8 --connect-timeout 4 \
        "${CURRENT_URL}/v1/health" >/dev/null 2>&1; then
    # Healthy. Quiet exit.
    exit 0
fi

log "tunnel unreachable at ${CURRENT_URL:-<unset>} — rotating"

# 3. Kickstart cloudflared. -k forces a stop+start.
launchctl kickstart -k "gui/$(id -u)/com.nathan.cloudflared" 2>&1 | sed "s/^/${LOG_TAG}: /" || true

# 4. Wait up to 30s for a new URL line in the cloudflared log AFTER we kicked it.
LOG_FILE="${HOME}/Library/Logs/cloudflared.err.log"
NEW_URL=""
for i in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15; do
    sleep 2
    # Last URL in the log = the freshest one
    CANDIDATE=$(grep -oE 'https://[a-z0-9-]+\.trycloudflare\.com' "$LOG_FILE" 2>/dev/null | tail -1)
    # Check it's reachable AND different from the dead one (avoid loop)
    if [[ -n "$CANDIDATE" && "$CANDIDATE" != "$CURRENT_URL" ]]; then
        if curl -fsSL -m 6 --connect-timeout 3 "${CANDIDATE}/v1/health" >/dev/null 2>&1; then
            NEW_URL="$CANDIDATE"
            break
        fi
    fi
done

if [[ -z "$NEW_URL" ]]; then
    log "ERROR: cloudflared did not yield a healthy new URL within 30s"
    exit 1
fi

log "new tunnel URL: $NEW_URL"

# 5. Update .env
sed -i '' "s|^TWILIO_WEBHOOK_BASE=.*|TWILIO_WEBHOOK_BASE=${NEW_URL}|" "$ENV_FILE"
log "updated TWILIO_WEBHOOK_BASE in .env"

# 6. Re-point Twilio webhooks via API
PYTHON_BIN="${REPO_ROOT}/claude-bridge/.venv/bin/python"
if [[ -x "$PYTHON_BIN" ]]; then
    if "$PYTHON_BIN" "${REPO_ROOT}/scripts/configure-twilio-webhooks.py" 2>&1 | sed "s/^/${LOG_TAG}: /"; then
        log "Twilio webhooks updated"
    else
        log "WARNING: configure-twilio-webhooks.py failed — Twilio still pointing at old URL"
    fi
else
    log "WARNING: claude-bridge venv not found at $PYTHON_BIN — skipping Twilio webhook update"
fi

# 7. Restart bridge so its in-memory TwilioConfig.public_webhook_base reflects new env
launchctl kickstart -k "gui/$(id -u)/com.nathan.claude-bridge" 2>&1 | sed "s/^/${LOG_TAG}: /" || true
log "bridge kickstarted; rotation complete"
