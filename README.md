# Coding Loop

A personal AI staff member that lives on a Mac Mini and is reachable via Telegram and a Twilio phone number. The untrusted agent container cannot access Claude, Keychain, or your Telegram credentials directly — every request is mediated by a host-side `claude-bridge` process that enforces budget, policy, rate-limiting, an audit log, and a kill switch. This makes the system safe to run autonomously without risking credential leakage or runaway spend.

## Status / Phases

| Phase | Description | Status |
|-------|-------------|--------|
| 1 | It can hear me and answer (Telegram + bridge + container) | ✅ ~90% done — tests green, Telegram live |
| 2 | It remembers me (SQLite memory L0–L4) | ⬜ Files written, not wired |
| 3 | It shows up on its own (heartbeat, morning/evening briefs) | ⬜ Not started |
| 4 | It handles inbox (Gmail + Calendar drafts) | ⬜ Not started |
| 4.5 | Voice gateway (Twilio inbound/outbound) | 🚧 Gather path functional; Media Streams + Whisper pipeline opt-in via `TWILIO_VOICE_MODE=mediastream` (see `docs/TWILIO.md §10`) |
| 5 | It learns (evolver self-edit proposals) | ⬜ Not started |
| 6 | It does web things (Playwright browser) | ⬜ Not started |
| 7 | Mostly autonomous (loosened allowlists, weekly metrics) | ⬜ Not started |

See `docs/PHASES.md` for exit criteria per phase.

Memory (`agent/src/agent/memory/{store,retrieval,bootstrap}.py`) is written but not wired — every Telegram/Twilio turn is currently stateless.

## Architecture at a glance

```
Your phone / Telegram
        |
        v
  macOS host (TRUSTED)
  +-----------------------------------------+
  | claude-bridge (launchd, FastAPI)         |
  |   - unix socket: /tmp/claude-bridge.sock |
  |   - TCP 127.0.0.1:7888  (socat, host)   |
  |   - TCP 0.0.0.0:7889    (socat, Docker) |
  |   - Telegram gateway (polling, host)     |
  |   - Twilio gateway stub (host)           |
  |   - budget / policy / audit / kill switch|
  |   - spawns `claude -p` subprocess        |
  +-----------------------------------------+
        |  host.docker.internal:7889
        v
  OrbStack Linux VM
  +------------------------------+
  | coding-loop-agent container  |
  |   BRIDGE_URL=http://         |
  |   host.docker.internal:7889  |
  |   read-only FS, non-root     |
  |   no Anthropic key, no creds |
  +------------------------------+
        |
  Cloudflare TryCloudflare tunnel
  (*.trycloudflare.com → 127.0.0.1:7889)
        |
  Twilio webhooks (voice inbound)
```

## Quick start (fresh Mac)

### Prerequisites

- Homebrew
- OrbStack (`brew install --cask orbstack`) — provides Docker daemon at `$HOME/.orbstack/bin/docker`
- Claude Code installed and logged in (OAuth → macOS Keychain)
- A Twilio account with a purchased phone number (Voice capability required)
- A Telegram bot token from @BotFather and your numeric Telegram user ID

### Clone and set up deps

```bash
git clone <your-private-remote> ~/Coding_loop
cd ~/Coding_loop

# Install Python deps for the bridge and the agent
cd claude-bridge && uv sync && cd ..
cd agent && uv sync && cd ..

# Install socat and cloudflared
brew install socat cloudflared
```

### Populate `.env`

Create `Coding_loop/.env` with the following keys (the bridge loads this at startup via `python-dotenv`):

```
OPENAI_API_KEY=sk-...          # optional — only needed if agent code calls OpenAI directly
TWILIO_ACCOUNT_SID=ACxxxxxxxx
TWILIO_AUTH_TOKEN=...
TWILIO_FROM_NUMBER=+1xxxxxxxxxx
TWILIO_TO_NUMBER=+1xxxxxxxxxx   # your mobile, for outbound calls
TWILIO_WEBHOOK_BASE=https://xxxx.trycloudflare.com
TUNNEL_URL_LOG_FILE=~/Library/Logs/cloudflared.err.log
```

**Telegram creds live in `config.toml`, not `.env`.** Copy the example and fill in:

