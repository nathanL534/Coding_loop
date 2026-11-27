"""Tests for verify_training — all synthetic data, no GPUs, no network."""
from __future__ import annotations

import csv
import json
import math
from pathlib import Path
from typing import Any

import pytest

from agent.skills.verifiers.verify_training import (
    verify_training,
    _load_metrics,
    _check_monotonic,
    _check_finite,
    _compare_to_baseline,
    MetricsMissing,
)


# ---------------------------------------------------------------------------
# Helpers for building synthetic run dirs
# ---------------------------------------------------------------------------


def _write_metrics_jsonl(
    run_dir: Path,
    rows: list[dict[str, Any]],
) -> None:
    path = run_dir / "metrics.jsonl"
    with path.open("w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row) + "\n")


def _write_metrics_csv(
    run_dir: Path,
    rows: list[dict[str, Any]],
) -> None:
    if not rows:
        return
    path = run_dir / "metrics.csv"
    fieldnames = list(rows[0].keys())
    with path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)


def _make_checkpoint(run_dir: Path, size_bytes: int = 2 * 1024 * 1024) -> None:
    """Write a fake checkpoint file of the given size."""
    ckpt_dir = run_dir / "checkpoints"
    ckpt_dir.mkdir(parents=True, exist_ok=True)
    (ckpt_dir / "model.safetensors").write_bytes(b"\x00" * size_bytes)


def _good_metrics(n_steps: int = 200) -> list[dict[str, Any]]:
    """Return synthetic metrics with monotonically decreasing loss."""
    rows = []
    for i in range(n_steps):
        rows.append({
            "step": i,
            "loss": 2.0 - (i / n_steps) * 1.5,   # 2.0 → 0.5, monotone ↓
            "val_loss": 2.1 - (i / n_steps) * 1.4,
            "lr": 1e-4,
            "wall_seconds": float(i * 3),
        })
    return rows


