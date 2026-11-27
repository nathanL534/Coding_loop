# Voice Latency Measurements — Root Cause Analysis

Date: 2026-04-22

## Executive Summary

Nathan reported 13 seconds from stopping speaking to hearing Claude's reply. The smoke test showed ~3.2s. The 10-second gap is real and has two root causes:

1. **claude CLI does NOT stream per-token** — `stream_complete()` reads `assistant` events, which only appear after the COMPLETE message is generated. TTS cannot start until the full response arrives.
2. **Extended thinking is ON by default** — `claude-haiku-4-5-20251001` emits a `thinking` block (2–7s of internal reasoning) before emitting any text, for EVERY voice turn including simple greetings.

---

## Stage-by-Stage Timeline

Measured via LATENCY: log lines and direct subprocess timing on the live bridge.

### Test 1 — `voice-latency-test1` (prompt: "Say hello in exactly 5 words")

| Stage | Start (monotonic) | End | Duration |
|-------|------------------|-----|----------|
| HTTP POST arrives, invariant checks | 9422.430 | 9422.434 | ~4ms |
| subprocess fork + exec | 9422.4346 | 9422.4438 | **9ms** |
| CLI init → first stdout line (system event) | 9422.4438 | 9423.1153 | **672ms** |
| CLI startup → thinking block complete | 9423.1153 | 9430.47~~ | **7,359ms** ← BOTTLENECK |
| Thinking → text complete → SSE yielded | 9430.4746 | 9430.4749 | <1ms |
| SSE → usage/done event | 9430.4749 | 9430.6723 | 197ms |
| **Total: bridge POST → first SSE token** | — | — | **8,040ms** |

SSE token count: **1** (entire response buffered into one event)

### Test 2 — `voice-latency-test2` (prompt: "Count to five slowly")

| Stage | Duration |
|-------|----------|
| subprocess fork | 9ms |
| CLI init → first stdout | 652ms |
| First stdout → TEXT (thinking period) | **3,200ms** |
| Text → SSE | <1ms |
| **Total** | **3,861ms** |

SSE token count: **1** (buffered)

### Full Voice Pipeline Reconstruction (explains 13s)

| Stage | Estimated |
|-------|-----------|
| Twilio audio → VAD fires end-of-speech | ~0ms |
| VAD → STT final transcript (OpenAI Realtime) | ~300ms |
| STT → Pipecat LLMContextFrame → bridge POST | ~20ms |
| Bridge invariants (kill/manifest/policy/budget) | ~10ms |
| subprocess fork | ~10ms |
| CLI startup (MCP servers, keychain, CLAUDE.md discovery) | **660–900ms** |
| Extended thinking (haiku-4-5-20251001 default) | **2,500–7,400ms** |
| Text generation (after thinking) | ~30ms |
| SSE → TTS start (waits for full response — buffered) | 0ms savings |
| OpenAI TTS TTFB (gpt-4o-mini-tts) | ~800ms |
| Audio encode + Twilio WebSocket frames | ~150ms |
| **Total conservative** | **~5.4s** |
| **Total with session-resume + slow thinking run** | **~13s** |

---

## Root Causes

### Root Cause #1 (PRIMARY): `claude_client.stream_complete()` reads buffered `assistant` events, not per-token `stream_event` deltas

**File:** `src/bridge/claude_client.py`, lines 284–291

`claude --output-format stream-json` emits two parallel streams:
- `{"type": "stream_event", "event": {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "..."}}}` — per-token, arrives as text generates
- `{"type": "assistant", "message": {"content": [{"type": "text", "text": "full text"}]}}` — the complete batched text, emitted AFTER the entire message is done

`stream_complete()` only reads `assistant` events:
```python
if etype == "assistant":
    for block in content_blocks:
        if block.get("type") == "text":
            yield ("text", {"text": block["text"]})  # full text, not tokens
```

This means the "streaming" path in `BridgeLLMService._run_stream()` actually delivers **zero latency benefit** over the batch path. TTS starts after full text arrives either way.

