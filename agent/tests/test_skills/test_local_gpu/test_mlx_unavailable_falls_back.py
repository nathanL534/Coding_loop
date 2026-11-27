"""Test that LocalGpuUnavailable is raised cleanly when MLX is absent.

Also verifies that dispatch_training(prefer="local", fallback_to_modal=False)
propagates the error, and that fallback_to_modal=True routes to Modal.
"""
from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from agent.skills.local_gpu.mlx_runner import LocalGpuUnavailable


class TestMlxUnavailable:
    async def test_check_mlx_raises_when_import_fails(self, tmp_path: Path) -> None:
        """_check_mlx_available() raises LocalGpuUnavailable if mlx absent."""
        from agent.skills.local_gpu.mlx_runner import _check_mlx_available
        import importlib

        # Patch importlib.import_module to raise ImportError for mlx.core
        original = importlib.import_module

        def fake_import(name: str, *args, **kwargs):
            if name == "mlx.core":
                raise ImportError("no module named mlx.core")
            return original(name, *args, **kwargs)

        with patch("importlib.import_module", side_effect=fake_import):
            with pytest.raises(LocalGpuUnavailable, match="mlx package not installed"):
                _check_mlx_available()

    async def test_run_local_training_raises_local_gpu_unavailable(
        self, tmp_path: Path
    ) -> None:
        """run_local_training raises LocalGpuUnavailable when MLX missing."""
        from agent.skills.local_gpu.mac_health import MacHealthMonitor
        from agent.skills.local_gpu.mlx_runner import run_local_training

        monitor = MacHealthMonitor()

        with patch(
            "agent.skills.local_gpu.mlx_runner._check_mlx_available",
            side_effect=LocalGpuUnavailable("mlx not installed"),
        ):
            with pytest.raises(LocalGpuUnavailable):
                await run_local_training(
                    train_script_path="/fake/train.py",
                    run_dir=tmp_path / "run",
                    monitor=monitor,
                )

    async def test_dispatch_training_local_raises_without_fallback(
        self, tmp_path: Path
    ) -> None:
        """dispatch_training(prefer='local', fallback_to_modal=False) propagates error."""
        with patch(
            "agent.skills.local_gpu.mlx_runner._check_mlx_available",
            side_effect=LocalGpuUnavailable("no mlx"),
        ):
            from agent.skills.cloud_gpu import dispatch_training

            with pytest.raises(LocalGpuUnavailable):
                await dispatch_training(
                    prefer="local",
                    fallback_to_modal=False,
                    train_script_path="/fake/train.py",
                    run_dir=str(tmp_path / "run"),
                )

    async def test_dispatch_training_falls_back_to_modal(
        self, tmp_path: Path
    ) -> None:
        """dispatch_training(prefer='local', fallback_to_modal=True) calls Modal."""
        from agent.skills.cloud_gpu.budget_tracker import CloudBudgetTracker
        from agent.skills.cloud_gpu.modal_client import JobResult

        fake_result = JobResult(
            success=True,
            return_value={"loss": 0.1},
            cost_usd=0.05,
            wall_seconds=30,
            logs_tail="done",
            error=None,
        )

        tracker = CloudBudgetTracker(
            daily_cap_usd=10.0,
            monthly_cap_usd=100.0,
            state_path=tmp_path / "budget.json",
        )

        with patch(
            "agent.skills.local_gpu.mlx_runner._check_mlx_available",
            side_effect=LocalGpuUnavailable("no mlx"),
        ), patch(
            "agent.skills.cloud_gpu.dispatch_modal_job",
            new=AsyncMock(return_value=fake_result),
        ):
            from agent.skills.cloud_gpu import dispatch_training

            result = await dispatch_training(
                prefer="local",
                fallback_to_modal=True,
                train_script_path="/fake/train.py",
                run_dir=str(tmp_path / "run"),
                # Modal fallback params
                app_name="my-app",
                function_name="train",
                budget_tracker=tracker,
            )

        assert result.success is True
        assert result.cost_usd == pytest.approx(0.05)
