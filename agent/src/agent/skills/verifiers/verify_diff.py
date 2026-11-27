"""verify_diff — static gate for a proposed git diff.

Checks (in order — first fatal finding short-circuits the rest):
  1. Protected-file touch: any path in safety/protected-files.txt → FATAL
  2. Secret detection:     regex scan for common secret patterns → ERROR
  3. Syntax check:         py_compile on changed .py files → ERROR
  4. Intent match:         bridge Claude call → YES/NO/PARTIAL judgement → WARN/PASS

Each check is independent and contributes to `details`. The verifier returns
the worst severity seen.

Safe to call from any context — no writes, no side effects.
"""
from __future__ import annotations

import asyncio
import logging
import re
import subprocess
import tempfile
import textwrap
from pathlib import Path
from typing import Any

from agent.skills.verifiers.models import VerifyResult

log = logging.getLogger("agent.skills.verifiers.verify_diff")

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

# Wall-clock budget per call (seconds). If we overrun, return warn+False.
_TIMEOUT_SECONDS = 60

# Cost cap passed to bridge for the intent-match sub-call.
_BRIDGE_COST_CAP = 0.10

# Regexes for common secret patterns. Order matters — most specific first.
_SECRET_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("AWS access key",       re.compile(r"AKIA[0-9A-Z]{16}")),
    ("AWS secret key",       re.compile(r"(?i)aws.{0,20}secret.{0,20}['\"][0-9a-zA-Z/+]{40}['\"]")),
    ("Anthropic API key",    re.compile(r"sk-ant-[a-zA-Z0-9\-_]{20,}")),
    ("OpenAI API key",       re.compile(r"sk-[a-zA-Z0-9\-_]{20,}")),
    ("Generic API key",      re.compile(r"(?i)(api[_\-]?key|apikey)\s*[:=]\s*['\"]?[a-zA-Z0-9_\-]{20,}['\"]?")),
    ("OAuth token",          re.compile(r"(?i)(oauth|access)[_\-]?token\s*[:=]\s*['\"]?[a-zA-Z0-9_\-\.]{20,}['\"]?")),
    ("Bearer token",         re.compile(r"(?i)bearer\s+[a-zA-Z0-9\-_\.]{20,}")),
    ("Generic password",     re.compile(r"(?i)password\s*[:=]\s*['\"][^'\"]{8,}['\"]")),
    ("Private key header",   re.compile(r"-----BEGIN (RSA |EC |OPENSSH )?PRIVATE KEY-----")),
    ("Telegram bot token",   re.compile(r"\d{9,10}:[a-zA-Z0-9_\-]{35}")),
    ("Twilio auth token",    re.compile(r"(?i)twilio.{0,20}(auth|token).{0,20}[a-f0-9]{32}")),
    ("GitHub token",         re.compile(r"gh[pousr]_[a-zA-Z0-9]{36}")),
    ("Stripe secret key",    re.compile(r"sk_(live|test)_[a-zA-Z0-9]{20,}")),
    ("SendGrid key",         re.compile(r"SG\.[a-zA-Z0-9_\-]{22}\.[a-zA-Z0-9_\-]{43}")),
]

# Intent-match system prompt.
_INTENT_SYSTEM = textwrap.dedent("""\
    You are a code-review assistant. Your only job is to decide whether a git diff
    matches a stated intent. Be concise. Reply with exactly one of:
      YES   — the diff clearly implements what the intent describes
      NO    — the diff does something materially different from the intent
      PARTIAL — the diff partially matches but is incomplete or does unrelated things

    After the verdict, add a single sentence explaining your reasoning.
    Example: "YES — adds the retry loop exactly as described."
""")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _load_protected_paths(repo_root: Path) -> set[str]:
    """Read safety/protected-files.txt and return a set of normalised path strings."""
    pfile = repo_root / "safety" / "protected-files.txt"
    if not pfile.exists():
        log.warning("verify_diff: protected-files.txt not found at %s", pfile)
        return set()
    lines = pfile.read_text().splitlines()
    return {ln.strip() for ln in lines if ln.strip() and not ln.startswith("#")}


def _extract_changed_files(diff_text: str) -> list[str]:
    """Pull file paths from unified diff '--- a/...' / '+++ b/...' headers."""
    paths: list[str] = []
    for line in diff_text.splitlines():
        if line.startswith("+++ b/"):
            path = line[6:].strip()
            if path and path != "/dev/null":
                paths.append(path)
    return paths


