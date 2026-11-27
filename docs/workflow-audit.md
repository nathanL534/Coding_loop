# Workflow Audit — Coding_loop End-to-End

**Date:** 2026-04-22  
**Auditor:** Claude Sonnet 4.6 (read-only)  
**Scope:** Full end-to-end message flow — Telegram, Twilio voice, and autonomous/heartbeat — from external channel through bridge to Claude and back.

---

## Docs available at audit time

| Doc | Status |
|-----|--------|
| `docs/ARCHITECTURE.md` | Present |
| `docs/SECURITY.md` | Present |
| `docs/PHASES.md` | Present |
| `docs/OPERATIONS.md` | Present |
| `docs/bridge-tcp-security-review.md` | Present (written by bridge-fix agent) |
| `docs/TELEGRAM.md` | Present (written by Telegram-wire agent) |
| `docs/TWILIO.md` | Present (written by Twilio-scaffold agent) |
| `docs/gateway-coexistence-review.md` | Present (written by gateway-coexistence agent) |
| `docs/voice-integration-research.md` | **MISSING** |

---

## In-flight git changes (unstaged/untracked at audit time)

The following files are mid-edit or newly created and not yet committed:

- `agent/src/agent/bridge_client.py` — modified (Unix socket → TCP `host.docker.internal:7888`)
- `docker-compose.yml` — modified (fixed-subnet bridge network, socat TCP proxy, `internal:true`)
- `claude-bridge/config.example.toml` — modified (socat plist reference, `[twilio]` stub)
- `claude-bridge/launchd/com.nathan.claude-bridge.plist` — modified
- `claude-bridge/pyproject.toml` — modified (Twilio/voice optional deps added)
- `claude-bridge/src/bridge/runtime.py` — new (Telegram wiring layer)
- `claude-bridge/src/bridge/twilio_gateway.py` — new (Twilio scaffold)
- `claude-bridge/tests/test_runtime.py` — new
- `claude-bridge/tests/test_twilio_gateway.py` — new
- `claude-bridge/launchd/com.nathan.claude-bridge-telegram.plist` — new
- All four new `docs/*.md` files — new

The docker-compose.yml migration from Unix socket to TCP (`172.100.0.1:7888`) is complete in the file but the socat plist (`com.nathan.claude-bridge-socat-docker.plist`) referenced in the compose comment must also exist and be loaded for the bridge to be reachable. That plist was not found in the repo at audit time — see gap table.

---

## 1. End-to-end trace — inbound text message via Telegram

**Preconditions:** bridge running via `com.nathan.claude-bridge-telegram.plist` → `bridge.runtime`; container running with `AGENT_MODE=listen`.

