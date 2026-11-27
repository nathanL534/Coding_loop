"""Tests for the improve skill.

All external calls (bridge, board, git, subprocess) are mocked.
No network access, no real git ops.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from agent.bridge_client import CompleteResult
from agent.issue_board import Issue
from agent.skills.improve import (
    ImprovementResult,
    _parse_claude_response,
    _short_verdict,
    handle_no_rejection,
    handle_yes_resolution,
    run_improve_one_issue,
)
from agent.skills.verifiers.models import VerifyResult


# ---------------------------------------------------------------------------
# Fixtures / stubs
# ---------------------------------------------------------------------------

def _fake_issue(
    issue_id: str = "abc123",
    title: str = "Fix latency in voice pipeline",
    priority: str = "P1",
    status: str = "open",
    body: str = "The voice pipeline is slow under load.",
    context: str = '{"rationale": "users hang up"}',
) -> Issue:
    from datetime import datetime
    return Issue(
        id=issue_id,
        title=title,
        status=status,
        priority=priority,
        source="self-review",
        tags=["latency", "voice"],
        body=body,
        context=context,
        created_at=datetime(2025, 1, 1),
        updated_at=datetime(2025, 1, 2),
    )


def _complete_result(content: str, cost: float = 0.05) -> CompleteResult:
    return CompleteResult(
        request_id="r1",
        content=content,
        model="claude-sonnet-4-6",
        cost_usd=cost,
        duration_ms=1000,
    )


_VALID_DIFF = """\
--- a/agent/src/agent/skills/ai_scan.py
+++ b/agent/src/agent/skills/ai_scan.py
@@ -1,4 +1,5 @@
+# optimised
 import asyncio
 import logging
