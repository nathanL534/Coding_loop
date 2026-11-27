# Twilio Voice Integration — Design Document

> Status: **DESIGN / NON-FUNCTIONAL SCAFFOLD** — not wired into main.py, no live calls.
> Phase placement: **Phase 4.5** (see §6).

---

## 1. User Story

**Inbound (Nathan → agent):**
Nathan dials his Twilio number from his mobile. The agent greets him, listens to his question, transcribes it, and replies in natural speech. He hangs up when done.

**Outbound (agent → Nathan):**
The agent decides an event is urgent enough to interrupt Nathan — e.g. a deadline change, a budget threshold hit, or a task stall. It initiates an outbound call to Nathan's mobile, reads the message via TTS, and optionally waits for a DTMF keypress (1 = confirm/acknowledge, 2 = dismiss).

---

## 2. Architecture

The Twilio gateway lives **entirely on the host** — same trust zone as `telegram_gateway.py`. The container never receives Twilio credentials and never calls `api.twilio.com` directly.

```
+----------------------------------------------------------+
|  macOS host (TRUSTED)                                    |
|                                                          |
|   claude-bridge (FastAPI)                                |
|     ├─ /v1/inbox, /v1/complete, /v1/notify  (existing)  |
|     └─ /twilio/voice/*  (new — TwilioGateway router)    |
|           - holds account_sid + auth_token from toml     |
|           - validates Twilio request signature           |
|           - checks allowed_caller_ids allowlist          |
|           - pushes transcript to inbox queue             |
|           - calls budget.reserve() before outbound calls |
|           - checks kill switch on every request          |
|                                                          |
|   Public HTTPS endpoint (ngrok dev / Cloudflare Tunnel   |
|   or Fly.io prod) → forwards to bridge port              |
+---------------- loopback TCP ----------------------------+
                         |
+----------------------------------------------------------+
|  Agent container (UNTRUSTED)                             |
|                                                          |
|   - Calls GET /v1/inbox (voice transcript arrives here,  |
|     tagged trust_level=untrusted, wrapped in             |
|     <untrusted source="twilio-call">)                    |
|   - Calls POST /v1/voice-call to initiate outbound call  |
|     (bridge does budget + optional approval check)        |
|   - Never sees Twilio credentials                        |
|   - Never calls api.twilio.com                           |
+----------------------------------------------------------+

                     Twilio Cloud
                     ┌──────────┐
  Nathan's phone ──► │  Twilio  │ ──► POST /twilio/voice/inbound (host)
                     │  (PSTN)  │ ◄── TwiML response (host)
                     └──────────┘
```

The gateway is implemented as a FastAPI `APIRouter` (in `claude-bridge/src/bridge/twilio_gateway.py`) mounted onto the existing bridge app. It is opt-in: when the `[twilio]` section is absent from `config.toml`, no routes are registered and the `twilio` SDK is never imported.

---

## 3. Two Flows

### 3a. Inbound Call — Nathan dials the Twilio number

```
1. Nathan's mobile dials the Twilio number.

2. Twilio sends POST /twilio/voice/inbound to the bridge's public URL.
   Fields: From (E.164), CallSid, CallStatus.

3. Bridge middleware: verify_twilio_signature(request, config)
   — validates HMAC-SHA1 of the request URL + POST body against auth_token.
   — 403 + TwiML <Hangup> on failure. Prevents spoofed webhook calls.

4. Kill switch check: kill_switch.check()
   — 200 + TwiML <Say>"Agent paused" + <Hangup> if active.

5. Caller-ID allowlist check: From in config.allowed_caller_ids
   — 200 + TwiML <Say>"Not authorised" + <Hangup> if not in list.
   — Note: E.164 from Twilio is reliable AFTER signature validation in step 3.

6. Generate inbox_token = secrets.token_urlsafe(24).
   Store CallSid → asyncio.Queue in gw_state.pending_voice (agent reply will land here).

7. Return TwiML <Gather input="speech" action="/twilio/voice/speech">
   <Say>Hi Nathan, what can I help you with?</Say>
   — Twilio collects the caller's speech and posts it to /twilio/voice/speech.

8. Twilio POSTs /twilio/voice/speech with SpeechResult (STT transcript) + CallSid.

9. Bridge repeats signature validation + kill-switch + allowlist checks (defence-in-depth).

10. Wrap transcript: text = f'<untrusted source="twilio-call">{SpeechResult}</untrusted>'
    Push InboxMessage(text=text, inbox_token=inbox_token, trust_level="untrusted")
    onto gw_state.inbox_queue.
    Register inbox_token in state.valid_inbox_tokens (same mechanism as Telegram).

11. Return TwiML <Say>"One moment while I think."</Say> <Pause length="2"/>
    then poll gw_state.pending_voice[CallSid] with asyncio.wait_for(timeout=55s).

12. Container picks up inbox message via GET /v1/inbox (long-poll).
    Container calls POST /v1/complete with the prompt and the inbox_token.
    Bridge validates inbox_token → marks request as user-initiated.
    Claude generates a reply. Bridge posts reply to state.valid_inbox_tokens.

13. Bridge writes reply text to gw_state.pending_voice[CallSid].

14. Step 11 unblocks. Bridge returns TwiML <Say>{reply}</Say> <Hangup/>.

15. Twilio reads the text aloud to Nathan and hangs up.
    POST /twilio/voice/status fires with CallStatus=completed, Duration=N.
    Bridge cleans up pending_voice[CallSid].
```

