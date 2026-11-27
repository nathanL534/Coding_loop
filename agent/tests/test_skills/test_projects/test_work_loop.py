"""Tests for the project work loop.

All external calls (bridge, board, git, subprocess) are mocked.
No network access, no real git ops.
"""
from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch, call

import pytest

from agent.bridge_client import CompleteResult
from agent.skills.projects.work_loop import (
    ProjectResult,
    _assert_safe_path,
    _load_registry,
    _load_state,
    _parse_summary,
    _pick_project,
    _save_state,
    run_project_work,
)


# ---------------------------------------------------------------------------
# Helpers / stubs
# ---------------------------------------------------------------------------


def _complete_result(content: str, cost: float = 0.05) -> CompleteResult:
    return CompleteResult(
        request_id="r1",
        content=content,
        model="claude-sonnet-4-6",
        cost_usd=cost,
        duration_ms=500,
    )


def _make_bridge(response_content: str | None = None) -> MagicMock:
    """Create a mock BridgeClient."""
    bridge = MagicMock()
    bridge.notify = AsyncMock(return_value=None)
    if response_content is not None:
        bridge.complete = AsyncMock(return_value=_complete_result(response_content))
    else:
        bridge.complete = AsyncMock(return_value=_complete_result(
            '{"action_taken": "wrote scaffold", "files_modified": ["src/main.py"], '
            '"tests_run": true, "commit_sha": null, '
            '"next_step_proposal": "step 2", "blocked_reason": null}'
        ))
    return bridge


def _make_board(enabled: bool = False) -> MagicMock:
    board = MagicMock()
    board._enabled = enabled
    board.create = AsyncMock(return_value="issue-id-1")
    board.close = AsyncMock()
    return board


def _registry_with(projects: list[dict]) -> dict:
    return {"version": 1, "projects": projects}


def _active_project(slug: str = "tg-digest", last_run_at: str | None = None) -> dict:
    return {
        "slug": slug,
        "description": "Test project",
        "path": f"projects/{slug}",
        "status": "active",
        "soft_daily_usd_cap": 0.50,
        "last_run_at": last_run_at,
    }


def _write_registry(projects_dir: Path, projects: list[dict]) -> None:
    reg = {"version": 1, "projects": projects}
    (projects_dir / "registry.json").write_text(json.dumps(reg))


def _write_state(project_dir: Path, **kwargs) -> None:
    defaults = {
        "slug": project_dir.name,
        "description": "Test",
        "created_at": "2026-04-22T00:00:00Z",
        "last_run_at": None,
        "last_sha": None,
        "plan": ["step 1", "step 2"],
        "current_step": "step 1",
        "work_units_completed": 0,
        "status": "ready",
    }
    defaults.update(kwargs)
    (project_dir / ".agent-state.json").write_text(json.dumps(defaults))


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def fake_repo(tmp_path: Path):
    """Create a minimal fake repo with .git, projects/, and one project dir."""
    git_dir = tmp_path / ".git"
    git_dir.mkdir()
    # Fake safety/protected-files.txt so verify_diff doesn't crash.
    safety_dir = tmp_path / "safety"
    safety_dir.mkdir()
    (safety_dir / "protected-files.txt").write_text("safety/\nclaude-bridge/\n")
    projects_dir = tmp_path / "projects"
    projects_dir.mkdir()
    return tmp_path


@pytest.fixture()
def project_dir(fake_repo: Path):
    p = fake_repo / "projects" / "tg-digest"
    p.mkdir()
    _write_state(p)
    return p


# ---------------------------------------------------------------------------
# _parse_summary
# ---------------------------------------------------------------------------


def test_parse_summary_clean_json():
    content = '{"action_taken": "did stuff", "files_modified": ["a.py"], "tests_run": true, "commit_sha": null, "next_step_proposal": "step 2", "blocked_reason": null}'
    result = _parse_summary(content)
    assert result is not None
    assert result["action_taken"] == "did stuff"


def test_parse_summary_json_on_last_line():
    content = "I did some work.\nHere is the result.\n" + '{"action_taken": "x", "files_modified": [], "tests_run": false, "commit_sha": null, "next_step_proposal": null, "blocked_reason": null}'
    result = _parse_summary(content)
    assert result is not None
    assert result["action_taken"] == "x"