| Step | Action | File / Function | Exists? | Tested? | Trust side |
|------|--------|----------------|---------|---------|------------|
| 1 | Nathan types message in Telegram and sends to bot | Telegram cloud (external) | N/A | N/A | Untrusted external |
| 2 | Telegram delivers update to bridge via `getUpdates` long-poll | `python-telegram-bot` library, invoked by `TelegramGateway.start()` → `self._app.updater.start_polling()` | `telegram_gateway.py:175-178` | Indirectly via mock in `test_runtime.py` | Host / trusted |
| 3 | `TelegramGateway._on_text()` checks `_is_allowed(update)` against `allowed_user_id`; non-matching updates are silently dropped and logged | `telegram_gateway.py:93-110` | Yes | Not directly unit-tested (no test for `_on_text` path) | Host / trusted |
| 4 | `inbox_token = secrets.token_urlsafe(24)` generated; `InboxMessage(chat_id, user_id, text, ts, inbox_token)` placed on `self._inbox` asyncio.Queue | `telegram_gateway.py:103-109` | Yes | No dedicated unit test | Host / trusted |
| 5 | Bridge runtime has wired `state.inbox_queue = gw.inbox()` and `state.valid_inbox_tokens` is a `set[str]` | `runtime.py:67` | Yes | `test_runtime.py::test_attach_telegram_wires_state_with_valid_creds` | Host / trusted |
| 6 | Container (AGENT_MODE=listen) calls `GET /v1/inbox?timeout=25` via `BridgeClient.inbox()` over TCP to `http://172.100.0.1:7888` | `bridge_client.py:121-124`; `main.py:298-324` (inbox endpoint) | Yes | No container-side integration test with real bridge; `test_integration.py` does not exercise inbox path end-to-end | Untrusted (container) → Trusted (bridge) boundary |
| 7 | Bridge `/v1/inbox` handler: kill switch checked; `asyncio.wait_for(q.get(), timeout=...)` blocks until message arrives; on receipt adds `inbox_token` to `state.valid_inbox_tokens`; returns JSON `{msg: {chat_id, user_id, text, ts, inbox_token}}` | `main.py:297-324` | Yes | `test_integration.py::test_notify_503_without_gateway` indirectly tests gateway-not-attached path; no test for inbox with attached gateway | Host / trusted |
| 8 | Container `agent/main.py::listen()` receives `msg`; extracts `msg["text"]` and `msg.get("inbox_token")` | `agent/main.py:43-55` | Yes | No test for listen mode | Untrusted (container) |
| 9 | Container builds prompt (raw text, no system override in listen mode) | `agent/main.py:49` | Yes | No test | Untrusted (container) |
| 10 | Container calls `BridgeClient.complete(prompt=text, inbox_token=..., cost_estimate_usd=0.05)` → `POST /v1/complete` | `bridge_client.py:54-97` | Yes | `test_bridge_client.py` (mocked bridge) | Untrusted → Trusted boundary |
| 11 | Bridge `/v1/complete`: `_is_user_initiated(body)` checks `body.inbox_token in state.valid_inbox_tokens`; match → discards token (single-use), `is_autonomous=False` | `main.py:143-156` | Yes | `test_integration.py::test_container_cannot_claim_user_initiated_without_token` | Host / trusted |
| 12 | Bridge: kill switch checked (first check) | `main.py:181-184` | Yes | `test_integration.py::test_complete_blocked_by_kill_switch` | Host / trusted |
| 13 | Bridge: `_manifest_diffs(state)` re-verifies protected files against `safety/manifest.sha256`; 403 if mismatch | `main.py:187-195` | Yes | `test_integration.py::test_complete_rejects_on_manifest_tamper` | Host / trusted |
| 14 | Bridge: `policy.evaluate(requested_model, container_system, requested_tools, is_autonomous)` → checks model allowlist, wraps container system in `<agent-hint>`, prepends META_SYSTEM_PROMPT, filters tools | `policy.py:75-122` | Yes | `test_policy.py`, `test_integration.py::test_complete_happy_path` | Host / trusted |
| 15 | Bridge: `budget.reserve(cost_estimate_usd)` atomically increments daily + wake spend, raises `BudgetExceeded` (→ 402) if over cap | `budget.py:100-126` | Yes | `test_budget.py`, `test_integration.py::test_complete_rejects_over_per_request_cap` | Host / trusted |
| 16 | Bridge: kill switch re-checked immediately before subprocess spawn (TOCTOU close) | `main.py:222-228` | Yes | `test_integration.py::test_kill_switch_toctou_refund` | Host / trusted |
| 17 | Bridge: `claude.complete(...)` spawns `claude -p <prompt> --output-format json --model <model> --append-system-prompt <META+agent-hint> --allowed-tools <names>` subprocess | `claude_client.py:48-91` | Yes | Mocked in integration tests; no subprocess execution test | Host / trusted |
| 18 | `claude` CLI reads OAuth from macOS Keychain, calls Anthropic API, returns JSON on stdout | Claude Code CLI (external to this repo) | N/A — external dependency | N/A | Host / trusted |
| 19 | Bridge: subprocess stdout parsed; `ClaudeResult` returned | `claude_client.py:78-92` | Yes | Mocked in tests | Host / trusted |
| 20 | Bridge: `budget.settle(reserved, actual)` trues up spend; delta applied | `budget.py:128-138` | Yes | `test_budget.py` | Host / trusted |
| 21 | Bridge: `audit.write(event="ok.complete", ...)` — JSON line, fsynced | `audit.py:39-73`; `main.py:251-259` | Yes | `test_audit.py`, `test_integration.py::test_container_cannot_claim_user_initiated_without_token` | Host / trusted |
| 22 | Bridge returns `CompleteResponse(request_id, content, model, cost_usd, duration_ms)` to container | `main.py:261-267` | Yes | `test_integration.py::test_complete_happy_path` | Host / trusted |
| 23 | Container extracts `res.content`, calls `BridgeClient.notify(res.content)` → `POST /v1/notify {text: ...}` | `agent/main.py:52-53`; `bridge_client.py:99-101` | Yes | No end-to-end test | Untrusted → Trusted boundary |
| 24 | Bridge `/v1/notify`: kill switch checked; calls `state.notify_callable(body.text)` which is `TelegramGateway.send()` | `main.py:286-295`; `telegram_gateway.py:156-158` | Yes | `test_integration.py::test_notify_503_without_gateway` (negative path); no test for positive path with gateway wired | Host / trusted |
| 25 | `TelegramGateway.send()` calls `self._app.bot.send_message(chat_id=self._allowed, text=text)` via python-telegram-bot to Telegram Bot API | `telegram_gateway.py:156-158` | Yes | Not tested (would require real/mocked Bot API) | Host / trusted |
| 26 | Telegram delivers message to Nathan's Telegram client | Telegram cloud | N/A | N/A | External |

