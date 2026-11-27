# Open Voice Conversation Research
**Date:** 2026-04-22
**Author:** Research agent (Sonnet 4.6)
**Scope:** Natural, interruptible phone-call voice conversations using OpenAI Realtime API (as voice I/O) or frameworks that support a swappable LLM brain (Claude via bridge)

> **Relation to prior research:** `voice-integration-research.md` already identified Twilio ConversationRelay (text-only) as the recommended bridge-compatible path. This doc specifically investigates the **interrupt-quality** question — what does it take to get ChatGPT-Advanced-Voice-level barge-in over a phone call — and evaluates frameworks that can host that experience while routing LLM reasoning through the existing claude-bridge.

---

## 1. Direct Answer

There is **no drop-in OSS library** that gives you (a) natural barge-in over a phone call AND (b) Claude-via-bridge as the reasoning brain out of the box. You must compose it from parts. The two realistic paths are:

- **Pure OpenAI Realtime** (gpt-4o-realtime or the newer `gpt-realtime` model): OpenAI handles voice I/O AND reasoning. Takes roughly one day to wire with Twilio. Interrupt quality is excellent. Your policy/budget layer is bypassed.
- **Pipecat (v1.0, BSD-2-Clause)**: A mature Python pipeline framework where STT, LLM, and TTS are individually plugged in. It has an Anthropic plugin (`AnthropicLLMService`), a Twilio transport, and native VAD/barge-in. Writing a custom `LLMService` subclass to call the claude-bridge instead of the Anthropic API directly is roughly 80 lines. This is the hybrid path.

A third framework — **LiveKit Agents (v1.5.5, Apache-2.0)** — is more powerful but requires a LiveKit Cloud server and a full SIP-trunk configuration through Twilio, adding significant infrastructure overhead for a personal project.

---

## 2. Top 3 Repos Ranked

---

### 1. pipecat-ai/pipecat

**URL:** https://github.com/pipecat-ai/pipecat
**License:** BSD-2-Clause
**Stars:** ~11,500
**Last commit:** April 2026 (v1.0.0 released April 14 2026; actively maintained by Daily.co)
**Claude-compatibility score: HIGH**

Pipecat is an open-source Python framework for real-time voice and multimodal conversational AI. It models conversations as composable pipelines of services: `Transport → STT → LLM → TTS → Transport`. Each stage is independently swappable. The Twilio transport (`TwilioFrameSerializer` + `FastAPIWebsocketTransport`) is production-ready and used in the official `pipecat-examples/twilio-chatbot` example (~230 LOC). Barge-in is handled via Silero VAD (`SileroVADAnalyzer`) integrated into the `LLMUserAggregatorParams` — no special event-loop hacking required.

**Why Claude-compatibility is HIGH:** Pipecat ships `pipecat.services.anthropic.AnthropicLLMService` as a first-class service. It also ships `OpenAILLMService(base_url=...)` for any OpenAI-compatible endpoint. The bridge does not speak either protocol natively, but writing a `BridgeLLMService(LLMService)` subclass to translate Pipecat's `LLMContext` → bridge `POST /v1/complete` → `LLMResponseStartFrame` stream is ~80 lines and follows a documented pattern (the Ollama service is a clean example of a custom HTTP adapter).

**Key gap:** AnthropicLLMService calls the Anthropic API directly — it bypasses the bridge. You'd call it that way only if you accept the policy layer is skipped. For full policy enforcement, the BridgeLLMService adapter is required.

---

### 2. livekit/agents

**URL:** https://github.com/livekit/agents
**License:** Apache-2.0
**Stars:** ~10,100
**Last commit:** April 20 2026 (v1.5.5)
**Claude-compatibility score: MEDIUM**