```bash
cp claude-bridge/config.example.toml claude-bridge/config.toml
# Edit: telegram.bot_token, telegram.allowed_user_id
# Leave [twilio] section commented out — it is a non-functional scaffold
```

### Load launchd agents (4 plists)

The four plists are deployed to `~/Library/LaunchAgents/`. Edit each to fix absolute paths if needed.

| Plist label | Purpose | Source plist in repo |
|-------------|---------|----------------------|
| `com.nathan.claude-bridge` | Bridge process (`python -m bridge.runtime`) | `claude-bridge/launchd/com.nathan.claude-bridge-telegram.plist` |
| `com.nathan.claude-bridge-socat` | TCP 127.0.0.1:7888 → unix socket (host-only) | — |
| `com.nathan.claude-bridge-socat-docker` | TCP 0.0.0.0:7889 → unix socket (Docker-facing) | — |
| `com.nathan.cloudflared` | TryCloudflare tunnel 127.0.0.1:7889 → `*.trycloudflare.com` | — |

```bash
# Copy and load (adjust source paths to match your clone location)
cp claude-bridge/launchd/com.nathan.claude-bridge-telegram.plist \
   ~/Library/LaunchAgents/com.nathan.claude-bridge.plist
# Load the three socat + cloudflared plists the same way, then:
launchctl load ~/Library/LaunchAgents/com.nathan.claude-bridge.plist
launchctl load ~/Library/LaunchAgents/com.nathan.claude-bridge-socat.plist
launchctl load ~/Library/LaunchAgents/com.nathan.claude-bridge-socat-docker.plist
launchctl load ~/Library/LaunchAgents/com.nathan.cloudflared.plist
```

### Build and start the container

```bash
docker compose build && docker compose up -d
```

### Configure Twilio webhooks

After the tunnel is up (run `scripts/refresh-tunnel-url.sh` to pull the current URL into `.env`):

```bash
python scripts/configure-twilio-webhooks.py
# Preview only: python scripts/configure-twilio-webhooks.py --dry-run
```

### Smoke test

- Send a message to your Telegram bot. Expect a Claude reply within a few seconds.
- Check the bridge health endpoint: `curl --unix-socket /tmp/claude-bridge.sock http://bridge/v1/health`

## Daily operations

| What | Command |
|------|---------|
| Bridge status | `launchctl list \| grep claude-bridge` |
| Bridge health | `curl --unix-socket /tmp/claude-bridge.sock http://bridge/v1/health` |
| Bridge logs | `tail -f ~/Library/Logs/claude-bridge.out.log` |
| Audit log | `tail -f ~/.claude-bridge/audit.log` |
| Budget remaining | `curl --unix-socket /tmp/claude-bridge.sock http://bridge/v1/budget` |
| Container logs | `docker logs -f coding-loop-agent` |
| **Pause everything** | `touch ~/.claude-bridge/pause` (or send `/pause` in Telegram) |
| **Resume** | `rm ~/.claude-bridge/pause` (or send `/resume` in Telegram) |
| Refresh tunnel URL | `./scripts/refresh-tunnel-url.sh` — rewrites `TWILIO_WEBHOOK_BASE` in `.env` |
| Re-apply Twilio webhooks | `python scripts/configure-twilio-webhooks.py` |
| Rebuild container | `docker compose build && docker compose up -d` |
| Restart bridge | `launchctl kickstart -k gui/$(id -u)/com.nathan.claude-bridge` |
| Update manifest after approved safety edit | `cd claude-bridge && uv run python -m bridge.manifest generate $(pwd)/..` |

## Known limitations (v1)

