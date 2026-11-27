"""Tests that verify_tests enforces the 60-second wall-clock timeout.

Strategy: patch asyncio.wait_for to simulate a TimeoutError, so the test
itself doesn't have to wait 60 seconds.  We also test the real subprocess-kill
path via a short override timeout to keep the suite fast.
"""
from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from agent.skills.verifiers.verify_tests import verify_tests, _TIMEOUT_SECONDS


# ---------------------------------------------------------------------------
# Mocked timeout: verify the branch is exercised
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_timeout_returns_warn_result() -> None:
    """When asyncio.wait_for raises TimeoutError, verify_tests returns a warn result."""
    with patch(
        "agent.skills.verifiers.verify_tests.asyncio.wait_for",
        side_effect=asyncio.TimeoutError,
    ):
        result = await verify_tests(Path("/nonexistent"))

    assert not result.passed
    assert result.severity == "warn"
    assert "timed out" in result.summary.lower()


@pytest.mark.asyncio
async def test_timeout_summary_mentions_seconds() -> None:
    with patch(
        "agent.skills.verifiers.verify_tests.asyncio.wait_for",
        side_effect=asyncio.TimeoutError,
    ):
        result = await verify_tests(Path("/nonexistent"))

    assert str(_TIMEOUT_SECONDS) in result.summary


@pytest.mark.asyncio
async def test_timeout_details_contains_error_key() -> None:
    with patch(
        "agent.skills.verifiers.verify_tests.asyncio.wait_for",
        side_effect=asyncio.TimeoutError,
    ):
        result = await verify_tests(Path("/nonexistent"))

    assert "error" in result.details
    assert "timeout" in result.details["error"]


# ---------------------------------------------------------------------------
# Real subprocess kill: use a very short custom timeout via a fixture project
# that runs a slow "test" — verified killed within 5s
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_slow_subprocess_is_killed(tmp_path: Path) -> None:
    """A 'test runner' that sleeps 120s should be killed by our timeout, not hang."""
    # Write a pytest test that sleeps 120 seconds.
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "__init__.py").write_text("")
    (tmp_path / "tests" / "test_slow.py").write_text(
        "import time\ndef test_slow():\n    time.sleep(120)\n"
    )
    (tmp_path / "pyproject.toml").write_text(
        "[project]\nname='slow'\n[tool.pytest.ini_options]\ntestpaths=['tests']\n"
    )

    # Override the module-level timeout to 3 seconds so the test is fast.
    with patch("agent.skills.verifiers.verify_tests._TIMEOUT_SECONDS", 3):
        result = await verify_tests(tmp_path)

    # Should have timed out.
    assert not result.passed
    assert result.severity == "warn"
    assert "timed out" in result.summary.lower()


@pytest.mark.asyncio
async def test_exception_returns_fatal() -> None:
    """An unexpected exception in the runner path returns severity=fatal."""
    async def _bad_run(*a, **kw):
        raise RuntimeError("unexpected crash")

    with patch("agent.skills.verifiers.verify_tests._run_tests", _bad_run):
        result = await verify_tests(Path("/nonexistent"))

    assert not result.passed
    assert result.severity == "fatal"
    assert "error" in result.summary.lower() or "crash" in result.details.get("error", "").lower()