def _check_protected(diff_text: str, protected: set[str]) -> dict[str, Any]:
    """Return check result: whether any protected file appears in the diff."""
    changed = _extract_changed_files(diff_text)
    touched = [f for f in changed if f in protected]
    return {
        "passed": len(touched) == 0,
        "touched_protected": touched,
        "changed_files": changed,
    }


def _check_secrets(diff_text: str) -> dict[str, Any]:
    """Scan added lines (+...) for secret patterns. Returns findings list."""
    findings: list[dict[str, str]] = []
    added_lines = [ln[1:] for ln in diff_text.splitlines() if ln.startswith("+") and not ln.startswith("+++")]
    for i, line in enumerate(added_lines, start=1):
        for name, pattern in _SECRET_PATTERNS:
            m = pattern.search(line)
            if m:
                findings.append({
                    "pattern": name,
                    "line_number": i,
                    # Redact the match so the finding itself doesn't log a secret.
                    "snippet": line[:m.start()] + "***REDACTED***" + line[m.end():m.end() + 20],
                })
                break  # one finding per line is enough
    return {
        "passed": len(findings) == 0,
        "findings": findings,
    }


def _check_syntax(diff_text: str) -> dict[str, Any]:
    """Compile changed Python files extracted from the diff content.

    We write added lines for each changed .py file to a temp file and compile it.
    This is intentionally lightweight — not a full project build.
    """
    errors: list[dict[str, str]] = []
    files_checked: list[str] = []

    # Build a map: path -> list of added lines (the proposed new content)
    current_file: str | None = None
    file_lines: dict[str, list[str]] = {}

    for line in diff_text.splitlines():
        if line.startswith("+++ b/"):
            current_file = line[6:].strip()
            if current_file.endswith(".py") and current_file != "/dev/null":
                file_lines.setdefault(current_file, [])
        elif line.startswith("---"):
            continue
        elif line.startswith("@@"):
            continue
        elif line.startswith("+") and current_file and current_file.endswith(".py"):
            file_lines[current_file].append(line[1:])  # strip leading '+'

    for fpath, lines in file_lines.items():
        if not lines:
            continue
        files_checked.append(fpath)
        src = "\n".join(lines)
        with tempfile.NamedTemporaryFile(suffix=".py", mode="w", delete=False) as tmp:
            tmp.write(src)
            tmp_name = tmp.name
        try:
            result = subprocess.run(
                ["python", "-m", "py_compile", tmp_name],
                capture_output=True,
                text=True,
                timeout=10,
            )
            if result.returncode != 0:
                errors.append({"file": fpath, "error": (result.stderr or result.stdout).strip()[:300]})
        except subprocess.TimeoutExpired:
            errors.append({"file": fpath, "error": "py_compile timed out"})
        except FileNotFoundError:
            errors.append({"file": fpath, "error": "python interpreter not found"})
        finally:
            Path(tmp_name).unlink(missing_ok=True)

    return {
        "passed": len(errors) == 0,
        "files_checked": files_checked,
        "errors": errors,
    }


def _parse_intent_verdict(content: str) -> str:
    """Extract YES/NO/PARTIAL from the first word of a bridge response."""
    first_word = content.strip().split()[0].upper() if content.strip() else ""
    if first_word in ("YES", "NO", "PARTIAL"):
        return first_word
    # Fall back to keyword scan.
    upper = content.upper()
    for kw in ("YES", "PARTIAL", "NO"):
        if kw in upper:
            return kw
    return "UNKNOWN"


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


async def verify_diff(
    diff_text: str,
    *,
    intent: str | None = None,
    repo_root: Path | None = None,
    bridge_client: Any | None = None,
) -> VerifyResult:
    """Verify a git diff against syntax, secrets, protected files, and intent.

    Args:
        diff_text:     Unified diff string (output of `git diff`).
        intent:        Optional description of what the change is supposed to do.
                       If provided and bridge_client is given, an intent-match
                       sub-call is made.
        repo_root:     Root of the target repo (to find protected-files.txt).
                       Defaults to the Coding_loop root inferred from this file's path.
        bridge_client: BridgeClient instance. Required for intent-match check.
                       If None, intent check is skipped.

    Returns:
        VerifyResult with passed=True only if ALL checks pass.
    """
    # Default repo root: walk up from this file's location to find safety/.
    if repo_root is None:
        here = Path(__file__).resolve()
        # Try to find the repo root by looking for safety/protected-files.txt
        for parent in here.parents:
            if (parent / "safety" / "protected-files.txt").exists():
                repo_root = parent
                break
        else:
            repo_root = here.parents[6]  # last-resort fallback

    try:
        result = await asyncio.wait_for(
            _run_all_checks(diff_text, intent=intent, repo_root=repo_root, bridge_client=bridge_client),
            timeout=_TIMEOUT_SECONDS,
        )
        return result
    except asyncio.TimeoutError:
        return VerifyResult(
            passed=False,
            summary="verify_diff timed out",
            details={"error": f"exceeded {_TIMEOUT_SECONDS}s wall-clock limit"},
            severity="warn",
        )
    except Exception as exc:
        log.exception("verify_diff: unexpected error")
        return VerifyResult(
            passed=False,
            summary=f"verify_diff error: {exc}",
            details={"error": str(exc)},
            severity="fatal",
        )


