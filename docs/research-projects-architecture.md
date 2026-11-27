# Research Projects Architecture

> Design doc for autonomous long-running agent-driven research projects that commit
> incrementally to their own GitHub repos, running inside the existing Coding_loop stack.
>
> Status: **Draft — April 2026**

---

## 1. One-Paragraph Summary

The recommended architecture is **independent per-project git repos stored under
`Coding_loop/projects/<slug>/`**, each initialized as a standalone `.git` repo (not a
submodule, not a worktree of the parent). A lightweight manifest file
(`Coding_loop/projects/registry.json`) indexes active projects. The agent loop wakes via
launchd on an existing heartbeat cadence, reads the registry, and picks the
highest-priority project that isn't budget-blocked. Within a project, the agent works
in bounded "work units" (~30-min wall-clock, ~$0.10 per unit), commits atomically on
unit completion, and pushes to a GitHub remote via a per-project SSH deploy key. State
across wakes lives in a project-local `.agent-state.json` + the existing L4 memory
layer scoped by `project_id`. The main `Coding_loop/` repo never knows about project
internals — it only sees `projects/` as a gitignored directory. The trade-off accepted:
Nathan must `cd` into a project dir to inspect it interactively; the payoff is complete
git-history isolation, independent CI, and zero risk of a research project's junk
commits polluting the Coding_loop audit trail.

---

## 2. Layout Diagram

```
/Users/nathan_mini/claude/nathan_harness/projects/personal_agent/
│
├── Coding_loop/                  ← Main repo (git root). Nathan codes here.
│   ├── .git/                     ← Main repo history. Never touched by project agents.
│   ├── .gitignore                ← Contains: projects/   (entire subtree ignored)
│   ├── agent/                    ← Agent loop, heartbeat, memory, skills
│   ├── claude-bridge/            ← Bridge policy / budget / audit (protected)
│   ├── safety/                   ← Protected files (read-only to container)
│   ├── docs/
│   │   └── research-projects-architecture.md  ← YOU ARE HERE
│   ├── reference/
│   │   └── projects/             ← OSS reference code copies (read-only, no auto-edit)
│   │
│   └── projects/                 ← GITIGNORED. Lives on disk, not in Coding_loop history.
│       ├── registry.json         ← Active project manifest (read by heartbeat)
│       │
│       ├── tg-digest/            ← Example: Telegram weekly digest utility
│       │   ├── .git/             ← Independent git repo. Pushed to github.com/nathan/tg-digest
│       │   ├── .agent-state.json ← Per-project agent state (plan, step, branch, spend)
│       │   ├── .gitleaks.toml    ← Secret-scanning config, copied at project init
│       │   ├── .github/
│       │   │   └── workflows/
│       │   │       └── ci.yml    ← Project's own CI (tests → notify agent on fail)
│       │   ├── src/
│       │   └── ...
│       │
│       └── arxiv-tracker/        ← Another independent project
│           ├── .git/
│           ├── .agent-state.json
│           └── ...
│
└── (rest of harness)
```

**Why projects/ is gitignored in Coding_loop:**
- Keeps Coding_loop's history clean.
- Lets each project have its own remote, its own branch model, its own CI.
- No nested-submodule UX pain (no `git submodule update --init --recursive`, no
  detached HEAD disasters, no missing `.git` on fresh clone of the parent).
- Nathan's interactive `git log` in Coding_loop always shows Coding_loop commits.

**Where state lives:**

| Data | Location |
|---|---|
| Project plan, current step, budget used | `projects/<slug>/.agent-state.json` |
| Cross-wake memory, L4 archive | Agent memory SQLite, keyed by `project_id=<slug>` |
| Project registry (list, priority, budget caps) | `projects/registry.json` |
| Git history + code | `projects/<slug>/.git/` → GitHub remote |
| CI feedback | GitHub Actions → webhook → bridge `/v1/inbox` (Phase 3+) |

---

## 3. Project Lifecycle

### Step 0 — Create

