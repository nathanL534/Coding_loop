# Voice Latency — Round 3: Novel Techniques Not in Prior Research

**Researched:** 2026-04-22
**Scope:** Production sub-1s voice AI techniques not covered in `voice-latency-research.md` or `open-conversation-research.md`
**Stack:** Twilio → Pipecat → Silero VAD + SmartTurn → OpenAI Realtime STT → BridgeLLMService → `claude -p --resume` subprocess → OpenAI TTS → Twilio
**Measured reality:** ~13s user-stop → first-audio-byte
**Bridge constraint:** stays in loop for policy/budget/audit — hard

---

## 1. The 13-Second Gap — Hypothesis

The `voice-latency-measurements.md` doc already found the real cause: the 13s gap is caused by the combination of (a) **extended thinking being ON by default** for `claude-haiku-4-5-20251001` — adding 2.5–7.4s of silent internal reasoning per voice turn — and (b) **`stream_complete()` reads buffered `assistant` events** not per-token `stream_event` deltas, making "streaming" a fiction that delivers the full response as one SSE event, 3.8–8s after the POST. These two bugs together explain the 13s. Every other technique in this doc is predicated on those two being fixed first.

Production systems achieving P50 ~500ms use: streaming STT → streaming LLM (true per-token) → sentence-boundary TTS overlap + a fast TTS provider (40–75ms TTFB), with no cold subprocess spawn on the hot path. Nathan's stack has all the architectural pieces except that the streaming isn't actually streaming and extended thinking is burning 7s silently.

---

## 2. Table of Novel Techniques (not in prior research passes)

| # | Technique | Where Seen | Est. ms savings (Nathan's stack) | Bridge-in-loop compat | Impl. cost (hours) | Risk |
|---|---|---|---|---|---|---|
| 1 | **Persistent subprocess via `--input-format stream-json`** (true multi-turn per-process) | Dev.to/jungjaehoon + Claude Agent SDK docs + hexdocs.pm/claude_agent_sdk (retrieved 2026-04-22) | **~660–900ms per turn** (eliminates CLI startup: MCP load, keychain, CLAUDE.md discovery) | High — bridge still wraps the call | 6–10h | Medium — undocumented protocol; subprocess state management |
| 2 | **Preemptive LLM generation on final STT transcript before VAD end-of-speech** | LiveKit Agents `preemptive_generation` (docs.livekit.io/agents, retrieved 2026-04-22); Pipecat issue #3321 (open, not yet implemented) | **200–500ms** (overlap last 200–500ms of user speech with LLM warmup) | High — LLM call still goes through bridge | 8–14h | Medium — abort/rollback needed if transcript changes; no Pipecat native support yet |
| 3 | **Pre-rendered audio for static phrases** (eliminate TTS for greetings/fillers) | LiveKit Agents `session.say(text, audio=preloaded)` pattern (huggingface.co/dvalle08, retrieved 2026-04-22) | **~240ms** (TTS TTFB eliminated for those turns) | High — no bridge involvement | 2–4h | Low — only works for predetermined phrases |
| 4 | **Prompt caching of system prompt + conversation prefix via direct API** | Anthropic docs (platform.claude.com/docs/prompt-caching, retrieved 2026-04-22); research paper arxiv 2601.06007 | **100–200ms** on TTFT for turns 2+ (85% reduction applies only to cached prefix; voice prompts are short) | Medium — requires direct API call, not `claude -p` | 10–14h (requires ClaudeAPIClient refactor) | Medium — OAuth token management; caching only effective at ≥2048 tokens for Sonnet 4.6 |
| 5 | **LLM hedging: parallel requests, fastest wins** | Cresta production writeup (cresta.com/blog, retrieved 2026-04-22); Hamming AI | **30–40% P99 reduction** (less relevant to P50; reduces tail latency) | High — each hedged request still goes through bridge | 4–6h | Medium — 2x API cost; requires bridge to cancel slower request |
| 6 | **Context window rolling compression** (prevent per-turn TTFT creep in long calls) | HuggingFace latency playbook (dvalle08, retrieved 2026-04-22): "P95 TTFT reaches 6.8s in deep multi-turn contexts" | **50–300ms** per turn for calls >5 turns (prevents TTFT creep) | High — summarization happens before bridge POST | 4–8h | Low — quality loss on very old context; straightforward to implement |
| 7 | **Conversational cover audio** ("Let me check that") TTS trigger at 800ms silence threshold | Replicant production blog + Hamming AI (retrieved 2026-04-22) | **0ms real** / **~600ms perceived** (masks dead air) | High — no bridge changes | 2–3h | Low — wrong trigger timing is annoying |
| 8 | **`HF_HUB_OFFLINE=1` + model pre-cache** (prevent Silero VAD cold download on first call) | Pipecat macos-local-voice-agents repo (github.com/kwindla, retrieved 2026-04-22); Pipecat issue #2957 | **~300–800ms on first call** (eliminates model download check) | High | 0.5h | Low |
| 9 | **Turn detection: fire on STT final transcript, not VAD silence** (VAD silence adds 200–500ms dead time after STT is done) | Speechmatics Force-End-Of-Utterance (FEOU) + LiveKit `preemptive_generation` = "fire when final transcript is ready, not when silence confirmed" | **200–500ms** (the gap between STT final event and VAD end-of-speech) | High — pure Pipecat change | 4–8h (custom processor or upgrade to LiveKit Agents) | Medium — false early fires on natural mid-sentence pauses |
| 10 | **Moshi local audio-to-audio as side-channel** | Kyutai Moshi (kyutai-labs/moshi, retrieved 2026-04-22): 160–200ms end-to-end audio-to-audio; MLX runtime available | **Dramatic for natural chat; 0ms on policy-gated turns** — incompatible with bridge-in-loop as primary path | Low — bridges only in hybrid, not for all turns | 20–40h | High — drops Claude for audio turns; audit trail breaks |

