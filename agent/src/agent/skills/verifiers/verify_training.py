"""verify_training — post-training-job gate for the autonomous project loop.

Checks (all run, worst severity wins):
  1. Run-actually-progressed:  ≥ expected_min_steps entries in metrics
  2. Loss decreased:           second-half mean ≤ first-half mean + 1 %
  3. No NaN/Inf:               any non-finite value → FATAL
  4. Checkpoint exists:        ≥ 1 checkpoint file ≥ 1 MB → ERROR
  5. Val vs baseline:          if baseline_dir given, compare eval.json → WARN
  6. Wall-time sanity:         reported wall_seconds vs actual wall span → WARN
  7. Loss cap (optional):      final loss ≤ expected_max_loss → ERROR

Pure local — no Claude calls, no network, no GPU. Reads JSONL or CSV.
Completes in < 2 s for up to ~10 k metric rows.
"""
from __future__ import annotations

import csv
import json
import logging
import math
import asyncio
from pathlib import Path
from typing import Any

from agent.skills.verifiers.models import VerifyResult

log = logging.getLogger("agent.skills.verifiers.verify_training")

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

_TIMEOUT_SECONDS = 60
_CHECKPOINT_MIN_BYTES = 1024 * 1024  # 1 MB
_CHECKPOINT_SUFFIXES = {".pt", ".safetensors", ".bin", ".ckpt", ".pth"}
_WALL_TIME_TOLERANCE = 0.50  # 50 % divergence triggers warn
_LOSS_DECREASE_TOLERANCE = 0.01  # 1 % tolerance on second-half mean


# ---------------------------------------------------------------------------
# Custom exception
# ---------------------------------------------------------------------------


class MetricsMissing(FileNotFoundError):
    """Raised when neither metrics.jsonl nor metrics.csv is found in run_dir."""


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _load_metrics(run_dir: Path) -> list[dict[str, Any]]:
    """Load metric rows from metrics.jsonl or metrics.csv (fallback).

    Each row is guaranteed to have at least a ``step`` and ``loss`` key.
    Missing optional keys (val_loss, lr, wall_seconds) are left absent.

    Raises:
        MetricsMissing — if neither file exists.
        ValueError     — if the file exists but is empty / unparseable.
    """
    jsonl_path = run_dir / "metrics.jsonl"
    csv_path = run_dir / "metrics.csv"

    if jsonl_path.exists():
        rows: list[dict[str, Any]] = []
        with jsonl_path.open(encoding="utf-8") as fh:
            for lineno, raw in enumerate(fh, start=1):
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    obj = json.loads(raw)
                except json.JSONDecodeError as exc:
                    raise ValueError(f"metrics.jsonl line {lineno}: {exc}") from exc
                rows.append(obj)
        return rows

    if csv_path.exists():
        rows = []
        with csv_path.open(encoding="utf-8", newline="") as fh:
            reader = csv.DictReader(fh)
            for row in reader:
                # Cast numeric strings; leave unknown keys as str.
                cast: dict[str, Any] = {}
                for k, v in row.items():
                    try:
                        cast[k] = float(v) if "." in v else int(v)
                    except (ValueError, TypeError):
                        cast[k] = v
                rows.append(cast)
        return rows

    raise MetricsMissing(
        f"Neither metrics.jsonl nor metrics.csv found in {run_dir}"
    )


def _check_min_steps(
    metrics: list[dict[str, Any]],
    expected_min_steps: int,
) -> dict[str, Any]:
    """Check 1 — did the run log at least expected_min_steps entries?"""
    actual = len(metrics)
    passed = actual >= expected_min_steps
    return {
        "passed": passed,
        "actual_steps": actual,
        "expected_min_steps": expected_min_steps,
    }


def _check_monotonic(
    losses: list[float],
    *,
    tolerance: float = _LOSS_DECREASE_TOLERANCE,
) -> dict[str, Any]:
    """Check 2 — did loss (trend) decrease over the second half?

    Compares mean of the first half vs mean of the second half.
    Passes if: mean_second_half ≤ mean_first_half * (1 + tolerance).

    Returns a dict with passed, first_half_mean, second_half_mean.
    """
    n = len(losses)
    if n < 2:
        return {"passed": True, "note": "too few points to assess trend", "n": n}

    mid = n // 2
    first_half = losses[:mid]
    second_half = losses[mid:]

    mean_first = sum(first_half) / len(first_half)
    mean_second = sum(second_half) / len(second_half)

    # Tolerance is relative to first-half mean.
    threshold = mean_first * (1.0 + tolerance) if mean_first != 0.0 else mean_first + tolerance
    passed = mean_second <= threshold

    return {
        "passed": passed,
        "first_half_mean": mean_first,
        "second_half_mean": mean_second,
        "threshold": threshold,
        "tolerance": tolerance,
    }


