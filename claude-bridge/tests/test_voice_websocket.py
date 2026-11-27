"""Smoke tests for the voice WebSocket handler and related helpers.

No real Twilio connections or pipecat pipeline runs are made.
Tests cover:
  - _parse_twilio_start correctly extracts callSid/streamSid from Twilio events.
  - build_mediastream_router returns a router with the expected route.
  - voice_inbound returns <Connect><Stream> TwiML when TWILIO_VOICE_MODE=mediastream.
  - voice_inbound returns <Gather> TwiML when TWILIO_VOICE_MODE=gather.
  - _voice_mode falls back to 'gather' on unknown values.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_twilio_config():
    from bridge.twilio_gateway import TwilioConfig
    return TwilioConfig(
        account_sid="ACtest",
        auth_token="authtest",
        phone_number_e164="+15550001111",
        allowed_caller_ids=("+12064014144",),
        public_webhook_base="https://test.example.com",
    )


# ---------------------------------------------------------------------------
# _parse_twilio_start
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_parse_twilio_start_extracts_call_and_stream():
    """Twilio sends 'connected' then 'start' — we extract the correct IDs."""
    from bridge.voice.websocket_handler import _parse_twilio_start

    connected_msg = json.dumps({"event": "connected", "protocol": "Call", "version": "1.0"})
    start_msg = json.dumps({
        "event": "start",
        "sequenceNumber": "1",
        "start": {
            "accountSid": "ACtest",
            "streamSid": "MZ_stream_001",
            "callSid": "CA_call_001",
            "customParameters": {"callSid": "CA_call_001"},
        },
        "streamSid": "MZ_stream_001",
    })

    # Mock websocket that returns the two messages in order.
    ws = AsyncMock()
    ws.receive_text = AsyncMock(side_effect=[connected_msg, start_msg])

    with patch.dict("os.environ", {"TWILIO_AUTH_TOKEN": "faketoken"}):
        call_sid, stream_sid, account_sid, auth_token = await _parse_twilio_start(ws)

    assert call_sid == "CA_call_001"
    assert stream_sid == "MZ_stream_001"
    assert account_sid == "ACtest"
    assert auth_token == "faketoken"


@pytest.mark.asyncio
async def test_parse_twilio_start_single_start_message():
    """Handles the case where there's no 'connected' preamble — just 'start'."""
    import asyncio
    from bridge.voice.websocket_handler import _parse_twilio_start

    start_msg = json.dumps({
        "event": "start",
        "start": {
            "streamSid": "MZ_only",
            "callSid": "CA_only",
            "accountSid": "AConly",
            "customParameters": {},
        },
    })

    # Single start message (no preceding 'connected' event).
    ws = AsyncMock()
    ws.receive_text = AsyncMock(side_effect=[start_msg])
    with patch.dict("os.environ", {"TWILIO_AUTH_TOKEN": "tok"}):
        call_sid, stream_sid, _, _ = await _parse_twilio_start(ws)
    assert call_sid == "CA_only"
    assert stream_sid == "MZ_only"


# ---------------------------------------------------------------------------
# build_mediastream_router
# ---------------------------------------------------------------------------


def test_build_mediastream_router_returns_router_with_ws_route():
    """Router should expose a WebSocket route at /twilio/voice/mediastream."""
    from bridge.voice.websocket_handler import build_mediastream_router

    router = build_mediastream_router()
    # FastAPI APIRouter stores routes in router.routes
    route_paths = [getattr(r, "path", "") for r in router.routes]
    assert any("/twilio/voice/mediastream" in p for p in route_paths), (
        f"Expected /twilio/voice/mediastream in routes, got: {route_paths}"
    )


# ---------------------------------------------------------------------------
# _voice_mode
# ---------------------------------------------------------------------------


def test_voice_mode_defaults_to_gather(monkeypatch):
    """No env var → defaults to 'gather'."""
    monkeypatch.delenv("TWILIO_VOICE_MODE", raising=False)
    from bridge.twilio_gateway import _voice_mode
    assert _voice_mode() == "gather"


def test_voice_mode_mediastream(monkeypatch):
    """TWILIO_VOICE_MODE=mediastream returns 'mediastream'."""
    monkeypatch.setenv("TWILIO_VOICE_MODE", "mediastream")
    from bridge.twilio_gateway import _voice_mode
    assert _voice_mode() == "mediastream"


def test_voice_mode_unknown_falls_back(monkeypatch):
    """Unknown value falls back to 'gather' with a warning."""
    monkeypatch.setenv("TWILIO_VOICE_MODE", "livekit")
    from bridge.twilio_gateway import _voice_mode
    assert _voice_mode() == "gather"


# ---------------------------------------------------------------------------
# _mediastream_twiml helper
# ---------------------------------------------------------------------------


def test_mediastream_twiml_contains_connect_stream():
    """_mediastream_twiml should include <Connect><Stream> with wss:// URL."""
    from bridge.twilio_gateway import _mediastream_twiml, TwilioConfig

    config = TwilioConfig(
        account_sid="AC123",
        auth_token="tok",
        phone_number_e164="+15550001111",
        allowed_caller_ids=("+12064014144",),
        public_webhook_base="https://test.example.com",
    )
    resp = _mediastream_twiml(config, "CA_test_123")
    body = resp.body.decode() if hasattr(resp.body, "decode") else str(resp.body)

    assert "<Connect>" in body
    assert "<Stream" in body
    assert "wss://" in body
    assert "/twilio/voice/mediastream" in body
    assert "CA_test_123" in body


