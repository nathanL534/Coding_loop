"""Mac health monitoring — thermal, memory pressure, CPU temp.

All sensor reads are:
  - Non-blocking (subprocess timeout=5s)
  - Defensive (any failure → log + return None, never raise)
  - Strictly sudo-less

Known gaps documented at the bottom of this module.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

log = logging.getLogger("agent.skills.local_gpu.mac_health")

# Logged once to avoid repeated spam.
_WARNED_CPU_TEMP = False
_WARNED_FAN = False

ThermalState = Literal["Nominal", "Fair", "Serious", "Critical"]


@dataclass
class HealthSnapshot:
    timestamp: str  # ISO-8601 UTC
    thermal_state: ThermalState
    cpu_temp_c: float | None
    memory_free_pct: float | None
    memory_pressure_level: str | None  # "normal", "warning", "critical"
    fan_rpm: None  # Always None — sudo-less fan read unavailable on Apple Silicon
    gpu_utilization_percent: None  # Always None — see module note


async def _run_cmd(args: list[str], timeout: float = 5.0) -> str | None:
    """Run a subprocess, return stdout as str or None on any failure."""
    try:
        proc = await asyncio.create_subprocess_exec(
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
            return stdout.decode(errors="replace")
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            log.debug("command timed out: %s", args[0])
            return None
    except Exception as exc:  # noqa: BLE001
        log.debug("command failed (%s): %s", args[0], exc)
        return None


def _parse_thermal_state(pmset_output: str) -> ThermalState:
    """Parse `pmset -g therm` output into a ThermalState level.

    When Mac is nominal, pmset reports no warning levels. We check
    CPU_Scheduler_Limit and CPU_Speed_Limit to classify severity.

    Apple's internal levels map roughly:
      Scheduler_Limit == 100 && Speed_Limit == 100 → Nominal
      Speed_Limit < 100 && >= 70                   → Fair
      Speed_Limit < 70 && >= 40                    → Serious
      Speed_Limit < 40                              → Critical

    If no limits found in output (no throttling recorded) → Nominal.
    """
    if not pmset_output:
        return "Nominal"

    scheduler_limit: int | None = None
    speed_limit: int | None = None

    for line in pmset_output.splitlines():
        m = re.search(r"CPU_Scheduler_Limit\s*=\s*(\d+)", line)
        if m:
            scheduler_limit = int(m.group(1))
        m2 = re.search(r"CPU_Speed_Limit\s*=\s*(\d+)", line)
        if m2:
            speed_limit = int(m2.group(1))

    # No throttling reported → Nominal
    if speed_limit is None and scheduler_limit is None:
        return "Nominal"

    # Use speed_limit as primary signal; fall back to scheduler_limit
    limit = speed_limit if speed_limit is not None else scheduler_limit
    assert limit is not None

    if limit >= 100:
        return "Nominal"
    elif limit >= 70:
        return "Fair"
    elif limit >= 40:
        return "Serious"
    else:
        return "Critical"


def _parse_memory_pressure(mp_output: str) -> tuple[float | None, str | None]:
    """Parse `memory_pressure` output.

    Returns (free_pct, level_str) where level_str is "normal"/"warning"/"critical".
    """
    if not mp_output:
        return None, None

    free_pct: float | None = None
    level: str | None = None

    for line in mp_output.splitlines():
        m = re.search(r"System-wide memory free percentage:\s*(\d+)%", line)
        if m:
            free_pct = float(m.group(1))

        # memory_pressure reports "The system is under memory pressure." or "normal"
        if "system is under memory pressure" in line.lower():
            level = "critical"
        elif "memory pressure is elevated" in line.lower():
            level = "warning"

    if level is None and free_pct is not None:
        level = "normal"

    return free_pct, level


def _parse_cpu_temp(osx_temp_output: str) -> float | None:
    """Parse `osx-cpu-temp` output like '72.5°C'."""
    if not osx_temp_output:
        return None
    m = re.search(r"([\d.]+)\s*°?C", osx_temp_output)
    if m:
        return float(m.group(1))
    return None


class MacHealthMonitor:
    """Polls macOS system health metrics without sudo."""

    def __init__(self, *, log_path: Path | None = None) -> None:
        self._log_path = log_path
        self._log_entries: list[dict] = []

    async def check(self) -> HealthSnapshot:
        """Run all health checks concurrently and return a snapshot."""
        global _WARNED_CPU_TEMP, _WARNED_FAN  # noqa: PLW0603

        pmset_out, mp_out, temp_out = await asyncio.gather(
            _run_cmd(["pmset", "-g", "therm"]),
            _run_cmd(["memory_pressure"]),
            _run_cmd(["osx-cpu-temp"]),
        )

        thermal = _parse_thermal_state(pmset_out or "")
        free_pct, mem_level = _parse_memory_pressure(mp_out or "")

        cpu_temp: float | None = None
        if temp_out is not None:
            cpu_temp = _parse_cpu_temp(temp_out)
        else:
            if not _WARNED_CPU_TEMP:
                log.info(
                    "osx-cpu-temp not found — install with: brew install osx-cpu-temp. "
                    "CPU temp monitoring disabled."
                )
                _WARNED_CPU_TEMP = True

        snapshot = HealthSnapshot(
            timestamp=datetime.now(timezone.utc).isoformat(),
            thermal_state=thermal,
            cpu_temp_c=cpu_temp,
            memory_free_pct=free_pct,
            memory_pressure_level=mem_level,
            fan_rpm=None,
            gpu_utilization_percent=None,
        )

        if self._log_path:
            self._append_log(snapshot)

        return snapshot

    def _append_log(self, snapshot: HealthSnapshot) -> None:
        """Append snapshot to the log file (best-effort)."""
        try:
            entry = {
                "timestamp": snapshot.timestamp,
                "thermal_state": snapshot.thermal_state,
                "cpu_temp_c": snapshot.cpu_temp_c,
                "memory_free_pct": snapshot.memory_free_pct,
                "memory_pressure_level": snapshot.memory_pressure_level,
            }
            self._log_entries.append(entry)
            self._log_path.write_text(  # type: ignore[union-attr]
                json.dumps(self._log_entries, indent=2)
            )
        except Exception as exc:  # noqa: BLE001
            log.debug("health log write failed: %s", exc)

    def is_healthy(
        self,
        snapshot: HealthSnapshot,
        *,
        max_thermal: ThermalState = "Fair",
        max_temp_c: float = 92.0,
        min_free_mem_pct: float = 10.0,
    ) -> tuple[bool, str]:
        """Check whether the snapshot is within acceptable bounds.

        Returns (True, "") if healthy, or (False, reason) if not.
        """
        thermal_order: dict[ThermalState, int] = {
            "Nominal": 0,
            "Fair": 1,
            "Serious": 2,
            "Critical": 3,
        }
        max_level = thermal_order.get(max_thermal, 1)
        current_level = thermal_order.get(snapshot.thermal_state, 0)

        if current_level > max_level:
            return False, f"thermal_state={snapshot.thermal_state} exceeds max={max_thermal}"

        if snapshot.cpu_temp_c is not None and snapshot.cpu_temp_c > max_temp_c:
            return False, f"cpu_temp={snapshot.cpu_temp_c:.1f}C exceeds max={max_temp_c}C"

        if snapshot.memory_free_pct is not None and snapshot.memory_free_pct < min_free_mem_pct:
            return False, (
                f"memory_free={snapshot.memory_free_pct:.1f}% below min={min_free_mem_pct}%"
            )

        return True, ""


# ─── Known gaps (sudo-less limitations) ──────────────────────────────────────
#
# fan_rpm: powermetrics --samplers smc requires sudo on Apple Silicon.
#   system_profiler SPHardwareDataType does not expose fan RPM.
#   Filed as roadmap item in LOCAL_GPU.md.
#
# gpu_utilization_percent: powermetrics --samplers gpu_power requires sudo.
#   ioreg -l parsing for GPU active residency is possible but fragile;
#   no stable key name across M-series generations.
#   Filed as roadmap item in LOCAL_GPU.md.
#
# CPU temp via ioreg: possible via `ioreg -r -n AppleSmartBattery` or
#   AppleM1 thermal keys — but key names are undocumented and change between
#   chip generations. osx-cpu-temp is a well-maintained wrapper.
