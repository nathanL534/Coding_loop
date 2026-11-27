"""Modal GPU cost estimation.

Rates sourced from Modal pricing page (modal.com/pricing) — verified 2026-04-22.
These are on-demand rates in USD per second of wall-clock GPU time.
If Modal changes rates, update _GPU_RATES and the RATES_DATE constant.

Conservative rounding: we always round UP to the nearest cent to avoid
under-reserving the budget tracker.
"""
from __future__ import annotations

import math
from dataclasses import dataclass

# --- Rate table -----------------------------------------------------------
# Modal bills per second of container wall-clock time (not compute time).
# https://modal.com/pricing  (captured 2026-04-22)
#
#   A100 40GB  : $0.000306 / second  ($1.10 / hour)
#   A100 80GB  : $0.000583 / second  ($2.10 / hour)
#   H100       : $0.000972 / second  ($3.50 / hour)
#   H200       : $0.001111 / second  ($4.00 / hour)
#   T4         : $0.000076 / second  ($0.274 / hour)
#   L4         : $0.000222 / second  ($0.80 / hour)
#
# NOTE: These are on-demand (non-spot) prices. Modal also offers spot/preemptible
# at roughly half price, but that is NOT implemented in v1 — see CLOUD_GPU.md roadmap.

RATES_DATE = "2026-04-22"

_GPU_RATES: dict[str, float] = {
    # A100 variants (Modal labels them A100 / A100-80GB)
    "A100": 0.000306,
    "A100-40GB": 0.000306,
    "A100-80GB": 0.000583,
    # H-series
    "H100": 0.000972,
    "H200": 0.001111,
    # Consumer / entry GPU
    "T4": 0.000076,
    "L4": 0.000222,
}

# Fallback when gpu_type is unrecognized — use H100 (most expensive real option)
# so we over-reserve rather than under-reserve.
_FALLBACK_RATE = 0.000972  # H100


@dataclass(frozen=True)
class CostEstimate:
    gpu_type: str
    wall_seconds: int
    rate_per_second: float
    cost_usd: float
    is_fallback_rate: bool


def estimate_cost(gpu_type: str, wall_seconds: int) -> CostEstimate:
    """Return a conservative USD cost estimate (rounded up to nearest cent).

    Args:
        gpu_type:     e.g. "A100", "H100", "H200"
        wall_seconds: estimated wall-clock GPU seconds

    Returns:
        CostEstimate with cost_usd rounded up to 2 decimal places.
    """
    if wall_seconds < 0:
        raise ValueError(f"wall_seconds must be >= 0, got {wall_seconds}")

    rate = _GPU_RATES.get(gpu_type)
    is_fallback = rate is None
    if is_fallback:
        rate = _FALLBACK_RATE

    raw_cost = rate * wall_seconds
    # Round up to the nearest cent (conservative)
    rounded_cost = math.ceil(raw_cost * 100) / 100

    return CostEstimate(
        gpu_type=gpu_type,
        wall_seconds=wall_seconds,
        rate_per_second=rate,
        cost_usd=rounded_cost,
        is_fallback_rate=is_fallback,
    )


def known_gpu_types() -> list[str]:
    """Return the list of GPU types with explicit rate entries."""
    return sorted(_GPU_RATES.keys())
