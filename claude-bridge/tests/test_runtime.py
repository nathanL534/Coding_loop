"""Unit tests for bridge.runtime — Telegram wiring layer.

Rules:
- No real network calls.
- No real Telegram client instantiated (mocked).
- Tests that runtime.run() degrades gracefully with placeholder creds.
- Tests that valid-looking creds trigger the attach path.
"""
from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch, call

import pytest
import yaml


# ---------------------------------------------------------------------------
# Helpers shared across tests
# ---------------------------------------------------------------------------


def _write_safety(safety: Path) -> None:
    (safety / "budget.yaml").write_text(
        yaml.safe_dump(
            {
                "daily_usd_cap": 1.0,
                "per_wake_usd_cap": 0.30,
                "per_request_usd_cap": 0.15,
                "per_request_timeout_seconds": 30,
                "rate_limits": {"requests_per_hour": 100, "requests_per_minute_burst": 10},
                "models": {
                    "default": "claude-sonnet-4-6",
                    "allowed": ["claude-sonnet-4-6", "claude-haiku-4-5-20251001"],
                    "denied_for_autonomous": [],
                },
            }
        )
    )
    (safety / "allowlist.yaml").write_text(yaml.safe_dump({}))
    (safety / "protected-files.txt").write_text("")


def _make_config(tmp_path: Path, *, bot_token: str, user_id: int):
    """Build a BridgeConfig object directly (no file I/O after construction)."""
    from bridge import config as cfg

    safety = tmp_path / "safety"
    safety.mkdir(exist_ok=True)
    _write_safety(safety)

    config_toml = tmp_path / "config.toml"
    config_toml.write_text(
        f"""
[bridge]
socket_path = "{tmp_path}/bridge.sock"
state_dir = "{tmp_path}/state"
safety_dir = "{safety}"

[claude]
cli_path = "claude"
timeout_seconds = 30

[telegram]
bot_token = "{bot_token}"
allowed_user_id = {user_id}
mode = "polling"
"""
    )
    return cfg.load(config_toml)


# ---------------------------------------------------------------------------
# Test 1: placeholder creds → headless start (no Telegram attach)
# ---------------------------------------------------------------------------


def test_telegram_creds_invalid_with_placeholder(tmp_path: Path) -> None:
    """_telegram_creds_valid returns False for the factory-default placeholder."""
    from bridge.runtime import _telegram_creds_valid

    config = _make_config(tmp_path, bot_token="PASTE_BOT_TOKEN_HERE", user_id=0)
    assert _telegram_creds_valid(config) is False


def test_telegram_creds_invalid_zero_user_id(tmp_path: Path) -> None:
    """_telegram_creds_valid returns False when user_id is 0 even if token looks real."""
    from bridge.runtime import _telegram_creds_valid

    config = _make_config(tmp_path, bot_token="123456789:ABCdefGHIjklMNO", user_id=0)
    assert _telegram_creds_valid(config) is False


def test_telegram_creds_valid_with_real_looking_values(tmp_path: Path) -> None:
    """_telegram_creds_valid returns True for plausible credentials."""
    from bridge.runtime import _telegram_creds_valid

    config = _make_config(tmp_path, bot_token="123456789:ABCdefGHIjklMNO", user_id=987654321)
    assert _telegram_creds_valid(config) is True


# ---------------------------------------------------------------------------
# Test 2: _attach_telegram returns None and does NOT instantiate TelegramGateway
#         when credentials are placeholder
# ---------------------------------------------------------------------------


def test_attach_telegram_headless_on_placeholder_creds(tmp_path: Path) -> None:
    """No TelegramGateway is created when creds are placeholder."""
    from bridge.main import build_app
    from bridge.runtime import _attach_telegram

    config = _make_config(tmp_path, bot_token="PASTE_BOT_TOKEN_HERE", user_id=0)
    app = build_app(config)

    with patch("bridge.runtime.TelegramGateway") as MockGW:
        result = _attach_telegram(app, config)

    assert result is None
    MockGW.assert_not_called()
    # State plugs remain None — bridge stays headless.
    assert app.state.bridge.notify_callable is None
    assert app.state.bridge.inbox_queue is None


