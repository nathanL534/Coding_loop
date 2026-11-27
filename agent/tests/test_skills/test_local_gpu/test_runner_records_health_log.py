"""Test that run_local_training writes a parseable health.json on completion."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from unittest.mock import patch

import pytest

from agent.skills.local_gpu.mac_health import HealthSnapshot, MacHealthMonitor


def _nominal_snapshot() -> HealthSnapshot:
    return HealthSnapshot(
        timestamp="2026-01-01T00:00:00+00:00",
        thermal_state="Nominal",
        cpu_temp_c=60.0,
        memory_free_pct=70.0,
        memory_pressure_level="normal",
        fan_rpm=None,
        gpu_utilization_percent=None,
    )


class _QuickProcess:
    """Fake process that exits cleanly after yielding one log line."""

    def __init__(self) -> None:
        self.returncode: int | None = None
        self._done = False
        self.stdout = self

    def __aiter__(self) -> "_QuickProcess":
        return self

    async def __anext__(self) -> bytes:
        if not self._done:
            self._done = True
            return b"step 1 complete\n"
        raise StopAsyncIteration

    async def wait(self) -> int:
        await asyncio.sleep(0.02)
        self.returncode = 0
        return 0

    def send_signal(self, sig: int) -> None:
        self.returncode = -sig

    def kill(self) -> None:
        self.returncode = -9

    async def communicate(self) -> tuple[bytes, bytes]:
        return b"", b""


async def test_health_json_written_on_success(tmp_path: Path) -> None:
    """health.json is created and contains at least preflight + final entries."""
    async def mock_check() -> HealthSnapshot:
        return _nominal_snapshot()

    monitor = MacHealthMonitor()
    monitor.check = mock_check  # type: ignore[method-assign]

    with patch(
        "agent.skills.local_gpu.mlx_runner._check_mlx_available"
    ), patch(
        "agent.skills.local_gpu.mlx_runner.asyncio.create_subprocess_exec",
        return_value=_QuickProcess(),
    ), patch(
        "agent.skills.local_gpu.mlx_runner._POLL_INTERVAL_S", 9999
    ):
        from agent.skills.local_gpu.mlx_runner import run_local_training

        result = await run_local_training(
            train_script_path="/fake/train.py",
            args=[],
            run_dir=tmp_path / "run",
            monitor=monitor,
        )

    assert result.success is True
    assert result.cost_usd == pytest.approx(0.0)
    assert result.wall_seconds >= 0

    health_path = tmp_path / "run" / "health.json"
    assert health_path.exists(), "health.json must be written"

    entries = json.loads(health_path.read_text())
    assert isinstance(entries, list)
    assert len(entries) >= 2  # preflight + final

    for entry in entries:
        assert "event" in entry
        assert "timestamp" in entry
        assert "thermal_state" in entry

    events = [e["event"] for e in entries]
    assert "preflight" in events
    assert "final" in events


async def test_health_json_records_abort_event(tmp_path: Path) -> None:
    """health.json is written even when training is aborted (critical thermal)."""
    call_count = 0

    async def mock_check() -> HealthSnapshot:
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            return _nominal_snapshot()
        return HealthSnapshot(
            timestamp="2026-01-01T00:01:00+00:00",
            thermal_state="Critical",
            cpu_temp_c=98.0,
            memory_free_pct=40.0,
            memory_pressure_level="normal",
            fan_rpm=None,
            gpu_utilization_percent=None,
        )

    monitor = MacHealthMonitor()
    monitor.check = mock_check  # type: ignore[method-assign]

    fake_proc = _QuickProcess()

    with patch(
        "agent.skills.local_gpu.mlx_runner._check_mlx_available"
    ), patch(
        "agent.skills.local_gpu.mlx_runner.asyncio.create_subprocess_exec",
        return_value=fake_proc,
    ), patch(
        "agent.skills.local_gpu.mlx_runner._POLL_INTERVAL_S", 0.01
    ):
        from agent.skills.local_gpu.mlx_runner import run_local_training

        result = await run_local_training(
            train_script_path="/fake/train.py",
            run_dir=tmp_path / "run",
            monitor=monitor,
        )

    assert result.success is False
    health_path = tmp_path / "run" / "health.json"
    assert health_path.exists()
    entries = json.loads(health_path.read_text())
    assert len(entries) >= 2


async def test_logs_tail_captured(tmp_path: Path) -> None:
    """logs_tail includes output written by the subprocess."""
    class _LoggingProcess(_QuickProcess):
        async def __anext__(self) -> bytes:
            if not self._done:
                self._done = True
                return b"loss=0.042\n"
            raise StopAsyncIteration

    async def mock_check() -> HealthSnapshot:
        return _nominal_snapshot()

    monitor = MacHealthMonitor()
    monitor.check = mock_check  # type: ignore[method-assign]

    with patch(
        "agent.skills.local_gpu.mlx_runner._check_mlx_available"
    ), patch(
        "agent.skills.local_gpu.mlx_runner.asyncio.create_subprocess_exec",
        return_value=_LoggingProcess(),
    ), patch(
        "agent.skills.local_gpu.mlx_runner._POLL_INTERVAL_S", 9999
    ):
        from agent.skills.local_gpu.mlx_runner import run_local_training

        result = await run_local_training(
            train_script_path="/fake/train.py",
            run_dir=tmp_path / "run",
            monitor=monitor,
        )

    assert "loss=0.042" in result.logs_tail
