"""Hourly-ish wake loop. Single-shot: exits after one pass.

Triggered by a launchd-scheduled `docker exec` on the Mac mini, or equivalent.

Cadence (enforced by the caller, not us):
- 1h during awake hours (07:00-24:00 local)
- 4h during quiet hours (00:00-07:00 local)  — lighter work only
- Event-driven: morning brief at 08:00, evening wrap at 22:00

This module only handles "what to do in one wake." Scheduling lives in cron/launchd.

Special tasks (AGENT_TASK env var):
- ai_scan: scour web for AI news digest and push to Telegram (twice daily)
- self_review: discover new issues in the codebase and file to Notion board (daily 8am)
- improve: pick the highest-priority open issue, propose + verify + commit a fix (every 6h)
"""
from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from .bridge_client import BridgeClient, BridgeUnavailable
from .memory.store import MemoryStore
from .state import AgentState, load, save
from .tasks import TaskQueue, TaskStatus

log = logging.getLogger("heartbeat")


@dataclass
class HeartbeatResult:
    wake_kind: str
    tasks_processed: int
    messages_handled: int
    briefings_sent: int
    aborted: str | None = None   # reason for early exit


def classify_wake(now: datetime) -> str:
    h = now.hour
    if h == 8:
        return "morning-brief"
    if h == 22:
        return "evening-wrap"
    if 0 <= h < 7:
        return "quiet"
    return "awake"


async def run_task(
    *,
    task: str,
    bridge: BridgeClient,
    memory: MemoryStore,
    now: datetime | None = None,
) -> HeartbeatResult:
    """Dispatch a named AGENT_TASK. Returns a HeartbeatResult with a summary."""
    now = now or datetime.now()
    log.info("task dispatch: task=%s", task)

    if task == "ai_scan":
        from .skills.ai_scan import run_ai_scan

        # Infer slot from UTC hour: 9 UTC = 4am CST morning, 3 UTC = 10pm CST evening.
        utc_hour = datetime.utcnow().hour
        slot = "morning" if 7 <= utc_hour < 15 else "evening"

        result = await run_ai_scan(bridge, memory, slot=slot)
        if result is None:
            log.error("ai_scan: returned None (failed or skipped)")
            return HeartbeatResult(
                wake_kind="task:ai_scan",
                tasks_processed=0,
                messages_handled=0,
                briefings_sent=0,
                aborted="ai_scan failed",
            )
        return HeartbeatResult(
            wake_kind="task:ai_scan",
            tasks_processed=0,
            messages_handled=0,
            briefings_sent=1,
        )

    if task == "self_review":
        from .issue_board import IssueBoard
        from .skills.self_review import run_self_review

        board = IssueBoard()
        result = await run_self_review(bridge, memory, board, slot="daily")
        await board.close()
        if result is None:
            # None means either: Notion creds absent (graceful no-op) or hard failure.
            # We don't abort — the process should exit 0 so launchd doesn't spam retries.
            log.info("self_review: returned None (no-op or hard failure)")
        return HeartbeatResult(
            wake_kind="task:self_review",
            tasks_processed=0,
            messages_handled=0,
            briefings_sent=1 if result else 0,
        )

    if task == "improve":
        from .issue_board import IssueBoard
        from .skills.improve import run_improve_one_issue

        board = IssueBoard()
        # store is optional — pass None if not yet wired; improve degrades gracefully.
        result = await run_improve_one_issue(bridge, board, memory)
        await board.close()
        log.info(
            "improve: status=%s branch=%s pr=%s",
            result.status,
            result.branch or "(none)",
            result.pr_url or "(none)",
        )
        return HeartbeatResult(
            wake_kind="task:improve",
            tasks_processed=1 if result.status not in ("skipped", "failed") else 0,
            messages_handled=0,
            briefings_sent=1 if result.status in ("committed", "pushed") else 0,
        )

    if task == "project_work":
        from .issue_board import IssueBoard
        from .skills.projects.work_loop import run_project_work

        board = IssueBoard()
        slug = os.environ.get("PROJECT_SLUG", "").strip() or None
        result = await run_project_work(bridge, memory, board, slug=slug)
        await board.close()
        log.info(
            "project_work: slug=%s status=%s action=%r",
            result.slug,
            result.status,
            result.action_taken[:60] if result.action_taken else "(none)",
        )
        return HeartbeatResult(
            wake_kind="task:project_work",
            tasks_processed=1 if result.status == "done" else 0,
            messages_handled=0,
            briefings_sent=1 if result.status == "done" else 0,
        )

    if task == "research_synthesize":
        from .issue_board import IssueBoard
        from .skills.research.synthesizer import synthesize_recent_findings

        board = IssueBoard()
        slug = os.environ.get("PROJECT_SLUG", "").strip()
        since_days = int(os.environ.get("SINCE_DAYS", "7"))

        if not slug:
            log.warning("research_synthesize: PROJECT_SLUG not set — no-op")
            await board.close()
            return HeartbeatResult(
                wake_kind="task:research_synthesize",
                tasks_processed=0,
                messages_handled=0,
                briefings_sent=0,
                aborted="PROJECT_SLUG not set",
            )

        digest = await synthesize_recent_findings(
            bridge, memory, board, project_slug=slug, since_days=since_days
        )
        await board.close()
        log.info("research_synthesize: slug=%s digest_len=%s", slug, len(digest) if digest else 0)
        return HeartbeatResult(
            wake_kind="task:research_synthesize",
            tasks_processed=0,
            messages_handled=0,
            briefings_sent=1 if digest else 0,
        )

    log.warning("unknown AGENT_TASK=%r; no-op", task)
    return HeartbeatResult(
        wake_kind=f"task:{task}",
        tasks_processed=0,
        messages_handled=0,
        briefings_sent=0,
        aborted=f"unknown task: {task}",
    )


