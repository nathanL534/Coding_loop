"""AI news digest skill — runs twice daily via heartbeat.

Claude uses WebSearch + WebFetch autonomously to scour the web and produces a
curated digest pushed to Telegram. Results are stored in L3 to deduplicate
across runs (avoids sending the same story twice in the same week).
"""
from __future__ import annotations

import hashlib
import logging
import re
from datetime import datetime
from zoneinfo import ZoneInfo

from ..memory.store import Layer, MemoryStore, TrustLevel

log = logging.getLogger("agent.skills.ai_scan")

# Dedup window: only look back at the 30 most-recent L3 entries.
_DEDUP_LIMIT = 30

# Stable tag so we can filter L3 entries that belong to this skill.
_TAG = "skill:ai_scan"


def _url_key(url: str) -> str:
    """Stable L3 key derived from a URL."""
    return "ai_scan:" + hashlib.sha256(url.encode()).hexdigest()[:16]


def _recent_items(memory: MemoryStore) -> list[tuple[str, str]]:
    """Return (url, title) pairs from the last _DEDUP_LIMIT digest items stored in L3."""
    entries = memory.list_layer(Layer.L3, limit=_DEDUP_LIMIT)
    results: list[tuple[str, str]] = []
    for e in entries:
        if _TAG in e.tags:
            # content is stored as "url\ttitle"
            parts = e.content.split("\t", 1)
            url = parts[0]
            title = parts[1] if len(parts) > 1 else ""
            results.append((url, title))
    return results


def _store_item(memory: MemoryStore, url: str, title: str, pushed_at: str) -> None:
    """Upsert a digest item into L3 for dedup on subsequent runs."""
    key = _url_key(url)
    existing = memory.by_key(Layer.L3, key)
    if existing is not None:
        # Already seen — just update the timestamp via content refresh.
        memory.update(existing.id, content=f"{url}\t{title}")
        return
    memory.put(
        layer=Layer.L3,
        trust=TrustLevel.SYSTEM,
        key=key,
        content=f"{url}\t{title}",
        source="ai_scan",
        tags=(_TAG, f"pushed_at:{pushed_at}"),
    )


def _parse_items(digest: str) -> list[tuple[str, str]]:
    """Extract (url, title) pairs from the formatted digest text.

    Expects lines like:
        1. *Title here*  (_source · signal_)
           One-sentence why.
           https://example.com
    """
    items: list[tuple[str, str]] = []
    url_pattern = re.compile(r"https?://\S+")
    title_pattern = re.compile(r"\*(.+?)\*")

    current_title = ""
    for line in digest.splitlines():
        line = line.strip()
        # Detect numbered item header: "1. *Title*"
        t_match = title_pattern.search(line)
        if t_match and re.match(r"^\d+\.", line):
            current_title = t_match.group(1)
        # Detect URL line
        u_match = url_pattern.search(line)
        if u_match and current_title:
            items.append((u_match.group(), current_title))
            current_title = ""  # consume — next url without a title is skipped

    return items


async def run_ai_scan(
    bc,  # BridgeClient
    memory: MemoryStore,
    *,
    slot: str = "morning",
) -> str | None:
    """Scour the web for AI news and push a digest to Telegram.

    Args:
        bc: BridgeClient instance.
        memory: MemoryStore for dedup tracking.
        slot: "morning" or "evening" — used for the timestamp label.

    Returns:
        The digest text on success, None on failure or skip.
    """
    now_cst = datetime.now(ZoneInfo("America/Chicago"))
    now_str = now_cst.strftime("%b %d · %I:%M%p CST")

    system = (
        "You are a curation agent for Nathan, a technical founder building AI/LLM agent infrastructure. "
        "Your job: scan the web for AI news from the last 24 hours. Look for: new research papers with strong "
        "signal, notable OSS releases, unusual product launches, framework improvements, and contrarian/novel "
        "takes. Avoid: hype cycles, re-releases of known stuff, VC-bait, aggregator link-farms.\n\n"
        "Use WebSearch aggressively (5-10 searches across different angles: 'site:arxiv.org LLM 2025', "
        "'new AI model release', 'LLM agent framework', 'AI research paper', 'open source AI tool', etc.). "
        "Follow interesting links with WebFetch to get details. Deduplicate. Rank by novelty × usefulness "
        "for agentic/LLM work.\n\n"
        "Output: exactly this Telegram markdown format:\n\n"
        f"🧠 *AI scan · {now_str}*\n\n"
        "1. *<title>*  (_source · signal_)\n"
        "   <one-sentence why Nathan cares>\n"
        "   <url>\n\n"
        "2. ...\n\n"
        "Include 5 items minimum. If you genuinely cannot find 5 novel items, include fewer and say so. "
        "Return ONLY the formatted digest — no preamble, no meta-commentary."
    )

    prompt = "Scour the web for AI news relevant to a technical AI/LLM infrastructure builder right now. Return the formatted digest."

    # Dedup: include recently-sent items so Claude skips them.
    recent = _recent_items(memory)
    if recent:
        prompt += "\n\nSKIP any items matching these URLs or titles (already sent recently):\n"
        prompt += "\n".join(f"- {u}: {t}" for u, t in recent[:_DEDUP_LIMIT])

    log.info("ai_scan: starting %s slot digest", slot)

    try:
        res = await bc.complete(
            prompt=prompt,
            system=system,
            tools=[{"name": "WebSearch"}, {"name": "WebFetch"}],
            task_id=f"ai-scan-{slot}",
            max_turns=10,
            cost_estimate_usd=0.30,
        )
    except Exception as e:
        log.error("ai_scan: bridge call failed: %s", e)
        return None

    digest = res.content
    if not digest or not digest.strip():
        log.warning("ai_scan: got empty digest from bridge")
        return None

    # Store items in L3 for dedup on the next run.
    items = _parse_items(digest)
    for url, title in items:
        try:
            _store_item(memory, url, title, now_str)
        except Exception as e:
            log.warning("ai_scan: failed to store item %s: %s", url, e)

    log.info("ai_scan: digest ready (%d items, %.4f USD)", len(items), res.cost_usd)

    # Push to Telegram.
    try:
        await bc.notify(digest)
    except Exception as e:
        log.error("ai_scan: notify failed: %s", e)
        return None

    return digest
