"""Local GPU training adapter — MLX on Apple Silicon Macs.

Public API:
    run_local_training    — run a training script with health monitoring
    JobResult             — dataclass returned on success/abort
    LocalGpuUnavailable  — raised when MLX / Metal GPU is not available
    MacHealthMonitor      — polls Mac health metrics (thermal, memory)
    HealthSnapshot        — dataclass snapshot of one health poll
"""
from .mac_health import HealthSnapshot, MacHealthMonitor
from .mlx_runner import JobResult, LocalGpuUnavailable, run_local_training

__all__ = [
    "run_local_training",
    "JobResult",
    "LocalGpuUnavailable",
    "MacHealthMonitor",
    "HealthSnapshot",
]
