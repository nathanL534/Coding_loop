"""Self-review heartbeat skill — discovers new issues in the codebase.

Runs daily (via launchd) to audit recent git changes, the bridge audit log,
and the goals statement, then uses Claude to find the 5 highest-leverage
issues and files them to the Notion issue board.

Zero duplication: before filing, we check existing open issues and comment
on any re-surfaced ones instead of creating duplicates.
"""
from __future__ import annotations

import json
import logging
import subprocess
from datetime import date
from pathlib import Path
from typing import Any

log = logging.getLogger("agent.skills.self_review")

# Fixed tag vocabulary — enforced on every filed issue.
_ALLOWED_TAGS: frozenset[str] = frozenset(
    {
        "latency",
        "ux",
        "voice",
        "telegram",
        "security",
        "perf",
        "bug",
        "feature",
        "refactor",
        "docs",
        "test",
        "dep",
        "infra",
        "observability",
        "cost",
    }
)

_VALID_PRIORITIES = {"P0", "P1", "P2", "P3"}

# Paths inside the container.
_GOALS_PATH = Path("/goals.md")
_SHA_CHECKPOINT = Path("/memory/last_self_review_sha.txt")

# Dedup similarity threshold (Jaccard on word tokens).
_JACCARD_THRESHOLD = 0.70


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _tokenize(text: str) -> set[str]:
    """Lowercase word tokens from a string — used for Jaccard similarity."""
    return set(text.lower().split())


def _jaccard(a: str, b: str) -> float:
    ta, tb = _tokenize(a), _tokenize(b)
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / len(ta | tb)


def _is_duplicate(candidate_title: str, open_titles: list[str]) -> tuple[bool, str | None]:
    """Return (is_dup, best_matching_title) using Jaccard + substring check."""
    cl = candidate_title.lower()
    for t in open_titles:
        tl = t.lower()
        # Cheap substring check first.
        if cl in tl or tl in cl:
            return True, t
        if _jaccard(candidate_title, t) >= _JACCARD_THRESHOLD:
            return True, t
    return False, None


def _git_head_sha() -> str | None:
    try:
        result = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if result.returncode == 0:
            return result.stdout.strip()
    except Exception as e:
        log.warning("self_review: git rev-parse failed: %s", e)
    return None


def _git_log_since(since_sha: str | None) -> str:
    """Return a compact git log summary since the given SHA (or last 50 commits)."""
    try:
        if since_sha:
            cmd = ["git", "log", "--oneline", f"{since_sha}..HEAD"]
        else:
            cmd = ["git", "log", "--oneline", "-50"]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
        if result.returncode == 0:
            return result.stdout.strip() or "(no commits since last review)"
    except Exception as e:
        log.warning("self_review: git log failed: %s", e)
    return "(git log unavailable)"


def _read_goals() -> str:
    try:
        if _GOALS_PATH.exists():
            return _GOALS_PATH.read_text()
    except Exception as e:
        log.warning("self_review: could not read goals.md: %s", e)
    return "(goals.md unavailable)"


def _read_sha_checkpoint() -> str | None:
    try:
        if _SHA_CHECKPOINT.exists():
            sha = _SHA_CHECKPOINT.read_text().strip()
            return sha or None
    except Exception as e:
        log.warning("self_review: could not read SHA checkpoint: %s", e)
    return None


def _write_sha_checkpoint(sha: str) -> None:
    try:
        _SHA_CHECKPOINT.parent.mkdir(parents=True, exist_ok=True)
        _SHA_CHECKPOINT.write_text(sha + "\n")
        log.info("self_review: SHA checkpoint updated → %s", sha)
    except Exception as e:
        log.warning("self_review: failed to write SHA checkpoint: %s", e)


def _validate_tag(tag: str) -> str:
    """Return the tag if it's in the allowed vocabulary, else drop it."""
    return tag if tag in _ALLOWED_TAGS else ""


def _parse_issues_json(raw: str) -> list[dict]:
    """Extract JSON array of issues from the Claude response.

    Claude may wrap it in a markdown code fence or prose — we fish out the
    first [...] block we can parse.
    """
    # Try direct parse first.
    stripped = raw.strip()
    for candidate in [stripped, _extract_json_block(stripped)]:
        if not candidate:
            continue
        try:
            data = json.loads(candidate)
            if isinstance(data, list):
                return data
        except json.JSONDecodeError:
            pass
    log.warning("self_review: could not parse JSON from Claude response (len=%d)", len(raw))
    return []


def _extract_json_block(text: str) -> str:
    """Pull the first [...] substring from text (handles ```json fences)."""
    start = text.find("[")
    end = text.rfind("]")
    if start != -1 and end != -1 and end > start:
        return text[start : end + 1]
    return ""


