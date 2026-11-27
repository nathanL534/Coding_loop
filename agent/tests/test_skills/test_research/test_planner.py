"""Unit tests for the research planner skill."""
from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from agent.memory.store import MemoryStore
from agent.memory.hypotheses import HypothesisLog
from agent.skills.research.planner import (
    ExperimentPlan,
    plan_next_experiment,
    _extract_json,
    _validate_plan,
)


# ---- Fixtures ----

@pytest.fixture
def store(tmp_path: Path) -> MemoryStore:
    s = MemoryStore(tmp_path / "planner.db")
    yield s
    s.close()


@pytest.fixture
def thesis_path(tmp_path: Path) -> Path:
    p = tmp_path / "thesis.md"
    p.write_text(
        "# Research Thesis\n\n"
        "## Research question\n"
        "Does graded reward signal beat binary reward at 100M-300M parameter scale?\n\n"
        "## Success criteria\n"
        "5% validation-loss improvement on WikiText-103 at 100M parameters.\n\n"
        "## Out of scope\n"
        "Models > 300M parameters.\n\n"
        "## Hard constraints\n"
        "- max $/run: $5\n"
        "- max runtime/run: 4h\n"
    )
    return p


def _make_bridge(json_payload: dict | None = None, raises: Exception | None = None) -> MagicMock:
    """Build a mock BridgeClient whose complete() returns the given JSON payload."""
    bc = MagicMock()
    if raises is not None:
        bc.complete = AsyncMock(side_effect=raises)
    else:
        content = json.dumps(json_payload) if json_payload is not None else ""
        result = MagicMock()
        result.content = content
        result.cost_usd = 0.10
        bc.complete = AsyncMock(return_value=result)
    return bc


def _make_board(issues: list | None = None) -> MagicMock:
    board = MagicMock()
    board.list_open = AsyncMock(return_value=issues or [])
    board.create = AsyncMock(return_value="issue-1")
    return board


_VALID_PLAN = {
    "name": "exp-graded-reward-100m",
    "hypothesis": "Graded reward (5-level) reduces val loss vs binary reward at 100M params",
    "model_arch": "transformer-decoder 100M",
    "dataset": "WikiText-103",
    "hyperparams": {"lr": 3e-4, "batch_size": 32, "epochs": 3},
    "expected_runtime_minutes": 120,
    "expected_cost_usd": 2.50,
    "success_metric": "val_loss < 3.5 on WikiText-103",
    "abort_criteria": "val_loss not improving after 1 epoch",
}


# ---- _extract_json ----

def test_extract_json_plain() -> None:
    raw = json.dumps(_VALID_PLAN)
    result = _extract_json(raw)
    assert result is not None
    assert result["name"] == "exp-graded-reward-100m"


def test_extract_json_with_prose_before() -> None:
    content = "Sure, here is the plan:\n" + json.dumps(_VALID_PLAN)
    result = _extract_json(content)
    assert result is not None


def test_extract_json_invalid() -> None:
    assert _extract_json("not json at all") is None
    assert _extract_json("") is None


# ---- _validate_plan ----

def test_validate_plan_valid() -> None:
    plan = _validate_plan(_VALID_PLAN)
    assert plan is not None
    assert isinstance(plan, ExperimentPlan)
    assert plan.name == "exp-graded-reward-100m"
    assert plan.expected_cost_usd == 2.50


def test_validate_plan_missing_field() -> None:
    bad = dict(_VALID_PLAN)
    del bad["hypothesis"]
    assert _validate_plan(bad) is None


def test_validate_plan_wrong_type_coerced() -> None:
    # expected_runtime_minutes as string — should coerce to int.
    raw = dict(_VALID_PLAN)
    raw["expected_runtime_minutes"] = "90"
    plan = _validate_plan(raw)
    assert plan is not None
    assert plan.expected_runtime_minutes == 90


# ---- plan_next_experiment: missing thesis ----