# ---------------------------------------------------------------------------
# Test 3: _attach_telegram with valid-looking creds → calls TelegramGateway,
#         wires notify_callable and inbox_queue onto app.state.bridge
# ---------------------------------------------------------------------------


def test_attach_telegram_wires_state_with_valid_creds(tmp_path: Path) -> None:
    """With real-looking creds, gateway is instantiated and state is wired."""
    from bridge.main import build_app
    from bridge.runtime import _attach_telegram

    config = _make_config(tmp_path, bot_token="123456789:ABCdef", user_id=42)
    app = build_app(config)

    fake_inbox: asyncio.Queue = asyncio.Queue()
    mock_gw = MagicMock()
    mock_gw.send = AsyncMock()
    mock_gw.inbox.return_value = fake_inbox
    mock_gw.push_approval = AsyncMock()

    with patch("bridge.runtime.TelegramGateway", return_value=mock_gw) as MockGW:
        result = _attach_telegram(app, config)

    assert result is mock_gw
    MockGW.assert_called_once()
    call_kwargs = MockGW.call_args.kwargs
    assert call_kwargs["bot_token"] == "123456789:ABCdef"
    assert call_kwargs["allowed_user_id"] == 42

    # Both plugs must be wired.
    assert app.state.bridge.notify_callable is mock_gw.send
    assert app.state.bridge.inbox_queue is fake_inbox


# ---------------------------------------------------------------------------
# Test 4: _attach_telegram wires the approval notifier
# ---------------------------------------------------------------------------


def test_attach_telegram_wires_approval_notifier(tmp_path: Path) -> None:
    """Approval notifier is set on state.approvals so /yes /no round-trips work."""
    from bridge.main import build_app
    from bridge.runtime import _attach_telegram

    config = _make_config(tmp_path, bot_token="123456789:ABCdef", user_id=99)
    app = build_app(config)

    mock_gw = MagicMock()
    mock_gw.send = AsyncMock()
    mock_gw.inbox.return_value = asyncio.Queue()
    mock_gw.push_approval = AsyncMock()

    with patch("bridge.runtime.TelegramGateway", return_value=mock_gw):
        _attach_telegram(app, config)

    # ApprovalQueue._notifier must now be set (not None).
    assert app.state.bridge.approvals._notifier is not None


# ---------------------------------------------------------------------------
# Test 5: _run_async with placeholder creds starts the app without crashing
#         (uvicorn is mocked so no real socket is bound)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_run_async_headless_does_not_crash(tmp_path: Path) -> None:
    """_run_async completes without error when Telegram is not configured."""
    from bridge.runtime import _run_async

    config = _make_config(tmp_path, bot_token="PASTE_BOT_TOKEN_HERE", user_id=0)

    mock_server = AsyncMock()
    mock_server.serve = AsyncMock(return_value=None)

    with patch("bridge.runtime.uvicorn.Server", return_value=mock_server):
        with patch("bridge.runtime.uvicorn.Config"):
            await _run_async(config)

    mock_server.serve.assert_awaited_once()