async def run_once(
    *,
    bridge: BridgeClient,
    tasks: TaskQueue,
    state_path: Path,
    dry_run: bool,
    memory: MemoryStore | None = None,
    now: datetime | None = None,
) -> HeartbeatResult:
    now = now or datetime.now()
    kind = classify_wake(now)
    log.info("heartbeat start: kind=%s dry_run=%s", kind, dry_run)

    # Per-wake budget reset is a bridge concern; we poke /v1/budget to check.
    try:
        h = await bridge.health()
    except BridgeUnavailable as e:
        return HeartbeatResult(wake_kind=kind, tasks_processed=0, messages_handled=0, briefings_sent=0, aborted=f"bridge: {e}")
    if h.get("kill_switch"):
        return HeartbeatResult(wake_kind=kind, tasks_processed=0, messages_handled=0, briefings_sent=0, aborted="kill_switch")

    messages_handled = 0
    # Drain user messages that arrived since last wake (short poll).
    while True:
        msg = await bridge.inbox(timeout=0.5)
        if not msg:
            break
        messages_handled += 1
        log.info("inbound: %r", msg["text"][:60])
        if dry_run:
            continue
        try:
            res = await bridge.complete(
                prompt=msg["text"],
                task_id=f"chat-{int(msg['ts'])}",
                inbox_token=msg.get("inbox_token"),
                cost_estimate_usd=0.05,
            )
            await bridge.notify(res.content)
        except Exception as e:
            log.exception("failed to handle inbound: %s", e)

    tasks_processed = 0
    # Quiet hours: memory consolidation only (not implemented yet) — skip tasks.
    if kind != "quiet":
        # Process one task per wake to cap spend.
        t = tasks.pop_next()
        if t is not None:
            tasks_processed = 1
            log.info("processing task: %s", t.title)
            if dry_run:
                tasks.update_status(t.id, TaskStatus.QUEUED, notes="[dry-run] not executed")
            else:
                try:
                    res = await bridge.complete(
                        prompt=t.title,
                        task_id=t.id,
                        cost_estimate_usd=0.10,
                    )
                    tasks.update_status(t.id, TaskStatus.DONE, notes=res.content[:500])
                    await bridge.notify(f"[task done] {t.title}\n\n{res.content[:500]}")
                except Exception as e:
                    tasks.update_status(t.id, TaskStatus.FAILED, notes=str(e)[:500])
                    log.exception("task failed: %s", e)

    briefings_sent = 0
    if kind == "morning-brief":
        briefings_sent += await _send_brief(bridge, tasks, dry_run, which="morning")
    elif kind == "evening-wrap":
        briefings_sent += await _send_brief(bridge, tasks, dry_run, which="evening")

    # Persist state
    s = load(state_path)
    s.last_update_ts = time.time()
    s.status = "idle"
    save(state_path, s)

    log.info(
        "heartbeat done: tasks=%d msgs=%d briefings=%d",
        tasks_processed, messages_handled, briefings_sent,
    )
    return HeartbeatResult(
        wake_kind=kind,
        tasks_processed=tasks_processed,
        messages_handled=messages_handled,
        briefings_sent=briefings_sent,
    )


async def _send_brief(
    bridge: BridgeClient, tasks: TaskQueue, dry_run: bool, *, which: str
) -> int:
    queued = tasks.list(status=TaskStatus.QUEUED)
    done = tasks.list(status=TaskStatus.DONE)
    if which == "morning":
        summary = _morning_summary(queued, done)
    else:
        summary = _evening_summary(queued, done)

    if dry_run:
        log.info("[dry-run] would send %s brief: %s", which, summary[:120])
        return 1
    await bridge.notify(summary)
    return 1


def _morning_summary(queued, done) -> str:
    lines = [f"Morning. {len(queued)} queued, {len(done)} done yesterday."]
    if queued:
        lines.append("Top 3 queued:")
        for t in sorted(queued, key=lambda x: (x.priority, x.created_ts))[:3]:
            lines.append(f"- {t.title}")
    return "\n".join(lines)


def _evening_summary(queued, done) -> str:
    lines = [f"Evening wrap: {len(done)} done, {len(queued)} still queued."]
    return "\n".join(lines)