**Note on rate limiter:** `RateLimiter` is defined in `ratelimit.py` and configured in `budget.yaml` (`requests_per_hour: 60`, `burst: 10`), but it is **not wired into `/v1/complete` or any endpoint in `main.py`**. The rate limits are loaded into `BudgetConfig` but never instantiated into a `RateLimiter` object in `build_app()`. This is a gap — rate limiting is not enforced despite being in the PHASES.md Phase 1 checklist.

---

## 2. End-to-end trace — inbound Twilio voice call

**Status: DESIGN / NON-FUNCTIONAL SCAFFOLD.** `verify_twilio_signature()` raises `NotImplementedError`. Router is not mounted in `main.py`. This trace represents the intended flow per `docs/TWILIO.md`.

**Precondition:** `[twilio]` section in `config.toml`; router mounted in `main.py`; `verify_twilio_signature()` implemented; public HTTPS webhook URL configured.

| Step | Action | File / Function | Exists? | Tested? | Trust side |
|------|--------|----------------|---------|---------|------------|
| 1 | Nathan dials Twilio number from allowed mobile | PSTN / Twilio cloud | N/A | N/A | Untrusted external (pre-validation) |
| 2 | Twilio sends `POST /twilio/voice/inbound` to bridge public webhook URL with `From`, `CallSid`, `CallStatus` | External Twilio cloud | N/A | N/A | Untrusted external |
| 3 | `verify_twilio_signature(request, config)` validates HMAC-SHA1 X-Twilio-Signature; returns 403 TwiML on failure | `twilio_gateway.py:102-123` | **STUB — raises NotImplementedError** | Negative stub test only | Host / trusted |
| 4 | Kill switch check via `gw_state.kill_switch.check()` | `twilio_gateway.py:258-262` | Yes (stub calls it) | Indirectly (kill switch unit-tested) | Host / trusted |
| 5 | Caller-ID check: `From in config.allowed_caller_ids`; TwiML hangup if not | `twilio_gateway.py:264-268` | Yes (stub calls it) | No test | Host / trusted |
| 6 | `inbox_token = secrets.token_urlsafe(24)` generated; `CallSid → asyncio.Queue` stored in `gw_state.pending_voice` | `twilio_gateway.py` — Step 4 of stub docstring | **STUB — not implemented** | No | Host / trusted |
| 7 | Bridge returns TwiML `<Gather input="speech" action="/twilio/voice/speech">` with greeting | `_gather_twiml()` at `twilio_gateway.py:174-187` | Yes (returned by stub) | No | Host / trusted |
| 8 | Twilio records Nathan's speech (STT) and POSTs to `/twilio/voice/speech` with `SpeechResult`, `CallSid`, `Confidence` | Twilio cloud | N/A | N/A | Untrusted external |
| 9 | Repeat: `verify_twilio_signature`, kill switch, caller allowlist (defence-in-depth) | `twilio_gateway.py::voice_speech` stub | **STUB — verify not called** | No | Host / trusted |
| 10 | **trust_level assignment:** SpeechResult wrapped: `<untrusted source="twilio-call">{SpeechResult}</untrusted>` with `trust_level="untrusted"` | Step 4-5 of `voice_speech` docstring | **STUB — logged but not pushed** | No | Host / trusted |
| 11 | `InboxMessage(text=wrapped, inbox_token=..., trust_level="untrusted")` pushed to `gw_state.inbox_queue`; token registered in `state.valid_inbox_tokens` | `twilio_gateway.py` step 5-6 docstring | **STUB — not implemented** | No | Host / trusted |
| 12 | Bridge returns `_THINKING_TWIML` while polling `pending_voice[CallSid]` | `twilio_gateway.py` step 7 docstring | **STUB — returns hardcoded** | No | Host / trusted |
| 13 | Container long-polls `/v1/inbox`; receives voice message (trust_level=untrusted, wrapped in `<untrusted>` tag) | `main.py::inbox` (shared endpoint) | Endpoint exists; Twilio path not wired | No | Untrusted (container) |
| 14 | Container calls `POST /v1/complete` with `inbox_token` | Same path as Telegram (steps 11-21 of Telegram trace) | Endpoint exists | Tested for Telegram; not for Twilio | Untrusted → Trusted boundary |
| 15 | Bridge writes reply to `pending_voice[CallSid]` queue | Not implemented | No | No | Host / trusted |
| 16 | `/twilio/voice/speech` poll unblocks; returns TwiML `<Say>{reply}</Say><Hangup/>` | Not implemented | No | No | Host / trusted |
| 17 | Twilio reads reply aloud via Polly TTS; Nathan hears response; call hangs up | Twilio cloud | N/A | N/A | External |
| 18 | `POST /twilio/voice/status`: bridge settles budget, cleans up `pending_voice[CallSid]`, writes audit entry | `twilio_gateway.py::voice_status` stub | Stub present; audit write and budget settle **not implemented** | Stub test only | Host / trusted |

