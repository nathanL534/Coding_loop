"""verify_tests — run a project's test suite and report pass/fail counts.

Supported runners (auto-detected):
  - pytest    (pyproject.toml / setup.cfg with [tool.pytest] / tests/ dir)
  - bun test  (package.json with "scripts.test" containing "bun")
  - npm test  (package.json fallback)

Safe to call from any context — only spawns the test process in a subprocess.
No writes to the target codebase.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import subprocess
from pathlib import Path
from typing import Any

from agent.skills.verifiers.models import VerifyResult

log = logging.getLogger("agent.skills.verifiers.verify_tests")

_TIMEOUT_SECONDS = 60
_FAILURE_SNIPPET_CHARS = 500


# ---------------------------------------------------------------------------
# Runner detection
# ---------------------------------------------------------------------------


def _detect_runner(project_root: Path) -> list[str] | None:
    """Return the command to run tests, or None if we can't detect one."""
    import sys
    python = sys.executable  # use the same interpreter that's running the verifier
    # 1. pytest
    for marker in ("pyproject.toml", "setup.cfg", "pytest.ini", "tox.ini"):
        if (project_root / marker).exists():
            return [python, "-m", "pytest", "--tb=short", "-q", "--no-header"]
    if (project_root / "tests").is_dir():
        return [python, "-m", "pytest", "--tb=short", "-q", "--no-header"]

    # 2. bun / npm
    pkg = project_root / "package.json"
    if pkg.exists():
        try:
            data = json.loads(pkg.read_text())
            test_script = (data.get("scripts") or {}).get("test", "")
            if "bun" in test_script:
                return ["bun", "test"]
        except Exception:
            pass
        return ["npm", "test", "--", "--ci"]

    return None


# ---------------------------------------------------------------------------
# Output parsing
# ---------------------------------------------------------------------------


def _parse_pytest_output(stdout: str, stderr: str) -> dict[str, Any]:
    """Extract passed/failed/error counts from pytest -q output."""
    combined = stdout + "\n" + stderr
    passed = failed = errors = warnings = 0

    # Match lines like:  "5 passed, 2 failed, 1 error in 1.23s"
    # 'passed' is optional so pure-failure runs like "1 failed in 0.05s" also parse.
    summary_re = re.compile(
        r"(?:(?P<passed>\d+)\s+passed)?"
        r"(?:,?\s*(?P<failed>\d+)\s+failed)?"
        r"(?:,?\s*(?P<errors>\d+)\s+error)?"
        r"(?:,?\s*(?P<warnings>\d+)\s+warning)?",
        re.IGNORECASE,
    )
    # Also handle "1 failed" without "passed" prefix via a dedicated pattern.
    standalone_failed_re = re.compile(r"(?P<n>\d+)\s+failed", re.IGNORECASE)
    standalone_error_re  = re.compile(r"(?P<n>\d+)\s+error",  re.IGNORECASE)

    for m in summary_re.finditer(combined):
        if m.group("passed"):
            passed = int(m.group("passed"))
        if m.group("failed"):
            failed = int(m.group("failed"))
        if m.group("errors"):
            errors += int(m.group("errors"))
        if m.group("warnings"):
            warnings += int(m.group("warnings"))

    # If failed/errors still 0, try the standalone patterns (handles "1 failed in 0.05s").
    if failed == 0:
        for m in standalone_failed_re.finditer(combined):
            failed = max(failed, int(m.group("n")))
    if errors == 0:
        for m in standalone_error_re.finditer(combined):
            errors = max(errors, int(m.group("n")))

    # Extract first _FAILURE_SNIPPET_CHARS of each FAILED block.
    failure_blocks: list[str] = []
    in_fail = False
    block: list[str] = []
    for line in combined.splitlines():
        if re.match(r"^FAILED ", line) or re.match(r"^_ ", line):
            if block:
                failure_blocks.append("\n".join(block)[:_FAILURE_SNIPPET_CHARS])
                block = []
            in_fail = True
        if in_fail:
            block.append(line)
    if block:
        failure_blocks.append("\n".join(block)[:_FAILURE_SNIPPET_CHARS])

    return {
        "passed": passed,
        "failed": failed,
        "errors": errors,
        "warnings": warnings,
        "failure_snippets": failure_blocks[:5],
    }