def _validate_issue(raw: dict) -> dict | None:
    """Validate and clean one issue dict. Returns None if malformed."""
    title = (raw.get("title") or "").strip()
    body = (raw.get("body") or "").strip()
    priority = (raw.get("priority") or "P2").strip()
    tags_raw = raw.get("tags") or []
    rationale = (raw.get("rationale") or "").strip()

    if not title:
        return None
    if priority not in _VALID_PRIORITIES:
        priority = "P2"
    tags = [_validate_tag(t) for t in tags_raw if isinstance(t, str)]
    tags = [t for t in tags if t]  # drop empty (invalid vocab)

    return {
        "title": title,
        "body": body,
        "priority": priority,
        "tags": tags,
        "rationale": rationale,
    }


async def _fetch_audit_summary(bridge_client: Any) -> str:
    """GET /v1/audit/recent?limit=200 from the bridge and summarise."""
    try:
        r = await bridge_client._client.get("/v1/audit/recent", params={"limit": 200})
        if r.status_code != 200:
            log.warning("self_review: audit endpoint returned %d", r.status_code)
            return "(audit log unavailable)"
        entries: list[dict] = r.json()
    except Exception as e:
        log.warning("self_review: could not fetch audit log: %s", e)
        return "(audit log unavailable)"

    if not entries:
        return "(audit log empty)"

    total = len(entries)
    errors = sum(1 for e in entries if e.get("event", "").startswith("error"))
    rejects = sum(1 for e in entries if e.get("event", "").startswith("reject"))
    budget_exceeded = sum(1 for e in entries if e.get("event") == "reject.budget")
    tasks: dict[str, int] = {}
    for e in entries:
        tid = e.get("task_id") or "unknown"
        prefix = tid.split("-")[0]
        tasks[prefix] = tasks.get(prefix, 0) + 1

    lines = [
        f"Audit log summary (last {total} entries):",
        f"  errors: {errors}, rejects: {rejects}, budget_exceeded: {budget_exceeded}",
        f"  task prefixes: {dict(sorted(tasks.items(), key=lambda x: -x[1])[:8])}",
    ]
    # Include last 5 error events verbatim for context.
    error_events = [e for e in entries if e.get("event", "").startswith(("error", "reject"))]
    if error_events:
        lines.append("  recent error events (last 5):")
        for e in error_events[-5:]:
            lines.append(
                f"    [{e.get('ts','')}] {e.get('event','')} task={e.get('task_id','')} {e.get('error','')}"
            )
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------