---

## 3. Top 3 Recommendations (ranked, not in prior research)

### Recommendation 1 (HIGHEST PRIORITY): Persistent subprocess via `--input-format stream-json`

**What it is:** Run one `claude` process per voice session (not one per turn). Use the official `--input-format stream-json` protocol to send new turns as NDJSON to the subprocess's stdin. The process stays alive between turns, eliminating CLI startup overhead.

**How it works:** The Claude CLI supports `--input-format stream-json` mode. When a subprocess is launched with this flag, it keeps stdin open and reads newline-delimited JSON messages. Each turn is written to stdin as:
```json
{"type":"user","message":{"role":"user","content":"user text here"}}
```
The subprocess writes `stream_event` (per-token) and `assistant` (complete) NDJSON lines to stdout, exactly as in single-turn `--output-format stream-json` mode. The process holds conversation context in memory without file reload.

**What this eliminates:** Every voice turn currently pays 660–900ms for: MCP server load, CLAUDE.md discovery, keychain reads, `--resume` session file reload. With a persistent subprocess, this cost is paid once at session start (when the user first connects to Twilio), not on every turn.

**Where it was found:**
- `dev.to/jungjaehoon` — confirmed "persistent stream-json" keeps process alive with no re-injection per turn
- `hexdocs.pm/claude_agent_sdk` — Elixir SDK docs: "Subprocess spawning has ~100ms overhead" (persistent mode)
- `github.com/anthropics/claude-code/issues/24594` — `--input-format stream-json` is "the only CLI mechanism for programmatic bidirectional communication in print mode" (undocumented but confirmed working)
- Claude Agent SDK official docs (code.claude.com/docs/agent-sdk): `ClaudeSDKClient` keeps one subprocess alive for multiple turns

