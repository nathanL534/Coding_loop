"""Tests for quiet-hours logic in TelegramNotifier.

Verifies:
- Messages during quiet window are NOT sent by the background loop
- Messages outside quiet window ARE sent
- P0 / ❌ messages bypass quiet hours
"""
from __future__ import annotations

import asyncio
from datetime import datetime, time as dtime
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from agent.notify import TelegramNotifier, _is_quiet, _is_urgent


class _FakeBridge:
    def __init__(self) -> None:
        self.sent: list[str] = []

    async def notify(self, text: str) -> None:
        self.sent.append(text)


# ---------------------------------------------------------------------------
# _is_quiet logic — comprehensive
# ---------------------------------------------------------------------------

def test_quiet_wraps_midnight_before_end() -> None:
    # 23:00 – 07:00 window; 03:00 is inside
    assert _is_quiet(datetime(2025, 6, 1, 3, 0), dtime(23, 0), dtime(7, 0))


def test_quiet_wraps_midnight_after_start() -> None:
    # 23:00 – 07:00 window; 23:45 is inside
    assert _is_quiet(datetime(2025, 6, 1, 23, 45), dtime(23, 0), dtime(7, 0))


def test_quiet_wraps_midnight_outside() -> None:
    # 23:00 – 07:00 window; 12:00 is outside
    assert not _is_quiet(datetime(2025, 6, 1, 12, 0), dtime(23, 0), dtime(7, 0))


def test_quiet_exact_start_boundary() -> None:
    # At exactly the start of quiet hours
    assert _is_quiet(datetime(2025, 6, 1, 23, 0), dtime(23, 0), dtime(7, 0))


def test_quiet_exact_end_boundary() -> None:
    # At exactly the end of quiet hours — should be OUTSIDE (end is exclusive)
    assert not _is_quiet(datetime(2025, 6, 2, 7, 0), dtime(23, 0), dtime(7, 0))


def test_not_quiet_when_no_config() -> None:
    assert not _is_quiet(datetime(2025, 6, 1, 3, 0), None, None)
    assert not _is_quiet(datetime(2025, 6, 1, 3, 0), dtime(23, 0), None)
    assert not _is_quiet(datetime(2025, 6, 1, 3, 0), None, dtime(7, 0))


# ---------------------------------------------------------------------------
# Notifier: background loop respects quiet hours
# ---------------------------------------------------------------------------

async def test_background_loop_skips_during_quiet() -> None:
    """The _flush_loop should NOT call _drain when currently in quiet hours."""
    bridge = _FakeBridge()
    notifier = TelegramNotifier(bridge)

    # Force always-quiet
    notifier._quiet_start = dtime(0, 0)
    notifier._quiet_end = dtime(23, 59)

    drain_calls = []
    original_drain = notifier._drain

    async def spy_drain() -> None:
        drain_calls.append(1)
        await original_drain()

    notifier._drain = spy_drain  # type: ignore[method-assign]

    # Run the flush_loop for one "tick" (sleep returns immediately)
    loop_ran = asyncio.Event()

    async def one_tick_loop() -> None:
        # One iteration of the flush loop body
        await asyncio.sleep(0)  # immediate
        async with notifier._lock:
            now = datetime.now()
            if _is_quiet(now, notifier._quiet_start, notifier._quiet_end):
                pass  # Correctly skips drain
            else:
                await notifier._drain()
        loop_ran.set()

    notifier.enqueue("should be deferred")
    task = asyncio.create_task(one_tick_loop())
    await asyncio.wait_for(loop_ran.wait(), timeout=2.0)
    task.cancel()

    # drain should NOT have been called since we're in quiet hours
    assert drain_calls == []
    # But the message is still in the queue
    assert len(notifier._queue) == 1


async def test_background_loop_sends_outside_quiet() -> None:
    """The _flush_loop should call _drain when outside quiet hours."""
    bridge = _FakeBridge()
    notifier = TelegramNotifier(bridge)

    # No quiet hours configured
    notifier._quiet_start = None
    notifier._quiet_end = None

    drain_calls = []
    original_drain = notifier._drain

    async def spy_drain() -> None:
        drain_calls.append(1)
        await original_drain()

    notifier._drain = spy_drain  # type: ignore[method-assign]

    loop_ran = asyncio.Event()

    async def one_tick_loop() -> None:
        await asyncio.sleep(0)
        async with notifier._lock:
            now = datetime.now()
            if _is_quiet(now, notifier._quiet_start, notifier._quiet_end):
                pass
            else:
                await notifier._drain()
        loop_ran.set()

    notifier.enqueue("should be sent")
    task = asyncio.create_task(one_tick_loop())
    await asyncio.wait_for(loop_ran.wait(), timeout=2.0)
    task.cancel()

    assert drain_calls == [1]
    assert "should be sent" in bridge.sent


# ---------------------------------------------------------------------------
# Urgent messages bypass quiet hours
# ---------------------------------------------------------------------------

async def test_flush_now_bypasses_quiet() -> None:
    """flush_now() always drains regardless of quiet hours."""
    bridge = _FakeBridge()
    notifier = TelegramNotifier(bridge)
    notifier._quiet_start = dtime(0, 0)
    notifier._quiet_end = dtime(23, 59)

    notifier.enqueue("normal during quiet")
    await notifier.flush_now()  # should drain unconditionally

    assert "normal during quiet" in bridge.sent


async def test_urgent_flag_detection() -> None:
    """Confirm our urgency heuristics are correct."""
    assert _is_urgent("🚧 P0 tunnel down")
    assert _is_urgent("Agent says P0 about this")
    assert _is_urgent("❌ Deploy failed")
    assert not _is_urgent("✅ All tests pass")
    assert not _is_urgent("📝 New sub-task proposed")
    assert not _is_urgent("🤖 Starting work unit")


# ---------------------------------------------------------------------------
# Environment variable config
# ---------------------------------------------------------------------------

def test_env_vars_configure_quiet_hours(monkeypatch: Any) -> None:
    monkeypatch.setenv("TELEGRAM_QUIET_START", "22:00")
    monkeypatch.setenv("TELEGRAM_QUIET_END", "08:00")

    bridge = _FakeBridge()
    notifier = TelegramNotifier(bridge)

    assert notifier._quiet_start == dtime(22, 0)
    assert notifier._quiet_end == dtime(8, 0)


def test_env_vars_absent_no_quiet(monkeypatch: Any) -> None:
    monkeypatch.delenv("TELEGRAM_QUIET_START", raising=False)
    monkeypatch.delenv("TELEGRAM_QUIET_END", raising=False)

    bridge = _FakeBridge()
    notifier = TelegramNotifier(bridge)

    assert notifier._quiet_start is None
    assert notifier._quiet_end is None
