#!/usr/bin/env bash
#
# jira_to_commit.sh — Full baton from Jira issue to local commit + GitLab MR.
#
# Headless CLI equivalent of jira_to_commit.py (SDK version).
#
# Human gates:
#   1. Plan approval — after investigation, before implementation
#   2. Review approval — after review, before commit
#
# Usage: ./jira_to_commit.sh KAN-11
#
# Environment variables:
#   JIRA_EMAIL       — your Atlassian account email
#   JIRA_API_TOKEN   — API token from https://id.atlassian.com/manage-profile/security/api-tokens
#   JIRA_SITE        — your Atlassian site, e.g. your-team.atlassian.net (required)

set -euo pipefail

# ── Configuration ────────────────────────────────────────────────────────────

ISSUE="${1:?usage: ./jira_to_commit.sh <issue-key>}"

JIRA_SITE="${JIRA_SITE:?JIRA_SITE required (e.g. your-team.atlassian.net)}"
JIRA_EMAIL="${JIRA_EMAIL:?JIRA_EMAIL required}"
JIRA_API_TOKEN="${JIRA_API_TOKEN:?JIRA_API_TOKEN required}"

CHECKS_CMD="uv run ruff check . && uv run mypy . && uv run pytest tests -q"
MAX_FIX_ATTEMPTS=3

ISSUE_DIR="docs/issues"

# ── Validation ───────────────────────────────────────────────────────────────

ISSUE=$(echo "$ISSUE" | tr '[:lower:]' '[:upper:]')

if [[ ! "$ISSUE" =~ ^[A-Z]+-[0-9]+$ ]]; then
  echo "✗ Invalid issue key format: $ISSUE" >&2
  echo "  Expected format: PROJECT-123" >&2
  exit 1
fi

# ── Helpers ──────────────────────────────────────────────────────────────────

# One non-interactive call. JSON out so we get the session id back.
ask() {
  local prompt="$1"; shift
  claude -p "$prompt" \
    --output-format json \
    "$@"
}

# Extract .result from JSON response (the agent's final text output).
extract_result() {
  jq -r '.result // empty'
}

# Extract .session_id from JSON response.
extract_session() {
  jq -r '.session_id // empty'
}

# Extract .total_cost_usd from JSON response.
extract_cost() {
  jq -r '.total_cost_usd // 0'
}

# ── Stage 1: Fetch from Jira ─────────────────────────────────────────────────

fetch_jira_issue() {
  local issue_key="$1"
  local issue_file="${ISSUE_DIR}/issue-${issue_key}.md"

  echo "→ Fetching $issue_key from Jira..."

  mkdir -p "$ISSUE_DIR"

  local response
  response=$(curl -s -u "${JIRA_EMAIL}:${JIRA_API_TOKEN}" \
    "https://${JIRA_SITE}/rest/api/3/issue/${issue_key}?fields=summary,description,issuetype,priority,labels,status")

  # Check for errors
  if echo "$response" | jq -e '.errorMessages' >/dev/null 2>&1; then
    echo "✗ Jira API error: $(echo "$response" | jq -r '.errorMessages[0]')" >&2
    exit 1
  fi

  local summary issuetype priority status labels description
  summary=$(echo "$response" | jq -r '.fields.summary // "No summary"')
  issuetype=$(echo "$response" | jq -r '.fields.issuetype.name // "Unknown"')
  priority=$(echo "$response" | jq -r '.fields.priority.name // "Unknown"')
  status=$(echo "$response" | jq -r '.fields.status.name // "Unknown"')
  labels=$(echo "$response" | jq -r '(.fields.labels // []) | join(", ")')

  # Extract description text from ADF content
  description=$(echo "$response" | jq -r '
    .fields.description.content // []
    | [.[] | .content // [] | .[] | .text // empty]
    | join(" ")
    | if . == "" then "No description" else . end
  ')

  cat > "$issue_file" <<EOF
# ${issue_key}: ${summary}

**Type:** ${issuetype} | **Priority:** ${priority} | **Status:** ${status}
**Labels:** ${labels}
**Source:** https://${JIRA_SITE}/browse/${issue_key}

## Description

${description}

---
_Fetched from Jira by jira_to_commit.sh_
EOF

  echo "✓ Wrote $issue_file"
  echo "$issue_file"
}

# ── Stage 2: Check worktree ──────────────────────────────────────────────────

check_worktree_clean() {
  if [[ -n "$(git status --porcelain)" ]]; then
    echo "✗ Dirty worktree — commit or stash first" >&2
    exit 1
  fi
  echo "✓ Worktree clean"
}

# ── Stage 5: Run checks ──────────────────────────────────────────────────────

run_checks() {
  eval "$CHECKS_CMD" 2>&1
}

# ── Human gates ──────────────────────────────────────────────────────────────

# Human gate 1: approve the plan. Returns 0 if approved, 1 if rejected.
# Sets PLAN_FEEDBACK if user wants to edit.
gate_plan_approval() {
  local plan_text="$1"

  echo ""
  echo "┌─────────────────────────────────────────────────────────────────────┐"
  echo "│                        Implementation Plan                          │"
  echo "├─────────────────────────────────────────────────────────────────────┤"
  echo "$plan_text" | sed 's/^/│ /'
  echo "└─────────────────────────────────────────────────────────────────────┘"
  echo ""

  while true; do
    read -rp "Approve this plan? (y/n/edit): " response
    case "$response" in
      y|Y)
        PLAN_FEEDBACK=""
        return 0
        ;;
      n|N)
        echo "Plan rejected — aborting"
        return 1
        ;;
      edit)
        read -rp "Enter feedback for re-planning: " PLAN_FEEDBACK
        if [[ -n "$PLAN_FEEDBACK" ]]; then
          echo "Feedback noted: $PLAN_FEEDBACK"
          return 2  # Signal to re-plan
        fi
        ;;
      *)
        echo "Enter y, n, or edit"
        ;;
    esac
  done
}

