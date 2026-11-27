# Gateway Coexistence Review: Telegram + Twilio on the Same Bridge Process

**Reviewer:** Sonnet 4.6 (read-only; no edits to source files)
**Date reviewed:** 2026-04-22
**Files read:** `main.py`, `telegram_gateway.py`, `twilio_gateway.py`, `approval.py`, `docs/ARCHITECTURE.md`, `docs/SECURITY.md`

---

## Status of each module at review time

- `telegram_gateway.py` — complete and functional. `TelegramGateway` class is fully wired. There is **no runtime shim / wiring file** yet: `TelegramGateway` is never instantiated from any observed Python source. The wiring step (assigning `state.notify_callable`, `state.inbox_queue`) has not been written into any callable entrypoint outside `main.py`. A `runtime.py` or equivalent does not yet exist.
- `twilio_gateway.py` — scaffold present. `build_twilio_router()` is wired-but-stub; every real handler logs `[STUB]` and returns hardcoded TwiML. `originate_outbound_call()` raises `NotImplementedError`. `verify_twilio_signature()` raises `NotImplementedError`. The feature is safe-off: the router is only included when `[twilio]` exists in `config.toml`.
- `main.py` — PROTECTED. Not modified. Read only.

---

## 1. Shared-state conflicts

### `State` slots and their tenancy

| Slot | Current tenancy | Problem under dual-gateway |
|------|----------------|---------------------------|
| `notify_callable` | **Single callable** — comment in `main.py` says "Telegram send" | **RACE/CLOBBER.** If both gateways try to attach, the second assignment overwrites the first. `/v1/notify` then routes all messages to whichever registered last. |
| `inbox_queue` | **Single `asyncio.Queue`** — comment says "set by telegram wiring" | **MIXED-TYPE PROBLEM.** `twilio_gateway.py` `TwilioGatewayState.inbox_queue` is typed `asyncio.Queue[Any]` and its docstring explicitly says it is "the same asyncio.Queue[InboxMessage] used by the Telegram gateway." That means both channels push to one queue. The container's `/v1/inbox` response shape (`chat_id`, `user_id`, `text`, `ts`, `inbox_token`) is Telegram-centric. A Twilio `InboxMessage` has no `chat_id` or `user_id` — only a `CallSid`. The container will receive a message it cannot reply-route correctly unless a `source` discriminator is added. |
| `valid_inbox_tokens` | **Shared `set[str]`** — single-use tokens regardless of origin | **CROSS-CHANNEL TOKEN REDEMPTION.** Nothing stops a token minted by a Twilio speech event from being redeemed against a Telegram-origin approval flow, or vice versa. The token is namespaced only by its random bits; the bridge does not record which channel issued it. |
| `approvals` | **Single `ApprovalQueue`** | See section 4. |
| `budget` | **Single `BudgetTracker`** | Shared is correct; see section 5. |
| `kill` / `policy` / `audit` | Shared, no per-channel state | Correct — these are process-wide controls. |

### Summary

Three slots are explicitly single-tenant and break under dual-gateway without changes:
`notify_callable`, the `inbox_queue` message schema, and the `valid_inbox_tokens` namespace.

---

## 2. Design proposal for multi-channel support

### Option A — `notify_callables: dict[str, Callable]`, `/v1/notify` adds `channel` field

`State.notify_callable` becomes `State.notify_callables: dict[str, Callable[[str], Awaitable[None]]]`.
Each gateway registers under its own key (e.g. `"telegram"`, `"twilio"`).
`/v1/notify` body adds an optional `channel: str` field; the bridge looks up the callable.

**Trade-offs:**
- Minimal changes to `State`, `NotifyBody`, and the `/v1/notify` handler.
- Container must know which channel to use; this leaks channel topology into the container. That is a minor trust-boundary concern — the container is untrusted and could try to invoke a channel it should not use for a given session.
- Fallback ambiguity: if `channel` is omitted, which gateway gets the message? First-registered? Both? Needs a policy decision.
- Straightforward to implement without touching `main.py` by wiring from a `runtime.py` shim.

### Option B — Each gateway registers its own callback; bridge routes from inbox_token origin

The bridge records `token -> channel` at mint time in `valid_inbox_tokens` (or a parallel `dict[str, str]`).
When the container calls `/v1/notify`, it passes the `inbox_token` it received.
The bridge resolves `token -> channel` and dispatches to that gateway's send callable.

