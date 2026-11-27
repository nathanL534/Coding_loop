# Voice Integration Research
**Date:** 2026-04-22  
**Author:** Research agent (Sonnet 4.6)  
**Scope:** Phone-call voice conversations with Nathan's personal AI agent (Coding_loop)

---

## 1. Plain-English Answer: Can ChatGPT Voice Call You?

**No.** ChatGPT's consumer voice mode (the one in the ChatGPT mobile app) is a closed, user-initiated feature. It cannot originate phone calls, and it routes everything through OpenAI's consumer product — no API access, no bridge integration, no audit trail, no budget enforcement.

**But YES**, the *underlying technology* — OpenAI's **Realtime API** (`gpt-4o-realtime` / `gpt-realtime`) — is available as a developer API and can be composed with Twilio to handle the phone network side. Critically, the Realtime API can be used in **transcription-only mode** (no LLM response generation), so it acts purely as a voice I/O layer while all reasoning happens separately — in Nathan's case, through the `claude-bridge`.

There is also a cleaner path: **Twilio ConversationRelay**, which does STT and TTS entirely inside Twilio's infrastructure and sends plain text to your server over WebSocket. Your server just calls an HTTP endpoint. This is simpler, avoids any OpenAI dependency for audio, and slots perfectly into the bridge architecture.

---

## 2. Top 3 Patterns

---

### Pattern A — Twilio ConversationRelay + claude-bridge (RECOMMENDED)

**Repo / reference:**
- Twilio documentation: https://www.twilio.com/en-us/blog/integrate-anthropic-twilio-voice-using-conversationrelay
- Community reference impl: https://github.com/pkamp3/cr-anthropic-demo (MIT)
- Official Twilio blog with full function-calling example: https://www.twilio.com/en-us/blog/developers/tutorials/product/function-calling-twilio-voice-anthropic-claude-integration

**License:** MIT (reference impl), Twilio ToS (service)

**Summary:**  
Twilio ConversationRelay is a GA (generally available) Twilio product that handles the entire voice I/O pipeline: PSTN audio in → STT (Google, Deepgram, etc.) → your WebSocket server receives *text* → your server returns *text* → TTS (Google, ElevenLabs, etc.) → audio out to caller. Your server never touches raw audio. The entire LLM call becomes a standard HTTP POST — which is exactly what `claude-bridge` accepts.

**How it wires into Coding_loop:**

```
[Nathan's phone] → PSTN → [Twilio Voice]
                              ↓ STT (Google/Deepgram, server-side on Twilio)
                              ↓ WebSocket JSON {"type":"prompt","voicePrompt":"user text"}
                     [twilio_gateway.py — NEW /relay endpoint]
                              ↓ Unix socket
                     [claude-bridge — EXISTING, no changes needed]
                              ↓ budget check + audit log
                     [Claude API]
                              ↓ text response
                     [twilio_gateway.py]
                              ↓ WebSocket JSON {"type":"text","token":"response"}
                     [Twilio Voice]
                              ↓ TTS (Google/ElevenLabs, server-side on Twilio)
                     [Nathan hears AI voice]
```

For **outbound calls** (agent calls Nathan): the bridge calls Twilio REST `POST /Calls` → Twilio dials Nathan → same `/twiml` → same `/relay` pipeline.

**Pros:**
- STT and TTS run entirely on Twilio's servers. Your server handles only text. No audio codec handling.
- The LLM call is a plain HTTP POST → claude-bridge slots in with zero structural changes.
- Budget enforcement and audit logging happen at the bridge, not the voice layer.
- Bidirectional: inbound (Nathan calls) and outbound (agent calls Nathan) use identical TwiML.
- Claude is the reasoning model. No OpenAI dependency for the actual intelligence.
- Mature, GA product from Twilio. Not experimental.

**Cons:**
- Requires a Twilio account, phone number (~$1/month), and ConversationRelay billing (~$0.07/min).
- Latency budget: STT + HTTP round-trip to bridge + TTS. Typical: 800–1500ms first word. Acceptable for a personal agent; not suitable for real-time chit-chat at call-center speed.
- Requires a publicly reachable webhook URL for Twilio to call. Nathan needs ngrok, Cloudflare Tunnel, or a static public server. This is the biggest operational dependency.
- No end-to-end voice barge-in (interruption) within ConversationRelay's current WebSocket model is as smooth as the Realtime API's VAD — but `interruptible=True` is supported.