```bash
# Nathan sends from Telegram: "!project new tg-digest"
# Bridge routes to project-init- task_id (coder tools granted)

# Agent runs on host (not in container) via tg-coder- prefix:
cd /Users/nathan_mini/claude/nathan_harness/projects/personal_agent/Coding_loop/projects
mkdir tg-digest && cd tg-digest

git init
git remote add origin git@github-tg-digest:nathan/tg-digest.git  # SSH alias, see §Git Workflow
cp ../../scripts/project-templates/gitleaks.toml .gitleaks.toml
cp ../../scripts/project-templates/ci.yml .github/workflows/ci.yml

# Write initial .agent-state.json
cat > .agent-state.json << 'EOF'
{
  "project_id": "tg-digest",
  "status": "planning",
  "plan": null,
  "step": 0,
  "total_steps": null,
  "branch": "main",
  "budget_used_usd": 0.0,
  "budget_cap_usd": 5.0,
  "last_wake_ts": null,
  "notes": ""
}
EOF

# Register in registry
# registry.json entry:
{
  "slug": "tg-digest",
  "path": "projects/tg-digest",
  "priority": 10,
  "status": "active",
  "budget_cap_usd": 5.0,
  "created": "2026-04-22"
}
```

### Step 1 — Plan

First wake after creation, agent calls bridge with `task_id=research-<slug>-plan`:

1. Reads `.agent-state.json` (status=planning).
2. Generates a numbered task list: `["Set up project skeleton", "Implement Telegram
   export reader", "Build weekly digest formatter", "Write tests", "Write README"]`.
3. Writes plan back to `.agent-state.json` (status=ready, step=0).
4. Commits: `git commit -m "chore: initial scaffold + plan"`.
5. Pushes: `git push -u origin main`.
6. Notifies Nathan via Telegram: "tg-digest plan ready — 5 steps, $5 budget."

### Step 2 — Work Loop (one unit per wake)

Each heartbeat wake that picks this project:

```
1. Load .agent-state.json
2. Check budget: if budget_used >= budget_cap → pause, notify Nathan
3. Check circuit breaker: if same step failed 3x → pause, notify Nathan
4. Read plan[step] — the current work unit
5. Call bridge.complete(task_id="research-<slug>-<step>", ...)
   - Tools available: Read, Write, Edit, Glob, Grep, Bash (inside project dir only),
     WebSearch/WebFetch (research- prefix)
6. Agent performs the work unit
7. Run project's own tests (e.g. `pytest` or `npm test`)
8. If tests pass:
   a. git add -A && git commit -m "<conventional message>"
   b. git push origin main (or feature branch)
   c. step += 1; budget_used += actual_spend
   d. Save .agent-state.json
9. If tests fail:
   a. fail_count += 1
   b. Save .agent-state.json with notes
   c. Next wake retries (up to 3x), then circuit-breaks
```

### Step 3 — Verify

After the final planned step, before declaring done:

1. Run full test suite.
2. Run gitleaks scan: `gitleaks detect --source . --no-git` — fail if secrets found.
3. Agent self-reviews: "Does this meet the original brief?" (LLM judge sub-call).
4. Open a GitHub PR (from `work/final-review` branch → main) if multi-step work
   was done on a branch.
5. Notify Nathan: "tg-digest ready for review. PR: <url>. Tests: pass."
6. Await Nathan's `/yes` or `/no` from Telegram (uses existing approval flow).

### Step 4 — Push / Merge

- Nathan approves → agent merges PR, tags release: `git tag v1.0.0 && git push --tags`.
- Nathan rejects with comment → agent enqueues a correction step, loops back to Step 2.

### Step 5 — Archive

```
.agent-state.json: status = "archived"
registry.json: status = "archived"
L4 memory: store full project summary under project_id=tg-digest, layer=L4
```

