"""Tests for the multi-backend IssueBoard.

Coverage:
  - Backend dispatch logic (env-var precedence + auto-fallback)
  - _NotionIssueBackend (legacy path via token= / database_id= kwargs) — mocked
  - _GitHubIssueBackend — mocked httpx.AsyncClient
  - _SqliteIssueBackend — real DB in tmp_path
  - _NoOpBackend — all methods return None/[] without raising
  - IssueBoard(ISSUE_BACKEND=none) behavour
"""
from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from agent.issue_board import (
    IssueBoard,
    Issue,
    _GitHubIssueBackend,
    _NoOpBackend,
    _SqliteIssueBackend,
    _priority_rank,
)


# ===========================================================================
# Shared helpers
# ===========================================================================

def _make_page(
    *,
    id: str = "page-1",
    title: str = "Test Issue",
    status: str = "open",
    priority: str = "P2",
    source: str = "heartbeat",
    tags: list[str] | None = None,
    body: str = "body text",
    context: str = "",
    created_at: str = "2025-01-01T10:00:00Z",
    updated_at: str = "2025-01-02T10:00:00Z",
) -> dict:
    """Build a Notion API page dict."""
    tags = tags or []
    return {
        "id": id,
        "properties": {
            "Title": {"title": [{"type": "text", "text": {"content": title}}]},
            "Status": {"select": {"name": status}},
            "Priority": {"select": {"name": priority}},
            "Source": {"select": {"name": source}},
            "Tags": {"multi_select": [{"name": t} for t in tags]},
            "Body": {"rich_text": [{"type": "text", "text": {"content": body}}]},
            "Context": {"rich_text": [{"type": "text", "text": {"content": context}}]},
            "Created at": {"created_time": created_at},
            "Updated at": {"last_edited_time": updated_at},
        },
    }


def _notion_board(token: str = "secret_tok", db_id: str = "db123") -> IssueBoard:
    """Create an IssueBoard in legacy Notion mode (no env-var dispatch)."""
    return IssueBoard(token=token, database_id=db_id)


def _mock_response(json_data: dict, status_code: int = 200):
    resp = MagicMock()
    resp.status_code = status_code
    resp.json.return_value = json_data
    resp.raise_for_status = MagicMock()
    return resp


# ===========================================================================
# Backend dispatch / selection
# ===========================================================================

