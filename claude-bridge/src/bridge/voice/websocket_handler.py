"""FastAPI WebSocket handler for Twilio Media Streams.

Registers: WS /twilio/voice/mediastream

Lifecycle per connection:
  1. Accept WebSocket.
  2. Wait for Twilio's 'connected' then 'start' events to get streamSid/callSid.
  3. Build the Pipecat pipeline (Silero+Whisper+BridgeLLM+OpenAITTS).
  4. Run until Twilio sends 'stop' or the WebSocket closes.
  5. Tear down cleanly — pipeline cancels, no session leak.

One exception inside a call never crashes the bridge process; errors are
caught and logged, the WebSocket is closed, and the pipeline is torn down.
"""
from __future__ import annotations

import asyncio
import logging
import os
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

if TYPE_CHECKING:
    pass

log = logging.getLogger("bridge.voice.ws")

# Bridge unix-socket URL — matches the default in BridgeLLMService.
_BRIDGE_URL_ENV = "BRIDGE_SOCKET_URL"
_DEFAULT_BRIDGE_URL = "http+unix://%2Ftmp%2Fclaude-bridge.sock"

_TTS_VOICE = os.getenv("VOICE_TTS_VOICE", "onyx")


def build_mediastream_router() -> APIRouter:
    """Return a FastAPI router with the /twilio/voice/mediastream WebSocket route."""

    router = APIRouter(prefix="/twilio", tags=["twilio-mediastream"])

    @router.websocket("/voice/mediastream")
    async def mediastream_ws(websocket: WebSocket) -> None:
        """Twilio Media Streams WebSocket endpoint.

        Twilio connects here after voice_inbound returns a
        <Connect><Stream> TwiML response.
        """
        await websocket.accept()
        log.info("mediastream: WebSocket accepted")

        openai_key = os.environ.get("OPENAI_API_KEY", "")
        if not openai_key:
            log.error("mediastream: OPENAI_API_KEY not set — closing connection")
            await websocket.close(code=1011, reason="server misconfiguration")
            return

        bridge_url = os.environ.get(_BRIDGE_URL_ENV, _DEFAULT_BRIDGE_URL)

        call_sid: str | None = None
        stream_sid: str | None = None
        account_sid: str | None = None
        auth_token: str | None = None

        try:
            # Parse Twilio start event to get stream/call identifiers.
            call_sid, stream_sid, account_sid, auth_token = await _parse_twilio_start(websocket)
        except (WebSocketDisconnect, RuntimeError) as exc:
            log.warning("mediastream: failed to parse start event: %s", exc)
            return

        if not call_sid or not stream_sid:
            log.error("mediastream: missing callSid or streamSid in start event")
            await websocket.close(code=1011, reason="missing call metadata")
            return

        log.info("mediastream: call_sid=%s stream_sid=%s", call_sid, stream_sid)

        # Fire-and-forget prewarm so the claude subprocess is ready before VAD
        # fires end-of-speech.  Failures are swallowed inside prewarm_session.
        try:
            from bridge.claude_client import prewarm_session
            from bridge.sessions import SessionStore

            _cli_path = os.environ.get("CLAUDE_CLI_PATH", "claude")
            asyncio.create_task(
                prewarm_session(
                    session_id=call_sid,
                    cli_path=_cli_path,
                    session_store=SessionStore(),
                )
            )
        except Exception as _prewarm_exc:  # noqa: BLE001
            log.warning("mediastream: prewarm dispatch failed: %s", _prewarm_exc)

        try:
            # Lazy import — pipecat is an optional dep; bridge still boots without it.
            from pipecat.pipeline.runner import PipelineRunner
            from pipecat.serializers.twilio import TwilioFrameSerializer
            from pipecat.transports.websocket.fastapi import (
                FastAPIWebsocketParams,
                FastAPIWebsocketTransport,
            )

            from .pipeline import build_voice_pipeline
        except ImportError as exc:
            log.error("mediastream: pipecat not installed (%s) — closing connection", exc)
            await websocket.close(code=1011, reason="pipecat not installed")
            return

        serializer = TwilioFrameSerializer(
            stream_sid=stream_sid,
            call_sid=call_sid,
            account_sid=account_sid or "",
            auth_token=auth_token or "",
        )
        transport = FastAPIWebsocketTransport(
            websocket=websocket,
            params=FastAPIWebsocketParams(
                audio_in_enabled=True,
                audio_out_enabled=True,
                add_wav_header=False,
                serializer=serializer,
            ),
        )

        _, task = build_voice_pipeline(
            transport=transport,
            call_sid=call_sid,
            openai_api_key=openai_key,
            bridge_url=bridge_url,
            tts_voice=_TTS_VOICE,
        )

        # Greet the caller immediately after pipeline starts.
        from pipecat.frames.frames import LLMMessagesAppendFrame, LLMRunFrame
        from pipecat.processors.aggregators.llm_context import LLMContext

        @transport.event_handler("on_client_connected")
        async def on_connected(transport_inst: Any, client: Any) -> None:
            await task.queue_frames([LLMRunFrame()])

        @transport.event_handler("on_client_disconnected")
        async def on_disconnected(transport_inst: Any, client: Any) -> None:
            await task.cancel()

        runner = PipelineRunner(handle_sigint=False, force_gc=True)
        try:
            await runner.run(task)
        except Exception as exc:
            log.exception("mediastream: pipeline error for call_sid=%s: %s", call_sid, exc)
        finally:
            log.info("mediastream: pipeline done for call_sid=%s", call_sid)

    return router


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _parse_twilio_start(
    websocket: WebSocket,
) -> tuple[str | None, str | None, str | None, str | None]:
    """Read Twilio WebSocket messages until we have the 'start' event.

    Twilio sends a 'connected' event first, then a 'start' event with
    streamSid, callSid, and (optionally) accountSid in customParameters.

    Returns (call_sid, stream_sid, account_sid, auth_token).
    auth_token is sourced from env (never transmitted by Twilio).
    """
    import json

    call_sid: str | None = None
    stream_sid: str | None = None
    account_sid: str | None = None

    # Read up to 3 messages looking for 'start'.
    for _ in range(3):
        try:
            raw = await asyncio.wait_for(websocket.receive_text(), timeout=10.0)
        except asyncio.TimeoutError:
            raise RuntimeError("timed out waiting for Twilio start event")

        try:
            msg = json.loads(raw)
        except json.JSONDecodeError:
            continue

        event = msg.get("event", "")
        if event == "connected":
            continue
        if event == "start":
            start = msg.get("start", {})
            stream_sid = start.get("streamSid") or msg.get("streamSid")
            call_sid = start.get("callSid") or msg.get("callSid")
            account_sid = start.get("accountSid")
            # Also check customParameters for callSid (set by _mediastream_twiml).
            params = start.get("customParameters", {})
            if not call_sid:
                call_sid = params.get("callSid")
            break

    auth_token = os.environ.get("TWILIO_AUTH_TOKEN", "")
    return call_sid, stream_sid, account_sid, auth_token
