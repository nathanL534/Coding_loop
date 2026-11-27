# LOCAL_GPU.md — MLX Local Training on Mac Mini M4

## Why it exists

Nathan's Mac Mini M4 has 16–24 GB of unified memory and an Apple Silicon GPU. MLX makes
that GPU usable for training small models without any cloud spend. This module is the
sibling of `cloud_gpu/` (Modal dispatcher) and lives at
`agent/src/agent/skills/local_gpu/`.

The goal: train freely at $0/hour with the machine guarded by thermal + memory monitoring
so it never thermal-throttles or OOMs mid-run.

## What MLX is

MLX is Apple's open-source machine learning framework designed for Apple Silicon. It uses
Metal (Apple's GPU API) with unified memory — the CPU and GPU share the same pool, so
there's no data-copy overhead between host and device.

MLX is roughly 3–5x faster than PyTorch MPS for training workloads on Apple Silicon,
primarily because its lazy evaluation graph and unified-memory design eliminate a lot of
overhead that MPS incurs.

## Realistic model sizes by chip

| Chip | Unified Memory | Max trainable model |
|------|---------------|---------------------|
| M2 (base) | 8–16 GB | <100M params (FP32) |
| M2 Max / M4 Pro | 32–48 GB | 100–300M params |
| M4 Max | 64–128 GB | ~1B with QLoRA (4-bit) |

The Mac Mini M4 has 16–24 GB unified memory, so it sits in the <100M–300M range
depending on configuration. For fine-tuning via LoRA/QLoRA the usable range extends
significantly because only adapter weights stay in full precision.

## Installation

MLX is declared in `agent/pyproject.toml` with a platform guard:

```toml
"mlx>=0.21; sys_platform == 'darwin'"
```

To install or refresh:

```bash
cd Coding_loop/agent && uv sync
```

`uv sync` is the single command to onboard local training. mlx and mlx-metal are
installed automatically on macOS (Apple Silicon). On Intel Mac or Linux, the `sys_platform`
guard makes the dependency a no-op — the package is never installed and `LocalGpuUnavailable`
is raised cleanly if local GPU is requested.

**Requirement:** Apple Silicon (M1 or later). Intel Macs do not have the Metal GPU
that MLX requires. `_check_mlx_available()` detects this via `mlx.core.default_device()`
and raises `LocalGpuUnavailable` before any subprocess is spawned.

## Health monitoring

`MacHealthMonitor.check()` runs three sudo-less subprocesses concurrently (each
with a 5-second timeout):

| Metric | Source | Notes |
|--------|--------|-------|
| `thermal_state` | `pmset -g therm` | Parses `CPU_Speed_Limit` percentage |
| `memory_free_pct` | `memory_pressure` | "System-wide memory free percentage" |
| `cpu_temp_c` | `osx-cpu-temp` | Optional: `brew install osx-cpu-temp` |

### Thermal state classification

`CPU_Speed_Limit` from `pmset -g therm` is used as the primary signal:

| Speed Limit | State |
|-------------|-------|
| 100% (or no limits recorded) | Nominal |
| 70–99% | Fair |
| 40–69% | Serious |
| <40% | Critical |

### Health thresholds (training abort)

| Condition | Response | Rationale |
|-----------|----------|-----------|
| Pre-flight: thermal > Fair | Refuse to start | Don't begin training on a hot machine |
| Pre-flight: memory free < 15% | Refuse to start | Need headroom for MLX allocation |
| thermal == Critical | Immediate SIGTERM | Apple's critical level causes clock-speed halving |
| thermal == Serious for 30s | SIGTERM | 30s grace prevents false-aborts from brief spikes |
| memory free < 5% for 30s | SIGTERM | Below 5% the OS starts aggressively swapping |
| cpu_temp_c > 95°C | Immediate SIGTERM | Apple Silicon TjMax is ~105°C; 95°C leaves a 10°C safety margin |

The 30-second grace periods on Serious thermal and low memory are chosen to absorb
normal training spikes without unnecessary aborts. Apple M-series chips routinely
hit brief Serious states during bursty computation and self-regulate within seconds.
A steady 30s of Serious is a genuine throttling event worth aborting.

## How thermal aborts work

Every 10 seconds during training:

1. `monitor.check()` runs in ≤5 seconds (hard timeout per command).
2. If a threshold is crossed: SIGTERM is sent to the training subprocess.
3. If the subprocess doesn't exit within 10 seconds: SIGKILL.
4. `health.json` is written in `run_dir/` with the full timeline.
5. A Telegram notification is sent via `bridge_client.notify()`.

### Example Telegram message on thermal abort

```
Local training aborted: thermal_state=Serious for 30s. Run: /path/to/run. Resuming next heartbeat if cooled.
```

The next heartbeat checks health before retrying. If thermal has returned to Nominal/Fair,
training resumes on the same script.

## Audit trail

Every run writes:
- `run_dir/train.log` — full stdout+stderr from the training subprocess
- `run_dir/health.json` — JSON array of every health snapshot with timestamps

```json
[
  {"event": "preflight", "timestamp": "...", "thermal_state": "Nominal", "memory_free_pct": 76.0, ...},
  {"event": "poll", "timestamp": "...", "thermal_state": "Nominal", "memory_free_pct": 74.5, ...},
  {"event": "final", "timestamp": "...", "thermal_state": "Nominal", "memory_free_pct": 73.1, ...}
]
```

## Using the dispatch router

```python
from agent.skills.cloud_gpu import dispatch_training

# Prefer local MLX; fall back to Modal if MLX unavailable
result = await dispatch_training(
    prefer="local",
    fallback_to_modal=True,
    train_script_path="/path/to/train.py",
    run_dir="/path/to/run/dir",
    # Modal fallback (only used if MLX unavailable):
    app_name="my-app",
    function_name="train",
    budget_tracker=tracker,
)
```

## Known gaps (sudo-less limitations)

Two metrics are unavailable without `sudo` on Apple Silicon:

**Fan RPM**: `powermetrics --samplers smc` requires sudo. `system_profiler SPHardwareDataType`
does not expose fan RPM. `fan_rpm` is always `None`.

**GPU utilization %**: `powermetrics --samplers gpu_power` requires sudo. ioreg parsing
for GPU active residency is possible but key names are undocumented and change across M
generations. `gpu_utilization_percent` is always `None`.

**CPU temp without osx-cpu-temp**: If `osx-cpu-temp` is not installed, `cpu_temp_c` is
`None` and the 95°C abort threshold is not enforced. Install with:
```bash
brew install osx-cpu-temp
```

### Roadmap

- Investigate `ioreg` key stability for GPU utilization across M-series chips.
- If a consistent sudo-less fan RPM source is found, add it.
- File issue to track `sudo powermetrics` as an optional mode with explicit user consent.