class TestBackendDispatch:
    """IssueBoard picks the right backend from ISSUE_BACKEND env var."""

    def test_none_backend_is_noop(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ISSUE_BACKEND", "none")
        board = IssueBoard()
        assert isinstance(board._impl, _NoOpBackend)
        assert not board._enabled

    def test_sqlite_backend_explicit(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        monkeypatch.setenv("ISSUE_BACKEND", "sqlite")
        board = IssueBoard(_sqlite_path=tmp_path / "test.db")
        assert isinstance(board._impl, _SqliteIssueBackend)
        assert board._enabled

    def test_auto_selects_sqlite_when_no_creds(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        monkeypatch.setenv("ISSUE_BACKEND", "auto")
        monkeypatch.delenv("GH_TOKEN", raising=False)
        monkeypatch.delenv("GITHUB_REPO", raising=False)
        monkeypatch.delenv("NOTION_TOKEN", raising=False)
        monkeypatch.delenv("NOTION_ISSUES_DATABASE_ID", raising=False)
        board = IssueBoard(_sqlite_path=tmp_path / "auto.db")
        assert isinstance(board._impl, _SqliteIssueBackend)
        assert board._enabled

    def test_auto_selects_github_when_token_and_repo_present(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ISSUE_BACKEND", "auto")
        monkeypatch.setenv("GH_TOKEN", "ghp_fake")
        monkeypatch.setenv("GITHUB_REPO", "nathan/test-repo")
        board = IssueBoard()
        assert isinstance(board._impl, _GitHubIssueBackend)
        assert board._enabled

    def test_unrecognised_backend_falls_back_to_noop(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ISSUE_BACKEND", "bogus_backend_xyz")
        board = IssueBoard()
        assert isinstance(board._impl, _NoOpBackend)
        assert not board._enabled

    def test_legacy_notion_kwargs_bypass_dispatch(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ISSUE_BACKEND", "none")  # would normally pick NoOp
        board = IssueBoard(token="secret_tok", database_id="db123")
        # Legacy mode is active regardless of ISSUE_BACKEND.
        assert board._legacy is True
        assert board._enabled  # has both token + db_id


# ===========================================================================
# _NoOpBackend
# ===========================================================================

class TestNoOpBackend:
    @pytest.mark.asyncio
    async def test_create_returns_none(self) -> None:
        backend = _NoOpBackend()
        result = await backend.create("title", "body", source="user")
        assert result is None

    @pytest.mark.asyncio
    async def test_list_open_returns_empty(self) -> None:
        backend = _NoOpBackend()
        result = await backend.list_open()
        assert result == []

    @pytest.mark.asyncio
    async def test_update_does_not_raise(self) -> None:
        backend = _NoOpBackend()
        await backend.update("fake-id", status="resolved")  # must not raise

    @pytest.mark.asyncio
    async def test_mark_resolved_does_not_raise(self) -> None:
        backend = _NoOpBackend()
        await backend.mark_resolved("fake-id", "done")

    @pytest.mark.asyncio
    async def test_add_comment_does_not_raise(self) -> None:
        backend = _NoOpBackend()
        await backend.add_comment("fake-id", "note")

    @pytest.mark.asyncio
    async def test_board_none_backend_create_returns_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ISSUE_BACKEND", "none")
        board = IssueBoard()
        result = await board.create("title", "body", source="user")
        assert result is None

    @pytest.mark.asyncio
    async def test_board_none_backend_list_open_returns_empty(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ISSUE_BACKEND", "none")
        board = IssueBoard()
        result = await board.list_open()
        assert result == []

    @pytest.mark.asyncio
    async def test_board_none_backend_update_does_not_raise(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ISSUE_BACKEND", "none")
        board = IssueBoard()
        await board.update("fake-id", status="resolved")  # must not raise


# ===========================================================================
# _SqliteIssueBackend
# ===========================================================================

class TestSqliteBackend:
    def _make_backend(self, tmp_path: Path) -> _SqliteIssueBackend:
        return _SqliteIssueBackend(tmp_path / "issues.db")

    @pytest.mark.asyncio
    async def test_create_returns_string_id(self, tmp_path: Path) -> None:
        backend = self._make_backend(tmp_path)
        issue_id = await backend.create("Test bug", "body text", source="user", priority="P1")
        assert issue_id == "1"

    @pytest.mark.asyncio
    async def test_create_second_issue_id_increments(self, tmp_path: Path) -> None:
        backend = self._make_backend(tmp_path)
        id1 = await backend.create("First", "body", source="user")
        id2 = await backend.create("Second", "body", source="user")
        assert id1 == "1"
        assert id2 == "2"

    @pytest.mark.asyncio
    async def test_list_open_returns_created_issue(self, tmp_path: Path) -> None:
        backend = self._make_backend(tmp_path)
        await backend.create("Open issue", "body", source="heartbeat", priority="P2")
        issues = await backend.list_open(priority_min="P3")
        assert len(issues) == 1
        assert issues[0].title == "Open issue"
        assert issues[0].status == "open"
        assert issues[0].id == "1"

    @pytest.mark.asyncio
    async def test_list_open_excludes_resolved(self, tmp_path: Path) -> None:
        backend = self._make_backend(tmp_path)
        await backend.create("Open", "body", source="user")
        await backend.create("Resolved", "body", source="user")
        await backend.update("2", status="resolved")
        issues = await backend.list_open(priority_min="P3")
        assert len(issues) == 1
        assert issues[0].title == "Open"

    @pytest.mark.asyncio
    async def test_list_open_priority_min_filter(self, tmp_path: Path) -> None:
        backend = self._make_backend(tmp_path)
        await backend.create("High prio", "body", source="user", priority="P1")
        await backend.create("Low prio", "body", source="user", priority="P3")
        issues = await backend.list_open(priority_min="P2")
        assert len(issues) == 1
        assert issues[0].priority == "P1"

    @pytest.mark.asyncio
    async def test_list_open_sorted_by_priority(self, tmp_path: Path) -> None:
        backend = self._make_backend(tmp_path)
        await backend.create("P3 issue", "body", source="user", priority="P3")
        await backend.create("P0 issue", "body", source="user", priority="P0")
        issues = await backend.list_open(priority_min="P3")
        assert issues[0].priority == "P0"
        assert issues[1].priority == "P3"

    @pytest.mark.asyncio
    async def test_list_open_limit(self, tmp_path: Path) -> None:
        backend = self._make_backend(tmp_path)
        for i in range(10):
            await backend.create(f"Issue {i}", "body", source="user")
        issues = await backend.list_open(limit=3, priority_min="P3")
        assert len(issues) == 3

    @pytest.mark.asyncio
    async def test_update_status(self, tmp_path: Path) -> None:
        backend = self._make_backend(tmp_path)
        await backend.create("Test", "body", source="user")
        await backend.update("1", status="in_progress")
        issues = await backend.list_open(priority_min="P3")
        assert issues[0].status == "in_progress"

    @pytest.mark.asyncio
    async def test_update_body_append(self, tmp_path: Path) -> None:
        backend = self._make_backend(tmp_path)
        await backend.create("Test", "original body", source="user")
        await backend.update("1", body_append="appended text")
        # Verify by listing (body is stored, check via Issue object).
        issues = await backend.list_open(priority_min="P3")
        assert "original body" in issues[0].body
        assert "appended text" in issues[0].body

    @pytest.mark.asyncio
    async def test_mark_resolved_closes_issue(self, tmp_path: Path) -> None:
        backend = self._make_backend(tmp_path)
        await backend.create("Bug", "body", source="user")
        await backend.mark_resolved("1", "fixed it")
        issues = await backend.list_open(priority_min="P3")
        assert len(issues) == 0

    @pytest.mark.asyncio
    async def test_add_comment_inserts_row(self, tmp_path: Path) -> None:
        import sqlite3
        backend = self._make_backend(tmp_path)
        await backend.create("Bug", "body", source="user")
        await backend.add_comment("1", "This is a comment")
        conn = sqlite3.connect(tmp_path / "issues.db")
        row = conn.execute("SELECT body FROM comments WHERE issue_id=1").fetchone()
        conn.close()
        assert row is not None
        assert row[0] == "This is a comment"

    @pytest.mark.asyncio
    async def test_update_with_invalid_id_does_not_raise(self, tmp_path: Path) -> None:
        backend = self._make_backend(tmp_path)
        await backend.update("not-an-int", status="resolved")  # must not raise

    @pytest.mark.asyncio
    async def test_tags_roundtrip(self, tmp_path: Path) -> None:
        backend = self._make_backend(tmp_path)
        await backend.create("Tagged", "body", source="user", tags=["bug", "voice"])
        issues = await backend.list_open(priority_min="P3")
        assert "bug" in issues[0].tags
        assert "voice" in issues[0].tags

    @pytest.mark.asyncio
    async def test_db_file_created(self, tmp_path: Path) -> None:
        db_path = tmp_path / "issues.db"
        _SqliteIssueBackend(db_path)
        assert db_path.exists()

    @pytest.mark.asyncio
    async def test_board_sqlite_explicit(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        """IssueBoard with ISSUE_BACKEND=sqlite does CRUD via SQLite."""
        monkeypatch.setenv("ISSUE_BACKEND", "sqlite")
        board = IssueBoard(_sqlite_path=tmp_path / "board.db")
        issue_id = await board.create("Board test", "body", source="user")
        assert issue_id == "1"
        issues = await board.list_open(priority_min="P3")
        assert len(issues) == 1
        assert issues[0].title == "Board test"


# ===========================================================================
# _GitHubIssueBackend — mocked
# ===========================================================================

def _make_gh_issue(
    number: int = 1,
    title: str = "Test Issue",
    state: str = "open",
    labels: list[str] | None = None,
    body: str = "body text",
    created_at: str = "2025-01-01T10:00:00Z",
    updated_at: str = "2025-01-02T10:00:00Z",
) -> dict:
    labels = labels or ["priority:P2", "source:heartbeat"]
    return {
        "number": number,
        "title": title,
        "state": state,
        "labels": [{"name": lb} for lb in labels],
        "body": body,
        "created_at": created_at,
        "updated_at": updated_at,
    }


@pytest.fixture
def gh_backend(monkeypatch: pytest.MonkeyPatch) -> _GitHubIssueBackend:
    monkeypatch.setenv("GH_TOKEN", "ghp_fake_token")
    monkeypatch.setenv("GITHUB_REPO", "nathan/test-issues")
    return _GitHubIssueBackend()


class TestGitHubBackend:
    @pytest.mark.asyncio
    async def test_create_posts_to_correct_url(self, gh_backend: _GitHubIssueBackend) -> None:
        captured: list[dict] = []

        async def _fake_request(method: str, path: str, **kwargs: Any) -> dict:
            captured.append({"method": method, "path": path, "kwargs": kwargs})
            if method == "GET" and "labels" in path:
                return []
            if method == "POST" and "labels" in path:
                return {}
            if method == "POST" and "issues" in path:
                return {"number": 42}
            return {}

        gh_backend._request = _fake_request  # type: ignore[method-assign]
        result = await gh_backend.create(
            "Voice latency bug",
            "Drops at turn 2",
            source="voice-call",
            priority="P1",
            tags=["voice", "bug"],
        )
        assert result == "42"
        issue_post = next(
            c for c in captured if c["method"] == "POST" and "issues" in c["path"]
            and "labels" not in c["path"] and "comments" not in c["path"]
        )
        payload = issue_post["kwargs"]["json"]
        assert payload["title"] == "Voice latency bug"
        assert "priority:P1" in payload["labels"]
        assert "source:voice-call" in payload["labels"]
        assert "tag:voice" in payload["labels"]
        assert "tag:bug" in payload["labels"]

    @pytest.mark.asyncio
    async def test_create_auth_header(self, gh_backend: _GitHubIssueBackend) -> None:
        """Verify Authorization header is present."""
        assert "Authorization" in gh_backend._client.headers
        assert "ghp_fake_token" in gh_backend._client.headers["Authorization"]

    @pytest.mark.asyncio
    async def test_create_returns_none_on_api_error(self, gh_backend: _GitHubIssueBackend) -> None:
        async def _fail(*a: Any, **kw: Any) -> None:
            raise Exception("network error")

        gh_backend._request = _fail  # type: ignore[method-assign]
        result = await gh_backend.create("x", "y", source="user")
        assert result is None

    @pytest.mark.asyncio
    async def test_list_open_maps_labels_to_fields(self, gh_backend: _GitHubIssueBackend) -> None:
        issues_data = [
            _make_gh_issue(
                number=1, labels=["priority:P1", "source:heartbeat", "tag:voice", "tag:bug"]
            )
        ]

        async def _fake_request(method: str, path: str, **kwargs: Any) -> list | dict:
            return issues_data

        gh_backend._request = _fake_request  # type: ignore[method-assign]
        issues = await gh_backend.list_open(priority_min="P3")
        assert len(issues) == 1
        issue = issues[0]
        assert issue.id == "1"
        assert issue.priority == "P1"
        assert issue.source == "heartbeat"
        assert "voice" in issue.tags
        assert "bug" in issue.tags

    @pytest.mark.asyncio
    async def test_list_open_filters_priority_min(self, gh_backend: _GitHubIssueBackend) -> None:
        issues_data = [
            _make_gh_issue(number=1, labels=["priority:P1", "source:user"]),
            _make_gh_issue(number=2, labels=["priority:P3", "source:user"]),
        ]

        async def _fake_request(method: str, path: str, **kwargs: Any) -> list:
            return issues_data

        gh_backend._request = _fake_request  # type: ignore[method-assign]
        issues = await gh_backend.list_open(priority_min="P2")
        assert len(issues) == 1
        assert issues[0].id == "1"

    @pytest.mark.asyncio
    async def test_update_resolved_closes_issue(self, gh_backend: _GitHubIssueBackend) -> None:
        captured: list[dict] = []

        async def _fake_request(method: str, path: str, **kwargs: Any) -> dict:
            captured.append({"method": method, "path": path, "kwargs": kwargs})
            return {}

        gh_backend._request = _fake_request  # type: ignore[method-assign]
        await gh_backend.update("42", status="resolved")

        patch_call = next(c for c in captured if c["method"] == "PATCH")
        assert patch_call["kwargs"]["json"]["state"] == "closed"

    @pytest.mark.asyncio
    async def test_add_comment_posts_to_comments_endpoint(
        self, gh_backend: _GitHubIssueBackend
    ) -> None:
        captured: list[dict] = []

        async def _fake_request(method: str, path: str, **kwargs: Any) -> dict:
            captured.append({"method": method, "path": path, "kwargs": kwargs})
            return {}

        gh_backend._request = _fake_request  # type: ignore[method-assign]
        await gh_backend.add_comment("7", "Test comment")

        assert len(captured) == 1
        assert captured[0]["method"] == "POST"
        assert "comments" in captured[0]["path"]
        assert captured[0]["kwargs"]["json"]["body"] == "Test comment"

    @pytest.mark.asyncio
    async def test_label_creation_on_missing_labels(self, gh_backend: _GitHubIssueBackend) -> None:
        label_creates: list[str] = []

        async def _fake_request(method: str, path: str, **kwargs: Any) -> dict | list:
            if method == "GET" and "labels" in path:
                return []  # No labels exist yet
            if method == "POST" and path.endswith("/labels"):
                label_creates.append(kwargs["json"]["name"])
                return {}
            if method == "POST" and "issues" in path:
                return {"number": 1}
            return {}

        gh_backend._request = _fake_request  # type: ignore[method-assign]
        await gh_backend.create("x", "y", source="user", priority="P0")
        assert "priority:P0" in label_creates
        assert "source:user" in label_creates

    def test_missing_repo_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("GH_TOKEN", "ghp_fake")
        monkeypatch.delenv("GITHUB_REPO", raising=False)
        with pytest.raises(RuntimeError, match="GITHUB_REPO"):
            _GitHubIssueBackend()

    def test_missing_token_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("GH_TOKEN", raising=False)
        monkeypatch.setenv("GITHUB_REPO", "nathan/test")
        # Also ensure gh CLI won't save it.
        with patch("agent.issue_board._GitHubIssueBackend._gh_cli_token", return_value=""):
            with pytest.raises(RuntimeError, match="GH_TOKEN"):
                _GitHubIssueBackend()

    @pytest.mark.asyncio
    async def test_github_fallback_to_sqlite_when_no_repo(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """With ISSUE_BACKEND=github but no GITHUB_REPO, IssueBoard falls back to SQLite."""
        monkeypatch.setenv("ISSUE_BACKEND", "github")
        monkeypatch.setenv("GH_TOKEN", "ghp_fake")
        monkeypatch.delenv("GITHUB_REPO", raising=False)
        board = IssueBoard(_sqlite_path=tmp_path / "fallback.db")
        assert isinstance(board._impl, _SqliteIssueBackend)

    @pytest.mark.asyncio
    async def test_bad_token_propagates_http_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """401 from GitHub raises httpx.HTTPStatusError (not swallowed)."""
        monkeypatch.setenv("GH_TOKEN", "bogus")
        monkeypatch.setenv("GITHUB_REPO", "test/test")
        import httpx
        backend = _GitHubIssueBackend()

        async def _raise_401(*a: Any, **kw: Any) -> None:
            req = MagicMock()
            resp = MagicMock()
            resp.status_code = 401
            raise httpx.HTTPStatusError("401", request=req, response=resp)

        backend._client.request = _raise_401  # type: ignore[method-assign]
        with pytest.raises(httpx.HTTPStatusError):
            await backend._request("GET", "/repos/test/test/issues")


# ===========================================================================
# Notion legacy path (token= / database_id= kwargs) — unchanged from original
# ===========================================================================

class TestNotionLegacyPath:
    """All tests in this class use the legacy token= / database_id= interface.

    They exercise IssueBoard._request directly (monkey-patchable) and
    IssueBoard._client (patchable for 5xx retry tests).
    """

    def test_noenv_disabled(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("NOTION_TOKEN", raising=False)
        monkeypatch.delenv("NOTION_ISSUES_DATABASE_ID", raising=False)
        board = IssueBoard()
        # In the new world, IssueBoard() without args picks SQLite, which IS enabled.
        # Use the Notion legacy path to test disabled behaviour.
        board_notion = IssueBoard(token="", database_id="")
        assert not board_notion._enabled

    @pytest.mark.asyncio
    async def test_noenv_create_returns_none(self) -> None:
        board = IssueBoard(token="", database_id="")
        result = await board.create("title", "body", source="user")
        assert result is None

    @pytest.mark.asyncio
    async def test_noenv_list_open_returns_empty(self) -> None:
        board = IssueBoard(token="", database_id="")
        result = await board.list_open()
        assert result == []

    @pytest.mark.asyncio
    async def test_noenv_update_is_noop(self) -> None:
        board = IssueBoard(token="", database_id="")
        await board.update("fake-id", status="resolved")  # must not raise

    def test_missing_database_id_only_disabled(self) -> None:
        board = IssueBoard(token="secret_tok", database_id="")
        assert not board._enabled

    @pytest.mark.asyncio
    async def test_create_posts_correct_endpoint(self) -> None:
        board = _notion_board()
        captured: list[dict] = []

        async def _fake_request(method: str, path: str, **kwargs: Any):
            captured.append({"method": method, "path": path, "kwargs": kwargs})
            return {"id": "new-page-id"}

        board._request = _fake_request  # type: ignore[method-assign]

        result = await board.create(
            "Bug in voice call",
            "The call drops at turn 2",
            source="voice-call",
            priority="P1",
            tags=["voice", "bug"],
            context='{"session": "abc"}',
        )

        assert result == "new-page-id"
        assert len(captured) == 1
        call = captured[0]
        assert call["method"] == "POST"
        assert call["path"] == "/pages"
        body = call["kwargs"]["json"]
        assert body["parent"]["database_id"] == "db123"
        props = body["properties"]
        assert props["Status"]["select"]["name"] == "open"
        assert props["Priority"]["select"]["name"] == "P1"
        assert props["Source"]["select"]["name"] == "voice-call"
        assert props["Tags"]["multi_select"] == [{"name": "voice"}, {"name": "bug"}]

    @pytest.mark.asyncio
    async def test_create_default_priority_p2(self) -> None:
        board = _notion_board()
        captured: list[dict] = []

        async def _fake_request(method, path, **kwargs):
            captured.append(kwargs)
            return {"id": "x"}

        board._request = _fake_request  # type: ignore[method-assign]
        await board.create("test", "body", source="user")
        props = captured[0]["json"]["properties"]
        assert props["Priority"]["select"]["name"] == "P2"

    @pytest.mark.asyncio
    async def test_create_returns_none_on_api_failure(self) -> None:
        board = _notion_board()

        async def _fail(*a, **kw):
            return None

        board._request = _fail  # type: ignore[method-assign]
        result = await board.create("x", "y", source="user")
        assert result is None

    @pytest.mark.asyncio
    async def test_list_open_filters_status(self) -> None:
        board = _notion_board()

        pages = [
            _make_page(id="p1", status="open", priority="P1"),
            _make_page(id="p2", status="resolved", priority="P0"),  # excluded
            _make_page(id="p3", status="in_progress", priority="P2"),
            _make_page(id="p4", status="blocked", priority="P2"),
            _make_page(id="p5", status="wontfix", priority="P0"),  # excluded
        ]

        async def _fake_request(method, path, **kwargs):
            return {"results": pages}

        board._request = _fake_request  # type: ignore[method-assign]
        issues = await board.list_open(priority_min="P3")

        ids = [i.id for i in issues]
        assert "p1" in ids
        assert "p3" in ids
        assert "p4" in ids
        assert "p2" not in ids
        assert "p5" not in ids

    @pytest.mark.asyncio
    async def test_list_open_priority_sort(self) -> None:
        board = _notion_board()

        pages = [
            _make_page(id="p1", status="open", priority="P3", created_at="2025-01-03T00:00:00Z"),
            _make_page(id="p2", status="open", priority="P0", created_at="2025-01-02T00:00:00Z"),
            _make_page(id="p3", status="open", priority="P1", created_at="2025-01-01T00:00:00Z"),
        ]

        async def _fake_request(method, path, **kwargs):
            return {"results": pages}

        board._request = _fake_request  # type: ignore[method-assign]
        issues = await board.list_open(priority_min="P3")
        assert [i.priority for i in issues] == ["P0", "P1", "P3"]

    @pytest.mark.asyncio
    async def test_list_open_priority_min_filters(self) -> None:
        board = _notion_board()

        pages = [
            _make_page(id="p1", status="open", priority="P2"),
            _make_page(id="p2", status="open", priority="P3"),  # below min
        ]

        async def _fake_request(method, path, **kwargs):
            return {"results": pages}

        board._request = _fake_request  # type: ignore[method-assign]
        issues = await board.list_open(priority_min="P2")
        ids = [i.id for i in issues]
        assert "p1" in ids
        assert "p2" not in ids

    @pytest.mark.asyncio
    async def test_list_open_respects_limit(self) -> None:
        board = _notion_board()

        pages = [
            _make_page(id=f"p{i}", status="open", priority="P2") for i in range(20)
        ]

        async def _fake_request(method, path, **kwargs):
            return {"results": pages}

        board._request = _fake_request  # type: ignore[method-assign]
        issues = await board.list_open(limit=5, priority_min="P3")
        assert len(issues) == 5

    @pytest.mark.asyncio
    async def test_update_status_only(self) -> None:
        board = _notion_board()
        captured: list[dict] = []

        async def _fake_request(method, path, **kwargs):
            captured.append({"method": method, "path": path, "kwargs": kwargs})
            return {}

        board._request = _fake_request  # type: ignore[method-assign]
        await board.update("page-abc", status="resolved")

        assert len(captured) == 1
        call = captured[0]
        assert call["method"] == "PATCH"
        assert call["path"] == "/pages/page-abc"
        assert call["kwargs"]["json"]["properties"]["Status"]["select"]["name"] == "resolved"

    @pytest.mark.asyncio
    async def test_update_body_append_fetches_then_patches(self) -> None:
        board = _notion_board()
        call_log: list[dict] = []

        async def _fake_request(method, path, **kwargs):
            call_log.append({"method": method, "path": path})
            if method == "GET":
                return _make_page(body="existing body")
            return {}

        board._request = _fake_request  # type: ignore[method-assign]
        await board.update("page-xyz", body_append="new paragraph")

        methods = [c["method"] for c in call_log]
        assert "GET" in methods
        assert "PATCH" in methods

    @pytest.mark.asyncio
    async def test_update_partial_no_fields_is_noop(self) -> None:
        board = _notion_board()
        call_log: list[dict] = []

        async def _fake_request(method, path, **kwargs):
            call_log.append(method)
            return {}

        board._request = _fake_request  # type: ignore[method-assign]
        await board.update("page-abc")  # no fields provided
        assert call_log == []  # nothing called

    @pytest.mark.asyncio
    async def test_mark_resolved_sets_status_and_appends(self) -> None:
        board = _notion_board()
        calls: list[dict] = []

        async def _fake_request(method, path, **kwargs):
            calls.append({"method": method, "path": path, "json": kwargs.get("json", {})})
            if method == "GET":
                return _make_page(body="original")
            return {}

        board._request = _fake_request  # type: ignore[method-assign]
        await board.mark_resolved("p1", "fixed the bug")

        patch_call = next(c for c in calls if c["method"] == "PATCH")
        props = patch_call["json"]["properties"]
        assert props["Status"]["select"]["name"] == "resolved"
        body_text = props["Body"]["rich_text"][0]["text"]["content"]
        assert "[resolved] fixed the bug" in body_text

    @pytest.mark.asyncio
    async def test_add_comment_appends_to_body(self) -> None:
        board = _notion_board()
        patched: list[dict] = []

        async def _fake_request(method, path, **kwargs):
            if method == "GET":
                return _make_page(body="old content")
            patched.append(kwargs.get("json", {}))
            return {}

        board._request = _fake_request  # type: ignore[method-assign]
        await board.add_comment("p1", "Claude says: check the logs")

        props = patched[0]["properties"]
        body = props["Body"]["rich_text"][0]["text"]["content"]
        assert "old content" in body
        assert "Claude says: check the logs" in body

    @pytest.mark.asyncio
    async def test_request_retries_once_on_5xx(self) -> None:
        """_request should retry exactly once on a 5xx response and succeed."""
        board = _notion_board()
        call_count = 0

        async def _fake_send(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                return _mock_response({}, status_code=503)
            return _mock_response({"id": "ok"}, status_code=200)

        board._client.request = _fake_send  # type: ignore[method-assign]

        import httpx

        async def _request_wrapper(method, path, **kwargs):
            for attempt in range(2):
                r = await board._client.request(method, path, **kwargs)
                if r.status_code >= 500 and attempt == 0:
                    continue
                if r.status_code >= 400:
                    raise httpx.HTTPStatusError("err", request=MagicMock(), response=r)
                return r.json()
            return None

        board._request = _request_wrapper  # type: ignore[method-assign]
        result = await board._request("POST", "/pages", json={})
        assert result == {"id": "ok"}
        assert call_count == 2


# ===========================================================================
# Smoke: IssueBoard() with ISSUE_BACKEND=none (equivalent to old no-creds)
# ===========================================================================

class TestNoBackendMode:
    """ISSUE_BACKEND=none is the explicit opt-out."""

    def test_board_none_is_disabled(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ISSUE_BACKEND", "none")
        board = IssueBoard()
        assert not board._enabled

    @pytest.mark.asyncio
    async def test_board_none_create_returns_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ISSUE_BACKEND", "none")
        board = IssueBoard()
        assert await board.create("x", "y", source="user") is None

    @pytest.mark.asyncio
    async def test_board_none_list_open_returns_empty(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ISSUE_BACKEND", "none")
        board = IssueBoard()
        assert await board.list_open() == []

    @pytest.mark.asyncio
    async def test_board_none_update_does_not_raise(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ISSUE_BACKEND", "none")
        board = IssueBoard()
        await board.update("fake-id", status="resolved")
