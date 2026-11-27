"""Shared data model for all verifier return values."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class VerifyResult:
    """Structured result returned by every verifier.

    Attributes:
        passed:   True iff verification found no blocking issues.
        summary:  One-line description suitable for a Telegram digest.
        details:  Full structured sub-results from each check.
        severity: "info" | "warn" | "error" | "fatal"
                  info  — all clear, purely informational
                  warn  — soft issues; caller may proceed with care
                  error — hard issues found; caller should not proceed
                  fatal — verifier itself crashed; treat as unknown
    """

    passed: bool
    summary: str
    details: dict[str, Any] = field(default_factory=dict)
    severity: str = "info"

    def __post_init__(self) -> None:
        valid = {"info", "warn", "error", "fatal"}
        if self.severity not in valid:
            raise ValueError(f"severity must be one of {valid}, got {self.severity!r}")
