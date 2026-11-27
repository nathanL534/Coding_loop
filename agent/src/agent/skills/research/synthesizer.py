"""Research synthesizer skill.

Pulls the last N days of L4 memory entries tagged with a project slug,
asks Claude for a Telegram-friendly digest, and pushes it via bridge.notify.

Wired to:
- Weekly Sunday 9am ET via launchd plist (com.nathan.research-synthesizer.plist)
- On-demand via /digest <slug> Telegram command (main.py listen loop)

Cost cap: $0.30 per call.
"""
from __future__ import annotations

import logging
import time
from typing import Any

log = logging.getLogger("agent.skills.research.synthesizer")

_COST_CAP = 0.30
_MAX_CHARS = 2000
_TASK_ID_PREFIX = "research-synthesizer"

_SYNTHESIZER_SYSTEM = """\
You are a research-digest assistant. Your job is to read raw experiment notes
and produce a concise, decision-useful Telegram message for Nathan.

Format (Telegram markdown, ≤2000 chars total):

*Research digest — {project}*

*3 most interesting findings*
1. ...
2. ...
3. ...

*What's working*
- ...
- ...

*What's not*
- ...
- ...

*Decision point for Nathan*
<One specific yes/no question for Nathan to greenlight or veto next direction>

Rules:
- Be factual. Cite experiment names where known.
- Be concise — every line earns its place.
- Use Telegram markdown: *bold*, _italic_, backticks for numbers.
- Do NOT exceed 2000 characters total.
- Return ONLY the formatted digest — no preamble, no meta-commentary.
"""


async def synthesize_recent_findings(
    bridge: Any,
    store: Any,
    board: Any,
    *,
    project_slug: str,
    since_days: int = 7,
) -> str | None:
    """Synthesize recent experiment findings into a Telegram digest.

    Args:
        bridge:       BridgeClient instance.
        store:        MemoryStore for pulling L4 entries.
        board:        IssueBoard for pulling open issues.
        project_slug: Project identifier (matches L4 tags like "project:<slug>").
        since_days:   How many days back to look (default 7).

    Returns the digest string on success, None on failure.
    """
    cutoff_ts = time.time() - since_days * 86_400
    project_tag = f"project:{project_slug}"

    # 1. Pull relevant L4 memory entries.
    from agent.memory.store import Layer
    all_l4 = store.list_layer(Layer.L4, limit=500)
    recent_entries = [
        e for e in all_l4
        if project_tag in e.tags and e.created_ts >= cutoff_ts
    ]

    if not recent_entries:
        log.info("synthesizer: no L4 entries for project=%s since_days=%d", project_slug, since_days)

    # 2. Pull open issues for this project.
    issue_lines: list[str] = []
    try:
        issues = await board.list_open(limit=10)
        project_issues = [i for i in issues if project_slug in (i.tags or [])]
        for i in project_issues:
            issue_lines.append(f"[{i.priority}] {i.title}: {i.body[:150]}")
    except Exception as e:
        log.warning("synthesizer: could not fetch issues: %s", e)

    # 3. Build prompt.
    entry_blobs = []
    for e in sorted(recent_entries, key=lambda x: x.created_ts)[-50:]:
        entry_blobs.append(f"[{e.key}] {e.content[:300]}")

    entries_text = "\n".join(entry_blobs) if entry_blobs else "(no recent memory entries)"
    issues_text = "\n".join(issue_lines) if issue_lines else "(no open issues)"

    prompt = (
        f"## Project: {project_slug}\n\n"
        f"## Memory entries (last {since_days} days)\n\n{entries_text}\n\n"
        f"## Open issues\n\n{issues_text}\n\n"
        "Produce the Telegram digest as specified. Remember the 2000-char limit."
    )

    system = _SYNTHESIZER_SYSTEM.replace("{project}", project_slug)

    ts = int(time.time())
    task_id = f"{_TASK_ID_PREFIX}-{ts}"

    log.info(
        "synthesizer: calling bridge task_id=%s project=%s entries=%d",
        task_id, project_slug, len(recent_entries),
    )

    try:
        res = await bridge.complete(
            prompt=prompt,
            system=system,
            tools=[{"name": "WebSearch"}, {"name": "WebFetch"}],
            task_id=task_id,
            max_turns=4,
            cost_estimate_usd=_COST_CAP,
        )
    except Exception as e:
        log.error("synthesizer: bridge call failed: %s", e)
        return None

    digest = res.content.strip()
    if not digest:
        log.warning("synthesizer: empty digest from bridge")
        return None

    # Truncate to 2000 chars if Claude over-ran.
    if len(digest) > _MAX_CHARS:
        log.warning("synthesizer: digest too long (%d chars) — truncating", len(digest))
        digest = digest[:_MAX_CHARS - 3] + "..."

    # 4. Push to Telegram.
    try:
        await bridge.notify(digest)
    except Exception as e:
        log.error("synthesizer: notify failed: %s", e)
        return None

    log.info("synthesizer: digest pushed, %d chars, $%.4f", len(digest), res.cost_usd)
    return digest
