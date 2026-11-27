"""Test that run_local_training sends SIGTERM when thermal is Serious for 30s.

The subprocess and monitor are fully mocked. No real MLX or training runs.
"""
from __future__ import annotations

import asyncio
import signal
from pathlib import Path
from unittest.mock import patch

import pytest

from agent.skills.local_gpu.mac_health import HealthSnapshot, MacHealthMonitor


def _make_snapshot(thermal: str, mem_free: float = 50.0) -> HealthSnapshot:
    return HealthSnapshot(
        timestamp="2026-01-01T00:00:00+00:00",
        thermal_state=thermal,  # type: ignore[arg-type]
        cpu_temp_c=65.0,
        memory_free_pct=mem_free,
        memory_pressure_level="normal",
        fan_rpm=None,
        gpu_utilization_percent=None,
    )


class _FakeProcess:
    """Minimal fake asyncio subprocess that blocks on stdout until SIGTERM."""

    def __init__(self) -> None:
        self.returncode: int | None = None
        self._stdout_q: asyncio.Queue[bytes | None] = asyncio.Queue()
        self.stdout = self
        self._signals: list[int] = []

    def __aiter__(self) -> "_FakeProcess":
        return self

    async def __anext__(self) -> bytes:
        item = await self._stdout_q.get()
        if item is None:
            raise StopAsyncIteration
        return item

    async def wait(self) -> int:
        while self.returncode is None:
            await asyncio.sleep(0.02)
        # Unblock stdout iterator so _stream_logs() can exit.
        self._stdout_q.put_nowait(None)
        return self.returncode

    def send_signal(self, sig: int) -> None:
        self._signals.append(sig)
        self.returncode = -sig

    def kill(self) -> None:
        self.returncode = -9
        self._stdout_q.put_nowait(None)

    async def communicate(self) -> tuple[bytes, bytes]:
        return b"", b""


# ─── Tests ────────────────────────────────────────────────────────────────


async def test_sigterm_sent_after_serious_thermal_grace_period(tmp_path: Path) -> None:
    """Monitor returns Serious for consecutive polls → SIGTERM after grace period."""
    fake_proc = _FakeProcess()
    call_count = 0

    async def mock_check() -> HealthSnapshot:
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            return _make_snapshot("Nominal")
        return _make_snapshot("Serious")

    monitor = MacHealthMonitor()
    monitor.check = mock_check  # type: ignore[method-assign]

    with patch(
        "agent.skills.local_gpu.mlx_runner._check_mlx_available"
    ), patch(
        "agent.skills.local_gpu.mlx_runner.asyncio.create_subprocess_exec",
        return_value=fake_proc,
    ), patch(
        "agent.skills.local_gpu.mlx_runner._POLL_INTERVAL_S", 0.05
    ), patch(
        "agent.skills.local_gpu.mlx_runner._SERIOUS_GRACE_S", 0.1
    ):
        from agent.skills.local_gpu.mlx_runner import run_local_training

        result = await run_local_training(
            train_script_path="/fake/train.py",
            args=[],
            run_dir=tmp_path / "run",
            monitor=monitor,
        )

    assert result.success is False
    assert result.error == "thermal_serious"
    assert signal.SIGTERM in fake_proc._signals


async def test_sigterm_sent_immediately_on_critical_thermal(tmp_path: Path) -> None:
    """Critical thermal → SIGTERM with no grace period."""
    fake_proc = _FakeProcess()
    call_count = 0

    async def mock_check() -> HealthSnapshot:
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            return _make_snapshot("Nominal")
        return _make_snapshot("Critical")

    monitor = MacHealthMonitor()
    monitor.check = mock_check  # type: ignore[method-assign]

    with patch(
        "agent.skills.local_gpu.mlx_runner._check_mlx_available"
    ), patch(
        "agent.skills.local_gpu.mlx_runner.asyncio.create_subprocess_exec",
        return_value=fake_proc,
    ), patch(
        "agent.skills.local_gpu.mlx_runner._POLL_INTERVAL_S", 0.05
    ):
        from agent.skills.local_gpu.mlx_runner import run_local_training

        result = await run_local_training(
            train_script_path="/fake/train.py",
            run_dir=tmp_path / "run",
            monitor=monitor,
        )

    assert result.success is False
    assert result.error == "thermal_critical"
    assert signal.SIGTERM in fake_proc._signals


async def test_preflight_refuses_when_thermal_serious(tmp_path: Path) -> None:
    """Pre-flight returns Serious → refuse before spawning any subprocess."""
    async def mock_check() -> HealthSnapshot:
        return _make_snapshot("Serious")

    monitor = MacHealthMonitor()
    monitor.check = mock_check  # type: ignore[method-assign]

    spawn_called = False

    async def fake_spawn(*args: object, **kwargs: object) -> _FakeProcess:
        nonlocal spawn_called
        spawn_called = True
        return _FakeProcess()

    with patch(
        "agent.skills.local_gpu.mlx_runner._check_mlx_available"
    ), patch(
        "agent.skills.local_gpu.mlx_runner.asyncio.create_subprocess_exec",
        side_effect=fake_spawn,
    ):
        from agent.skills.local_gpu.mlx_runner import run_local_training

        result = await run_local_training(
            train_script_path="/fake/train.py",
            run_dir=tmp_path / "run",
            monitor=monitor,
        )

    assert result.success is False
    assert result.error == "preflight_thermal"
    assert not spawn_called