**Key observation on trust_level:** The trust_level assignment (step 10) is the most critical security step for voice. STT output is attacker-controlled. The current stub logs the wrap intent but does not execute it. Until step 10 is real code, voice transcripts would be pushed as untrusted-tagged text — but the wrapping is not enforced at the code level.

---

## 3. End-to-end trace — autonomous / heartbeat outbound

**Precondition:** Container running in `AGENT_MODE=heartbeat` (cron/launchd-triggered) without a Telegram message in the inbox.

| Step | Action | File / Function | Exists? | Tested? | Trust side |
|------|--------|----------------|---------|---------|------------|
| 1 | `scripts/heartbeat.sh` or launchd cron fires `docker exec coding-loop-agent python -m agent.main` with `AGENT_MODE=heartbeat` | `scripts/heartbeat.sh` (exists per OPERATIONS.md) | Referenced; not read | N/A | Host / trusted |
| 2 | `agent/main.py::heartbeat()` called; creates `BridgeClient`, calls `bridge.health()` | `agent/main.py:60-78`; `bridge_client.py:41-47` | Yes | `test_heartbeat.py` | Untrusted (container) |
| 3 | Bridge `/v1/health` returns `{ok:true, kill_switch:false, budget:{...}}`; if kill_switch active, heartbeat exits immediately | `main.py:161-167`; `heartbeat.py:63-66` | Yes | `test_integration.py::test_health_ok` | Trusted → Untrusted (return) |
| 4 | `heartbeat.run_once()` drains inbox with short poll (`timeout=0.5`) to process any queued Telegram messages | `heartbeat.py:70-87` | Yes | `test_heartbeat.py` | Untrusted (container) |
| 5 | Container calls `POST /v1/complete` with task prompt; **no `inbox_token`** → bridge treats as autonomous | `heartbeat.py:79-85`; `main.py:178` (`_is_user_initiated` returns False) | Yes | `test_integration.py::test_container_cannot_claim_user_initiated_without_token` confirms bogus token treated as autonomous | Untrusted → Trusted boundary |
| 6 | Bridge's `policy.evaluate(is_autonomous=True)` enforces tighter model allowlist: `claude-opus-4-7` is denied for autonomous mode | `policy.py:93-100`; `budget.yaml` `denied_for_autonomous` list | Yes | `test_policy.py` | Host / trusted |
| 7 | Budget reserve, kill switch re-check, manifest verify — same as steps 12-16 of Telegram trace | `main.py:215-228` | Yes | `test_integration.py` | Host / trusted |
| 8 | Claude subprocess invoked; result returned | `claude_client.py` | Yes | Mocked | Host / trusted |
| 9 | Budget settle, audit write | `main.py:249-260` | Yes | `test_audit.py` | Host / trusted |
| 10 | Container calls `POST /v1/notify` to send task result back to Nathan | `heartbeat.py:85`; `bridge_client.py:99-101` | Yes | No positive-path test | Untrusted → Trusted boundary |
| 11 | Bridge `/v1/notify` → `TelegramGateway.send()` → Nathan receives message in Telegram | `main.py:286-295` | Yes | Negative path tested; positive path not | Host / trusted |
| 12 | Heartbeat saves `AgentState` to `/data/state.json` (atomic replace) | `heartbeat.py:119-122`; `state.py:34-38` | Yes | `test_heartbeat.py`, `test_state.py` | Untrusted (container) |
| 13 | Container process exits; docker cleans up | `agent/main.py:89` (`asyncio.run(runner())`) | Yes | N/A | Untrusted (container) |

