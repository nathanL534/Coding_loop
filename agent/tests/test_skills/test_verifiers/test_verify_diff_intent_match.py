"""Tests for verify_diff intent-match sub-check.

Bridge is always mocked — no network calls.
"""
from __future__ import annotations

import textwrap
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from agent.bridge_client import CompleteResult
from agent.skills.verifiers.verify_diff import verify_diff, _parse_intent_verdict


# ---------------------------------------------------------------------------
# Unit: _parse_intent_verdict
# ---------------------------------------------------------------------------


def test_parse_yes() -> None:
    assert _parse_intent_verdict("YES — adds the retry loop as described.") == "YES"


def test_parse_no() -> None:
    assert _parse_intent_verdict("NO — this removes tests instead of adding them.") == "NO"


def test_parse_partial() -> None:
    assert _parse_intent_verdict("PARTIAL — only half the changes are present.") == "PARTIAL"


def test_parse_case_insensitive() -> None:
    assert _parse_intent_verdict("yes, looks good") == "YES"


def test_parse_keyword_in_body() -> None:
    assert _parse_intent_verdict("I think this is a PARTIAL match.") == "PARTIAL"


def test_parse_unknown_returns_unknown() -> None:
    assert _parse_intent_verdict("This is ambiguous.") == "UNKNOWN"


def test_parse_empty_returns_unknown() -> None:
    assert _parse_intent_verdict("") == "UNKNOWN"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_bridge(verdict: str, cost: float = 0.03) -> MagicMock:
    """Return a mock BridgeClient whose complete() returns the given verdict."""
    bridge = MagicMock()
    bridge.complete = AsyncMock(
        return_value=CompleteResult(
            request_id="r1",
            content=f"{verdict} — matches the stated intent.",
            model="claude-sonnet-4-6",
            cost_usd=cost,
            duration_ms=800,
        )
    )
    return bridge


def _safe_diff() -> str:
    return textwrap.dedent("""\
        diff --git a/agent/skills/foo.py b/agent/skills/foo.py
        --- a/agent/skills/foo.py
        +++ b/agent/skills/foo.py
        @@ -0,0 +1,3 @@
        +def greet(name: str) -> str:
        +    return f"Hello, {name}"
        +
    """)


def _tmp_repo(tmp_path: Path) -> Path:
    (tmp_path / "safety").mkdir()
    (tmp_path / "safety" / "protected-files.txt").write_text("safety/budget.yaml\n")
    return tmp_path


# ---------------------------------------------------------------------------
# Integration tests with mocked bridge
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_intent_yes_passes(tmp_path: Path) -> None:
    repo = _tmp_repo(tmp_path)
    bridge = _make_bridge("YES")
    result = await verify_diff(
        _safe_diff(),
        intent="Add a greet() function",
        repo_root=repo,
        bridge_client=bridge,
    )
    assert result.passed
    assert result.details["intent"]["verdict"] == "YES"
    bridge.complete.assert_awaited_once()


@pytest.mark.asyncio
async def test_intent_partial_passes_with_warn_summary(tmp_path: Path) -> None:
    repo = _tmp_repo(tmp_path)
    bridge = _make_bridge("PARTIAL")
    result = await verify_diff(
        _safe_diff(),
        intent="Add greet() and goodbye() functions",
        repo_root=repo,
        bridge_client=bridge,
    )
    # PARTIAL → passed=True (caller can still proceed)
    assert result.passed
    assert result.details["intent"]["verdict"] == "PARTIAL"


@pytest.mark.asyncio
async def test_intent_no_fails(tmp_path: Path) -> None:
    repo = _tmp_repo(tmp_path)
    bridge = _make_bridge("NO")
    result = await verify_diff(
        _safe_diff(),
        intent="Delete the greet() function",
        repo_root=repo,
        bridge_client=bridge,
    )
    assert not result.passed
    assert result.severity == "warn"
    assert result.details["intent"]["verdict"] == "NO"


@pytest.mark.asyncio
async def test_no_bridge_skips_intent_check(tmp_path: Path) -> None:
    """If bridge_client is None, intent check is skipped and result is still pass."""
    repo = _tmp_repo(tmp_path)
    result = await verify_diff(
        _safe_diff(),
        intent="Add greet()",
        repo_root=repo,
        bridge_client=None,
    )
    assert result.passed
    assert result.details["intent"].get("skipped") is True


@pytest.mark.asyncio
async def test_no_intent_skips_intent_check(tmp_path: Path) -> None:
    """If intent is None, intent check is skipped even when bridge is provided."""
    repo = _tmp_repo(tmp_path)
    bridge = _make_bridge("YES")
    result = await verify_diff(_safe_diff(), intent=None, repo_root=repo, bridge_client=bridge)
    assert result.passed
    assert result.details["intent"].get("skipped") is True
    bridge.complete.assert_not_awaited()


@pytest.mark.asyncio
async def test_bridge_error_in_intent_does_not_crash(tmp_path: Path) -> None:
    """If bridge raises, intent check returns UNKNOWN and overall result is warn."""
    repo = _tmp_repo(tmp_path)
    bridge = MagicMock()
    bridge.complete = AsyncMock(side_effect=RuntimeError("bridge down"))

    result = await verify_diff(
        _safe_diff(),
        intent="Add greet()",
        repo_root=repo,
        bridge_client=bridge,
    )
    # Bridge error alone shouldn't hard-fail (warn not fatal).
    assert result.details["intent"]["verdict"] == "UNKNOWN"
    assert "bridge error" in result.details["intent"]["reason"]


@pytest.mark.asyncio
async def test_task_id_uses_issue_verify_prefix(tmp_path: Path) -> None:
    """Bridge must be called with task_id starting with 'issue-verify-'."""
    repo = _tmp_repo(tmp_path)
    bridge = _make_bridge("YES")
    await verify_diff(
        _safe_diff(),
        intent="Add greet()",
        repo_root=repo,
        bridge_client=bridge,
    )
    call_kwargs = bridge.complete.call_args.kwargs
    assert call_kwargs.get("task_id", "").startswith("issue-verify-")


@pytest.mark.asyncio
async def test_cost_cap_respected(tmp_path: Path) -> None:
    """Bridge call must use cost_estimate_usd <= 0.10."""
    repo = _tmp_repo(tmp_path)
    bridge = _make_bridge("YES")
    await verify_diff(
        _safe_diff(),
        intent="Add greet()",
        repo_root=repo,
        bridge_client=bridge,
    )
    call_kwargs = bridge.complete.call_args.kwargs
    assert call_kwargs.get("cost_estimate_usd", 999) <= 0.10
