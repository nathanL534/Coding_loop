"""Closed-loop self-improvement skill.

Takes the highest-priority open issue from the Notion board, asks Claude
(via the bridge with tg-dev- tool grants) to propose a diff, verifies it,
applies it on a fresh branch, runs the test suite, commits, optionally
pushes and opens a draft PR, then pushes a Telegram digest.

Usage from heartbeat:
    from agent.skills.improve import run_improve_one_issue
    result = await run_improve_one_issue(bridge, board, store)

The loop is autonomous-but-supervised:
- Agent proposes and commits the fix.
- Nathan reviews the PR and merges manually (/yes <issue-id> marks resolved).
- Agent NEVER merges to main automatically.

Cost cap: $0.50 per run (one diff-proposal call + one intent-match call).
"""
from __future__ import annotations

import asyncio
import logging
import os
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

log = logging.getLogger("agent.skills.improve")

# ---------------------------------------------------------------------------
# Result type
# ---------------------------------------------------------------------------


@dataclass
class ImprovementResult:
    issue_id: str
    issue_title: str
    branch: str | None = None
    pr_url: str | None = None
    diff_verify_summary: str = ""
    test_verify_summary: str = ""
    status: str = "unknown"  # "skipped" | "blocked" | "committed" | "pushed" | "failed"
    error: str | None = None


# ---------------------------------------------------------------------------
# Repo root detection
# ---------------------------------------------------------------------------

_REPO_ROOT_CACHE: Path | None = None


def _find_repo_root() -> Path:
    global _REPO_ROOT_CACHE
    if _REPO_ROOT_CACHE is not None:
        return _REPO_ROOT_CACHE
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / ".git").exists():
            _REPO_ROOT_CACHE = parent
            return parent
    env_root = os.environ.get("AGENT_REPO_ROOT")
    if env_root:
        _REPO_ROOT_CACHE = Path(env_root)
        return _REPO_ROOT_CACHE
    if Path("/app").is_dir():
        _REPO_ROOT_CACHE = Path("/app")
        return _REPO_ROOT_CACHE
    _REPO_ROOT_CACHE = here.parents[min(len(here.parents) - 1, 6)]
    return _REPO_ROOT_CACHE


# ---------------------------------------------------------------------------
# Git helpers
# ---------------------------------------------------------------------------


def _git(args: list[str], *, cwd: Path, check: bool = True) -> subprocess.CompletedProcess:
    """Run a git command synchronously and return the CompletedProcess."""
    return subprocess.run(
        ["git"] + args,
        cwd=str(cwd),
        capture_output=True,
        text=True,
        timeout=30,
        check=check,
    )


def _short_sha(repo_root: Path) -> str:
    try:
        r = _git(["rev-parse", "--short", "HEAD"], cwd=repo_root, check=False)
        return r.stdout.strip()[:7] or "unknown"
    except Exception:
        return "unknown"


def _current_branch(repo_root: Path) -> str:
    try:
        r = _git(["rev-parse", "--abbrev-ref", "HEAD"], cwd=repo_root, check=False)
        return r.stdout.strip() or "main"
    except Exception:
        return "main"


def _working_tree_clean(repo_root: Path) -> bool:
    """Return True if there are no staged or unstaged changes."""
    r = _git(["status", "--porcelain"], cwd=repo_root, check=False)
    return r.returncode == 0 and not r.stdout.strip()


def _stash_if_dirty(repo_root: Path) -> bool:
    """Stash any uncommitted changes. Returns True if a stash was created."""
    if _working_tree_clean(repo_root):
        return False
    _git(["stash", "push", "-m", "improve-skill-auto-stash"], cwd=repo_root, check=False)
    log.info("improve: stashed dirty working tree")
    return True


def _restore_stash(repo_root: Path) -> None:
    _git(["stash", "pop"], cwd=repo_root, check=False)
    log.info("improve: restored stash")