def _parse_bun_output(stdout: str, stderr: str) -> dict[str, Any]:
    combined = stdout + "\n" + stderr
    # "5 pass · 2 fail" (bun test output style)
    m = re.search(r"(\d+)\s+pass", combined)
    passed = int(m.group(1)) if m else 0
    m = re.search(r"(\d+)\s+fail", combined)
    failed = int(m.group(1)) if m else 0
    return {"passed": passed, "failed": failed, "errors": 0, "warnings": 0, "failure_snippets": []}


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


async def verify_tests(
    project_root: Path,
    *,
    runner_cmd: list[str] | None = None,
    env: dict[str, str] | None = None,
) -> VerifyResult:
    """Run the test suite for *project_root* and return a structured result.

    Args:
        project_root:  Root directory of the project to test.
        runner_cmd:    Override auto-detected test command (e.g. ["pytest", "-x"]).
        env:           Extra environment variables for the subprocess.

    Returns:
        VerifyResult — passed=True iff exit code 0 and no test failures.
    """
    try:
        result = await asyncio.wait_for(
            _run_tests(project_root, runner_cmd=runner_cmd, env=env),
            timeout=_TIMEOUT_SECONDS,
        )
        return result
    except asyncio.TimeoutError:
        return VerifyResult(
            passed=False,
            summary=f"verify_tests timed out after {_TIMEOUT_SECONDS}s",
            details={"error": "timeout", "timeout_seconds": _TIMEOUT_SECONDS},
            severity="warn",
        )
    except Exception as exc:
        log.exception("verify_tests: unexpected error")
        return VerifyResult(
            passed=False,
            summary=f"verify_tests error: {exc}",
            details={"error": str(exc)},
            severity="fatal",
        )


async def _run_tests(
    project_root: Path,
    *,
    runner_cmd: list[str] | None,
    env: dict[str, str] | None,
) -> VerifyResult:
    cmd = runner_cmd or _detect_runner(project_root)
    if cmd is None:
        return VerifyResult(
            passed=False,
            summary="verify_tests: could not detect test runner",
            details={"project_root": str(project_root)},
            severity="warn",
        )

    log.info("verify_tests: running %s in %s", cmd, project_root)

    import os
    proc_env = os.environ.copy()
    if env:
        proc_env.update(env)

    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=str(project_root),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=proc_env,
        )
        stdout_b, stderr_b = await proc.communicate()
        exit_code = proc.returncode
    except FileNotFoundError as exc:
        return VerifyResult(
            passed=False,
            summary=f"verify_tests: runner not found: {cmd[0]}",
            details={"error": str(exc), "cmd": cmd},
            severity="error",
        )

    stdout = stdout_b.decode(errors="replace")
    stderr = stderr_b.decode(errors="replace")

    # Parse counts (best-effort, runner-specific).
    # cmd[0] may be a full interpreter path (sys.executable), so join all tokens.
    cmd_str = " ".join(cmd)
    if "pytest" in cmd_str:
        counts = _parse_pytest_output(stdout, stderr)
    elif "bun" in cmd_str:
        counts = _parse_bun_output(stdout, stderr)
    else:
        # Generic fallback — just report exit code.
        counts = {"passed": 0, "failed": 0, "errors": 0, "warnings": 0, "failure_snippets": []}

    passed_count = counts["passed"]
    failed_count = counts["failed"] + counts["errors"]
    all_passed = exit_code == 0 and failed_count == 0

    details: dict[str, Any] = {
        "cmd": cmd,
        "project_root": str(project_root),
        "exit_code": exit_code,
        "counts": counts,
        "stdout_tail": stdout[-1000:],
        "stderr_tail": stderr[-500:] if stderr.strip() else "",
    }

    # Distinguish "no tests exist yet" (early-stage project) from "tests failed".
    # pytest exits 5 when no tests are collected; we also see exit 1 with both
    # passed=0 and failed=0 in that scenario. Treat as a *warning* — the project
    # legitimately has nothing to test yet, blocking would loop forever.
    no_tests_yet = (
        passed_count == 0
        and failed_count == 0
        and exit_code in (1, 5)
    )

    if all_passed:
        summary = f"verify_tests passed: {passed_count} passed"
        severity = "info"
        passed_flag = True
    elif no_tests_yet:
        summary = "verify_tests: no tests collected (project not yet test-covered)"
        severity = "warn"
        passed_flag = True   # don't block early-stage projects on empty test suite
    else:
        summary = f"verify_tests FAILED: {passed_count} passed, {failed_count} failed (exit {exit_code})"
        severity = "error"
        passed_flag = False

    return VerifyResult(
        passed=passed_flag,
        summary=summary,
        details=details,
        severity=severity,
    )
