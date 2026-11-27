"""Agent entrypoint. Dispatches based on $AGENT_MODE.

Modes:
- listen     : long-poll the bridge inbox, respond to user messages
- heartbeat  : single-shot wake; process pending work then exit
- smoke      : health check, single /v1/complete round-trip, exit

Issue markers
-------------
Claude can file issues inline by appending to any reply:
    [ISSUE priority=P2 tags=tag1,tag2] Title here | detailed body
The listen loop strips these before forwarding to Telegram and files them
to the Notion issue board via IssueBoard (no-op if board not configured).
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import sys
import time
from pathlib import Path

from . import state as state_mod
from .bridge_client import BridgeClient, BridgeUnavailable
from .issue_board import IssueBoard
from .memory.store import Layer, MemoryStore, TrustLevel
from .memory.retrieval import MemoryRetriever
from .memory.bootstrap import bootstrap_l2


_HELP_TEXT = (
    "*Nathan's agent — quick reference*\n"
    "\n"
    "*Just type:* I remember our chats, can answer, plan, summarize.\n"
    "\n"
    "*!coder <task>* — full dev tools (Bash, Edit, Read, Write, Task). "
    "I can edit files in the project tree, run shell, dispatch sub-agents.\n"
    "  e.g. `!coder fix the typo in voice/pipeline.py line 87`\n"
    "\n"
    "*!research <task>* — WebSearch + WebFetch enabled.\n"
    "  e.g. `!research what's the latest on V-JEPA`\n"
    "\n"
    "*Bot commands:*\n"
    "  /help — this menu\n"
    "  /budget — today's spend / caps\n"
    "  /pause — kill switch on (bridge refuses everything)\n"
    "  /resume — kill switch off\n"
    "  /yes <id> /no <id> — approve / deny pending action\n"
    "\n"
    "*Autonomous project commands:*\n"
    "  /yes <slug> — unblock a paused/blocked project (next heartbeat retries)\n"
    "  /no <slug>  — pause a project (agent skips it until you resume)\n"
    "  e.g. `/yes tg-digest`  or  `/no tg-digest`\n"
    "\n"
    "Heartbeats running on this account: AI scan (5am + 11pm ET), "
    "self-review (8am ET), improve (6am/12pm/6pm/midnight ET), "
    "project-work (every 30 min), and research-synthesizer (Sunday 9am ET).\n"
    "\n"
    "*Research commands:*\n"
    "  /digest <slug> — on-demand research digest for project <slug>\n"
    "\n"
    "*Phone-first status commands (free — no Claude budget):*\n"
    "  /status            — 1-line per active project (units, last run, status)\n"
    "  /status <slug>     — full snapshot of one project + last 3 open issues\n"
    "  /commits <slug> [N]— last N git commits (default 5)\n"
    "  /issues [filter]   — open issues by priority; filter: P0 / project:slug / signal:strong\n"
    "  /tail <slug> [N]   — last N lifecycle log lines for a project (default 10)\n"
    "\n"
    "*Planning commands:*\n"
    "  /idea <text>       — file an idea into memory (picked up by the planner)\n"
    "  /morning           — generate a morning brief (new commits, issues, errors since 11pm)"
)

log = logging.getLogger("agent")

# ---- [ISSUE ...] marker parsing ----

_ISSUE_RE = re.compile(
    r"\[ISSUE(?:\s+priority=(?P<priority>P[0-3]))?(?:\s+tags=(?P<tags>[^\]]+))?\]\s*"
    r"(?P<title>[^|\n\s][^|\n]*)(?:\s*\|\s*(?P<body>.+?))?$",
    re.MULTILINE,
)

_IssueMatch = dict  # keys: priority, tags, title, body


def parse_issue_markers(text: str) -> tuple[str, list[_IssueMatch]]:
    """Extract [ISSUE ...] markers from a reply.

    Returns (cleaned_text, list_of_issue_dicts).
    Markers are stripped from cleaned_text. Duplicate titles within a single
    turn are deduplicated (keeps first occurrence).
    """
    issues: list[_IssueMatch] = []
    seen_titles: set[str] = set()

    def _handle(m: re.Match) -> str:
        title = m.group("title").strip()
        if title in seen_titles:
            return ""  # dedupe — strip duplicate, don't re-file
        seen_titles.add(title)
        tags_raw = m.group("tags") or ""
        tags = [t.strip() for t in tags_raw.split(",") if t.strip()]
        issues.append(
            {
                "title": title,
                "priority": m.group("priority") or "P2",
                "tags": tags,
                "body": (m.group("body") or "").strip(),
            }
        )
        return ""

    cleaned = _ISSUE_RE.sub(_handle, text).strip()
    return cleaned, issues

# Container mounts /memory volume; fall back to tmp for local dev.
_MEMORY_DB = Path(os.environ.get("AGENT_MEMORY_DB", "/memory/memory.sqlite"))
_PROFILE_PATH = Path(os.environ.get("AGENT_PROFILE", "/app/profile.yaml"))


def _open_store() -> MemoryStore:
    """Open (and optionally bootstrap) the memory store."""
    store = MemoryStore(_MEMORY_DB)
    # Bootstrap L2 from profile.yaml on first run (idempotent — no-op if already seeded).
    if _PROFILE_PATH.exists():
        n = bootstrap_l2(store, _PROFILE_PATH)
        if n:
            log.info("memory: bootstrapped %d L2 entries from %s", n, _PROFILE_PATH)
    else:
        log.warning("memory: %s not found; starting with empty memory", _PROFILE_PATH)
    return store


async def smoke() -> int:
    bc = BridgeClient()
    try:
        h = await bc.health()
        log.info("health: %s", h)
        res = await bc.complete(prompt="ping", task_id="smoke", cost_estimate_usd=0.01)
        log.info("complete: %s (%s, $%.4f)", res.content[:60], res.model, res.cost_usd)
    except BridgeUnavailable as e:
        log.error("bridge unavailable: %s", e)
        return 2
    finally:
        await bc.close()
    return 0


_ISSUE_SYSTEM_ADDENDUM = (
    "If you discover a bug, confusion, or unmet need during this conversation, "
    "append a line to your reply in the form:\n"
    "[ISSUE priority=P2 tags=tag1,tag2] Title here | detailed body\n"
    "Use P0 for critical failures, P1 for important bugs, P2 for notable issues, "
    "P3 for minor / nice-to-have. The agent framework will capture this line, "
    "strip it from the message shown to Nathan, and file it to the issue board."
)

_TG_CAPABILITIES_ADDENDUM = (
    "You have FULL developer tools on every Telegram turn: Bash, Read, Write, "
    "Edit, Glob, Grep, Task, WebSearch, WebFetch. The user trusts this chat — "
    "no per-tool approval UI exists, so just do the work.\n\n"
    "STOP REFUSING FILE READS. Your Claude CLI session is launched with "
    "`--add-dir /Users/nathan_mini/claude/nathan_harness/projects/personal_agent/Coding_loop` "
    "and `--permission-mode bypassPermissions`. Any absolute path UNDER that "
    "directory is in your allowed workspace. If a user message includes a "
    "host path under that root (especially anything in "
    "`/Users/.../Coding_loop/projects/telegram_inbox/`), CALL READ on it. "
    "Do NOT say 'outside my working directory' — that error is a "
    "hallucination on your part; the tool will succeed.\n\n"
    "When a message starts with `[FILE FROM NATHAN ...]` the file contents are "
    "ALREADY EMBEDDED inline in the same message. Just use them. Never reply "
    "asking the user to paste the file again.\n\n"
    "Workspace: /app and /projects are writable inside this container. The host "
    "repo is at /Users/nathan_mini/claude/nathan_harness/projects/personal_agent/Coding_loop "
    "(visible via --add-dir).\n\n"
    "GOALS: read /projects/GOALS.md before deciding what to do. It encodes the "
    "user's current high-level objectives. Update it (via Write/Edit) when "
    "objectives change.\n\n"
    "WHAT YOU CAN ACTUALLY DO (don't say you can't until you try):\n"
    "  • Bash runs ON THE HOST (your Claude CLI subprocess lives there) with "
    "--add-dir on the whole Coding_loop repo. So commands like "
    "`docker compose build agent`, `docker compose up -d --force-recreate agent`, "
    "`git log`, `python3 scripts/foo.py`, `curl`, etc. all work.\n"
    "  • You CAN redeploy yourself: edit agent code → `docker compose build "
    "agent && docker compose up -d --force-recreate agent`. The host shell "
    "is real, OrbStack is reachable, the docker CLI is on PATH.\n"
    "  • You CAN edit any file in Coding_loop EXCEPT the safety perimeter "
    "(safety/**, claude-bridge/src/bridge/{budget,policy,audit,approval,main}.py, "
    "agent/src/agent/safety_gate.py, CLAUDE.md). Those need Nathan's per-file "
    "approval. Everything else is yours.\n"
    "  • You can spawn long-running projects: "
    "`bash /Users/nathan_mini/claude/nathan_harness/projects/personal_agent/"
    "Coding_loop/scripts/project-init.sh <slug> \"<description>\" --no-remote`. "
    "Then write `projects/<slug>/GOAL.md` and `projects/<slug>/.agent-state.json` "
    "with the first concrete sub-step. The project_work heartbeat (every 30 min) "
    "picks the project with oldest last_run_at and runs ONE work unit. "
    "Reply with: project name, what it iterates on, /tail <slug> to monitor, "
    "/no <slug> to pause.\n"
    "  • To run multiple solution variants in parallel, spawn multiple projects "
    "(variant-a, variant-b, …) — heartbeat rotates through them; best metric wins.\n"
    "  • The container itself cannot edit ~/Library/LaunchAgents (host launchd "
    "lives outside --add-dir). For a cadence faster than 30 min, write a Python "
    "harness inside your project that iterates N variants per work-unit call."
)


# ---------------------------------------------------------------------------
# Project /yes /no command helpers
# ---------------------------------------------------------------------------


def _parse_project_command(text: str) -> tuple[str, str] | None:
    """Return (verb, slug) if text matches /yes <slug> or /no <slug>, else None.

    Only matches simple project slugs (lowercase letters, digits, hyphens).
    Does NOT match legacy /yes <uuid> issue-board commands (those use 32-char hex).
    """
    import re
    # Project slugs: lowercase, digits, hyphens, 2-50 chars.
    m = re.match(r"^/(yes|no)\s+([a-z0-9][a-z0-9\-]{1,48}[a-z0-9])$", text, re.IGNORECASE)
    if m is None:
        return None
    verb = m.group(1).lower()
    slug = m.group(2).lower()
    # Exclude UUID-shaped tokens (issue-board IDs are 32-char hex).
    if re.match(r"^[0-9a-f]{32}$", slug):
        return None
    return verb, slug


async def _handle_project_command(verb: str, slug: str) -> str:
    """Update .agent-state.json for the given project slug.

    /yes <slug> → status = "ready"   (clears blocked/paused, next heartbeat retries)
    /no <slug>  → status = "paused"  (agent skips until Nathan changes it back)

    Returns a user-facing reply string.
    """
    from pathlib import Path as _Path
    import json as _json

    # Locate projects dir relative to this file's location.
    here = _Path(__file__).resolve()
    for parent in here.parents:
        if (parent / ".git").exists():
            repo_root = parent
            break
    else:
        return f"❌ Cannot locate repo root — project command failed."

    project_dir = repo_root / "projects" / slug
    state_path = project_dir / ".agent-state.json"

    if not project_dir.exists():
        return f"❌ Project '{slug}' not found in projects/. Check the slug."

    if not state_path.exists():
        return f"❌ .agent-state.json missing for project '{slug}'."

    try:
        state = _json.loads(state_path.read_text())
    except _json.JSONDecodeError as e:
        return f"❌ .agent-state.json for '{slug}' is corrupt: {e}"

    old_status = state.get("status", "unknown")

    if verb == "yes":
        state["status"] = "ready"
        new_status = "ready"
        reply = f"✅ Project '{slug}' unblocked (was: {old_status}). Next heartbeat (≤30 min) will retry."
    else:  # no
        state["status"] = "paused"
        new_status = "paused"
        reply = f"⏸ Project '{slug}' paused (was: {old_status}). Send /yes {slug} to resume."

    state_path.write_text(_json.dumps(state, indent=2) + "\n")
    log.info("project command: slug=%s verb=%s old=%s new=%s", slug, verb, old_status, new_status)
    return reply


async def _notify_cloud_budget(bc: BridgeClient) -> None:
    """Push a Telegram message with current cloud GPU spend.

    Called when the user sends /budget. The bridge will also reply with its own
    Claude-API budget message; this augments it with cloud spend on the agent side.

    CLOUD_DAILY_CAP_USD and CLOUD_MONTHLY_CAP_USD env vars override the defaults.
    """
    import os as _os
    from .skills.cloud_gpu.budget_tracker import CloudBudgetTracker as _CloudBudgetTracker

    daily_cap = float(_os.environ.get("CLOUD_DAILY_CAP_USD", "10.0"))
    monthly_cap = float(_os.environ.get("CLOUD_MONTHLY_CAP_USD", "200.0"))
    tracker = _CloudBudgetTracker(daily_cap_usd=daily_cap, monthly_cap_usd=monthly_cap)
    snap = await tracker.snapshot()

    msg = (
        f"☁️ *Cloud GPU spend*\n"
        f"  Today: ${snap['spent_today_usd']:.2f} / ${snap['daily_cap_usd']:.2f}\n"
        f"  Month: ${snap['spent_this_month_usd']:.2f} / ${snap['monthly_cap_usd']:.2f}"
    )
    if snap["pending_reservations"] > 0:
        msg += f"\n  In-flight: ${snap['pending_reserved_usd']:.2f} ({snap['pending_reservations']} job(s))"

    await bc.notify(msg)


# ---------------------------------------------------------------------------
# New phone-first command handlers (all pure local queries — no Claude budget)
# ---------------------------------------------------------------------------


def _repo_root_from_main() -> Path:
    """Locate the Coding_loop repo root by walking up from this file."""
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / ".git").exists():
            return parent
    # Container: /projects is bind-mounted
    if Path("/projects").is_dir():
        return Path("/")
    raise RuntimeError("Cannot locate repo root")


def _ago(iso_or_none: str | None) -> str:
    """Return a human-readable 'Xh ago' / 'Xm ago' string from an ISO timestamp."""
    if not iso_or_none:
        return "never"
    import datetime
    try:
        dt = datetime.datetime.fromisoformat(iso_or_none.rstrip("Z"))
        diff = datetime.datetime.utcnow() - dt
        secs = int(diff.total_seconds())
        if secs < 0:
            return "just now"
        if secs < 60:
            return f"{secs}s ago"
        if secs < 3600:
            return f"{secs // 60}m ago"
        if secs < 86400:
            return f"{secs // 3600}h ago"
        return f"{secs // 86400}d ago"
    except (ValueError, TypeError):
        return "?"


async def _handle_status(arg: str) -> str:
    """Handle /status and /status <slug>."""
    import json
    try:
        repo_root = _repo_root_from_main()
    except RuntimeError as e:
        return f"❌ {e}"

    registry_path = repo_root / "projects" / "registry.json"
    if not registry_path.exists():
        return "❌ projects/registry.json not found"
    try:
        registry = json.loads(registry_path.read_text())
    except json.JSONDecodeError as e:
        return f"❌ registry.json invalid: {e}"

    projects = registry.get("projects", [])

    if not arg:
        # Summary view: 1 line per active project
        active = [p for p in projects if p.get("status") == "active"]
        if not active:
            return "📊 *Project status*\nNo active projects."
        lines = ["📊 *Project status*"]
        for p in active:
            slug = p["slug"]
            units = "?"
            proj_status = "ready"
            state_path = repo_root / p.get("path", f"projects/{slug}") / ".agent-state.json"
            if state_path.exists():
                try:
                    state = json.loads(state_path.read_text())
                    units = state.get("work_units_completed", 0)
                    proj_status = state.get("status", "ready")
                except Exception:
                    pass
            last = _ago(p.get("last_run_at"))
            lines.append(f"• {slug}    units:{units}  last: {last}  status: {proj_status}")
        return "\n".join(lines)

    # Single-project snapshot
    slug = arg.strip().lower()
    entry = next((p for p in projects if p["slug"] == slug), None)
    if entry is None:
        return f"❌ Project '{slug}' not in registry."

    proj_path = repo_root / entry.get("path", f"projects/{slug}")
    state_path = proj_path / ".agent-state.json"
    state: dict = {}
    if state_path.exists():
        try:
            state = json.loads(state_path.read_text())
        except Exception:
            pass

    lines = [
        f"📊 *{slug}*",
        f"  Status:  {state.get('status', entry.get('status', '?'))}",
        f"  Units:   {state.get('work_units_completed', 0)}",
        f"  Last run: {_ago(entry.get('last_run_at'))}",
        f"  Step:    {state.get('current_step') or '(none)'}",
    ]
    plan = state.get("plan", [])
    if plan:
        lines.append("  Plan:")
        for i, step in enumerate(plan[:5]):
            lines.append(f"    {i+1}. {step}")

    # Last 3 open issues against this project
    try:
        board = IssueBoard()
        issues = await board.list_open(limit=20)
        proj_issues = [
            iss for iss in issues
            if slug in iss.tags or any(slug in t for t in iss.tags) or slug in iss.title.lower()
        ][:3]
        await board.close()
        if proj_issues:
            lines.append("  Open issues:")
            for iss in proj_issues:
                lines.append(f"    [{iss.priority}] {iss.title[:80]}")
    except Exception as e:
        log.warning("status: issue fetch failed (non-fatal): %s", e)

    return "\n".join(lines)


async def _handle_commits(slug: str, n: int = 5) -> str:
    """Handle /commits <slug> [N]."""
    import subprocess
    try:
        repo_root = _repo_root_from_main()
    except RuntimeError as e:
        return f"❌ {e}"

    import json
    registry_path = repo_root / "projects" / "registry.json"
    entry = None
    if registry_path.exists():
        try:
            reg = json.loads(registry_path.read_text())
            entry = next((p for p in reg.get("projects", []) if p["slug"] == slug), None)
        except Exception:
            pass

    proj_path = repo_root / (entry.get("path", f"projects/{slug}") if entry else f"projects/{slug}")
    git_dir = proj_path / ".git"
    if not git_dir.exists():
        return f"❌ No git repo found for project '{slug}' at {proj_path}"

    try:
        r = subprocess.run(
            ["git", "log", f"-{n}", "--oneline", "--no-decorate"],
            cwd=str(proj_path),
            capture_output=True,
            text=True,
            timeout=10,
        )
        if r.returncode != 0:
            return f"❌ git log failed: {r.stderr.strip()[:200]}"
        log_lines = r.stdout.strip()
        if not log_lines:
            return f"📝 *{slug}* — no commits yet"
        return f"📝 *{slug}* — last {n} commits\n```\n{log_lines}\n```"
    except Exception as e:
        return f"❌ git error: {e}"


async def _handle_issues(filter_arg: str) -> str:
    """Handle /issues [filter]."""
    try:
        board = IssueBoard()
        all_issues = await board.list_open(limit=20)
        await board.close()
    except Exception as e:
        return f"❌ Issue board error: {e}"

    # Apply filter
    f = filter_arg.strip().lower()
    if f:
        if f in ("p0", "p1", "p2", "p3"):
            filtered = [i for i in all_issues if i.priority == f.upper()]
        elif f.startswith("project:"):
            proj = f[len("project:"):]
            filtered = [i for i in all_issues if proj in i.tags or proj in i.title.lower()]
        elif f.startswith("signal:"):
            sig = f[len("signal:"):]
            filtered = [i for i in all_issues if sig in " ".join(i.tags).lower()]
        else:
            filtered = [i for i in all_issues if f in i.title.lower() or f in " ".join(i.tags).lower()]
    else:
        filtered = all_issues[:10]

    if not filtered:
        return f"✅ No open issues matching '{filter_arg}'" if filter_arg else "✅ No open issues"

    # Priority summary line
    from collections import Counter
    counts = Counter(i.priority for i in filtered)
    p_icons = {"P0": "🟥", "P1": "🟧", "P2": "🟨", "P3": "⬜"}
    summary = " | ".join(
        f"{p_icons.get(p, '•')} {p} ({counts[p]})"
        for p in ("P0", "P1", "P2", "P3")
        if counts.get(p, 0) > 0
    )

    lines = [summary]
    for idx, iss in enumerate(filtered[:15], 1):
        ts = _ago(iss.created_at.isoformat() if iss.created_at else None)
        lines.append(f"{idx}. [{iss.priority}] {iss.title[:80]} — {ts}")
    return "\n".join(lines)


async def _handle_idea(text: str, store: MemoryStore, chat_id: str) -> str:
    """Handle /idea <text> — file into L4 memory with idea tags."""
    if not text.strip():
        return "❌ Usage: /idea <your idea text>"

    idea_key = f"idea-telegram-{int(time.time())}"
    # File under a neutral key (not chat-specific) so the planner's FTS picks it
    # up regardless of which chat_id it queries.  We also add the chat_id as a tag
    # so recent_turns() can surface it when the same user asks about their ideas.
    try:
        store.put(
            layer=Layer.L4,
            trust=TrustLevel.USER,
            key=idea_key,
            content=text.strip(),
            source="telegram-idea",
            tags=("human-input", "telegram-idea", f"chat:{chat_id}"),
        )
    except Exception as e:
        return f"❌ Failed to store idea: {e}"

    short_id = idea_key[-8:]
    return f"✅ Idea filed (id: `{short_id}`)\n_{text.strip()[:120]}_"


async def _handle_tail(slug: str, n: int, store: MemoryStore) -> str:
    """Handle /tail <slug> [N] — last N lifecycle log lines from L4 memory."""
    lifecycle_prefixes = ("🤖", "✅", "📝", "🚧", "❌")
    tag_filter = f"project:{slug}"

    try:
        rows = store._conn.execute(
            """SELECT content, created_ts FROM memory
               WHERE layer='L4' AND tags_json LIKE ?
               ORDER BY created_ts DESC LIMIT ?""",
            (f"%{tag_filter}%", n * 4),  # overfetch — we'll filter by prefix
        ).fetchall()
    except Exception as e:
        return f"❌ Memory query failed: {e}"

    lines = []
    for row in rows:
        content = row[0]
        first_line = content.splitlines()[0] if content else ""
        if any(first_line.startswith(p) for p in lifecycle_prefixes):
            lines.append(first_line[:140])
        if len(lines) >= n:
            break

    if not lines:
        return f"🔍 No lifecycle events found for '{slug}' in memory."

    return f"📋 *{slug}* tail ({len(lines)} events)\n" + "\n".join(lines)


async def _handle_morning(bc: "BridgeClient", store: MemoryStore, board: IssueBoard) -> str:
    """Handle /morning — generate a morning brief via Claude.

    Returns the brief text (caller sends it).  Caps at $0.20.
    """
    import json
    import datetime

    try:
        repo_root = _repo_root_from_main()
    except RuntimeError as e:
        return f"❌ Cannot generate morning brief: {e}"

    # Gather raw material — commits, issues, errors since 11pm yesterday
    cutoff = datetime.datetime.utcnow() - datetime.timedelta(hours=8)
    cutoff_iso = cutoff.strftime("%Y-%m-%dT%H:%M:%SZ")

    # Commits across all projects
    import subprocess
    registry_path = repo_root / "projects" / "registry.json"
    commit_snippets: list[str] = []
    if registry_path.exists():
        try:
            reg = json.loads(registry_path.read_text())
            for proj in reg.get("projects", []):
                pdir = repo_root / proj.get("path", f"projects/{proj['slug']}")
                if not (pdir / ".git").exists():
                    continue
                r = subprocess.run(
                    ["git", "log", "--oneline", "--since", cutoff_iso, "--no-decorate"],
                    cwd=str(pdir), capture_output=True, text=True, timeout=10,
                )
                if r.returncode == 0 and r.stdout.strip():
                    commit_snippets.append(f"[{proj['slug']}]\n{r.stdout.strip()}")
        except Exception:
            pass

    # Recent errors and blocks from L4 memory
    error_lines: list[str] = []
    try:
        rows = store._conn.execute(
            """SELECT content, created_ts FROM memory
               WHERE layer='L4' AND created_ts >= ?
               ORDER BY created_ts DESC LIMIT 30""",
            (cutoff.timestamp(),),
        ).fetchall()
        for row in rows:
            first = (row[0] or "").splitlines()[0]
            if first.startswith(("❌", "🚧")):
                error_lines.append(first[:140])
    except Exception:
        pass

    # Open issues filed recently
    recent_issues: list[str] = []
    try:
        issues = await board.list_open(limit=20)
        for iss in issues:
            if iss.created_at and iss.created_at >= cutoff:
                recent_issues.append(f"[{iss.priority}] {iss.title[:80]}")
    except Exception:
        pass

    # Build the brief prompt
    sections: list[str] = []
    if commit_snippets:
        sections.append("COMMITS (since ~11pm yesterday):\n" + "\n\n".join(commit_snippets))
    if error_lines:
        sections.append("ERRORS / BLOCKS:\n" + "\n".join(error_lines))
    if recent_issues:
        sections.append("NEW ISSUES:\n" + "\n".join(recent_issues))

    if not sections:
        return (
            "☀️ *Morning brief* — nothing new since last night.\n"
            "All projects quiet, no new issues, no errors."
        )

    raw_data = "\n\n---\n\n".join(sections)
    prompt = (
        f"Generate a concise morning brief for Nathan (phone screen, 15-20 lines max).\n\n"
        f"Raw data:\n{raw_data}\n\n"
        f"Format:\n"
        f"- Start with ☀️ *Morning brief — <date>*\n"
        f"- New commits: count + top 3 most interesting (pick by commit message quality)\n"
        f"- New issues: count + any P0/P1 highlighted\n"
        f"- Errors or blocks: list them\n"
        f"- Close with one sentence on what to focus on today\n"
        f"Keep it tight. No filler."
    )

    try:
        res = await bc.complete(
            prompt=prompt,
            task_id="morning-brief",
            cost_estimate_usd=0.20,
        )
        return res.content
    except Exception as e:
        return f"❌ Morning brief generation failed: {e}"


async def listen() -> int:
    bc = BridgeClient()
    store = _open_store()
    retriever = MemoryRetriever(store)
    board = IssueBoard()  # no-op when env vars absent
    try:
        while True:
            msg = await bc.inbox(timeout=25.0)
            if msg is None:
                # None means either long-poll timed out (normal) or inbox unavailable (503).
                # Sleep briefly so a tight 503 loop (e.g. Telegram not configured) doesn't spin.
                await asyncio.sleep(5)
                continue

            raw_text = msg["text"]
            chat_id = msg.get("chat_id", "unknown")
            log.info("inbound: %r", raw_text[:80])

            # /help and !help — short-circuit before any bridge call. Free, instant.
            if raw_text.strip().lower() in ("/help", "!help", "/start"):
                try:
                    await bc.notify(_HELP_TEXT)
                except BridgeUnavailable as e:
                    log.error("bridge unavailable on help reply: %s", e)
                continue

            # /budget — bridge handles Claude-API spend; we augment with cloud GPU spend.
            if raw_text.strip().lower() == "/budget":
                try:
                    await _notify_cloud_budget(bc)
                except Exception as e:  # noqa: BLE001
                    log.warning("cloud budget snapshot failed: %s", e)
                # Fall through — the bridge will also respond with its own /budget reply.

            # /digest <slug> — on-demand research synthesizer for a project.
            digest_m = re.match(r"^/digest\s+([a-z0-9][a-z0-9\-]{1,48}[a-z0-9])$",
                                raw_text.strip(), re.IGNORECASE)
            if digest_m is not None:
                digest_slug = digest_m.group(1).lower()
                try:
                    from .issue_board import IssueBoard as _IssueBoard
                    from .skills.research.synthesizer import synthesize_recent_findings as _synthesize
                    _board = _IssueBoard()
                    _digest = await _synthesize(bc, store, _board, project_slug=digest_slug)
                    await _board.close()
                    if _digest is None:
                        await bc.notify(f"Synthesizer returned no digest for '{digest_slug}'. Check logs.")
                except BridgeUnavailable as e:
                    log.error("bridge unavailable on /digest: %s", e)
                except Exception as e:
                    log.exception("digest command failed: %s", e)
                    try:
                        await bc.notify(f"Digest failed for '{digest_slug}': {str(e)[:200]}")
                    except Exception:
                        pass
                continue

            # ---------------------------------------------------------------------------
            # Phone-first commands — all pure local queries, no Claude budget.
            # ---------------------------------------------------------------------------

            # /status [<slug>]
            status_m = re.match(r"^/status(?:\s+([a-z0-9][a-z0-9\-]{0,48}[a-z0-9]?))?$",
                                raw_text.strip(), re.IGNORECASE)
            if status_m is not None:
                slug_arg = (status_m.group(1) or "").strip().lower()
                reply = await _handle_status(slug_arg)
                try:
                    await bc.notify(reply)
                except BridgeUnavailable as e:
                    log.error("bridge unavailable on /status reply: %s", e)
                continue

            # /commits <slug> [N]
            commits_m = re.match(
                r"^/commits\s+([a-z0-9][a-z0-9\-]{0,48}[a-z0-9]?)(?:\s+(\d+))?$",
                raw_text.strip(), re.IGNORECASE,
            )
            if commits_m is not None:
                c_slug = commits_m.group(1).lower()
                c_n = int(commits_m.group(2) or 5)
                reply = await _handle_commits(c_slug, min(c_n, 20))
                try:
                    await bc.notify(reply)
                except BridgeUnavailable as e:
                    log.error("bridge unavailable on /commits reply: %s", e)
                continue

            # /issues [filter]
            issues_m = re.match(r"^/issues(?:\s+(.+))?$", raw_text.strip(), re.IGNORECASE)
            if issues_m is not None:
                filter_arg = (issues_m.group(1) or "").strip()
                reply = await _handle_issues(filter_arg)
                try:
                    await bc.notify(reply)
                except BridgeUnavailable as e:
                    log.error("bridge unavailable on /issues reply: %s", e)
                continue

            # /idea <text> — file into L4 memory
            idea_m = re.match(r"^/idea\s+(.+)$", raw_text.strip(), re.IGNORECASE | re.DOTALL)
            if idea_m is not None:
                idea_text = idea_m.group(1).strip()
                reply = await _handle_idea(idea_text, store, chat_id)
                try:
                    await bc.notify(reply)
                except BridgeUnavailable as e:
                    log.error("bridge unavailable on /idea reply: %s", e)
                continue

            # /tail <slug> [N]
            tail_m = re.match(
                r"^/tail\s+([a-z0-9][a-z0-9\-]{0,48}[a-z0-9]?)(?:\s+(\d+))?$",
                raw_text.strip(), re.IGNORECASE,
            )
            if tail_m is not None:
                t_slug = tail_m.group(1).lower()
                t_n = int(tail_m.group(2) or 10)
                reply = await _handle_tail(t_slug, min(t_n, 50), store)
                try:
                    await bc.notify(reply)
                except BridgeUnavailable as e:
                    log.error("bridge unavailable on /tail reply: %s", e)
                continue

            # /morning — morning brief (burns Claude budget; cap $0.20)
            if raw_text.strip().lower() == "/morning":
                try:
                    brief = await _handle_morning(bc, store, board)
                    await bc.notify(brief)
                except BridgeUnavailable as e:
                    log.error("bridge unavailable on /morning reply: %s", e)
                except Exception as e:
                    log.exception("morning brief failed: %s", e)
                    try:
                        await bc.notify(f"❌ Morning brief failed: {str(e)[:200]}")
                    except Exception:
                        pass
                continue

            # ---------------------------------------------------------------------------

            # /yes <slug> / /no <slug> — project resume/pause commands.
            # These update .agent-state.json directly without a bridge call.
            project_cmd = _parse_project_command(raw_text.strip())
            if project_cmd is not None:
                cmd_verb, cmd_slug = project_cmd
                reply = await _handle_project_command(cmd_verb, cmd_slug)
                try:
                    await bc.notify(reply)
                except BridgeUnavailable as e:
                    log.error("bridge unavailable on project cmd reply: %s", e)
                continue

            # Telegram messages default to FULL developer permissions: every
            # message routes to tg-coder-{chat_id}, which the bridge maps to
            # Bash/Read/Write/Edit/Glob/Grep/Task + bypassPermissions +
            # --add-dir Coding_loop. Reason: there is no per-tool approval UI
            # in Telegram, so any gated tool would silently hang. The user
            # has accepted this trust boundary for the Telegram chat.
            #
            # !research / /research keeps its own routing so web tools
            # (WebSearch/WebFetch) become available for that turn.
            if raw_text.startswith(("!research ", "/research ")):
                text = raw_text[len("!research "):].lstrip() if raw_text.startswith("!research ") else raw_text[len("/research "):].lstrip()
                task_id = f"tg-research-{chat_id}"
            else:
                # !coder / /coder prefix is now redundant but still accepted.
                if raw_text.startswith(("!coder ", "/coder ")):
                    text = raw_text[len("!coder "):].lstrip() if raw_text.startswith("!coder ") else raw_text[len("/coder "):].lstrip()
                else:
                    text = raw_text
                task_id = f"tg-coder-{chat_id}"

            try:
                bundle = retriever.build_prompt(query=text, chat_id=chat_id, max_entries_per_layer=5)

                system_segments = list(bundle.system_segments) if bundle.system_segments else []
                system_segments.append(_TG_CAPABILITIES_ADDENDUM)
                system_segments.append(_ISSUE_SYSTEM_ADDENDUM)
                system_prompt = "\n\n".join(system_segments)

                prompt_parts: list[str] = []
                if bundle.user_context:
                    prompt_parts.append(bundle.user_context)
                prompt_parts.append(f"<user>{text}</user>")
                prompt = "\n\n".join(prompt_parts)

                res = await bc.complete(
                    prompt=prompt,
                    system=system_prompt,
                    task_id=task_id,
                    inbox_token=msg.get("inbox_token"),
                    cost_estimate_usd=0.05,
                )

                # Parse [ISSUE ...] markers out of the reply; file each to the board.
                clean_content, issue_markers = parse_issue_markers(res.content)
                for marker in issue_markers:
                    try:
                        issue_id = await board.create(
                            marker["title"],
                            marker["body"],
                            source="telegram",
                            priority=marker["priority"],
                            tags=marker["tags"] or None,
                        )
                        log.info(
                            "issue filed: id=%s title=%r", issue_id, marker["title"][:60]
                        )
                    except Exception as e:
                        log.warning("failed to file issue %r: %s", marker["title"], e)

                # Archive the turn in L4.
                now_ts = time.time()
                store.put(
                    layer=Layer.L4,
                    trust=TrustLevel.USER,
                    key=f"tg-{chat_id}-user-{int(msg.get('ts', now_ts))}",
                    content=text,
                    source=f"telegram:{chat_id}",
                    tags=("role:user", f"chat:{chat_id}"),
                )
                store.put(
                    layer=Layer.L4,
                    trust=TrustLevel.SYSTEM,
                    key=f"tg-{chat_id}-assistant-{int(now_ts)}",
                    content=clean_content,
                    source=f"assistant:{res.model}",
                    tags=("role:assistant", f"chat:{chat_id}"),
                )

                # Send cleaned reply (no raw [ISSUE ...] markers) to the user.
                await bc.notify(clean_content)

            except BridgeUnavailable as e:
                log.error("bridge unavailable: %s", e)
                await asyncio.sleep(5)
    finally:
        store.close()
        await bc.close()
        await board.close()


async def heartbeat() -> int:
    from pathlib import Path

    from .heartbeat import run_once, run_task
    from .tasks import TaskQueue

    bc = BridgeClient()
    store = _open_store()
    try:
        agent_task = os.environ.get("AGENT_TASK", "").strip()
        if agent_task:
            # Named-task dispatch (e.g. AGENT_TASK=ai_scan).
            res = await run_task(task=agent_task, bridge=bc, memory=store)
        else:
            state_path = Path(os.environ.get("AGENT_STATE", "/data/state.json"))
            queue_path = Path(os.environ.get("AGENT_TASKS", "/data/tasks.json"))
            dry_run = os.environ.get("AGENT_DRY_RUN", "0") == "1"
            tasks = TaskQueue(queue_path)
            res = await run_once(
                bridge=bc, tasks=tasks, state_path=state_path, dry_run=dry_run, memory=store
            )
        log.info("result: %s", res)
        if res.aborted:
            return 1
    finally:
        store.close()
        await bc.close()
    return 0


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    mode = os.environ.get("AGENT_MODE", "smoke")
    runners = {"smoke": smoke, "listen": listen, "heartbeat": heartbeat}
    runner = runners.get(mode)
    if runner is None:
        log.error("unknown AGENT_MODE=%s (expected: %s)", mode, list(runners))
        return 2
    return asyncio.run(runner())


if __name__ == "__main__":
    sys.exit(main())
