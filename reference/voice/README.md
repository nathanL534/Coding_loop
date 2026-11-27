# reference/voice — Voice Integration Reference Files

Collected: 2026-04-22

These files are reference material for building Coding_loop's phone-call voice gateway.
They are NOT production code and should not be imported directly without adaptation.

---

## Files

### `twilio_openai_realtime_bridge.py`

**Source:** https://github.com/twilio-samples/speech-assistant-openai-realtime-api-python  
**License:** MIT (Twilio Inc.)  
**Retrieved:** 2026-04-22 (main branch; pin commit SHA before any production use)  
**Stars at retrieval:** ~347  

**What it is:** The canonical Twilio Media Streams <-> OpenAI Realtime API bidirectional audio bridge in Python/FastAPI.  
Audio flows raw over WebSocket in both directions. OpenAI Realtime handles VAD, STT, LLM reasoning, and TTS simultaneously — all inside OpenAI's infrastructure.

**Referenced for:** Understanding the raw audio event loop (`input_audio_buffer.append`, `response.output_audio.delta`), interrupt/truncation handling, and mark-queue timing. This is NOT suitable for Coding_loop as-is because the LLM call never touches the claude-bridge. Use it to understand the low-level plumbing.

---

### `twilio_conversationrelay_claude_pattern.py`

**Source:** Pattern derived from:
  - https://www.twilio.com/en-us/blog/integrate-anthropic-twilio-voice-using-conversationrelay
  - https://github.com/pkamp3/cr-anthropic-demo (MIT, minimal reference impl)

**License:** MIT  
**Authored:** Clean-room pseudocode sketch written for Coding_loop, 2026-04-22  

**What it is:** A sketch of how Twilio ConversationRelay (which handles STT and TTS server-side) connects to a WebSocket server that proxies LLM calls through `claude-bridge`. The bridge is the only path to Claude. Twilio does all audio handling; our server only touches text.

**Referenced for:** The recommended implementation architecture. This is the pattern to build from. The `call_bridge()` function is the insertion point for the policy/budget/audit layer.

---

### `pipecat_twilio_bot.py`

**Source:** https://github.com/pipecat-ai/pipecat-examples/tree/main/twilio-chatbot/inbound/bot.py
**License:** BSD 2-Clause (Copyright (c) 2025, Daily)
**Retrieved:** 2026-04-22 (main branch; pin commit SHA before production use)
**Stars at retrieval:** ~11,500 (pipecat-ai/pipecat repo)

**What it is:** The official Pipecat Twilio-inbound bot example. ~230 lines. Pipeline: `FastAPIWebsocketTransport → DeepgramSTT → SileroVAD → GoogleLLM → CartesiaTTS → FastAPIWebsocketTransport`. Handles call metadata lookup via Twilio REST API and optional audio recording.

**Referenced for:** The starting point for the recommended Pipecat + BridgeLLMService architecture documented in `docs/open-conversation-research.md`. Adapt by replacing `GoogleLLMService` with `BridgeLLMService` (to be written at `agent/voice/bridge_llm_service.py`). The `Pipeline` assembly, `PipelineTask` params, and transport/serializer wiring are directly reusable.

---

## Architecture context

- `docs/voice-integration-research.md` — first research pass: Twilio ConversationRelay vs Media Streams vs LiveKit; ConversationRelay recommended as simplest bridge-compatible path.
- `docs/open-conversation-research.md` — second research pass: deeper dive on interrupt quality; Pipecat + BridgeLLMService recommended as the best balance of barge-in quality, cost, and bridge compatibility.
- `docs/voice-latency-research.md` — latency audit (Rounds 1 and 2): measured bottlenecks, novel fix proposals, sub-500ms roadmap. Round 2 (2026-04-22) adds measured subprocess spawn overhead (~545ms), TTS vendor swap options (Cartesia/ElevenLabs), Haiku 4.5 model routing, SmartTurn v3, and the direct-API-with-OAuth option.

## Round 2 Reference Files

No new reference files were added in Round 2. The CartesiaTTSService and ElevenLabsTTSService are available in the installed pipecat-ai package — no separate copy needed. The subprocess warm-pool pattern has no clean OSS reference implementation under 400 LOC that is directly applicable to the claude-bridge pattern.