async def run_self_review(
    bridge_client: Any,
    memory_store: Any,
    board: Any,
    *,
    slot: str = "daily",
) -> str | None:
    """Discover new issues in the codebase and file them to the issue board.

    Args:
        bridge_client: BridgeClient instance.
        memory_store:  MemoryStore instance (not used directly, reserved for future dedup).
        board:         IssueBoard instance. If disabled (no Notion creds), no-op.
        slot:          Label for the Claude task_id (e.g. "daily").

    Returns:
        Short summary string on success, None on hard failure.
    """
    # Graceful no-op when Notion creds are absent.
    if not getattr(board, "_enabled", False):
        log.warning("self_review: IssueBoard not configured — skipping self-review")
        return None

    today = date.today().isoformat()
    log.info("self_review: starting slot=%s date=%s", slot, today)

    # --- 1. Gather signals ---

    audit_summary = await _fetch_audit_summary(bridge_client)

    last_sha = _read_sha_checkpoint()
    git_log = _git_log_since(last_sha)
    goals = _read_goals()

    # Fetch existing open issues for dedup.
    try:
        open_issues = await board.list_open(limit=50)
    except Exception as e:
        log.warning("self_review: failed to fetch open issues: %s", e)
        open_issues = []

    open_titles = [i.title for i in open_issues]
    open_titles_display = "\n".join(f"- [{i.priority}] {i.title}" for i in open_issues[:20])

    current_sha = _git_head_sha()

    # --- 2. Build Claude prompt ---

    system = (
        "You are a senior staff engineer reviewing a personal AI-agent codebase. "
        "The codebase is a Docker-hosted Python agent reachable via Telegram and Twilio voice, "
        "with a Claude bridge at /tmp/claude-bridge.sock. "
        "Your job: identify the 5 highest-leverage issues right now — bugs, UX gaps, security holes, "
        "performance bottlenecks, missing tests, or missing features that directly block the goals. "
        "Focus on actionable, concrete issues — not vague suggestions.\n\n"
        "Return ONLY a JSON array (no prose, no markdown fences) with objects having these fields:\n"
        '  "title": short imperative phrase (under 80 chars)\n'
        '  "body": 2-4 sentence description with enough context to act on\n'
        '  "priority": one of P0|P1|P2|P3 — P0=user-visible breakage or safety hole; '
        "P1=significant UX/perf issue; P2=annoyance/cleanup; P3=nice-to-have\n"
        '  "tags": array from this vocabulary only — '
        "[latency, ux, voice, telegram, security, perf, bug, feature, refactor, docs, test, dep, infra, observability, cost]\n"
        '  "rationale": one sentence explaining why this is the top priority right now\n\n'
        "Return between 0 and 5 objects. Return [] if there are genuinely no issues worth filing."
    )

    prompt_parts = [
        f"Today: {today}",
        "",
        "## Goals",
        goals,
        "",
        "## Recent git commits (since last self-review)",
        git_log or "(no new commits)",
        "",
        "## Bridge audit log",
        audit_summary,
        "",
        "## Currently open issues (do NOT re-file these)",
        open_titles_display or "(none)",
        "",
        "Identify the top issues. Return JSON array only.",
    ]
    prompt = "\n".join(prompt_parts)

    # --- 3. Single Claude call (budget-capped) ---

    log.info("self_review: calling Claude via bridge (task_id=issue-discovery-%s)", slot)
    try:
        res = await bridge_client.complete(
            prompt=prompt,
            system=system,
            task_id=f"issue-discovery-{slot}",
            cost_estimate_usd=0.50,
        )
    except Exception as e:
        log.error("self_review: bridge call failed: %s", e)
        return None

    # --- 4. Parse + validate JSON ---

    raw_issues = _parse_issues_json(res.content)
    log.info(
        "self_review: Claude returned %d raw issues (cost=$%.4f)", len(raw_issues), res.cost_usd
    )

    validated: list[dict] = []
    for raw in raw_issues:
        v = _validate_issue(raw)
        if v:
            validated.append(v)
        else:
            log.warning("self_review: dropping malformed issue: %r", raw)

    # --- 5. Dedup + file ---

    filed: list[dict] = []
    reposted: list[dict] = []

    for issue in validated:
        is_dup, matched_title = _is_duplicate(issue["title"], open_titles)

        if is_dup:
            # Find matching issue id to comment on.
            existing = next(
                (i for i in open_issues if i.title == matched_title), None
            )
            if existing:
                comment_text = (
                    f"Re-surfaced by self-review on {today}: {issue['rationale']}"
                )
                try:
                    await board.add_comment(existing.id, comment_text)
                    log.info(
                        "self_review: re-surfaced existing issue %s — %s",
                        existing.id,
                        existing.title[:60],
                    )
                    reposted.append(issue)
                except Exception as e:
                    log.warning("self_review: failed to comment on %s: %s", existing.id, e)
            continue

        # File as new issue.
        context_str = json.dumps(
            {"rationale": issue["rationale"], "git_sha": current_sha or "unknown"}
        )
        try:
            issue_id = await board.create(
                issue["title"],
                issue["body"],
                source="self-review",
                priority=issue["priority"],
                tags=issue["tags"] or None,
                context=context_str,
            )
            if issue_id:
                filed.append(issue)
                open_titles.append(issue["title"])  # prevent intra-run dupes
                log.info(
                    "self_review: filed [%s] %s → id=%s",
                    issue["priority"],
                    issue["title"][:60],
                    issue_id,
                )
        except Exception as e:
            log.error("self_review: failed to file issue %r: %s", issue["title"], e)

    # --- 6. Write SHA checkpoint ---

    if current_sha:
        _write_sha_checkpoint(current_sha)

    # --- 7. Telegram digest (only when new issues filed) ---

    if filed:
        top3 = sorted(filed, key=lambda i: i["priority"])[:3]
        digest_lines = [f"Self-review complete · {today} · {len(filed)} new issue(s) filed:"]
        for i in top3:
            digest_lines.append(f"  [{i['priority']}] {i['title']} — {i['rationale']}")
        if len(filed) > 3:
            digest_lines.append(f"  … and {len(filed) - 3} more")
        digest_text = "\n".join(digest_lines)
        try:
            await bridge_client.notify(digest_text)
            log.info("self_review: Telegram digest sent")
        except Exception as e:
            log.warning("self_review: Telegram notify failed: %s", e)
    else:
        log.info("self_review: no new issues filed — skipping Telegram notify")

    summary = (
        f"self_review: filed={len(filed)} reposted={len(reposted)} "
        f"cost=${res.cost_usd:.4f} sha={current_sha or 'unknown'}"
    )
    log.info(summary)
    return summary
