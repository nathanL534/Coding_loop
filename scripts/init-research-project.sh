#!/bin/bash
# init-research-project.sh — scaffold a new autonomous research project.
#
# Extends project-init.sh by copying THESIS_TEMPLATE.md into the new project
# as thesis.md (with placeholder substitutions) so the planner has a north star.
#
# Usage:
#   ./init-research-project.sh <slug> "<one-line description>"
#   ./init-research-project.sh own-model "Test graded reward signals at 100-300M scale"
#
# Creates:
#   Coding_loop/projects/<slug>/            — via project-init.sh
#   Coding_loop/projects/<slug>/thesis.md   — from THESIS_TEMPLATE.md

set -euo pipefail

# ── Args ──────────────────────────────────────────────────────────────────────

if [[ $# -lt 2 ]]; then
  echo "Usage: $0 <slug> \"<description>\""
  exit 1
fi

SLUG="$1"
DESCRIPTION="$2"

# ── Paths ─────────────────────────────────────────────────────────────────────

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
CODING_LOOP="$(cd "$SCRIPT_DIR/.." && pwd)"
PROJECTS_DIR="$CODING_LOOP/projects"
PROJECT_DIR="$PROJECTS_DIR/$SLUG"
TEMPLATE="$PROJECTS_DIR/THESIS_TEMPLATE.md"

# ── Step 1: run project-init.sh ───────────────────────────────────────────────

echo "=== init-research-project: $SLUG ==="
echo ""
bash "$SCRIPT_DIR/project-init.sh" "$SLUG" "$DESCRIPTION" --no-remote
echo ""

# ── Step 2: copy thesis template ──────────────────────────────────────────────

if [[ ! -f "$TEMPLATE" ]]; then
  echo "WARNING: THESIS_TEMPLATE.md not found at $TEMPLATE — skipping thesis.md copy."
else
  cp "$TEMPLATE" "$PROJECT_DIR/thesis.md"
  echo "=== thesis.md written to $PROJECT_DIR/thesis.md ==="
  echo ""
  echo "NEXT: edit $PROJECT_DIR/thesis.md — fill in every placeholder."
  echo "      The planner reads this file on every heartbeat wake."
fi

# ── Done ──────────────────────────────────────────────────────────────────────

echo ""
echo "=== Research project '$SLUG' ready. ==="
echo ""
echo "Steps:"
echo "  1. Fill in thesis:  \$EDITOR $PROJECT_DIR/thesis.md"
echo "  2. The planner picks it up on the next project_work heartbeat."
echo "  3. Weekly digest: launchd fires Sunday 9am ET, or on-demand:"
echo "     /digest $SLUG   (from Telegram)"
echo "  4. Track hypothesis history in L3 memory (HypothesisLog)."
