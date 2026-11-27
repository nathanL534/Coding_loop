# Projects Workspace

Autonomous long-running agent-driven projects that commit incrementally to their own
git repos, running inside the existing Coding_loop heartbeat stack.

## File Layout

```
Coding_loop/
  projects/                          ← gitignored from the parent repo
    registry.json                    ← index of all active projects
    .gitignore.template              ← copied into every new project
    <slug>/                          ← independent git repo, own .git/
      .git/
      .agent-state.json              ← what the agent was doing last (not committed)
      <project files>
```

The `projects/` directory is gitignored from `Coding_loop/` — each project has its
own independent git history, remote, and CI.

### registry.json schema

```json
{
  "version": 1,
  "projects": [
    {
      "slug": "tg-digest",
      "description": "Generate a weekly Telegram conversation digest",
      "path": "projects/tg-digest",
      "remote": "git@github.com:nathan/tg-digest.git",
      "created_at": "2026-04-22T00:00:00Z",
      "status": "active",
      "soft_daily_usd_cap": 0.50,
      "tags": ["python", "telegram"]
    }
  ]
}
```

`status` values: `"active"` | `"paused"` | `"blocked"` | `"archived"`.

### .agent-state.json schema

```json
{
  "slug": "tg-digest",
  "description": "Generate a weekly Telegram conversation digest",
  "created_at": "2026-04-22T00:00:00Z",
  "last_run_at": "2026-04-22T06:30:00Z",
  "last_sha": "a1b2c3d",
  "plan": ["step 1", "step 2", "step 3"],
  "current_step": "step 2",
  "work_units_completed": 1,
  "status": "ready"
}
```

`.agent-state.json` is gitignored inside each project — it is local-only state that
tracks what the agent was doing last. It is NOT committed to the project's git history.

## How to Create a New Project

```bash
bash Coding_loop/scripts/project-init.sh <slug> "<description>" [--remote git@github.com:user/repo.git]
```

Examples:

```bash
# Local only (no remote push):
bash Coding_loop/scripts/project-init.sh tg-digest "Weekly Telegram digest" --no-remote

# With GitHub remote (will push if SSH key is present):
bash Coding_loop/scripts/project-init.sh arxiv-tracker "Track new ML papers" \
  --remote git@github.com:nathan/arxiv-tracker.git
```

This creates:
- `projects/<slug>/` with `.gitignore`, `README.md`, `.agent-state.json`
- An initial git commit
- An entry in `projects/registry.json` with `status: "active"`

The agent will pick up the new project on the next heartbeat (within 30 minutes).

### SSH deploy key (recommended for GitHub remotes)

```bash
ssh-keygen -t ed25519 -C "agent@<slug>" -f ~/.ssh/project-keys/<slug> -N ""
# Upload ~/.ssh/project-keys/<slug>.pub → GitHub repo Settings → Deploy Keys → Allow write
# Add to ~/.ssh/config:
# Host github-<slug>
#   HostName github.com
#   User git
#   IdentityFile ~/.ssh/project-keys/<slug>
#   IdentitiesOnly yes
```

One deploy key per project — if a project agent is compromised it can only push to
its own repo, not to Coding_loop's remote.

## Heartbeat Schedule

The `project-work` heartbeat fires every **30 minutes** via launchd:

```
com.nathan.project-work  →  StartInterval=1800  →  scripts/project-work-wake.sh
```

Each wake picks the active project with the oldest `last_run_at` (round-robin), runs
one work unit, commits, and exits.

To install the launchd plist:
```bash
bash Coding_loop/scripts/install-heartbeat-plists.sh
```

To manually trigger a run for a specific project:
```bash
PROJECT_SLUG=tg-digest bash Coding_loop/scripts/project-work-wake.sh
```

Or directly via Docker:
```bash
docker compose exec -T -e AGENT_MODE=heartbeat -e AGENT_TASK=project_work \
  -e PROJECT_SLUG=tg-digest agent python -m agent.main
```

## How to Pause and Resume a Project from Telegram