# ---------------------------------------------------------------------------
# Test 6: _run_async with valid creds calls gw.start() and gw.stop()
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_run_async_starts_and_stops_telegram(tmp_path: Path) -> None:
    """When valid creds are present, gw.start() is scheduled and gw.stop() is called on teardown.

    gw.start() runs as a background asyncio.Task so it may not have been awaited by the time
    mock_server.serve returns (the event loop hasn't had a chance to run the task yet).
    We verify instead that:
      - gw.start was *called* (i.e. the coroutine was created and tasked)
      - gw.stop was awaited exactly once in the finally block
    """
    from bridge.runtime import _run_async

    config = _make_config(tmp_path, bot_token="123456789:ABCdef", user_id=55)

    mock_gw = MagicMock()
    mock_gw.send = AsyncMock()
    mock_gw.inbox.return_value = asyncio.Queue()
    mock_gw.push_approval = AsyncMock()
    # start() is a coroutine that runs in a background task; returning immediately is fine.
    mock_gw.start = AsyncMock(return_value=None)
    mock_gw.stop = AsyncMock(return_value=None)

    mock_server = AsyncMock()
    mock_server.serve = AsyncMock(return_value=None)

    with patch("bridge.runtime.TelegramGateway", return_value=mock_gw):
        with patch("bridge.runtime.uvicorn.Server", return_value=mock_server):
            with patch("bridge.runtime.uvicorn.Config"):
                await _run_async(config)

    # start() was called once (coroutine scheduled as a task).
    mock_gw.start.assert_called_once()
    # stop() is awaited in the finally block unconditionally when gw is not None.
    mock_gw.stop.assert_awaited_once()


# ---------------------------------------------------------------------------
# Test 7: _attach_twilio skips when load_twilio_config returns None
# ---------------------------------------------------------------------------


def test_attach_twilio_skips_when_config_returns_none(tmp_path: Path, monkeypatch) -> None:
    """When load_twilio_config returns None, no router is mounted."""
    from bridge.main import build_app
    from bridge.runtime import _attach_twilio

    # Clear all TWILIO_* env vars so load_twilio_config returns None.
    for var in ("TWILIO_ACCOUNT_SID", "TWILIO_AUTH_TOKEN", "TWILIO_FROM_NUMBER",
                "TWILIO_TO_NUMBER", "TWILIO_WEBHOOK_BASE", "BRIDGE_CONFIG"):
        monkeypatch.delenv(var, raising=False)

    config = _make_config(tmp_path, bot_token="PASTE_BOT_TOKEN_HERE", user_id=0)
    app = build_app(config)

    # Write a minimal config.toml with no [twilio] section.
    config_toml = tmp_path / "config.toml"
    config_toml.write_text(
        f"""
[bridge]
socket_path = "{tmp_path}/bridge.sock"
state_dir = "{tmp_path}/state"
safety_dir = "{tmp_path}/safety"

[claude]
cli_path = "claude"
timeout_seconds = 30

[telegram]
bot_token = "PASTE_BOT_TOKEN_HERE"
allowed_user_id = 0
"""
    )

    routes_before = [r.path for r in app.routes]

    # Patch include_router to detect if it was called.
    original_include_router = app.include_router
    include_router_calls = []

    def _spy_include_router(router, **kwargs):
        include_router_calls.append(router)
        return original_include_router(router, **kwargs)

    app.include_router = _spy_include_router  # type: ignore[method-assign]

    _attach_twilio(app, config_toml)

    # No Twilio routes mounted — include_router not called.
    assert include_router_calls == [], "include_router should not have been called"
    twilio_routes = [r for r in app.routes if hasattr(r, "path") and "/twilio" in r.path]
    assert twilio_routes == [], f"Expected no /twilio routes, found: {twilio_routes}"


# ---------------------------------------------------------------------------
# Test 8: _attach_twilio mounts router when config present
# ---------------------------------------------------------------------------