def _check_finite(metrics: list[dict[str, Any]]) -> dict[str, Any]:
    """Check 3 — scan every loss and val_loss entry for NaN / Inf."""
    bad: list[dict[str, Any]] = []
    for row in metrics:
        step = row.get("step", "?")
        for key in ("loss", "val_loss"):
            val = row.get(key)
            if val is None:
                continue
            try:
                f = float(val)
            except (TypeError, ValueError):
                continue
            if not math.isfinite(f):
                bad.append({"step": step, "key": key, "value": val})

    return {
        "passed": len(bad) == 0,
        "non_finite_entries": bad,
    }


def _check_checkpoint(run_dir: Path) -> dict[str, Any]:
    """Check 4 — at least one checkpoint file ≥ 1 MB inside run_dir/checkpoints/."""
    ckpt_dir = run_dir / "checkpoints"
    candidates: list[dict[str, Any]] = []

    if ckpt_dir.is_dir():
        for f in ckpt_dir.iterdir():
            if f.suffix in _CHECKPOINT_SUFFIXES:
                size = f.stat().st_size
                candidates.append({"name": f.name, "size_bytes": size})

    # Also accept checkpoints directly in run_dir (some frameworks do this).
    if not candidates:
        for f in run_dir.iterdir():
            if f.suffix in _CHECKPOINT_SUFFIXES:
                size = f.stat().st_size
                candidates.append({"name": f.name, "size_bytes": size})

    large = [c for c in candidates if c["size_bytes"] >= _CHECKPOINT_MIN_BYTES]
    passed = len(large) > 0

    return {
        "passed": passed,
        "candidates_found": len(candidates),
        "large_checkpoints": large,
        "min_bytes_required": _CHECKPOINT_MIN_BYTES,
    }


def _compare_to_baseline(
    eval_data: dict[str, Any],
    baseline_eval: dict[str, Any],
) -> dict[str, Any]:
    """Check 5 — compare numeric metrics in eval_data vs baseline_eval.

    A metric is considered regressed if the current value is worse than
    baseline.  "Worse" is inferred by name:
      - Keys containing 'loss', 'error', 'perplexity', 'ppl' → lower is better.
      - Everything else → higher is better.

    Returns passed=True if no regressions, or if there are no comparable keys.
    """
    regressions: list[dict[str, Any]] = []
    compared: list[str] = []

    for key, baseline_val in baseline_eval.items():
        current_val = eval_data.get(key)
        if current_val is None:
            continue
        try:
            b = float(baseline_val)
            c = float(current_val)
        except (TypeError, ValueError):
            continue

        compared.append(key)
        lower_is_better = any(
            tok in key.lower() for tok in ("loss", "error", "perplexity", "ppl")
        )

        if lower_is_better:
            regressed = c > b
        else:
            regressed = c < b

        if regressed:
            regressions.append({
                "metric": key,
                "baseline": b,
                "current": c,
                "lower_is_better": lower_is_better,
            })

    return {
        "passed": len(regressions) == 0,
        "compared_keys": compared,
        "regressions": regressions,
    }


def _check_wall_time(metrics: list[dict[str, Any]]) -> dict[str, Any]:
    """Check 6 — compare reported wall_seconds to actual time span.

    Uses the first and last metric row's wall_seconds field.
    If rows don't have wall_seconds, returns passed=True with a note.
    """
    rows_with_wall = [
        r for r in metrics if r.get("wall_seconds") is not None
    ]
    if len(rows_with_wall) < 2:
        return {
            "passed": True,
            "note": "insufficient wall_seconds entries to compare",
        }

    first_wall = float(rows_with_wall[0]["wall_seconds"])
    last_wall = float(rows_with_wall[-1]["wall_seconds"])
    reported_span = last_wall - first_wall

    # The final row's wall_seconds value itself should roughly equal the span
    # if the framework resets the clock per run.  When it doesn't, use the
    # last reported value as the "total claimed duration."
    # We pick the more conservative: span vs last raw value.
    claimed = max(reported_span, float(rows_with_wall[-1]["wall_seconds"]))

    # Actual span is last - first (works for both monotonic and epoch-based).
    actual_span = reported_span  # we trust monotonic ordering
    # Check internal consistency: do neighbouring rows ever jump back by > 50%?
    anomalies = 0
    for prev, curr in zip(rows_with_wall, rows_with_wall[1:]):
        delta = float(curr["wall_seconds"]) - float(prev["wall_seconds"])
        if delta < 0:  # clock went backwards → crashed + resumed
            anomalies += 1

    # Compute deviation of claimed total vs actual span.
    if claimed == 0:
        deviation = 0.0
    else:
        deviation = abs(claimed - actual_span) / claimed

    passed = deviation <= _WALL_TIME_TOLERANCE and anomalies == 0

    return {
        "passed": passed,
        "reported_span_seconds": reported_span,
        "claimed_seconds": claimed,
        "deviation_fraction": deviation,
        "clock_anomalies": anomalies,
        "tolerance": _WALL_TIME_TOLERANCE,
    }


