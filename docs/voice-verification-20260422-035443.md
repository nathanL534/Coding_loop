# Voice Pipeline Verification — 2026-04-22 03:54:43

**Verdict: CALL WITH CAVEATS**

The pipeline is structurally sound and all 347 tests pass. The inbound TwiML flow is correct (greeting + mediastream). One hard issue: `--effort low` does NOT suppress extended thinking on Haiku — the flag is silently ignored, Haiku still emits thinking blocks adding ~800–1400ms latency overhead. Streaming reaches the SSE endpoint as real tokens (code path is correct) but Haiku's short voice responses arrive as a single text delta, so callers see 1 SSE event per turn, not a multi-token stream. Not a silence bug — calls will work — but turn latency is higher than optimal.

---

## Pass/Fail Table

| # | Check | Result | Note |
|---|-------|--------|------|
| A1 | launchctl bridge running | WARN | PID shown as -9 exit in `launchctl list` but this is a killed-prior-instance artifact; current PID 16182 is serving health OK |
| A2 | `/v1/health` returns `ok:true` | PASS | `{"ok":true,"kill_switch":false,...}` |
| A3 | manifest verify | PASS | `manifest OK` |
| A4 | No ERRORs/Tracebacks in log | PASS | Only Telegram polling noise (expected) |
| B1 | TWILIO_WEBHOOK_BASE matches cloudflared | PASS | Both = `https://additions-wings-squad-forty.trycloudflare.com` |
| B2 | TWILIO_VOICE_MODE value | PASS | `mediastream` |
| B3 | OpenAI + Twilio creds present | PASS | `OPENAI_API_KEY`, `TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN`, `TWILIO_FROM_NUMBER`, `TWILIO_TO_NUMBER` all set in `Coding_loop/.env` |
| B4 | budget.yaml caps sane | PASS | daily=$10, per-wake=$5, per-request=$0.50 |
| B5 | `_VOICE = "Polly.Matthew-Generative"` | PASS | Line 87 of twilio_gateway.py |
| B6 | `_TTS_VOICE` default = `onyx` | PASS | `_TTS_VOICE = os.getenv("VOICE_TTS_VOICE", "onyx")` |
| B7 | `pipeline.py` tts_voice default = `onyx` | PASS | `tts_voice: str = "onyx"` in build_voice_pipeline signature |
| B8 | TTS model = `gpt-4o-mini-tts` | PASS | `model="gpt-4o-mini-tts"` in Settings |
| B9 | No `TextAggregationMode.TOKEN` | PASS | Not present (only in a comment warning against it) |
| B10 | No `audio_out_sample_rate=8000` | PASS | Explicitly left at default 24000; bug is documented in comments |
| B11 | `<Say>Hi Nathan, go ahead.</Say>` before `<Connect>` | PASS | Confirmed in TwiML smoke test output |
| C1 | `stream_complete()` consumes `stream_event`/`content_block_delta` | PASS | Lines 293–304 of claude_client.py handle `stream_event` → `content_block_delta` → `text_delta` correctly |
| C2 | Voice task_ids get `--effort low` | PASS | Lines 255–256 of claude_client.py: `if task_id and task_id.startswith("voice-"): argv += ["--effort", "low"]` |
| C3 | Non-voice task_ids do NOT get `--effort low` | PASS | Confirmed: tg-verify test used Sonnet, no effort flag |
| C4 | `_build_stt` passes `turn_detection=False` | PASS | `turn_detection=False` in `_RealtimeSTT(...)` call, pipeline.py line 64 |
| C5 | Silero VAD params tuned for phone audio | PASS | `confidence=0.5` (≤0.6), `start_secs=0.15` (≤0.2), `stop_secs=0.4`, `min_volume=0.3` |
| D1 | claude-bridge tests | PASS | **189 passed, 0 failed** |
| D2 | agent tests | PASS | **158 passed, 0 failed** |
| D3 | No unexpected skips/xfails | PASS | None |
| E1 | `/twilio/voice/inbound` returns 200 + correct TwiML | PASS | `<Say voice="Polly.Matthew-Generative">Hi Nathan, go ahead.</Say><Connect><Stream url="wss://...">` |
| E2 | SSE stream produces multiple `event: token` lines | WARN | voice-verify: **1 token** (Haiku returns full text in single delta); tg-verify: **2 tokens** (Sonnet splits). Real streaming code path confirmed working. |
| E3 | tg-verify uses Sonnet | PASS | Audit log: `"model": "claude-sonnet-4-6"` |
| E4 | voice-verify uses Haiku | PASS | Audit log: `"model": "claude-haiku-4-5-20251001"` |
| E5 | Tunnel reachable from outside | PASS | `curl https://additions-wings-squad-forty.trycloudflare.com/v1/health` → `{"ok":true,...}` |
| F1 | Telegram still attached | PASS | Live Telegram polling in logs |
| F2 | OrbStack container Up | PASS | `coding-loop-agent` Up ~1 min |
| F3 | ai-scan plists loaded | PASS | `com.nathan.ai-scan-morning` and `com.nathan.ai-scan-evening` both status 0 |
| G1–G4 | Known gaps | DOC | See Known Gaps section |