# Human gate 2: approve the review. Returns 0 if approved, 1 if rejected.
gate_review_approval() {
  local review_text="$1"

  echo ""
  echo "┌─────────────────────────────────────────────────────────────────────┐"
  echo "│                           Code Review                               │"
  echo "├─────────────────────────────────────────────────────────────────────┤"
  echo "$review_text" | sed 's/^/│ /'
  echo "└─────────────────────────────────────────────────────────────────────┘"
  echo ""

  # Check for blockers
  if echo "$review_text" | grep -qi "BLOCKER"; then
    echo "⚠ Review contains BLOCKER findings"
  fi

  while true; do
    read -rp "Proceed with commit? (y/n): " response
    case "$response" in
      y|Y)
        return 0
        ;;
      n|N)
        echo "Commit rejected — changes left uncommitted"
        return 1
        ;;
      *)
        echo "Enter y or n"
        ;;
    esac
  done
}

# ── Main workflow ────────────────────────────────────────────────────────────

echo "═══════════════════════════════════════════════════════════════════════"
echo "  Jira → Commit workflow for $ISSUE"
echo "═══════════════════════════════════════════════════════════════════════"

total_cost=0

# ── Stage 1: Fetch from Jira ─────────────────────────────────────────────────
echo ""
echo "── Stage 1: Fetch issue ──────────────────────────────────────────────"
issue_file=$(fetch_jira_issue "$ISSUE")

# ── Stage 2: Check worktree ──────────────────────────────────────────────────
echo ""
echo "── Stage 2: Check worktree ───────────────────────────────────────────"
check_worktree_clean

# ── Stage 3: Investigate + Plan ──────────────────────────────────────────────
echo ""
echo "── Stage 3: Investigate + Plan ───────────────────────────────────────"

response=$(ask "Read the issue at ${issue_file}. Investigate the codebase to understand \
what needs to change. Then produce a clear implementation plan — what files \
to modify, what changes to make, in what order. Output only the plan." \
  --model opus \
  --allowedTools "Read,Glob,Grep,Bash")

session=$(echo "$response" | extract_session)
plan_text=$(echo "$response" | extract_result)
cost=$(echo "$response" | extract_cost)
total_cost=$(echo "$total_cost + $cost" | bc)

# ── Human Gate 1: Plan approval ──────────────────────────────────────────────
echo ""
echo "══ Gate 1: Plan Approval ═════════════════════════════════════════════"

PLAN_FEEDBACK=""
while true; do
  gate_plan_approval "$plan_text"
  gate_result=$?

  if [[ $gate_result -eq 0 ]]; then
    break
  elif [[ $gate_result -eq 1 ]]; then
    echo ""
    echo "Total cost: \$$(printf '%.2f' "$total_cost")"
    exit 0
  elif [[ $gate_result -eq 2 ]]; then
    # Re-plan with feedback
    echo ""
    echo "── Re-planning with feedback ─────────────────────────────────────────"
    response=$(ask "Revise the plan based on this feedback: ${PLAN_FEEDBACK}" \
      --resume "$session" \
      --allowedTools "Read,Glob,Grep,Bash")
    plan_text=$(echo "$response" | extract_result)
    cost=$(echo "$response" | extract_cost)
    total_cost=$(echo "$total_cost + $cost" | bc)
  fi
