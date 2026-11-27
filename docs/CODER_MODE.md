# Coder Mode — Developer Tools via Telegram

## What It Does

By default every Telegram message arrives as task_id `tg-{chat_id}` and gets only
the **base tool tier** (memory, state, task queue). This is safe: the bot cannot
touch the filesystem, run shell commands, or call subagents.

Prepending a magic prefix to your message opts into an elevated tool tier for that
single turn. The prefix is stripped before the prompt reaches Claude.

| Prefix | task_id produced | Tools granted |
|--------|-----------------|---------------|
| *(none)* | `tg-{chat_id}` | Base only |
| `!coder ` or `/coder ` | `tg-coder-{chat_id}` | Base + Coder |
| `!research ` or `/research ` | `tg-research-{chat_id}` | Base + Web |

## Tool Tier Table

| Tier | Tools |
|------|-------|
| **Base** | `web_fetch`, `memory_read`, `memory_write`, `task_queue_add`, `task_queue_list`, `state_read`, `state_write` |
| **Coder** (base +) | `Bash`, `Read`, `Write`, `Edit`, `Glob`, `Grep`, `Task` |
| **Research** (base +) | `WebSearch`, `WebFetch` |

Coder mode does NOT include web search. Research mode does NOT include Bash/Edit.
These tiers are intentionally separate to minimize blast radius.

## Example Telegram Messages

```
!coder fix the typo in voice/pipeline.py line 87
/coder add a docstring to bridge/policy.py _tools_for_task_id
!coder git status
!research what is the fastest open-source TTS provider in 2026?
/research summarize the latest Anthropic safety papers
```

## Security Caveats

**There is currently NO approval gate on Bash operations.** This means:

- `!coder rm -rf /app` would work.
- `!coder git push --force` would work.
- `sudo` would be attempted (likely fail inside container, but not blocked at policy level).

Nathan must accept that "edit my codebase" includes "delete it" until evolver_gate
hooks are wired into the coder-mode path. The evolver_gate file is protected and
cannot be edited without supervisor sign-off.

Mitigations in place:
- The `!coder` prefix is explicit opt-in — casual chat never gets shell access.
- The container runs as a non-root user (verify in Dockerfile).
- The container filesystem is ephemeral; host code lives on a mounted volume.
- Audit log records every tool call and its task_id for post-hoc review.

Planned (not yet implemented):
- Route `tg-coder-` completions through `evolver_gate` for change review.
- Block known-destructive patterns (`rm -rf /`, `git push --force`) at the
  policy layer via a Bash command pre-filter.

## Git Deploy Key (v1 — Not Automatic)

The agent container has no SSH key for `git push`. Two approaches:

**Option A — Mount a deploy key (simple, less secure):**
1. Generate a deploy key on the host: `ssh-keygen -t ed25519 -f ~/.ssh/agent_deploy -N ""`
2. Add the public key as a GitHub deploy key with write access.
3. Mount read-only into the container via `docker-compose.yml`:
   ```yaml
   volumes:
     - ~/.ssh/agent_deploy:/root/.ssh/id_ed25519:ro
     - ~/.ssh/known_hosts:/root/.ssh/known_hosts:ro
   ```
4. Restart the container.

Nathan opts in by making this change himself — it is NOT done automatically.

**Option B — Host-side git helper (more secure):**
The container calls a bridge endpoint or Unix socket helper that runs `git push`
on the host, never holding the SSH key inside the container. More work to implement.

For v1, do nothing. When Nathan is ready: mount the key and restart.

## How to Verify Coder Mode End-to-End

After restarting the bridge, send this curl to confirm `Bash` appears in the
audit log for a coder task_id:

```bash
curl --unix-socket /tmp/claude-bridge.sock \
  -X POST http://localhost/v1/complete \
  -H 'Content-Type: application/json' \
  -d '{
    "prompt": "ls",
    "task_id": "tg-coder-test",
    "cost_estimate_usd": 0.01,
    "tools": [{"name": "Bash"}]
  }'
```

Expected: response includes `Bash` in `allowed_tool_names` / audit log.

Then verify base mode strips it:
```bash
curl --unix-socket /tmp/claude-bridge.sock \
  -X POST http://localhost/v1/complete \
  -H 'Content-Type: application/json' \
  -d '{
    "prompt": "ls",
    "task_id": "tg-test",
    "cost_estimate_usd": 0.01,
    "tools": [{"name": "Bash"}]
  }'
```

Expected: `Bash` NOT in `allowed_tool_names`.

## Restart Procedure

After any change to `policy.py`:

```bash
# 1. Regen safety manifest
cd Coding_loop/claude-bridge
.venv/bin/python -m bridge.manifest generate /path/to/Coding_loop

# 2. Restart bridge
launchctl unload ~/Library/LaunchAgents/com.nathan.claude-bridge.plist
launchctl load  ~/Library/LaunchAgents/com.nathan.claude-bridge.plist

# 3. Restart agent container
docker compose -f Coding_loop/docker-compose.yml restart agent

# 4. Health check
curl --unix-socket /tmp/claude-bridge.sock http://localhost/v1/health
```
