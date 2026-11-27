"""Tests for CloudBudgetTracker: caps, rollover, concurrency.

All tests use a tmp_path-scoped state file — no global state pollution.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from agent.skills.cloud_gpu.budget_tracker import BudgetExceeded, CloudBudgetTracker


def make_tracker(
    tmp_path: Path,
    *,
    daily: float = 10.0,
    monthly: float = 200.0,
) -> CloudBudgetTracker:
    state_file = tmp_path / "cloud-budget.json"
    return CloudBudgetTracker(
        daily_cap_usd=daily,
        monthly_cap_usd=monthly,
        state_path=state_file,
    )


# ── Basic reserve + settle roundtrip ──────────────────────────────────────


async def test_reserve_settle_roundtrip(tmp_path: Path) -> None:
    tracker = make_tracker(tmp_path)

    rid = await tracker.reserve(5.0)
    assert isinstance(rid, str) and rid

    snap = await tracker.snapshot()
    assert snap["pending_reserved_usd"] == pytest.approx(5.0)
    assert snap["spent_today_usd"] == pytest.approx(0.0)

    await tracker.settle(rid, actual_usd=4.0)

    snap = await tracker.snapshot()
    assert snap["spent_today_usd"] == pytest.approx(4.0)
    assert snap["spent_this_month_usd"] == pytest.approx(4.0)
    assert snap["pending_reserved_usd"] == pytest.approx(0.0)
    assert snap["pending_reservations"] == 0


async def test_settle_zero_on_failure(tmp_path: Path) -> None:
    """Settling at $0 (job error) must not corrupt the spend counters."""
    tracker = make_tracker(tmp_path)
    rid = await tracker.reserve(3.0)
    await tracker.settle(rid, actual_usd=0.0)

    snap = await tracker.snapshot()
    assert snap["spent_today_usd"] == pytest.approx(0.0)
    assert snap["pending_reserved_usd"] == pytest.approx(0.0)


# ── Daily cap enforcement ─────────────────────────────────────────────────


async def test_daily_cap_hit(tmp_path: Path) -> None:
    tracker = make_tracker(tmp_path, daily=10.0)

    # Spend $9
    rid = await tracker.reserve(9.0)
    await tracker.settle(rid, actual_usd=9.0)

    # Reserve $2 more should push us to $11 > $10 cap
    with pytest.raises(BudgetExceeded) as exc_info:
        await tracker.reserve(2.0)

    err = exc_info.value
    assert err.cap_type == "daily"
    assert err.cap_usd == pytest.approx(10.0)
    assert err.would_be == pytest.approx(11.0)


async def test_daily_cap_reservation_counted(tmp_path: Path) -> None:
    """Outstanding reservations count against the cap even before settle."""
    tracker = make_tracker(tmp_path, daily=10.0)

    # Reserve $8 (not yet settled)
    await tracker.reserve(8.0)

    # Another $3 would be 8+3=11 > 10
    with pytest.raises(BudgetExceeded) as exc_info:
        await tracker.reserve(3.0)
    assert exc_info.value.cap_type == "daily"


# ── Monthly cap enforcement ───────────────────────────────────────────────


async def test_monthly_cap_hit(tmp_path: Path) -> None:
    tracker = make_tracker(tmp_path, daily=1000.0, monthly=50.0)

    rid = await tracker.reserve(49.0)
    await tracker.settle(rid, actual_usd=49.0)

    with pytest.raises(BudgetExceeded) as exc_info:
        await tracker.reserve(2.0)  # 49+2=51 > 50

    assert exc_info.value.cap_type == "monthly"
    assert exc_info.value.cap_usd == pytest.approx(50.0)


# ── Day rollover resets spent_today_usd ──────────────────────────────────


async def test_day_rollover_resets_daily(tmp_path: Path) -> None:
    """Simulate a stale state file from a prior day."""
    state_file = tmp_path / "cloud-budget.json"

    # Write stale state with yesterday's date.
    stale = {
        "day": "2000-01-01",       # old day
        "month_key": "2000-01",    # old month too
        "spent_today_usd": 9.99,
        "spent_this_month_usd": 99.99,
        "reservations": [{"id": "stale-rid", "amount": 5.0, "ts": 0}],
    }
    state_file.write_text(json.dumps(stale))

    tracker = CloudBudgetTracker(
        daily_cap_usd=10.0,
        monthly_cap_usd=200.0,
        state_path=state_file,
    )

    snap = await tracker.snapshot()
    # Daily spend should have reset to 0.0 because the day changed.
    assert snap["spent_today_usd"] == pytest.approx(0.0)
    # Monthly should also reset because the month key changed.
    assert snap["spent_this_month_usd"] == pytest.approx(0.0)
    # Stale reservation should have been cleared on rollover.
    assert snap["pending_reserved_usd"] == pytest.approx(0.0)


async def test_day_rollover_allows_new_spend(tmp_path: Path) -> None:
    """After day rollover, a job that would have been blocked now goes through."""
    state_file = tmp_path / "cloud-budget.json"
    stale = {
        "day": "2000-01-01",
        "month_key": "2000-01",
        "spent_today_usd": 9.5,
        "spent_this_month_usd": 9.5,
        "reservations": [],
    }
    state_file.write_text(json.dumps(stale))

    tracker = CloudBudgetTracker(
        daily_cap_usd=10.0,
        monthly_cap_usd=200.0,
        state_path=state_file,
    )

    # This would fail if stale data were used (9.5+1=10.5 > 10)
    rid = await tracker.reserve(8.0)
    await tracker.settle(rid, actual_usd=8.0)

    snap = await tracker.snapshot()
    assert snap["spent_today_usd"] == pytest.approx(8.0)


# ── Concurrent reservations — final state must be consistent ─────────────


async def test_concurrent_reserves_consistent(tmp_path: Path) -> None:
    """Multiple concurrent reserve() calls must not corrupt state.

    We allow 5 reservations of $1 each against a $10 daily cap.
    All 5 should succeed; spent total after settling = $5.
    """
    tracker = make_tracker(tmp_path, daily=10.0)

    # Fire 5 concurrent reserves.
    reservation_ids = await asyncio.gather(
        tracker.reserve(1.0),
        tracker.reserve(1.0),
        tracker.reserve(1.0),
        tracker.reserve(1.0),
        tracker.reserve(1.0),
    )
    assert len(reservation_ids) == 5
    assert len(set(reservation_ids)) == 5  # all unique IDs

    snap = await tracker.snapshot()
    assert snap["pending_reserved_usd"] == pytest.approx(5.0)
    assert snap["pending_reservations"] == 5

    # Settle all.
    await asyncio.gather(
        *[tracker.settle(rid, actual_usd=1.0) for rid in reservation_ids]
    )

    snap = await tracker.snapshot()
    assert snap["spent_today_usd"] == pytest.approx(5.0)
    assert snap["pending_reservations"] == 0


async def test_concurrent_reserves_cap_enforced(tmp_path: Path) -> None:
    """If concurrent reserves together exceed the cap, some must be rejected."""
    tracker = make_tracker(tmp_path, daily=5.0)

    # Fire 6 concurrent reserves of $1 each; only 5 should succeed.
    results = await asyncio.gather(
        *[tracker.reserve(1.0) for _ in range(6)],
        return_exceptions=True,
    )

    successes = [r for r in results if isinstance(r, str)]
    failures = [r for r in results if isinstance(r, BudgetExceeded)]

    assert len(successes) + len(failures) == 6
    # At least one must fail because 6 > 5 daily cap.
    assert len(failures) >= 1


# ── Smoke test documented in spec ────────────────────────────────────────


async def test_smoke_scenario(tmp_path: Path) -> None:
    """Spec smoke test:

    Reserve $5, settle at $4.
    Reserve $5 again (OK: 4+5=9 <= 10).
    Reserve $2 → BudgetExceeded (4+5+2=11 > 10).
    """
    tracker = make_tracker(tmp_path, daily=10.0, monthly=200.0)

    # First job: reserve $5, settle $4.
    rid1 = await tracker.reserve(5.0)
    await tracker.settle(rid1, actual_usd=4.0)

    # Second job: reserve $5 — pending (not yet settled).
    rid2 = await tracker.reserve(5.0)

    snap = await tracker.snapshot()
    # Spent $4, reserved $5 in flight → projected $9 ≤ $10 → OK.
    assert snap["spent_today_usd"] == pytest.approx(4.0)
    assert snap["pending_reserved_usd"] == pytest.approx(5.0)

    # Third job: reserve $2 → 4 + 5 + 2 = 11 > 10 → BudgetExceeded.
    with pytest.raises(BudgetExceeded) as exc_info:
        await tracker.reserve(2.0)

    err = exc_info.value
    assert err.cap_type == "daily"
    assert err.would_be == pytest.approx(11.0)

    # Clean up: settle second job.
    await tracker.settle(rid2, actual_usd=5.0)
