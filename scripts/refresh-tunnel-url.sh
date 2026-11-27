#!/usr/bin/env bash
# refresh-tunnel-url.sh
# Re-parses the cloudflared log for the current TryCloudflare URL and updates
# TWILIO_WEBHOOK_BASE in Coding_loop/.env. Run this after any tunnel restart.

set -euo pipefail

LOG_FILE="${HOME}/Library/Logs/cloudflared.err.log"
ENV_FILE="$(cd "$(dirname "$0")/.." && pwd)/.env"

# Extract the most recently printed TryCloudflare URL from the log
NEW_URL=$(grep -oE 'https://[a-z0-9-]+\.trycloudflare\.com' "$LOG_FILE" 2>/dev/null | tail -1)

if [[ -z "$NEW_URL" ]]; then
    echo "ERROR: No TryCloudflare URL found in $LOG_FILE" >&2
    echo "       Is cloudflared running? Check: launchctl list | grep cloudflared" >&2
    exit 1
fi

# Update or append TWILIO_WEBHOOK_BASE in .env
if grep -q '^TWILIO_WEBHOOK_BASE=' "$ENV_FILE"; then
    # In-place replacement (macOS sed requires '' for backup extension)
    sed -i '' "s|^TWILIO_WEBHOOK_BASE=.*|TWILIO_WEBHOOK_BASE=${NEW_URL}|" "$ENV_FILE"
else
    echo "TWILIO_WEBHOOK_BASE=${NEW_URL}" >> "$ENV_FILE"
fi

echo "Updated TWILIO_WEBHOOK_BASE in .env"
echo ""
echo "New tunnel URL: ${NEW_URL}"
echo ""
echo "Paste these into Twilio console (https://console.twilio.com):"
echo "  Voice webhook (POST): ${NEW_URL}/twilio/voice/inbound"
echo "  Status callback (POST): ${NEW_URL}/twilio/voice/status"