def _apply_diff(diff_text: str, repo_root: Path) -> tuple[bool, str]:
    """Apply a unified diff to the repo. Returns (success, error_message)."""
    with tempfile.NamedTemporaryFile(suffix=".patch", mode="w", delete=False) as f:
        f.write(diff_text)
        patch_path = f.name
    try:
        r = subprocess.run(
            ["git", "apply", "--check", patch_path],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            timeout=30,
        )
        if r.returncode != 0:
            return False, (r.stderr or r.stdout).strip()
        # Actually apply it.
        r2 = subprocess.run(
            ["git", "apply", patch_path],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            timeout=30,
        )
        if r2.returncode != 0:
            return False, (r2.stderr or r2.stdout).strip()
        return True, ""
    finally:
        Path(patch_path).unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# Prompt builder
# ---------------------------------------------------------------------------

_DIFF_SYSTEM = """\
You are a senior software engineer improving a personal AI-agent codebase (Python, async, Docker).
Your job: given an issue, produce an exact unified diff that fixes it, with minimal scope.

Rules:
- Output ONLY a unified diff (git diff format). No prose before it.
- After the diff, on a new line, output: RATIONALE: <one sentence>
- After rationale, on a new line, output: TESTS: <comma-separated test file paths or "full suite">
- The diff must not touch any protected file (safety/, claude-bridge/src/bridge/, CLAUDE.md, etc.).
- Keep the change surgical — touch only what fixes the stated issue.
- If the issue cannot safely be fixed by a diff (e.g. requires human decision), output:
  CANNOT_FIX: <one sentence reason>
"""


def _build_improve_prompt(issue, memory_context: str) -> str:
    parts = [
        f"Issue [{issue.priority}] (id={issue.id}): {issue.title}",
        f"Status: {issue.status}",
        f"Body: {issue.body or '(no body)'}",
        f"Context: {issue.context or '(none)'}",
    ]
    if memory_context:
        parts.append(f"\nRelevant context from memory:\n{memory_context}")
    parts.append(
        "\nProduce the unified diff that fixes this issue. "
        "Follow the output format exactly."
    )
    return "\n".join(parts)


def _parse_claude_response(content: str) -> tuple[str | None, str, str, str | None]:
    """Parse Claude's structured response.

    Returns: (diff_text, rationale, tests_hint, cannot_fix_reason)
    cannot_fix_reason is non-None when Claude declines to produce a diff.
    """
    lines = content.strip().split("\n")

    # Check for CANNOT_FIX declaration.
    for line in lines:
        if line.startswith("CANNOT_FIX:"):
            reason = line[len("CANNOT_FIX:"):].strip()
            return None, "", "", reason

    # Extract RATIONALE and TESTS from the tail.
    rationale = ""
    tests_hint = "full suite"
    diff_end_idx = len(lines)

    for i in range(len(lines) - 1, -1, -1):
        stripped = lines[i].strip()
        if stripped.startswith("TESTS:"):
            tests_hint = stripped[len("TESTS:"):].strip()
            diff_end_idx = min(diff_end_idx, i)
        elif stripped.startswith("RATIONALE:"):
            rationale = stripped[len("RATIONALE:"):].strip()
            diff_end_idx = min(diff_end_idx, i)

    diff_lines = lines[:diff_end_idx]
    diff_text = "\n".join(diff_lines).strip()

    # Normalise: strip markdown fences if Claude wrapped the diff.
    if diff_text.startswith("```"):
        inner = []
        in_fence = False
        for ln in diff_text.split("\n"):
            if ln.startswith("```"):
                in_fence = not in_fence
                continue
            if in_fence or not ln.startswith("```"):
                inner.append(ln)
        diff_text = "\n".join(inner).strip()

    return diff_text or None, rationale, tests_hint, None


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------