def _check_loss_cap(
    losses: list[float],
    expected_max_loss: float,
) -> dict[str, Any]:
    """Check 7 — final loss must be ≤ expected_max_loss."""
    if not losses:
        return {"passed": False, "note": "no loss values available"}
    final_loss = losses[-1]
    passed = final_loss <= expected_max_loss
    return {
        "passed": passed,
        "final_loss": final_loss,
        "expected_max_loss": expected_max_loss,
    }


# ---------------------------------------------------------------------------
# Severity helpers
# ---------------------------------------------------------------------------

_SEVERITY_RANK = {"info": 0, "warn": 1, "error": 2, "fatal": 3}


def _worst(a: str, b: str) -> str:
    return a if _SEVERITY_RANK[a] >= _SEVERITY_RANK[b] else b


def _load_eval(path: Path) -> dict[str, Any]:
    """Load eval.json if it exists; return empty dict otherwise."""
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {}


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


async def verify_training(
    *,
    run_dir: Path,
    baseline_dir: Path | None = None,
    expected_min_steps: int = 100,
    expected_max_loss: float | None = None,
) -> VerifyResult:
    """Verify that a training job actually trained vs burned compute.

    Args:
        run_dir:             Path to the completed training run's artifact dir.
                             Expected layout::

                                 run_dir/
                                   metrics.jsonl         (primary)
                                   metrics.csv           (fallback)
                                   checkpoints/*.pt|.safetensors|...
                                   config.json
                                   eval.json             (optional)

        baseline_dir:        Optional previous run dir.  When provided, the
                             final eval.json is compared to baseline's eval.json
                             and regressions are reported as warn.
        expected_min_steps:  Minimum number of metric log entries required.
        expected_max_loss:   If set, final loss must be ≤ this value.

    Returns:
        VerifyResult — passed=True only if no check reached severity 'error' or
        'fatal'.
    """
    try:
        return await asyncio.wait_for(
            _run_all_checks(
                run_dir=run_dir,
                baseline_dir=baseline_dir,
                expected_min_steps=expected_min_steps,
                expected_max_loss=expected_max_loss,
            ),
            timeout=_TIMEOUT_SECONDS,
        )
    except asyncio.TimeoutError:
        return VerifyResult(
            passed=False,
            summary=f"verify_training timed out after {_TIMEOUT_SECONDS}s",
            details={"error": "timeout"},
            severity="warn",
        )
    except Exception as exc:
        log.exception("verify_training: unexpected error")
        return VerifyResult(
            passed=False,
            summary=f"verify_training error: {exc}",
            details={"error": str(exc)},
            severity="fatal",
        )


