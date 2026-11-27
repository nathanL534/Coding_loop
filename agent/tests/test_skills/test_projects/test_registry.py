"""Tests for registry loading and helpers."""
from __future__ import annotations

import json
import pytest
from pathlib import Path
from unittest.mock import patch, MagicMock

from agent.skills.projects.work_loop import (
    _load_registry,
    _pick_project,
    _save_registry,
)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def tmp_repo(tmp_path: Path) -> Path:
    """Create a minimal fake repo root with projects/ dir."""
    (tmp_path / ".git").mkdir()
    (tmp_path / "projects").mkdir()
    return tmp_path


# ---------------------------------------------------------------------------
# Registry CRUD
# ---------------------------------------------------------------------------


def test_load_registry_missing_file_returns_empty(tmp_repo: Path):
    """Missing registry.json → empty default, no crash."""
    result = _load_registry(tmp_repo)
    assert result["version"] == 1
    assert result["projects"] == []


def test_load_registry_bad_json_returns_empty(tmp_repo: Path):
    """Corrupt JSON → empty default, no crash."""
    (tmp_repo / "projects" / "registry.json").write_text("{bad json")
    result = _load_registry(tmp_repo)
    assert result["projects"] == []


def test_load_registry_happy_path(tmp_repo: Path):
    data = {
        "version": 1,
        "projects": [
            {
                "slug": "tg-digest",
                "status": "active",
                "description": "Weekly digest",
                "path": "projects/tg-digest",
                "soft_daily_usd_cap": 0.50,
            }
        ],
    }
    (tmp_repo / "projects" / "registry.json").write_text(json.dumps(data))
    result = _load_registry(tmp_repo)
    assert len(result["projects"]) == 1
    assert result["projects"][0]["slug"] == "tg-digest"


def test_save_and_reload_registry(tmp_repo: Path):
    """Save then load round-trips correctly."""
    data = {"version": 1, "projects": [{"slug": "foo", "status": "active"}]}
    _save_registry(tmp_repo, data)
    loaded = _load_registry(tmp_repo)
    assert loaded["projects"][0]["slug"] == "foo"


# ---------------------------------------------------------------------------
# _pick_project
# ---------------------------------------------------------------------------


def test_pick_project_returns_none_when_no_active():
    registry = {"version": 1, "projects": [{"slug": "x", "status": "paused"}]}
    assert _pick_project(registry, None) is None


def test_pick_project_picks_oldest_last_run_at():
    """Round-robin: picks the project with the oldest (smallest) last_run_at."""
    registry = {
        "version": 1,
        "projects": [
            {"slug": "b", "status": "active", "last_run_at": "2026-04-22T12:00:00Z"},
            {"slug": "a", "status": "active", "last_run_at": "2026-04-22T10:00:00Z"},
            {"slug": "c", "status": "active", "last_run_at": "2026-04-22T14:00:00Z"},
        ],
    }
    picked = _pick_project(registry, None)
    assert picked is not None
    assert picked["slug"] == "a"


def test_pick_project_null_last_run_at_is_oldest():
    """None last_run_at (never run) is treated as oldest and picked first."""
    registry = {
        "version": 1,
        "projects": [
            {"slug": "ran", "status": "active", "last_run_at": "2026-04-22T10:00:00Z"},
            {"slug": "never", "status": "active", "last_run_at": None},
        ],
    }
    picked = _pick_project(registry, None)
    assert picked is not None
    assert picked["slug"] == "never"


def test_pick_project_by_slug(tmp_repo: Path):
    registry = {
        "version": 1,
        "projects": [
            {"slug": "tg-digest", "status": "active"},
            {"slug": "other", "status": "active"},
        ],
    }
    picked = _pick_project(registry, "tg-digest")
    assert picked is not None
    assert picked["slug"] == "tg-digest"


def test_pick_project_by_slug_not_found():
    registry = {"version": 1, "projects": [{"slug": "x", "status": "active"}]}
    assert _pick_project(registry, "nonexistent") is None