async def run_improve_one_issue(
    bridge: Any,
    board: Any,
    store: Any,
    *,
    issue_id: str | None = None,
) -> ImprovementResult:
    """Run one improvement cycle: pick issue → diff → verify → commit → (push) → PR → notify.

    Args:
        bridge:   BridgeClient instance.
        board:    IssueBoard instance. If not enabled, returns early.
        store:    MemoryStore instance (used for L4 context injection).
        issue_id: If provided, work on this specific issue. Otherwise pick the
                  highest-priority open issue (P0-P2).

    Returns:
        ImprovementResult describing what happened.
    """
    if board is None or not getattr(board, "_enabled", False):
        log.warning("improve: IssueBoard not configured — skipping")
        return ImprovementResult(
            issue_id="",
            issue_title="",
            status="skipped",
            error="IssueBoard not configured",
        )

    # --- 1. Pick issue ---

    if issue_id is not None:
        log.info("improve: targeting specific issue_id=%s", issue_id)
        issues = await board.list_open(limit=50, priority_min="P3")
        issue = next((i for i in issues if i.id == issue_id), None)
        if issue is None:
            log.warning("improve: issue_id=%s not found in open issues", issue_id)
            return ImprovementResult(
                issue_id=issue_id,
                issue_title="",
                status="skipped",
                error=f"issue {issue_id} not found or already closed",
            )
    else:
        issues = await board.list_open(limit=1, priority_min="P2")
        if not issues:
            log.info("improve: no open P0-P2 issues — nothing to do")
            return ImprovementResult(
                issue_id="",
                issue_title="",
                status="skipped",
            )
        issue = issues[0]

    log.info("improve: picked issue [%s] %s (id=%s)", issue.priority, issue.title[:80], issue.id)
    result = ImprovementResult(issue_id=issue.id, issue_title=issue.title)

    # --- 2. Mark in_progress ---

    try:
        await board.update(issue.id, status="in_progress", owner="agent")
    except Exception as e:
        log.warning("improve: failed to mark in_progress: %s", e)

    repo_root = _find_repo_root()
    original_branch = _current_branch(repo_root)
    branch_name: str | None = None
    stashed = False

    try:
        # --- 3. Build memory context ---

        memory_context = ""
        if store is not None:
            try:
                from agent.memory.retrieval import MemoryRetriever
                retriever = MemoryRetriever(store)
                bundle = retriever.build_prompt(query=issue.title)
                memory_context = "\n".join(bundle.system_segments)
            except Exception as e:
                log.warning("improve: memory retrieval failed: %s", e)

        # --- 4. Call Claude for a diff ---

        prompt = _build_improve_prompt(issue, memory_context)
        log.info("improve: calling Claude (task_id=tg-dev-improve-%s)", issue.id)
        try:
            res = await bridge.complete(
                prompt=prompt,
                system=_DIFF_SYSTEM,
                task_id=f"tg-dev-improve-{issue.id}",
                cost_estimate_usd=0.50,
            )
        except Exception as e:
            log.error("improve: bridge call failed: %s", e)
            result.status = "failed"
            result.error = f"bridge call failed: {e}"
            await _notify_failure(bridge, board, issue, result)
            return result

        diff_text, rationale, tests_hint, cannot_fix = _parse_claude_response(res.content)

        if cannot_fix:
            log.info("improve: Claude declined to fix: %s", cannot_fix)
            try:
                await board.add_comment(issue.id, f"[agent] Cannot auto-fix: {cannot_fix}")
                await board.update(issue.id, status="blocked")
            except Exception as e:
                log.warning("improve: board update failed: %s", e)
            result.status = "blocked"
            result.error = f"Claude declined: {cannot_fix}"
            try:
                await bridge.notify(
                    f"Improve: [{issue.priority}] {issue.title}\n"
                    f"Cannot auto-fix: {cannot_fix}"
                )
            except Exception:
                pass
            return result

        if not diff_text:
            log.warning("improve: Claude returned no diff")
            result.status = "blocked"
            result.error = "Claude returned empty diff"
            await _notify_failure(bridge, board, issue, result)
            return result

        log.info("improve: Claude proposed diff (%d chars), rationale=%s", len(diff_text), rationale[:80])

        # --- 5. verify_diff ---

        from agent.skills.verifiers.verify_diff import verify_diff

        diff_result = await verify_diff(
            diff_text,
            intent=f"Fix issue: {issue.title}. {rationale}",
            repo_root=repo_root,
            bridge_client=bridge,
        )
        result.diff_verify_summary = diff_result.summary
        log.info("improve: verify_diff → %s (%s)", diff_result.passed, diff_result.summary[:80])

        if diff_result.severity in ("error", "fatal") or not diff_result.passed:
            comment = f"[agent] verify_diff FAILED: {diff_result.summary}"
            log.warning("improve: blocking on diff verification failure")
            try:
                await board.add_comment(issue.id, comment)
                await board.update(issue.id, status="blocked")
            except Exception as e:
                log.warning("improve: board update failed: %s", e)
            result.status = "blocked"
            result.error = f"verify_diff failed: {diff_result.summary}"
            try:
                await bridge.notify(
                    f"Improve: [{issue.priority}] {issue.title}\n"
                    f"Diff rejected: {diff_result.summary}"
                )
            except Exception:
                pass
            return result

        # --- 6. Apply diff on a fresh branch ---

        short_sha = _short_sha(repo_root)
        branch_name = f"claude/improve-{issue.id[:8]}-{short_sha}"
        result.branch = branch_name

        stashed = _stash_if_dirty(repo_root)

        try:
            _git(["checkout", "-b", branch_name], cwd=repo_root)
            log.info("improve: created branch %s", branch_name)
        except subprocess.CalledProcessError as e:
            log.error("improve: failed to create branch: %s", e.stderr)
            result.status = "failed"
            result.error = f"git checkout -b failed: {e.stderr.strip()}"
            await _notify_failure(bridge, board, issue, result)
            return result

        apply_ok, apply_err = _apply_diff(diff_text, repo_root)
        if not apply_ok:
            log.error("improve: git apply failed: %s", apply_err)
            _git(["checkout", original_branch], cwd=repo_root, check=False)
            result.status = "failed"
            result.error = f"git apply failed: {apply_err}"
            await _notify_failure(bridge, board, issue, result)
            return result

        log.info("improve: diff applied successfully")

        # --- 7. verify_tests ---

        from agent.skills.verifiers.verify_tests import verify_tests

        # Determine test paths from Claude's hint, or fall back to full agent suite.
        agent_tests_root = repo_root / "agent"
        test_result = await verify_tests(
            agent_tests_root,
            env={"PYTHONDONTWRITEBYTECODE": "1"},
        )
        result.test_verify_summary = test_result.summary
        log.info("improve: verify_tests → %s (%s)", test_result.passed, test_result.summary[:80])

        if not test_result.passed:
            log.warning("improve: tests failed — aborting, reverting branch")
            try:
                await board.add_comment(
                    issue.id,
                    f"[agent] Tests failed on proposed fix:\n{test_result.summary}",
                )
                await board.update(issue.id, status="blocked")
            except Exception as e:
                log.warning("improve: board update failed: %s", e)

            # Revert: delete branch, return to original.
            _git(["checkout", original_branch], cwd=repo_root, check=False)
            _git(["branch", "-D", branch_name], cwd=repo_root, check=False)
            result.status = "blocked"
            result.error = f"tests failed: {test_result.summary}"
            try:
                await bridge.notify(
                    f"Improve: [{issue.priority}] {issue.title}\n"
                    f"Tests failed: {test_result.summary}"
                )
            except Exception:
                pass
            return result

        # --- 8. Commit ---

        passed_count = test_result.details.get("counts", {}).get("passed", "?")
        failed_count = test_result.details.get("counts", {}).get("failed", "?")
        commit_msg = (
            f"[improve] {issue.title[:72]}\n\n"
            f"Refs: {issue.id}\n"
            f"Rationale: {rationale or '(see issue)'}\n"
            f"Tests: {passed_count} passed, {failed_count} failed\n"
            f"Co-authored-by: Claude <agent@coding-loop>"
        )
        try:
            _git(["add", "-A"], cwd=repo_root)
            _git(["commit", "-m", commit_msg], cwd=repo_root)
            log.info("improve: committed on branch %s", branch_name)
        except subprocess.CalledProcessError as e:
            log.error("improve: commit failed: %s", e.stderr)
            result.status = "failed"
            result.error = f"git commit failed: {e.stderr.strip()}"
            _git(["checkout", original_branch], cwd=repo_root, check=False)
            await _notify_failure(bridge, board, issue, result)
            return result

        result.status = "committed"

        # --- 9. Push (optional, gated by IMPROVE_AUTO_PUSH=1) ---

        pr_url: str | None = None
        auto_push = os.environ.get("IMPROVE_AUTO_PUSH", "").strip() == "1"

        if auto_push:
            try:
                push_r = subprocess.run(
                    ["git", "push", "-u", "origin", branch_name],
                    cwd=str(repo_root),
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                if push_r.returncode == 0:
                    log.info("improve: pushed %s to origin", branch_name)
                    result.status = "pushed"

                    # --- 10. Open draft PR ---
                    try:
                        pr_r = subprocess.run(
                            [
                                "gh", "pr", "create",
                                "--draft",
                                "--title", f"[improve] {issue.title[:72]}",
                                "--body", (
                                    f"Automated fix for issue `{issue.id}`.\n\n"
                                    f"**Rationale:** {rationale}\n\n"
                                    f"**Diff verify:** {result.diff_verify_summary}\n\n"
                                    f"**Tests:** {result.test_verify_summary}\n\n"
                                    f"---\n"
                                    f"Merge this PR then reply `/yes {issue.id}` in Telegram "
                                    f"to mark the Notion issue resolved."
                                ),
                                "--head", branch_name,
                            ],
                            cwd=str(repo_root),
                            capture_output=True,
                            text=True,
                            timeout=30,
                        )
                        if pr_r.returncode == 0:
                            pr_url = pr_r.stdout.strip()
                            result.pr_url = pr_url
                            log.info("improve: PR opened → %s", pr_url)
                        else:
                            log.warning("improve: gh pr create failed: %s", pr_r.stderr.strip()[:200])
                    except Exception as e:
                        log.warning("improve: PR creation error: %s", e)
                else:
                    log.warning("improve: push failed: %s", push_r.stderr.strip()[:200])
            except Exception as e:
                log.warning("improve: push error: %s", e)

        # Return to original branch.
        _git(["checkout", original_branch], cwd=repo_root, check=False)

        # --- 11. Telegram digest ---

        push_info = f"PR: {pr_url} (draft)" if pr_url else f"Branch: {branch_name} (local commit — set IMPROVE_AUTO_PUSH=1 to push)"
        digest = (
            f"Improve: [{issue.priority}] {issue.title}\n"
            f"{push_info}\n"
            f"Verify: diff={_short_verdict(result.diff_verify_summary)}  "
            f"tests={_short_verdict(result.test_verify_summary)}\n"
            f"/yes {issue.id} to mark resolved after merge\n"
            f"/no {issue.id} to reject"
        )
        try:
            await bridge.notify(digest)
            log.info("improve: Telegram digest sent")
        except Exception as e:
            log.warning("improve: notify failed: %s", e)

        # --- 12. Update Notion ---

        body_append = (
            f"\n\n[agent auto-fix @ {branch_name}]\n"
            f"Diff verify: {result.diff_verify_summary}\n"
            f"Tests: {result.test_verify_summary}\n"
        )
        if pr_url:
            body_append += f"PR: {pr_url}\n"
        body_append += f"Rationale: {rationale or '(see diff)'}"

        try:
            await board.update(
                issue.id,
                status="in_progress",
                body_append=body_append,
            )
        except Exception as e:
            log.warning("improve: Notion update failed: %s", e)

        return result

    except Exception as exc:
        log.exception("improve: unexpected error for issue %s: %s", issue.id, exc)
        result.status = "failed"
        result.error = str(exc)
        # Best-effort cleanup.
        try:
            _git(["checkout", original_branch], cwd=repo_root, check=False)
            if branch_name:
                _git(["branch", "-D", branch_name], cwd=repo_root, check=False)
        except Exception:
            pass
        await _notify_failure(bridge, board, issue, result)
        return result

    finally:
        if stashed:
            _restore_stash(repo_root)


# ---------------------------------------------------------------------------
# Telegram /yes resolution path
# ---------------------------------------------------------------------------


async def handle_yes_resolution(
    board: Any,
    issue_id: str,
    *,
    bridge: Any | None = None,
) -> bool:
    """Mark an agent-owned issue as resolved when Nathan types /yes <issue-id>.

    Only resolves if the issue is open/in_progress, owned by 'agent', and has
    a PR URL in its body. The actual merge is Nathan's responsibility.

    Returns True if resolved, False otherwise.
    """
    if board is None or not getattr(board, "_enabled", False):
        return False

    issues = await board.list_open(limit=50, priority_min="P3")
    issue = next((i for i in issues if i.id == issue_id), None)
    if issue is None:
        log.info("yes_resolution: issue %s not found in open issues", issue_id)
        return False

    # Only resolve agent-owned issues that have a PR reference.
    # (The PR URL is stored in the body by run_improve_one_issue.)
    body_lower = (issue.body or "").lower()
    if "agent" not in (issue.context or "").lower() and "claude/improve-" not in body_lower:
        log.info(
            "yes_resolution: issue %s does not appear to be agent-owned (no improve branch in body)",
            issue_id,
        )
        return False

    await board.mark_resolved(
        issue_id,
        "Nathan approved the merge. Issue marked resolved by /yes command."
        " NOTE: the actual merge is still Nathan's responsibility — agent never auto-merges.",
    )
    log.info("yes_resolution: issue %s marked resolved", issue_id)

    if bridge is not None:
        try:
            await bridge.notify(
                f"Issue {issue_id} marked resolved.\n"
                f"Remember to merge the PR if you haven't already — agent does not auto-merge."
            )
        except Exception:
            pass
    return True


async def handle_no_rejection(
    board: Any,
    issue_id: str,
    *,
    bridge: Any | None = None,
) -> bool:
    """Mark an agent-owned issue as blocked when Nathan types /no <issue-id>.

    Returns True if updated, False if issue not found.
    """
    if board is None or not getattr(board, "_enabled", False):
        return False

    issues = await board.list_open(limit=50, priority_min="P3")
    issue = next((i for i in issues if i.id == issue_id), None)
    if issue is None:
        return False

    await board.update(
        issue_id,
        status="blocked",
        body_append="[agent] Nathan rejected the auto-fix via /no command. Needs manual attention.",
    )
    log.info("no_rejection: issue %s marked blocked", issue_id)
    if bridge is not None:
        try:
            await bridge.notify(f"Issue {issue_id} rejected and marked blocked.")
        except Exception:
            pass
    return True


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _short_verdict(summary: str) -> str:
    """Collapse a verify summary to PASS/FAIL for the Telegram digest."""
    low = summary.lower()
    if "passed" in low and "fail" not in low:
        return "PASS"
    if "fail" in low or "error" in low or "secret" in low:
        return "FAIL"
    return summary[:30]


async def _notify_failure(bridge: Any, board: Any, issue: Any, result: ImprovementResult) -> None:
    """Best-effort: update board + notify Telegram on any failure path."""
    try:
        if board and getattr(board, "_enabled", False):
            await board.add_comment(
                issue.id,
                f"[agent] improve skill failed: {result.error}",
            )
            await board.update(issue.id, status="blocked")
    except Exception as e:
        log.warning("improve: _notify_failure board update failed: %s", e)
    try:
        await bridge.notify(
            f"Improve FAILED: [{issue.priority}] {issue.title}\n"
            f"Error: {result.error}"
        )
    except Exception as e:
        log.warning("improve: _notify_failure bridge.notify failed: %s", e)