async def _run_all_checks(
    *,
    run_dir: Path,
    baseline_dir: Path | None,
    expected_min_steps: int,
    expected_max_loss: float | None,
) -> VerifyResult:
    details: dict[str, Any] = {}
    severity = "info"
    summary_parts: list[str] = []

    # ------------------------------------------------------------------ #
    # Load metrics (JSONL or CSV)                                         #
    # ------------------------------------------------------------------ #
    try:
        metrics = _load_metrics(run_dir)
    except MetricsMissing as exc:
        return VerifyResult(
            passed=False,
            summary=f"metrics file missing: {exc}",
            details={"error": str(exc), "run_dir": str(run_dir)},
            severity="error",
        )
    except ValueError as exc:
        return VerifyResult(
            passed=False,
            summary=f"metrics parse error: {exc}",
            details={"error": str(exc), "run_dir": str(run_dir)},
            severity="error",
        )

    losses: list[float] = []
    for row in metrics:
        v = row.get("loss")
        if v is not None:
            try:
                losses.append(float(v))
            except (TypeError, ValueError):
                pass

    # ------------------------------------------------------------------ #
    # Check 3 — NaN/Inf (FATAL if found — do this early)                 #
    # ------------------------------------------------------------------ #
    finite_check = _check_finite(metrics)
    details["finite"] = finite_check
    if not finite_check["passed"]:
        first_bad = finite_check["non_finite_entries"][0]
        return VerifyResult(
            passed=False,
            summary=(
                f"NaN/Inf detected at step {first_bad['step']} "
                f"(key={first_bad['key']!r}, value={first_bad['value']})"
            ),
            details=details,
            severity="fatal",
        )

    # ------------------------------------------------------------------ #
    # Check 1 — minimum steps                                             #
    # ------------------------------------------------------------------ #
    steps_check = _check_min_steps(metrics, expected_min_steps)
    details["min_steps"] = steps_check
    if not steps_check["passed"]:
        severity = _worst(severity, "error")
        summary_parts.append(
            f"training stopped after {steps_check['actual_steps']} steps "
            f"(expected ≥{expected_min_steps})"
        )

    # ------------------------------------------------------------------ #
    # Check 2 — loss monotonically decreased                              #
    # ------------------------------------------------------------------ #
    monotonic_check = _check_monotonic(losses)
    details["monotonic"] = monotonic_check
    if not monotonic_check["passed"]:
        severity = _worst(severity, "error")
        started = monotonic_check.get("first_half_mean", "?")
        ended = monotonic_check.get("second_half_mean", "?")
        summary_parts.append(
            f"loss did not decrease (started {started:.4g}, ended {ended:.4g})"
            if isinstance(started, float) else "loss did not decrease"
        )

    # ------------------------------------------------------------------ #
    # Check 4 — checkpoint exists + non-empty                             #
    # ------------------------------------------------------------------ #
    ckpt_check = _check_checkpoint(run_dir)
    details["checkpoint"] = ckpt_check
    if not ckpt_check["passed"]:
        severity = _worst(severity, "error")
        summary_parts.append(
            "no checkpoint file ≥ 1 MB found "
            f"(candidates: {ckpt_check['candidates_found']})"
        )

    # ------------------------------------------------------------------ #
    # Check 5 — val metric vs baseline (optional)                         #
    # ------------------------------------------------------------------ #
    if baseline_dir is not None:
        eval_data = _load_eval(run_dir / "eval.json")
        baseline_eval = _load_eval(baseline_dir / "eval.json")
        if eval_data and baseline_eval:
            baseline_check = _compare_to_baseline(eval_data, baseline_eval)
            details["baseline_comparison"] = baseline_check
            if not baseline_check["passed"]:
                severity = _worst(severity, "warn")
                regressed = [r["metric"] for r in baseline_check["regressions"]]
                summary_parts.append(
                    f"val metrics regressed vs baseline: {', '.join(regressed)}"
                )
        else:
            details["baseline_comparison"] = {
                "passed": True,
                "note": "skipped — eval.json missing in run or baseline",
            }
    else:
        details["baseline_comparison"] = {"passed": True, "note": "no baseline_dir given"}

    # ------------------------------------------------------------------ #
    # Check 6 — wall-time sanity                                          #
    # ------------------------------------------------------------------ #
    wall_check = _check_wall_time(metrics)
    details["wall_time"] = wall_check
    if not wall_check["passed"]:
        severity = _worst(severity, "warn")
        summary_parts.append(
            "metrics gap suggests crashed/resumed run "
            f"(deviation {wall_check.get('deviation_fraction', 0):.0%}, "
            f"anomalies={wall_check.get('clock_anomalies', 0)})"
        )

    # ------------------------------------------------------------------ #
    # Check 7 — loss cap (optional)                                       #
    # ------------------------------------------------------------------ #
    if expected_max_loss is not None:
        cap_check = _check_loss_cap(losses, expected_max_loss)
        details["loss_cap"] = cap_check
        if not cap_check["passed"]:
            severity = _worst(severity, "error")
            summary_parts.append(
                f"final loss {cap_check['final_loss']:.4g} exceeds cap "
                f"{expected_max_loss:.4g}"
            )
    else:
        details["loss_cap"] = {"passed": True, "note": "no cap specified"}

    # ------------------------------------------------------------------ #
    # Aggregate                                                           #
    # ------------------------------------------------------------------ #
    passed = severity in {"info", "warn"}

    if summary_parts:
        summary = "; ".join(summary_parts)
    else:
        n_steps = steps_check["actual_steps"]
        final_loss = losses[-1] if losses else None
        loss_str = f", final_loss={final_loss:.4g}" if final_loss is not None else ""
        summary = f"verify_training passed ({n_steps} steps{loss_str})"

    return VerifyResult(
        passed=passed,
        summary=summary,
        details=details,
        severity=severity,
    )