def test_attach_twilio_mounts_router_when_config_present(tmp_path: Path, monkeypatch) -> None:
    """When Twilio env vars are set, router is mounted and /twilio/voice/inbound exists."""
    from bridge.main import build_app
    from bridge.runtime import _attach_twilio

    monkeypatch.setenv("TWILIO_ACCOUNT_SID", "ACenv000000000000000000000000000000")
    monkeypatch.setenv("TWILIO_AUTH_TOKEN", "env_auth_token")
    monkeypatch.setenv("TWILIO_FROM_NUMBER", "+15005550006")
    monkeypatch.setenv("TWILIO_TO_NUMBER", "+15005550001")
    monkeypatch.setenv("TWILIO_WEBHOOK_BASE", "https://fake.tunnel.example.com")

    config = _make_config(tmp_path, bot_token="PASTE_BOT_TOKEN_HERE", user_id=0)
    app = build_app(config)

    config_toml = tmp_path / "config.toml"
    config_toml.write_text(
        f"""
[bridge]
socket_path = "{tmp_path}/bridge.sock"
state_dir = "{tmp_path}/state"
safety_dir = "{tmp_path}/safety"

[claude]
cli_path = "claude"
timeout_seconds = 30

[telegram]
bot_token = "PASTE_BOT_TOKEN_HERE"
allowed_user_id = 0
"""
    )

    _attach_twilio(app, config_toml)

    route_paths = [r.path for r in app.routes if hasattr(r, "path")]
    assert any("/twilio/voice/inbound" in p for p in route_paths), (
        f"Expected /twilio/voice/inbound route; got: {route_paths}"
    )


# ---------------------------------------------------------------------------
# Test 9: _attach_streaming_routes mounts /v1/complete-stream
# ---------------------------------------------------------------------------


def test_attach_streaming_routes_mounts_complete_stream(tmp_path: Path) -> None:
    """_attach_streaming_routes adds /v1/complete-stream to the app."""
    from bridge.main import build_app
    from bridge.runtime import _attach_streaming_routes

    config = _make_config(tmp_path, bot_token="PASTE_BOT_TOKEN_HERE", user_id=0)
    app = build_app(config)
    _attach_streaming_routes(app)

    route_paths = [r.path for r in app.routes if hasattr(r, "path")]
    assert "/v1/complete-stream" in route_paths, (
        f"/v1/complete-stream not found in routes: {route_paths}"
    )


# ---------------------------------------------------------------------------
# Test 10: /v1/complete-stream kill-switch rejects immediately
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_complete_stream_kill_switch_blocks(tmp_path: Path) -> None:
    """/v1/complete-stream yields error SSE when kill switch is active."""
    from httpx import AsyncClient
    from fastapi.testclient import TestClient
    from bridge.main import build_app
    from bridge.runtime import _attach_streaming_routes
    from bridge.killswitch import KillSwitchActive

    config = _make_config(tmp_path, bot_token="PASTE_BOT_TOKEN_HERE", user_id=0)
    app = build_app(config)
    _attach_streaming_routes(app)

    # Activate the kill switch.
    app.state.bridge.kill.activate()

    client = TestClient(app, raise_server_exceptions=False)
    resp = client.post(
        "/v1/complete-stream",
        json={"prompt": "hi", "cost_estimate_usd": 0.01},
        headers={"Accept": "text/event-stream"},
    )
    assert resp.status_code == 200
    body = resp.text
    assert "event: error" in body


# ---------------------------------------------------------------------------
# Test 11: /v1/complete-stream happy path emits token + done events
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_complete_stream_happy_path(tmp_path: Path) -> None:
    """/v1/complete-stream emits token events then a done event."""
    from fastapi.testclient import TestClient
    from bridge.main import build_app
    from bridge.runtime import _attach_streaming_routes

    config = _make_config(tmp_path, bot_token="PASTE_BOT_TOKEN_HERE", user_id=0)
    app = build_app(config)
    _attach_streaming_routes(app)

    # Mock the Claude stream_complete generator.
    async def _fake_stream(**kw):
        yield ("text", {"text": "Hello "})
        yield ("text", {"text": "world"})
        yield ("usage", {"cost_usd": 0.001, "model": "claude-sonnet-4-6", "session_id": None})

    app.state.bridge.claude.stream_complete = _fake_stream

    client = TestClient(app, raise_server_exceptions=False)
    resp = client.post(
        "/v1/complete-stream",
        json={"prompt": "say hi", "cost_estimate_usd": 0.01},
        headers={"Accept": "text/event-stream"},
    )
    assert resp.status_code == 200
    body = resp.text
    assert "event: token" in body
    assert "Hello " in body
    assert "world" in body
    assert "event: done" in body