**Estimated savings:** 660–900ms per turn (eliminates CLI startup). Combined with fixing the `stream_event` delta parsing (see measurements doc Fix #1), total turn latency drops from ~4–8s to ~2.5–4s before other optimizations.

**Compatibility:** High. Bridge policy/budget/audit run in Python before dispatching to the persistent subprocess. Nothing changes in the policy layer. The subprocess becomes a long-lived resource owned by the session.

**Implementation cost:** 6–10 hours. New `PersistentClaudeProcess` class in `bridge/subprocess_pool.py`:
- Spawn on Twilio WebSocket connect (not on first turn)
- Write turns to stdin as NDJSON per the stream-json protocol
- Read stdout for `stream_event` text deltas (per-token streaming, which fixes the buffering bug simultaneously)
- Detect crash via `process.returncode` check; fallback to spawn-on-demand
- Session isolation: one persistent process per active call; released on disconnect

**Risk:** Medium. The `--input-format stream-json` protocol is used by the Agent SDK internally but is not officially documented for direct subprocess use. Behavior on context overflow or token limit needs testing. Extended thinking: persistent mode may or may not respect the same thinking defaults — needs a test run.

**Protected files not touched:** `budget.py`, `policy.py`, `audit.py`, `approval.py`, `main.py`, `manifest.py`, `evolver_gate.py`

---

### Recommendation 2 (HIGH PRIORITY): Fire LLM on STT final transcript, not VAD end-of-speech

**What it is:** OpenAI Realtime STT emits a `InterimTranscriptionFrame` (partial) and then a `TranscriptionFrame` (final) when it considers the user's speech segment complete. Pipecat currently waits for the VAD `UserStoppedSpeakingFrame` (which fires after 200ms of silence post-speech) before triggering the LLM. The STT final transcript often arrives 200–500ms before the VAD silence fires. Dispatching the LLM call on the final transcript event rather than the VAD event recovers this gap for free.

**How it works:** LiveKit Agents implements this as `preemptive_generation` (default enabled). Pipecat has an open feature request (#3321, opened December 2025) for the same. The workaround in Pipecat today: intercept `TranscriptionFrame` events in a custom processor placed between `OpenAIRealtimeSTTService` and `LLMUserAggregator`. When a final (non-interim) `TranscriptionFrame` arrives, start the bridge call speculatively. If the VAD then fires a `UserStoppedSpeakingFrame` with the same text, use the already-started response. If a new partial arrives (user continued speaking), cancel the speculative call.

**Estimated savings:** 200–500ms per turn. The gap between STT final and VAD silence is typically the full `stop_secs` value (currently 200ms default) plus STT server processing (50–150ms). On short utterances ("Yes", "OK") the gap can be larger.

**Where it was found:**
- LiveKit Agents `preemptive_generation` docs (docs.livekit.io, retrieved 2026-04-22) — production feature, default enabled
- Pipecat issue #3321 (github.com/pipecat-ai/pipecat, Dec 2025) — confirmed the gap exists, implementation proposed but not merged
- HuggingFace latency playbook (dvalle08): EOU delay accounts for 554ms P50 of perceived latency; preemptive generation is the proposed fix

**Compatibility:** High. The bridge still handles the LLM call; abort/cancel is a Python asyncio.Task cancellation. No bridge policy changes needed.

**Implementation cost:** 8–14 hours. Requires a custom Pipecat processor + stateful cancel logic. Higher than Recommendation 1 because no upstream reference implementation exists for Pipecat specifically.

**Risk:** Medium. False early fires on mid-sentence pauses waste one bridge call (cost: ~$0.004 + latency overhead of the cancel). Need to test short utterances. Misfire rate on Nathan's conversational patterns is likely <10%.

---

### Recommendation 3 (MEDIUM): Context window rolling compression (prevent TTFT drift in long calls)

**What it is:** As a voice call grows (turn 5, turn 10...), the conversation history being sent to Claude grows, increasing TTFT per turn. The HuggingFace latency playbook measured P95 TTFT reaching 6.8s in deep multi-turn contexts. A rolling compression strategy keeps only the last N turns verbatim and summarizes older turns into a short paragraph.

**How it works:** In `BridgeLLMService`, track conversation turn count. After turn N (e.g., 5), compress older turns: send Claude a one-shot summarization prompt before the actual voice turn (or maintain a running summary), then send `[summary] + last 3 turns` instead of the full history.

**Note:** This applies primarily if Nathan switches to a persistent subprocess (Rec. 1). Currently, each turn re-spawns with `--resume` which replays the full session, so context length already grows per-call. With a persistent process, the in-memory context grows similarly.

**Estimated savings:** 50–300ms per turn for calls >5 turns. For the typical 3–5 turn personal agent call, this is low priority. For longer calls (10+ turns), it prevents TTFT creep from becoming the dominant bottleneck.

**Where it was found:** HuggingFace latency playbook (dvalle08, retrieved 2026-04-22); Cresta production writeup (cresta.com/blog, retrieved 2026-04-22)

**Compatibility:** High — pure application logic. Bridge receives a shorter prompt.

**Implementation cost:** 4–8 hours.

**Risk:** Low — summary quality is the only concern; for a personal agent with relatively predictable topics, summarization quality is high.

---

## 4. Things You Expected to Help But Didn't (When You Dug Deeper)

**Anthropic prompt caching for voice turns:** Prior research marked this as "Deferred — requires direct API, not `claude -p`". Digging deeper: even if you switch to the direct API, prompt caching on Claude Sonnet 4.6 requires a **minimum of 2,048 tokens** to activate. A typical voice turn (system prompt ~200 tokens + 3 turns of conversation = ~600 tokens total) falls well below the threshold. The 85% TTFT reduction figure is only real for large documents (the 100K-token example goes from 11.5s → 2.4s). For Nathan's voice use case with short system prompts and short conversations, prompt caching provides **near-zero latency benefit** — it would only help if the voice system prompt is expanded to 2,000+ tokens deliberately, which is not advisable for voice. Mark this as **not worth implementing for voice latency**.

**Moshi audio-to-audio as side-channel:** The idea was to run Moshi locally (MLX runtime on Mac) to generate sub-200ms audio responses for simple turns, while Claude handles complex ones via the bridge. In practice: Moshi is trained as a fully autonomous speech-to-speech model (Helium base LLM + Mimi codec). It cannot be used as a "TTS-with-latency" layer plugged into Claude's output — Moshi generates its own responses, not Claude's. Using Moshi as a side-channel would mean some turns bypass Claude and the bridge entirely, breaking audit trail. No hybrid mode exists where Moshi generates audio from Claude's text with 200ms latency. **Not applicable; drop this idea.**

**Parallel SLM+LLM (fast SLM speaks while Claude thinks):** WebRTC.ventures implemented this with LiveKit + a 3B parameter SLM responding in 329ms while Llama (LLM) took 900ms. The key implementation detail: the SLM response is NOT added to conversation context (`add_to_chat_ctx=False`) — only the full LLM response persists. For Nathan's use case: (a) Claude IS the LLM; there is no fast non-Claude first-pass model that satisfies the "Claude stays in loop" constraint. (b) If the SLM speaks first and Claude overrides, users hear two conflicting answers. (c) The audit trail would contain the SLM response, not Claude's — violating policy intent. **Not applicable without violating Claude-as-brain constraint.**

**Deepgram Voice Agent API as drop-in replacement:** Deepgram's Voice Agent API achieves sub-200ms per Deepgram docs and is a managed end-to-end solution. It bundles STT (Nova-3), LLM orchestration, and TTS (Aura-2, 90ms TTFB) into a single WebSocket. However: it requires routing the LLM call through Deepgram's orchestration layer, and while Deepgram supports BYOLLM (bring-your-own LLM), the Claude bridge's policy/audit chain would need to wrap the LLM call endpoint that Deepgram pings. This is architecturally possible but represents a significant infrastructure rewrite. **Mention for comparison; not recommended as primary.**

**Moshi/GPT-4o audio-to-audio short-circuit for sub-300ms:** Both Moshi (200ms) and GPT-4o Realtime audio (320ms) achieve dramatically lower latency than cascaded pipelines. They require processing audio as a native modality — dropping STT, Claude text, and TTS as separate stages. With Claude as a hard constraint and the bridge required for every turn, audio-to-audio models cannot be the primary path. **Verdict: not achievable at sub-300ms with bridge in loop. The physics of the bridge round-trip (network + Claude TTFT + TTS) sets a hard floor around 500–700ms regardless of audio tricks.**

---

## 5. Sub-500ms Minimum Viable Stack (bridge-in-loop, Nathan's constraints)

This assumes the two fixes from `voice-latency-measurements.md` are shipped first (stream_event delta parsing + disable extended thinking).

```
[User stops speaking]
        │
        ▼  ~50ms
[Silero VAD + SmartTurn v3 end-of-speech]
        │
        ▼  ~100ms (already streaming via WebSocket)
[gpt-4o-transcribe Realtime → final TranscriptionFrame]
        │
        ▼  ~0ms (fire on final transcript, not VAD silence — Rec. 2)
[BridgeLLMService → bridge policy/budget/audit → UNIX socket]
        │  5ms overhead (measured)
        ▼
[Persistent claude subprocess — already booted — Rec. 1]
        │  ~0ms spawn cost (process pre-warmed at call connect)
        ▼  350–600ms (Claude Haiku 4.5, extended thinking OFF)
[Claude TTFT — first token via stream_event delta]
        │
        ▼  ~150ms (sentence boundary aggregation)
[First sentence boundary → CartesiaTTSService]
        │  40–90ms TTFB (Cartesia Sonic-3)
        ▼
[First audio byte → Twilio → user hears response]

Total (P50):
  50ms  VAD
+ 100ms STT final
+   0ms fire-on-final-transcript gain
+   5ms bridge overhead
+   0ms persistent subprocess spawn
+ 450ms Claude TTFT (Haiku, no thinking, P50)
+  75ms first-sentence aggregation
+  65ms Cartesia TTFB
+  50ms Twilio network
─────────────────────────────────────────────
= ~795ms P50

With speculative preemptive generation (Rec. 2) overlapping last 300ms of user speech:
= ~495ms effective perceived latency P50
```

**Key dependencies for this diagram to hold:**
1. Extended thinking disabled (haiku-4-5 without `20251001` suffix, or `thinking: disabled` via API) — already identified in measurements doc
2. `stream_event` text deltas consumed (already identified in measurements doc)
3. TTS swap to Cartesia (from prior research Round 2)
4. Persistent subprocess (Rec. 1, new in this pass)
5. Fire on STT final transcript (Rec. 2, new in this pass)

---

## 6. Can We Actually Do Sub-300ms? Honest Answer

**With bridge in loop: no, not reliably.**

The hard floors are:
- Claude TTFT (Haiku 4.5): 350–600ms API-measured. This is the Anthropic network + inference time. Non-negotiable.
- Network RTT to Anthropic API: ~40–80ms (US-based). Unavoidable.
- Bridge processing (policy + audit + budget): ~5ms. Negligible.
- TTS TTFB (Cartesia): 40–90ms. Floor.

Even at best case (350ms Claude TTFT + 40ms Cartesia + 40ms network + 50ms VAD + 100ms STT), the floor is ~580ms. This is for a response where STT final fires immediately and the persistent subprocess is warmed.

The **500–700ms range is the realistic floor with bridge in loop, bridge on the same continent as the API, and no speculative generation**. With speculative generation (Rec. 2) overlapping the last 300–400ms of user speech with the Claude API TTFT, perceived latency can be pushed to **200–400ms** — but this requires discarding Claude calls when the transcript changes (some % of turns still hit the full 500–700ms).

**Sub-300ms with bridge in loop requires:**
- Co-locating the bridge in the same datacenter as Anthropic's API (not possible — Anthropic's API is closed infrastructure)
- OR a speculative generation hit rate of ~90%+ (requires short, predictable user utterances)
- OR dropping Claude in favor of Moshi/GPT-4o audio — which violates the hard constraint

**Honest verdict:** 500–700ms P50 is achievable with the full stack described above. Sub-500ms is achievable if preemptive generation has a reasonable hit rate (>60% of turns). Sub-300ms is not achievable with bridge in loop on today's infrastructure.

For comparison: Vapi achieves 465ms P50 with Groq Llama 4 (70–150ms TTFT) + AssemblyAI (90ms STT) + ElevenLabs Flash v2.5. Their latency advantage is almost entirely explained by the LLM TTFT difference: Groq's Llama 4 at 70–150ms vs Claude Haiku at 350–600ms. This gap exists because Groq uses custom inference hardware (LPUs). There is no API-accessible Claude inference with Groq-class latency.

---

## References

- Claude Agent SDK sessions docs: https://code.claude.com/docs/en/agent-sdk/sessions (retrieved 2026-04-22)
- `--input-format stream-json` undocumented: https://github.com/anthropics/claude-code/issues/24594 (retrieved 2026-04-22)
- Persistent subprocess stream-json pattern: https://dev.to/jungjaehoon/why-claude-code-subagents-waste-50k-tokens-per-turn-and-how-to-fix-it-41ma (retrieved 2026-04-22)
- Elixir Agent SDK persistent session docs: https://hexdocs.pm/claude_agent_sdk/ClaudeAgentSDK.Streaming.html (retrieved 2026-04-22)
- LiveKit preemptive_generation: https://docs.livekit.io/agents/logic-structure/sessions/ (retrieved 2026-04-22)
- Pipecat preemptive speech issue #3321: https://github.com/pipecat-ai/pipecat/issues/3321 (retrieved 2026-04-22)
- HuggingFace voice latency playbook: https://huggingface.co/blog/dvalle08/voice-agent-latency-playbook (retrieved 2026-04-22)
- Cresta production latency engineering: https://cresta.com/blog/engineering-for-real-time-voice-agent-latency (retrieved 2026-04-22)
- Anthropic prompt caching min token limits: https://platform.claude.com/docs/en/build-with-claude/prompt-caching (retrieved 2026-04-22)
- Anthropic prompt caching 2026 guide: https://aicheckerhub.com/anthropic-prompt-caching-2026-cost-latency-guide (retrieved 2026-04-22)
- Moshi architecture + 200ms latency: https://github.com/kyutai-labs/moshi (retrieved 2026-04-22)
- Moshi paper (160ms theoretical): https://arxiv.org/abs/2410.00037 (retrieved 2026-04-22)
- Parallel SLM+LLM (WebRTC.ventures): https://webrtc.ventures/2025/06/reducing-voice-agent-latency-with-parallel-slms-and-llms/ (retrieved 2026-04-22)
- Vapi 465ms stack (AssemblyAI): https://www.assemblyai.com/blog/how-to-build-lowest-latency-voice-agent-vapi (retrieved 2026-04-22)
- LLM hedging production evidence: https://cresta.com/blog/engineering-for-real-time-voice-agent-latency (retrieved 2026-04-22)
- HF_HUB_OFFLINE Pipecat cold start fix: https://github.com/kwindla/macos-local-voice-agents (retrieved 2026-04-22)
- Context window compression 2026: https://zylos.ai/research/2026-02-28-ai-agent-context-compression-strategies (retrieved 2026-04-22)
- ArXiv voice agent telecom paper: https://arxiv.org/abs/2508.04721 (retrieved 2026-04-22)
- Pre-rendered audio session.say(): https://huggingface.co/blog/dvalle08/voice-agent-latency-playbook (retrieved 2026-04-22)
- Replicant conversational covers: https://www.replicant.com/blog/voice-ai-latency-demo-vs-reality (retrieved 2026-04-22)
- Speechmatics FEOU (force end-of-utterance): https://www.speechmatics.com/company/articles-and-news/you-cant-hurry-love-but-you-can-hurry-final-transcripts (retrieved 2026-04-22)