Send these commands in your Telegram chat with the agent:

| Command | Effect |
|---------|--------|
| `/yes <slug>` | Unblock or resume a project. Sets status to `"ready"`. The next heartbeat (≤30 min) will retry. |
| `/no <slug>` | Pause a project. Sets status to `"paused"`. Agent skips it until you resume. |

Examples:
```
/yes tg-digest     ← retry after a blocked state
/no tg-digest      ← pause while you review progress
/yes tg-digest     ← resume after pause
```

The agent replies immediately confirming the status change.

## Cost Model

### Two-layer budget enforcement

1. **Soft layer (heartbeat):** Before dispatching a work unit, the heartbeat checks
   `.agent-state.json` (and registry `soft_daily_usd_cap`). Projects over their soft
   cap are skipped and Nathan is notified.

2. **Hard layer (bridge):** The existing `BudgetTracker` enforces `daily_cap_usd`
   and `per_request_cap_usd`. This cannot be bypassed — a `BudgetExceeded` exception
   terminates the heartbeat immediately.

### Per-unit and daily caps

| Cap | Value | Where set |
|-----|-------|-----------|
| Per-work-unit cost cap | $0.30 | `_WORK_UNIT_COST_CAP` in `work_loop.py` |
| Per-project soft daily cap | $0.50 (default) | `soft_daily_usd_cap` in `registry.json` |
| Global daily cap | Configured in bridge `config.toml` | Bridge (hard enforcer) |

Worst-case: 48 wakes/day × $0.30/call = $14.40/day — prevented by the bridge global cap.

## Path Traversal Protection

Before every work unit, the heartbeat resolves the project path to its canonical
absolute form and verifies it is:

1. A direct child of `Coding_loop/projects/` (exactly one path level)
2. Not escaping via `..` components

If the check fails:
- The work unit is refused immediately
- A P0 issue is filed to the Notion board
- A `⚠️` warning is pushed to Telegram
- The project's status is NOT updated (state preserved for inspection)

This prevents a crafted registry entry like `"path": "../../../../etc"` from
redirecting file writes outside the workspace.

## Proactive Telegram Notifications

On each work unit the agent sends:

| Event | Message |
|-------|---------|
| Start | `🤖 [<slug>] Starting work unit: <step>` |
| Done | `✅ [<slug>] Done: <action>. Tests: N pass. Files: <list>. Next: <proposed>.` |
| New sub-task discovered | `📝 [<slug>] Found new sub-task: <title>.` |
| Blocked | `🚧 [<slug>] BLOCKED on <step>: <reason>. /yes <slug> to retry, /no <slug> to skip.` |
| Error | `❌ [<slug>] Error: <summary>. State preserved.` |
| Path traversal rejected | `⚠️ Path traversal attempt rejected for slug=<slug>` |

## Roadmap

### Phase 2 (next dispatch)
- Per-project `budget_used_usd` tracking in `.agent-state.json`
- Morning brief includes per-project status table
- `!project list` Telegram command shows registry
- `!project pause <slug>` / `!project resume <slug>` as aliases for /no /yes

### Phase 3 — Modal / RunPod cloud-GPU integration
- `cloud_gpu.py` skill: spin up a Modal or RunPod instance for GPU-intensive steps
- Project plans can include `"type": "gpu"` steps; heartbeat routes those to cloud
- Cloud spend cap tracked separately in registry.json
- Training-run verifier: checks loss curves, gradient norms, alerts on divergence

### Phase 4 — Automatic CI feedback loop
- GitHub Actions on project repos → webhook → bridge `/v1/inbox`
- Heartbeat reads CI failures next wake, injects error context, retries the step
- LLM judge sub-call: "Does this meet the spec?" before auto-merge
- Auto-merge for passing PRs under $0.20 per unit (opt-in per project)

### Phase 5 — Self-modification (careful)
- Coding_loop itself becomes a research project subject
- Hard gates: approval flow, protected-files manifest, evolve/ branches only
- See `docs/research-projects-architecture.md §Phase Plan` for full gating criteria