Confirmed by curl test: `/v1/complete-stream` returns exactly **1 `event: token`** containing the complete response, 3.8–8.1 seconds after the POST.

### Root Cause #2 (AMPLIFIER): Extended thinking adds 2.5–7.4 seconds per voice turn

`claude-haiku-4-5-20251001` emits a `thinking` content block for EVERY turn (observed: even for "hi"). The thinking block completes before any text block is emitted, adding 2.5–7.4s of pure waiting with zero user-perceived value for a voice assistant responding "Hey, what's up?"

This is the default Claude Code CLI behavior when running haiku-4-5 and cannot be disabled via `--effort` (which paradoxically made it WORSE — 12.5s with `--effort low`).

### Root Cause #3 (CONSTANT OVERHEAD): CLI startup costs 660–900ms per turn

Every voice turn spawns a fresh subprocess: Claude Code loads MCP servers, reads CLAUDE.md from the CWD, performs keychain reads, and discovers settings. Observed: 660–900ms for the system event to appear, before any API call is made.

With session-resume (`--resume <uuid>`), the prior session context is replayed at subprocess start, adding another 3–5s for sessions with 2+ prior turns.

---

## Is `/v1/complete-stream` Actually Streaming?

**No.** Despite the `StreamingResponse` FastAPI wrapper and SSE headers, the endpoint delivers a single `event: token` with the complete Claude response. The bridge code in `runtime.py` is architecturally correct (it iterates a generator), but `claude_client.stream_complete()` only yields ONE text event per turn because it reads batched `assistant` events.

## Is `claude -p --output-format stream-json` Streaming?

**No, for text.** The CLI does emit per-token `stream_event` lines with `content_block_delta` / `text_delta` payloads — these ARE streamed as text generates. But `claude_client.py` doesn't consume `stream_event` lines at all. It only processes `assistant` events, which are always the complete text.

---

## Top 2 Proposed Fixes

### Fix #1 (Highest Impact): Read `stream_event` text deltas instead of `assistant` events

**File:** `src/bridge/claude_client.py`  
**Lines:** 282–292 (the inner `for block in content_blocks` section inside `if etype == "assistant"`)

Change `stream_complete()` to also process `stream_event` lines with `delta.type == "text_delta"` and yield immediately. Skip the batched `assistant` events (or use them only for bookkeeping). This delivers true per-token streaming through the entire pipeline — TTS can start on the first sentence boundary while Claude is still generating.

Also requires passing `--include-partial-messages` to the `claude` subprocess argv (confirmed this flag causes `stream_event` text deltas to be emitted as text generates).

**Expected gain:** TTS starts ~2.5–7s earlier. For a 1-sentence response, this is the full latency reduction.

### Fix #2 (Second Highest): Pass `--no-session-persistence` for voice turns + disable extended thinking via model switch

**File:** `src/bridge/claude_client.py`, `stream_complete()` argv construction  
**Lines:** 238–250

Add `--no-session-persistence` to voice subprocess argv to save 400ms of CLI startup. More importantly, voice turns don't benefit from session memory (each call is standalone).

For extended thinking: switch the voice model to `claude-haiku-4-5` (without the `20251001` revision suffix) or add `--thinking-budget-tokens 0` if/when that flag becomes available, or use the Anthropic SDK directly with `thinking: {type: "disabled"}`. The CLI-level workaround is to pass `--system-prompt` that instructs the model to respond directly without thinking, though this is brittle.

**Expected gain:** 400ms from no-session-persistence + 2.5–7s from suppressing extended thinking on simple voice queries.

---

## Key Numbers

| Metric | Measured Value |
|--------|---------------|
| Bridge POST → first SSE token (fast run) | 3,861ms |
| Bridge POST → first SSE token (slow run) | 8,040ms |
| CLI startup overhead | 660–900ms |
| Extended thinking overhead (per voice turn) | 2,500–7,400ms |
| Text generation after thinking | ~30ms |
| SSE token count per response | 1 (fully buffered) |
| TTS TTFB (estimated) | ~800ms |
| Total user-perceived latency (13s report) | consistent with slow thinking run + TTS |
