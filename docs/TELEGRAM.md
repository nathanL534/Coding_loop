# Telegram Gateway

The Telegram gateway gives you a private chat interface to the agent running
inside the container.  The bot token lives exclusively on the macOS host
inside the bridge process — it is never mounted into the container.

## What it does

| Direction | Path | Description |
|-----------|------|-------------|
| Inbound (user → agent) | Telegram → bridge `/v1/inbox` → container long-poll | Your messages land in an in-memory queue the container drains via `GET /v1/inbox`. Each message gets a single-use `inbox_token` the container echoes back on `/v1/complete` to prove user-initiation (unlocks higher budget caps). |
| Outbound (agent → user) | container `POST /v1/notify` → bridge → Telegram | The container calls `/v1/notify` with plain text; the bridge forwards it to your Telegram chat. The container never holds your chat ID or bot token. |
| Approval round-trips | `/v1/approve-required` → Telegram push → `/yes /no <id>` | High-cost or risky actions are held until you reply `/yes <id>` or `/no <id>` in Telegram. |

### Bot commands

| Command | Effect |
|---------|--------|
| `/start` | Confirm the bridge is online |
| `/pause` | Activate kill switch — bridge refuses all requests |
| `/resume` | Clear kill switch |
| `/budget` | Show today's spend vs caps |
| `/yes <id>` | Approve a pending action |
| `/no <id>` | Deny a pending action |

## Security properties

**Allowed-user enforcement.** Every incoming Telegram update is checked
against `telegram.allowed_user_id`.  Non-matching updates are silently
dropped and logged — no error is sent back to the sender (avoids oracle).

**Prompt injection containment.** Inbound messages travel through the
`inbox_token` scheme: the bridge issues a fresh random token per message and
records it in `state.valid_inbox_tokens`.  The container must echo the token
back on `/v1/complete`.  Without a valid token the request is treated as
autonomous (lower budget, tighter policy).  The token is single-use so a
prompt inside a Telegram message cannot trigger multiple expensive calls.

**Bot token stays on the host.** The token is read from `config.toml` which
is host-side only and never bind-mounted into the Docker container.  If the
container is compromised, the attacker cannot impersonate the bot.

**Headless fallback.** If `config.toml` still contains the placeholder token
(`PASTE_BOT_TOKEN_HERE`) or `allowed_user_id = 0`, `bridge.runtime` starts
without Telegram.  `/v1/notify` and `/v1/inbox` return `503` until real
credentials are provided.  This keeps dev/CI working without a real bot.

## Setup checklist

### 1. Create your bot (one-time)

1. Open Telegram and DM `@BotFather`.
2. Send `/newbot` and follow the prompts.
3. Copy the **bot token** (format: `1234567890:ABCdefGHIjklMNOpqrSTUVwxyz`).

### 2. Get your Telegram user ID (one-time)

1. DM `@userinfobot` and send any message.
2. Copy the numeric **Id** it replies with (e.g. `987654321`).

### 3. Fill in config.toml

```toml
[telegram]
bot_token      = "1234567890:ABCdefGHIjklMNOpqrSTUVwxyz"
allowed_user_id = 987654321
mode           = "polling"
```

### 4. Swap the running launchd service

```bash
# Unload the headless bridge
launchctl unload ~/Library/LaunchAgents/com.nathan.claude-bridge.plist

# Copy the Telegram plist into LaunchAgents
cp /Users/nathan_mini/claude/nathan_harness/projects/personal_agent/Coding_loop/claude-bridge/launchd/com.nathan.claude-bridge-telegram.plist \
   ~/Library/LaunchAgents/

# Load the Telegram-wired bridge
launchctl load ~/Library/LaunchAgents/com.nathan.claude-bridge-telegram.plist
```

## Exact commands (once you have credentials)

```bash
# 1. Edit config.toml with your bot token + user ID
nano /Users/nathan_mini/claude/nathan_harness/projects/personal_agent/Coding_loop/claude-bridge/config.toml

# 2. Swap the launchd service
launchctl unload ~/Library/LaunchAgents/com.nathan.claude-bridge.plist
cp /Users/nathan_mini/claude/nathan_harness/projects/personal_agent/Coding_loop/claude-bridge/launchd/com.nathan.claude-bridge-telegram.plist \
   ~/Library/LaunchAgents/
launchctl load ~/Library/LaunchAgents/com.nathan.claude-bridge-telegram.plist

# 3. Confirm bridge is up
curl --unix-socket /tmp/claude-bridge.sock http://localhost/v1/health
```

## Verifying end-to-end

### Check the bridge started cleanly

```bash
tail -f ~/Library/Logs/claude-bridge.err.log
# Expect: "TelegramGateway attached (allowed_user_id=...)"
```

### Send a message and confirm it enters the inbox queue

1. Open Telegram and send `hello` to your bot.
2. On the host, drain the inbox:

```bash
curl --unix-socket /tmp/claude-bridge.sock \
  'http://localhost/v1/inbox?timeout=5'
```

Expected response:

```json
{
  "msg": {
    "chat_id": 987654321,
    "user_id": 987654321,
    "text": "hello",
    "ts": 1714000000.0,
    "inbox_token": "some-random-token"
  }
}
```

### Send an outbound notification

```bash
curl --unix-socket /tmp/claude-bridge.sock \
  -X POST http://localhost/v1/notify \
  -H 'Content-Type: application/json' \
  -d '{"text": "bridge is alive"}'
```

You should receive a `bridge is alive` message in Telegram within a second.

## Troubleshooting

| Symptom | Likely cause |
|---------|-------------|
| `/v1/inbox` returns `503` | Telegram not attached — check logs for "headless mode" warning |
| Bot never responds | `allowed_user_id` mismatch — check logs for "dropped update" |
| Service crashes on load | Bad bot token format — verify in `config.toml` |
| Two bridge processes conflict | Old headless plist still loaded — run the `launchctl unload` step |