def test_parse_summary_non_json_returns_none():
    result = _parse_summary("I wrote some code but forgot the JSON.")
    assert result is None


# ---------------------------------------------------------------------------
# test_picks_oldest_active_project
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_picks_oldest_active_project(fake_repo: Path):
    """Work loop picks the project with the oldest last_run_at."""
    projects_dir = fake_repo / "projects"

    # Create two active projects; 'older' has an older timestamp.
    older_dir = projects_dir / "older"
    older_dir.mkdir()
    _write_state(older_dir, slug="older")

    newer_dir = projects_dir / "newer"
    newer_dir.mkdir()
    _write_state(newer_dir, slug="newer")

    _write_registry(projects_dir, [
        {**_active_project("newer"), "path": "projects/newer", "last_run_at": "2026-04-22T12:00:00Z"},
        {**_active_project("older"), "path": "projects/older", "last_run_at": "2026-04-22T10:00:00Z"},
    ])

    bridge = _make_bridge()
    board = _make_board()

    with (
        patch("agent.skills.projects.work_loop._repo_root", return_value=fake_repo),
        patch("agent.skills.projects.work_loop._git_diff_head", return_value=""),
        patch("agent.skills.projects.work_loop._has_tests", return_value=False),
        patch("agent.skills.projects.work_loop._git"),
    ):
        result = await run_project_work(bridge, None, board)

    assert result.slug == "older"
    assert result.status == "done"


# ---------------------------------------------------------------------------
# test_path_traversal_rejected
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_path_traversal_rejected(fake_repo: Path):
    """A crafted path like '../../etc' in registry must be refused."""
    projects_dir = fake_repo / "projects"
    _write_registry(projects_dir, [
        {
            "slug": "evil",
            "description": "attack",
            "path": "../../../../etc",   # traversal attempt
            "status": "active",
            "soft_daily_usd_cap": 0.50,
        }
    ])

    bridge = _make_bridge()
    bridge_notify_calls = []
    async def _capture_notify(text: str):
        bridge_notify_calls.append(text)
    bridge.notify = _capture_notify

    board = _make_board(enabled=True)

    with patch("agent.skills.projects.work_loop._repo_root", return_value=fake_repo):
        result = await run_project_work(bridge, None, board)

    assert result.status == "path_traversal"
    # A warning must have been pushed to Telegram.
    assert any("traversal" in t.lower() or "⚠️" in t for t in bridge_notify_calls)


# ---------------------------------------------------------------------------
# test_proactive_notify_called_at_each_lifecycle
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_proactive_notify_called_at_each_lifecycle(fake_repo: Path, project_dir: Path):
    """Bridge.notify must be called at start AND done (success path)."""
    _write_registry(
        fake_repo / "projects",
        [{**_active_project("tg-digest"), "path": "projects/tg-digest"}],
    )

    bridge = _make_bridge()
    board = _make_board()

    with (
        patch("agent.skills.projects.work_loop._repo_root", return_value=fake_repo),
        patch("agent.skills.projects.work_loop._git_diff_head", return_value=""),
        patch("agent.skills.projects.work_loop._has_tests", return_value=False),
        patch("agent.skills.projects.work_loop._git"),
    ):
        result = await run_project_work(bridge, None, board)

    assert result.status == "done"
    notify_calls = [c.args[0] for c in bridge.notify.call_args_list]
    # Must include a "starting" notification and a "done" notification.
    assert any("🤖" in t and "tg-digest" in t for t in notify_calls), f"No start notify in {notify_calls}"
    assert any("✅" in t and "tg-digest" in t for t in notify_calls), f"No done notify in {notify_calls}"


@pytest.mark.asyncio
async def test_proactive_notify_on_blocked(fake_repo: Path, project_dir: Path):
    """Bridge.notify must push a blocked notification when Claude returns blocked_reason."""
    _write_registry(
        fake_repo / "projects",
        [{**_active_project("tg-digest"), "path": "projects/tg-digest"}],
    )

    blocked_response = json.dumps({
        "action_taken": "attempted but cannot proceed",
        "files_modified": [],
        "tests_run": False,
        "commit_sha": None,
        "next_step_proposal": None,
        "blocked_reason": "Missing dependency: libmagic",
    })
    bridge = _make_bridge(response_content=blocked_response)
    board = _make_board()

    with (
        patch("agent.skills.projects.work_loop._repo_root", return_value=fake_repo),
        patch("agent.skills.projects.work_loop._git_diff_head", return_value=""),
        patch("agent.skills.projects.work_loop._has_tests", return_value=False),
        patch("agent.skills.projects.work_loop._git"),
    ):
        result = await run_project_work(bridge, None, board)

    assert result.status == "blocked"
    notify_calls = [c.args[0] for c in bridge.notify.call_args_list]
    assert any("🚧" in t for t in notify_calls), f"No blocked notify in {notify_calls}"
    assert any("tg-digest" in t for t in notify_calls)


