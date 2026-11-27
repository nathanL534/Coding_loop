#!/bin/bash
# project-init.sh — scaffold a new autonomous-agent project.
#
# Usage:
#   ./project-init.sh <slug> "<one-line description>" [--remote git@github.com:user/repo.git]
#   ./project-init.sh tg-digest "Generate a weekly Telegram conversation digest"
#   ./project-init.sh tg-digest "..." --remote git@github.com:nathan/tg-digest.git
#   ./project-init.sh tg-digest "..." --no-remote    # skip remote setup entirely
#
# Creates:
#   Coding_loop/projects/<slug>/    — independent git repo
#   Coding_loop/projects/<slug>/.agent-state.json
#   Adds entry to Coding_loop/projects/registry.json

set -euo pipefail

# ── Args ──────────────────────────────────────────────────────────────────────

if [[ $# -lt 2 ]]; then
  echo "Usage: $0 <slug> \"<description>\" [--remote <git-url> | --no-remote]"
  exit 1
fi

SLUG="$1"
DESCRIPTION="$2"
REMOTE=""
NO_REMOTE=0

shift 2
while [[ $# -gt 0 ]]; do
  case "$1" in
    --remote)
      REMOTE="${2:-}"
      shift 2
      ;;
    --no-remote)
      NO_REMOTE=1
      shift
      ;;
    *)
      echo "Unknown option: $1" >&2
      exit 1
      ;;
  esac
done

# Validate slug: lowercase letters, digits, hyphens only.
if ! echo "$SLUG" | grep -qE '^[a-z0-9][a-z0-9-]+[a-z0-9]$'; then
  echo "ERROR: slug must be lowercase letters/digits/hyphens, e.g. 'tg-digest'" >&2
  exit 1
fi

# ── Paths ─────────────────────────────────────────────────────────────────────

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
CODING_LOOP="$(cd "$SCRIPT_DIR/.." && pwd)"
PROJECTS_DIR="$CODING_LOOP/projects"
PROJECT_DIR="$PROJECTS_DIR/$SLUG"
REGISTRY="$PROJECTS_DIR/registry.json"

echo "=== project-init: $SLUG ==="
echo "  Description : $DESCRIPTION"
echo "  Project dir : $PROJECT_DIR"
echo "  Registry    : $REGISTRY"
[[ -n "$REMOTE" ]] && echo "  Remote      : $REMOTE"

# ── Guard: don't overwrite existing project ───────────────────────────────────

if [[ -d "$PROJECT_DIR" ]]; then
  echo "ERROR: $PROJECT_DIR already exists. Remove it first if you want to re-init." >&2
  exit 1
fi

# ── Create project dir + git init ─────────────────────────────────────────────

mkdir -p "$PROJECT_DIR"
git -C "$PROJECT_DIR" init -q
echo "  git init done"

# ── .gitignore ────────────────────────────────────────────────────────────────

if [[ -f "$PROJECTS_DIR/.gitignore.template" ]]; then
  cp "$PROJECTS_DIR/.gitignore.template" "$PROJECT_DIR/.gitignore"
else
  # Fallback minimal gitignore.
  cat > "$PROJECT_DIR/.gitignore" << 'EOF'
__pycache__/
*.py[cod]
.venv/
.env
.DS_Store
.agent-state.json
EOF
fi
echo "  .gitignore written"

# ── .agent-state.json ─────────────────────────────────────────────────────────

NOW_ISO="$(date -u +"%Y-%m-%dT%H:%M:%SZ")"

cat > "$PROJECT_DIR/.agent-state.json" << EOF
{
  "slug": "$SLUG",
  "description": "$DESCRIPTION",
  "created_at": "$NOW_ISO",
  "last_run_at": null,
  "last_sha": null,
  "plan": [],
  "current_step": null,
  "work_units_completed": 0,
  "status": "ready"
}
EOF
echo "  .agent-state.json written"

# ── Initial README placeholder ────────────────────────────────────────────────

cat > "$PROJECT_DIR/README.md" << EOF
# $SLUG

$DESCRIPTION

> Scaffolded by project-init.sh on $NOW_ISO.
> Agent will fill this in during the planning phase.
EOF

# ── Initial commit ────────────────────────────────────────────────────────────

git -C "$PROJECT_DIR" add .gitignore README.md
git -C "$PROJECT_DIR" commit -q -m "chore: initial scaffold for $SLUG"
echo "  initial commit done"

# ── Remote setup (optional) ───────────────────────────────────────────────────

if [[ "$NO_REMOTE" -eq 1 ]]; then
  echo "  --no-remote: skipping remote setup"
elif [[ -n "$REMOTE" ]]; then
  git -C "$PROJECT_DIR" remote add origin "$REMOTE"
  echo "  remote set: $REMOTE"
  # Test SSH connectivity before attempting push.
  # Extract host alias from remote (e.g. git@github-tg-digest:... → github-tg-digest)
  SSH_HOST=$(echo "$REMOTE" | sed -E 's|^git@([^:]+):.*|\1|')
  if ssh -o BatchMode=yes -o ConnectTimeout=5 "$SSH_HOST" git-upload-pack 2>/dev/null <<< '' ; then
    git -C "$PROJECT_DIR" push -u origin HEAD
    echo "  pushed to $REMOTE"
  else
    echo "  WARNING: SSH key not available for host '$SSH_HOST' — remote set but not pushed."
    echo "  Run: git -C $PROJECT_DIR push -u origin HEAD   once SSH key is installed."
  fi
fi

# ── Update registry.json ──────────────────────────────────────────────────────

REMOTE_ARG="$REMOTE"

# Python is guaranteed available in this environment.
python3 - "$REGISTRY" "$SLUG" "$DESCRIPTION" "$NOW_ISO" "$REMOTE_ARG" << 'PYEOF'
import json, sys
from pathlib import Path

registry_path = Path(sys.argv[1])
slug          = sys.argv[2]
description   = sys.argv[3]
created_at    = sys.argv[4]
remote        = sys.argv[5] or None

try:
    data = json.loads(registry_path.read_text())
except (FileNotFoundError, json.JSONDecodeError):
    data = {"version": 1, "projects": []}

# Dedup: remove any existing entry with same slug.
data["projects"] = [p for p in data["projects"] if p.get("slug") != slug]

entry = {
    "slug": slug,
    "description": description,
    "path": f"projects/{slug}",
    "remote": remote,
    "created_at": created_at,
    "status": "active",
    "soft_daily_usd_cap": 0.50,
    "tags": [],
}
data["projects"].append(entry)

registry_path.write_text(json.dumps(data, indent=2) + "\n")
print("  registry.json updated")
PYEOF

# ── Done ──────────────────────────────────────────────────────────────────────

echo ""
echo "=== Done! Project '$SLUG' is ready. ==="
echo ""
echo "Next steps:"
echo "  1. Inspect the project:  ls $PROJECT_DIR"
echo "  2. The agent will pick it up on the next 'project_work' heartbeat (every 30 min)."
echo "  3. Or trigger manually:"
echo "     docker compose exec -T -e AGENT_MODE=heartbeat -e AGENT_TASK=project_work agent python -m agent.main"
echo ""
if [[ -n "$REMOTE" ]]; then
  echo "  4. SSH deploy key for '$SLUG':"
  echo "     ssh-keygen -t ed25519 -C agent@$SLUG -f ~/.ssh/project-keys/$SLUG -N \"\""
  echo "     Then add the public key to your GitHub repo's Deploy Keys."
fi