**Trade-offs:**
- Reply is automatically routed back to the originating channel. No container-side channel awareness needed — the container is channel-agnostic.
- Stateless multi-turn conversations (where the container does not echo the token on a second call) lose routing information. Requires the container to persist and pass the token on every reply.
- Requires `valid_inbox_tokens` to become `dict[str, str]` (`token -> channel`) rather than `set[str]`.
- Cleaner from a security standpoint: the bridge owns routing, not the container.

### Option C — Gateways run as separate processes behind separate sockets, bridge merges

Two bridge instances (or two sockets on one process), one per channel. A thin multiplexer in front routes by socket path.

**Trade-offs:**
- Eliminates all shared-state race conditions completely.
- Doubles operational complexity: two launchd plists, two budget trackers (or a shared budget IPC), two audit logs.
- Budget enforcement across channels becomes harder to aggregate.
- Overkill for this scale.

### Recommendation: Option B

Option B is the cleanest path because:

1. The container remains channel-agnostic. It just echoes the `inbox_token` it was given. No new trust surface.
2. Reply routing is deterministic: the bridge tracks `token -> channel_key` and dispatches accordingly.
3. It requires changing exactly two things in the (unprotected) wiring layer: (a) `valid_inbox_tokens` changes type to `dict[str, str]`; (b) `/v1/notify` accepts the token for routing lookup.
4. `main.py` is never touched because the wiring lives in a new `runtime.py`.

### Flow diagram (Option B)

```
Telegram msg arrives
  -> TelegramGateway._on_text() mints inbox_token T1
  -> pushes InboxMessage(source="telegram", token=T1, ...) onto shared inbox queue
  -> bridge stores valid_inbox_tokens["T1"] = "telegram"

Twilio speech arrives
  -> /twilio/voice/speech mints inbox_token T2
  -> pushes InboxMessage(source="twilio", call_sid=..., token=T2, ...) onto shared inbox queue
  -> bridge stores valid_inbox_tokens["T2"] = "twilio"

Container polls /v1/inbox
  -> receives one message (whichever is next in queue), gets back token + source field

Container calls /v1/complete with inbox_token=T1
  -> bridge redeems T1: user-initiated=True, channel="telegram" stored on session

Container calls /v1/notify with {text=..., inbox_token=T1}
  -> bridge looks up T1 in valid_inbox_tokens (or session table)
  -> routes to notify_callables["telegram"]
  -> TelegramGateway.send(text) fires

(Same for T2 -> notify_callables["twilio"] -> originate_outbound_call or reply TwiML)
```

---

## 3. Routing for outbound messages

**Current state:** `/v1/notify` has no channel field, no session ID, and no routing information. `NotifyBody` carries only `text`.

**Problem:** When the agent calls `/v1/notify`, the bridge cannot determine whether to Telegram-message or Twilio-call the user.

**Proposed API change (minimal, backward-compatible):**

```python
class NotifyBody(BaseModel):
    text: str = Field(..., min_length=1, max_length=4000)
    inbox_token: str | None = Field(None, max_length=64)  # NEW: echoed from /v1/inbox
    channel: str | None = Field(None, max_length=32)       # NEW: fallback explicit override
```

Routing logic in the handler:

1. If `inbox_token` is provided and exists in the session table (`token -> channel`): route to that channel.
2. Else if `channel` is explicitly provided: route to that channel (requires bridge allowlist check — the container should not be able to invoke `"twilio"` channel without an active Twilio session).
3. Else: fall back to the single registered channel if only one is active; 503 if ambiguous.

**Does `inbox_token` carry source channel?** Not currently. Under the proposal it does — `valid_inbox_tokens` becomes `dict[str, str]` mapping token to channel key. The token itself does not encode the channel (it is opaque), but the bridge's lookup table does.

**Does it need a session ID?** Not strictly, but a `session_id` would make multi-turn voice conversations trackable across multiple `/v1/complete` + `/v1/notify` pairs without requiring the container to re-supply the inbox_token on every turn. For a single-turn voice interaction (one call = one question) the token is sufficient. For multi-turn, a `session_id` returned from `/v1/inbox` and echoed back on every subsequent call is cleaner. Recommend adding `session_id` to the `/v1/inbox` response shape as an optional non-blocking enhancement.

