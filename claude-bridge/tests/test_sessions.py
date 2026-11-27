"""Tests for bridge.sessions.SessionStore.

All tests use a temp directory — never touches ~/.claude-bridge/.
"""
from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path

import pytest

from bridge.sessions import SessionStore


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _store(tmp_path: Path) -> SessionStore:
    return SessionStore(path=tmp_path / "sessions.json")


# ---------------------------------------------------------------------------
# Test 1: CRUD roundtrip
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_crud_roundtrip(tmp_path: Path) -> None:
    """set → get → touch → delete → get returns None."""
    store = _store(tmp_path)

    # Initially absent.
    assert await store.get("tg-123") is None

    # Set, then retrieve.
    await store.set("tg-123", "aaaaaaaa-0000-0000-0000-000000000001")
    assert await store.get("tg-123") == "aaaaaaaa-0000-0000-0000-000000000001"

    # Touch increments turns.
    await store.touch("tg-123")
    raw = json.loads((tmp_path / "sessions.json").read_text())
    assert raw["tg-123"]["turns"] == 1

    # Delete removes the entry.
    await store.delete("tg-123")
    assert await store.get("tg-123") is None


# ---------------------------------------------------------------------------
# Test 2: First-run — file missing → returns empty (no crash)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_first_run_missing_file(tmp_path: Path) -> None:
    """get() on a non-existent state file returns None without raising."""
    store = SessionStore(path=tmp_path / "nonexistent" / "sessions.json")
    result = await store.get("anything")
    assert result is None


@pytest.mark.asyncio
async def test_set_creates_file_and_parent_dirs(tmp_path: Path) -> None:
    """set() creates missing parent directories and writes the file."""
    state_file = tmp_path / "deep" / "nested" / "sessions.json"
    store = SessionStore(path=state_file)
    await store.set("tg-456", "bbbbbbbb-0000-0000-0000-000000000002")
    assert state_file.exists()
    assert await store.get("tg-456") == "bbbbbbbb-0000-0000-0000-000000000002"


# ---------------------------------------------------------------------------
# Test 3: Concurrent writes — final state is consistent
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_concurrent_writes_are_consistent(tmp_path: Path) -> None:
    """Two concurrent set() calls produce a consistent final state (both entries present)."""
    store = _store(tmp_path)

    # Fire both writes concurrently — asyncio.Lock serialises the actual writes.
    await asyncio.gather(
        store.set("task-a", "cccccccc-0000-0000-0000-000000000003"),
        store.set("task-b", "dddddddd-0000-0000-0000-000000000004"),
    )

    assert await store.get("task-a") == "cccccccc-0000-0000-0000-000000000003"
    assert await store.get("task-b") == "dddddddd-0000-0000-0000-000000000004"


@pytest.mark.asyncio
async def test_concurrent_set_same_key_last_write_wins(tmp_path: Path) -> None:
    """Multiple concurrent set()s for the same key leave exactly one entry."""
    store = _store(tmp_path)

    ids = [f"eeeeeeee-0000-0000-0000-{i:012d}" for i in range(5)]
    await asyncio.gather(*(store.set("shared-key", sid) for sid in ids))

    result = await store.get("shared-key")
    # One of the IDs must have won — exactly one entry.
    assert result in ids
    raw = json.loads((tmp_path / "sessions.json").read_text())
    assert len(raw) == 1


# ---------------------------------------------------------------------------
# Test 4: prune — deletes entries older than cutoff
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_prune_removes_old_entries(tmp_path: Path) -> None:
    """prune() removes entries whose last_used_at is older than max_age_days."""
    store = _store(tmp_path)

    # Write raw state directly to control timestamps.
    now = time.time()
    state = {
        "fresh-task": {
            "session_id": "fresh-sid",
            "created_at": now - 100,
            "last_used_at": now - 100,   # recent
            "turns": 1,
        },
        "stale-task": {
            "session_id": "stale-sid",
            "created_at": now - 9 * 86400,
            "last_used_at": now - 9 * 86400,  # 9 days old → should be pruned at 7d
            "turns": 2,
        },
    }
    (tmp_path / "sessions.json").write_text(json.dumps(state))

    removed = await store.prune(max_age_days=7)
    assert removed == 1

    # Fresh entry still there, stale one gone.
    assert await store.get("fresh-task") == "fresh-sid"
    assert await store.get("stale-task") is None


@pytest.mark.asyncio
async def test_prune_no_stale_entries_returns_zero(tmp_path: Path) -> None:
    """prune() on a store with no stale entries removes nothing."""
    store = _store(tmp_path)
    await store.set("active-task", "ffffffff-0000-0000-0000-000000000005")
    removed = await store.prune(max_age_days=7)
    assert removed == 0
    assert await store.get("active-task") == "ffffffff-0000-0000-0000-000000000005"


@pytest.mark.asyncio
async def test_prune_on_empty_store_returns_zero(tmp_path: Path) -> None:
    """prune() on a missing/empty state file returns 0 without error."""
    store = SessionStore(path=tmp_path / "empty.json")
    removed = await store.prune(max_age_days=7)
    assert removed == 0


# ---------------------------------------------------------------------------
# Test 5: corrupted file handled gracefully
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_corrupted_file_handled_gracefully(tmp_path: Path) -> None:
    """A corrupted JSON file logs a warning and falls back to an empty store."""
    state_file = tmp_path / "sessions.json"
    state_file.write_text("NOT VALID JSON {{{")

    store = SessionStore(path=state_file)
    result = await store.get("anything")
    assert result is None

    # set() should succeed and overwrite the corrupt file.
    await store.set("task-x", "00000000-0000-0000-0000-000000000099")
    assert await store.get("task-x") == "00000000-0000-0000-0000-000000000099"
