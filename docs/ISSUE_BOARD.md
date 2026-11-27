# Issue Board — Setup Guide

The agent loop files issues when it discovers problems (voice failures, budget overruns, broken integrations). Issues are queued for human review and async follow-up.

**Three backend tiers, pick the one that fits:**

| Tier | Setup | Where issues live |
|------|-------|-------------------|
| Zero-config (default) | Nothing | `~/.coding-loop/issues.db` (SQLite) |
| GitHub Issues (recommended) | 3 env vars | GitHub repo of your choice |
| Notion (legacy) | 2 env vars | Notion database |

---

## `ISSUE_BACKEND` env var

| Value | Backend chosen |
|-------|---------------|
| `auto` *(default)* | GitHub if `GH_TOKEN`+`GITHUB_REPO` present, else Notion if `NOTION_TOKEN`+`NOTION_ISSUES_DATABASE_ID` present, else SQLite |
| `github` | `_GitHubIssueBackend` (if creds absent, falls back to SQLite) |
| `sqlite` | `_SqliteIssueBackend` |
| `notion` | `_NotionIssueBackend` |
| `none` | `_NoOpBackend` — all methods return None/[] silently (useful for tests) |

**Auto-detection precedence:** GitHub > Notion > SQLite

---

## Tier 1: Zero-config (default)

Nothing to configure. Issues land in `~/.coding-loop/issues.db`.

Inspect with:
```bash
sqlite3 ~/.coding-loop/issues.db "SELECT id, title, priority, status FROM issues"
```

Verify the DB exists after first run:
```bash
sqlite3 ~/.coding-loop/issues.db "SELECT count(*) FROM issues"
```
Should return `0` on a fresh install (the table exists but is empty).

The directory and schema are created automatically on first use.

---

## Tier 2: GitHub Issues (recommended)

GitHub Issues is the recommended backend for production use. You get a web UI, search, notifications, and full audit trail at no cost.

### Setup

1. **Create a dedicated repo:**
   ```bash
   gh repo create nathan/coding-loop-issues --private
   ```

2. **Create a fine-grained Personal Access Token:**
   - Go to https://github.com/settings/tokens (Fine-grained tokens)
   - Repository access: select `coding-loop-issues` only
   - Permissions: `Issues` → `Read and write`
   - Copy the token (`ghp_...`)

3. **Add to `Coding_loop/.env`:**
   ```
   ISSUE_BACKEND=github
   GITHUB_REPO=nathan/coding-loop-issues
   GH_TOKEN=ghp_...
   ```

4. **Restart the container:**
   ```bash
   docker compose up -d --force-recreate
   ```

### How GitHub issues map to the IssueBoard schema

| IssueBoard field | GitHub representation |
|------------------|-----------------------|
| `title` | Issue title |
| `body` | Issue body (markdown with `### Source`, `### Priority`, `### Context (JSON)` sections) |
| `priority` | Label `priority:P0` / `priority:P1` / `priority:P2` / `priority:P3` |
| `source` | Label `source:<source>` |
| `tags` | Labels `tag:<tag>` |
| `status=in_progress` | Label `status:in_progress` (issue stays open) |
| `status=blocked` | Label `status:blocked` (issue stays open) |
| `status=resolved` / `wontfix` | Issue closed |
| `issue_id` | GitHub issue number (as string, e.g. `"42"`) |
| Comments | Posted as GitHub issue comments |

Labels are auto-created on first use if they don't exist. Auth headers sent: `Accept: application/vnd.github+json`, `X-GitHub-Api-Version: 2022-11-28`.

### Rate limit handling

On HTTP 403 / 429, the client backs off for `min(Retry-After, 30)` seconds and retries once. A 401 propagates as `httpx.HTTPStatusError` (clean error, not a crash).

---

## Tier 3: Notion (legacy)

Kept for users who already set up Notion. **Not recommended for new installs** — use GitHub or SQLite instead.

### What you lose by keeping Notion vs switching

- No web notifications for new issues
- No PR/commit cross-references in the issue timeline
- No CLI tooling (`gh issue list`, `gh issue view`)
- Notion rich text fields are capped at 2000 chars per write
- Harder to query programmatically

### Setup (existing Notion users)

Ensure `NOTION_TOKEN` and `NOTION_ISSUES_DATABASE_ID` are in `.env`. Set `ISSUE_BACKEND=notion` explicitly (or leave as `auto` if you have no GitHub creds — auto falls through to Notion before SQLite).

<details>
<summary>Notion database schema (reference)</summary>

| Property name | Type | Notes |
|---|---|---|
| Title | Title | Built-in |
| Status | Select | Options: `open`, `in_progress`, `blocked`, `resolved`, `wontfix` |
| Priority | Select | Options: `P0`, `P1`, `P2`, `P3` |
| Source | Select | e.g. `voice-call`, `telegram`, `heartbeat`, `user`, `self-diagnosis` |
| Tags | Multi-select | Free-form |
| Created at | Created time | Auto-populated |
| Updated at | Last edited time | Auto-populated |
| Body | Rich text | Description |
| Context | Rich text | JSON blob: session IDs, log snippets |
| Owner | Rich text | Agent or human currently handling |

</details>

---

## How to disable entirely

```
ISSUE_BACKEND=none
```

All methods silently return `None` / `[]`. The agent loop continues without error. Log line you'll see:
```
WARNING agent.issue_board: IssueBoard/NoOp: create(...)  — issue filing disabled
```

---

## How the `[ISSUE ...]` marker works

Claude can file issues inline during any conversation turn:

```
[ISSUE priority=P1 tags=voice,bug] Call drops at turn 2 | The voice bridge times out when Claude asks a follow-up.
```

**Format:**
```
[ISSUE priority=<P0|P1|P2|P3> tags=<comma-separated>] <Title> | <detailed body>
```

- `priority` and `tags` are optional; priority defaults to `P2`
- The pipe `|` separator is optional
- Multiple markers in one reply are all filed

The marker line is stripped before the message reaches Telegram.

---

## Heartbeat / ai_scan hook point

```python
from agent.skills.issue_review import run_issue_review
from agent.issue_board import IssueBoard

board = IssueBoard()  # picks backend from env; zero-config = SQLite
summary = await run_issue_review(bridge=bc, board=board)
```

---

## Verify setup (any backend)

```bash
docker compose exec -T agent uv run python -c "
import asyncio
from agent.issue_board import IssueBoard

async def main():
    board = IssueBoard()
    print('Backend:', type(board._impl).__name__, '| enabled:', board._enabled)
    issue_id = await board.create('IssueBoard smoke test', 'Automated test.', source='user', priority='P3')
    print('Created issue:', issue_id)
    issues = await board.list_open(limit=5, priority_min='P3')
    print('Open issues:', [i.title for i in issues])
    await board.mark_resolved(issue_id, 'smoke test complete')
    print('Resolved. Setup OK.')
    await board.close()

asyncio.run(main())
"
```
