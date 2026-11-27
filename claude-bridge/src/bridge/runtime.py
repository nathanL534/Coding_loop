"""Entry point that wires TelegramGateway into the bridge before serving.

Usage:
    python -m bridge.runtime

This replaces `python -m bridge.main` as the launchd entry point when you
want Telegram attached.  If Telegram credentials are missing / placeholder,
it logs a warning and starts the bridge headless (Telegram-free) so dev/CI
continues working without a real bot token.

The module is NOT protected — it is intentionally the thin wiring layer
outside the protected core so it can be adapted without touching main.py.

Streaming endpoint:
    POST /v1/complete-stream — SSE streaming variant of /v1/complete.
    Runs the same policy/budget/kill-switch sequence as main.py's /v1/complete
    (by reusing app.state.bridge), then streams NDJSON events from Claude as
    Server-Sent Events. See _attach_streaming_routes() for schema.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
import time
import uuid
from pathlib import Path

from dotenv import load_dotenv

# Load .env from the Coding_loop root (one level above the claude-bridge package root).
# Path: Coding_loop/claude-bridge/src/bridge/runtime.py → parents[3] = Coding_loop/
load_dotenv(Path(__file__).resolve().parents[3] / ".env")

import uvicorn
from fastapi import HTTPException
from fastapi.responses import StreamingResponse

from .claude_client import ClaudeSubprocessError
from .killswitch import KillSwitchActive
from .budget import BudgetExceeded
from .main import _load_config, build_app, CompleteRequest, _manifest_diffs

# TelegramGateway is a module-level name so tests can patch it via
# "bridge.runtime.TelegramGateway".  We import lazily only to avoid a hard
# dependency on the telegram package in environments where it may be absent,
# but we keep the name at module scope after the first successful import.
try:
    from .telegram_gateway import TelegramGateway
except ImportError:  # pragma: no cover — telegram package not installed
    TelegramGateway = None  # type: ignore[assignment,misc]

from .twilio_gateway import TwilioGatewayState, build_twilio_router, load_twilio_config

log = logging.getLogger("bridge.runtime")


def _is_user_initiated_token(body: CompleteRequest, state) -> bool:
    """Mirror of main.py's _is_user_initiated; consumes the token from state."""
    if not body.inbox_token:
        return False
    if body.inbox_token in state.valid_inbox_tokens:
        state.valid_inbox_tokens.discard(body.inbox_token)
        return True
    return False


def _attach_streaming_routes(app) -> None:
    """Mount /v1/complete-stream on the already-built FastAPI app.

    Mirrors main.py's /v1/complete invariant sequence exactly:
      1. kill_switch.check()
      2. manifest re-verify
      3. policy.evaluate(is_autonomous=...)
      4. budget.reserve(cost_estimate_usd)
      5. kill_switch.check() again (close TOCTOU)
      6. Spawn Claude with stream-json output
      7. Stream SSE events to caller
      8. budget.settle(reserved, actual)
      9. audit.write(...)

    SSE event schema:
      event: token
      data: {"text": "..."}

      event: done
      data: {"cost_usd": 0.01, "duration_ms": 1234, "model": "claude-sonnet-4-6"}

      event: error
      data: {"detail": "..."}
    """

    @app.post("/v1/complete-stream")
    async def complete_stream(body: CompleteRequest) -> StreamingResponse:  # type: ignore[return]
        state = app.state.bridge
        req_id = str(uuid.uuid4())
        t0 = time.monotonic()
        is_autonomous = not _is_user_initiated_token(body, state)

        async def _generate():
            nonlocal is_autonomous

            # 1. Pre-call kill-switch check.
            try:
                state.kill.check()
            except KillSwitchActive as e:
                await state.audit.write(
                    event="reject.kill",
                    request_id=req_id,
                    task_id=body.task_id,
                    error=str(e),
                )
                yield f"event: error\ndata: {json.dumps({'detail': str(e)})}\n\n"
                return

            # 2. Manifest re-verify.
            tampered = _manifest_diffs(state)
            if tampered:
                await state.audit.write(
                    event="reject.manifest",
                    request_id=req_id,
                    task_id=body.task_id,
                    error=",".join(tampered),
                )
                yield f"event: error\ndata: {json.dumps({'detail': f'protected files modified: {tampered}'})}\n\n"
                return

            # 3. Policy evaluation.
            decision = state.policy.evaluate(
                requested_model=body.model,
                container_system=body.system,
                requested_tools=body.tools,
                is_autonomous=is_autonomous,
                task_id=body.task_id,
            )
            if not decision.allowed:
                await state.audit.write(
                    event="reject.policy",
                    request_id=req_id,
                    task_id=body.task_id,
                    error=decision.reason,
                    model=decision.model,
                )
                yield f"event: error\ndata: {json.dumps({'detail': decision.reason or 'policy denied'})}\n\n"
                return

            # 4. Reserve budget.
            try:
                await state.budget.reserve(body.cost_estimate_usd)
            except BudgetExceeded as e:
                await state.audit.write(
                    event="reject.budget",
                    request_id=req_id,
                    task_id=body.task_id,
                    error=str(e),
                )
                yield f"event: error\ndata: {json.dumps({'detail': str(e)})}\n\n"
                return

            # 5. TOCTOU kill-switch re-check (after reserve, before spawn).
            try:
                state.kill.check()
            except KillSwitchActive as e:
                await state.budget.settle(reserved=body.cost_estimate_usd, actual=0.0)
                await state.audit.write(
                    event="reject.kill_toctou",
                    request_id=req_id,
                    task_id=body.task_id,
                    error=str(e),
                )
                yield f"event: error\ndata: {json.dumps({'detail': str(e)})}\n\n"
                return

            # 6–7. Stream Claude output as SSE token events.
            actual_cost = 0.0
            final_model = decision.model
            try:
                gen = state.claude.stream_complete(
                    prompt=body.prompt,
                    model=decision.model,
                    system=decision.system_prompt,
                    max_turns=body.max_turns,
                    allowed_tool_names=decision.allowed_tool_names,
                    task_id=body.task_id,
                )
                async for event_type, payload in gen:
                    if event_type == "text":
                        yield f"event: token\ndata: {json.dumps({'text': payload['text']})}\n\n"
                    elif event_type == "usage":
                        actual_cost = payload.get("cost_usd", 0.0)
                        final_model = payload.get("model", decision.model)
            except ClaudeSubprocessError as e:
                await state.budget.settle(reserved=body.cost_estimate_usd, actual=0.0)
                duration_ms = int((time.monotonic() - t0) * 1000)
                await state.audit.write(
                    event="error.complete_stream",
                    request_id=req_id,
                    task_id=body.task_id,
                    error=str(e),
                    duration_ms=duration_ms,
                )
                yield f"event: error\ndata: {json.dumps({'detail': 'claude subprocess failed'})}\n\n"
                return

            # 8. Settle budget with actual cost.
            await state.budget.settle(reserved=body.cost_estimate_usd, actual=actual_cost)
            duration_ms = int((time.monotonic() - t0) * 1000)

            # 9. Audit log.
            await state.audit.write(
                event="ok.complete_stream",
                request_id=req_id,
                task_id=body.task_id,
                model=final_model,
                messages=[{"role": "user", "content": body.prompt}],
                cost_usd=actual_cost,
                duration_ms=duration_ms,
                extra={"autonomous": is_autonomous},
            )

            yield (
                f"event: done\ndata: {json.dumps({'cost_usd': actual_cost, 'duration_ms': duration_ms, 'model': final_model})}\n\n"
            )

        return StreamingResponse(
            _generate(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
            },
        )

    log.info("Streaming route /v1/complete-stream mounted.")