**Webhook URL requirement:**  
Twilio must be able to call `https://your-server/twiml` and open `wss://your-server/relay`. Options:
1. **Cloudflare Tunnel** (free, persistent, no port forwarding): `cloudflared tunnel` on the Mac. Recommended.
2. **ngrok** (free tier has random URL per session; paid gives stable domain): fine for dev.
3. **Fly.io / Railway** (deploy the gateway service publicly): cleanest for production.

**Bridge compatibility:**  
The existing `claude-bridge` is called via HTTP from inside the agent container using the bridge socket. The ConversationRelay handler runs as a new endpoint inside `twilio_gateway.py` (the file other agents are already building). The new endpoint is `POST /twiml` (returns TwiML XML) and `WebSocket /relay` (drives ConversationRelay). Both call the bridge via the existing socket client — no bridge changes needed.

---

### Pattern B — Twilio Media Streams + OpenAI Realtime API (gpt-realtime, transcript-only mode)

**Repo:** https://github.com/twilio-samples/speech-assistant-openai-realtime-api-python (MIT, ~347 stars)  
**Official OpenAI demo:** https://github.com/openai/openai-realtime-twilio-demo (MIT, ~517 stars)

**License:** MIT

**Summary:**  
Twilio Media Streams sends raw mulaw/PCMU audio over a WebSocket to your server. Your server relays that audio to OpenAI Realtime API, which can be configured in **transcription-only mode** (`type: "transcription"`, `create_response: false`). The Realtime API returns a `conversation.item.input_audio_transcription.completed` event containing the user's text. Your server then calls the claude-bridge with that text, gets a text response, and uses the Realtime API again in **TTS-only mode** to synthesize audio that gets relayed back to Twilio.

Alternatively, a simpler variant just uses Realtime in full speech-to-speech mode where OpenAI Realtime is the AI brain — but this is incompatible with Nathan's bridge requirement.

**How it wires into Coding_loop:**

```
[Nathan's phone] → [Twilio Media Stream WebSocket — raw mulaw audio]
    ↓
[voice_gateway.py — NEW]
    ↓ forward raw audio chunks
[OpenAI Realtime API — transcription session, create_response=false]
    ↓ transcript text event
[voice_gateway.py]
    ↓ Unix socket (or HTTP)
[claude-bridge]
    ↓ Claude API
[text response]
    ↓ back to voice_gateway.py
[OpenAI Realtime API — TTS synthesis, audio output only]
    ↓ audio chunks
[Twilio Media Stream — back to caller]
```

**Pros:**
- Uses OpenAI Realtime's best-in-class VAD (voice activity detection) and interruption handling.
- Very low first-byte audio latency from the OpenAI side (~200ms for STT completion).
- Works with Twilio's Media Streams (older, more widely documented).

**Cons:**
- Requires TWO OpenAI Realtime WebSocket connections (one transcription session, one TTS), or a more complex single-session orchestration.
- User audio *flows through OpenAI's servers*. If Nathan is uncomfortable with this (privacy), this is a blocker.
- More complex event loop than ConversationRelay. More failure modes (two WebSockets to manage).
- Still needs a public webhook URL.
- Still bills OpenAI audio tokens on top of Twilio costs.

**When to prefer this over Pattern A:**  
Only if interruption latency is critical (e.g., <500ms barge-in) or if Twilio ConversationRelay's STT quality is inadequate. For a personal agent, Pattern A is sufficient.

---

### Pattern C — LiveKit Agents with SIP telephony + Claude backend

**Repo:** https://github.com/livekit/agents (Apache-2.0, ~10.1k stars, active — last release April 20 2026)  
**Telephony docs:** https://docs.livekit.io/frontends/telephony/agents/  
**Outbound caller example:** https://github.com/livekit-examples/outbound-caller-python

**License:** Apache-2.0

**Summary:**  
LiveKit Agents is a Python/Node.js framework for building realtime voice AI agents. It natively handles WebRTC, SIP trunking, turn detection, STT/LLM/TTS pipeline orchestration, and interruption. It supports Twilio as a SIP provider (alongside Telnyx, Plivo, etc.) and has a clean plugin architecture. The LLM plugin system is extensible — while official plugins exist for OpenAI and Google, you can define a custom LLM plugin that proxies to any HTTP endpoint (i.e., the claude-bridge).

**How it wires into Coding_loop:**  
LiveKit requires running a LiveKit server (or using LiveKit Cloud) as the media relay. The SIP trunk connects Nathan's Twilio number to LiveKit. An agent process subscribes to incoming SIP participants and runs the pipeline. A custom `LLMPlugin` class wraps calls to `claude-bridge`.

