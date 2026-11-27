"""Issue review skill — polls the Notion issue board, gets Claude's plan per issue,
and optionally escalates to Nathan via Telegram.

Hook point for heartbeats
-------------------------
The ai_scan heartbeat (or any future heartbeat task) can call this before its
main work:

    from agent.skills.issue_review import run_issue_review
    summary = await run_issue_review(bridge=bc, board=board)

Pass board=None (or leave NOTION_TOKEN unset) and the call is a no-op that
returns an empty string — safe to call unconditionally.
"""
from __future__ import annotations

import logging

from ..issue_board import IssueBoard

log = logging.getLogger("agent.skills.issue_review")


async def run_issue_review(bridge, board: IssueBoard | None) -> str:
    """Review the top open issues and let Claude suggest next actions.

    Args:
        bridge: BridgeClient instance.
        board:  IssueBoard instance. If None or disabled, returns "".

    Returns:
        Short plain-text summary of actions taken (empty string when no-op).
    """
    if board is None or not board._enabled:
        log.debug("issue_review: board not configured — skipping")
        return ""

    issues = await board.list_open(limit=5, priority_min="P2")
    if not issues:
        log.info("issue_review: no open P0-P2 issues")
        return "No open issues (P0–P2) to review."

    summaries: list[str] = []

    for issue in issues:
        prompt = (
            f"Issue [{issue.priority}]: {issue.title}\n"
            f"Status: {issue.status}\n"
            f"Body: {issue.body or '(no body)'}\n"
            f"Context: {issue.context or '(none)'}\n\n"
            "What is the single most concrete next action? "
            "Reply with ONE of:\n"
            "  - A specific shell command to run\n"
            "  - A specific file to edit and what to change\n"
            "  - 'escalate to Nathan: <reason>'\n"
            "Be specific. One sentence."
        )

        try:
            res = await bridge.complete(
                prompt=prompt,
                task_id=f"issue-{issue.id}",  # session-resume keeps context across revisits
                cost_estimate_usd=0.02,
            )
        except Exception as e:
            log.error("issue_review: bridge call failed for %s: %s", issue.id, e)
            continue

        plan = res.content.strip()
        log.info("issue_review: %s → %s", issue.id, plan[:120])

        # Record Claude's plan as a comment on the issue.
        try:
            await board.add_comment(issue.id, f"[agent review] {plan}")
        except Exception as e:
            log.warning("issue_review: failed to comment on %s: %s", issue.id, e)

        # Escalate to Nathan when Claude flags it.
        if plan.lower().startswith("escalate to nathan"):
            reason = plan[len("escalate to nathan"):].lstrip(": ").strip()
            try:
                await bridge.notify(
                    f"[issue escalation] {issue.priority} · {issue.title}\n{reason}"
                )
                log.info("issue_review: escalated %s to Nathan", issue.id)
            except Exception as e:
                log.warning("issue_review: notify failed for escalation %s: %s", issue.id, e)

        summaries.append(f"{issue.priority} {issue.title}: {plan[:80]}")

    return "\n".join(summaries)