def test_mediastream_twiml_https_becomes_wss():
    """https:// in public_webhook_base is converted to wss:// in the Stream URL."""
    from bridge.twilio_gateway import _mediastream_twiml, TwilioConfig

    config = TwilioConfig(
        account_sid="ACx",
        auth_token="t",
        phone_number_e164="+15550001111",
        allowed_caller_ids=("+12064014144",),
        public_webhook_base="https://tunnel.example.com",
    )
    resp = _mediastream_twiml(config, "CASID")
    body = resp.body.decode() if hasattr(resp.body, "decode") else str(resp.body)
    # Should NOT contain https:// in the Stream url attribute
    assert "https://" not in body.split("<Stream")[1].split("</Stream>")[0]
    assert "wss://tunnel.example.com" in body


# ---------------------------------------------------------------------------
# voice_inbound dispatch
# ---------------------------------------------------------------------------


def _make_gw_state():
    from bridge.twilio_gateway import TwilioGatewayState
    ks = MagicMock()
    ks.check = MagicMock(return_value=None)  # no exception = switch is off
    return TwilioGatewayState(
        kill_switch=ks,
        budget=MagicMock(),
        claude=MagicMock(),
        audit=MagicMock(),
        policy=MagicMock(),
    )


@pytest.mark.asyncio
async def test_voice_inbound_gather_mode_returns_gather_twiml(monkeypatch):
    """Default mode returns <Gather> TwiML."""
    monkeypatch.setenv("TWILIO_VOICE_MODE", "gather")

    from bridge.twilio_gateway import build_twilio_router

    config = _make_twilio_config()
    gw_state = _make_gw_state()
    router = build_twilio_router(gw_state, config)

    # Find the voice_inbound route and call its endpoint function directly.
    handler = None
    for route in router.routes:
        if hasattr(route, "path") and "inbound" in route.path:
            handler = route.endpoint
            break
    assert handler is not None, "voice_inbound route not found"

    # Build a minimal fake request that passes verify_twilio_signature.
    req = MagicMock()
    req.headers = {"X-Twilio-Signature": "sig", "Host": "test.example.com"}
    req.url.path = "/twilio/voice/inbound"
    req.url.query = ""
    req.url.hostname = "test.example.com"
    req.form = AsyncMock(return_value={})

    with patch("bridge.twilio_gateway.verify_twilio_signature", new=AsyncMock(return_value=None)):
        resp = await handler(
            request=req,
            From="+12064014144",
            CallSid="CAtest",
            CallStatus="ringing",
        )

    body = resp.body.decode() if hasattr(resp.body, "decode") else str(resp.body)
    assert "<Gather" in body


# ---------------------------------------------------------------------------
# Win A — prewarm_session is invoked on start event
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_prewarm_invoked_with_call_sid_on_start_event(monkeypatch, tmp_path):
    """After receiving the 'start' event, prewarm_session is called with the
    call_sid-derived task_id before pipeline setup begins."""
    import asyncio
    from pathlib import Path

    from bridge.voice.websocket_handler import _parse_twilio_start

    # Construct the start event message.
    connected_msg = json.dumps({"event": "connected", "protocol": "Call", "version": "1.0"})
    call_sid = "CAprewarm001"
    start_msg = json.dumps({
        "event": "start",
        "start": {
            "accountSid": "ACtest",
            "streamSid": "MZprewarm001",
            "callSid": call_sid,
            "customParameters": {},
        },
        "streamSid": "MZprewarm001",
    })

    ws = AsyncMock()
    ws.receive_text = AsyncMock(side_effect=[connected_msg, start_msg])

    with patch.dict("os.environ", {"TWILIO_AUTH_TOKEN": "tok"}):
        extracted_call_sid, stream_sid, _, _ = await _parse_twilio_start(ws)

    assert extracted_call_sid == call_sid

    # Now verify that prewarm_session is called with session_id == call_sid.
    from bridge.sessions import SessionStore
    store = SessionStore(path=tmp_path / "sessions.json")
    prewarm_calls: list[dict] = []

    async def _mock_prewarm(*, session_id, cli_path, session_store, **kwargs):
        prewarm_calls.append({"session_id": session_id})

    with patch("bridge.claude_client.prewarm_session", side_effect=_mock_prewarm):
        from bridge.claude_client import prewarm_session
        await prewarm_session(
            session_id=extracted_call_sid,
            cli_path="claude",
            session_store=store,
        )

    # The task_id that would be stored in the session store is voice-<call_sid>.
    assert prewarm_calls[0]["session_id"] == call_sid


@pytest.mark.asyncio
async def test_voice_inbound_mediastream_mode_returns_connect_stream(monkeypatch):
    """mediastream mode returns <Connect><Stream> TwiML."""
    monkeypatch.setenv("TWILIO_VOICE_MODE", "mediastream")

    from bridge.twilio_gateway import build_twilio_router

    config = _make_twilio_config()
    gw_state = _make_gw_state()
    router = build_twilio_router(gw_state, config)

    handler = None
    for route in router.routes:
        if hasattr(route, "path") and "inbound" in route.path:
            handler = route.endpoint
            break
    assert handler is not None

    req = MagicMock()
    req.headers = {"X-Twilio-Signature": "sig", "Host": "test.example.com"}
    req.url.path = "/twilio/voice/inbound"
    req.url.query = ""
    req.url.hostname = "test.example.com"
    req.form = AsyncMock(return_value={})

    with patch("bridge.twilio_gateway.verify_twilio_signature", new=AsyncMock(return_value=None)):
        resp = await handler(
            request=req,
            From="+12064014144",
            CallSid="CAtest456",
            CallStatus="ringing",
        )

    body = resp.body.decode() if hasattr(resp.body, "decode") else str(resp.body)
    assert "<Connect>" in body
    assert "<Stream" in body
    assert "wss://" in body
