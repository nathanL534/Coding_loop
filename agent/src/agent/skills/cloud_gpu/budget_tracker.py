"""Cloud GPU spend tracker — enforces daily and monthly caps.

This is separate from the bridge's Claude API budget. It tracks USD spent
on cloud GPU services (Modal, etc.) dispatched from the agent container.

State file: ~/.cloud-budget.json  (override via CLOUD_BUDGET_STATE env var)
Shape:
    {
        "day": "YYYY-MM-DD",
        "month_key": "YYYY-MM",
        "spent_today_usd": 0.0,
        "spent_this_month_usd": 0.0,
        "reservations": [{"id": "...", "amount": 0.0, "ts": 1234567890}]
    }

Concurrency: asyncio.Lock + atomic rename on write. Safe for a single-process
async loop. Not safe across multiple processes simultaneously.
"""
from __future__ import annotations

import asyncio
import json
import os
import time
import uuid
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any


# ─── Exceptions ────────────────────────────────────────────────────────────


class BudgetExceeded(Exception):
    """Raised when a reservation would push spend past a cap.

    Attributes:
        cap_type:  "daily" or "monthly"
        cap_usd:   the limit that was hit
        would_be:  what the total would be after the reservation
    """

    def __init__(self, cap_type: str, cap_usd: float, would_be: float) -> None:
        self.cap_type = cap_type
        self.cap_usd = cap_usd
        self.would_be = would_be
        super().__init__(
            f"{cap_type} cap ${cap_usd:.2f} would be exceeded "
            f"(projected ${would_be:.2f})"
        )


# ─── State helpers ─────────────────────────────────────────────────────────


def _today_str() -> str:
    return date.today().isoformat()


def _month_key() -> str:
    return date.today().strftime("%Y-%m")


def _empty_state() -> dict[str, Any]:
    return {
        "day": _today_str(),
        "month_key": _month_key(),
        "spent_today_usd": 0.0,
        "spent_this_month_usd": 0.0,
        "reservations": [],
    }


def _rolling_reserved(state: dict[str, Any]) -> float:
    """Sum of all outstanding (not yet settled) reservations."""
    return sum(r["amount"] for r in state.get("reservations", []))


# ─── Tracker class ─────────────────────────────────────────────────────────


class CloudBudgetTracker:
    """Track and enforce cloud GPU spend caps.

    Args:
        daily_cap_usd:   max USD per calendar day (default: $10)
        monthly_cap_usd: max USD per calendar month (default: $200)
        state_path:      path to the JSON state file
    """

    def __init__(
        self,
        *,
        daily_cap_usd: float = 10.0,
        monthly_cap_usd: float = 200.0,
        state_path: Path | None = None,
    ) -> None:
        self.daily_cap = daily_cap_usd
        self.monthly_cap = monthly_cap_usd

        if state_path is None:
            env_override = os.environ.get("CLOUD_BUDGET_STATE")
            if env_override:
                state_path = Path(env_override)
            else:
                state_path = Path.home() / ".cloud-budget.json"
        self._state_path = state_path

        self._lock = asyncio.Lock()

    # ── Internal I/O ──────────────────────────────────────────────────────

    def _load(self) -> dict[str, Any]:
        if not self._state_path.exists():
            return _empty_state()
        try:
            raw = self._state_path.read_text()
            state = json.loads(raw)
        except (json.JSONDecodeError, OSError):
            return _empty_state()

        # Roll over day / month if the file is stale.
        today = _today_str()
        this_month = _month_key()

        if state.get("day") != today:
            state["spent_today_usd"] = 0.0
            state["day"] = today
            # Also clear reservations on day rollover — they're ephemeral.
            state["reservations"] = []

        if state.get("month_key") != this_month:
            state["spent_this_month_usd"] = 0.0
            state["month_key"] = this_month

        return state

    def _save(self, state: dict[str, Any]) -> None:
        """Atomic write via temp file + rename (same filesystem)."""
        self._state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, indent=2))
        tmp.replace(self._state_path)

    # ── Public API ────────────────────────────────────────────────────────

    async def reserve(self, estimate_usd: float) -> str:
        """Reserve budget for an upcoming GPU job.

        Returns a reservation_id string. Call settle() when the job finishes.
        Raises BudgetExceeded if the estimate would push spend past a cap.
        """
        if estimate_usd < 0:
            raise ValueError(f"estimate_usd must be >= 0, got {estimate_usd}")

        async with self._lock:
            state = self._load()

            already_reserved = _rolling_reserved(state)
            spent_today = state["spent_today_usd"]
            spent_month = state["spent_this_month_usd"]

            projected_today = spent_today + already_reserved + estimate_usd
            projected_month = spent_month + already_reserved + estimate_usd

            if projected_today > self.daily_cap:
                raise BudgetExceeded("daily", self.daily_cap, projected_today)
            if projected_month > self.monthly_cap:
                raise BudgetExceeded("monthly", self.monthly_cap, projected_month)

            reservation_id = str(uuid.uuid4())
            state["reservations"].append(
                {
                    "id": reservation_id,
                    "amount": estimate_usd,
                    "ts": int(time.time()),
                }
            )
            self._save(state)

        return reservation_id

    async def settle(self, reservation_id: str, actual_usd: float) -> None:
        """Finalize a reservation: remove it and credit actual spend.

        If reservation_id is not found (e.g., already settled), we still
        add actual_usd to spent totals to avoid double-counting silently.
        Caller should pass actual_usd=0.0 on job failure / cancel.
        """
        if actual_usd < 0:
            raise ValueError(f"actual_usd must be >= 0, got {actual_usd}")

        async with self._lock:
            state = self._load()

            # Remove the reservation (if present).
            before = len(state.get("reservations", []))
            state["reservations"] = [
                r for r in state.get("reservations", [])
                if r["id"] != reservation_id
            ]

            # Add actual spend.
            state["spent_today_usd"] = round(
                state["spent_today_usd"] + actual_usd, 6
            )
            state["spent_this_month_usd"] = round(
                state["spent_this_month_usd"] + actual_usd, 6
            )

            self._save(state)

    async def snapshot(self) -> dict[str, Any]:
        """Return a copy of the current state (thread-safe read)."""
        async with self._lock:
            state = self._load()
        return {
            "day": state["day"],
            "month_key": state["month_key"],
            "spent_today_usd": state["spent_today_usd"],
            "spent_this_month_usd": state["spent_this_month_usd"],
            "daily_cap_usd": self.daily_cap,
            "monthly_cap_usd": self.monthly_cap,
            "pending_reservations": len(state.get("reservations", [])),
            "pending_reserved_usd": _rolling_reserved(state),
        }