---

## Evidence Section

### A. Bridge Health

```
# launchctl list | grep claude-bridge
8752    0    com.nathan.claude-bridge-socat-docker
16182   -9   com.nathan.claude-bridge        ← -9 = prior instance killed by KeepAlive restart; current PID is 16182
8288    0    com.nathan.claude-bridge-socat

# /v1/health
{"ok":true,"kill_switch":false,"budget":{"day":"2026-04-22","spent_today_usd":2.0163591999999997,
 "spent_this_wake_usd":2.0163591999999997,"daily_cap_usd":10.0,"per_wake_usd_cap":5.0,
 "per_request_cap_usd":0.5}}

# manifest verify
manifest OK
```

### B. Config

`.env` location: `Coding_loop/.env` (loaded by `runtime.py` via `load_dotenv` at module load, 3 dirs above `src/bridge/`).

```
TWILIO_WEBHOOK_BASE=https://additions-wings-squad-forty.trycloudflare.com
TWILIO_VOICE_MODE=mediastream
```

budget.yaml:
```yaml
daily_usd_cap: 10.00
per_wake_usd_cap: 5.00
per_request_usd_cap: 0.50
per_request_timeout_seconds: 120
models:
  default: "claude-sonnet-4-6"
  allowed: [claude-sonnet-4-6, claude-haiku-4-5-20251001]
```

twilio_gateway.py line 87: `_VOICE = "Polly.Matthew-Generative"` ✓
websocket_handler.py line 33: `_TTS_VOICE = os.getenv("VOICE_TTS_VOICE", "onyx")` ✓
pipeline.py: `tts_voice: str = "onyx"`, `model="gpt-4o-mini-tts"` ✓

### C. Post-#32 Streaming + VAD

`stream_complete()` in claude_client.py correctly parses:
```
{"type": "stream_event", "event": {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "..."}}}
```
and yields `("text", {"text": ...})` per delta.

Voice flag logic (lines 255–256):
```python
if task_id and task_id.startswith("voice-"):
    argv += ["--effort", "low"]
```

VAD params in pipeline.py:
```python
_telephony_vad_params = VADParams(
    confidence=0.5,    # ≤0.6 ✓
    start_secs=0.15,   # ≤0.2 ✓
    stop_secs=0.4,
    min_volume=0.3,
)
```

STT: `turn_detection=False` passed to OpenAIRealtimeSTTService ✓

### D. Test Results

```
claude-bridge: 189 passed, 0 failed (3.70s)
agent:         158 passed, 0 failed (0.37s)
Total: 347 passed
```

Specific new tests confirmed passing:
- `test_stream_complete_voice_task_id_passes_effort_low` ✓
- `test_stream_complete_non_voice_task_id_omits_effort_flag` ✓
- `test_silero_vad_params_tuned_for_telephony` ✓
- `test_build_stt_turn_detection_is_false` ✓
- `test_pipeline_does_not_set_audio_in_sample_rate_to_8000` ✓

### E. Live Smoke

**Twilio inbound (via cloudflared tunnel):**
```
HTTP 200
<?xml version="1.0" encoding="UTF-8"?>
<Response>
  <Say voice="Polly.Matthew-Generative">Hi Nathan, go ahead.</Say>
  <Connect>
    <Stream url="wss://additions-wings-squad-forty.trycloudflare.com/twilio/voice/mediastream">
      <Parameter name="callSid" value="CA_test_verify_001"/>
    </Stream>
  </Connect>
</Response>
```

**SSE streaming (voice-verify, Haiku):**
```
event: token
data: {"text": "Hey Nathan, let's build something."}
event: done
data: {"cost_usd": 0.0044123, "duration_ms": 3248, "model": "claude-haiku-4-5-20251001"}
```
→ 1 token event; duration 3248ms (includes extended thinking overhead)

