"""Tests for the six new Telegram command handlers in main.listen().

Pattern: push a single message into _FakeBridge, run the loop until
CancelledError, assert on notify_calls.  No network or disk I/O.
"""
from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from agent.bridge_client import CompleteResult
from agent.memory.store import Layer, MemoryStore, TrustLevel


# ---------------------------------------------------------------------------
# _FakeBridge — same pattern as test_listen_memory_wiring.py
# ---------------------------------------------------------------------------

@dataclass
class _FakeBridge:
    _messages: list[dict] = field(default_factory=list)
    complete_calls: list[dict] = field(default_factory=list)
    notify_calls: list[str] = field(default_factory=list)
    _delivered: int = 0

    def push(self, msg: dict) -> None:
        self._messages.append(msg)

    async def inbox(self, timeout: float = 25.0) -> dict | None:
        if self._delivered < len(self._messages):
            m = self._messages[self._delivered]
            self._delivered += 1
            return m
        raise asyncio.CancelledError

    async def complete(self, *, prompt: str, system: str | None = None, **kw: Any) -> CompleteResult:
        self.complete_calls.append({"prompt": prompt, **kw})
        return CompleteResult(
            request_id="r1",
            content="Morning brief here.",
            model="claude-test",
            cost_usd=0.01,
            duration_ms=10,
        )

    async def notify(self, text: str) -> None:
        self.notify_calls.append(text)

    async def close(self) -> None:
        pass


def _make_store(tmp_path: Path) -> MemoryStore:
    return MemoryStore(tmp_path / "memory.db")


async def _run_one(tmp_path: Path, msg: dict, *, extra_patches: dict | None = None) -> _FakeBridge:
    """Run listen() for one message, return the fake bridge."""
    db_path = tmp_path / "memory.db"
    store = MemoryStore(db_path)
    store.close()

    fb = _FakeBridge()
    fb.push(msg)

    import agent.main as main_mod

    def _open_fake_store() -> MemoryStore:
        return MemoryStore(db_path)

    patches = {
        "BridgeClient": patch.object(main_mod, "BridgeClient", return_value=fb),
        "_open_store": patch.object(main_mod, "_open_store", side_effect=_open_fake_store),
    }
    if extra_patches:
        patches.update(extra_patches)

    ctx_managers = list(patches.values())
    # Enter all context managers
    for cm in ctx_managers:
        cm.__enter__()
    try:
        try:
            await main_mod.listen()
        except asyncio.CancelledError:
            pass
    finally:
        for cm in reversed(ctx_managers):
            cm.__exit__(None, None, None)

    return fb


# ---------------------------------------------------------------------------
# /status (no arg)
# ---------------------------------------------------------------------------

async def test_status_no_arg(tmp_path: Path) -> None:
    registry = {
        "version": 1,
        "projects": [
            {
                "slug": "test-proj",
                "path": "projects/test-proj",
                "status": "active",
                "last_run_at": None,
                "description": "Test project",
            }
        ],
    }
    # Create the registry on disk
    db_path = tmp_path / "memory.db"
    store = MemoryStore(db_path)
    store.close()

    fb = _FakeBridge()
    fb.push({"text": "/status", "chat_id": "1"})

    import agent.main as main_mod

    def _open_fake_store() -> MemoryStore:
        return MemoryStore(db_path)

    # Patch _repo_root_from_main to return tmp_path and write registry there.
    projects_dir = tmp_path / "projects"
    projects_dir.mkdir()
    (projects_dir / "registry.json").write_text(json.dumps(registry))

    with patch.object(main_mod, "BridgeClient", return_value=fb), \
         patch.object(main_mod, "_open_store", side_effect=_open_fake_store), \
         patch.object(main_mod, "_repo_root_from_main", return_value=tmp_path):
        try:
            await main_mod.listen()
        except asyncio.CancelledError:
            pass

    assert fb.notify_calls, "Expected at least one notify call"
    reply = fb.notify_calls[0]
    assert "test-proj" in reply
    assert "status" in reply.lower() or "Project" in reply