### 3b. Outbound Call — agent calls Nathan

```
1. Agent decides to call Nathan (e.g. urgent event, budget alert).
   Container calls POST /v1/voice-call with JSON:
     { "to_e164": "+1…", "text": "…message…", "reason": "…", "cost_estimate_usd": 0.10 }

2. Bridge endpoint /v1/voice-call:
   a. kill_switch.check() — 503 if active.
   b. Validate to_e164 is in config.twilio.allowed_caller_ids (we only call Nathan).
   c. If cost_estimate_usd > threshold (e.g. $0.50): call ApprovalQueue.request()
      — sends Telegram approval prompt; waits for /yes or /no from Nathan.
   d. await budget.reserve(cost_estimate_usd).
   e. Build TwiML: <Say>{text}</Say>
      <Gather numDigits="1" action="/twilio/voice/status">
        <Say>Press 1 to acknowledge.</Say>
      </Gather>
      <Hangup/>

3. Bridge calls Twilio REST API (host-only):
     client.calls.create(
         twiml=twiml,
         to=to_e164,
         from_=config.phone_number_e164,
         status_callback="/twilio/voice/status",
     )
   Returns CallSid.

4. Twilio dials Nathan's mobile. Nathan answers.

5. Twilio fetches TwiML from bridge (or uses inline TwiML from step 3).
   <Say> reads the message aloud.
   <Gather> waits for DTMF keypress.

6. Nathan presses 1 (acknowledge) or 2 (dismiss) or hangs up.
   Twilio posts DTMF result to /twilio/voice/status.

7. Bridge receives status callback:
   a. await budget.settle(reserved=cost_estimate_usd, actual=actual_cost)
      — actual = Duration * per_minute_rate + per_call_fee.
   b. Write audit log entry.
   c. If agent is waiting on a reply (future feature): push DTMF digit to result queue.

8. Bridge returns 200 {"ok": true} with CallSid to container (step 2 response).
```

---

## 4. Security Review

For each of the 15 invariants in `docs/SECURITY.md`:

| # | Invariant | Verdict | Notes |
|---|-----------|---------|-------|
| 1 | OAuth tokens never leave the host | **PRESERVES** | Twilio gateway is host-only; container never involved in OAuth. |
| 2 | Every Claude call passes through bridge policy | **PRESERVES** | Voice transcript enters /v1/inbox → /v1/complete path; same policy enforcement as Telegram. |
| 3 | Budget enforced by bridge | **PRESERVES** | `budget.reserve()` called before outbound origination. Inbound calls don't originate from bridge, but any Claude completions triggered by them go through reserve-then-settle. |
| 4 | Kill switch lives on host | **PRESERVES** | Kill switch checked in `voice_inbound`, `voice_speech`, and `originate_outbound_call` before any action. |
| 5 | Safety files read-only to container | **PRESERVES** | No change to mount config. |
| 6 | Telegram bot token lives on host | **PRESERVES** | Twilio auth token is also host-only, in `[twilio]` section of `config.toml`. |
| 7 | Audit log append-only, fsynced | **PRESERVES** | Voice call events must be written to AuditLog. (TODO in full implementation: add `audit.write()` calls for call-started, call-completed, transcript-received.) |
| 8 | Protected diffs require human approval | **PRESERVES** | `twilio_gateway.py` is NOT in the protected-files list. Router not wired into `main.py` (protected). |
| 9 | Manifest verified on startup and every /v1/complete | **PRESERVES** | No changes to manifest or protected files. |
| 10 | Autonomy decided by bridge via inbox_token | **PRESERVES** | Inbound call path issues an `inbox_token` exactly as the Telegram path does. Container must echo it back on `/v1/complete`. |
| 11 | Container system prompt is untrusted data | **PRESERVES WITH MITIGATION** | Voice transcript is wrapped in `<untrusted source="twilio-call">…</untrusted>` and set `trust_level="untrusted"`. Never inlined into system prompt directly. This is the most important invariant to enforce — see prompt injection note below. |
| 12 | Tool allowlist enforced | **PRESERVES** | Tool allowlist logic unchanged; voice adds no new tools. |
| 13 | FTS5 queries phrase-quoted | **PRESERVES** | If transcript content ends up in memory, it enters via the normal untrusted write path. |
| 14 | Research fetches re-check domain allowlist | **PRESERVES** | No change to research fetch logic. |
| 15 | Approval flow wired end-to-end | **PRESERVES** | High-cost outbound calls use `ApprovalQueue` (see §3b step 2c). |

**Special attention items:**

**Caller-ID allowlist + Twilio request signature (invariant 11 / spoofing):**
The Twilio `From` field in a webhook POST is *populated by Twilio*, but an attacker can send a crafted POST to the webhook URL claiming any `From` number. The only defense is HMAC-SHA1 request signature validation using the auth token (Twilio docs: `RequestValidator`). This MUST be implemented before the gateway goes live. The `verify_twilio_signature()` stub in `twilio_gateway.py` raises `NotImplementedError` as a hard blocker. Do not remove that guard until the real validator is in place.

**Prompt injection via voice transcript (invariant 11):**
Twilio STT output is attacker-controlled content — anyone who can make a phone call (or spoof a webhook if signature validation is missing) can inject arbitrary text. The transcript MUST be wrapped in `<untrusted source="twilio-call">…</untrusted>` before being pushed to the inbox queue. The bridge sets `trust_level="untrusted"` on the `InboxMessage`. The agent loop must never concatenate untrusted content into the system prompt. This is identical to the existing prompt-injection defense for scraped web content.

**Budget — per-call cost (invariant 3):**
Twilio charges ~$0.0085/min (inbound) + ~$0.013/min (outbound) + $0.004/call (TTS) + ~$0.01/STT transaction. The conservative budget estimate in `twilio_gateway.py` is $0.10/call. `budget.reserve()` is called before `originate_outbound_call` proceeds; inbound calls don't have a direct cost but the resulting Claude completions are reserved as normal.

**Auth token storage:**
Twilio `account_sid` + `auth_token` live in `config.toml` under `[twilio]`, never in the container, never in environment variables exported to the container, never in any mounted file.

**Kill switch (invariant 4):**
`kill_switch.check()` is the first statement in both `voice_inbound` and `originate_outbound_call`. A paused bridge returns a TwiML `<Say>` hangup on inbound and raises `KillSwitchActive` (→ HTTP 503) on outbound.

**Egress (container never reaches Twilio directly):**
The container's egress firewall does not include `api.twilio.com`. All Twilio REST calls originate from the bridge on the host. The container posts to `/v1/voice-call` on the bridge; the bridge translates that into a Twilio REST API call.

---

## 5. Prerequisites Checklist

Things Nathan must provide before the gateway can go live:

```bash
# 1. Twilio account
#    Sign up at https://console.twilio.com
#    Note your Account SID (starts with "AC") and Auth Token.

# 2. Purchase a phone number with Voice capabilities
#    In Twilio Console: Phone Numbers → Manage → Buy a Number
#    Choose a local number with "Voice" enabled.
#    Note the E.164 number (e.g. +14155551234).

# 3. Set Voice webhook URL on the number
#    Phone Numbers → Manage → Active Numbers → click your number
#    Voice & Fax → "A Call Comes In" → Webhook → HTTP POST
#    URL: https://<your-domain>/twilio/voice/inbound

# 4. Set up a public HTTPS URL pointing at the bridge

# Option A — Dev (ngrok):
brew install ngrok
ngrok config add-authtoken <your-ngrok-token>
ngrok http 8000   # bridge must be listening on port 8000

# Option B — Prod (Cloudflare Tunnel, no open port):
brew install cloudflared
cloudflared tunnel login
cloudflared tunnel create coding-loop
cloudflared tunnel route dns coding-loop <subdomain>.yourdomain.com
# then run: cloudflared tunnel --url http://localhost:8000 run coding-loop

# Option C — Prod (Fly.io proxy):
# Deploy a minimal Fly.io app that forwards HTTPS to your bridge via WireGuard.
# See: https://fly.io/docs/reference/private-networking/

# 5. Fill in config.toml [twilio] section (see config.example.toml)
#    Uncomment the [twilio] block and fill in the four values.

# 6. Install the voice extra
pip install 'claude-bridge[voice]'
# or: uv add twilio pydantic-extra-types

# 7. Wire the router into main.py (one-line change — see twilio_gateway.py header comment)
#    This requires human review since main.py is a protected file per CLAUDE.md.

# 8. Implement verify_twilio_signature() in twilio_gateway.py
#    See the TODO comment in that function. Required before any production traffic.

# 9. Smoke test (inbound)
twilio phone-numbers:update <your-number> \
  --voice-url https://<your-domain>/twilio/voice/inbound
# Call the number from your allowlisted mobile. Expect: greeting + speech gather.

# 10. Smoke test (outbound) — once stub is implemented
curl -X POST http://localhost:<bridge-port>/v1/voice-call \
  -H "Content-Type: application/json" \
  -d '{"to_e164": "+1YOUR_MOBILE", "text": "Test call from agent.", "reason": "smoke test", "cost_estimate_usd": 0.10}'
```

---

## 6. Phase Mapping

This integration is proposed as **Phase 4.5** — slotted between Phase 4 (inbox/email/calendar) and Phase 5 (evolver/self-edit).

**Argument for Phase 4.5:**
- Phase 4 establishes the agent's ability to handle multi-channel communication (Gmail, Calendar, Telegram). Voice is a natural extension of the same communication layer — it reuses the exact same `/v1/inbox` + `/v1/notify` + `ApprovalQueue` machinery.
- Voice adds *no new autonomous capabilities* — the agent still only acts on user-initiated messages with `inbox_token` validation. It is strictly an input/output channel upgrade.
- Placing it at Phase 4.5 means it can be tested before Phase 5 introduces self-editing, keeping the attack surface smaller during the most sensitive transition.
- Phase 6 (browser automation) introduces higher-risk agentic actions. Having a voice channel active before Phase 6 gives Nathan an out-of-band way to issue emergency commands (including triggering the kill switch via voice if Telegram is unavailable).

**Argument against Phase 6:**
- The egress surface (public webhook URL) is non-trivial. Placing it at Phase 6 would couple a new ingress surface to browser automation, making the security boundary harder to reason about. Better to isolate it earlier.

**Exit criteria for Phase 4.5:**
- [ ] `verify_twilio_signature()` fully implemented and tested with a real Twilio request.
- [ ] Inbound call smoke test: speech transcript appears in `/v1/inbox`, Claude responds, TTS plays back in the call.
- [ ] Outbound call smoke test: bridge originates call, TTS reads message, DTMF keypress logged.
- [ ] Budget settled correctly after call completion (verified via `/v1/budget`).
- [ ] Kill switch test: `touch ~/.claude-bridge/pause`, dial number, call hangs up immediately.
- [ ] Audit log entries for call-started, transcript-received, call-completed.
- [ ] All existing bridge tests still pass.

---

## 7. Cost Model

Twilio pricing (US numbers, 2025 approximate):

| Item | Rate |
|------|------|
| Inbound voice call | $0.0085 / min |
| Outbound voice call | $0.013 / min |
| Programmable voice (TTS, Polly Joanna) | $0.000400 / 100 chars ≈ $0.004 / call |
| Speech Recognition (STT) | $0.01 / 15-second chunk |
| Phone number rental | $1.15 / month |

**Rough monthly estimates:**

| Scenario | Calls/month | Avg minutes | Monthly cost |
|----------|-------------|-------------|--------------|
| Light (check-ins only) | 15 | 2 min avg | ~$1.50 + $1.15 rental = **~$2.65** |
| Moderate | 60 | 3 min avg | ~$6.00 + $1.15 = **~$7.15** |
| Heavy | 200 | 4 min avg | ~$20.00 + $1.15 = **~$21.15** |