def _diverged_metrics(n_steps: int = 200) -> list[dict[str, Any]]:
    """Loss decreases in first half, then shoots UP in second half."""
    rows = []
    for i in range(n_steps):
        if i < n_steps // 2:
            loss = 2.0 - (i / (n_steps // 2)) * 0.5   # 2.0 → 1.5
        else:
            loss = 1.5 + ((i - n_steps // 2) / (n_steps // 2)) * 3.0  # 1.5 → 4.5
        rows.append({"step": i, "loss": loss, "val_loss": None, "wall_seconds": float(i * 3)})
    return rows


# ---------------------------------------------------------------------------
# Unit tests for helpers
# ---------------------------------------------------------------------------


def test_check_monotonic_decreasing() -> None:
    losses = [2.0 - i * 0.01 for i in range(100)]  # perfectly decreasing
    result = _check_monotonic(losses)
    assert result["passed"] is True


def test_check_monotonic_increasing() -> None:
    losses = [1.0 + i * 0.05 for i in range(100)]  # going up
    result = _check_monotonic(losses)
    assert result["passed"] is False


def test_check_monotonic_single_point() -> None:
    result = _check_monotonic([1.5])
    assert result["passed"] is True  # can't assess with 1 point


def test_check_finite_clean() -> None:
    metrics = [{"step": i, "loss": 1.0 - i * 0.001} for i in range(10)]
    result = _check_finite(metrics)
    assert result["passed"] is True
    assert result["non_finite_entries"] == []


def test_check_finite_detects_nan() -> None:
    metrics = [
        {"step": 0, "loss": 1.0},
        {"step": 1, "loss": float("nan")},
        {"step": 2, "loss": 0.9},
    ]
    result = _check_finite(metrics)
    assert result["passed"] is False
    assert result["non_finite_entries"][0]["step"] == 1


def test_check_finite_detects_inf() -> None:
    metrics = [{"step": 0, "loss": float("inf")}]
    result = _check_finite(metrics)
    assert result["passed"] is False


def test_compare_to_baseline_improvement() -> None:
    current = {"val_loss": 0.5, "accuracy": 0.9}
    baseline = {"val_loss": 0.8, "accuracy": 0.7}
    result = _compare_to_baseline(current, baseline)
    assert result["passed"] is True
    assert result["regressions"] == []


def test_compare_to_baseline_regression() -> None:
    current = {"val_loss": 1.2, "accuracy": 0.6}
    baseline = {"val_loss": 0.8, "accuracy": 0.85}
    result = _compare_to_baseline(current, baseline)
    assert result["passed"] is False
    regressed_keys = {r["metric"] for r in result["regressions"]}
    assert "val_loss" in regressed_keys
    assert "accuracy" in regressed_keys


def test_load_metrics_missing_raises() -> None:
    import tempfile, os
    with tempfile.TemporaryDirectory() as td:
        with pytest.raises(MetricsMissing):
            _load_metrics(Path(td))


# ---------------------------------------------------------------------------
# Integration tests — verify_training end-to-end
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_passes_on_good_run(tmp_path: Path) -> None:
    """200 steps, monotone decreasing loss, valid checkpoint → passed=True."""
    _write_metrics_jsonl(tmp_path, _good_metrics(200))
    _make_checkpoint(tmp_path)

    result = await verify_training(run_dir=tmp_path, expected_min_steps=100)

    assert result.passed, f"Expected pass but got: {result.summary}\n{result.details}"
    assert result.severity in {"info", "warn"}
    assert "200" in result.summary or "passed" in result.summary


@pytest.mark.asyncio
async def test_fails_on_diverged_run(tmp_path: Path) -> None:
    """Loss goes UP in the second half → error."""
    _write_metrics_jsonl(tmp_path, _diverged_metrics(200))
    _make_checkpoint(tmp_path)

    result = await verify_training(run_dir=tmp_path, expected_min_steps=100)

    assert not result.passed
    assert result.severity == "error"
    assert "loss did not decrease" in result.summary


@pytest.mark.asyncio
async def test_fails_on_nan(tmp_path: Path) -> None:
    """A single NaN entry → fatal, short-circuits other checks."""
    rows = _good_metrics(200)
    rows[50]["loss"] = float("nan")
    _write_metrics_jsonl(tmp_path, rows)
    _make_checkpoint(tmp_path)

    result = await verify_training(run_dir=tmp_path, expected_min_steps=100)

    assert not result.passed
    assert result.severity == "fatal"
    assert "NaN/Inf" in result.summary
    assert "50" in result.summary  # step number in summary


@pytest.mark.asyncio
async def test_fails_on_too_few_steps(tmp_path: Path) -> None:
    """50 steps when expected_min_steps=100 → error."""
    _write_metrics_jsonl(tmp_path, _good_metrics(50))
    _make_checkpoint(tmp_path)

    result = await verify_training(run_dir=tmp_path, expected_min_steps=100)

    assert not result.passed
    assert result.severity == "error"
    assert "50" in result.summary


@pytest.mark.asyncio
async def test_fails_on_missing_checkpoint(tmp_path: Path) -> None:
    """Metrics look fine but no checkpoints → error."""
    _write_metrics_jsonl(tmp_path, _good_metrics(200))
    # Deliberately no checkpoint written.

    result = await verify_training(run_dir=tmp_path, expected_min_steps=100)

    assert not result.passed
    assert result.severity == "error"
    assert "checkpoint" in result.summary.lower()


@pytest.mark.asyncio
async def test_warns_on_baseline_regression(tmp_path: Path) -> None:
    """Current eval worse than baseline → warn, but still 'passed' (not fatal)."""
    baseline_dir = tmp_path / "baseline"
    run_dir = tmp_path / "current"
    baseline_dir.mkdir()
    run_dir.mkdir()

    _write_metrics_jsonl(run_dir, _good_metrics(200))
    _make_checkpoint(run_dir)

    # Baseline eval is better.
    (baseline_dir / "eval.json").write_text(
        json.dumps({"val_loss": 0.4, "accuracy": 0.95})
    )
    (run_dir / "eval.json").write_text(
        json.dumps({"val_loss": 0.9, "accuracy": 0.60})
    )

    result = await verify_training(
        run_dir=run_dir,
        baseline_dir=baseline_dir,
        expected_min_steps=100,
    )

    # Baseline regression → warn, but passed=True (intentional ablation allowed).
    assert result.passed is True
    assert result.severity == "warn"
    assert "regressed" in result.summary.lower()


@pytest.mark.asyncio
async def test_csv_fallback(tmp_path: Path) -> None:
    """metrics.csv works when no metrics.jsonl is present."""
    _write_metrics_csv(tmp_path, _good_metrics(150))
    _make_checkpoint(tmp_path)

    result = await verify_training(run_dir=tmp_path, expected_min_steps=100)

    assert result.passed, f"Expected pass but got: {result.summary}\n{result.details}"
    assert result.details["min_steps"]["actual_steps"] == 150


@pytest.mark.asyncio
async def test_severity_aggregation(tmp_path: Path) -> None:
    """Multiple issues (too few steps + no checkpoint) → worst severity wins (error)."""
    # Only 20 steps (expect ≥ 100) AND no checkpoint.
    _write_metrics_jsonl(tmp_path, _good_metrics(20))
    # No checkpoint written.

    result = await verify_training(run_dir=tmp_path, expected_min_steps=100)

    assert not result.passed
    # Both checks → error; worst should be error (not warn).
    assert result.severity == "error"
    # Both issues should appear in summary.
    assert "20" in result.summary  # too-few-steps
    assert "checkpoint" in result.summary.lower()


@pytest.mark.asyncio
async def test_loss_cap_exceeded(tmp_path: Path) -> None:
    """Final loss above expected_max_loss → error."""
    metrics = _good_metrics(200)  # final loss ≈ 0.5
    _write_metrics_jsonl(tmp_path, metrics)
    _make_checkpoint(tmp_path)

    result = await verify_training(
        run_dir=tmp_path,
        expected_min_steps=100,
        expected_max_loss=0.3,  # 0.5 > 0.3
    )

    assert not result.passed
    assert result.severity == "error"
    assert "cap" in result.summary.lower() or "exceeds" in result.summary.lower()


@pytest.mark.asyncio
async def test_missing_metrics_file(tmp_path: Path) -> None:
    """No metrics file at all → error with meaningful message."""
    _make_checkpoint(tmp_path)

    result = await verify_training(run_dir=tmp_path, expected_min_steps=100)

    assert not result.passed
    assert result.severity == "error"
    assert "missing" in result.summary.lower() or "metric" in result.summary.lower()