**Approval path (when heartbeat triggers a risky action):**
When the container calls `POST /v1/approve-required {action, reason, cost_estimate_usd}`:
- Bridge `ApprovalQueue.request()` creates a `Future`, calls the notifier (→ `TelegramGateway.push_approval()`), which sends the approval prompt to Nathan's Telegram.
- Nathan replies `/yes <id>` or `/no <id>`.
- `TelegramGateway._on_yes/_on_no()` → `approvals.resolve(req_id, decision)` → Future is set.
- `/v1/approve-required` returns `{approved: true/false}`.
All steps exist and are tested (`test_approval.py`, `test_integration.py` approval path).

---

## 4. Gaps and risks table

| # | Step in the trace | Gap / Risk | Severity | Owner |
|---|-------------------|-----------|----------|-------|
| G1 | Telegram trace step 6/25 — `/v1/notify` positive path | No unit/integration test that sends notify through a wired gateway and confirms send is called | M | Testing |
| G2 | Telegram trace step 3 — `_on_text` allowed-user check | No unit test directly covering `_on_text` or the `_is_allowed` path for a text message | M | Testing |
| G3 | Telegram trace throughout — rate limiter | `RateLimiter` class exists and config is loaded, but `RateLimiter` is **never instantiated or called** in `main.py`. Phase 1 checklist marks rate limiting as done — it is NOT enforced. An unbounded flood of container `/v1/complete` requests will only hit budget, not the sliding-window limit. | H | `main.py` (protected) |
| G4 | TCP migration — socat launchd plist | `docker-compose.yml` references `com.nathan.claude-bridge-socat-docker.plist` in a comment but no such file exists in the repo. If that plist is not deployed, the container cannot reach the bridge via TCP and every call fails with `BridgeUnavailable`. | H | Ops / plist file creation |
| G5 | TCP migration — pf firewall rule | `bridge-tcp-security-review.md` §3 specifies a `pf` anchor rule blocking container→host except port 7888. No evidence this rule was applied. Without it, a compromised container can reach arbitrary host TCP services. | H | Ops / security |
| G6 | Twilio trace step 3 — signature validation | `verify_twilio_signature()` raises `NotImplementedError`. Any HTTP client that can reach the webhook URL can push forged transcripts, claim `inbox_token`s, and trigger user-initiated agent calls. The function is called in real handlers but the stub skips it. | H | `twilio_gateway.py` |
| G7 | Twilio trace steps 6/10/11/15/16/18 — stubs not implemented | `voice_speech` does not push to inbox queue; `pending_voice` not populated; `originate_outbound_call` raises `NotImplementedError`; budget not settled on call completion; no audit entries for voice. Entire Twilio inbound/outbound flow is non-functional. | H (for Twilio) | `twilio_gateway.py` |
| G8 | Gateway coexistence — `notify_callable` single-slot | If Twilio is enabled while Telegram is also wired, the second gateway to register overwrites `notify_callable`. All `/v1/notify` calls route to only one channel. Per `gateway-coexistence-review.md`, needs `notify_callables: dict` + channel-aware `/v1/notify`. | H | `main.py` (protected) + `runtime.py` |
| G9 | Gateway coexistence — `valid_inbox_tokens` no channel binding | Tokens minted by Twilio can be redeemed in a Telegram context and vice versa. Per coexistence review: `valid_inbox_tokens` should become `dict[str, str]` (token→channel). | M | `main.py` (protected) |
| G10 | Gateway coexistence — `InboxMessage` schema is Telegram-centric | No `source` discriminator field; `chat_id`/`user_id` not present in a Twilio-origin message; container cannot correctly route replies. | M | `telegram_gateway.py`, `main.py` |
| G11 | Twilio audit log | Voice call events (call-started, transcript-received, call-completed) produce no audit entries in the current stub. `SECURITY.md` invariant 7 requires audit log. | M | `twilio_gateway.py` |
| G12 | Container `AGENT_MODE=listen` listen loop — no re-queue on error | If `bridge.complete()` throws (budget exceeded, kill switch, etc.), the Telegram message is silently discarded (exception is logged but message not re-queued). User gets no error response. | M | `agent/main.py` |
| G13 | `ClaudeClient` — cwd and CLAUDE.md ancestor walk | `claude_client.py` warns: "If a malicious/bogus CLAUDE.md is discoverable in the working dir it could outrank META." The bridge subprocess `cwd` must be set to a controlled directory. No `cwd` is set in `asyncio.create_subprocess_exec` call; it inherits the process cwd, which is set by the launchd plist `WorkingDirectory` to the `claude-bridge/` dir. This appears safe but is undocumented as an explicit invariant. | M | `claude_client.py` |
| G14 | `goals.md` placeholder content | `safety/goals.md` contains `<name>` placeholder text. Agent will operate without real user context until filled in. | L | Config/onboarding |
| G15 | `SECURITY.md` egress table not updated | `api.twilio.com` is not listed as DENY in the container egress table. Should be added (it is de-facto denied by `internal:true` network, but the doc is the authoritative reference). | L | `docs/SECURITY.md` (protected) |
| G16 | `docs/voice-integration-research.md` | Listed as expected input doc but does not exist. | L | Documentation |
| G17 | Missing smoke test for TCP bridge path | No test exercises the container `BridgeClient` against a real (or ASGI-mocked) bridge over TCP. All integration tests use ASGI transport directly. The actual `172.100.0.1:7888` path is untested in CI. | M | Testing |
| G18 | `heartbeat.py` — no budget reset before heartbeat | Per-wake budget reset (`BudgetTracker.reset_wake()`) is never called. The container never resets wake spend between heartbeat invocations. If two heartbeats fire in quick succession without a reset, the second may hit `per_wake_cap` prematurely. | M | `heartbeat.py` or `main.py` |
| G19 | Approval notifier is Telegram-only | When `TelegramGateway` is not attached (headless mode), `state.approvals._notifier` is None. Any `/v1/approve-required` call will push to no channel, then time out silently. No fallback or warning. | M | `approval.py` / `runtime.py` |
| G20 | `manifest.sha256` does not include `manifest.py` or `killswitch.py` | Both `manifest.py` and `killswitch.py` are not in `protected-files.txt`. A self-editing agent could modify `manifest.py` to neuter the hash check, or modify `killswitch.py` to neuter the kill switch. These are critical enforcement points. | H | `safety/protected-files.txt` (protected) |

