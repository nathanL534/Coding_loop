"""Test that pmset and memory_pressure outputs are parsed correctly."""
from __future__ import annotations

import pytest

from agent.skills.local_gpu.mac_health import (
    _parse_cpu_temp,
    _parse_memory_pressure,
    _parse_thermal_state,
)


# ─── Thermal state parsing ────────────────────────────────────────────────


class TestParseThermalState:
    def test_no_output_is_nominal(self) -> None:
        assert _parse_thermal_state("") == "Nominal"

    def test_no_limits_recorded_is_nominal(self) -> None:
        output = (
            "Note: No thermal warning level has been recorded\n"
            "Note: No performance warning level has been recorded\n"
            "Note: No CPU power status has been recorded\n"
        )
        assert _parse_thermal_state(output) == "Nominal"

    def test_full_speed_is_nominal(self) -> None:
        output = (
            "System Thermal Level   =  0\n"
            "CPU_Scheduler_Limit    =  100\n"
            "CPU_Speed_Limit        =  100\n"
        )
        assert _parse_thermal_state(output) == "Nominal"

    def test_speed_limit_80_is_fair(self) -> None:
        output = (
            "CPU_Scheduler_Limit    =  95\n"
            "CPU_Speed_Limit        =  80\n"
        )
        assert _parse_thermal_state(output) == "Fair"

    def test_speed_limit_70_is_fair(self) -> None:
        # boundary: >= 70 → Fair
        output = "CPU_Speed_Limit        =  70\n"
        assert _parse_thermal_state(output) == "Fair"

    def test_speed_limit_69_is_serious(self) -> None:
        output = "CPU_Speed_Limit        =  69\n"
        assert _parse_thermal_state(output) == "Serious"

    def test_speed_limit_50_is_serious(self) -> None:
        output = "CPU_Speed_Limit        =  50\n"
        assert _parse_thermal_state(output) == "Serious"

    def test_speed_limit_40_is_serious(self) -> None:
        # boundary: >= 40 → Serious
        output = "CPU_Speed_Limit        =  40\n"
        assert _parse_thermal_state(output) == "Serious"

    def test_speed_limit_39_is_critical(self) -> None:
        output = "CPU_Speed_Limit        =  39\n"
        assert _parse_thermal_state(output) == "Critical"

    def test_speed_limit_0_is_critical(self) -> None:
        output = "CPU_Speed_Limit        =  0\n"
        assert _parse_thermal_state(output) == "Critical"

    def test_only_scheduler_limit_no_speed_limit(self) -> None:
        # Falls back to scheduler limit when speed limit absent
        output = "CPU_Scheduler_Limit    =  75\n"
        assert _parse_thermal_state(output) == "Fair"


# ─── Memory pressure parsing ──────────────────────────────────────────────


class TestParseMemoryPressure:
    def test_empty_output_returns_none(self) -> None:
        free, level = _parse_memory_pressure("")
        assert free is None
        assert level is None

    def test_normal_free_memory(self) -> None:
        output = "System-wide memory free percentage: 76%\n"
        free, level = _parse_memory_pressure(output)
        assert free == pytest.approx(76.0)
        assert level == "normal"

    def test_low_free_memory_no_explicit_pressure(self) -> None:
        output = "System-wide memory free percentage: 12%\n"
        free, level = _parse_memory_pressure(output)
        assert free == pytest.approx(12.0)
        assert level == "normal"  # no explicit warning → normal

    def test_memory_pressure_elevated(self) -> None:
        output = (
            "System-wide memory free percentage: 8%\n"
            "Memory pressure is elevated.\n"
        )
        free, level = _parse_memory_pressure(output)
        assert free == pytest.approx(8.0)
        assert level == "warning"

    def test_system_under_memory_pressure(self) -> None:
        output = (
            "System-wide memory free percentage: 3%\n"
            "The system is under memory pressure.\n"
        )
        free, level = _parse_memory_pressure(output)
        assert free == pytest.approx(3.0)
        assert level == "critical"

    def test_parses_integer_percentage(self) -> None:
        output = "System-wide memory free percentage: 100%\n"
        free, _ = _parse_memory_pressure(output)
        assert free == pytest.approx(100.0)


# ─── CPU temp parsing ─────────────────────────────────────────────────────


class TestParseCpuTemp:
    def test_empty_returns_none(self) -> None:
        assert _parse_cpu_temp("") is None

    def test_none_returns_none(self) -> None:
        assert _parse_cpu_temp(None) is None  # type: ignore[arg-type]

    def test_standard_format(self) -> None:
        assert _parse_cpu_temp("72.5°C\n") == pytest.approx(72.5)

    def test_no_degree_symbol(self) -> None:
        assert _parse_cpu_temp("85.0C\n") == pytest.approx(85.0)

    def test_integer_temp(self) -> None:
        assert _parse_cpu_temp("90°C") == pytest.approx(90.0)
