"""Cloud GPU dispatch skill — Modal-backed, budget-capped.

Public API:
    dispatch_modal_job  — submit a function to Modal's GPU fleet
    dispatch_training   — router: prefer="local" → MLX, prefer="modal" → Modal
    JobResult           — dataclass returned on success
    JobError            — raised on job failure or timeout
    BudgetExceeded      — raised when spend would exceed daily/monthly cap
    CloudBudgetTracker  — manages the spend state file
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

from .budget_tracker import BudgetExceeded, CloudBudgetTracker
from .modal_client import JobError, JobResult, dispatch_modal_job

if TYPE_CHECKING:
    from ..local_gpu.mac_health import MacHealthMonitor

__all__ = [
    "dispatch_modal_job",
    "dispatch_training",
    "JobResult",
    "JobError",
    "BudgetExceeded",
    "CloudBudgetTracker",
]


async def dispatch_training(
    *,
    prefer: str = "local",
    fallback_to_modal: bool = False,
    # Local-GPU kwargs
    train_script_path: str | None = None,
    script_args: list[str] | None = None,
    run_dir: str | None = None,
    monitor: "MacHealthMonitor | None" = None,
    notify_fn: Any | None = None,
    # Modal kwargs (only used when prefer="modal" or fallback_to_modal=True)
    app_name: str | None = None,
    function_name: str | None = None,
    modal_args: list[Any] | None = None,
    modal_kwargs: dict[str, Any] | None = None,
    gpu_type: str = "A100",
    timeout_s: int = 3600,
    budget_tracker: CloudBudgetTracker | None = None,
) -> "JobResult | Any":
    """Route a training job to the local MLX runner or Modal cloud.

    Args:
        prefer:           "local" → try MLX first; "modal" → go straight to Modal.
        fallback_to_modal: If True and prefer="local" but MLX is unavailable,
                           fall back to Modal silently. If False, raise.
        train_script_path: Path to training script (local mode).
        script_args:      CLI args for the training script (local mode).
        run_dir:          Working directory for logs + health.json (local mode).
        monitor:          MacHealthMonitor instance (local mode). Created if None.
        notify_fn:        Async callable for Telegram alerts (local mode).
        app_name:         Modal app name (modal mode).
        function_name:    Modal function name (modal mode).
        modal_args:       Positional args for Modal function.
        modal_kwargs:     Keyword args for Modal function.
        gpu_type:         Modal GPU type (modal mode).
        timeout_s:        Timeout in seconds (modal mode).
        budget_tracker:   Required for modal mode.

    Returns:
        JobResult from either local_gpu or cloud_gpu (both have the same shape).

    Raises:
        LocalGpuUnavailable: if prefer="local", fallback_to_modal=False, and MLX absent.
        ValueError:          if required kwargs are missing for the chosen backend.
    """
    if prefer == "local":
        from ..local_gpu.mlx_runner import LocalGpuUnavailable, run_local_training
        from ..local_gpu.mac_health import MacHealthMonitor as _Monitor

        if train_script_path is None or run_dir is None:
            raise ValueError("prefer='local' requires train_script_path and run_dir")

        actual_monitor = monitor if monitor is not None else _Monitor()

        try:
            return await run_local_training(
                train_script_path=train_script_path,
                args=script_args,
                run_dir=run_dir,
                monitor=actual_monitor,
                notify_fn=notify_fn,
            )
        except LocalGpuUnavailable:
            if fallback_to_modal:
                import logging
                logging.getLogger("agent.skills.cloud_gpu").warning(
                    "MLX unavailable — falling back to Modal"
                )
                # fall through to modal dispatch below
            else:
                raise

    # Modal dispatch
    if app_name is None or function_name is None or budget_tracker is None:
        raise ValueError(
            "Modal dispatch requires app_name, function_name, and budget_tracker"
        )

    return await dispatch_modal_job(
        app_name=app_name,
        function_name=function_name,
        args=modal_args,
        kwargs=modal_kwargs,
        gpu_type=gpu_type,
        timeout_s=timeout_s,
        budget_tracker=budget_tracker,
    )