---

## 5. Protected-file impact analysis

### Files in `safety/protected-files.txt` and current design dependencies

| Protected file | What depends on it | Pending changes that need it |
|----------------|-------------------|------------------------------|
| `CLAUDE.md` | Claude Code CLI reads on interactive sessions; behavioral guardrails | No pending changes require editing |
| `safety/allowlist.yaml` | `safety_gate.py` reads; agent uses for pre-flight check | No pending changes require editing |
| `safety/budget.yaml` | `config.py::load_budget()` parses; bridge enforces all caps | No pending changes require editing |
| `safety/protected-files.txt` | `config.py::load_protected_files()`, `manifest.py::_main()` | **Gap G20**: `manifest.py` and `killswitch.py` are missing from this list |
| `claude-bridge/src/bridge/budget.py` | Reserve/settle logic; concurrent safety | No pending changes require editing |
| `claude-bridge/src/bridge/policy.py` | Tool allowlist, system prompt framing, model routing | No pending changes require editing |
| `claude-bridge/src/bridge/audit.py` | fsync'd append-only log | No pending changes require editing |
| `claude-bridge/src/bridge/approval.py` | Approval queue; Future-based; single notifier | No pending changes require editing |
| `claude-bridge/src/bridge/main.py` | FastAPI app; all endpoints; autonomy decision | **TWO PENDING CHANGES NEED MAIN.PY:** |
| | | 1. **Rate limiter wiring (G3):** `RateLimiter` must be instantiated in `build_app()` and called in `/v1/complete`. Requires editing `main.py`. Minimum diff: add `RateLimiter` to `State`, instantiate in `build_app()`, add `await state.rate_limiter.check()` in `complete()`. |
| | | 2. **Gateway coexistence (G8, G9):** `notify_callable` must become `notify_callables: dict`; `valid_inbox_tokens` must become `dict[str, str]`; `/v1/notify` needs channel routing; `/v1/inbox` response needs `source` field. Minimum diff: change two `State` slot types, update `/v1/inbox` to register token→channel, update `/v1/notify` to dispatch via dict. |
| | | 3. **Twilio router mount (G7):** `app.include_router(build_twilio_router(...))` must be added. `TWILIO.md` §prerequisites item 7 explicitly flags this as a one-line protected-file edit requiring human review. |
| `agent/src/agent/safety_gate.py` | Container-side allowlist pre-flight | No pending changes require editing |
| `docs/SECURITY.md` | Security model reference; manifest hashed | **Gap G15:** `api.twilio.com → DENY` should be added to egress table. Requires human review because it is a protected file. |