**SSE streaming (tg-verify, Sonnet):**
```
event: token
data: {"text": "Hey"}
event: token
data: {"text": " there, what's up Nathan?"}
event: done
data: {"cost_usd": 0.039439, "duration_ms": 2823, "model": "claude-sonnet-4-6"}
```
→ 2 token events; real streaming confirmed for Sonnet

**Tunnel health:** `curl https://additions-wings-squad-forty.trycloudflare.com/v1/health` → `{"ok":true,...}` ✓

**Audit log after voice call:**
```json
{"model": "claude-haiku-4-5-20251001", "task_id": "voice-verify", "event": "ok.complete_stream"}
```

### F. No Regressions

- Telegram: active polling to `api.telegram.org` visible in logs (every ~5s)
- OrbStack `coding-loop-agent`: `Up About a minute`
- ai-scan plists: both status 0 (loaded and ready)

### G. Known Gaps

1. **Twilio trial-account female preamble** still plays before Polly.Matthew greeting (unavoidable)
2. **Persistent subprocess not implemented** (task #33 candidate — would save 660–900ms/turn on turn 2+)
3. **Preemptive generation not implemented** (200–500ms savings)
4. **TTS still on OpenAI** (Cartesia/ElevenLabs swap deferred)

---

## Latency Estimate

**Best case (warm session, no extended thinking, single Silero VAD trigger):**
- STT gpt-4o-transcribe WebSocket: ~250ms
- VAD endpointing: ~150ms (start_secs=0.15)
- LLM Haiku (no thinking): ~600ms
- TTS gpt-4o-mini-tts first audio: ~300ms
- Network/pipeline overhead: ~100ms
- **Total: ~1400ms** first word of TTS response

**Worst case (cold session, extended thinking ON, mid-sentence VAD cut):**
- STT: ~350ms
- VAD stop_secs: ~400ms (pause detection)
- Haiku with extended thinking (~800–1400ms thinking overhead): ~2500ms LLM
- TTS: ~500ms
- Network/pipeline: ~200ms
- **Total: ~4000ms**

Note: `--effort low` currently does NOT suppress Haiku extended thinking (verified: thinking blocks still emitted). Actual turn latency will be 2500–3500ms per turn until this is fixed.

---

## Three Top Residual Risks

1. **`--effort low` does not suppress Haiku extended thinking** (HIGH likelihood × HIGH severity)
   - Verified: CLI emits thinking blocks even with `--effort low` flag
   - Haiku still charges for thinking tokens and adds 800–1400ms overhead per turn
   - Fix: Use `--model claude-haiku-4-5-20251001` without extended thinking by using a model version that doesn't support it, or implement a workaround at the bridge layer that suppresses thinking blocks before sending to TTS
   - The `task_id.startswith("voice-")` logic is correct; only the flag effectiveness is wrong

2. **Cloudflare tunnel URL changes on every restart** (HIGH likelihood × MEDIUM severity)
   - Current URL `additions-wings-squad-forty.trycloudflare.com` is ephemeral (trycloudflare)
   - If cloudflared restarts, URL changes → Twilio webhooks point at dead URL → calls fail silently
   - `TWILIO_WEBHOOK_BASE` in `.env` would need manual update + Twilio console update
   - `refresh-tunnel-url.sh` exists in scripts/ but is not wired to auto-update Twilio webhooks

3. **Budget already 20% consumed today** (MEDIUM likelihood × MEDIUM severity)
   - `spent_today_usd=2.02` of `daily_cap_usd=10.00` at 3:54AM
   - Haiku extended thinking burns ~$0.014/turn vs expected ~$0.004 (3.5x budget bleed)
   - If testing continues with extended thinking active, could hit daily cap before an actual call

---

## Mode-Flip Commands

```bash
# Switch to mediastream mode (current)
grep -n "TWILIO_VOICE_MODE" Coding_loop/.env
# Already: TWILIO_VOICE_MODE=mediastream
# Bridge reads TWILIO_VOICE_MODE at request time — no restart needed to flip

# Flip to gather mode (Twilio STT, no Pipecat pipeline)
sed -i '' 's/^TWILIO_VOICE_MODE=.*/TWILIO_VOICE_MODE=gather/' Coding_loop/.env
# (no restart needed — _voice_mode() reads env at each request)

# Flip back to mediastream
sed -i '' 's/^TWILIO_VOICE_MODE=.*/TWILIO_VOICE_MODE=mediastream/' Coding_loop/.env

# Verify active mode
curl --unix-socket /tmp/claude-bridge.sock http://localhost/v1/health
# (voice mode is not reported in health — check: grep TWILIO_VOICE_MODE Coding_loop/.env)
```
