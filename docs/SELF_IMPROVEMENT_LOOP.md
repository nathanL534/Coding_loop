# Self-Improvement Loop

## Overview

The closed-loop self-improvement workflow autonomously picks open issues, proposes
fixes, verifies them, and commits them for Nathan's review — without ever merging
to main automatically.

## Loop Diagram

```
Notion IssueBoard (open issues, P0-P2)
         │
         ▼  [every 6h: 6am, 12pm, 6pm, midnight ET]
  improve heartbeat (scripts/improve-wake.sh → launchd)
         │
         ▼
  pick top-priority open issue (board.list_open priority_min="P2")
         │
         ▼
  mark issue: status=in_progress, owner=agent
         │
         ▼
  build prompt (issue title + body + L4 memory context)
         │
         ▼
  bridge.complete(task_id="tg-dev-improve-<issue-id>")
    → Claude gets full coder toolset (Bash, Read, Write, Edit, Glob, Grep)
    → Claude returns: unified diff + RATIONALE + TESTS hint
         │
         ├── CANNOT_FIX → comment on issue, mark blocked, notify Telegram
         │
         ▼
  verify_diff (protected-file check, secret regex, syntax, intent-match)
         │
         ├── FAIL (severity error|fatal) → comment, mark blocked, notify Telegram
         │
         ▼
  git checkout -b claude/improve-<issue-id>-<sha>
         │
         ▼
  git apply <diff>
         │
         ├── FAIL → checkout original branch, return blocked
         │
         ▼
  verify_tests (pytest on agent/ suite)
         │
         ├── FAIL → delete branch, mark blocked, notify Telegram
         │
         ▼
  git commit "[improve] <title>\n\nRefs: <id>\nTests: N passed, M failed"
         │
         ▼ (if IMPROVE_AUTO_PUSH=1)
  git push -u origin <branch>
         │
         ▼ (if IMPROVE_AUTO_PUSH=1 and push succeeded)
  gh pr create --draft  →  capture PR URL
         │
         ▼
  Telegram digest:
    "Improve: [P1] <title>
     Branch: claude/improve-...
     Verify: diff=PASS  tests=PASS
     PR: https://github.com/.../pull/N (draft)
     /yes <issue-id> to mark resolved after merge
     /no <issue-id> to reject"
         │
         ▼
  Notion issue: body += PR URL + verifier outputs
         │
         ▼ (Nathan reads Telegram, reviews PR on GitHub)
  Nathan /yes <issue-id>  →  board.mark_resolved (Notion only)
                              NOTE: Nathan still merges the PR manually
  Nathan /no <issue-id>   →  board.update(status=blocked)
```

## How to Enable

### One-time setup

1. Get a Notion integration token and create a "Coding Loop Issues" database.
2. Set env vars in `.env`:
   ```
   NOTION_TOKEN=secret_...
   NOTION_ISSUES_DATABASE_ID=<32-char database id>
   ```
3. Install the launchd plists (runs once):
   ```bash
   bash Coding_loop/scripts/install-heartbeat-plists.sh
   ```
4. Optional — enable auto-push + draft PR:
   ```
   IMPROVE_AUTO_PUSH=1
   ```
   (Add to `.env` or export before the container starts.)

### Verify it's running

```bash
launchctl list | grep improve
tail -f ~/Library/Logs/improve.out.log
```

## How to Disable

```bash
launchctl unload ~/Library/LaunchAgents/com.nathan.improve.plist
```

The agent loop and other heartbeats continue unaffected.

## Cost

| Item | Cost |
|------|------|
| Per improve run (1 diff-proposal + 1 intent-match) | ~$0.50 |
| Runs per day | 4 (6am, 12pm, 6pm, midnight ET) |
| Daily worst case | ~$2.00 |
| Monthly worst case | ~$60.00 |

In practice the agent skips runs when there are no open P0-P2 issues, so
actual cost is usually much lower.

## Safety

### Multiple blocking layers

1. **Bridge policy** (`policy.py` — protected file): `tg-dev-` task_id grants
   coder tools, but the bridge's budget/rate-limit/kill-switch still apply.
2. **`verify_diff` — protected-file check**: any diff touching `safety/`,
   `claude-bridge/src/bridge/`, `CLAUDE.md`, or `agent/src/agent/safety_gate.py`
   is rejected with severity=fatal before any git op.
3. **`verify_diff` — secret regex**: 14 patterns scan added lines before commit.
4. **`verify_diff` — syntax check**: `py_compile` on changed `.py` files.
5. **`verify_diff` — intent match**: Claude judges whether the diff matches the
   issue title (soft gate, warn-only on PARTIAL).
6. **`verify_tests`**: full pytest suite must pass before commit.
7. **No auto-merge**: agent opens a draft PR; Nathan merges manually.

### Protected files the agent can never touch

Defined in `safety/protected-files.txt`. Checked by both `verify_diff`
(static scan) and the bridge manifest hash check (runtime).

## What This Is Not

- **Not a replacement for human review.** Every change becomes a PR that Nathan
  reviews before merging. The agent proposes; Nathan decides.
- **Not auto-deploying.** The agent commits and pushes a branch — nothing gets
  deployed until Nathan merges and deploys manually.
- **Not modifying its own safety code.** Protected-file checks run on every
  proposed diff. A diff touching `safety/`, `claude-bridge/`, or the safety gate
  is rejected before it ever reaches `git apply`.
- **Not unbounded.** Each run is hard-capped at $0.50. The loop itself has no
  memory across runs — it's a cold-start every 6h.

## /yes and /no Telegram Commands

When the agent posts a digest with a PR link:

- `/yes <issue-id>` — marks the Notion issue `resolved`. **Does not merge the PR.**
  Nathan must still merge on GitHub. The command simply closes the loop in Notion
  so the next run doesn't re-pick the same issue.
- `/no <issue-id>` — marks the issue `blocked`. The agent will not auto-pick
  it again until the status changes.

These commands are handled by `handle_yes_resolution` and `handle_no_rejection`
in `agent/src/agent/skills/improve.py`. They currently need to be wired into
the Telegram gateway's command dispatch (not yet done — the gateway is a
protected file).

## Phase 5 Connection

This loop implements the "Code-proposal-from-issue" capability listed in
`docs/PHASES.md` Phase 5. See `PHASES.md` for current status.