### Rationale for minimum diffs

- **Rate limiter in `main.py`**: Three-line change: add `self.rate_limiter: RateLimiter | None = None` to `State.__init__`, `state.rate_limiter = RateLimiter(per_hour=..., burst_per_minute=...)` in `build_app()`, `await s.rate_limiter.check()` at top of `complete()`. Does not change any safety invariant.
- **Gateway coexistence in `main.py`**: Additive changes only — new dict type for existing slots, backward-compatible `/v1/notify` body field, token→channel lookup. None of these weaken existing invariants.
- **Twilio router mount in `main.py`**: Feature-flagged (only activates if `[twilio]` in config). Zero impact on existing paths.

---

## 6. Tests needed to claim Phase 1 exit

**Phase 1 exit criteria (from `docs/PHASES.md`):**

| Criterion | Status |
|-----------|--------|
| Bridge `/v1/complete` endpoint on Unix socket | Endpoint exists; now on TCP (bridge still serves on Unix socket, socat translates) — OK |
| Bridge spawns `claude -p` subprocess, streams JSON back | `claude_client.py` exists; `ClaudeResult` parsed; tested via mock |
| Budget enforcement (daily cap) | Exists; unit and integration tested |
| Append-only audit log | Exists; unit tested |
| Rate limiter | **Exists as class; NOT WIRED — fails criterion** |
| Kill-switch file check on every request | Exists; tested in integration |
| Telegram bot on bridge (inbound: queue dispatch; outbound: `/v1/notify`) | Gateway exists; wiring via `runtime.py` is new (untested positive path) |
| Agent container skeleton; `bridge_client` sends completion requests over socket | Exists; tested via mock |
| Dockerfile + docker-compose; container hardening | Exists; not running end-to-end |
| Unit tests: budget, rate limit, policy, audit | Budget, policy, audit tested. Rate limit unit-tested in isolation but not integrated. |
| Integration tests: bridge endpoints (mocked claude subprocess), end-to-end via test client | Bridge integration tested via ASGI; **no real end-to-end TCP test** |
| Manual smoke test: "hello" → response in Telegram | **Blocked** — see readiness scorecard |