"""

_VALID_RESPONSE = (
    _VALID_DIFF
    + "\nRATIONALE: Adds a comment to document the optimization.\n"
    + "TESTS: agent/tests/test_skills/test_ai_scan.py"
)


class FakeBridge:
    def __init__(self, content: str = _VALID_RESPONSE, raise_on: bool = False):
        self.complete_calls: list[dict] = []
        self.notify_log: list[str] = []
        self._content = content
        self._raise = raise_on

    async def complete(self, *, prompt: str, **kw: Any) -> CompleteResult:
        self.complete_calls.append({"prompt": prompt, **kw})
        if self._raise:
            raise RuntimeError("bridge down")
        return _complete_result(self._content)

    async def notify(self, text: str) -> None:
        self.notify_log.append(text)


class FakeBoard:
    def __init__(self, enabled: bool = True, issues: list[Issue] | None = None):
        self._enabled = enabled
        self._issues: list[Issue] = issues or []
        self.updates: list[dict] = []
        self.comments: list[tuple[str, str]] = []
        self.resolved: list[tuple[str, str]] = []

    async def list_open(self, limit: int = 10, priority_min: str = "P3") -> list[Issue]:
        return self._issues[:limit]

    async def update(self, issue_id: str, *, status: str | None = None,
                     body_append: str | None = None, owner: str | None = None) -> None:
        self.updates.append({
            "id": issue_id, "status": status,
            "body_append": body_append, "owner": owner,
        })

    async def add_comment(self, issue_id: str, text: str) -> None:
        self.comments.append((issue_id, text))

    async def mark_resolved(self, issue_id: str, note: str) -> None:
        self.resolved.append((issue_id, note))

    async def close(self) -> None:
        pass


_PASS_VERIFY = VerifyResult(passed=True, summary="verify_diff passed (protected, secrets, syntax, intent)", severity="info")
_FAIL_VERIFY_PROTECTED = VerifyResult(passed=False, summary="FATAL: diff touches protected file(s): safety/allowlist.yaml", severity="fatal")
_FAIL_VERIFY_SECRET = VerifyResult(passed=False, summary="SECRET detected: AWS access key (1 finding(s))", severity="error")
_PASS_TESTS = VerifyResult(passed=True, summary="verify_tests passed: 42 passed", severity="info", details={"counts": {"passed": 42, "failed": 0}})
_FAIL_TESTS = VerifyResult(passed=False, summary="verify_tests FAILED: 40 passed, 2 failed (exit 1)", severity="error", details={"counts": {"passed": 40, "failed": 2}})


# ---------------------------------------------------------------------------
# Unit tests: parse helpers
# ---------------------------------------------------------------------------


def test_parse_claude_response_extracts_diff_rationale_tests() -> None:
    diff, rationale, tests, cannot_fix = _parse_claude_response(_VALID_RESPONSE)
    assert diff is not None
    assert "+++ b/" in diff
    assert "optimised" in diff
    assert rationale == "Adds a comment to document the optimization."
    assert "test_ai_scan" in tests
    assert cannot_fix is None


def test_parse_claude_response_cannot_fix() -> None:
    content = "CANNOT_FIX: Issue requires human decision about architecture."
    diff, rationale, tests, cannot_fix = _parse_claude_response(content)
    assert diff is None
    assert cannot_fix == "Issue requires human decision about architecture."


def test_parse_claude_response_fenced_diff() -> None:
    fenced = (
        "```diff\n"
        "--- a/foo.py\n"
        "+++ b/foo.py\n"
        "@@ -1 +1 @@\n"
        "+# change\n"
        "```\n"
        "RATIONALE: added comment.\n"
        "TESTS: full suite"
    )
    diff, rationale, tests, cannot_fix = _parse_claude_response(fenced)
    assert diff is not None
    assert "+# change" in diff
    assert rationale == "added comment."


def test_short_verdict_pass() -> None:
    assert _short_verdict("verify_diff passed (protected, secrets, syntax)") == "PASS"


def test_short_verdict_fail() -> None:
    assert _short_verdict("verify_tests FAILED: 40 passed, 2 failed") == "FAIL"


# ---------------------------------------------------------------------------
# Integration: run_improve_one_issue
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_skips_when_board_disabled() -> None:
    bridge = FakeBridge()
    board = FakeBoard(enabled=False)
    result = await run_improve_one_issue(bridge, board, None)
    assert result.status == "skipped"
    assert bridge.complete_calls == []


@pytest.mark.asyncio
async def test_skips_when_no_open_issues() -> None:
    bridge = FakeBridge()
    board = FakeBoard(enabled=True, issues=[])
    result = await run_improve_one_issue(bridge, board, None)
    assert result.status == "skipped"
    assert bridge.complete_calls == []


@pytest.mark.asyncio
async def test_blocks_on_cannot_fix_response() -> None:
    bridge = FakeBridge(content="CANNOT_FIX: needs human decision.")
    board = FakeBoard(enabled=True, issues=[_fake_issue()])
    result = await run_improve_one_issue(bridge, board, None)
    assert result.status == "blocked"
    assert "Claude declined" in (result.error or "")
    assert any("Cannot auto-fix" in c for _, c in board.comments)


@pytest.mark.asyncio
async def test_blocks_on_bridge_failure() -> None:
    bridge = FakeBridge(raise_on=True)
    board = FakeBoard(enabled=True, issues=[_fake_issue()])
    result = await run_improve_one_issue(bridge, board, None)
    assert result.status == "failed"
    assert "bridge call failed" in (result.error or "")


@pytest.mark.asyncio
async def test_blocks_when_verify_diff_fails_protected_file() -> None:
    """verify_diff rejection on protected-file touch → status=blocked, no git ops."""
    bridge = FakeBridge()
    board = FakeBoard(enabled=True, issues=[_fake_issue()])

    with patch("agent.skills.verifiers.verify_diff.verify_diff", new_callable=AsyncMock, return_value=_FAIL_VERIFY_PROTECTED):
        with patch("agent.skills.improve._apply_diff") as mock_apply:
            result = await run_improve_one_issue(bridge, board, None)

    assert result.status == "blocked"
    assert "verify_diff failed" in (result.error or "")
    mock_apply.assert_not_called()  # never applied the diff
    assert any("verify_diff FAILED" in c for _, c in board.comments)


@pytest.mark.asyncio
async def test_blocks_when_verify_diff_fails_secret() -> None:
    bridge = FakeBridge()
    board = FakeBoard(enabled=True, issues=[_fake_issue()])

    with patch("agent.skills.verifiers.verify_diff.verify_diff", new_callable=AsyncMock, return_value=_FAIL_VERIFY_SECRET):
        with patch("agent.skills.improve._apply_diff") as mock_apply:
            result = await run_improve_one_issue(bridge, board, None)

    assert result.status == "blocked"
    mock_apply.assert_not_called()


@pytest.mark.asyncio
async def test_blocks_when_tests_fail() -> None:
    """After apply succeeds, failing tests → blocked + branch deleted."""
    bridge = FakeBridge()
    board = FakeBoard(enabled=True, issues=[_fake_issue()])

    def _fake_apply(diff, repo_root):
        return True, ""

    with patch("agent.skills.verifiers.verify_diff.verify_diff", new_callable=AsyncMock, return_value=_PASS_VERIFY):
        with patch("agent.skills.improve._apply_diff", side_effect=_fake_apply):
            with patch("agent.skills.verifiers.verify_tests.verify_tests", new_callable=AsyncMock, return_value=_FAIL_TESTS):
                with patch("agent.skills.improve._git") as mock_git:
                    mock_git.return_value = MagicMock(stdout="main\n", returncode=0)
                    result = await run_improve_one_issue(bridge, board, None)

    assert result.status == "blocked"
    assert "tests failed" in (result.error or "")
    assert any("Tests failed" in c for _, c in board.comments)


@pytest.mark.asyncio
async def test_commits_when_all_green_no_push() -> None:
    """Happy path without auto-push: status=committed, Telegram notified, Notion updated."""
    bridge = FakeBridge()
    board = FakeBoard(enabled=True, issues=[_fake_issue()])

    def _fake_apply(diff, repo_root):
        return True, ""

    import os
    with patch.dict(os.environ, {"IMPROVE_AUTO_PUSH": ""}):
        with patch("agent.skills.verifiers.verify_diff.verify_diff", new_callable=AsyncMock, return_value=_PASS_VERIFY):
            with patch("agent.skills.improve._apply_diff", side_effect=_fake_apply):
                with patch("agent.skills.verifiers.verify_tests.verify_tests", new_callable=AsyncMock, return_value=_PASS_TESTS):
                    with patch("agent.skills.improve._git") as mock_git:
                        mock_git.return_value = MagicMock(stdout="main\n", returncode=0, stderr="")
                        result = await run_improve_one_issue(bridge, board, None)

    assert result.status == "committed"
    assert result.branch is not None
    assert result.pr_url is None  # no push
    # Telegram digest sent.
    assert bridge.notify_log, "Telegram digest must be sent"
    digest = bridge.notify_log[-1]
    assert "Improve" in digest
    assert "/yes" in digest
    # Notion updated.
    assert any(u["status"] == "in_progress" for u in board.updates)


@pytest.mark.asyncio
async def test_pushes_and_opens_pr_when_auto_push_enabled(tmp_path: Path) -> None:
    """With IMPROVE_AUTO_PUSH=1: status=pushed, PR URL captured, Notion updated."""
    bridge = FakeBridge()
    board = FakeBoard(enabled=True, issues=[_fake_issue()])

    def _fake_apply(diff, repo_root):
        return True, ""

    fake_push_result = MagicMock(returncode=0, stdout="", stderr="")
    fake_pr_result = MagicMock(returncode=0, stdout="https://github.com/owner/repo/pull/42", stderr="")

    import os
    with patch.dict(os.environ, {"IMPROVE_AUTO_PUSH": "1"}):
        with patch("agent.skills.verifiers.verify_diff.verify_diff", new_callable=AsyncMock, return_value=_PASS_VERIFY):
            with patch("agent.skills.improve._apply_diff", side_effect=_fake_apply):
                with patch("agent.skills.verifiers.verify_tests.verify_tests", new_callable=AsyncMock, return_value=_PASS_TESTS):
                    with patch("agent.skills.improve._git") as mock_git:
                        mock_git.return_value = MagicMock(stdout="main\n", returncode=0, stderr="")
                        with patch("subprocess.run") as mock_run:
                            # First subprocess.run is git push, second is gh pr create.
                            mock_run.side_effect = [fake_push_result, fake_pr_result]
                            result = await run_improve_one_issue(bridge, board, None)

    assert result.status == "pushed"
    assert result.pr_url == "https://github.com/owner/repo/pull/42"
    # Telegram digest references the PR.
    assert any("https://github.com" in m for m in bridge.notify_log)
    # Notion body updated with PR URL.
    pr_in_body = any(
        "https://github.com" in (u.get("body_append") or "")
        for u in board.updates
    )
    assert pr_in_body


@pytest.mark.asyncio
async def test_updates_notion_status_to_in_progress() -> None:
    """Issue should be marked in_progress + owner=agent at the start."""
    bridge = FakeBridge(content="CANNOT_FIX: out of scope.")
    board = FakeBoard(enabled=True, issues=[_fake_issue()])
    await run_improve_one_issue(bridge, board, None)
    # First update must set status=in_progress and owner=agent.
    first_update = board.updates[0]
    assert first_update["status"] == "in_progress"
    assert first_update["owner"] == "agent"


@pytest.mark.asyncio
async def test_task_id_uses_tg_dev_prefix() -> None:
    """bridge.complete must be called with a tg-dev- task_id to get coder tools."""
    bridge = FakeBridge(content="CANNOT_FIX: test.")
    board = FakeBoard(enabled=True, issues=[_fake_issue(issue_id="xyz789")])
    await run_improve_one_issue(bridge, board, None)
    assert bridge.complete_calls, "complete() must be called"
    task_id = bridge.complete_calls[0].get("task_id", "")
    assert task_id.startswith("tg-dev-"), f"expected tg-dev- prefix, got {task_id!r}"


@pytest.mark.asyncio
async def test_cost_cap_respected() -> None:
    """improve run must request cost_estimate_usd <= 0.50."""
    bridge = FakeBridge(content="CANNOT_FIX: test.")
    board = FakeBoard(enabled=True, issues=[_fake_issue()])
    await run_improve_one_issue(bridge, board, None)
    call = bridge.complete_calls[0]
    assert call.get("cost_estimate_usd", 0) <= 0.50


# ---------------------------------------------------------------------------
# /yes /no resolution handlers
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_yes_resolution_marks_resolved() -> None:
    issue = _fake_issue(issue_id="issue-42", body="claude/improve-abc-1234 PR: https://github.com/x")
    board = FakeBoard(enabled=True, issues=[issue])
    ok = await handle_yes_resolution(board, "issue-42")
    assert ok is True
    assert any(iid == "issue-42" for iid, _ in board.resolved)
    # Resolution note makes clear agent did not auto-merge.
    note = board.resolved[0][1]
    assert "Nathan" in note
    assert "merge" in note.lower()


@pytest.mark.asyncio
async def test_yes_resolution_noop_for_unknown_issue() -> None:
    board = FakeBoard(enabled=True, issues=[])
    ok = await handle_yes_resolution(board, "nonexistent")
    assert ok is False
    assert board.resolved == []


@pytest.mark.asyncio
async def test_yes_resolution_noop_when_board_disabled() -> None:
    board = FakeBoard(enabled=False)
    ok = await handle_yes_resolution(board, "issue-99")
    assert ok is False


@pytest.mark.asyncio
async def test_no_rejection_marks_blocked() -> None:
    issue = _fake_issue(issue_id="issue-77")
    board = FakeBoard(enabled=True, issues=[issue])
    ok = await handle_no_rejection(board, "issue-77")
    assert ok is True
    blocked_update = next((u for u in board.updates if u["status"] == "blocked"), None)
    assert blocked_update is not None