Project dir stays on disk (Nathan's reference). Agent stops scheduling wakes for it.

---

## 4. Comparison Table

### 4a. File-System Layout

| Option | How it works | Pros | Cons | Verdict |
|---|---|---|---|---|
| **Independent repos in `projects/`** (recommended) | Each `projects/<slug>/` has its own `.git/`. Parent ignores the dir. | Full history isolation; independent CI; no parent coupling; easy to delete/archive | Nathan must cd in; no parent-level `git log` across projects | **PICK** |
| Git worktrees | One Coding_loop branch per project; `git worktree add projects/<slug> <branch>` | Shared `.git/` objects (dedup); one remote | Shared history; deleting a worktree is footgunny; project agents can see Coding_loop branches; 371-worktree documented ceiling | Skip for research (use for parallel short tasks on Coding_loop itself) |
| Git submodules | `projects/<slug>` is a submodule of Coding_loop | Explicit version pinning | Notorious UX hell: detached HEAD, two-step clone, `update --init`, subtle staging differences | Avoid — only cite in post-mortems |
| Separate top-level repos entirely | Projects live at `~/research/<slug>/`, separate from Coding_loop dir tree | Cleanest separation | No co-location; harder for heartbeat to discover; requires separate mount in container | Good for P3+ if project count > 10 |

### 4b. Agent Loop / Scheduling

| Option | How it works | Pros | Cons | Verdict |
|---|---|---|---|---|
| **Existing heartbeat + registry** (recommended) | Heartbeat reads `registry.json`, picks one project per wake | Zero new infrastructure; fits launchd cadence; budget-aware | One project per wake (serial); slow for many concurrent | **PICK for P1** |
| Per-project launchd plist | Separate plist per project | Independent schedules | Plist sprawl; hard to pause all at once; conflicts with global budget | P2+ if parallelism needed |
| Event-driven (arxiv/GitHub webhook) | External event triggers project wake | Responsive to real-world triggers | Requires inbound webhook endpoint; complex infra | P3+ only |
| Pipecat persistent subprocess | Long-lived process per project | True concurrency | Memory/CPU per project; cannot use existing heartbeat; container resource limits | Overkill; don't port this pattern |
| Cron in container | Container-internal cron | Simple | Container cron is fragile with read-only FS; can't coordinate with host budget | Skip |

### 4c. Git Workflow

| Option | Verdict | Notes |
|---|---|---|
| **One commit per work unit** (recommended) | PICK | Atomic, reviewable, matches heartbeat cadence |
| One commit per file change | Too granular | Noise in history; hard to revert a logical change |
| Squash on PR merge | Use for PR → main merge only | Keep work-unit commits on branch; squash for clean main |
| PR for each unit, direct push to main for small changes | PICK | Units <50 LOC can push direct; bigger work lands via PR |
| SSH deploy key per project | PICK | See §Git Credentials |
| Single host-wide SSH key | Avoid | Compromised project exposes all repos |
| GitHub Actions CI feedback to agent | P3 | Webhook → bridge `/v1/inbox` → heartbeat reads it next wake |

### 4d. Resumability / State

| Option | Verdict | Notes |
|---|---|---|
| **`.agent-state.json` in project dir** (recommended) | PICK | Visible, auditable, part of project repo (gitignored or committed with `.gitignore`-exempt rule) |
| L4 memory only | Complement, not replace | Too expensive to search at every wake; use for summaries + long-term recall |
| Separate state DB in agent-data volume | Possible | Adds infra complexity; `.agent-state.json` is simpler and co-located |
| In-context only (no persistence) | Hard no | Breaks across wakes; context window not persistent |

**Wake-up protocol:**

```
1. Load .agent-state.json
2. Retrieve L4 entries tagged project_id=<slug> (top 5 by recency)
3. Build prompt: "You are resuming work on <slug>. Plan: [...]. Last completed: step N.
   Notes from last wake: [...]. Continue with step N+1."
4. Agent has no memory of previous turns — only what's in the structured state + L4 recall.
```

This is the same pattern aider uses: reconstruct context from the git graph + structured
state, not from a transcript.

### 4e. Verification Loop

| Option | Verdict | Notes |
|---|---|---|
| **Tests pass → self-judge → Nathan approval** (recommended) | PICK | Tests are the objective gate; LLM judge catches "technically passes but wrong"; Nathan is final arbiter |
| Tests only | Too narrow | Misses semantic correctness |
| LLM judge only | Too slow and expensive | Use as complement to tests |
| Fully automatic merge if tests pass | P3 only | Don't automate merge until track record established over ≥5 projects |
| External evaluator process | P4+ | Only worth it for safety-critical projects |

### 4f. Resource Budget

| Dimension | P1 setting | P2 setting | Notes |
|---|---|---|---|
| Per-project daily cap | $0.50/day | Configurable in registry.json | Enforced by checking budget_used in .agent-state.json before each work unit |
| Global daily cap | Existing bridge budget | Same | Bridge remains the hard enforcer; per-project is a soft layer on top |
| Concurrent projects | 1 (serial) | Up to 3 | P1: one project per wake; P2: parallel heartbeat workers |
| Max wall-clock per unit | 30 min (bridge per-request cap) | Same | Bridge `per_request_cap_usd` already handles this indirectly |
| Circuit breaker | 3 failures on same step → pause | Same | Notify Nathan; don't burn budget retrying the same broken thing |

### 4g. Failure Modes

| Failure | Detection | Response |
|---|---|---|
| Agent loops on hard task | fail_count ≥ 3 on same step | Pause project, Telegram alert, log to L4 |
| Broken code merged to main | CI fails after push | GitHub Actions → webhook → bridge inbox → heartbeat reads → files issue + notifies |
| Agent commits secrets | gitleaks pre-commit hook + CI scan | Hook blocks commit; if bypassed, CI catches it and opens a security issue |
| Stuck waiting for approval | Morning brief lists pending approvals | Nightly digest already in heartbeat; approval item added to it |
| Project repo grows unbounded | (Not auto-detected in P1) | P2: weekly `git gc` step; P3: "consolidation" task in registry |
| Runaway spend across projects | Per-project cap + bridge daily cap | Two-layer hard stop; bridge is authoritative |
| Agent self-edits Coding_loop | Safety gate + protected-files manifest | Project dir is outside bridge's "evolver" write scope; Bash paths scoped to project dir only |

---

## 5. Novel Elements

Standard autonomous coding agents (SWE-agent, OpenHands, aider, smol-developer) all
share a core pattern: **take a single issue or spec → produce code → done**. What Nathan
is asking for is materially different:

| Property | Standard agents | Nathan's requirement | Novel? |
|---|---|---|---|
| Session length | Single run (minutes to hours) | Days to weeks | Yes — state across N wakes |
| Git relationship | Clones a target repo temporarily | Owns and curates the repo long-term | Moderate novelty |
| Scheduling | On-demand | Heartbeat / cron-driven | Yes — autonomous wakeup without human trigger |
| Budget scope | Per-run | Per-project across many runs | Yes — persistent spend accounting |
| Verification | Tests + optional PR | Tests + LLM judge + Nathan approval | Moderate |
| Self-modification risk | N/A (disposable sandbox) | Agent stack is itself in the same filesystem | **High novelty / high risk** |

**What's genuinely novel here:**

1. **Persistent project state across wakes with no chat history.** Every wake is a cold
   start. The agent must reconstruct intent from structured state, not conversation
   memory. This is closer to how humans use issue trackers than how LLMs are usually
   used.

2. **Per-project budgets summing to a host-global cap.** No OSS agent framework
   implements this natively. The existing `BudgetTracker` in the bridge needs a
   `project_id` dimension added.

3. **Heartbeat-integrated project scheduler.** The heartbeat already picks tasks from a
   queue; extending it to pick a project from `registry.json` is a small delta — but the
   pattern of "the same heartbeat loop manages both ad-hoc tasks AND long-running
   projects" is not documented elsewhere.

4. **Recursive self-edit risk.** Because `projects/` lives inside the Coding_loop
   directory tree and the agent has Write/Bash tools, a poorly scoped task_id could let
   a project agent clobber `agent/` or `claude-bridge/` files. This must be mitigated
   explicitly (see §Hard Constraints).

**What's stealable from OSS:**

- **Aider's repo-map approach** for context compression: instead of passing full file
  contents, pass a class/function signature map of the project so the agent can target
  specific files without reading everything. Reduces per-wake token cost.
- **Open SWE's reviewer agent pattern**: after the programmer sub-agent writes code,
  a second call checks for common errors before committing. Cheap insurance.
- **SWE-agent's ACI guard-rails**: constrain file-viewing actions to stay within a
  bounded set of files per turn; prevents the agent from reading unrelated files.
- **Ralph's exit-condition gate**: require both a completion signal in the agent's
  response AND a confirming action (e.g., test pass) before marking a step done.

---

## 6. Concrete First Project (Test Bed)

**Project: `tg-digest`**

Write a Python script that reads exported Telegram conversation history (JSON export
from the Telegram desktop app) and produces a weekly digest: top topics, most active
threads, useful links shared.

**Why this is a good test bed:**

- **Bounded**: input is a static JSON file Nathan exports manually; no live API needed
  initially. No secrets to leak.
- **Measurable**: "does it produce a readable digest?" is easy to verify.
- **Safe failure mode**: if the agent writes bad code, the worst outcome is a garbled
  text file. No external system is modified.
- **Realistic scope**: 4-5 work units, 2-3 wakes, $1-2 budget. Small enough to finish
  in one week, large enough to exercise the full lifecycle.
- **Useful output**: Nathan actually gets value from it if it works.
- **Progressive disclosure**: Phase 1 reads a local export; Phase 2 can pull live via
  Telegram API once the pattern is proven.

**Proposed plan (5 steps):**

1. Project scaffold: `pyproject.toml`, `src/tg_digest/`, `.github/workflows/ci.yml`
2. Parse Telegram JSON export → message model
3. Topic clustering (simple keyword grouping, no LLM needed for v1)
4. Weekly digest formatter → Markdown output
5. Tests + README + final review

---

## 7. Phase Plan

### Phase 1 — MVP: One Project, Manual Trigger

**Scope:** Prove the pattern works end-to-end with `tg-digest`.

- Add `projects/` to Coding_loop `.gitignore`
- Create `projects/registry.json` schema
- Create `scripts/project-templates/` (gitleaks config, CI template, `.agent-state.json` template)
- Create `scripts/project-init.sh` — one command to scaffold a new project
- Extend heartbeat's `run_task` to handle `AGENT_TASK=project_work`:
  - Load registry, pick highest-priority active project
  - Load `.agent-state.json`
  - Dispatch work-unit completion via bridge (task_id=`research-<slug>-<step>`)
  - Handle commit + push
  - Save updated state
- Add `project-` task_id prefix to `_WEB_ALLOWED_PREFIXES` in policy.py (requires
  Nathan's approval since policy.py is protected)
- Add per-project budget check (soft layer in heartbeat, before bridge call)
- Generate a per-project SSH deploy key; install to `~/.ssh/config` as aliased host
- Scaffold `tg-digest`, run it through one full lifecycle
- Verify: working digest output, clean git history, no secrets in commits

**Exit criteria:** tg-digest completes 5 steps, tests pass, Nathan reads the output.

### Phase 2 — Multi-Project + Per-Project Budget

- Registry supports N projects; heartbeat picks by priority + budget headroom
- Add `budget_used_usd` tracking in `.agent-state.json`; update after each bridge call
  using actual spend from bridge's `BudgetSnapshot`
- Morning brief includes per-project status table
- `!project list` Telegram command shows registry
- `!project pause <slug>` and `!project resume <slug>` Telegram commands
- Run 2 projects concurrently (one per wake pass, not parallel)

**Exit criteria:** 3 different projects running simultaneously without budget conflicts.

### Phase 3 — Automatic Verification + CI Feedback Loop

- GitHub Actions CI on project repos: on push, run tests → if fail, call a webhook
- Bridge receives webhook on `/v1/inbox` → heartbeat reads it next wake → files a
  "CI failed" step back into the project's `.agent-state.json`
- Agent automatically retries the failing step with CI error context injected
- LLM judge sub-call after test pass: "Does this meet the spec in `.agent-state.json`?"
- Auto-merge PRs where: tests pass + LLM judge approves + cost < $0.20 for the unit
- Nathan notified but not required to approve routine merges

**Exit criteria:** A project's CI failure is detected and retried without Nathan
touching it. One auto-merge observed and verified correct.

### Phase 4 — Self-Modifying (Careful)

This is where Coding_loop itself becomes a research project subject — the agent can
propose improvements to `Coding_loop/agent/skills/` or add new heartbeat task types.

**Hard gates before enabling P4:**
- Existing evolver + protected-files manifest is already in place (Phase 5 in PHASES.md)
- All P4 changes must go through the existing approval flow (Telegram yes/no)
- NEVER allow a project agent to edit `claude-bridge/` or `safety/` — add explicit
  path checks in the task dispatch layer (reject any Write/Edit with path containing
  `claude-bridge/` or `safety/` in the project_work task handler)
- Maintain separate `evolve/<date>` branches; no direct-to-main

**This is P4, not before.** Do not rush to self-modification.

---

## 8. Hard Constraints

### Security

**Secret leakage into public repos.**
Every project repo initialized with gitleaks pre-commit hook. Agent must run
`gitleaks detect --source . --no-git` as part of every verify step before push.
Add gitleaks to GitHub Actions CI as a second layer. Nathan must NOT give any
project agent access to Keychain, `.env` from Coding_loop, or the bridge socket
credentials. The project agent's bridge calls are authenticated by task_id prefix only
— no token sharing between projects.

**OAuth blobs and credentials in project context.**
The project agent's system prompt must never include Coding_loop's `.env` file or any
API key. The project scratchpad (`.agent-state.json`) must never store credentials.
If a project needs an API key (e.g., Telegram API for tg-digest Phase 2), that key
lives in `~/.ssh/project-secrets/<slug>.env` on the host, mounted read-only into the
relevant build step — NOT in the project repo.

**Project agent escaping its directory.**
When `project_work` task dispatches a `claude -p` call with Bash/Write/Edit tools,
the working directory passed to the subprocess must be `projects/<slug>/`. The bridge
should enforce this by prepending an `<agent-hint>You are working ONLY in the directory
<path>. Refuse any file operation outside this path.</agent-hint>` wrapper. This is a
soft control. The hard control is that the bridge's `CODER_ALLOWED_PREFIXES` should
require `project-<slug>-` task_ids, and the heartbeat script should never pass a task_id
that could grant coder tools to a non-project context. Validate paths in the heartbeat
script before dispatch.

**Public repo exposure.**
If a project repo is public, never let the agent commit anything from Coding_loop's
`agent/`, `claude-bridge/`, or `safety/` directories. The gitignore of each project
should explicitly exclude symlinks or references back to the parent.

### Runaway Budget

Two layers must both agree before spending:

1. **Soft layer (heartbeat):** reads `budget_used_usd` from `.agent-state.json`; if
   over `budget_cap_usd`, skips the project and alerts Nathan.
2. **Hard layer (bridge):** existing `BudgetTracker` enforces `daily_cap_usd` and
   `per_request_cap_usd`. This cannot be bypassed by the heartbeat.

A bug in layer 1 (e.g., corrupted state file) cannot cause runaway spend because
layer 2 always fires. A project hitting the bridge's global daily cap simply gets a
`BudgetExceeded` exception; heartbeat catches it and pauses the project.

### Recursive Self-Edit Risk

This is the biggest structural risk. The scenario: a project agent is given Bash tools,
the working directory is `projects/tg-digest/`, but it issues `../../claude-bridge/`
relative path writes. Or a future "improve Coding_loop" project has its directory set
to `Coding_loop/` itself.

Mitigations (all required):

1. **Directory jail in heartbeat dispatch.** Before calling `bridge.complete()` for a
   project, set an absolute `cwd` and validate that all Write/Edit operations stay
   within it. Parse the bridge response and reject any tool call whose path escapes
   `projects/<slug>/`.
2. **Protected-files manifest extends to project-work tasks.** The existing
   `manifest.sha256` check on every `/v1/complete` call already protects the listed
   files. Do not add project dirs to the protected list — instead, add a bridge-side
   check that `project_work` task_ids can never write to paths in
   `safety/protected-files.txt`.
3. **No "improve Coding_loop" project in P1-P3.** Explicitly ban it in the registry
   schema until Phase 4 is formally entered with Nathan's deliberate opt-in.
4. **Separate SSH identity per project.** Even if an agent escapes its directory and
   pushes bad code to GitHub, it can only push to its own repo — not to
   `Coding_loop`'s remote — because deploy keys are repo-scoped.

---

## Git Credentials

### Pattern: one SSH deploy key per project repo

```bash
# At project init time:
ssh-keygen -t ed25519 -C "agent@tg-digest" -f ~/.ssh/project-keys/tg-digest -N ""
# Upload public key to GitHub repo → Settings → Deploy Keys → Allow write access

# Add to ~/.ssh/config:
Host github-tg-digest
  HostName github.com
  User git
  IdentityFile ~/.ssh/project-keys/tg-digest
  IdentitiesOnly yes

# Clone/remote with alias:
git remote add origin git@github-tg-digest:nathan/tg-digest.git
```

Rationale: if a project agent is compromised or makes an error, it can push junk only
to its own repo. The main Coding_loop remote is not reachable from a project deploy key.

Do not use a single host-wide SSH key. Do not use a GitHub Personal Access Token stored
in the agent's environment (too broad, too easy to leak into a commit).

---

## OSS Project Assessments

### SWE-agent (princeton-nlp/SWE-agent)

**What they got right:** The Agent-Computer Interface (ACI) concept — a small, curated
set of file/search/edit actions rather than raw shell access. Their `SWE-ReX` sandboxed
execution environment gives per-task isolation. Mini-SWE-agent (100 lines, 74%+
SWE-bench) proves you don't need a framework — a tight loop with good tools beats
elaborate scaffolding.

**Where they fall short for Nathan's use case:** SWE-agent is designed for single-issue
→ single-PR runs. There is no concept of a "project" that persists across many runs. No
budget tracking. No heartbeat scheduling. No state file between runs. Disposable
sandbox means no git history accumulation — the opposite of what Nathan wants.

### OpenHands (formerly OpenDevin)

**What they got right:** Per-session Docker sandbox isolation. Event-sourced state model
with deterministic replay (V1 SDK). MCP integration. The workspace abstraction means the
same agent code can run locally or in a container with minimal changes.

**Where they fall short:** OpenHands sessions are still fundamentally ephemeral — the
container is torn down after each session. Long-term project memory is not a first-class
concept. The framework is heavy (38k stars, complex infra) and doesn't map cleanly onto
an existing bespoke stack like Coding_loop. You'd be adopting their runtime, not
plugging into Nathan's bridge.

### Aider (paul-gauthier/aider)

**What they got right:** Git-native from the ground up. Auto-commits with conventional
commit messages. Repo-map for context compression (send only relevant class/function
signatures, not whole files). `--auto-commits` mode is exactly the per-change commit
pattern needed. Dirty-file handling (commit pre-existing changes before editing) is
clean. The weak-model commit-message generator (cheap model writes the message, strong
model writes the code) is a cost-saving pattern worth stealing.

**Where they fall short:** Aider is an interactive pair-programmer, not a scheduled
autonomous agent. It has no concept of "wake up in 12 hours and continue where you left
off." No budget tracking. No heartbeat integration. `--watch` mode monitors for inline
comments, not for a registry of projects.

**Verdict: Aider has the best git workflow patterns. Steal: repo-map approach for
context compression, conventional commit messages, dirty-file pre-commit.**

### smol-developer (smol-ai/developer)

**What they got right:** Simplicity. <200 lines. One-shot project generation from a
spec. Shared-dependencies pass (the agent identifies cross-file dependencies before
writing any file, preventing incoherence). Human-in-the-loop handoff is explicit — "AI
does what it's good at, human takes over when it gets in the way."

**Where they fall short:** Truly one-shot. No incremental commits, no state, no
heartbeat, no budget. The philosophy is "generate everything at once" — antithetical to
the "work incrementally over weeks" requirement.

**Verdict: Steal the shared-dependencies planning step for the Plan phase.**

---

## Appendix: Registry Schema

```json
{
  "version": 1,
  "projects": [
    {
      "slug": "tg-digest",
      "path": "projects/tg-digest",
      "description": "Telegram weekly digest utility",
      "priority": 10,
      "status": "active",
      "budget_cap_usd": 5.0,
      "daily_cap_usd": 0.50,
      "created": "2026-04-22",
      "github_remote": "git@github-tg-digest:nathan/tg-digest.git",
      "deploy_key_path": "~/.ssh/project-keys/tg-digest",
      "tags": ["python", "telegram", "utility"]
    }
  ]
}
```

## Appendix: `.agent-state.json` Schema

```json
{
  "project_id": "tg-digest",
  "status": "ready",
  "plan": [
    "Project scaffold: pyproject.toml, src/tg_digest/, .github/workflows/ci.yml",
    "Parse Telegram JSON export → message model",
    "Topic clustering (keyword grouping)",
    "Weekly digest formatter → Markdown output",
    "Tests + README + final review"
  ],
  "step": 2,
  "total_steps": 5,
  "branch": "main",
  "budget_used_usd": 0.18,
  "budget_cap_usd": 5.0,
  "fail_count": 0,
  "last_wake_ts": 1745320000.0,
  "last_commit_sha": "a1b2c3d",
  "notes": "Step 1 done. Step 2 complete, all tests pass.",
  "ci_feedback": null
}
```