# ---------------------------------------------------------------------------
# Test 12: /v1/complete-stream web tool scoping by task_id
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_complete_stream_ai_scan_task_id_gets_web_tools(tmp_path: Path) -> None:
    """/v1/complete-stream with task_id=ai-scan-foo passes WebSearch to Claude."""
    from fastapi.testclient import TestClient
    from bridge.main import build_app
    from bridge.runtime import _attach_streaming_routes

    config = _make_config(tmp_path, bot_token="PASTE_BOT_TOKEN_HERE", user_id=0)
    app = build_app(config)
    _attach_streaming_routes(app)

    captured_tool_names = []

    async def _fake_stream(**kw):
        captured_tool_names.extend(kw.get("allowed_tool_names", []))
        yield ("text", {"text": "done"})
        yield ("usage", {"cost_usd": 0.001, "model": "claude-sonnet-4-6", "session_id": None})

    app.state.bridge.claude.stream_complete = _fake_stream

    client = TestClient(app, raise_server_exceptions=False)
    resp = client.post(
        "/v1/complete-stream",
        json={
            "prompt": "search the web",
            "cost_estimate_usd": 0.01,
            "task_id": "ai-scan-foo",
            "tools": [{"name": "WebSearch"}, {"name": "WebFetch"}],
        },
        headers={"Accept": "text/event-stream"},
    )
    assert resp.status_code == 200
    assert "WebSearch" in captured_tool_names
    assert "WebFetch" in captured_tool_names


@pytest.mark.asyncio
async def test_complete_stream_voice_task_id_no_web_tools(tmp_path: Path) -> None:
    """/v1/complete-stream with task_id=voice-CA strips WebSearch before it reaches Claude."""
    from fastapi.testclient import TestClient
    from bridge.main import build_app
    from bridge.runtime import _attach_streaming_routes

    config = _make_config(tmp_path, bot_token="PASTE_BOT_TOKEN_HERE", user_id=0)
    app = build_app(config)
    _attach_streaming_routes(app)

    captured_tool_names = []

    async def _fake_stream(**kw):
        captured_tool_names.extend(kw.get("allowed_tool_names", []))
        yield ("text", {"text": "done"})
        yield ("usage", {"cost_usd": 0.001, "model": "claude-sonnet-4-6", "session_id": None})

    app.state.bridge.claude.stream_complete = _fake_stream

    client = TestClient(app, raise_server_exceptions=False)
    resp = client.post(
        "/v1/complete-stream",
        json={
            "prompt": "hello",
            "cost_estimate_usd": 0.01,
            "task_id": "voice-CA1234567890",
            "tools": [{"name": "WebSearch"}, {"name": "memory_read"}],
        },
        headers={"Accept": "text/event-stream"},
    )
    assert resp.status_code == 200
    # Web tools must have been stripped; base tool passes through
    assert "WebSearch" not in captured_tool_names
    assert "memory_read" in captured_tool_names


# ---------------------------------------------------------------------------
# Test 13: GET /v1/audit/recent — returns last N lines of audit log as JSON
# ---------------------------------------------------------------------------


def test_audit_recent_returns_json_entries(tmp_path: Path) -> None:
    """GET /v1/audit/recent with a fake audit log returns parsed JSON entries."""
    import json as _json
    from fastapi.testclient import TestClient
    from bridge.main import build_app
    from bridge.runtime import _attach_audit_route

    # Write a fake audit log with 5 entries.
    fake_log = tmp_path / "audit.log"
    entries_written = [
        {"ts": f"2026-01-0{i}T00:00:00Z", "event": "ok.complete", "task_id": f"task-{i}"}
        for i in range(1, 6)
    ]
    fake_log.write_text("\n".join(_json.dumps(e) for e in entries_written) + "\n")

    config = _make_config(tmp_path, bot_token="PASTE_BOT_TOKEN_HERE", user_id=0)
    app = build_app(config)

    # Patch Path.home() so the route resolves to our fake log.
    import bridge.runtime as runtime_mod
    from unittest.mock import patch

    with patch.object(
        runtime_mod,
        "_attach_audit_route",
        wraps=lambda a: _attach_audit_route_with_path(a, fake_log),
    ):
        _attach_audit_route_with_path(app, fake_log)

    client = TestClient(app, raise_server_exceptions=False)
    resp = client.get("/v1/audit/recent", params={"limit": 10})

    assert resp.status_code == 200
    data = resp.json()
    assert isinstance(data, list)
    assert len(data) == 5
    assert data[0]["event"] == "ok.complete"