# ---------------------------------------------------------------------------
# test_diff_verified_before_commit
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_diff_verified_before_commit(fake_repo: Path, project_dir: Path):
    """verify_diff is called when there is a non-empty diff."""
    _write_registry(
        fake_repo / "projects",
        [{**_active_project("tg-digest"), "path": "projects/tg-digest"}],
    )

    bridge = _make_bridge()
    board = _make_board()

    from agent.skills.verifiers.models import VerifyResult

    fake_diff = "diff --git a/src/main.py b/src/main.py\n+++ b/src/main.py\n+print('hello')\n"

    with (
        patch("agent.skills.projects.work_loop._repo_root", return_value=fake_repo),
        patch("agent.skills.projects.work_loop._git_diff_head", return_value=fake_diff),
        patch("agent.skills.projects.work_loop._has_tests", return_value=False),
        patch("agent.skills.projects.work_loop._git"),
        patch(
            "agent.skills.projects.work_loop.verify_diff",
            new=AsyncMock(return_value=VerifyResult(
                passed=True,
                summary="verify_diff passed",
                details={},
                severity="info",
            )),
        ) as mock_verify,
    ):
        result = await run_project_work(bridge, None, board)

    mock_verify.assert_called_once()
    assert result.status == "done"


@pytest.mark.asyncio
async def test_diff_verify_failure_stashes_and_blocks(fake_repo: Path, project_dir: Path):
    """If verify_diff fails, changes are stashed and project is marked blocked."""
    _write_registry(
        fake_repo / "projects",
        [{**_active_project("tg-digest"), "path": "projects/tg-digest"}],
    )

    bridge = _make_bridge()
    board = _make_board()

    from agent.skills.verifiers.models import VerifyResult

    fake_diff = "diff --git a/bad.py b/bad.py\n+++ b/bad.py\n+AKIA1234567890ABCDEF\n"
    git_calls = []

    def _fake_git(args: list, *, cwd: Path, check: bool = True):
        git_calls.append(args)
        return MagicMock(returncode=0, stdout="", stderr="")

    with (
        patch("agent.skills.projects.work_loop._repo_root", return_value=fake_repo),
        patch("agent.skills.projects.work_loop._git_diff_head", return_value=fake_diff),
        patch("agent.skills.projects.work_loop._has_tests", return_value=False),
        patch("agent.skills.projects.work_loop._git", side_effect=_fake_git),
        patch(
            "agent.skills.projects.work_loop.verify_diff",
            new=AsyncMock(return_value=VerifyResult(
                passed=False,
                summary="SECRET detected: AWS access key",
                details={},
                severity="error",
            )),
        ),
    ):
        result = await run_project_work(bridge, None, board)

    assert result.status == "blocked"
    # A git stash push must have been issued.
    assert any("stash" in " ".join(args) for args in git_calls)


# ---------------------------------------------------------------------------
# test_blocked_state_persists_to_agent_state_json
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_blocked_state_persists_to_agent_state_json(fake_repo: Path, project_dir: Path):
    """When verify_diff fails, .agent-state.json status must be set to 'blocked'."""
    _write_registry(
        fake_repo / "projects",
        [{**_active_project("tg-digest"), "path": "projects/tg-digest"}],
    )

    bridge = _make_bridge()
    board = _make_board()

    from agent.skills.verifiers.models import VerifyResult

    fake_diff = "diff --git a/a.py b/a.py\n+secret=abc\n"

    with (
        patch("agent.skills.projects.work_loop._repo_root", return_value=fake_repo),
        patch("agent.skills.projects.work_loop._git_diff_head", return_value=fake_diff),
        patch("agent.skills.projects.work_loop._has_tests", return_value=False),
        patch("agent.skills.projects.work_loop._git"),
        patch(
            "agent.skills.projects.work_loop.verify_diff",
            new=AsyncMock(return_value=VerifyResult(
                passed=False,
                summary="FATAL: protected file touched",
                details={},
                severity="fatal",
            )),
        ),
    ):
        result = await run_project_work(bridge, None, board)

    assert result.status == "blocked"
    state = json.loads((project_dir / ".agent-state.json").read_text())
    assert state["status"] == "blocked"