# ---------------------------------------------------------------------------
# /status <slug>
# ---------------------------------------------------------------------------

async def test_status_with_slug(tmp_path: Path) -> None:
    slug = "my-proj"
    registry = {
        "version": 1,
        "projects": [{"slug": slug, "path": f"projects/{slug}", "status": "active", "last_run_at": None}],
    }
    projects_dir = tmp_path / "projects" / slug
    projects_dir.mkdir(parents=True)
    (tmp_path / "projects" / "registry.json").write_text(json.dumps(registry))
    state = {"status": "ready", "work_units_completed": 7, "current_step": "add tests"}
    (projects_dir / ".agent-state.json").write_text(json.dumps(state))

    db_path = tmp_path / "memory.db"
    store = MemoryStore(db_path)
    store.close()

    fb = _FakeBridge()
    fb.push({"text": f"/status {slug}", "chat_id": "2"})

    import agent.main as main_mod

    def _open_fake_store() -> MemoryStore:
        return MemoryStore(db_path)

    with patch.object(main_mod, "BridgeClient", return_value=fb), \
         patch.object(main_mod, "_open_store", side_effect=_open_fake_store), \
         patch.object(main_mod, "_repo_root_from_main", return_value=tmp_path):
        try:
            await main_mod.listen()
        except asyncio.CancelledError:
            pass

    assert fb.notify_calls
    reply = fb.notify_calls[0]
    assert slug in reply
    assert "7" in reply          # work_units_completed
    assert "add tests" in reply  # current_step


# ---------------------------------------------------------------------------
# /commits <slug>
# ---------------------------------------------------------------------------

async def test_commits_no_git_repo(tmp_path: Path) -> None:
    db_path = tmp_path / "memory.db"
    MemoryStore(db_path).close()

    fb = _FakeBridge()
    fb.push({"text": "/commits nonexistent-slug", "chat_id": "3"})

    # Create a minimal registry with no git repo
    projects_dir = tmp_path / "projects"
    projects_dir.mkdir()
    (projects_dir / "registry.json").write_text(json.dumps({"version": 1, "projects": []}))

    import agent.main as main_mod

    def _open_fake_store() -> MemoryStore:
        return MemoryStore(db_path)

    with patch.object(main_mod, "BridgeClient", return_value=fb), \
         patch.object(main_mod, "_open_store", side_effect=_open_fake_store), \
         patch.object(main_mod, "_repo_root_from_main", return_value=tmp_path):
        try:
            await main_mod.listen()
        except asyncio.CancelledError:
            pass

    assert fb.notify_calls
    assert "❌" in fb.notify_calls[0] or "No git" in fb.notify_calls[0]


