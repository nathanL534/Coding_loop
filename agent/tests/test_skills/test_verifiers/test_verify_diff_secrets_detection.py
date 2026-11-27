"""Tests that verify_diff catches common secret patterns in diffs.

All checks are purely local (regex) — no network calls, no bridge.
"""
from __future__ import annotations

import pytest

from agent.skills.verifiers.verify_diff import _check_secrets


def _added(line: str) -> str:
    """Wrap a line as a diff addition."""
    return f"+++ b/foo.py\n+{line}\n"


# ---------------------------------------------------------------------------
# Individual pattern tests
# ---------------------------------------------------------------------------


def test_detects_aws_access_key() -> None:
    diff = _added("AWS_ACCESS_KEY_ID = 'AKIAIOSFODNN7EXAMPLE'")
    result = _check_secrets(diff)
    assert not result["passed"]
    assert any("AWS" in f["pattern"] for f in result["findings"])


def test_detects_anthropic_key() -> None:
    diff = _added("client = anthropic.Anthropic(api_key='sk-ant-api03-ABCDEF1234567890abcdef1234567890ABCDEF1234567890abcdef12')")
    result = _check_secrets(diff)
    assert not result["passed"]
    assert any("Anthropic" in f["pattern"] for f in result["findings"])


def test_detects_openai_key() -> None:
    diff = _added("OPENAI_API_KEY = 'sk-proj-abcdefghij1234567890ABCDEFGHIJ'")
    result = _check_secrets(diff)
    assert not result["passed"]
    assert any("OpenAI" in f["pattern"] for f in result["findings"])


def test_detects_generic_api_key() -> None:
    diff = _added("api_key = 'supersecretapikey1234567890abc'")
    result = _check_secrets(diff)
    assert not result["passed"]


def test_detects_bearer_token() -> None:
    diff = _added("headers = {'Authorization': 'Bearer eyJhbGciOiJSUzI1NiIsInR5cCI6IkpXVCJ9'}")
    result = _check_secrets(diff)
    assert not result["passed"]
    assert any("Bearer" in f["pattern"] for f in result["findings"])


def test_detects_private_key_header() -> None:
    diff = _added("-----BEGIN RSA PRIVATE KEY-----")
    result = _check_secrets(diff)
    assert not result["passed"]
    assert any("Private key" in f["pattern"] for f in result["findings"])


def test_detects_telegram_bot_token() -> None:
    diff = _added("BOT_TOKEN = '1234567890:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi'")
    result = _check_secrets(diff)
    assert not result["passed"]
    assert any("Telegram" in f["pattern"] for f in result["findings"])


def test_detects_github_token() -> None:
    diff = _added("GITHUB_TOKEN = 'ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ12345678901'")
    result = _check_secrets(diff)
    assert not result["passed"]
    assert any("GitHub" in f["pattern"] for f in result["findings"])


def test_detects_stripe_key() -> None:
    # Use a standalone Stripe key not prefixed by api_key= so the Stripe pattern fires.
    diff = _added("STRIPE_SK = 'sk_live_ABCDEFGHIJKLMNOPQRSTUV'")
    result = _check_secrets(diff)
    assert not result["passed"]
    assert any("Stripe" in f["pattern"] for f in result["findings"])


# ---------------------------------------------------------------------------
# Clean-diff tests — must NOT false-positive
# ---------------------------------------------------------------------------


def test_no_finding_on_placeholder() -> None:
    diff = _added("api_key = os.environ['API_KEY']  # loaded from env")
    result = _check_secrets(diff)
    assert result["passed"], f"False positive: {result['findings']}"


def test_no_finding_on_comment() -> None:
    diff = _added("# Set OPENAI_API_KEY in your .env file")
    result = _check_secrets(diff)
    assert result["passed"], f"False positive on comment: {result['findings']}"


def test_no_finding_on_short_string() -> None:
    diff = _added("token = 'abc'")
    result = _check_secrets(diff)
    assert result["passed"], f"False positive on short string: {result['findings']}"


def test_removal_lines_ignored() -> None:
    """Lines starting with '-' (removals) should NOT be scanned."""
    diff = "--- a/foo.py\n+++ b/foo.py\n-AKIAIOSFODNN7EXAMPLE\n"
    result = _check_secrets(diff)
    assert result["passed"], "Removal lines must not be scanned for secrets"


# ---------------------------------------------------------------------------
# Redaction: findings must not contain the raw secret
# ---------------------------------------------------------------------------


def test_finding_snippet_is_redacted() -> None:
    secret = "AKIAIOSFODNN7EXAMPLE"
    diff = _added(f"key = '{secret}'")
    result = _check_secrets(diff)
    assert not result["passed"]
    for finding in result["findings"]:
        assert secret not in finding["snippet"], "Raw secret must be redacted in snippet"
    assert any("REDACTED" in f["snippet"] for f in result["findings"])
