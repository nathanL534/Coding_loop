"""Tests for thesis.md loading behavior in the planner."""
from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from agent.memory.store import MemoryStore
from agent.skills.research.planner import plan_next_experiment, ExperimentPlan


@pytest.fixture
def store(tmp_path: Path) -> MemoryStore:
    s = MemoryStore(tmp_path / "thesis_test.db")
    yield s
    s.close()


def _make_bridge(json_payload: dict | None = None) -> MagicMock:
    bc = MagicMock()
    content = json.dumps(json_payload) if json_payload is not None else ""
    result = MagicMock()
    result.content = content
    result.cost_usd = 0.05
    bc.complete = AsyncMock(return_value=result)
    return bc


def _make_board() -> MagicMock:
    board = MagicMock()
    board.list_open = AsyncMock(return_value=[])
    board.create = AsyncMock(return_value="issue-1")
    return board


_VALID_PLAN = {
    "name": "test-small-transformers",
    "hypothesis": "Small transformers with 1M parameters can be trained on toy datasets",
    "model_arch": "transformer-decoder 1M",
    "dataset": "TinyShakespeare",
    "hyperparams": {"lr": 1e-3, "batch_size": 64, "epochs": 5},
    "expected_runtime_minutes": 10,
    "expected_cost_usd": 0.10,
    "success_metric": "val_loss < 2.0",
    "abort_criteria": "loss diverges in first 100 steps",
}


# ---- missing thesis.md ----

async def test_missing_thesis_returns_none(store: MemoryStore, tmp_path: Path) -> None:
    bc = _make_bridge(_VALID_PLAN)
    board = _make_board()

    result = await plan_next_experiment(
        bc, store, board,
        thesis_doc_path=tmp_path / "thesis.md",  # does not exist
    )

    assert result is None
    bc.complete.assert_not_awaited()


async def test_missing_thesis_logs_warning(store: MemoryStore, tmp_path: Path, caplog) -> None:
    import logging
    bc = _make_bridge(_VALID_PLAN)
    board = _make_board()

    with caplog.at_level(logging.WARNING, logger="agent.skills.research.planner"):
        await plan_next_experiment(
            bc, store, board,
            thesis_doc_path=tmp_path / "thesis.md",
        )

    assert any("not found" in r.message.lower() or "thesis" in r.message.lower() for r in caplog.records)


# ---- empty thesis.md ----

async def test_empty_thesis_returns_none(store: MemoryStore, tmp_path: Path) -> None:
    thesis = tmp_path / "thesis.md"
    thesis.write_text("")  # empty file

    bc = _make_bridge(_VALID_PLAN)
    board = _make_board()

    result = await plan_next_experiment(bc, store, board, thesis_doc_path=thesis)
    assert result is None
    bc.complete.assert_not_awaited()


# ---- valid thesis.md ----

async def test_valid_thesis_calls_bridge(store: MemoryStore, tmp_path: Path) -> None:
    thesis = tmp_path / "thesis.md"
    thesis.write_text(
        "# Thesis\n\n"
        "## Research question\n"
        "Test that small transformers exist.\n\n"
        "## Success criteria\n"
        "Train a 1M param model without NaN loss.\n\n"
        "## Hard constraints\n"
        "max $/run: $1, max runtime: 15 min\n"
    )

    bc = _make_bridge(_VALID_PLAN)
    board = _make_board()

    result = await plan_next_experiment(bc, store, board, thesis_doc_path=thesis)

    assert result is not None
    bc.complete.assert_awaited_once()


async def test_valid_thesis_question_in_prompt(store: MemoryStore, tmp_path: Path) -> None:
    """The thesis research question should appear verbatim in the prompt."""
    research_q = "Test that small transformers with 1M params can learn TinyShakespeare."
    thesis = tmp_path / "thesis.md"
    thesis.write_text(
        "# Thesis\n\n"
        f"## Research question\n{research_q}\n\n"
        "## Hard constraints\nmax $/run: $5\n"
    )

    bc = _make_bridge(_VALID_PLAN)
    board = _make_board()

    await plan_next_experiment(bc, store, board, thesis_doc_path=thesis)

    # The exact research question text should be in the prompt.
    call_kwargs = bc.complete.call_args.kwargs
    prompt = call_kwargs["prompt"]
    assert research_q in prompt


async def test_valid_thesis_returns_experiment_plan(store: MemoryStore, tmp_path: Path) -> None:
    thesis = tmp_path / "thesis.md"
    thesis.write_text("# T\n\n## Research question\nDo small transformers exist?\n")

    bc = _make_bridge(_VALID_PLAN)
    board = _make_board()

    result = await plan_next_experiment(bc, store, board, thesis_doc_path=thesis)
    assert isinstance(result, ExperimentPlan)
    assert result.name == "test-small-transformers"
    assert result.expected_cost_usd == 0.10