done

# ── Stage 4: Implement ───────────────────────────────────────────────────────
echo ""
echo "── Stage 4: Implement ────────────────────────────────────────────────"

response=$(ask "Now implement the approved plan. Make all necessary changes." \
  --resume "$session" \
  --allowedTools "Read,Glob,Grep,Bash,Edit,Write")

cost=$(echo "$response" | extract_cost)
total_cost=$(echo "$total_cost + $cost" | bc)

# ── Stage 5: Validate (with retry loop) ──────────────────────────────────────
echo ""
echo "── Stage 5: Validation ───────────────────────────────────────────────"

for attempt in $(seq 1 $MAX_FIX_ATTEMPTS); do
  if checks_output=$(run_checks); then
    echo "✓ All checks pass"
    break
  fi

  echo "→ Checks failed (attempt $attempt/$MAX_FIX_ATTEMPTS)"

  if [[ $attempt -ge $MAX_FIX_ATTEMPTS ]]; then
    echo "✗ Still failing after $MAX_FIX_ATTEMPTS attempts — stopping"
    echo ""
    echo "Last check output:"
    echo "$checks_output" | tail -20
    exit 1
  fi

  echo "→ Handing output back to agent..."
  response=$(ask "The checks failed. Fix them. Here is the exact output:

$checks_output" \
    --resume "$session" \
    --allowedTools "Read,Glob,Grep,Bash,Edit,Write")

  cost=$(echo "$response" | extract_cost)
  total_cost=$(echo "$total_cost + $cost" | bc)
done

# ── Stage 6: Review (fresh session) ──────────────────────────────────────────
echo ""
echo "── Stage 6: Code Review ──────────────────────────────────────────────"

response=$(ask "Review the uncommitted changes for issue ${ISSUE}. \
Look at the git diff and the modified files. \
List findings worst-first, tagged BLOCKER or NIT." \
  --model sonnet \
  --allowedTools "Read,Bash,Glob,Grep")

review_text=$(echo "$response" | extract_result)
cost=$(echo "$response" | extract_cost)
total_cost=$(echo "$total_cost + $cost" | bc)

# ── Human Gate 2: Review approval ────────────────────────────────────────────
echo ""
echo "══ Gate 2: Review Approval ═══════════════════════════════════════════"

if ! gate_review_approval "$review_text"; then
  echo ""
  echo "Total cost: \$$(printf '%.2f' "$total_cost")"
  exit 0
fi

# ── Stage 7: Commit ──────────────────────────────────────────────────────────
echo ""
echo "── Stage 7: Commit ───────────────────────────────────────────────────"

git add -A

commit_message="feat(${ISSUE,,}): implement fix for ${ISSUE}

Co-Authored-By: Claude Opus 4.5 (1M context) <noreply@anthropic.com>"

git commit -m "$commit_message"
commit_hash=$(git rev-parse --short HEAD)
echo "✓ Committed: $commit_hash"

# ── Stage 8: Push + MR ───────────────────────────────────────────────────────
echo ""
echo "── Stage 8: Push + MR ────────────────────────────────────────────────"

branch=$(git branch --show-current)
echo "→ Pushing $branch to origin..."

if ! git push -u origin "$branch" 2>&1; then
  echo "✗ Push failed" >&2
  exit 1
fi
echo "✓ Pushed"

echo "→ Creating merge request..."
mr_url=""
if mr_output=$(glab mr create \
  --title "${ISSUE}: Automated fix" \
  --description "Automated implementation for ${ISSUE}

🤖 Generated with [Claude Code](https://claude.com/claude-code)" \
  --yes 2>&1); then
  # Extract URL from output
  mr_url=$(echo "$mr_output" | grep -o 'http[^ ]*' | head -1 || true)
  if [[ -n "$mr_url" ]]; then
    echo "✓ MR created: $mr_url"
  else
    echo "✓ MR created"
  fi
else
  echo "⚠ MR creation failed — branch pushed, create MR manually"
fi

# ── Done ─────────────────────────────────────────────────────────────────────
echo ""
echo "═══════════════════════════════════════════════════════════════════════"
echo "  ✓ Workflow complete"
echo "═══════════════════════════════════════════════════════════════════════"
echo ""
echo "  Issue:      $ISSUE"
echo "  Commit:     $commit_hash"
echo "  MR:         ${mr_url:-"(create manually)"}"
echo "  Total cost: \$$(printf '%.2f' "$total_cost")"
echo ""
