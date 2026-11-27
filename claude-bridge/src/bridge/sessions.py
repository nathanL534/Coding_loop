"""On-disk session store — maps task_id → Claude session UUID.

State file: ~/.claude-bridge/sessions.json
Schema per entry:
    {
        "<task_id>": {
            "session_id": "<uuid>",
            "created_at": <epoch_float>,
            "last_used_at": <epoch_float>,
            "turns": <int>
        }
    }

Thread-safe via asyncio.Lock; fsync on every write.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from pathlib import Path

log = logging.getLogger("bridge.sessions")

_DEFAULT_STATE_DIR = Path.home() / ".claude-bridge"
_DEFAULT_STATE_FILE = _DEFAULT_STATE_DIR / "sessions.json"


class SessionStore:
    """Async, file-backed store mapping task_id → session UUID."""

    def __init__(self, path: Path | None = None) -> None:
        self._path = path or _DEFAULT_STATE_FILE
        self._lock = asyncio.Lock()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    async def get(self, task_id: str) -> str | None:
        """Return the session_id for task_id, or None if not found."""
        data = await self._read()
        entry = data.get(task_id)
        return entry["session_id"] if entry else None

    async def set(self, task_id: str, session_id: str) -> None:
        """Create or update the entry for task_id."""
        async with self._lock:
            data = await self._read_unlocked()
            now = time.time()
            existing = data.get(task_id, {})
            data[task_id] = {
                "session_id": session_id,
                "created_at": existing.get("created_at", now),
                "last_used_at": now,
                "turns": existing.get("turns", 0),
            }
            await self._write_unlocked(data)
        log.debug("sessions: set %s → %s", task_id, session_id)

    async def touch(self, task_id: str) -> None:
        """Increment turn counter and update last_used_at for task_id."""
        async with self._lock:
            data = await self._read_unlocked()
            if task_id not in data:
                return
            data[task_id]["last_used_at"] = time.time()
            data[task_id]["turns"] = data[task_id].get("turns", 0) + 1
            await self._write_unlocked(data)

    async def delete(self, task_id: str) -> None:
        """Remove the entry for task_id (GC on call end, etc.)."""
        async with self._lock:
            data = await self._read_unlocked()
            if task_id in data:
                del data[task_id]
                await self._write_unlocked(data)
                log.debug("sessions: deleted %s", task_id)

    async def prune(self, max_age_days: int = 7) -> int:
        """Delete entries older than max_age_days. Returns count removed."""
        cutoff = time.time() - max_age_days * 86400
        async with self._lock:
            data = await self._read_unlocked()
            before = len(data)
            data = {
                tid: entry
                for tid, entry in data.items()
                if entry.get("last_used_at", 0) >= cutoff
            }
            removed = before - len(data)
            if removed:
                await self._write_unlocked(data)
                log.info("sessions: pruned %d stale entries", removed)
        return removed

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    async def _read(self) -> dict:
        async with self._lock:
            return await self._read_unlocked()

    async def _read_unlocked(self) -> dict:
        """Read state file; return {} if missing or corrupt."""
        if not self._path.exists():
            return {}
        try:
            text = self._path.read_text(encoding="utf-8")
            return json.loads(text)
        except (json.JSONDecodeError, OSError) as exc:
            log.warning("sessions: could not read %s: %s — starting fresh", self._path, exc)
            return {}

    async def _write_unlocked(self, data: dict) -> None:
        """Write data to state file with fsync."""
        self._path.parent.mkdir(parents=True, exist_ok=True)
        # Write to a temp file then rename for atomicity.
        tmp = self._path.with_suffix(".tmp")
        try:
            text = json.dumps(data, indent=2)
            tmp.write_text(text, encoding="utf-8")
            # fsync the file before rename.
            with tmp.open("r+b") as fh:
                fh.flush()
                os.fsync(fh.fileno())
            tmp.rename(self._path)
        except OSError as exc:
            log.error("sessions: failed to write %s: %s", self._path, exc)
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            raise