# ---------------------------------------------------------------------------
# test_l4_archive_per_turn
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_l4_archive_per_turn(fake_repo: Path, project_dir: Path):
    """Every work unit archives the user-prompt + Claude-response to L4 memory."""
    _write_registry(
        fake_repo / "projects",
        [{**_active_project("tg-digest"), "path": "projects/tg-digest"}],
    )

    bridge = _make_bridge()
    board = _make_board()

    put_calls = []

    class FakeStore:
        def put(self, *, layer, trust, key, content, source, tags):
            put_calls.append({"key": key, "tags": tags, "content": content})

    with (
        patch("agent.skills.projects.work_loop._repo_root", return_value=fake_repo),
        patch("agent.skills.projects.work_loop._git_diff_head", return_value=""),
        patch("agent.skills.projects.work_loop._has_tests", return_value=False),
        patch("agent.skills.projects.work_loop._git"),
    ):
        result = await run_project_work(bridge, FakeStore(), board)

    assert result.status == "done"
    # Must have written at least a user entry and an assistant entry.
    user_entries = [c for c in put_calls if "role:user" in c["tags"]]
    asst_entries = [c for c in put_calls if "role:assistant" in c["tags"]]
    assert user_entries, "No L4 user entry written"
    assert asst_entries, "No L4 assistant entry written"
    # Entries must be tagged with the project slug.
    assert all("project:tg-digest" in c["tags"] for c in put_calls)


# ---------------------------------------------------------------------------
# test_path_traversal_assert_safe_path unit tests
# ---------------------------------------------------------------------------


def test_assert_safe_path_valid(tmp_path: Path):
    """A path inside projects/<slug> passes the guard."""
    (tmp_path / ".git").mkdir()
    (tmp_path / "projects").mkdir()
    (tmp_path / "projects" / "tg-digest").mkdir()
    project_dir = tmp_path / "projects" / "tg-digest"
    # Should not raise.
    _assert_safe_path(project_dir, tmp_path, "tg-digest")


def test_assert_safe_path_rejects_traversal(tmp_path: Path):
    """A path that escapes projects/ raises ValueError."""
    (tmp_path / ".git").mkdir()
    (tmp_path / "projects").mkdir()
    # Simulate a registry path that resolves to /etc or similar.
    evil_path = tmp_path / "projects" / ".." / ".." / "etc"
    with pytest.raises(ValueError, match="PATH TRAVERSAL"):
        _assert_safe_path(evil_path, tmp_path, "evil")


def test_assert_safe_path_rejects_nested_slug(tmp_path: Path):
    """A path like projects/tg-digest/subdir should also fail — only one level deep allowed."""
    (tmp_path / ".git").mkdir()
    (tmp_path / "projects").mkdir()
    (tmp_path / "projects" / "tg-digest").mkdir()
    (tmp_path / "projects" / "tg-digest" / "subdir").mkdir()
    nested = tmp_path / "projects" / "tg-digest" / "subdir"
    with pytest.raises(ValueError, match="PATH TRAVERSAL"):
        _assert_safe_path(nested, tmp_path, "tg-digest/subdir")


# ---------------------------------------------------------------------------
# Paused project is skipped
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_paused_project_is_skipped(fake_repo: Path, project_dir: Path):
    """A project with status='paused' in .agent-state.json must be skipped."""
    _write_state(project_dir, status="paused")
    _write_registry(
        fake_repo / "projects",
        [{**_active_project("tg-digest"), "path": "projects/tg-digest"}],
    )

    bridge = _make_bridge()
    board = _make_board()

    with patch("agent.skills.projects.work_loop._repo_root", return_value=fake_repo):
        result = await run_project_work(bridge, None, board)

    assert result.status == "skipped"
    bridge.complete.assert_not_called()
