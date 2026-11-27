"""Unit tests for twilio_gateway.py.

These tests do NOT make any network calls to Twilio.
They verify the feature-flag (off-by-default) behaviour and stub contracts.
"""
from __future__ import annotations

import os
import tomllib
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from bridge.twilio_gateway import (
    TwilioConfig,
    TwilioGatewayState,
    load_twilio_config,
    originate_outbound_call,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _write_toml(tmp_path: Path, content: str) -> Path:
    p = tmp_path / "config.toml"
    p.write_text(content)
    return p


# ---------------------------------------------------------------------------
# Test 1: load_twilio_config returns None when [twilio] section is absent
# ---------------------------------------------------------------------------


def test_load_twilio_config_returns_none_when_section_absent(tmp_path: Path, monkeypatch) -> None:
    """Feature flag is off when config has no [twilio] section."""
    # Clear any TWILIO_* env vars that may have been loaded from a .env file by
    # another module at import time (e.g. bridge.runtime calls load_dotenv).
    for var in ("TWILIO_ACCOUNT_SID", "TWILIO_AUTH_TOKEN", "TWILIO_FROM_NUMBER", "TWILIO_TO_NUMBER"):
        monkeypatch.delenv(var, raising=False)
    config_path = _write_toml(
        tmp_path,
        """
[bridge]
socket_path = "/tmp/test.sock"
state_dir = "/tmp/test-state"
safety_dir = "/tmp/test-safety"

[telegram]
bot_token = "token"
allowed_user_id = 12345

[claude]
cli_path = "claude"
timeout_seconds = 120
""",
    )
    result = load_twilio_config(config_path)
    assert result is None, "Expected None when [twilio] section is absent"


# ---------------------------------------------------------------------------
# Test 2: load_twilio_config parses a valid [twilio] section correctly
# ---------------------------------------------------------------------------


def test_load_twilio_config_parses_section_correctly(tmp_path: Path, monkeypatch) -> None:
    """Config loader extracts all required fields into TwilioConfig."""
    # Clear any TWILIO_* env vars that may have leaked in from a .env file.
    for var in ("TWILIO_ACCOUNT_SID", "TWILIO_AUTH_TOKEN", "TWILIO_FROM_NUMBER", "TWILIO_TO_NUMBER"):
        monkeypatch.delenv(var, raising=False)
    config_path = _write_toml(
        tmp_path,
        """
[bridge]
socket_path = "/tmp/test.sock"
state_dir = "/tmp/test-state"
safety_dir = "/tmp/test-safety"

[telegram]
bot_token = "token"
allowed_user_id = 12345

[claude]
cli_path = "claude"
timeout_seconds = 120

[twilio]
account_sid = "ACtest000000000000000000000000000000"
auth_token   = "test_auth_token_secret"
phone_number_e164 = "+14155550000"
allowed_caller_ids = ["+14155559999"]
public_webhook_base = "https://example.ngrok.io"
""",
    )
    cfg = load_twilio_config(config_path)

    assert cfg is not None, "Expected TwilioConfig, got None"
    assert isinstance(cfg, TwilioConfig)
    assert cfg.account_sid == "ACtest000000000000000000000000000000"
    assert cfg.auth_token == "test_auth_token_secret"
    assert cfg.phone_number_e164 == "+14155550000"
    assert cfg.allowed_caller_ids == ("+14155559999",)
    assert cfg.public_webhook_base == "https://example.ngrok.io"


# ---------------------------------------------------------------------------
# Test 3: originate_outbound_call raises NotImplementedError (stub contract)
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Test 4: env vars alone (no [twilio] TOML section) populate config
# ---------------------------------------------------------------------------

_NO_TWILIO_TOML = """
[bridge]
socket_path = "/tmp/test.sock"
state_dir = "/tmp/test-state"
safety_dir = "/tmp/test-safety"

[telegram]
bot_token = "token"
allowed_user_id = 12345

[claude]
cli_path = "claude"
timeout_seconds = 120
"""


def test_load_twilio_config_from_env_vars_only(tmp_path: Path, monkeypatch) -> None:
    """All four TWILIO_* env vars set, no [twilio] TOML → config populated from env.

    TWILIO_WEBHOOK_BASE is also required in env-only mode — the gateway refuses to
    mount with empty webhook URLs to prevent sending malformed TwiML to Twilio.
    """
    monkeypatch.setenv("TWILIO_ACCOUNT_SID", "ACenv000000000000000000000000000000")
    monkeypatch.setenv("TWILIO_AUTH_TOKEN",  "env_auth_token")
    monkeypatch.setenv("TWILIO_FROM_NUMBER", "+15005550006")
    monkeypatch.setenv("TWILIO_TO_NUMBER",   "+15005550001")
    monkeypatch.setenv("TWILIO_WEBHOOK_BASE", "https://fake.tunnel.example.com")

    config_path = _write_toml(tmp_path, _NO_TWILIO_TOML)
    cfg = load_twilio_config(config_path)

    assert cfg is not None
    assert cfg.account_sid == "ACenv000000000000000000000000000000"
    assert cfg.auth_token == "env_auth_token"
    assert cfg.phone_number_e164 == "+15005550006"
    assert cfg.allowed_caller_ids == ("+15005550001",)
    assert cfg.public_webhook_base == "https://fake.tunnel.example.com"


# ---------------------------------------------------------------------------
# Test 5: env vars override TOML values when both are present
# ---------------------------------------------------------------------------


def test_env_vars_override_toml_values(tmp_path: Path, monkeypatch) -> None:
    """Env vars take precedence over values in the [twilio] TOML section."""
    monkeypatch.setenv("TWILIO_ACCOUNT_SID", "ACenv_override_sid")
    monkeypatch.setenv("TWILIO_AUTH_TOKEN",  "env_override_token")
    monkeypatch.setenv("TWILIO_FROM_NUMBER", "+15005550099")
    monkeypatch.setenv("TWILIO_TO_NUMBER",   "+15005550088")

    config_path = _write_toml(
        tmp_path,
        """
[twilio]
account_sid = "ACtoml000000000000000000000000000000"
auth_token   = "toml_auth_token"
phone_number_e164 = "+14155550000"
allowed_caller_ids = ["+14155559999"]
public_webhook_base = "https://example.ngrok.io"
""",
    )
    cfg = load_twilio_config(config_path)

    assert cfg is not None
    # Env values win for all four overridable fields.
    assert cfg.account_sid == "ACenv_override_sid"
    assert cfg.auth_token == "env_override_token"
    assert cfg.phone_number_e164 == "+15005550099"
    assert cfg.allowed_caller_ids == ("+15005550088",)
    # public_webhook_base comes from TOML (no env var for it).
    assert cfg.public_webhook_base == "https://example.ngrok.io"


# ---------------------------------------------------------------------------
# Test 6: partial env vars (missing some) → ValueError naming the missing ones
# ---------------------------------------------------------------------------


def test_partial_env_vars_raise_value_error(tmp_path: Path, monkeypatch) -> None:
    """Setting only some TWILIO_* env vars raises ValueError listing the missing ones."""
    # Set only SID — the other three are absent.
    monkeypatch.setenv("TWILIO_ACCOUNT_SID", "ACenv000000000000000000000000000000")
    # Ensure the others are definitely unset.
    for var in ("TWILIO_AUTH_TOKEN", "TWILIO_FROM_NUMBER", "TWILIO_TO_NUMBER"):
        monkeypatch.delenv(var, raising=False)

    config_path = _write_toml(tmp_path, _NO_TWILIO_TOML)

    with pytest.raises(ValueError, match="TWILIO_AUTH_TOKEN"):
        load_twilio_config(config_path)


# ---------------------------------------------------------------------------
# Test 3 (original): originate_outbound_call raises NotImplementedError (stub contract)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_originate_outbound_call_raises_not_implemented(tmp_path: Path) -> None:
    """Stub must raise NotImplementedError — callers must not assume it works."""
    config_path = _write_toml(
        tmp_path,
        """
[twilio]
account_sid = "ACtest000000000000000000000000000000"
auth_token   = "test_auth_token_secret"
phone_number_e164 = "+14155550000"
allowed_caller_ids = ["+14155559999"]
public_webhook_base = "https://example.ngrok.io"
""",
    )
    cfg = load_twilio_config(config_path)
    assert cfg is not None

    mock_kill = MagicMock()
    mock_budget = AsyncMock()

    with pytest.raises(NotImplementedError):
        await originate_outbound_call(
            cfg,
            to_e164="+14155559999",
            text="Test message",
            reason="unit test",
            kill_switch=mock_kill,
            budget=mock_budget,
        )


# ---------------------------------------------------------------------------
# Helpers for signature-validation tests
# ---------------------------------------------------------------------------

from fastapi import FastAPI
from fastapi.responses import PlainTextResponse
from httpx import AsyncClient, ASGITransport
from twilio.request_validator import RequestValidator
from unittest.mock import patch

from bridge.twilio_gateway import (
    TwilioConfig,
    TwilioGatewayState,
    build_twilio_router,
)
from bridge.killswitch import KillSwitch


_TEST_AUTH_TOKEN = "test_sig_auth_token_abc123"
_TEST_WEBHOOK_BASE = "https://example.cloudflare.com"


def _make_config() -> TwilioConfig:
    return TwilioConfig(
        account_sid="ACtest000000000000000000000000000000",
        auth_token=_TEST_AUTH_TOKEN,
        phone_number_e164="+14155550000",
        allowed_caller_ids=("+14155559999",),
        public_webhook_base=_TEST_WEBHOOK_BASE,
    )


def _make_gw_state(
    *,
    kill_switch=None,
    budget=None,
    claude=None,
    audit=None,
    policy=None,
) -> TwilioGatewayState:
    """Build a TwilioGatewayState with sensible mocks for all required fields."""
    if kill_switch is None:
        kill_switch = MagicMock(spec=KillSwitch)
        kill_switch.check.return_value = None  # open by default

    if budget is None:
        budget = AsyncMock()
        budget.reserve = AsyncMock(return_value=None)
        budget.settle = AsyncMock(return_value=None)

    if claude is None:
        from bridge.claude_client import ClaudeResult
        claude = AsyncMock()
        claude.complete = AsyncMock(
            return_value=ClaudeResult(
                content="default mock reply",
                model="claude-sonnet-4-6",
                cost_usd=0.001,
                duration_ms=500,
                raw={},
            )
        )

    if audit is None:
        audit = AsyncMock()
        audit.write = AsyncMock(return_value=None)

    if policy is None:
        from bridge.policy import Policy, PolicyDecision
        policy = MagicMock(spec=Policy)
        policy.evaluate.return_value = PolicyDecision(
            allowed=True,
            model="claude-sonnet-4-6",
            system_prompt="test system",
            tools=[],
            allowed_tool_names=[],
        )

    return TwilioGatewayState(
        kill_switch=kill_switch,
        budget=budget,
        claude=claude,
        audit=audit,
        policy=policy,
    )


def _make_app(config: TwilioConfig, gw_state: TwilioGatewayState | None = None) -> FastAPI:
    """Build a minimal FastAPI app with the Twilio router wired in."""
    if gw_state is None:
        gw_state = _make_gw_state()
    app = FastAPI()
    app.include_router(build_twilio_router(gw_state, config))
    return app


def _sign(url: str, params: dict) -> str:
    """Compute the HMAC-SHA1 Twilio signature for a URL + POST params."""
    return RequestValidator(_TEST_AUTH_TOKEN).compute_signature(url, params)


# ---------------------------------------------------------------------------
# Test 7: valid signature passes — 200 response with TwiML
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_verify_twilio_signature_valid_passes() -> None:
    """A request with a correctly computed signature reaches the handler (HTTP 200)."""
    config = _make_config()
    app = _make_app(config)

    url = f"{_TEST_WEBHOOK_BASE}/twilio/voice/inbound"
    params = {"From": "+14155559999", "CallSid": "CAabc", "CallStatus": "ringing"}
    signature = _sign(url, params)

    async with AsyncClient(transport=ASGITransport(app=app), base_url=_TEST_WEBHOOK_BASE) as client:
        response = await client.post(
            "/twilio/voice/inbound",
            data=params,
            headers={
                "X-Twilio-Signature": signature,
                "X-Forwarded-Proto": "https",
                "Host": "example.cloudflare.com",
            },
        )
    assert response.status_code == 200


# ---------------------------------------------------------------------------
# Test 8: bad signature returns 403
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_verify_twilio_signature_bad_sig_returns_403() -> None:
    """A request with a tampered signature is rejected with HTTP 403."""
    config = _make_config()
    app = _make_app(config)

    params = {"From": "+14155559999", "CallSid": "CAabc", "CallStatus": "ringing"}

    async with AsyncClient(transport=ASGITransport(app=app), base_url=_TEST_WEBHOOK_BASE) as client:
        response = await client.post(
            "/twilio/voice/inbound",
            data=params,
            headers={
                "X-Twilio-Signature": "invalidsignature==",
                "X-Forwarded-Proto": "https",
                "Host": "example.cloudflare.com",
            },
        )
    assert response.status_code == 403


# ---------------------------------------------------------------------------
# Test 9: missing signature header returns 403
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_verify_twilio_signature_missing_header_returns_403() -> None:
    """A request with no X-Twilio-Signature header is rejected with HTTP 403."""
    config = _make_config()
    app = _make_app(config)

    params = {"From": "+14155559999", "CallSid": "CAabc", "CallStatus": "ringing"}

    async with AsyncClient(transport=ASGITransport(app=app), base_url=_TEST_WEBHOOK_BASE) as client:
        response = await client.post(
            "/twilio/voice/inbound",
            data=params,
            # No X-Twilio-Signature header
        )
    assert response.status_code == 403


# ---------------------------------------------------------------------------
# Test 10: X-Forwarded-Proto and Host headers are used in URL reconstruction
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_verify_twilio_signature_uses_forwarded_headers() -> None:
    """URL reconstruction uses X-Forwarded-Proto and Host, not the internal request URL."""
    config = _make_config()
    app = _make_app(config)

    # Twilio signed against the external https URL.
    external_url = "https://example.cloudflare.com/twilio/voice/inbound"
    params = {"From": "+14155559999", "CallSid": "CAxyz", "CallStatus": "ringing"}
    signature = _sign(external_url, params)

    # The ASGI transport uses http internally; the forwarded headers tell our code
    # to reconstruct the https external URL for validation.
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://localhost") as client:
        response = await client.post(
            "/twilio/voice/inbound",
            data=params,
            headers={
                "X-Twilio-Signature": signature,
                "X-Forwarded-Proto": "https",   # ← overrides http
                "Host": "example.cloudflare.com",  # ← overrides localhost
            },
        )
    assert response.status_code == 200


# ---------------------------------------------------------------------------
# New tests: voice_speech with real Claude call path
# ---------------------------------------------------------------------------


def _sign_speech(url: str, params: dict) -> str:
    return RequestValidator(_TEST_AUTH_TOKEN).compute_signature(url, params)


_SPEECH_URL = f"{_TEST_WEBHOOK_BASE}/twilio/voice/speech"


async def _post_speech(client, params: dict):
    """POST a signed speech webhook."""
    sig = _sign_speech(_SPEECH_URL, params)
    return await client.post(
        "/twilio/voice/speech",
        data=params,
        headers={
            "X-Twilio-Signature": sig,
            "X-Forwarded-Proto": "https",
            "Host": "example.cloudflare.com",
        },
    )


# ---------------------------------------------------------------------------
# Test 11: happy path — claude called, Say+Gather returned, budget settled
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_voice_speech_calls_claude_and_returns_say_twiml() -> None:
    """Mock claude.complete → fake result; assert <Say> + <Gather> in response."""
    from bridge.claude_client import ClaudeResult

    fake_result = ClaudeResult(
        content="hi back",
        model="claude-sonnet-4-6",
        cost_usd=0.005,
        duration_ms=800,
        raw={},
    )
    claude_mock = AsyncMock()
    claude_mock.complete = AsyncMock(return_value=fake_result)
    budget_mock = AsyncMock()
    budget_mock.reserve = AsyncMock(return_value=None)
    budget_mock.settle = AsyncMock(return_value=None)

    config = _make_config()
    gw_state = _make_gw_state(claude=claude_mock, budget=budget_mock)
    app = _make_app(config, gw_state)

    params = {"From": "+14155559999", "CallSid": "CAtest001", "SpeechResult": "hello", "Confidence": "0.95"}

    async with AsyncClient(transport=ASGITransport(app=app), base_url=_TEST_WEBHOOK_BASE) as client:
        response = await _post_speech(client, params)

    assert response.status_code == 200
    body = response.text
    assert "<Say" in body
    assert "hi back" in body
    assert "<Gather" in body
    assert "/twilio/voice/speech" in body

    # budget.reserve then settle called in order
    budget_mock.reserve.assert_awaited_once()
    budget_mock.settle.assert_awaited_once()
    # settle called with the actual cost
    settle_kwargs = budget_mock.settle.call_args.kwargs
    assert settle_kwargs["actual"] == 0.005


# ---------------------------------------------------------------------------
# Test 12: BudgetExceeded → graceful hangup, no Claude call
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_voice_speech_budget_exceeded_hangs_up_gracefully() -> None:
    """budget.reserve raises BudgetExceeded → TwiML hangup, claude.complete NOT called."""
    from bridge.budget import BudgetExceeded

    budget_mock = AsyncMock()
    budget_mock.reserve = AsyncMock(side_effect=BudgetExceeded("daily cap hit"))
    budget_mock.settle = AsyncMock(return_value=None)
    claude_mock = AsyncMock()
    claude_mock.complete = AsyncMock()

    config = _make_config()
    gw_state = _make_gw_state(claude=claude_mock, budget=budget_mock)
    app = _make_app(config, gw_state)

    params = {"From": "+14155559999", "CallSid": "CAtest002", "SpeechResult": "hello"}

    async with AsyncClient(transport=ASGITransport(app=app), base_url=_TEST_WEBHOOK_BASE) as client:
        response = await _post_speech(client, params)

    assert response.status_code == 200
    body = response.text
    assert "<Hangup" in body or "Goodbye" in body
    # Claude must NOT have been called
    claude_mock.complete.assert_not_awaited()


# ---------------------------------------------------------------------------
# Test 13: kill switch active → hangup, no budget reserve, no Claude call
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_voice_speech_kill_switch_active_hangs_up() -> None:
    """kill_switch.check() raises → TwiML hangup, no budget.reserve, no claude.complete."""
    from bridge.killswitch import KillSwitchActive

    ks_mock = MagicMock()
    ks_mock.check.side_effect = KillSwitchActive("paused")
    budget_mock = AsyncMock()
    budget_mock.reserve = AsyncMock()
    claude_mock = AsyncMock()
    claude_mock.complete = AsyncMock()

    config = _make_config()
    gw_state = _make_gw_state(kill_switch=ks_mock, budget=budget_mock, claude=claude_mock)
    app = _make_app(config, gw_state)

    params = {"From": "+14155559999", "CallSid": "CAtest003", "SpeechResult": "hello"}

    async with AsyncClient(transport=ASGITransport(app=app), base_url=_TEST_WEBHOOK_BASE) as client:
        response = await _post_speech(client, params)

    assert response.status_code == 200
    body = response.text
    assert "<Hangup" in body or "paused" in body.lower() or "Goodbye" in body
    budget_mock.reserve.assert_not_awaited()
    claude_mock.complete.assert_not_awaited()


# ---------------------------------------------------------------------------
# Test 14: audit events — ok.voice_turn on success, error.voice_turn on error
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_voice_speech_audits_ok_event_on_success() -> None:
    """audit.write called with event='ok.voice_turn' on successful Claude call."""
    from bridge.claude_client import ClaudeResult

    fake_result = ClaudeResult(
        content="all good",
        model="claude-sonnet-4-6",
        cost_usd=0.003,
        duration_ms=600,
        raw={},
    )
    claude_mock = AsyncMock()
    claude_mock.complete = AsyncMock(return_value=fake_result)
    audit_mock = AsyncMock()
    audit_mock.write = AsyncMock(return_value=None)

    config = _make_config()
    gw_state = _make_gw_state(claude=claude_mock, audit=audit_mock)
    app = _make_app(config, gw_state)

    params = {"From": "+14155559999", "CallSid": "CAtest004", "SpeechResult": "test input"}

    async with AsyncClient(transport=ASGITransport(app=app), base_url=_TEST_WEBHOOK_BASE) as client:
        await _post_speech(client, params)

    audit_mock.write.assert_awaited_once()
    call_kwargs = audit_mock.write.call_args.kwargs
    assert call_kwargs["event"] == "ok.voice_turn"
    assert call_kwargs["task_id"] == "CAtest004"


@pytest.mark.asyncio
async def test_voice_speech_audits_error_event_on_claude_failure() -> None:
    """audit.write called with event='error.voice_turn' when ClaudeSubprocessError raised."""
    from bridge.claude_client import ClaudeSubprocessError

    claude_mock = AsyncMock()
    claude_mock.complete = AsyncMock(side_effect=ClaudeSubprocessError("subprocess died"))
    audit_mock = AsyncMock()
    audit_mock.write = AsyncMock(return_value=None)

    budget_mock = AsyncMock()
    budget_mock.reserve = AsyncMock(return_value=None)
    budget_mock.settle = AsyncMock(return_value=None)

    config = _make_config()
    gw_state = _make_gw_state(claude=claude_mock, audit=audit_mock, budget=budget_mock)
    app = _make_app(config, gw_state)

    params = {"From": "+14155559999", "CallSid": "CAtest005", "SpeechResult": "test input"}

    async with AsyncClient(transport=ASGITransport(app=app), base_url=_TEST_WEBHOOK_BASE) as client:
        response = await _post_speech(client, params)

    # Must not 5xx — Twilio would retry and double-charge
    assert response.status_code == 200
    body = response.text
    assert "<Hangup" in body or "error" in body.lower()

    audit_mock.write.assert_awaited_once()
    call_kwargs = audit_mock.write.call_args.kwargs
    assert call_kwargs["event"] == "error.voice_turn"

    # settle called with actual=0.0 on error
    settle_kwargs = budget_mock.settle.call_args.kwargs
    assert settle_kwargs["actual"] == 0.0


# ---------------------------------------------------------------------------
# Test 15: voice constant and speechTimeout appear in inbound TwiML
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_inbound_twiml_contains_voice_and_speech_timeout(monkeypatch) -> None:
    """_VOICE and _SPEECH_TIMEOUT_SECONDS constants appear in gather-mode inbound TwiML.

    Force gather mode so we're testing the <Gather> TwiML path — the mediastream
    path returns a <Connect><Stream> response which has no speechTimeout attribute.
    """
    from bridge.twilio_gateway import _VOICE, _SPEECH_TIMEOUT_SECONDS

    # Force gather mode regardless of TWILIO_VOICE_MODE env var.
    monkeypatch.setenv("TWILIO_VOICE_MODE", "gather")

    config = _make_config()
    app = _make_app(config)

    url = f"{_TEST_WEBHOOK_BASE}/twilio/voice/inbound"
    params = {"From": "+14155559999", "CallSid": "CAvoice01", "CallStatus": "ringing"}
    signature = _sign(url, params)

    async with AsyncClient(transport=ASGITransport(app=app), base_url=_TEST_WEBHOOK_BASE) as client:
        response = await client.post(
            "/twilio/voice/inbound",
            data=params,
            headers={
                "X-Twilio-Signature": signature,
                "X-Forwarded-Proto": "https",
                "Host": "example.cloudflare.com",
            },
        )

    assert response.status_code == 200
    body = response.text
    assert f'voice="{_VOICE}"' in body, f"Expected voice={_VOICE!r} in TwiML, got: {body[:300]}"
    assert f'speechTimeout="{_SPEECH_TIMEOUT_SECONDS}"' in body, (
        f"Expected speechTimeout={_SPEECH_TIMEOUT_SECONDS!r} in TwiML, got: {body[:300]}"
    )


# ---------------------------------------------------------------------------
# Test 16: voice constant and speechTimeout appear in speech-reply TwiML
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_voice_status_completed_closes_persistent_process() -> None:
    """voice_status with CallStatus=completed calls close_voice_session for persistent cleanup."""
    from bridge.claude_client import _VOICE_PERSISTENT_POOL, PersistentClaudeProcess
    from unittest.mock import AsyncMock as _AsyncMock

    config = _make_config()
    gw_state = _make_gw_state()
    app = _make_app(config, gw_state)

    call_sid = "CAclose_test_001"

    # Inject a fake persistent process into the pool so we can verify it's closed.
    fake_persistent = MagicMock(spec=PersistentClaudeProcess)
    fake_persistent.close = _AsyncMock(return_value=None)
    fake_persistent._proc = None
    _VOICE_PERSISTENT_POOL[call_sid] = fake_persistent

    url = f"{_TEST_WEBHOOK_BASE}/twilio/voice/status"
    params = {
        "CallSid": call_sid,
        "CallStatus": "completed",
        "Duration": "30",
        "From": "+14155559999",
        "To": "+14155550000",
    }
    signature = RequestValidator(_TEST_AUTH_TOKEN).compute_signature(url, params)

    async with AsyncClient(transport=ASGITransport(app=app), base_url=_TEST_WEBHOOK_BASE) as client:
        response = await client.post(
            "/twilio/voice/status",
            data=params,
            headers={
                "X-Twilio-Signature": signature,
                "X-Forwarded-Proto": "https",
                "Host": "example.cloudflare.com",
            },
        )

    assert response.status_code == 200
    # Pool entry should have been removed.
    assert call_sid not in _VOICE_PERSISTENT_POOL
    # close() should have been called.
    fake_persistent.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_speech_reply_twiml_contains_voice_and_speech_timeout() -> None:
    """_VOICE and _SPEECH_TIMEOUT_SECONDS constants appear in /twilio/voice/speech TwiML."""
    from bridge.twilio_gateway import _VOICE, _SPEECH_TIMEOUT_SECONDS
    from bridge.claude_client import ClaudeResult

    fake_result = ClaudeResult(
        content="test reply",
        model="claude-sonnet-4-6",
        cost_usd=0.001,
        duration_ms=300,
        raw={},
    )
    claude_mock = AsyncMock()
    claude_mock.complete = AsyncMock(return_value=fake_result)

    config = _make_config()
    gw_state = _make_gw_state(claude=claude_mock)
    app = _make_app(config, gw_state)

    params = {
        "From": "+14155559999",
        "CallSid": "CAvoice02",
        "SpeechResult": "check the weather",
        "Confidence": "0.9",
    }

    async with AsyncClient(transport=ASGITransport(app=app), base_url=_TEST_WEBHOOK_BASE) as client:
        response = await _post_speech(client, params)

    assert response.status_code == 200
    body = response.text
    assert f'voice="{_VOICE}"' in body, f"Expected voice={_VOICE!r} in TwiML, got: {body[:300]}"
    assert f'speechTimeout="{_SPEECH_TIMEOUT_SECONDS}"' in body, (
        f"Expected speechTimeout={_SPEECH_TIMEOUT_SECONDS!r} in TwiML, got: {body[:300]}"
    )