(Claude completions triggered by voice messages are charged against the existing daily budget cap — not Twilio's bill. At $0.05/completion estimate, 200 calls adds ~$10/month to Claude spend.)

**Budget reservation:** The bridge reserves `$0.10` per call (conservative). Unused portion is refunded on settle. Actual per-minute billing is reconciled against the Twilio status callback's `Duration` field.

---

## 8. File Inventory

| File | Purpose |
|------|---------|
| `claude-bridge/src/bridge/twilio_gateway.py` | Non-functional scaffold: TwilioConfig, load_twilio_config, build_twilio_router, originate_outbound_call stubs |
| `claude-bridge/tests/test_twilio_gateway.py` | 3 unit tests covering feature-flag off, config parse, stub contract |
| `claude-bridge/config.example.toml` | Appended commented-out `[twilio]` section |
| `claude-bridge/pyproject.toml` | Added `[project.optional-dependencies] voice` section |
| `docs/TWILIO.md` | This document |

**To-do before going live (in order):**
1. Implement `verify_twilio_signature()` — mandatory, blocks all inbound traffic without it.
2. Wire router into `main.py` (one-line, requires human review per protected-file policy).
3. Add `audit.write()` calls in `voice_inbound`, `voice_speech`, `voice_status`.
4. Implement the `originate_outbound_call` body (Twilio REST client + budget settle).
5. Add the container-side `/v1/voice-call` endpoint to `main.py` (protected file — human review).
6. Integration test with a real Twilio trial account in dev tunnel before prod.

---

## 9. Voice tuning

### Default voice: `Polly.Ruth-Generative`

**Why Ruth-Generative:** Amazon Polly Generative voices are Twilio's highest-quality TTS tier — they apply a generative model on top of the Neural voice, producing natural prosody, breath-like pauses, and far less robotic affect than standard Neural (e.g. `Polly.Joanna-Neural`). Ruth is a warm, clear US English female voice. The Generative tier is available on Twilio without any special enablement; it is billed at the same rate as Neural voices.

The constant `_VOICE` in `twilio_gateway.py` is the single source of truth. Every `<Say>` in the module references it.

**Alternative voices to try (swap one line):**
```python
# _VOICE = "Polly.Matthew-Generative"   # US male Generative — equally natural
# _VOICE = "Google.en-US-Journey-O"     # Google Journey — highly conversational, slightly different latency profile
```

### Default speechTimeout: `3` seconds

**Why 3 s:** Twilio's `speechTimeout="auto"` uses an energy-based end-of-utterance heuristic that fires on silences as short as 0.5–1 s. This causes premature cut-off mid-sentence when the user pauses to think. Setting an explicit `3` gives a comfortable pause budget without making the call feel unresponsive. `timeout="10"` (initial-speech timeout) is set alongside it so the Gather does not hang indefinitely if the user stays silent.

The constants `_SPEECH_TIMEOUT_SECONDS` and `_SPEECH_START_TIMEOUT` in `twilio_gateway.py` are referenced by both `_gather_twiml` and `_reply_and_continue_twiml`.

### Upgrade path: ConversationRelay (v2)

For true barge-in (user interrupts the agent mid-sentence) and lower STT latency, Twilio's `<ConversationRelay>` replaces the `<Gather>` webhook loop with a persistent WebSocket session. The prior research in `docs/open-conversation-research.md` covers this in detail. ConversationRelay requires a different TwiML structure and a WebSocket server on the bridge — it is a meaningful architectural change, not a drop-in swap. Plan for Phase 5+ when the interactive quality of the voice channel justifies the complexity.

---

## 10. Media Streams + Whisper Pipeline (opt-in)

> Status: **IMPLEMENTED** (Phase 4.5 extension). Off by default.

A Pipecat-based real-time voice pipeline that delivers natural barge-in using
Silero VAD and routes every LLM call through the claude-bridge.

### Architecture

```
[Nathan's phone] ──PSTN──► [Twilio Voice]
                                │ Twilio Media Streams WebSocket (raw μ-law 8kHz)
                                ▼ wss://<tunnel>/twilio/voice/mediastream
                    [FastAPIWebsocketTransport]  ← pipecat transport
                                │ PCM audio frames
                                ▼
                    [SileroVADAnalyzer]           ← barge-in detection
                                │
                                ▼
                    [OpenAISTTService]            ← Whisper whisper-1 via API
                                │ TranscriptionFrame
                                ▼
                    [BridgeLLMService]            ← unix socket → /v1/complete
                                │   POST /tmp/claude-bridge.sock/v1/complete
                                ▼
                    [claude-bridge]               ← budget + audit + kill-switch
                                │
                                ▼
                    [Claude API (via claude CLI)]
                                │ text response
                                ▼
                    [OpenAITTSService]            ← OpenAI TTS (voice=nova)
                                │ audio frames
                                ▼
                    [FastAPIWebsocketTransport output] → Twilio → Nathan's phone
```

### How to enable

1. Install the voice deps (once):
   ```bash
   cd Coding_loop/claude-bridge
   uv sync --extra voice
   ```

2. Flip the mode in `Coding_loop/.env`:
   ```
   TWILIO_VOICE_MODE=mediastream
   ```

3. Restart the bridge:
   ```bash
   launchctl stop com.nathan.claude-bridge
   launchctl start com.nathan.claude-bridge
   ```

The `/twilio/voice/mediastream` WebSocket endpoint is now live.
The Twilio webhook (`POST /twilio/voice/inbound`) automatically returns
`<Connect><Stream>` TwiML instead of `<Gather>`.

### How to roll back

Set `TWILIO_VOICE_MODE=gather` in `.env` and restart. The original `<Gather>`
flow resumes. No code changes required.

### Cost estimate per minute

| Component | Rate | Per minute |
|-----------|------|-----------|
| Twilio inbound voice | $0.0085/min | $0.0085 |
| Twilio Media Streams | $0.0040/min | $0.0040 |
| OpenAI Whisper STT | $0.006/min | $0.0060 |
| OpenAI TTS (alloy/nova) | ~$0.015/1K chars | ~$0.0150 (≈1000 chars/min) |
| Claude Sonnet (via bridge) | ~4 turns/min | ~$0.016 |
| **Total** | | **~$0.044/min** |
| 5-minute call | | ~$0.22 |
| 10-minute call | | ~$0.44 |

Monthly (30 min/month light use): ~$1.32 + $1.15 (number) = ~**$2.50/month**.

### Files added

| File | Purpose |
|------|---------|
| `src/bridge/voice/__init__.py` | Package marker |
| `src/bridge/voice/bridge_llm_service.py` | `BridgeLLMService` — Pipecat `LLMService` subclass that POSTs to the bridge unix socket |
| `src/bridge/voice/pipeline.py` | Factory: wires Silero+Whisper+BridgeLLM+OpenAITTS into a `Pipeline` + `PipelineTask` |
| `src/bridge/voice/websocket_handler.py` | FastAPI WebSocket handler; spins up a pipeline per call, tears down cleanly |
| `tests/test_bridge_llm_service.py` | 6 unit tests for the bridge adapter (mocked httpx) |
| `tests/test_voice_websocket.py` | 10 smoke tests for handler, router, TwiML helpers, voice-mode flag |

### Known gaps (v2 work)

1. **No concurrent-call isolation** — multiple simultaneous callers share the
   same asyncio event loop. Works fine for personal use (one caller at a time)
   but not scalable. Fix: spawn a separate asyncio task per connection (already
   implicit in FastAPI WebSocket routing, but pipeline state is not scoped).

2. **No streaming bridge response** — `BridgeLLMService` awaits the full
   response before emitting `LLMTextFrame`. TTS starts after the full reply
   arrives (~500ms–2s dead air). Fix: add a streaming `/v1/complete/stream`
   endpoint to the bridge.

3. **No Twilio buffer flush on barge-in** — when the user interrupts, Silero
   sends an `InterruptionFrame` but Twilio's Media Streams has ~100–300ms of
   audio buffered. The user will hear a brief clip of the previous response.
   Fix: send `{"event": "clear", "streamSid": sid}` on `InterruptionFrame`.

4. **No filler phrase on long bridge calls** — if Claude takes >1s, the caller
   hears silence. Fix: emit "let me check..." via TTS after 800ms if no response
   yet (requires a background timeout task in `BridgeLLMService`).

5. **No session GC on mediastream path** — the Gather path's `voice_status`
   handler already GCs `voice-<CallSid>` sessions. The mediastream path's
   pipeline teardown does NOT call `session_store.delete`. Fix: add a cleanup
   call in the `on_client_disconnected` handler in `websocket_handler.py`.