- **No memory across turns.** Memory module files exist but are not wired into the agent loop. Every Telegram or Twilio turn starts without context from previous turns.
- **Twilio voice is a non-functional scaffold.** `twilio_gateway.py` exists and the router is defined, but `verify_twilio_signature()` raises `NotImplementedError` and the router is not mounted in `main.py`. Voice calls will not work until Phase 4.5 implementation is complete.
- **Twilio trial preamble.** The Twilio trial account adds an audio disclaimer to every call. It disappears once the account is upgraded to a paid plan.
- **Ephemeral tunnel URL.** TryCloudflare assigns a random `*.trycloudflare.com` URL. It changes on every tunnel restart (including Mac reboots). Run `scripts/refresh-tunnel-url.sh` and then `scripts/configure-twilio-webhooks.py` after any restart to re-sync.
- **OrbStack bridge network limitation.** Docker Compose uses a bridge network (not `internal: true`) because OrbStack does not support `internal` networks with `host.docker.internal` routing. The container has internet egress. Key mitigants: no Anthropic API key or Telegram token in the container; bridge policy/budget enforced on all calls.
- **Port 7889 is LAN-reachable.** The socat Docker-facing listener binds to `0.0.0.0:7889`. A `pf` firewall anchor restricting 7889 to loopback has not been applied yet. See `docs/bridge-tcp-security-review.md` for the mitigation plan.
- **`com.nathan.claude-bridge-telegram.plist`** exists in the repo but is not deployed separately — the running bridge plist (`com.nathan.claude-bridge`) is already configured to run `bridge.runtime` (which wires Telegram). Do not load both simultaneously.

## Where things live

```
Coding_loop/
├── README.md
├── CLAUDE.md                  # Bridge-specific Claude guidelines
├── .env                       # Twilio keys, OpenAI key (gitignored)
├── docker-compose.yml
├── Dockerfile
├── safety/                    # PROTECTED — kill switch, allowlists, manifest
│   ├── allowlist.yaml
│   ├── budget.yaml
│   ├── goals.md
│   ├── manifest.sha256
│   └── protected-files.txt
├── claude-bridge/             # Host-side bridge (launchd, FastAPI, Python)
│   ├── config.toml            # Telegram creds, budget overrides (gitignored)
│   ├── config.example.toml
│   ├── launchd/               # Launchd plist templates
│   └── src/bridge/
│       ├── runtime.py         # Launchd entry point — wires Telegram + starts uvicorn
│       ├── main.py            # PROTECTED — FastAPI app, core routes
│       ├── budget.py          # PROTECTED
│       ├── policy.py          # PROTECTED
│       ├── audit.py           # PROTECTED
│       ├── approval.py        # PROTECTED
│       ├── manifest.py        # PROTECTED
│       ├── evolver_gate.py    # PROTECTED
│       ├── telegram_gateway.py
│       └── twilio_gateway.py  # Scaffold only — not wired
├── agent/                     # Container-side agent (Docker, Python)
│   └── src/agent/
│       ├── bridge_client.py
│       ├── memory/            # Written, not wired
│       └── skills/
├── scripts/
│   ├── configure-twilio-webhooks.py
│   ├── refresh-tunnel-url.sh
│   ├── heartbeat.sh
│   ├── kill.sh
│   ├── setup-macos.sh
│   └── test-all.sh
├── docs/                      # Reference docs (see Links below)
└── reference/voice/           # Reference implementations (not used in prod)
```

## Links

| Doc | What it covers |
|-----|---------------|
| `docs/ARCHITECTURE.md` | Trust boundary diagram, memory layer design (L0–L4), phase overview |
| `docs/SECURITY.md` | 15 invariants, trust zones, prompt-injection defense, kill-switch mechanics |
| `docs/PHASES.md` | Exit criteria and checklist for each phase |
| `docs/OPERATIONS.md` | Full install steps, everyday commands, upgrade procedure, failure modes |
| `docs/TELEGRAM.md` | Telegram gateway setup, bot commands, security properties, verification steps |
| `docs/TWILIO.md` | Twilio voice design (non-functional scaffold), security analysis, cost model, Phase 4.5 exit criteria |
| `docs/bridge-tcp-security-review.md` | Analysis of the TCP socket exposure (port 7889), threat model, pf mitigation |
| `docs/gateway-coexistence-review.md` | Review of running Telegram and Twilio gateways simultaneously |
| `docs/voice-integration-research.md` | Research into voice integration approaches (Pipecat, Twilio ConversationRelay, etc.) |
| `docs/open-conversation-research.md` | Research on open-ended conversational agent patterns |
| `docs/workflow-audit.md` | Audit of the end-to-end request/response workflow |
| `docs/twilio-readiness.md` | Pre-go-live checklist for Twilio voice |