**Missing or stale tests:**

| Test | Status | Needed |
|------|--------|--------|
| `test_telegram_gateway.py` — `_on_text` dispatches to inbox queue | Missing | High — core Telegram inbound path |
| `test_telegram_gateway.py` — `send()` called by `/v1/notify` | Missing | High — Telegram outbound path |
| `test_integration.py` — `/v1/inbox` + token issuance + `/v1/complete` with valid token end-to-end | Missing | High — user-initiation chain |
| `test_integration.py` — `/v1/notify` with wired gateway | Missing | High — outbound path |
| `test_integration.py` — rate limiter enforcement in `/v1/complete` | Missing (rate limiter not wired) | High |
| `test_bridge_client.py` — inbox path over TCP (HTTP, not ASGI) | Missing | Medium |
| `test_heartbeat.py` — per-wake budget reset | Missing | Medium |
| Container → bridge TCP integration (real or docker-network-mocked) | Missing | Medium |
| Twilio signature validation (once implemented) | Missing | Required for Twilio go-live |

---

## 7. Readiness scorecard

| Component | Status | Blocking issues |
|-----------|--------|-----------------|
| **Bridge ready to serve** | Partial | Bridge code is correct and tested. Serving on Unix socket via launchd. TCP proxy via socat is designed but socat plist missing from repo (G4). Rate limiter not wired (G3). |
| **Container can reach bridge** | Partial | `bridge_client.py` migrated to TCP. `docker-compose.yml` updated with fixed subnet. Socat plist missing (G4). `pf` rule not applied (G5). Cannot be confirmed working without a live test. |
| **Telegram channel ready** | Partial | `TelegramGateway` is complete. `runtime.py` wires it correctly. `com.nathan.claude-bridge-telegram.plist` exists. Credentials must be filled in `config.toml`. No positive-path end-to-end test. |
| **Twilio channel ready** | No | Non-functional scaffold. `verify_twilio_signature()` raises `NotImplementedError`. Router not mounted in `main.py`. `originate_outbound_call()` raises `NotImplementedError`. |
| **Safety invariants enforceable right now** | Partial — see below | |
| **Real end-to-end smoke test possible without further human input** | No | Socat plist missing; `config.toml` credentials unpopulated; pf rule not applied; rate limiter not wired. |

**Safety invariants not currently enforced:**

- **Invariant 12 (rate limits enforced):** `RateLimiter` not wired into `/v1/complete`. An attacker or runaway container can flood the bridge with 60+ requests/hour.
- **Invariant 2 (every Claude call through bridge policy) — TCP path unconfirmed:** The egress firewall (`internal:true` + `pf` rule) is designed but the pf rule is not confirmed applied. Until confirmed, a compromised container might reach other host services.
- **Invariant 15 (approval flow wired end-to-end) — headless mode gap:** If bridge is running headless (no Telegram), `approvals._notifier` is None; `/v1/approve-required` will silently time out with no user notification.

---

## Contradictions between docs

1. **ARCHITECTURE.md** describes the bridge as listening on "Unix socket" as the primary transport. **OPERATIONS.md** `budget` command shows `--unix-socket /tmp/claude-bridge.sock`. The TCP migration documented in `bridge-tcp-security-review.md` and reflected in the in-flight `docker-compose.yml` and `bridge_client.py` changes is not yet reflected in `ARCHITECTURE.md` or `OPERATIONS.md`. These docs need updating after the TCP migration is committed.

2. **PHASES.md** marks "Rate limiter" as `[x]` (done) in Phase 1. The `RateLimiter` class exists and has tests, but it is not instantiated or called in `main.py`. The check box is premature. This is a contradiction between the phase tracker and actual code state.

3. **gateway-coexistence-review.md** (written 2026-04-22) states that `TelegramGateway` "is never instantiated from any observed Python source" and "`runtime.py` does not yet exist." However, `runtime.py` exists as an untracked file in the repo at audit time and does wire `TelegramGateway`. The coexistence review was likely written before `runtime.py` was created by the Telegram-wire agent. The review's conclusions about shared-state conflicts remain valid, but its "current state" section for `telegram_gateway.py` is now stale.
