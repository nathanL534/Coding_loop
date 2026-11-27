"""Tests that verify_tests correctly runs pytest on a fixture project
and returns accurate pass/fail counts.
"""
from __future__ import annotations

import textwrap
from pathlib import Path

import pytest

from agent.skills.verifiers.verify_tests import verify_tests, _detect_runner, _parse_pytest_output


# ---------------------------------------------------------------------------
# Unit: runner detection
# ---------------------------------------------------------------------------


def test_detect_runner_finds_pyproject(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text("[project]\nname='x'\n")
    cmd = _detect_runner(tmp_path)
    assert cmd is not None
    assert "pytest" in " ".join(cmd)


def test_detect_runner_finds_tests_dir(tmp_path: Path) -> None:
    (tmp_path / "tests").mkdir()
    cmd = _detect_runner(tmp_path)
    assert cmd is not None


def test_detect_runner_returns_none_for_empty_dir(tmp_path: Path) -> None:
    cmd = _detect_runner(tmp_path)
    assert cmd is None


# ---------------------------------------------------------------------------
# Unit: pytest output parsing
# ---------------------------------------------------------------------------


def test_parse_all_passed() -> None:
    stdout = "2 passed in 0.05s"
    counts = _parse_pytest_output(stdout, "")
    assert counts["passed"] == 2
    assert counts["failed"] == 0


def test_parse_mixed() -> None:
    stdout = "3 passed, 1 failed in 0.10s"
    counts = _parse_pytest_output(stdout, "")
    assert counts["passed"] == 3
    assert counts["failed"] == 1


def test_parse_errors() -> None:
    stdout = "1 passed, 2 error in 0.10s"
    counts = _parse_pytest_output(stdout, "")
    assert counts["passed"] == 1
    assert counts["errors"] == 2


def test_parse_empty_output() -> None:
    counts = _parse_pytest_output("", "")
    assert counts["passed"] == 0
    assert counts["failed"] == 0


# ---------------------------------------------------------------------------
# Integration: verify_tests on the tiny in-tree fixture project
# ---------------------------------------------------------------------------

_FIXTURE_ROOT = Path(__file__).resolve().parents[2] / "fixtures" / "tiny_project"


@pytest.mark.asyncio
async def test_verify_tests_passes_on_fixture() -> None:
    """The tiny fixture project has 2 passing tests — verify_tests should pass."""
    if not _FIXTURE_ROOT.exists():
        pytest.skip("tiny_project fixture not found")

    result = await verify_tests(_FIXTURE_ROOT)
    assert result.passed, f"Expected pass but got: {result.summary}\n{result.details}"
    assert result.severity == "info"
    assert result.details["counts"]["passed"] >= 2
    assert result.details["counts"]["failed"] == 0


@pytest.mark.asyncio
async def test_verify_tests_fails_on_broken_project(tmp_path: Path) -> None:
    """A project with a failing test should return passed=False."""
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "__init__.py").write_text("")
    (tmp_path / "tests" / "test_broken.py").write_text(
        "def test_always_fails():\n    assert False, 'intentional failure'\n"
    )
    (tmp_path / "pyproject.toml").write_text(
        "[project]\nname='broken'\n[tool.pytest.ini_options]\ntestpaths=['tests']\n"
    )

    result = await verify_tests(tmp_path)
    assert not result.passed
    assert result.severity == "error"
    assert result.details["counts"]["failed"] >= 1


@pytest.mark.asyncio
async def test_verify_tests_no_runner_detected(tmp_path: Path) -> None:
    """Empty directory (no pyproject/tests/) returns warn, not crash."""
    result = await verify_tests(tmp_path)
    assert not result.passed
    assert result.severity == "warn"
    assert "runner" in result.summary.lower()


@pytest.mark.asyncio
async def test_verify_tests_custom_runner(tmp_path: Path) -> None:
    """caller-supplied runner_cmd is used instead of auto-detection."""
    # Use 'python -c pass' as a trivially-succeeding "test runner".
    result = await verify_tests(tmp_path, runner_cmd=["python", "-c", "pass"])
    # Exit code 0, but no pytest output → counts are 0/0.
    # passed is True because exit_code == 0 and failed_count == 0.
    assert result.passed
    assert result.details["exit_code"] == 0


@pytest.mark.asyncio
async def test_verify_tests_exit_code_reported(tmp_path: Path) -> None:
    """Non-zero exit code even without parseable output → passed=False."""
    result = await verify_tests(tmp_path, runner_cmd=["python", "-c", "import sys; sys.exit(1)"])
    assert not result.passed
    assert result.details["exit_code"] == 1


@pytest.mark.asyncio
async def test_verify_tests_summary_contains_counts(tmp_path: Path) -> None:
    """summary must mention pass counts."""
    result = await verify_tests(_FIXTURE_ROOT)
    if not _FIXTURE_ROOT.exists():
        pytest.skip("tiny_project fixture not found")
    assert "passed" in result.summary