def _attach_audit_route(app) -> None:
    """Mount GET /v1/audit/recent?limit=N — returns the last N lines of the audit log.

    No auth needed: the bridge only listens on a Unix socket (localhost-equivalent).
    The agent uses this to gather signals for the self-review skill without needing
    a docker volume bind-mount.
    """
    _AUDIT_LOG = Path.home() / ".claude-bridge" / "audit.log"
    _DEFAULT_LIMIT = 200
    _MAX_LIMIT = 1000

    @app.get("/v1/audit/recent")
    async def audit_recent(limit: int = _DEFAULT_LIMIT) -> list[dict]:  # type: ignore[return]
        limit = max(1, min(limit, _MAX_LIMIT))
        if not _AUDIT_LOG.exists():
            return []
        try:
            lines = _AUDIT_LOG.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError as exc:
            log.warning("audit_recent: could not read %s: %s", _AUDIT_LOG, exc)
            return []
        recent_lines = lines[-limit:] if len(lines) > limit else lines
        entries: list[dict] = []
        for line in recent_lines:
            line = line.strip()
            if not line:
                continue
            try:
                entries.append(json.loads(line))
            except json.JSONDecodeError:
                # Malformed line — include as-is so callers can see it.
                entries.append({"raw": line})
        return entries

    log.info("Audit route /v1/audit/recent mounted.")


def _attach_mediastream(app) -> None:
    """Mount the Pipecat Media Streams WebSocket router if conditions are met.

    Conditions (all must be true):
      - pipecat-ai is installed (voice optional-dep group)
      - OPENAI_API_KEY is set in the environment
      - TWILIO_VOICE_MODE=mediastream

    If any condition is false, log at info/warning level and skip silently —
    the bridge must not fail to start just because the voice extra is absent.
    """
    openai_key = os.environ.get("OPENAI_API_KEY", "").strip()
    voice_mode = os.environ.get("TWILIO_VOICE_MODE", "gather").strip().lower()

    if voice_mode != "mediastream":
        log.info("Media Streams pipeline disabled (TWILIO_VOICE_MODE=%r).", voice_mode)
        return

    if not openai_key:
        log.warning(
            "TWILIO_VOICE_MODE=mediastream but OPENAI_API_KEY is not set — "
            "Media Streams pipeline not mounted."
        )
        return

    try:
        from .voice.websocket_handler import build_mediastream_router
    except ImportError as exc:
        log.warning(
            "pipecat-ai not installed — Media Streams pipeline not mounted. "
            "Install with: uv sync --extra voice (%s)",
            exc,
        )
        return

    router = build_mediastream_router()
    app.include_router(router)
    log.info("Media Streams pipeline mounted at /twilio/voice/mediastream")