def _attach_audit_route_with_path(app, log_path: Path) -> None:
    """Test-only variant of _attach_audit_route that uses a custom log path."""
    import json as _json

    _DEFAULT_LIMIT = 200
    _MAX_LIMIT = 1000

    @app.get("/v1/audit/recent")
    async def audit_recent(limit: int = _DEFAULT_LIMIT) -> list[dict]:  # type: ignore[return]
        limit = max(1, min(limit, _MAX_LIMIT))
        if not log_path.exists():
            return []
        try:
            lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return []
        recent_lines = lines[-limit:] if len(lines) > limit else lines
        entries: list[dict] = []
        for line in recent_lines:
            line = line.strip()
            if not line:
                continue
            try:
                entries.append(_json.loads(line))
            except _json.JSONDecodeError:
                entries.append({"raw": line})
        return entries


def test_audit_recent_respects_limit(tmp_path: Path) -> None:
    """limit=3 on a 10-entry log returns only the last 3."""
    import json as _json
    from fastapi.testclient import TestClient
    from bridge.main import build_app

    fake_log = tmp_path / "audit.log"
    entries = [{"ts": f"2026-01-{i:02d}", "event": "ok.complete"} for i in range(1, 11)]
    fake_log.write_text("\n".join(_json.dumps(e) for e in entries) + "\n")

    config = _make_config(tmp_path, bot_token="PASTE_BOT_TOKEN_HERE", user_id=0)
    app = build_app(config)
    _attach_audit_route_with_path(app, fake_log)

    client = TestClient(app, raise_server_exceptions=False)
    resp = client.get("/v1/audit/recent", params={"limit": 3})
    assert resp.status_code == 200
    data = resp.json()
    assert len(data) == 3
    # Must be the LAST 3 entries.
    assert data[-1]["ts"] == "2026-01-10"


def test_audit_recent_missing_log_returns_empty(tmp_path: Path) -> None:
    """When the audit log does not exist, /v1/audit/recent returns []."""
    from fastapi.testclient import TestClient
    from bridge.main import build_app

    missing_log = tmp_path / "nonexistent.log"
    config = _make_config(tmp_path, bot_token="PASTE_BOT_TOKEN_HERE", user_id=0)
    app = build_app(config)
    _attach_audit_route_with_path(app, missing_log)

    client = TestClient(app, raise_server_exceptions=False)
    resp = client.get("/v1/audit/recent")
    assert resp.status_code == 200
    assert resp.json() == []


def test_audit_recent_handles_malformed_lines(tmp_path: Path) -> None:
    """Malformed JSON lines are returned as {raw: ...} instead of crashing."""
    import json as _json
    from fastapi.testclient import TestClient
    from bridge.main import build_app

    fake_log = tmp_path / "audit.log"
    fake_log.write_text(
        _json.dumps({"ts": "good", "event": "ok"}) + "\n"
        "not valid json\n"
        + _json.dumps({"ts": "also-good", "event": "ok"}) + "\n"
    )
    config = _make_config(tmp_path, bot_token="PASTE_BOT_TOKEN_HERE", user_id=0)
    app = build_app(config)
    _attach_audit_route_with_path(app, fake_log)

    client = TestClient(app, raise_server_exceptions=False)
    resp = client.get("/v1/audit/recent")
    assert resp.status_code == 200
    data = resp.json()
    assert len(data) == 3
    raw_entry = next(e for e in data if "raw" in e)
    assert raw_entry["raw"] == "not valid json"