LiveKit Agents is a more production-hardened framework targeting voice AI agents at scale. It abstracts the complete pipeline: WebRTC / SIP transport, STT, VAD + turn detection, LLM, and TTS. Turn detection uses a dedicated ML model (LiveKit's own, or pluggable) rather than energy-based VAD — this produces noticeably better barge-in than Silero in noisy environments. It ships a `livekit-plugins-anthropic` package that wraps Claude directly.

**Why Claude-compatibility is MEDIUM:** Like Pipecat, `livekit-plugins-anthropic` calls Claude directly. Writing a bridge adapter requires understanding the `LLM` plugin interface inside the agents SDK. The SIP telephony path through Twilio (rather than LiveKit's own phone numbers) requires: (1) Twilio SIP Elastic Trunking, (2) a LiveKit SIP gateway (either LiveKit Cloud or self-hosted), (3) dispatch rules configured via the LiveKit CLI. This is significantly more infrastructure than Pipecat's WebSocket-direct approach. Docs are at https://docs.livekit.io/telephony/accepting-calls/inbound-twilio/.

**Key gap:** Not practical as a "start in an afternoon" project for a personal agent. Better if Nathan eventually wants multi-party calls, video, or fleet-scale deployment.

---

### 3. twilio-samples/speech-assistant-openai-realtime-api-python

**URL:** https://github.com/twilio-samples/speech-assistant-openai-realtime-api-python
**License:** MIT
**Stars:** ~347
**Last commit:** Late 2025 (intermittent updates; main branch still tracked)
**Claude-compatibility score: LOW**

This is the canonical "Twilio Media Streams ↔ OpenAI Realtime API" reference in Python (~238 LOC). It opens two concurrent WebSockets (Twilio and OpenAI Realtime), proxies raw mulaw audio between them, and handles interruption via `input_audio_buffer.speech_started` + `conversation.item.truncate`. The interrupt handling is correct and production-quality. OpenAI Realtime handles VAD, STT, reasoning, and TTS in a single speech-to-speech session.

**Why Claude-compatibility is LOW:** The LLM is hardcoded to OpenAI's Realtime protocol. There is no abstraction layer. Routing reasoning to Claude requires running OpenAI Realtime in transcription-only mode (which means two separate Realtime sessions — one for STT and one for TTS) and inserting a synchronous bridge call between them. This is architecturally sound but adds latency (+200–400ms per turn for the bridge round-trip) and complexity (managing session state across three concurrent WebSockets). It is the "hybrid" option described in the prior research doc under Pattern B.

**Note:** An updated version using the newer `openai-realtime-agents` SDK exists as a Twilio blog tutorial (Node.js), which simplifies the event loop but does not change the LLM-coupling problem.

---

## 3. Recommended Architecture

**Recommended path: (c) Pipecat with a custom BridgeLLMService adapter**

This is the path that delivers barge-in quality significantly above Twilio ConversationRelay (which has no in-band interruption — it just waits for silence) while keeping the bridge in the loop for every LLM call.

### Text diagram

```
[Nathan's phone]
      │ PSTN
      ▼
[Twilio Voice]
      │ Twilio Media Streams WebSocket (raw mulaw, 8kHz)
      │ wss://tunnel.example.com/twilio-ws
      ▼
[FastAPIWebsocketTransport]  ← Pipecat transport layer
      │ PCM audio frames
      ▼
[SileroVADAnalyzer]          ← Detects speech start / stop; triggers InterruptionFrame
      │ text frames
      ▼
[DeepgramSTTService]         ← Or any STT (Whisper, AssemblyAI, etc.)
      │ TranscriptionFrame
      ▼
[LLMUserAggregator]          ← Buffers user turns, respects barge-in
      │ LLMMessagesFrame
      ▼
[BridgeLLMService]  ◄── NEW: ~80-line adapter  ←────────────────────────┐
      │   POST http://localhost:8001/v1/complete                         │
      │   {prompt: "<user text>", system: "<sys>", inbox_token: "<tok>"} │
      ▼                                                                   │
[claude-bridge]                                                           │
      │ budget check + audit log                                          │
      ▼                                                                   │
[Claude API (claude-sonnet-4-6 or opus)]                                 │
      │ text response                                                     │
      └──────────────────────────────────────────────────────────────────┘
      │ LLMResponseStartFrame + LLMResponseTextFrame(s) + LLMResponseEndFrame
      ▼
[CartesiaTTSService]         ← Or ElevenLabs, Azure, OpenAI TTS
      │ audio frames
      ▼
[FastAPIWebsocketTransport output]
      │ mulaw audio back over WebSocket
      ▼
[Twilio Voice] → [Nathan hears Claude speak]
```

**Where Twilio webhooks land:**
- `POST https://tunnel.example.com/twiml` — Twilio calls this when Nathan dials. Server returns TwiML `<Connect><Stream url="wss://tunnel.example.com/twilio-ws"/></Connect>`.
- `wss://tunnel.example.com/twilio-ws` — Twilio opens a persistent WebSocket for Media Streams audio.

**Where the Realtime WebSocket runs:**
- In this architecture, **there is no OpenAI Realtime WebSocket**. STT is handled by Deepgram (or another Pipecat STT plugin). This eliminates the dual-WebSocket complexity of Pattern B.
- If superior barge-in is needed, Pipecat supports OpenAI Realtime as a *transport* (via `pipecat.services.openai.realtime`), but then LLM routing becomes hybrid again. Start without it.

**Where each Claude call goes:**
- Every LLM turn → `BridgeLLMService.process_frame()` → `POST localhost:8001/v1/complete` → bridge socket → Claude API.
- The bridge's budget/policy/audit layer runs for every call.

### BridgeLLMService integration sketch

```python
# Coding_loop/agent/voice/bridge_llm_service.py  (to be written)
from pipecat.services.llm_service import LLMService
from pipecat.frames.frames import (
    LLMMessagesFrame, LLMResponseStartFrame,
    LLMResponseTextFrame, LLMResponseEndFrame,
)
import httpx

class BridgeLLMService(LLMService):
    """Routes LLM calls through the claude-bridge at /v1/complete."""

    def __init__(self, bridge_url: str, inbox_token: str | None = None, **kwargs):
        super().__init__(**kwargs)
        self._bridge_url = bridge_url.rstrip("/")
        self._inbox_token = inbox_token  # required for user-initiated calls

    async def _process_context(self, context):
        messages = context.get_messages()
        user_text = next(
            (m["content"] for m in reversed(messages) if m["role"] == "user"), ""
        )
        system = next(
            (m["content"] for m in messages if m["role"] == "system"), None
        )
        payload = {
            "prompt": user_text,
            "system": system,
            "inbox_token": self._inbox_token,
        }
        await self.push_frame(LLMResponseStartFrame())
        async with httpx.AsyncClient(timeout=30) as client:
            resp = await client.post(f"{self._bridge_url}/v1/complete", json=payload)
            resp.raise_for_status()
            text = resp.json()["content"]
        await self.push_frame(LLMResponseTextFrame(text=text))
        await self.push_frame(LLMResponseEndFrame())
```

> Note: For streaming, the bridge would need to expose a streaming endpoint. As of current bridge implementation it returns synchronously. This means the TTS doesn't start until the full response arrives — latency is acceptable for a personal agent (~500ms–1.5s) but not call-center grade.

---

## 4. Risk List

**Risk 1: Barge-in race condition — user interrupts while TTS is mid-sentence**
- The VAD triggers an `InterruptionFrame`, which Pipecat propagates through the pipeline and cancels in-flight TTS frames. However, Twilio's Media Streams WebSocket has ~100–300ms of buffered audio in-flight. Nathan will hear a small clip of the previous response after he starts speaking.
- **Mitigation:** On `InterruptionFrame`, send a Twilio `clear` mark event over the WebSocket to flush Twilio's buffer. Pipecat's `FastAPIWebsocketTransport` does not do this automatically for Media Streams; add a custom `on_interruption` handler that sends `{"event": "clear", "streamSid": sid}`. (~10 lines.)

**Risk 2: Bridge latency causes perceived dead air**
- The bridge call is synchronous. If Claude takes 1.5–3 seconds to respond (common for longer outputs), Nathan hears silence before TTS starts. For a personal agent this is acceptable; for a demo it feels broken.
- **Mitigation:** (a) Add a "thinking" filler — send a brief TTS utterance ("let me check...") after 800ms if no response yet. (b) Switch to a streaming bridge endpoint. (c) Use a faster model (claude-haiku) for low-stakes turns. (d) Enable Pipecat's built-in `idle_timeout` with a filler phrase.

**Risk 3: Tunnel dropout kills active calls**
- Cloudflare Tunnel / ngrok is the public-facing entry. If the tunnel process dies, active WebSocket connections drop mid-call with no recovery. Twilio will see a closed WebSocket and end the call.
- **Mitigation:** Run `cloudflared` as a persistent `launchd` service (not manual terminal process). Use Pipecat's `PipelineRunner(force_gc=True)` + proper `on_client_disconnected` cleanup so each call is isolated. Monitor tunnel health with a simple cron ping.

---

## 5. Cost Estimate Per Minute

This estimate covers the **Pipecat + Deepgram STT + Cartesia TTS + Claude Sonnet** path (recommended hybrid).

| Component | Rate | Per minute | Notes |
|---|---|---|---|
| Twilio inbound voice | $0.0085/min | $0.0085 | Nathan calls his number |
| Twilio Media Streams | $0.0040/min | $0.0040 | WebSocket audio relay fee |
| Deepgram STT (Nova-2) | $0.0043/min | $0.0043 | ~$0.0043/min on pay-as-you-go |
| Cartesia TTS | ~$0.006/min | $0.0060 | ~$15/M chars; ~2400 chars/min avg |
| Claude Sonnet 4.6 | ~4 turns/min | $0.016 | Input ~300tok @ $3/M + output ~200tok @ $15/M = ~$0.004/turn |
| **Total** | | **~$0.034/min** | |
| **5-minute call** | | **~$0.17** | |
| **10-minute call** | | **~$0.34** | |

**Monthly estimate (light: 30 min/month):** ~$1.02 + $1.00 (Twilio number) = **~$2/month**

**Comparison: Pure OpenAI Realtime path** (gpt-realtime, full speech-to-speech):
| Component | Per minute |
|---|---|
| OpenAI audio input | $0.060/min |
| OpenAI audio output | $0.240/min |
| Twilio inbound + Media Streams | $0.0125/min |
| **Total** | **~$0.31/min** |

The Pipecat/Claude path is approximately **9x cheaper per minute** than pure OpenAI Realtime, primarily because gpt-realtime charges $0.06/min input and $0.24/min output for audio tokens. This is the main financial argument for the hybrid path even if OpenAI Realtime's voice quality is marginally better.

---

## 6. What Changes in Nathan's Repo

Concrete file-level work required to ship the recommended path (Pipecat + BridgeLLMService + Twilio Media Streams):

**New files to create:**
- `Coding_loop/agent/voice/__init__.py` — package marker
- `Coding_loop/agent/voice/bridge_llm_service.py` — ~80-line BridgeLLMService adapter (see sketch above)
- `Coding_loop/agent/voice/bot.py` — Pipecat pipeline: transport + VAD + STT + BridgeLLMService + TTS. Derived from `pipecat-examples/twilio-chatbot/inbound/bot.py` (reference file already in `reference/voice/`). ~200 lines.
- `Coding_loop/agent/voice/server.py` — FastAPI app that serves `/twiml` (TwiML XML) and `/twilio-ws` (WebSocket). Separate from `twilio_gateway.py` to avoid colliding with the gateway work other agents are doing. ~60 lines.
- `Coding_loop/agent/voice/pyproject.toml` — or add pipecat-ai deps to the agent's existing pyproject.toml: `pipecat-ai[silero,deepgram,cartesia,anthropic]`
- `Coding_loop/agent/voice/README.md` — short ops guide: how to run, how to set Twilio webhook URL, required env vars

**New env vars (in `Coding_loop/.env`):**
- `DEEPGRAM_API_KEY` — for STT
- `CARTESIA_API_KEY` — for TTS (or swap for `OPENAI_API_KEY` if using OpenAI TTS)
- `TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN` — already needed by the gateway
- `TWILIO_PHONE_NUMBER` — E.164 format
- `BRIDGE_URL` — `http://localhost:8001` (or docker service name)
- `INBOX_TOKEN` — obtained from bridge `/v1/inbox` at session start (marks the call as user-initiated)

**Existing files to modify (minor):**
- `Coding_loop/.env.example` — add the new voice vars with placeholder values
- `Coding_loop/config/bridge.toml` or equivalent — add `voice_call` to the allowed channels/tools if the bridge enforces a channel allowlist

**Tunnel setup (one-time ops, not code):**
- Install `cloudflared` and configure a persistent tunnel to `localhost:8080` (or whatever port the voice server runs on)
- Set the Twilio number's voice webhook to `https://<tunnel-domain>/twiml` in Twilio Console

**Do NOT touch** (per standing rules): `docker-compose.yml`, `bridge_client.py`, `twilio_gateway.py`, `runtime.py`, `safety/`, bridge policy/budget/audit/approval files, `Coding_loop/CLAUDE.md`.

---

## Appendix: Why Not Pure OpenAI Realtime as V1?

The prior research doc (Pattern B) already analyzed Media Streams + OpenAI Realtime. The key tradeoffs in 2026:

- **Interrupt quality:** OpenAI Realtime's VAD is marginally better than Silero in noisy home environments. Pipecat's Silero VAD is more than adequate for a quiet home/office call.
- **Voice quality:** gpt-realtime's built-in voice (Alloy, Echo, etc.) is natural but not customizable. Cartesia or ElevenLabs via Pipecat lets Nathan pick a specific voice ID.
- **Cost:** gpt-realtime is ~$0.31/min. Pipecat/Claude is ~$0.034/min. For a personal agent making 30 min/month of calls, the pure Realtime path costs ~$9.30/month vs ~$2.00/month. Not a deal-breaker, but noticeable.
- **Policy layer:** Pure Realtime bypasses the bridge entirely. Pipecat/bridge enforces budget, audit log, and model-gating.
- **Complexity:** Pure Realtime (the canonical 238-line Python file already in `reference/voice/`) ships faster — perhaps a single afternoon. Pipecat + bridge adapter is an estimated 2–3 days.

**Recommendation:** Build the Pipecat path. The cost savings pay for the extra day of work in ~2 months of use, and every call goes through the audit trail.

---

## Sources

- https://github.com/pipecat-ai/pipecat
- https://github.com/pipecat-ai/pipecat-examples/tree/main/twilio-chatbot/inbound
- https://docs.pipecat.ai/server/services/llm/anthropic
- https://github.com/livekit/agents
- https://docs.livekit.io/telephony/accepting-calls/inbound-twilio/
- https://github.com/livekit/agents/tree/main/livekit-plugins/livekit-plugins-anthropic
- https://github.com/twilio-samples/speech-assistant-openai-realtime-api-python
- https://platform.openai.com/docs/models/gpt-4o-realtime-preview
- https://skywork.ai/blog/agent/openai-realtime-api-pricing-2025-cost-calculator/
- https://www.twilio.com/en-us/blog/voice-ai-assistant-openai-realtime-api-python
