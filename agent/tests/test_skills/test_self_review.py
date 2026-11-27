"""Tests for the self_review skill.

All external calls (bridge, Notion board) are mocked. No network access.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from agent.bridge_client import CompleteResult
from agent.skills.self_review import (
    _ALLOWED_TAGS,
    _is_duplicate,
    _jaccard,
    _parse_issues_json,
    _tokenize,
    _validate_issue,
    run_self_review,
)


# ---------------------------------------------------------------------------
# Helpers / fixtures
# ---------------------------------------------------------------------------

_SAMPLE_ISSUES = [
    {
        "title": "Add retry logic to Telegram notify",
        "body": "Telegram notify calls fail silently on 429. Add exponential backoff.",
        "priority": "P1",
        "tags": ["telegram", "ux"],
        "rationale": "Users miss responses when Telegram rate-limits the bot.",
    },
    {
        "title": "Bridge audit log path not mounted in container",
        "body": "Audit log lives on the host; container cannot read it without bind mount or API.",
        "priority": "P2",
        "tags": ["infra", "observability"],
        "rationale": "Self-review skill cannot gather audit signals without access.",
    },
]

_SAMPLE_JSON = json.dumps(_SAMPLE_ISSUES)


def _make_complete_result(content: str, cost: float = 0.05) -> CompleteResult:
    return CompleteResult(
        request_id="r1",
        content=content,
        model="claude-sonnet-4-6",
        cost_usd=cost,
        duration_ms=1000,
    )


class FakeBridgeClient:
    """Minimal BridgeClient stub."""

    def __init__(
        self,
        response: str = _SAMPLE_JSON,
        raise_on_complete: bool = False,
        audit_entries: list[dict] | None = None,
    ):
        self.complete_calls: list[dict] = []
        self.notify_calls: list[str] = []
        self._response = response
        self._raise_on_complete = raise_on_complete
        self._audit_entries = audit_entries or []
        # Fake _client with a GET method for /v1/audit/recent.
        self._client = MagicMock()
        fake_resp = MagicMock()
        fake_resp.status_code = 200
        fake_resp.json.return_value = self._audit_entries
        self._client.get = AsyncMock(return_value=fake_resp)

    async def complete(self, *, prompt: str, **kw: Any) -> CompleteResult:
        self.complete_calls.append({"prompt": prompt, **kw})
        if self._raise_on_complete:
            raise RuntimeError("bridge down")
        return _make_complete_result(self._response)

    async def notify(self, text: str) -> None:
        self.notify_calls.append(text)


class FakeIssueBoard:
    """Minimal IssueBoard stub."""

    def __init__(self, enabled: bool = True, open_issues: list | None = None):
        self._enabled = enabled
        self._open_issues: list = open_issues or []
        self.created: list[dict] = []
        self.comments: list[tuple[str, str]] = []

    async def list_open(self, limit: int = 50, **kw) -> list:
        return self._open_issues[:limit]

    async def create(self, title: str, body: str, *, source: str, priority: str = "P2",
                     tags: list | None = None, context: str | None = None) -> str:
        issue_id = f"notion-{len(self.created)}"
        self.created.append({
            "id": issue_id,
            "title": title,
            "body": body,
            "source": source,
            "priority": priority,
            "tags": tags,
            "context": context,
        })
        return issue_id

    async def add_comment(self, issue_id: str, text: str) -> None:
        self.comments.append((issue_id, text))

    async def close(self) -> None:
        pass


def _make_open_issue(title: str, priority: str = "P2", issue_id: str = "existing-1"):
    """Minimal open issue object for dedup tests."""
    issue = MagicMock()
    issue.id = issue_id
    issue.title = title
    issue.priority = priority
    return issue


# ---------------------------------------------------------------------------
# Unit tests: dedup helpers
# ---------------------------------------------------------------------------


def test_tokenize_basic() -> None:
    assert _tokenize("Hello World") == {"hello", "world"}


def test_jaccard_identical() -> None:
    assert _jaccard("foo bar baz", "foo bar baz") == 1.0


def test_jaccard_zero() -> None:
    assert _jaccard("apple orange", "banana grape") == 0.0


def test_jaccard_partial() -> None:
    score = _jaccard("foo bar baz", "foo bar qux")
    assert 0 < score < 1


def test_is_duplicate_exact_substring() -> None:
    existing = ["Add retry logic to Telegram notify"]
    is_dup, matched = _is_duplicate("Add retry logic to Telegram notify", existing)
    assert is_dup is True
    assert matched == "Add retry logic to Telegram notify"


def test_is_duplicate_high_jaccard() -> None:
    # 5 shared tokens out of 6 total → Jaccard = 5/6 ≈ 0.83, well above threshold.
    existing = ["Telegram notify missing retry backoff logic"]
    is_dup, _ = _is_duplicate("Telegram notify missing retry backoff config", existing)
    # High overlap — should be caught.
    assert is_dup is True


def test_is_duplicate_no_match() -> None:
    existing = ["Completely unrelated issue about databases"]
    is_dup, matched = _is_duplicate("Fix Telegram rate limit handling", existing)
    assert is_dup is False
    assert matched is None


def test_is_duplicate_empty_existing() -> None:
    is_dup, matched = _is_duplicate("Some new issue", [])
    assert is_dup is False


# ---------------------------------------------------------------------------
# Unit tests: JSON parsing
# ---------------------------------------------------------------------------


def test_parse_issues_json_plain_array() -> None:
    data = _parse_issues_json(_SAMPLE_JSON)
    assert len(data) == 2
    assert data[0]["title"] == "Add retry logic to Telegram notify"


def test_parse_issues_json_fenced() -> None:
    fenced = f"```json\n{_SAMPLE_JSON}\n```"
    data = _parse_issues_json(fenced)
    assert len(data) == 2


def test_parse_issues_json_with_prose() -> None:
    wrapped = f"Here are the issues I found:\n\n{_SAMPLE_JSON}\n\nLet me know."
    data = _parse_issues_json(wrapped)
    assert len(data) == 2


def test_parse_issues_json_empty_array() -> None:
    assert _parse_issues_json("[]") == []


def test_parse_issues_json_invalid() -> None:
    result = _parse_issues_json("not json at all")
    assert result == []


# ---------------------------------------------------------------------------
# Unit tests: _validate_issue
# ---------------------------------------------------------------------------


def test_validate_issue_valid() -> None:
    raw = {
        "title": "Fix voice latency",
        "body": "P99 latency is 4s, should be <2s.",
        "priority": "P1",
        "tags": ["latency", "voice"],
        "rationale": "Users hang up before answer.",
    }
    v = _validate_issue(raw)
    assert v is not None
    assert v["priority"] == "P1"
    assert "latency" in v["tags"]
    assert "voice" in v["tags"]


def test_validate_issue_strips_invalid_tags() -> None:
    raw = {
        "title": "Cleanup",
        "body": "Body",
        "priority": "P3",
        "tags": ["refactor", "not-a-tag", "infra"],
        "rationale": "Just cleanup.",
    }
    v = _validate_issue(raw)
    assert v is not None
    assert "not-a-tag" not in v["tags"]
    assert "refactor" in v["tags"]
    assert "infra" in v["tags"]


def test_validate_issue_bad_priority_defaults_to_p2() -> None:
    raw = {"title": "X", "body": "Y", "priority": "P9", "tags": [], "rationale": "R"}
    v = _validate_issue(raw)
    assert v is not None
    assert v["priority"] == "P2"


def test_validate_issue_missing_title_returns_none() -> None:
    raw = {"body": "Body", "priority": "P1", "tags": [], "rationale": "R"}
    assert _validate_issue(raw) is None


def test_validate_issue_empty_title_returns_none() -> None:
    raw = {"title": "  ", "body": "Body", "priority": "P1", "tags": [], "rationale": "R"}
    assert _validate_issue(raw) is None


# ---------------------------------------------------------------------------
# Integration: run_self_review
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_run_self_review_noop_when_board_disabled(tmp_path: Path) -> None:
    """When board is disabled (no Notion creds), returns None without filing."""
    bc = FakeBridgeClient()
    board = FakeIssueBoard(enabled=False)
    memory = MagicMock()

    with patch("agent.skills.self_review._GOALS_PATH", tmp_path / "goals.md"):
        with patch("agent.skills.self_review._SHA_CHECKPOINT", tmp_path / "sha.txt"):
            result = await run_self_review(bc, memory, board)

    assert result is None
    assert bc.complete_calls == []
    assert board.created == []
    assert bc.notify_calls == []


@pytest.mark.asyncio
async def test_run_self_review_files_new_issues(tmp_path: Path) -> None:
    """Valid JSON response → issues filed, Telegram digest sent."""
    bc = FakeBridgeClient(response=_SAMPLE_JSON)
    board = FakeIssueBoard(enabled=True)
    memory = MagicMock()

    (tmp_path / "goals.md").write_text("## Goals\n- Ship fast.\n")

    with patch("agent.skills.self_review._GOALS_PATH", tmp_path / "goals.md"):
        with patch("agent.skills.self_review._SHA_CHECKPOINT", tmp_path / "sha.txt"):
            with patch("agent.skills.self_review._git_log_since", return_value="abc123 Fix bug"):
                with patch("agent.skills.self_review._git_head_sha", return_value="deadbeef"):
                    result = await run_self_review(bc, memory, board)

    assert result is not None
    assert len(board.created) == 2
    assert bc.complete_calls, "complete() must be called"
    assert bc.notify_calls, "notify() must be called (new issues filed)"
    notify_text = bc.notify_calls[0]
    assert "self-review" in notify_text.lower() or "issue" in notify_text.lower()


@pytest.mark.asyncio
async def test_run_self_review_no_notify_when_zero_new_issues(tmp_path: Path) -> None:
    """Empty JSON array → no issues filed, no Telegram notify."""
    bc = FakeBridgeClient(response="[]")
    board = FakeIssueBoard(enabled=True)
    memory = MagicMock()

    with patch("agent.skills.self_review._GOALS_PATH", tmp_path / "goals.md"):
        with patch("agent.skills.self_review._SHA_CHECKPOINT", tmp_path / "sha.txt"):
            with patch("agent.skills.self_review._git_log_since", return_value=""):
                with patch("agent.skills.self_review._git_head_sha", return_value="abc"):
                    result = await run_self_review(bc, memory, board)

    assert result is not None
    assert board.created == []
    assert bc.notify_calls == [], "notify() must NOT be called when zero issues filed"


@pytest.mark.asyncio
async def test_run_self_review_dedup_skips_existing_title(tmp_path: Path) -> None:
    """If the candidate title matches an open issue, comment instead of filing."""
    existing = _make_open_issue("Add retry logic to Telegram notify", issue_id="notion-existing")
    bc = FakeBridgeClient(response=_SAMPLE_JSON)
    board = FakeIssueBoard(enabled=True, open_issues=[existing])
    memory = MagicMock()

    with patch("agent.skills.self_review._GOALS_PATH", tmp_path / "goals.md"):
        with patch("agent.skills.self_review._SHA_CHECKPOINT", tmp_path / "sha.txt"):
            with patch("agent.skills.self_review._git_log_since", return_value=""):
                with patch("agent.skills.self_review._git_head_sha", return_value="abc"):
                    result = await run_self_review(bc, memory, board)

    # Only 1 new (second issue), first one is deduped.
    assert len(board.created) == 1
    # Comment added to existing issue.
    assert any(iid == "notion-existing" for iid, _ in board.comments)


@pytest.mark.asyncio
async def test_run_self_review_budget_cap_respected(tmp_path: Path) -> None:
    """Bridge call must be made with cost_estimate_usd=0.50."""
    bc = FakeBridgeClient(response="[]")
    board = FakeIssueBoard(enabled=True)
    memory = MagicMock()

    with patch("agent.skills.self_review._GOALS_PATH", tmp_path / "goals.md"):
        with patch("agent.skills.self_review._SHA_CHECKPOINT", tmp_path / "sha.txt"):
            with patch("agent.skills.self_review._git_log_since", return_value=""):
                with patch("agent.skills.self_review._git_head_sha", return_value="abc"):
                    await run_self_review(bc, memory, board)

    assert len(bc.complete_calls) == 1, "exactly one Claude call per run"
    call = bc.complete_calls[0]
    assert call.get("cost_estimate_usd") == 0.50


@pytest.mark.asyncio
async def test_run_self_review_only_one_claude_call(tmp_path: Path) -> None:
    """Regardless of how many issues are returned, only one Claude call is made."""
    many_issues = json.dumps([
        {"title": f"Issue {i}", "body": "body", "priority": "P2", "tags": ["bug"], "rationale": "r"}
        for i in range(10)
    ])
    bc = FakeBridgeClient(response=many_issues)
    board = FakeIssueBoard(enabled=True)
    memory = MagicMock()

    with patch("agent.skills.self_review._GOALS_PATH", tmp_path / "goals.md"):
        with patch("agent.skills.self_review._SHA_CHECKPOINT", tmp_path / "sha.txt"):
            with patch("agent.skills.self_review._git_log_since", return_value=""):
                with patch("agent.skills.self_review._git_head_sha", return_value="abc"):
                    await run_self_review(bc, memory, board)

    assert len(bc.complete_calls) == 1


@pytest.mark.asyncio
async def test_run_self_review_bridge_failure_returns_none(tmp_path: Path) -> None:
    """If bridge.complete raises, return None gracefully."""
    bc = FakeBridgeClient(raise_on_complete=True)
    board = FakeIssueBoard(enabled=True)
    memory = MagicMock()

    with patch("agent.skills.self_review._GOALS_PATH", tmp_path / "goals.md"):
        with patch("agent.skills.self_review._SHA_CHECKPOINT", tmp_path / "sha.txt"):
            result = await run_self_review(bc, memory, board)

    assert result is None
    assert board.created == []


@pytest.mark.asyncio
async def test_run_self_review_sha_checkpoint_written(tmp_path: Path) -> None:
    """After a successful run, SHA checkpoint file is updated."""
    bc = FakeBridgeClient(response="[]")
    board = FakeIssueBoard(enabled=True)
    memory = MagicMock()
    sha_file = tmp_path / "sha.txt"

    with patch("agent.skills.self_review._GOALS_PATH", tmp_path / "goals.md"):
        with patch("agent.skills.self_review._SHA_CHECKPOINT", sha_file):
            with patch("agent.skills.self_review._git_log_since", return_value=""):
                with patch("agent.skills.self_review._git_head_sha", return_value="cafebabe"):
                    await run_self_review(bc, memory, board)

    assert sha_file.exists()
    assert sha_file.read_text().strip() == "cafebabe"


@pytest.mark.asyncio
async def test_run_self_review_task_id_uses_discovery_prefix(tmp_path: Path) -> None:
    """task_id passed to bridge must start with 'issue-discovery-'."""
    bc = FakeBridgeClient(response="[]")
    board = FakeIssueBoard(enabled=True)
    memory = MagicMock()

    with patch("agent.skills.self_review._GOALS_PATH", tmp_path / "goals.md"):
        with patch("agent.skills.self_review._SHA_CHECKPOINT", tmp_path / "sha.txt"):
            with patch("agent.skills.self_review._git_log_since", return_value=""):
                with patch("agent.skills.self_review._git_head_sha", return_value="abc"):
                    await run_self_review(bc, memory, board, slot="daily")

    call = bc.complete_calls[0]
    assert call.get("task_id", "").startswith("issue-discovery-")


@pytest.mark.asyncio
async def test_run_self_review_invalid_tags_stripped(tmp_path: Path) -> None:
    """Tags not in the allowed vocabulary are stripped before filing."""
    bad_tag_issue = json.dumps([{
        "title": "Fix something",
        "body": "Body here.",
        "priority": "P2",
        "tags": ["bug", "INVALID_TAG", "infra"],
        "rationale": "Important.",
    }])
    bc = FakeBridgeClient(response=bad_tag_issue)
    board = FakeIssueBoard(enabled=True)
    memory = MagicMock()

    with patch("agent.skills.self_review._GOALS_PATH", tmp_path / "goals.md"):
        with patch("agent.skills.self_review._SHA_CHECKPOINT", tmp_path / "sha.txt"):
            with patch("agent.skills.self_review._git_log_since", return_value=""):
                with patch("agent.skills.self_review._git_head_sha", return_value="abc"):
                    await run_self_review(bc, memory, board)

    assert len(board.created) == 1
    tags = board.created[0]["tags"] or []
    assert "INVALID_TAG" not in tags
    assert "bug" in tags
    assert "infra" in tags


def test_allowed_tag_vocabulary_complete() -> None:
    """Smoke check: all expected tags are present in the vocabulary."""
    expected = {
        "latency", "ux", "voice", "telegram", "security", "perf", "bug",
        "feature", "refactor", "docs", "test", "dep", "infra", "observability", "cost",
    }
    assert expected == _ALLOWED_TAGS