async def test_commits_with_git(tmp_path: Path) -> None:
    import subprocess
    slug = "git-proj"
    proj_dir = tmp_path / "projects" / slug
    proj_dir.mkdir(parents=True)

    # Init a real git repo with one commit
    subprocess.run(["git", "init"], cwd=str(proj_dir), capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@test.com"], cwd=str(proj_dir), capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=str(proj_dir), capture_output=True)
    (proj_dir / "file.txt").write_text("hello")
    subprocess.run(["git", "add", "."], cwd=str(proj_dir), capture_output=True)
    subprocess.run(["git", "commit", "-m", "initial commit"], cwd=str(proj_dir), capture_output=True)

    (tmp_path / "projects" / "registry.json").write_text(json.dumps({
        "version": 1,
        "projects": [{"slug": slug, "path": f"projects/{slug}", "status": "active"}],
    }))

    db_path = tmp_path / "memory.db"
    MemoryStore(db_path).close()
    fb = _FakeBridge()
    fb.push({"text": f"/commits {slug}", "chat_id": "4"})

    import agent.main as main_mod

    def _open_fake_store() -> MemoryStore:
        return MemoryStore(db_path)

    with patch.object(main_mod, "BridgeClient", return_value=fb), \
         patch.object(main_mod, "_open_store", side_effect=_open_fake_store), \
         patch.object(main_mod, "_repo_root_from_main", return_value=tmp_path):
        try:
            await main_mod.listen()
        except asyncio.CancelledError:
            pass

    assert fb.notify_calls
    assert "initial commit" in fb.notify_calls[0]


# ---------------------------------------------------------------------------
# /issues
# ---------------------------------------------------------------------------

async def test_issues_no_filter(tmp_path: Path) -> None:
    from agent.issue_board import Issue
    import datetime

    fake_issues = [
        Issue(
            id="1", title="tunnel watchdog crashed", status="open",
            priority="P0", source="heartbeat", tags=[], body="", context="",
            created_at=datetime.datetime.utcnow(), updated_at=None,
        ),
        Issue(
            id="2", title="add AudioEncoder tests", status="open",
            priority="P1", source="agent", tags=["own-model"], body="", context="",
            created_at=datetime.datetime.utcnow(), updated_at=None,
        ),
    ]

    db_path = tmp_path / "memory.db"
    MemoryStore(db_path).close()
    fb = _FakeBridge()
    fb.push({"text": "/issues", "chat_id": "5"})

    import agent.main as main_mod
    from unittest.mock import AsyncMock

    def _open_fake_store() -> MemoryStore:
        return MemoryStore(db_path)

    mock_board = MagicMock()
    mock_board.list_open = AsyncMock(return_value=fake_issues)
    mock_board.close = AsyncMock()

    with patch.object(main_mod, "BridgeClient", return_value=fb), \
         patch.object(main_mod, "_open_store", side_effect=_open_fake_store), \
         patch("agent.main.IssueBoard", return_value=mock_board):
        try:
            await main_mod.listen()
        except asyncio.CancelledError:
            pass

    assert fb.notify_calls
    reply = fb.notify_calls[0]
    assert "P0" in reply
    assert "tunnel watchdog" in reply


async def test_issues_p0_filter(tmp_path: Path) -> None:
    from agent.issue_board import Issue
    import datetime

    fake_issues = [
        Issue(
            id="1", title="critical failure", status="open",
            priority="P0", source="heartbeat", tags=[], body="", context="",
            created_at=datetime.datetime.utcnow(), updated_at=None,
        ),
        Issue(
            id="2", title="minor bug", status="open",
            priority="P2", source="agent", tags=[], body="", context="",
            created_at=datetime.datetime.utcnow(), updated_at=None,
        ),
    ]

    db_path = tmp_path / "memory.db"
    MemoryStore(db_path).close()
    fb = _FakeBridge()
    fb.push({"text": "/issues P0", "chat_id": "6"})

    import agent.main as main_mod

    def _open_fake_store() -> MemoryStore:
        return MemoryStore(db_path)

    mock_board = MagicMock()
    mock_board.list_open = AsyncMock(return_value=fake_issues)
    mock_board.close = AsyncMock()

    with patch.object(main_mod, "BridgeClient", return_value=fb), \
         patch.object(main_mod, "_open_store", side_effect=_open_fake_store), \
         patch("agent.main.IssueBoard", return_value=mock_board):
        try:
            await main_mod.listen()
        except asyncio.CancelledError:
            pass

    assert fb.notify_calls
    reply = fb.notify_calls[0]
    assert "critical failure" in reply
    assert "minor bug" not in reply


# ---------------------------------------------------------------------------
# /idea
# ---------------------------------------------------------------------------

async def test_idea_stores_in_memory(tmp_path: Path) -> None:
    db_path = tmp_path / "memory.db"
    MemoryStore(db_path).close()

    fb = _FakeBridge()
    fb.push({"text": "/idea build a voice assistant for the kitchen", "chat_id": "7"})

    import agent.main as main_mod

    def _open_fake_store() -> MemoryStore:
        return MemoryStore(db_path)

    with patch.object(main_mod, "BridgeClient", return_value=fb), \
         patch.object(main_mod, "_open_store", side_effect=_open_fake_store):
        try:
            await main_mod.listen()
        except asyncio.CancelledError:
            pass

    assert fb.notify_calls
    reply = fb.notify_calls[0]
    assert "✅" in reply
    assert "Idea filed" in reply

    # Verify it was stored in L4 memory
    store = MemoryStore(db_path)
    l4 = store.list_layer(Layer.L4, limit=10)
    store.close()
    texts = [e.content for e in l4]
    assert any("voice assistant" in t for t in texts)


async def test_idea_empty_body(tmp_path: Path) -> None:
    db_path = tmp_path / "memory.db"
    MemoryStore(db_path).close()

    fb = _FakeBridge()
    # /idea with no body — should not match the regex, falls through to Claude
    # or returns error. Let's test the handler directly.
    import agent.main as main_mod
    store = MemoryStore(db_path)
    reply = await main_mod._handle_idea("", store, "test")
    store.close()
    assert "❌" in reply


# ---------------------------------------------------------------------------
# /tail <slug>
# ---------------------------------------------------------------------------

async def test_tail_returns_lifecycle_lines(tmp_path: Path) -> None:
    db_path = tmp_path / "memory.db"
    store = MemoryStore(db_path)
    slug = "test-proj"

    # Seed some L4 lifecycle entries
    store.put(
        layer=Layer.L4, trust=TrustLevel.SYSTEM,
        key=f"project-{slug}-assistant-1",
        content="✅ [test-proj] Done: add encoder. Tests: 3 pass.",
        source=f"project:{slug}:assistant",
        tags=(f"project:{slug}", "role:assistant"),
    )
    store.put(
        layer=Layer.L4, trust=TrustLevel.SYSTEM,
        key=f"project-{slug}-assistant-2",
        content="🤖 [test-proj] Starting work unit: add decoder",
        source=f"project:{slug}:assistant",
        tags=(f"project:{slug}", "role:assistant"),
    )
    store.put(
        layer=Layer.L4, trust=TrustLevel.USER,
        key=f"project-{slug}-user-1",
        content="user message — should be filtered out",
        source=f"project:{slug}",
        tags=(f"project:{slug}", "role:user"),
    )
    store.close()

    fb = _FakeBridge()
    fb.push({"text": f"/tail {slug} 5", "chat_id": "8"})

    import agent.main as main_mod

    def _open_fake_store() -> MemoryStore:
        return MemoryStore(db_path)

    with patch.object(main_mod, "BridgeClient", return_value=fb), \
         patch.object(main_mod, "_open_store", side_effect=_open_fake_store):
        try:
            await main_mod.listen()
        except asyncio.CancelledError:
            pass

    assert fb.notify_calls
    reply = fb.notify_calls[0]
    # Should contain lifecycle events
    assert "✅" in reply or "🤖" in reply
    # Should NOT contain plain user messages
    assert "user message" not in reply


# ---------------------------------------------------------------------------
# /morning
# ---------------------------------------------------------------------------

async def test_morning_calls_complete(tmp_path: Path) -> None:
    db_path = tmp_path / "memory.db"
    MemoryStore(db_path).close()

    fb = _FakeBridge()
    fb.push({"text": "/morning", "chat_id": "9"})

    projects_dir = tmp_path / "projects"
    projects_dir.mkdir()
    (projects_dir / "registry.json").write_text(json.dumps({"version": 1, "projects": []}))

    import agent.main as main_mod

    def _open_fake_store() -> MemoryStore:
        return MemoryStore(db_path)

    with patch.object(main_mod, "BridgeClient", return_value=fb), \
         patch.object(main_mod, "_open_store", side_effect=_open_fake_store), \
         patch.object(main_mod, "_repo_root_from_main", return_value=tmp_path):
        try:
            await main_mod.listen()
        except asyncio.CancelledError:
            pass

    assert fb.notify_calls
    # With no commits / issues, should get the "nothing new" reply
    reply = fb.notify_calls[0]
    assert "morning" in reply.lower() or "brief" in reply.lower() or "quiet" in reply.lower() or "nothing" in reply.lower()