async def test_planner_missing_thesis_returns_none(store: MemoryStore, tmp_path: Path) -> None:
    bc = _make_bridge(_VALID_PLAN)
    board = _make_board()
    result = await plan_next_experiment(
        bc, store, board, thesis_doc_path=tmp_path / "nonexistent.md"
    )
    assert result is None
    bc.complete.assert_not_called()


# ---- plan_next_experiment: valid JSON ----

async def test_planner_returns_experiment_plan(
    store: MemoryStore, thesis_path: Path
) -> None:
    bc = _make_bridge(_VALID_PLAN)
    board = _make_board()
    plan = await plan_next_experiment(bc, store, board, thesis_doc_path=thesis_path)
    assert plan is not None
    assert isinstance(plan, ExperimentPlan)
    assert plan.name == "exp-graded-reward-100m"
    bc.complete.assert_awaited_once()


# ---- plan_next_experiment: invalid JSON ----

async def test_planner_invalid_json_returns_none(
    store: MemoryStore, thesis_path: Path
) -> None:
    bc = _make_bridge()  # empty content → no JSON
    board = _make_board()
    result = await plan_next_experiment(bc, store, board, thesis_doc_path=thesis_path)
    assert result is None


# ---- cost cap enforcement ----

async def test_planner_cost_overrun_files_p1_issue(
    store: MemoryStore, thesis_path: Path
) -> None:
    expensive = dict(_VALID_PLAN)
    expensive["expected_cost_usd"] = 99.0  # way over cap
    bc = _make_bridge(expensive)
    board = _make_board()

    result = await plan_next_experiment(
        bc, store, board, thesis_doc_path=thesis_path, per_project_cap=5.0
    )
    assert result is None
    board.create.assert_awaited_once()
    # Verify the issue title mentions budget.
    call_args = board.create.call_args
    assert "budget" in call_args.args[0].lower() or "budget" in call_args.kwargs.get("source", "")


async def test_planner_runtime_overrun_files_p1_issue(
    store: MemoryStore, thesis_path: Path
) -> None:
    slow = dict(_VALID_PLAN)
    slow["expected_runtime_minutes"] = 9999  # over 8h cap
    bc = _make_bridge(slow)
    board = _make_board()

    result = await plan_next_experiment(
        bc, store, board, thesis_doc_path=thesis_path, max_run_minutes=480
    )
    assert result is None
    board.create.assert_awaited_once()


async def test_planner_within_cap_no_issue_filed(
    store: MemoryStore, thesis_path: Path
) -> None:
    bc = _make_bridge(_VALID_PLAN)
    board = _make_board()
    result = await plan_next_experiment(
        bc, store, board, thesis_doc_path=thesis_path,
        per_project_cap=5.0, max_run_minutes=480,
    )
    assert result is not None
    board.create.assert_not_awaited()


# ---- find_similar integration ----

async def test_planner_includes_prior_attempts_in_prompt(
    store: MemoryStore, thesis_path: Path
) -> None:
    """If hypotheses are stored for this project, they should appear in the prompt."""
    hyp_log = HypothesisLog(store)
    hyp_log.record_attempt(
        "Graded reward (5-level) reduces val loss vs binary reward at 100M params",
        thesis_path.parent.name,
        result="failure",
        notes="No improvement seen",
    )

    bc = _make_bridge(_VALID_PLAN)
    board = _make_board()
    await plan_next_experiment(bc, store, board, thesis_doc_path=thesis_path)

    # Check the prompt that was sent includes prior attempt mention.
    call_kwargs = bc.complete.call_args.kwargs
    prompt = call_kwargs["prompt"]
    assert "failure" in prompt.lower() or "previously attempted" in prompt.lower()


# ---- bridge failure ----

async def test_planner_bridge_failure_returns_none(
    store: MemoryStore, thesis_path: Path
) -> None:
    bc = _make_bridge(raises=RuntimeError("bridge down"))
    board = _make_board()
    result = await plan_next_experiment(bc, store, board, thesis_doc_path=thesis_path)
    assert result is None
