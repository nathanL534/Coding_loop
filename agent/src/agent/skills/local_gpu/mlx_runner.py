"""MLX local-GPU training runner for Apple Silicon Macs.

Spawns a training script as a subprocess, streams logs, and monitors
Mac thermal + memory health every 10 seconds. Aborts via SIGTERM/SIGKILL
if health thresholds are exceeded. Writes a full health timeline to
run_dir/health.json.

No MLX code is imported at module level — all MLX imports are lazy so
this module loads cleanly on non-Mac or non-Apple-Silicon hosts.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .mac_health import HealthSnapshot, MacHealthMonitor, ThermalState

log = logging.getLogger("agent.skills.local_gpu.mlx_runner")

# Thresholds (see LOCAL_GPU.md for rationale).
_POLL_INTERVAL_S = 10
_SERIOUS_GRACE_S = 30   # seconds of Serious thermal before abort
_MEM_LOW_GRACE_S = 30   # seconds of <5% free memory before abort
_MEM_CRITICAL_PCT = 5.0
_GPU_TEMP_ABORT_C = 95.0

# Pre-flight refusal thresholds — machine must pass before we start.
_PREFLIGHT_MIN_MEM_PCT = 15.0


class LocalGpuUnavailable(Exception):
    """Raised when MLX / Apple Silicon GPU is not available on this host."""


@dataclass
class JobResult:
    success: bool
    return_value: Any
    cost_usd: float  # always 0.0 for local runs
    wall_seconds: int
    logs_tail: str
    error: str | None = None


def _check_mlx_available() -> None:
    """Raise LocalGpuUnavailable if MLX or Metal is not present.

    MLX >=0.21 (Apple Silicon):
      mlx.core.default_device() returns Device(gpu, 0) when Metal is active.
    Older MLX releases had mlx.metal.is_available(); that submodule was removed.
    We use the device check which works across MLX versions.
    """
    try:
        import importlib
        mlx_core = importlib.import_module("mlx.core")
        device = mlx_core.default_device()
        # gpu device means Metal is available
        if mlx_core.Device(mlx_core.gpu) != device:
            raise LocalGpuUnavailable(
                "MLX is installed but Metal GPU is not active "
                "(requires Apple Silicon Mac)."
            )
    except ImportError as exc:
        raise LocalGpuUnavailable(
            f"mlx package not installed. Run: pip install mlx>=0.21 "
            f"(requires Apple Silicon). Detail: {exc}"
        ) from exc


def _thermal_order(state: ThermalState) -> int:
    return {"Nominal": 0, "Fair": 1, "Serious": 2, "Critical": 3}.get(state, 0)


async def run_local_training(
    *,
    train_script_path: str | Path,
    args: list[str] | None = None,
    run_dir: str | Path,
    monitor: MacHealthMonitor,
    notify_fn: Any | None = None,  # Optional async callable(str) for Telegram alerts
) -> JobResult:
    """Run a training script locally via MLX on Apple Silicon.

    Args:
        train_script_path: Path to the Python training script.
        args:              CLI arguments passed to the script.
        run_dir:           Working directory; logs + health.json written here.
        monitor:           MacHealthMonitor instance.
        notify_fn:         Optional async callable(text: str) for Telegram alerts.
                           Typically bridge_client.notify.

    Returns:
        JobResult with cost_usd=0.0 (local compute is free).

    Raises:
        LocalGpuUnavailable: if MLX or Metal GPU is not present.
    """
    _check_mlx_available()

    run_dir = Path(run_dir)
    run_dir.mkdir(parents=True, exist_ok=True)
    args = args or []

    log_path = run_dir / "train.log"
    health_path = run_dir / "health.json"
    health_timeline: list[dict] = []

    # ── Pre-flight health check ────────────────────────────────────────────
    preflight = await monitor.check()
    _record_health(health_timeline, preflight, event="preflight")
    _flush_health(health_path, health_timeline)

    if _thermal_order(preflight.thermal_state) > _thermal_order("Fair"):
        msg = (
            f"Pre-flight refused: thermal_state={preflight.thermal_state}. "
            f"Machine not healthy enough to start training. Run: {run_dir}"
        )
        log.warning(msg)
        return JobResult(
            success=False,
            return_value=None,
            cost_usd=0.0,
            wall_seconds=0,
            logs_tail="",
            error="preflight_thermal",
        )

    if (
        preflight.memory_free_pct is not None
        and preflight.memory_free_pct < _PREFLIGHT_MIN_MEM_PCT
    ):
        msg = (
            f"Pre-flight refused: memory_free={preflight.memory_free_pct:.1f}% "
            f"< {_PREFLIGHT_MIN_MEM_PCT}%. Run: {run_dir}"
        )
        log.warning(msg)
        return JobResult(
            success=False,
            return_value=None,
            cost_usd=0.0,
            wall_seconds=0,
            logs_tail="",
            error="preflight_memory",
        )

    # ── Spawn subprocess ───────────────────────────────────────────────────
    cmd = ["python", str(train_script_path)] + args
    log.info("spawning local training: %s", cmd)

    log_file = log_path.open("w", buffering=1)
    start_ts = time.monotonic()

    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        cwd=str(run_dir),
    )

    log_lines: list[str] = []
    abort_reason: str | None = None

    # ── Log streamer coroutine ─────────────────────────────────────────────
    async def _stream_logs() -> None:
        assert proc.stdout is not None
        async for raw_line in proc.stdout:
            line = raw_line.decode(errors="replace").rstrip()
            log_file.write(line + "\n")
            log_lines.append(line)
            if len(log_lines) > 500:
                log_lines.pop(0)

    # ── Health monitor coroutine ───────────────────────────────────────────
    async def _monitor_health() -> str | None:
        nonlocal abort_reason
        serious_since: float | None = None
        mem_low_since: float | None = None

        while True:
            await asyncio.sleep(_POLL_INTERVAL_S)
            if proc.returncode is not None:
                break

            try:
                snap = await monitor.check()
            except Exception as exc:  # noqa: BLE001
                log.warning("health check failed: %s", exc)
                continue

            _record_health(health_timeline, snap, event="poll")
            _flush_health(health_path, health_timeline)
            now = time.monotonic()

            # Critical thermal → immediate SIGTERM
            if snap.thermal_state == "Critical":
                reason = f"thermal_state=Critical"
                log.error("aborting: %s", reason)
                _send_term(proc)
                abort_reason = "thermal_critical"
                await _maybe_notify(notify_fn, run_dir, "thermal_state=Critical (immediate)")
                return abort_reason

            # GPU temp > 95C → immediate SIGTERM
            if snap.cpu_temp_c is not None and snap.cpu_temp_c > _GPU_TEMP_ABORT_C:
                reason = f"cpu_temp={snap.cpu_temp_c:.1f}C > {_GPU_TEMP_ABORT_C}C"
                log.error("aborting: %s", reason)
                _send_term(proc)
                abort_reason = "gpu_temp_exceeded"
                await _maybe_notify(notify_fn, run_dir, reason)
                return abort_reason

            # Serious thermal for 30s → SIGTERM
            if snap.thermal_state == "Serious":
                if serious_since is None:
                    serious_since = now
                elif now - serious_since >= _SERIOUS_GRACE_S:
                    reason = f"thermal_state=Serious for {_SERIOUS_GRACE_S}s"
                    log.error("aborting: %s", reason)
                    _send_term(proc)
                    abort_reason = "thermal_serious"
                    await _maybe_notify(notify_fn, run_dir, reason)
                    return abort_reason
            else:
                serious_since = None

            # Memory free < 5% for 30s → SIGTERM
            if (
                snap.memory_free_pct is not None
                and snap.memory_free_pct < _MEM_CRITICAL_PCT
            ):
                if mem_low_since is None:
                    mem_low_since = now
                elif now - mem_low_since >= _MEM_LOW_GRACE_S:
                    reason = f"memory_free={snap.memory_free_pct:.1f}% < {_MEM_CRITICAL_PCT}% for {_MEM_LOW_GRACE_S}s"
                    log.error("aborting: %s", reason)
                    _send_term(proc)
                    abort_reason = "memory_pressure"
                    await _maybe_notify(notify_fn, run_dir, reason)
                    return abort_reason
            else:
                mem_low_since = None

        return None

    # ── Run both concurrently ──────────────────────────────────────────────
    log_task = asyncio.create_task(_stream_logs())
    health_task = asyncio.create_task(_monitor_health())

    # Wait for the process to finish
    await proc.wait()

    # Clean up tasks
    health_task.cancel()
    await asyncio.gather(health_task, return_exceptions=True)
    await log_task

    log_file.close()

    wall = int(time.monotonic() - start_ts)
    logs_tail = "\n".join(log_lines[-100:])

    # Final health snapshot
    try:
        final_snap = await monitor.check()
        _record_health(health_timeline, final_snap, event="final")
    except Exception:  # noqa: BLE001
        pass
    _flush_health(health_path, health_timeline)

    if abort_reason is not None:
        return JobResult(
            success=False,
            return_value=None,
            cost_usd=0.0,
            wall_seconds=wall,
            logs_tail=logs_tail,
            error=abort_reason,
        )

    success = proc.returncode == 0
    return JobResult(
        success=success,
        return_value=None,
        cost_usd=0.0,
        wall_seconds=wall,
        logs_tail=logs_tail,
        error=None if success else f"exit_code={proc.returncode}",
    )


def _send_term(proc: asyncio.subprocess.Process) -> None:
    """Send SIGTERM; escalate to SIGKILL if still alive after 10s (best-effort)."""
    try:
        proc.send_signal(signal.SIGTERM)
    except ProcessLookupError:
        pass

    async def _escalate() -> None:
        await asyncio.sleep(10)
        if proc.returncode is None:
            log.warning("process did not die after SIGTERM — sending SIGKILL")
            try:
                proc.kill()
            except ProcessLookupError:
                pass

    asyncio.create_task(_escalate())


async def _maybe_notify(
    notify_fn: Any | None, run_dir: Path, detail: str
) -> None:
    """Send Telegram alert if a notify function is provided."""
    if notify_fn is None:
        return
    msg = (
        f"Local training aborted: {detail}. "
        f"Run: {run_dir}. "
        f"Resuming next heartbeat if cooled."
    )
    try:
        await notify_fn(msg)
    except Exception as exc:  # noqa: BLE001
        log.warning("notify failed: %s", exc)


def _record_health(
    timeline: list[dict], snap: HealthSnapshot, *, event: str
) -> None:
    timeline.append({
        "event": event,
        "timestamp": snap.timestamp,
        "thermal_state": snap.thermal_state,
        "cpu_temp_c": snap.cpu_temp_c,
        "memory_free_pct": snap.memory_free_pct,
        "memory_pressure_level": snap.memory_pressure_level,
    })


def _flush_health(path: Path, timeline: list[dict]) -> None:
    try:
        path.write_text(json.dumps(timeline, indent=2))
    except Exception as exc:  # noqa: BLE001
        log.debug("health.json flush failed: %s", exc)