```
[Nathan's phone] → [Twilio SIP trunk] → [LiveKit SIP server]
    → [LiveKit room]
    → [LiveKit Agent process — Python]
          → STT (Deepgram/Google)
          → [Custom LLMPlugin → claude-bridge → Claude]
          → TTS (Cartesia/ElevenLabs)
    → [LiveKit room back to SIP]
    → [Twilio] → [Nathan's phone]
```

**Pros:**
- Most sophisticated framework for voice AI. Handles turn detection, barge-in, parallel tools, multi-party correctly.
- Apache-2.0 licensed, ~10k stars, very active (released 1.5.5 on April 20 2026).
- Fully pluggable — swap STT, LLM, TTS independently.
- Can run a local Whisper STT model (no cloud audio dependency if desired).
- Built-in observability and agent lifecycle management.

**Cons:**
- Significantly more infrastructure: need a LiveKit server (or LiveKit Cloud account) in addition to Twilio SIP trunking.
- Steeper setup curve for Nathan's homelab setup.
- Writing a custom `LLMPlugin` for the bridge requires reading the LiveKit agents SDK internals — not hard but adds work.
- Not out-of-the-box for "just want to call a number" in 30 minutes.
- No official Anthropic/Claude plugin yet (as of this research) — must write the bridge adapter.

**When to prefer this over Pattern A:**  
If Nathan eventually wants multi-party calls, video, or a more production-hardened framework. For the initial "I want to call and talk to my agent" use case, overkill.

---

## 3. Claude-Compatible Variant: Explicit Recommendation

**Use Pattern A (Twilio ConversationRelay + claude-bridge).**

Here is the complete message loop for Nathan's setup:

```
INBOUND (Nathan calls his Twilio number):

1. Nathan dials the Twilio number.
2. Twilio HTTP GET/POST → https://tunnel.example.com/twiml
3. Server returns TwiML with <Connect><ConversationRelay url="wss://tunnel.example.com/relay" .../></Connect>
4. Twilio opens WebSocket to /relay.
5. Twilio sends {"type":"setup","callSid":"...","from":"+1NathanNumber"}
6. Server initializes conversation_history with SYSTEM_PROMPT including Nathan's context from memory.
7. Nathan speaks. Twilio STT converts to text.
8. Twilio sends {"type":"prompt","voicePrompt":"Hey, what's on my calendar?","last":true}
9. Server appends {"role":"user","content":"Hey, what's on my calendar?"} to history.
10. Server POSTs to claude-bridge /v1/complete with full history.
11. Bridge: checks budget → under limit → calls claude-sonnet-4-6 API.
12. Claude returns: "You have a team standup at 10am and a dentist at 3pm."
13. Server appends assistant reply to history.
14. Server sends {"type":"text","token":"You have a team standup at 10am and a dentist at 3pm.","last":true}
15. Twilio TTS speaks this to Nathan.
16. Loop back to step 7.

OUTBOUND (agent calls Nathan — proactive notification):

1. Agent logic decides Nathan needs to know something urgently.
2. Agent calls place_outbound_call() in the voice gateway (or via bridge tool call).
3. Bridge authorizes the outbound call (tool allowlist check).
4. Server calls Twilio REST POST /Calls with from=TwilioNumber, to=NathanNumber, url=twiml_url.
5. Nathan's phone rings.
6. Nathan answers. Twilio fetches /twiml → same ConversationRelay setup.
7. Agent sends initial greeting token before waiting for user input:
   {"type":"text","token":"Hey Nathan, something needs your attention — your deploy pipeline failed.","last":true}
8. Nathan responds. Same loop as inbound from step 7.
```

**Why this architecture works with the bridge:**  
ConversationRelay converts voice to text before it reaches the server. The server only handles text. The bridge already accepts text-in/text-out. The only new code needed is: a new FastAPI endpoint in `twilio_gateway.py` (~120 lines), plus a Twilio phone number and tunnel configuration.

**What to configure in the bridge (no code changes, just config):**
- Add `twilio_voice` as an approved tool/channel in the allowlist.
- Set a per-call budget cap (e.g., 10 Claude requests per call).
- Enable append-only audit logging for all call transcripts.

---

## 4. Cost Estimate (Per-Minute, Recommended Pattern A)

All prices as of 2026-04-22 (USD):

| Component | Cost | Notes |
|-----------|------|-------|
| Twilio phone number | ~$1.00/month flat | US local number |
| Twilio inbound call | $0.0085/min | Nathan calls the number |
| Twilio ConversationRelay | $0.0700/min | STT + TTS managed by Twilio |
| Claude Sonnet 4.6 input | ~$0.0009/turn | ~300 tokens avg input @ $3/M |
| Claude Sonnet 4.6 output | ~$0.0030/turn | ~200 tokens avg output @ $15/M |
| Claude (total per 5-min call) | ~$0.02 | ~5 turns at ~$0.004/turn |
| **Total per minute (inbound)** | **~$0.079/min** | |
| **Total for 5-minute call** | **~$0.40** | |
| **Total for 10-minute call** | **~$0.79** | |

