"""Modal cloud-GPU dispatch wrapper.

Dispatches functions to Modal's cloud GPU fleet with pre/post budget accounting.
Does NOT import `modal` at module level — imported lazily so tests can run
without the modal package installed (tests mock the module via sys.modules).

Usage:
    result = await dispatch_modal_job(
        app_name="my-training-app",
        function_name="train",
        args=[],
        kwargs={"config": {...}},
        gpu_type="A100",
        timeout_s=3600,
        budget_tracker=tracker,
    )

Environment variables required for real Modal calls:
    MODAL_TOKEN_ID     — from `modal token new` or Modal dashboard
    MODAL_TOKEN_SECRET — from `modal token new` or Modal dashboard
"""
from __future__ import annotations

import asyncio
import importlib
import logging
import time
from dataclasses import dataclass, field
from typing import Any

from .budget_tracker import BudgetExceeded, CloudBudgetTracker
from .cost_estimator import estimate_cost

log = logging.getLogger("agent.skills.cloud_gpu")

# Maximum lines of logs kept in memory from a remote job.
_LOG_TAIL_LINES = 200


# ─── Result / error types ─────────────────────────────────────────────────


@dataclass
class JobResult:
    success: bool
    return_value: Any
    cost_usd: float
    wall_seconds: int
    logs_tail: str
    error: str | None = None


class JobError(Exception):
    """Raised when a Modal job fails, times out, or cannot be submitted."""

    def __init__(self, message: str, result: JobResult | None = None) -> None:
        super().__init__(message)
        self.result = result


# ─── Modal dispatch ───────────────────────────────────────────────────────


def _import_modal() -> Any:
    """Lazy import of modal so the rest of the package loads without it."""
    try:
        return importlib.import_module("modal")
    except ImportError as exc:
        raise ImportError(
            "modal package not installed. Run: uv add modal>=0.62"
        ) from exc


async def dispatch_modal_job(
    *,
    app_name: str,
    function_name: str,
    args: list[Any] | None = None,
    kwargs: dict[str, Any] | None = None,
    gpu_type: str = "A100",
    timeout_s: int = 3600,
    budget_tracker: CloudBudgetTracker,
) -> JobResult:
    """Dispatch a function to Modal and wait for the result.

    Protocol:
      1. Estimate cost and reserve from budget_tracker.
      2. Submit to Modal.
      3. Await result; capture logs.
      4. Settle with actual cost.
      5. On any error/timeout: settle with actual=0.0, raise JobError.

    Args:
        app_name:       Name of the Modal App (used to look up the function stub).
        function_name:  Name of the @app.function to call.
        args:           Positional args for the remote function (default: []).
        kwargs:         Keyword args for the remote function (default: {}).
        gpu_type:       GPU type string (e.g. "A100", "H100", "H200").
        timeout_s:      Wall-clock timeout in seconds (default: 1 hour).
        budget_tracker: CloudBudgetTracker instance — required.

    Returns:
        JobResult on success.

    Raises:
        BudgetExceeded: if the estimated cost would exceed daily/monthly caps.
        JobError:       if the job fails, times out, or cannot be submitted.
    """
    args = args or []
    kwargs = kwargs or {}

    # Step 1: estimate cost and reserve.
    estimate = estimate_cost(gpu_type, timeout_s)
    reservation_id = await budget_tracker.reserve(estimate.cost_usd)
    log.info(
        "modal dispatch: app=%s fn=%s gpu=%s estimated=$%.4f reservation=%s",
        app_name, function_name, gpu_type, estimate.cost_usd, reservation_id,
    )

    start_ts = time.monotonic()
    logs_lines: list[str] = []

    try:
        modal = _import_modal()

        # Look up the deployed function by app + function name.
        # modal.Function.lookup returns a handle to a remotely-defined function.
        remote_fn = modal.Function.lookup(app_name, function_name)

        # Spawn the call (non-blocking) and get a FunctionCall handle.
        call = remote_fn.spawn(*args, **kwargs)

        # Stream stdout/stderr from the remote container.
        # modal.FunctionCall.get_call_graph / .get() is async-compatible via
        # asyncio.to_thread since Modal's SDK uses sync iterators internally.
        async def _tail_logs() -> None:
            try:
                # modal supports async iteration on call.get_logs() in >=0.62
                # If the version doesn't support it, we skip log streaming.
                if hasattr(call, "get_logs"):
                    async for entry in call.get_logs():
                        msg = getattr(entry, "message", str(entry))
                        logs_lines.append(msg)
                        if len(logs_lines) > _LOG_TAIL_LINES:
                            logs_lines.pop(0)
            except Exception as e:  # noqa: BLE001
                log.debug("log streaming skipped: %s", e)

        # Run log tailing concurrently with waiting for the result.
        log_task = asyncio.create_task(_tail_logs())

        try:
            # call.get() blocks until the remote function returns.
            # We wrap in asyncio.to_thread + asyncio.wait_for for timeout.
            return_value = await asyncio.wait_for(
                asyncio.to_thread(call.get),
                timeout=timeout_s,
            )
        except asyncio.TimeoutError:
            log_task.cancel()
            await asyncio.gather(log_task, return_exceptions=True)
            wall = int(time.monotonic() - start_ts)
            await budget_tracker.settle(reservation_id, actual_usd=0.0)
            result = JobResult(
                success=False,
                return_value=None,
                cost_usd=0.0,
                wall_seconds=wall,
                logs_tail="\n".join(logs_lines[-50:]),
                error=f"Modal job timed out after {timeout_s}s",
            )
            raise JobError(f"Modal job timed out after {timeout_s}s", result=result)

        log_task.cancel()
        await asyncio.gather(log_task, return_exceptions=True)

    except (JobError, BudgetExceeded):
        raise
    except Exception as exc:
        wall = int(time.monotonic() - start_ts)
        await budget_tracker.settle(reservation_id, actual_usd=0.0)
        result = JobResult(
            success=False,
            return_value=None,
            cost_usd=0.0,
            wall_seconds=wall,
            logs_tail="\n".join(logs_lines[-50:]),
            error=str(exc),
        )
        raise JobError(f"Modal job failed: {exc}", result=result) from exc

    # Success path — compute actual cost from real wall time.
    wall = int(time.monotonic() - start_ts)
    actual_estimate = estimate_cost(gpu_type, wall)
    actual_cost = actual_estimate.cost_usd

    await budget_tracker.settle(reservation_id, actual_usd=actual_cost)

    log.info(
        "modal job done: wall=%ds actual=$%.4f app=%s fn=%s",
        wall, actual_cost, app_name, function_name,
    )

    return JobResult(
        success=True,
        return_value=return_value,
        cost_usd=actual_cost,
        wall_seconds=wall,
        logs_tail="\n".join(logs_lines[-_LOG_TAIL_LINES:]),
        error=None,
    )
