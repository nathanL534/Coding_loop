"""Unit tests for the research synthesizer skill."""
from __future__ import annotations

import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from agent.memory.store import Layer, MemoryStore, TrustLevel
from agent.skills.research.synthesizer import synthesize_recent_findings


# ---- Fixtures ----

@pytest.fixture
def store(tmp_path: Path) -> MemoryStore:
    s = MemoryStore(tmp_path / "synth.db")
    yield s
    s.close()


def _seed_l4(store: MemoryStore, slug: str, n: int = 5, days_ago: float = 1.0) -> None:
    """Insert n L4 entries for a project with the given age."""
    base_ts = time.time() - days_ago * 86_400
    for i in range(n):
        row_id = store.put(
            layer=Layer.L4,
            trust=TrustLevel.SYSTEM,
            key=f"project-{slug}-assistant-{int(base_ts) + i}",
            content=f"Experiment run {i}: val_loss=3.{4 + i}, accuracy=0.{70 + i}",
            source=f"project:{slug}:assistant",
            tags=(f"project:{slug}", "role:assistant"),
        )
        # Backdate created_ts so the synthesizer's since_days filter works correctly.
        store._conn.execute(
            "UPDATE memory SET created_ts=?, updated_ts=? WHERE id=?",
            (base_ts + i, base_ts + i, row_id),
        )


def _make_bridge(digest: str | None = "mock digest", raises: Exception | None = None) -> MagicMock:
    bc = MagicMock()
    if raises is not None:
        bc.complete = AsyncMock(side_effect=raises)
        bc.notify = AsyncMock()
    else:
        result = MagicMock()
        result.content = digest or ""
        result.cost_usd = 0.08
        bc.complete = AsyncMock(return_value=result)
        bc.notify = AsyncMock()
    return bc


def _make_board(issues: list | None = None) -> MagicMock:
    board = MagicMock()
    board.list_open = AsyncMock(return_value=issues or [])
    return board


_FULL_DIGEST = """\
*Research digest — own-model*

*3 most interesting findings*
1. Graded reward at 100M params reduced val_loss by 12% — strongest result so far.
2. Binary reward plateau observed after epoch 2 consistently across 3 runs.
3. Learning rate warmup to 1e-3 caused instability at 200M params.

*What's working*
- Graded reward with 5 levels is clearly superior to binary at 100M scale.
- Cosine LR schedule + warmup is stable.

*What's not*
- 200M+ params still unstable; need gradient clipping investigation.
- Dataset diversity below 5B tokens causes overfitting.

*Decision point for Nathan*
Should we proceed to 200M scale experiments with gradient clipping, or first \
run 3 more 100M ablations to confirm the graded reward finding?"""


# ---- digest length ----

async def test_digest_under_2000_chars(store: MemoryStore) -> None:
    _seed_l4(store, "own-model")
    bc = _make_bridge(_FULL_DIGEST)
    board = _make_board()
    result = await synthesize_recent_findings(bc, store, board, project_slug="own-model")
    assert result is not None
    assert len(result) <= 2000


async def test_digest_truncated_if_too_long(store: MemoryStore) -> None:
    long_digest = "x" * 3000
    bc = _make_bridge(long_digest)
    board = _make_board()
    _seed_l4(store, "proj")
    result = await synthesize_recent_findings(bc, store, board, project_slug="proj")
    assert result is not None
    assert len(result) <= 2000


# ---- required sections ----

async def test_digest_includes_3_findings_section(store: MemoryStore) -> None:
    bc = _make_bridge(_FULL_DIGEST)
    board = _make_board()
    _seed_l4(store, "own-model")
    result = await synthesize_recent_findings(bc, store, board, project_slug="own-model")
    assert result is not None
    # The mock returns our canned digest which has the 3 sections.
    assert "interesting findings" in result.lower() or "1." in result


async def test_digest_includes_decision_point(store: MemoryStore) -> None:
    bc = _make_bridge(_FULL_DIGEST)
    board = _make_board()
    _seed_l4(store, "own-model")
    result = await synthesize_recent_findings(bc, store, board, project_slug="own-model")
    assert result is not None
    lower = result.lower()
    assert "decision" in lower or "nathan" in lower or "?" in result


# ---- notify called ----

async def test_notify_called_on_success(store: MemoryStore) -> None:
    bc = _make_bridge(_FULL_DIGEST)
    board = _make_board()
    _seed_l4(store, "own-model")
    await synthesize_recent_findings(bc, store, board, project_slug="own-model")
    bc.notify.assert_awaited_once()
    # Verify notify received our digest.
    notified_text = bc.notify.call_args.args[0]
    assert len(notified_text) <= 2000


async def test_notify_not_called_on_bridge_failure(store: MemoryStore) -> None:
    bc = _make_bridge(raises=RuntimeError("bridge down"))
    board = _make_board()
    result = await synthesize_recent_findings(bc, store, board, project_slug="own-model")
    assert result is None
    bc.notify.assert_not_awaited()


# ---- no memory entries ----

async def test_empty_memory_still_calls_bridge(store: MemoryStore) -> None:
    """Synthesizer should still call bridge even with no memory entries."""
    bc = _make_bridge(_FULL_DIGEST)
    board = _make_board()
    # No L4 entries seeded.
    result = await synthesize_recent_findings(bc, store, board, project_slug="own-model")
    assert result is not None
    bc.complete.assert_awaited_once()


# ---- since_days filter ----

async def test_old_entries_excluded(store: MemoryStore) -> None:
    """Entries older than since_days should not appear in the prompt."""
    # Seed entries from 10 days ago.
    _seed_l4(store, "proj", days_ago=10.0)
    bc = _make_bridge(_FULL_DIGEST)
    board = _make_board()
    result = await synthesize_recent_findings(
        bc, store, board, project_slug="proj", since_days=7
    )
    # Bridge was still called (synthesizer doesn't abort on no entries).
    assert result is not None
    # Verify the prompt doesn't include old entries.
    call_kwargs = bc.complete.call_args.kwargs
    prompt = call_kwargs["prompt"]
    # With 0 in-window entries, prompt should show "no recent memory entries".
    assert "no recent memory entries" in prompt


async def test_recent_entries_included_in_prompt(store: MemoryStore) -> None:
    _seed_l4(store, "proj-fresh", days_ago=0.5)  # 12h ago — within 7 days
    bc = _make_bridge(_FULL_DIGEST)
    board = _make_board()
    await synthesize_recent_findings(bc, store, board, project_slug="proj-fresh", since_days=7)
    call_kwargs = bc.complete.call_args.kwargs
    prompt = call_kwargs["prompt"]
    assert "val_loss" in prompt


# ---- returns digest string ----

async def test_returns_digest_string_for_testing(store: MemoryStore) -> None:
    bc = _make_bridge(_FULL_DIGEST)
    board = _make_board()
    _seed_l4(store, "own-model")
    result = await synthesize_recent_findings(bc, store, board, project_slug="own-model")
    assert isinstance(result, str)
    assert result == _FULL_DIGEST


# ---- cost cap ----

async def test_cost_cap_passed_to_bridge(store: MemoryStore) -> None:
    bc = _make_bridge(_FULL_DIGEST)
    board = _make_board()
    _seed_l4(store, "proj")
    await synthesize_recent_findings(bc, store, board, project_slug="proj")
    call_kwargs = bc.complete.call_args.kwargs
    assert call_kwargs["cost_estimate_usd"] <= 0.30