---

## 4. Approval queue interactions

**Current state:** `ApprovalQueue` is a single shared dict of `pending: dict[str, ApprovalRequest]`. The notifier is a single callable (currently wired to Telegram's `push_approval`).

**The scenario:** A Telegram message triggers an approval request (UUID A). Simultaneously, a Twilio inbound call completes and triggers a second approval request (UUID B). Both are in `_pending`. The Telegram user types `/yes A` — this correctly resolves future A. The Twilio path would also need a resolution mechanism (DTMF 1/2, or a separate Telegram push for the voice-originated request).

**Is this a real problem?** Partially. The queue itself (`asyncio.Lock`, `asyncio.Future` per request) is correct for concurrent access — each approval is independently keyed by UUID, so there is no collision between A and B at the data structure level.

The real problems are:

1. **Notifier is single-tenant:** `ApprovalQueue.__init__` takes one `notifier` callable. If Twilio-originated approvals need to notify differently (e.g., DTMF confirmation on the call vs. Telegram push), there is no per-request notifier dispatch. Today both approvals would get pushed to Telegram regardless of channel origin.

2. **Resolution channel confusion:** The Telegram user could `/yes B` (the Twilio-originated approval) and `/yes A` (the Telegram one) from the same Telegram chat. This is fine if the approval semantics are "user approves this action regardless of channel." It becomes confusing if the user expects to approve-by-voice for voice requests.

3. **Orphaned Twilio futures:** If the Twilio call hangs up before the approval resolves, the future will time out. This is handled correctly (timeout raises `ApprovalTimeout`), but there is no cleanup of `pending_voice[CallSid]` triggered by the approval timeout path. The voice status webhook (`/twilio/voice/status`) does `gw_state.pending_voice.pop(CallSid, None)` which is correct — but there is no inverse: a timed-out approval does not clean up the voice pending queue.

**Verdict on severity:** Theoretical for correctness (UUIDs prevent queue confusion); real for UX (voice approval pushes to Telegram instead of speaking back). Not a safety regression under current stub state.

**Recommendation:** Add a `source_channel: str` field to `ApprovalRequest` and dispatch the notifier based on channel. At minimum, log the originating channel so the audit trail is unambiguous.

---

## 5. Budget pre-checks

**Current state:** `/v1/notify` has no budget check. The reserve-then-settle pattern exists only on `/v1/complete`.

**Telegram:** Free to send. No pre-check needed.

**Twilio outbound call:** `_OUTBOUND_CALL_COST_ESTIMATE_USD = 0.10` defined in `twilio_gateway.py`. The `originate_outbound_call()` stub explicitly documents that `budget.reserve()` must be called before originating. The stub raises `NotImplementedError` so this is not live yet.

**Where to insert the check without breaking Telegram:**

The check should NOT be in `/v1/notify`. Instead, it belongs in the gateway-level send path, which is already the pattern the Twilio stub establishes. The `/v1/notify` handler should remain budget-agnostic. The channel dispatcher in the (to-be-written) `runtime.py` shim calls the gateway's send function, which internally calls `budget.reserve()` if the channel incurs cost.

Concretely:

```python
# In runtime.py (illustrative)
async def dispatch_notify(text: str, channel: str, state: State) -> None:
    callable_ = state.notify_callables.get(channel)
    if callable_ is None:
        raise RuntimeError(f"no notifier registered for channel {channel!r}")
    # callable_ for telegram: TelegramGateway.send (no budget check)
    # callable_ for twilio:   a wrapper that calls budget.reserve() then originate_outbound_call()
    await callable_(text)
```

Telegram's `TelegramGateway.send()` has no budget gate. The Twilio wrapper wraps `originate_outbound_call()` which already documents the `budget.reserve()` call as mandatory. The fast path for Telegram is fully preserved because the budget check never enters the Telegram code path.

**One edge case:** If the bridge is near daily budget cap and a Twilio outbound call would exceed it, the reserve will fail and the container gets a 402. The container should treat a 503/402 on `/v1/notify` as a call-cannot-be-placed signal rather than a transient retry. This is a container-side concern but worth documenting.

---

## 6. Security invariants — dual-gateway impact

| # | Invariant | Impact under dual-gateway |
|---|-----------|--------------------------|
| 1 | OAuth tokens never leave the host | **Preserved.** Twilio credentials also stay host-only (host reads `config.toml`; container never sees them). |
| 2 | Every Claude call passes through bridge policy | **Preserved.** Both gateways push to the same `inbox_queue`; all completions still go through `/v1/complete` → policy check. |
| 3 | Budget enforced by bridge, reserve-then-settle | **Preserved for AI spend.** NEW SURFACE: Twilio outbound cost not yet covered by any pre-check on `/v1/notify`. Mitigation: budget.reserve() in originate_outbound_call(), as documented in the stub. Must be implemented before go-live. |
| 4 | Kill switch on host filesystem, re-checked before subprocess spawn | **Preserved.** Twilio stubs already call `gw_state.kill_switch.check()` in inbound and outbound handlers. |
| 5 | Safety files read-only to container | **Preserved.** No change. |
| 6 | Telegram bot token lives on host | **Preserved.** Twilio credentials analogously live on host. Container still uses `/v1/notify`; never touches `api.twilio.com` directly. Egress firewall comment in SECURITY.md should be updated to explicitly deny `api.twilio.com` from the container (currently not listed). |
| 7 | Audit log append-only, fsynced | **Preserved.** Twilio gateway does not write to audit log in stubs — **this is a gap**: voice call completions should produce audit entries. `originate_outbound_call()` docstring does not mention audit logging. |
| 8 | Diffs to protected files require human approval | **Preserved.** `twilio_gateway.py` is not in the protected list; changes to it do not require approval. This is correct — it is a gateway module, not a safety-critical one. |
| 9 | Manifest verified on startup and per-complete | **Preserved.** `twilio_gateway.py` is not in the manifest hash list. Appropriate. |
| 10 | Autonomy decided by bridge via inbox_token | **WEAKENED WITHOUT CHANGE.** `valid_inbox_tokens` is currently a `set[str]`. A token minted by a Twilio speech event can be redeemed against a Telegram inbox poll and vice versa — there is no channel binding. Concretely: if the container polls `/v1/inbox` and gets a Twilio-minted token, then uses that token to claim user-initiation on a `/v1/complete`, the bridge will correctly mark it user-initiated (the token is valid). This is not a security regression per se (the user did initiate via voice), but the session origin is ambiguous in the audit log, and a token minted during a Twilio call is treated identically to one minted during a Telegram interaction for policy purposes. Fix: `valid_inbox_tokens` becomes `dict[str, str]` (token -> channel); autonomy check records channel. |
| 11 | Container system prompt treated as untrusted | **Preserved.** Twilio SpeechResult is wrapped in `<untrusted source="twilio-call">` as documented in the stub. Must be enforced in the full implementation. |
| 12 | Tool allowlist enforced by bridge | **Preserved.** No change. |
| 13 | FTS5 queries phrase-quoted | **Preserved.** No change. |
| 14 | Research fetches re-check domain allowlist on every redirect | **Preserved.** No change. |
| 15 | Approval flow wired end-to-end | **PARTIALLY WEAKENED.** `ApprovalQueue` notifier is a single callable wired to Telegram. Twilio-originated approval requests will be notified via Telegram (the only registered notifier), not via the voice channel. This is functionally acceptable (user gets a Telegram message while on a call) but not ideal. More importantly: `verify_twilio_signature()` raises `NotImplementedError` — until it is implemented, ALL inbound Twilio webhooks are unauthenticated. A spoofed webhook could push forged transcripts to the inbox queue and claim inbox_tokens. This is the single highest-severity gap in the current scaffold. |

### New attack surface flagged

**Cross-channel token redemption:** A token minted for a Twilio voice session can currently be redeemed on a `/v1/complete` call that the container associates with a Telegram session (or vice versa), because `valid_inbox_tokens` is a plain set with no channel binding. The tokens are cryptographically strong (32 bytes URL-safe random = 256 bits), so forging one is infeasible. But if the container is compromised and holds a valid Twilio-minted token, it can claim user-initiation in a context the user did not intend. Severity: low (requires container compromise), but easy to close by binding token to channel.

---

## 7. Concrete code sketch

The following illustrates the `runtime.py` shim pattern. This is NOT a diff to any existing file; it is the new file that should be created to wire both gateways. Keep it under 40 lines total.

```python
# claude-bridge/src/bridge/runtime.py  (NEW FILE — does not touch main.py)
"""Gateway wiring shim. Called once at bridge startup, after build_app()."""
from __future__ import annotations

import asyncio
from typing import Any

from .main import State
from .telegram_gateway import TelegramGateway, InboxMessage


def wire_telegram(state: State, gw: TelegramGateway) -> None:
    """Attach Telegram gateway to bridge state."""
    # Migrate notify_callable to notify_callables dict
    if not hasattr(state, "notify_callables"):
        state.notify_callables: dict[str, Any] = {}         # type: ignore[attr-defined]
    if not hasattr(state, "inbox_token_channel"):
        state.inbox_token_channel: dict[str, str] = {}      # type: ignore[attr-defined]

    state.notify_callables["telegram"] = gw.send
    state.inbox_queue = gw.inbox()
    # Compatibility shim so existing /v1/notify code still works
    state.notify_callable = gw.send


def wire_twilio_notify(state: State, send_fn) -> None:          # send_fn wraps originate_outbound_call
    """Attach Twilio outbound callable to bridge state."""
    if not hasattr(state, "notify_callables"):
        state.notify_callables: dict[str, Any] = {}             # type: ignore[attr-defined]
    state.notify_callables["twilio"] = send_fn


def channel_for_token(state: State, token: str) -> str | None:
    """Return channel key for a minted inbox_token, or None."""
    return getattr(state, "inbox_token_channel", {}).get(token)
```

The `/v1/notify` handler change (illustrative only — shows the routing pattern, not an edit):

```python
# Proposed change to notify() in main.py — shown for design clarity only.
# Implementer: add channel + inbox_token to NotifyBody and update the handler.
async def notify(body: NotifyBody, s: State = Depends(get_state)) -> dict:
    channel = body.channel
    if not channel and body.inbox_token:
        channel = channel_for_token(s, body.inbox_token)
    if not channel:
        channel = "telegram"  # legacy fallback
    callables = getattr(s, "notify_callables", {})
    fn = callables.get(channel) or s.notify_callable
    if fn is None:
        raise HTTPException(503, detail=f"no notifier for channel {channel!r}")
    await fn(body.text)
    return {"ok": True}
```

---

## 8. Verdict

**NEEDS REFACTOR BEFORE BOTH RUN**

The two gateways cannot safely share the current `State` object as-is for three concrete reasons:

1. `notify_callable` is a single slot — the second gateway to register clobbers the first. Under current code, if Telegram is wired first and then Twilio attempts to register, all `/v1/notify` calls go to Twilio (or vice versa depending on wiring order).

2. `inbox_queue` message schema is Telegram-centric (`chat_id`, `user_id`). Twilio messages will push a payload with no `chat_id`/`user_id`. The container will either error or silently mishandle Twilio-origin messages. **Note:** the Twilio stub explicitly plans to share this queue (see `TwilioGatewayState.inbox_queue` docstring), so the intent is shared-queue, but the `InboxMessage` dataclass needs a `source` discriminator field.

3. `valid_inbox_tokens` is an untyped set with no channel binding, enabling cross-channel token confusion.

**However:** Twilio is currently 100% stub (`NotImplementedError` on every real code path). The two gateways can be loaded into the same process right now without behavioral interference — Twilio's router is feature-flagged off unless `[twilio]` is in `config.toml`, and all Twilio handlers log and return hardcoded TwiML without touching `state.notify_callable` or `state.inbox_queue`. If `[twilio]` is absent from config, no conflict occurs. The degraded single-channel mode (Telegram only, as today) remains fully safe.

**Single biggest risk:** `verify_twilio_signature()` raises `NotImplementedError`. Without it, any HTTP client that can reach the webhook URL can push arbitrary transcripts to the inbox queue, claim inbox_tokens, and trigger user-initiated agent calls. This is a go-live blocker, not a coexistence issue per se, but it is the highest-severity gap in the scaffold.

**Single biggest design decision:** Change `valid_inbox_tokens: set[str]` to `valid_inbox_tokens: dict[str, str]` (token -> channel) and add a `source` field to `InboxMessage`. This single structural change unblocks all three shared-state conflicts and enables clean outbound routing without leaking channel topology into the container.

**Path to this document:** `Coding_loop/docs/gateway-coexistence-review.md`