async def _run_all_checks(
    diff_text: str,
    *,
    intent: str | None,
    repo_root: Path,
    bridge_client: Any | None,
) -> VerifyResult:
    protected = _load_protected_paths(repo_root)

    # Run sync checks.
    protected_check = _check_protected(diff_text, protected)
    secrets_check = _check_secrets(diff_text)
    syntax_check = _check_syntax(diff_text)

    details: dict[str, Any] = {
        "protected_files": protected_check,
        "secrets": secrets_check,
        "syntax": syntax_check,
    }

    # Determine worst severity so far.
    if not protected_check["passed"]:
        # Touching a protected file is always fatal — no further checks needed.
        touched = protected_check["touched_protected"]
        return VerifyResult(
            passed=False,
            summary=f"FATAL: diff touches protected file(s): {', '.join(touched)}",
            details=details,
            severity="fatal",
        )

    errors_found = not secrets_check["passed"] or not syntax_check["passed"]

    # Intent check (async bridge call) — only if we have a bridge and an intent.
    intent_result: dict[str, Any] = {"skipped": True}
    if intent and bridge_client is not None:
        intent_result = await _check_intent(diff_text, intent, bridge_client)
        details["intent"] = intent_result
    else:
        details["intent"] = intent_result

    # Synthesise final result.
    intent_passed = intent_result.get("skipped") or intent_result.get("verdict") in ("YES", "PARTIAL")
    all_passed = not errors_found and intent_passed

    if not secrets_check["passed"]:
        findings = secrets_check["findings"]
        patterns = ", ".join(f["pattern"] for f in findings[:3])
        summary = f"SECRET detected: {patterns} ({len(findings)} finding(s))"
        severity = "error"
    elif not syntax_check["passed"]:
        errs = syntax_check["errors"]
        summary = f"Syntax error in {errs[0]['file']}: {errs[0]['error'][:80]}"
        severity = "error"
    elif not intent_passed and not intent_result.get("skipped"):
        verdict = intent_result.get("verdict", "UNKNOWN")
        reason = intent_result.get("reason", "")
        summary = f"Intent mismatch ({verdict}): {reason[:100]}"
        severity = "warn"
    else:
        checks_run = ["protected", "secrets", "syntax"]
        if not intent_result.get("skipped"):
            checks_run.append("intent")
        summary = f"verify_diff passed ({', '.join(checks_run)})"
        severity = "info"

    return VerifyResult(
        passed=all_passed,
        summary=summary,
        details=details,
        severity=severity,
    )


async def _check_intent(
    diff_text: str,
    intent: str,
    bridge_client: Any,
) -> dict[str, Any]:
    """Ask Claude whether the diff matches the stated intent."""
    diff_excerpt = diff_text[:3000]  # cap to avoid runaway token cost
    prompt = (
        f"## Stated intent\n{intent}\n\n"
        f"## Git diff (may be truncated)\n```diff\n{diff_excerpt}\n```\n\n"
        "Does this diff implement what the intent says?"
    )
    try:
        res = await bridge_client.complete(
            prompt=prompt,
            system=_INTENT_SYSTEM,
            task_id="issue-verify-diff-intent",
            cost_estimate_usd=_BRIDGE_COST_CAP,
        )
        verdict = _parse_intent_verdict(res.content)
        # Extract reason: everything after the first word.
        words = res.content.strip().split(None, 1)
        reason = words[1].strip() if len(words) > 1 else ""
        return {
            "verdict": verdict,
            "reason": reason,
            "cost_usd": res.cost_usd,
            "passed": verdict in ("YES", "PARTIAL"),
        }
    except Exception as exc:
        log.warning("verify_diff: intent bridge call failed: %s", exc)
        return {
            "verdict": "UNKNOWN",
            "reason": f"bridge error: {exc}",
            "passed": False,
            "error": str(exc),
        }
