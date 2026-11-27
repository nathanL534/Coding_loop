"""Tests for dispatch_modal_job — Modal SDK is fully mocked.

No real Modal calls are made. We inject a fake `modal` module via sys.modules
before importing the client, then verify the budget tracker protocol is
followed: reserve before submit, settle after success or error.
"""
from __future__ import annotations

import asyncio
import sys
import types
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from agent.skills.cloud_gpu.budget_tracker import BudgetExceeded, CloudBudgetTracker
from agent.skills.cloud_gpu.modal_client import JobError, JobResult, dispatch_modal_job


# ─── Helpers ──────────────────────────────────────────────────────────────


def make_tracker(tmp_path: Path, *, daily: float = 100.0) -> CloudBudgetTracker:
    return CloudBudgetTracker(
        daily_cap_usd=daily,
        monthly_cap_usd=1000.0,
        state_path=tmp_path / "budget.json",
    )


def _make_modal_mock(return_value: object = {"loss": 0.01}) -> MagicMock:
    """Return a mock `modal` module with a plausible Function.lookup chain."""
    call_mock = MagicMock()
    call_mock.get.return_value = return_value
    # No log streaming (simplify test by not providing get_logs).
    del call_mock.get_logs  # AttributeError → log streaming skipped gracefully

    fn_mock = MagicMock()
    fn_mock.spawn.return_value = call_mock

    modal_mod = MagicMock()
    modal_mod.Function.lookup.return_value = fn_mock

    return modal_mod


# ─── Success path ─────────────────────────────────────────────────────────


async def test_success_reserve_then_settle(tmp_path: Path) -> None:
    """reserve() is called before submit; settle() called with actual cost after."""
    tracker = make_tracker(tmp_path)
    modal_mock = _make_modal_mock(return_value=42)

    reserve_calls: list[float] = []
    settle_calls: list[tuple[str, float]] = []

    original_reserve = tracker.reserve
    original_settle = tracker.settle

    async def spy_reserve(est: float) -> str:
        reserve_calls.append(est)
        return await original_reserve(est)

    async def spy_settle(rid: str, actual_usd: float) -> None:
        settle_calls.append((rid, actual_usd))
        return await original_settle(rid, actual_usd=actual_usd)

    with patch.object(tracker, "reserve", side_effect=spy_reserve), \
         patch.object(tracker, "settle", side_effect=spy_settle), \
         patch("agent.skills.cloud_gpu.modal_client._import_modal", return_value=modal_mock):

        result = await dispatch_modal_job(
            app_name="test-app",
            function_name="train",
            args=[],
            kwargs={},
            gpu_type="A100",
            timeout_s=3600,
            budget_tracker=tracker,
        )

    assert result.success is True
    assert result.return_value == 42
    assert result.cost_usd >= 0
    assert result.error is None

    # Protocol: reserve was called ONCE before submit.
    assert len(reserve_calls) == 1
    # Settle was called ONCE after success.
    assert len(settle_calls) == 1
    rid_used, actual = settle_calls[0]
    assert actual >= 0.0


async def test_success_return_value_propagated(tmp_path: Path) -> None:
    tracker = make_tracker(tmp_path)
    expected_rv = {"loss": 0.0042, "perplexity": 7.2}
    modal_mock = _make_modal_mock(return_value=expected_rv)

    with patch("agent.skills.cloud_gpu.modal_client._import_modal", return_value=modal_mock):
        result = await dispatch_modal_job(
            app_name="myapp",
            function_name="run_epoch",
            budget_tracker=tracker,
        )

    assert result.return_value == expected_rv


# ─── Error path ───────────────────────────────────────────────────────────


async def test_job_failure_settles_at_zero(tmp_path: Path) -> None:
    """When Modal raises an exception, settle is called with actual_usd=0."""
    tracker = make_tracker(tmp_path)

    settle_calls: list[tuple[str, float]] = []
    original_settle = tracker.settle

    async def spy_settle(rid: str, actual_usd: float) -> None:
        settle_calls.append((rid, actual_usd))
        return await original_settle(rid, actual_usd=actual_usd)

    call_mock = MagicMock()
    call_mock.get.side_effect = RuntimeError("GPU OOM")
    del call_mock.get_logs

    fn_mock = MagicMock()
    fn_mock.spawn.return_value = call_mock

    modal_mock = MagicMock()
    modal_mock.Function.lookup.return_value = fn_mock

    with patch.object(tracker, "settle", side_effect=spy_settle), \
         patch("agent.skills.cloud_gpu.modal_client._import_modal", return_value=modal_mock):

        with pytest.raises(JobError) as exc_info:
            await dispatch_modal_job(
                app_name="fail-app",
                function_name="crash",
                budget_tracker=tracker,
            )

    err = exc_info.value
    assert err.result is not None
    assert err.result.success is False
    assert "OOM" in err.result.error

    # settle must have been called with actual=0.0.
    assert len(settle_calls) == 1
    _, actual = settle_calls[0]
    assert actual == pytest.approx(0.0)


async def test_timeout_raises_job_error_settle_at_zero(tmp_path: Path) -> None:
    """Timeout causes JobError; budget settled at actual=0 (no compute billed)."""
    tracker = make_tracker(tmp_path)

    settle_calls: list[tuple[str, float]] = []
    original_settle = tracker.settle

    async def spy_settle(rid: str, actual_usd: float) -> None:
        settle_calls.append((rid, actual_usd))
        return await original_settle(rid, actual_usd=actual_usd)

    # call.get() blocks forever (simulate via asyncio.sleep in thread).
    import threading

    def _sleep_forever() -> None:
        import time
        time.sleep(9999)

    call_mock = MagicMock()
    call_mock.get.side_effect = _sleep_forever
    del call_mock.get_logs

    fn_mock = MagicMock()
    fn_mock.spawn.return_value = call_mock

    modal_mock = MagicMock()
    modal_mock.Function.lookup.return_value = fn_mock

    with patch.object(tracker, "settle", side_effect=spy_settle), \
         patch("agent.skills.cloud_gpu.modal_client._import_modal", return_value=modal_mock):

        with pytest.raises(JobError) as exc_info:
            await dispatch_modal_job(
                app_name="timeout-app",
                function_name="slow_train",
                timeout_s=1,      # very short timeout for test speed
                budget_tracker=tracker,
            )

    err = exc_info.value
    assert err.result.success is False
    assert "timed out" in err.result.error.lower()

    # Budget settled at actual=0.
    assert len(settle_calls) == 1
    _, actual = settle_calls[0]
    assert actual == pytest.approx(0.0)


# ─── Budget exceeded before submit ────────────────────────────────────────


async def test_budget_exceeded_before_submit(tmp_path: Path) -> None:
    """BudgetExceeded must propagate without any Modal call being made."""
    tracker = make_tracker(tmp_path, daily=0.001)  # tiny cap

    modal_mock = _make_modal_mock()

    with patch("agent.skills.cloud_gpu.modal_client._import_modal", return_value=modal_mock):
        with pytest.raises(BudgetExceeded):
            await dispatch_modal_job(
                app_name="expensive",
                function_name="big_run",
                gpu_type="H200",
                timeout_s=3600,  # will estimate ~$4 >> $0.001 cap
                budget_tracker=tracker,
            )

    # Modal Function.lookup must NOT have been called.
    modal_mock.Function.lookup.assert_not_called()
