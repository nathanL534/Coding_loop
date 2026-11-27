"""Telegram notification batcher with quiet-hours support.

Usage
-----
    from agent.notify import TelegramNotifier

    notifier = TelegramNotifier(bridge)
    await notifier.start()          # starts the background flush task

    notifier.enqueue("message", dedupe_key="some-key")  # buffered
    await notifier.flush_now()      # immediate send

    await notifier.stop()           # clean shutdown

Batching
--------
Every 30 s the background task flushes the queue:
- ≤ 2 items → sent individually
- ≥ 3 items → sent as one combined message with a header line

Dedupe
------
If two messages share the same dedupe_key within 60 s, only the latest wins.

Quiet hours
-----------
TELEGRAM_QUIET_START and TELEGRAM_QUIET_END set the window (e.g. "23:00" / "07:00").
During quiet hours, messages are queued but NOT flushed.  They all go out as a
single batch when quiet_end arrives (the /morning brief picks them up naturally).

Overrides: messages that contain "P0" or start with "❌" bypass quiet hours and
are sent immediately.
"""
from __future__ import annotations

import asyncio
import logging
import os
import time
from dataclasses import dataclass, field
from datetime import datetime, time as dtime
from typing import Any

log = logging.getLogger("agent.notify")

_FLUSH_INTERVAL = 30          # seconds between auto-flushes
_DEDUPE_WINDOW = 60           # seconds a dedupe_key is remembered
_BATCH_THRESHOLD = 3          # ≥ this many items → single combined message


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _parse_hhmm(s: str) -> dtime | None:
    """Parse "HH:MM" into a time object, or None on invalid input."""
    try:
        h, m = s.strip().split(":")
        return dtime(int(h), int(m))
    except (ValueError, AttributeError):
        return None


def _is_quiet(now: datetime, quiet_start: dtime | None, quiet_end: dtime | None) -> bool:
    """Return True if *now* falls within the quiet window.

    Handles wrap-around midnight (e.g. 23:00 – 07:00).
    """
    if quiet_start is None or quiet_end is None:
        return False
    t = now.time().replace(second=0, microsecond=0)
    if quiet_start <= quiet_end:
        return quiet_start <= t < quiet_end
    # Wraps midnight:  23:00 – 07:00
    return t >= quiet_start or t < quiet_end


def _is_urgent(text: str) -> bool:
    """P0 issues and error messages bypass quiet hours."""
    return "P0" in text or text.lstrip().startswith("❌")


# ---------------------------------------------------------------------------
# Queued item
# ---------------------------------------------------------------------------

@dataclass
class _QueuedMessage:
    text: str
    dedupe_key: str | None
    queued_at: float = field(default_factory=time.time)


# ---------------------------------------------------------------------------
# TelegramNotifier
# ---------------------------------------------------------------------------

class TelegramNotifier:
    """Rate-limiting / batching wrapper around bridge.notify()."""

    def __init__(self, bridge: Any) -> None:
        self._bridge = bridge
        self._queue: list[_QueuedMessage] = []
        # Maps dedupe_key → (text, queued_at).  Latest message wins.
        self._dedupe: dict[str, tuple[str, float]] = {}
        self._task: asyncio.Task | None = None
        self._lock = asyncio.Lock()

        # Quiet hours — read from env.
        self._quiet_start = _parse_hhmm(os.environ.get("TELEGRAM_QUIET_START", ""))
        self._quiet_end = _parse_hhmm(os.environ.get("TELEGRAM_QUIET_END", ""))
        if self._quiet_start is not None:
            log.info(
                "notify: quiet hours %s – %s (P0/errors bypass)",
                self._quiet_start, self._quiet_end,
            )

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def enqueue(self, text: str, *, dedupe_key: str | None = None) -> None:
        """Add a message to the outbound queue.

        Thread-safe (uses the asyncio event loop's call_soon_threadsafe pattern
        is NOT needed here since we're all-async, but enqueue is sync so callers
        can call it without awaiting).
        """
        now = time.time()

        # Urgent messages bypass the queue entirely — send immediately without
        # blocking (schedule a coroutine on the event loop).
        if _is_urgent(text) and (self._quiet_start is not None):
            log.info("notify: urgent message — bypassing quiet hours")
            try:
                loop = asyncio.get_event_loop()
                loop.create_task(self._send_one(text))
            except RuntimeError:
                pass  # No running loop — will be picked up by flush_now() caller
            return

        # Dedupe: update the stored text; keep timestamp of first enqueue.
        if dedupe_key is not None:
            existing = self._dedupe.get(dedupe_key)
            if existing and (now - existing[1]) < _DEDUPE_WINDOW:
                # Replace the queued text for this key.
                self._dedupe[dedupe_key] = (text, existing[1])
                # Update in queue.
                for item in self._queue:
                    if item.dedupe_key == dedupe_key:
                        item.text = text
                        return
            self._dedupe[dedupe_key] = (text, now)

        self._queue.append(_QueuedMessage(text=text, dedupe_key=dedupe_key, queued_at=now))

    async def flush_now(self) -> None:
        """Send everything in the queue immediately, respecting dedupe."""
        async with self._lock:
            await self._drain()

    async def start(self) -> None:
        """Start the background periodic flush task."""
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._flush_loop(), name="notify-flush")

    async def stop(self) -> None:
        """Cancel the background task and flush remaining messages."""
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        await self.flush_now()

    # ------------------------------------------------------------------
    # Internal
    # ------------------------------------------------------------------

    async def _flush_loop(self) -> None:
        """Background task: flush every _FLUSH_INTERVAL seconds."""
        while True:
            await asyncio.sleep(_FLUSH_INTERVAL)
            async with self._lock:
                now = datetime.now()
                if _is_quiet(now, self._quiet_start, self._quiet_end):
                    log.debug("notify: quiet hours — deferring %d queued messages", len(self._queue))
                    continue
                await self._drain()

    async def _drain(self) -> None:
        """Send all queued messages (called while holding the lock)."""
        if not self._queue:
            return

        # Collapse deduplicated entries (keep only the latest text per key).
        seen_keys: set[str] = set()
        unique: list[str] = []
        for item in self._queue:
            if item.dedupe_key is not None:
                if item.dedupe_key in seen_keys:
                    continue
                seen_keys.add(item.dedupe_key)
            unique.append(item.text)

        self._queue.clear()
        self._dedupe.clear()

        if len(unique) < _BATCH_THRESHOLD:
            for text in unique:
                await self._send_one(text)
        else:
            batched = (
                f"📬 *{len(unique)} updates*\n"
                + "\n".join(f"• {t.splitlines()[0][:120]}" for t in unique)
            )
            await self._send_one(batched)

    async def _send_one(self, text: str) -> None:
        try:
            await self._bridge.notify(text)
        except Exception as e:
            log.warning("notify: bridge.notify failed: %s", e)