Outbound calls cost ~$0.0140/min (Twilio outbound) instead of $0.0085/min, so a 5-minute outbound call from agent to Nathan is ~$0.43.

**Monthly estimate (light use: 30 minutes of calls/month):**  
~$2.50 + $1.00 (number rental) = **~$3.50/month**.

---

## 5. What Nathan Will Need to Provide

Before any code runs:

### Required Credentials
1. **Twilio Account SID and Auth Token** — from https://console.twilio.com. Needed in `.env`.
2. **Twilio phone number** — buy one in the Console (~$1/month). Must be voice-capable. Note the number in E.164 format (+1XXXXXXXXXX).
3. **OpenAI API key scoped to Realtime** — only needed if Pattern B is chosen. Pattern A (ConversationRelay) does NOT require OpenAI at all.
4. **Claude-bridge already running** — already part of the Coding_loop setup. No new key needed; bridge already holds the Anthropic key.

### Required Infrastructure
5. **Public webhook URL** — Twilio must be able to reach your server over HTTPS. Options:
   - **Cloudflare Tunnel** (recommended — free, stable, persistent): Install `cloudflared`, run `cloudflared tunnel`, get a `*.trycloudflare.com` URL or configure a custom domain.
   - **ngrok** (free tier): Run `ngrok http 5055`. URL changes on restart unless you have a paid plan with a reserved domain.
   - Both are fine for personal use. Cloudflare Tunnel is free and stable.
6. **Configure Twilio webhook** — in the Twilio Console, set the phone number's voice webhook to `https://your-tunnel-url/twiml`.

### Decisions Nathan Must Make
7. **STT/TTS provider preference** — ConversationRelay supports Google (free tier included), Deepgram, ElevenLabs, and others. Google Chirp 3 HD sounds excellent and is included in the ConversationRelay cost. ElevenLabs voices are more expressive but add ~$0.02–0.04/min extra.
8. **Privacy decision** — With ConversationRelay, call audio flows through Twilio's servers (Google/Deepgram STT on Twilio's infra). If Nathan wants fully local STT, Pattern C with local Whisper on LiveKit is the alternative, but requires more infrastructure.
9. **Outbound call permission model** — Should the agent be able to call Nathan autonomously, or only with an approval gate? Recommend: add `place_outbound_call` to the bridge tool allowlist with a confirmation approval required. Nathan gets a Telegram ping first.

---

## 6. Summary Comparison Table

| | Pattern A (ConversationRelay) | Pattern B (Media Streams + Realtime) | Pattern C (LiveKit) |
|---|---|---|---|
| Stars | N/A (Twilio GA product) | ~517 (OpenAI demo) / ~347 (Twilio Python) | ~10,100 |
| License | MIT ref impl | MIT | Apache-2.0 |
| Audio on your server | No | Yes (raw mulaw) | Depends (plugin) |
| Bridge insertion point | Clean HTTP POST | Two WebSocket proxies | Custom LLM plugin |
| Claude as brain | Native | Requires transcript-only mode hack | Custom plugin |
| Infrastructure needed | Twilio + tunnel | Twilio + OpenAI + tunnel | Twilio SIP + LiveKit server + tunnel |
| Implementation complexity | Low | Medium | High |
| Cost/min | ~$0.079 | ~$0.14+ | ~$0.09+ |
| Recommended | **YES** | If better interruption needed | If scaling to production |

---

## 7. Open Questions

In priority order:

1. **Privacy / audio custody** — Is Nathan comfortable with call audio flowing through Twilio/Google STT? (Pattern A assumes yes.) If no, the entire architecture shifts to local Whisper + local TTS via Pattern C / LiveKit.
2. **Tunnel strategy** — Does Nathan want to run Cloudflare Tunnel persistently on his Mac, or deploy the voice gateway to a small VPS? The tunnel choice affects reliability for outbound calls (agent calls Nathan when he's away from home).
3. **TTS voice preference** — Google Chirp 3 HD (free, included), or a specific ElevenLabs voice ID? This is just a config string but worth deciding before writing the TwiML.
4. **Outbound call approval model** — Fully autonomous (agent dials Nathan anytime) vs. approval gate (Telegram confirm first)? The bridge allowlist controls this.
5. **Which file hosts the new code** — `twilio_gateway.py` is currently being edited by another agent. Confirm when it's safe to add the `/twiml` and `/relay` endpoints.
