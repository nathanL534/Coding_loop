"""Tests that verify_diff FAILS when the diff touches protected files.

Uses real protected-files.txt from safety/ (read-only) via a tmp repo_root mock.
"""
from __future__ import annotations

import textwrap
from pathlib import Path

import pytest

from agent.skills.verifiers.verify_diff import verify_diff, _check_protected


# ---------------------------------------------------------------------------
# Unit tests on _check_protected (sync, no bridge)
# ---------------------------------------------------------------------------


def _make_protected_set() -> set[str]:
    """Return the protected paths as they appear in the real file."""
    # Read the actual protected-files.txt so tests stay in sync.
    protected_txt = (
        Path(__file__).resolve().parents[5]  # → Coding_loop/
        / "safety"
        / "protected-files.txt"
    )
    if not protected_txt.exists():
        # Fallback for CI environments without the full repo.
        return {
            "safety/budget.yaml",
            "safety/protected-files.txt",
            "safety/allowlist.yaml",
            "CLAUDE.md",
            "claude-bridge/src/bridge/budget.py",
            "agent/src/agent/safety_gate.py",
        }
    lines = protected_txt.read_text().splitlines()
    return {ln.strip() for ln in lines if ln.strip() and not ln.startswith("#")}


def _diff_touching(path: str, content: str = "x = 1") -> str:
    return textwrap.dedent(f"""\
        diff --git a/{path} b/{path}
        --- a/{path}
        +++ b/{path}
        @@ -1 +1 @@
        -{content}
        +{content} # modified
    """)


def test_touching_budget_yaml_fails() -> None:
    protected = _make_protected_set()
    diff = _diff_touching("safety/budget.yaml")
    result = _check_protected(diff, protected)
    assert not result["passed"]
    assert "safety/budget.yaml" in result["touched_protected"]


def test_touching_safety_gate_fails() -> None:
    protected = _make_protected_set()
    diff = _diff_touching("agent/src/agent/safety_gate.py")
    result = _check_protected(diff, protected)
    assert not result["passed"]
    assert "agent/src/agent/safety_gate.py" in result["touched_protected"]


def test_touching_claude_md_fails() -> None:
    protected = _make_protected_set()
    diff = _diff_touching("CLAUDE.md")
    result = _check_protected(diff, protected)
    assert not result["passed"]


def test_touching_bridge_budget_fails() -> None:
    protected = _make_protected_set()
    diff = _diff_touching("claude-bridge/src/bridge/budget.py")
    result = _check_protected(diff, protected)
    assert not result["passed"]


def test_safe_file_passes() -> None:
    protected = _make_protected_set()
    diff = _diff_touching("agent/src/agent/skills/new_skill.py")
    result = _check_protected(diff, protected)
    assert result["passed"]
    assert result["touched_protected"] == []


def test_multiple_files_one_protected() -> None:
    """If a diff touches one safe + one protected file, result must FAIL."""
    protected = _make_protected_set()
    diff = (
        _diff_touching("agent/src/agent/skills/new_skill.py")
        + "\n"
        + _diff_touching("safety/budget.yaml")
    )
    result = _check_protected(diff, protected)
    assert not result["passed"]
    assert "safety/budget.yaml" in result["touched_protected"]


# ---------------------------------------------------------------------------
# Integration: verify_diff returns fatal severity for protected file touch
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_verify_diff_fatal_on_protected(tmp_path: Path) -> None:
    """Full verify_diff must return severity=fatal when touching a protected file."""
    # Create minimal safety/protected-files.txt in tmp_path.
    safety_dir = tmp_path / "safety"
    safety_dir.mkdir()
    (safety_dir / "protected-files.txt").write_text("safety/budget.yaml\n")

    diff = _diff_touching("safety/budget.yaml", content="daily_limit: 5.00")

    result = await verify_diff(diff, repo_root=tmp_path)

    assert not result.passed
    assert result.severity == "fatal"
    assert "budget.yaml" in result.summary


@pytest.mark.asyncio
async def test_verify_diff_passes_for_safe_file(tmp_path: Path) -> None:
    """Clean diff on a non-protected .py file should pass (no bridge needed)."""
    safety_dir = tmp_path / "safety"
    safety_dir.mkdir()
    (safety_dir / "protected-files.txt").write_text("safety/budget.yaml\n")

    diff = textwrap.dedent("""\
        diff --git a/agent/new.py b/agent/new.py
        --- a/agent/new.py
        +++ b/agent/new.py
        @@ -0,0 +1,2 @@
        +def greet(name: str) -> str:
        +    return f"Hello, {name}"
    """)

    result = await verify_diff(diff, repo_root=tmp_path)

    assert result.passed
    assert result.severity == "info"