_PLACEHOLDER_TOKEN = "PASTE_BOT_TOKEN_HERE"


def _telegram_creds_valid(config) -> bool:
    """Return True iff the Telegram section looks like real credentials."""
    tg = config.telegram
    if not tg.bot_token or tg.bot_token == _PLACEHOLDER_TOKEN:
        return False
    if tg.allowed_user_id <= 0:
        return False
    return True


def _attach_telegram(app, config) -> "TelegramGateway | None":
    """Instantiate and wire TelegramGateway onto app.state.bridge.

    Returns the gateway so the caller can start/stop it, or None if creds
    are not configured (headless mode).
    """
    if TelegramGateway is None:
        log.warning("python-telegram-bot not installed — starting bridge in headless mode.")
        return None

    if not _telegram_creds_valid(config):
        log.warning(
            "Telegram credentials not configured (bot_token=%r, allowed_user_id=%d). "
            "Starting bridge in headless mode — /v1/notify and /v1/inbox will return 503.",
            config.telegram.bot_token,
            config.telegram.allowed_user_id,
        )
        return None

    state = app.state.bridge
    gw = TelegramGateway(
        bot_token=config.telegram.bot_token,
        allowed_user_id=config.telegram.allowed_user_id,
        approvals=state.approvals,
        kill_switch=state.kill,
        budget_snapshot=state.budget.snapshot if state.budget else None,
    )

    # Wire the two plugs main.py left empty.
    state.notify_callable = gw.send
    state.inbox_queue = gw.inbox()

    # Wire approval notifier so /yes /no round-trips work end-to-end.
    state.approvals.set_notifier(
        lambda req: gw.push_approval(
            request_id=req.id,
            action=req.action,
            reason=req.reason,
            cost_estimate_usd=req.cost_estimate_usd,
        )
    )

    log.info("TelegramGateway attached (allowed_user_id=%d)", config.telegram.allowed_user_id)
    return gw


def _attach_twilio(app, config_path) -> None:
    """Wire TwilioGateway into the app if [twilio] config is present.

    Uses the bridge's existing kill, budget, claude, audit, and policy instances.
    Reuses Telegram's inbox_queue if available; otherwise creates an empty queue
    (Twilio v1 flow doesn't consume it — reserved for future container-routed upgrade).
    """
    twilio_cfg = load_twilio_config(config_path)
    if twilio_cfg is None:
        log.info("Twilio gateway disabled (no config or TWILIO_WEBHOOK_BASE missing).")
        return

    state = app.state.bridge
    inbox_q = state.inbox_queue if state.inbox_queue is not None else asyncio.Queue()

    gw_state = TwilioGatewayState(
        kill_switch=state.kill,
        budget=state.budget,
        claude=state.claude,
        audit=state.audit,
        policy=state.policy,
        inbox_queue=inbox_q,
    )
    app.include_router(build_twilio_router(gw_state, twilio_cfg))
    log.info(
        "TwilioGateway attached (webhook base: %s)", twilio_cfg.public_webhook_base
    )


async def _serve(config, app) -> None:
    """Run uvicorn on the unix socket, replicating what main.run() does."""
    cfg = uvicorn.Config(
        app,
        uds=str(config.socket_path),
        log_level="info",
        access_log=False,
    )
    server = uvicorn.Server(cfg)
    await server.serve()


async def _run_async(config=None) -> None:
    c = config or _load_config()
    app = build_app(c)
    _attach_streaming_routes(app)
    gw = _attach_telegram(app, c)

    # Resolve config path the same way _load_config() does.
    path_env = os.environ.get("BRIDGE_CONFIG")
    config_path = Path(path_env) if path_env else Path("config.toml")
    _attach_twilio(app, config_path)
    _attach_mediastream(app)
    _attach_audit_route(app)

    loop = asyncio.get_running_loop()

    async def _shutdown() -> None:
        if gw is not None:
            try:
                await gw.stop()
            except Exception:
                log.exception("error stopping TelegramGateway")

    if gw is not None:
        # Start Telegram polling in the background; let uvicorn own the loop.
        telegram_task = loop.create_task(gw.start())

        def _on_signal(*_) -> None:
            telegram_task.cancel()

        try:
            loop.add_signal_handler(signal.SIGTERM, _on_signal)
            loop.add_signal_handler(signal.SIGINT, _on_signal)
        except NotImplementedError:
            pass  # Windows / test environments
    else:
        telegram_task = None

    try:
        await _serve(c, app)
    finally:
        await _shutdown()
        if telegram_task is not None and not telegram_task.done():
            telegram_task.cancel()
            try:
                await telegram_task
            except (asyncio.CancelledError, Exception):
                pass


def run(config=None) -> None:
    """Synchronous entry point — call from __main__ or launchd."""
    logging.basicConfig(level=logging.INFO)
    asyncio.run(_run_async(config))


if __name__ == "__main__":
    run()
