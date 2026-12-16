#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["claude-agent-sdk", "httpx", "rich"]
# ///
"""
jira_to_commit.py — Full baton from Jira issue to local commit + GitLab MR.

Usage: uv run jira_to_commit.py KAN-11

Human gates:
  1. Plan approval — after investigation, before implementation
  2. Review approval — after review, before commit

Environment variables:
  JIRA_EMAIL       — your Atlassian account email
  JIRA_API_TOKEN   — API token from https://id.atlassian.com/manage-profile/security/api-tokens
  JIRA_SITE        — your Atlassian site, e.g. your-team.atlassian.net (required)
  JIRA_PROJECT     — project key (default: KAN)
"""

import os
import re
import subprocess
import sys
import warnings
from pathlib import Path

import httpx
from claude_agent_sdk import (
    AssistantMessage,
    CanUseToolShadowedWarning,
    ClaudeAgentOptions,
    ClaudeSDKClient,
    PermissionResultAllow,
    PermissionResultDeny,
    ResultMessage,
    TextBlock,
    ToolUseBlock,
    query,
)
from rich.console import Console
from rich.panel import Panel
from rich.rule import Rule

# Silence expected warning about allowed_tools shadowing can_use_tool
warnings.filterwarnings("ignore", category=CanUseToolShadowedWarning)

# Windows console encoding fix
sys.stdout.reconfigure(encoding="utf-8")

console = Console(legacy_windows=False)

# ── Configuration ────────────────────────────────────────────────────────────

# No default site: a hard-coded one would send credentials to someone else's Jira.
JIRA_SITE = os.environ.get("JIRA_SITE", "")
JIRA_PROJECT = os.environ.get("JIRA_PROJECT", "KAN")
JIRA_EMAIL = os.environ.get("JIRA_EMAIL", "")
JIRA_API_TOKEN = os.environ.get("JIRA_API_TOKEN", "")

# Argument lists, not one shell string: no shell=True means no shell injection
# surface (Bandit B602), and each step runs in order like the old `&&` chain.
CHECKS_CMDS: list[list[str]] = [
    ["uv", "run", "ruff", "check", "."],
    ["uv", "run", "mypy", "."],
    ["uv", "run", "pytest", "tests", "-q"],
]
CHECKS_DIR = "."  # run from project root
MAX_FIX_ATTEMPTS = 3

ISSUE_DIR = Path("docs/issues")

# ── Tool call display ────────────────────────────────────────────────────────

_TOOL_STYLES = {
    "Read": "cyan", "Grep": "cyan", "Glob": "cyan", "WebFetch": "cyan", "WebSearch": "cyan",
    "Edit": "yellow", "Write": "yellow", "MultiEdit": "yellow",
    "Bash": "magenta", "PowerShell": "magenta",
    "Skill": "bold green", "Task": "bold green",
}
_DETAIL_KEYS = ("file_path", "command", "pattern", "description", "subagent_type", "prompt", "url", "path")
_MAX_DETAIL_LEN = 80


def print_tool_call(block: ToolUseBlock) -> None:
    """One colored line per tool call."""
    detail = ""
    for key in _DETAIL_KEYS:
        value = block.input.get(key)
        if value:
            detail = str(value).splitlines()[0].strip()
            if len(detail) > _MAX_DETAIL_LEN:
                detail = detail[: _MAX_DETAIL_LEN - 1] + "…"
            break
    style = _TOOL_STYLES.get(block.name, "white")
    label = f"[{style}]{block.name}[/{style}]"
    console.print(f"  [dim]→[/dim] {label}" + (f"[dim]: {detail}[/dim]" if detail else ""))


def print_text(block: TextBlock) -> None:
    """Print assistant text."""
    console.print(f"  {block.text}")


# ── Stage 1: Fetch from Jira ─────────────────────────────────────────────────

def fetch_jira_issue(issue_key: str) -> Path:
    """Fetch issue from Jira REST API and write to docs/issues/."""
    if not JIRA_SITE or not JIRA_EMAIL or not JIRA_API_TOKEN:
        console.print("[bold red]✗ JIRA_SITE, JIRA_EMAIL and JIRA_API_TOKEN required[/bold red]")
        sys.exit(1)

    console.print(f"[dim]Fetching {issue_key} from Jira...[/dim]")

    url = f"https://{JIRA_SITE}/rest/api/3/issue/{issue_key}"
    params = {"fields": "summary,description,issuetype,priority,labels,status"}

    try:
        response = httpx.get(
            url,
            params=params,
            auth=(JIRA_EMAIL, JIRA_API_TOKEN),
            timeout=30,
        )
        response.raise_for_status()
    except httpx.HTTPStatusError as e:
        console.print(f"[bold red]✗ Jira API error: {e.response.status_code}[/bold red]")
        sys.exit(1)
    except httpx.RequestError as e:
        console.print(f"[bold red]✗ Network error: {e}[/bold red]")
        sys.exit(1)

    data = response.json()
    fields = data.get("fields", {})

    summary = fields.get("summary", "No summary")
    issue_type = fields.get("issuetype", {}).get("name", "Unknown")
    priority = fields.get("priority", {}).get("name", "Unknown")
    status = fields.get("status", {}).get("name", "Unknown")
    labels = ", ".join(fields.get("labels", []))

    # Extract description text from ADF content
    description_parts = []
    desc_content = fields.get("description", {})
    if desc_content:
        for block in desc_content.get("content", []):
            for item in block.get("content", []):
                if text := item.get("text"):
                    description_parts.append(text)
    description = " ".join(description_parts) or "No description"

    ISSUE_DIR.mkdir(parents=True, exist_ok=True)
    issue_file = ISSUE_DIR / f"issue-{issue_key}.md"

    content = f"""# {issue_key}: {summary}

**Type:** {issue_type} | **Priority:** {priority} | **Status:** {status}
**Labels:** {labels}
**Source:** https://{JIRA_SITE}/browse/{issue_key}

## Description

{description}

---
_Fetched from Jira by jira_to_commit.py_
"""
    issue_file.write_text(content)
    console.print(f"[green]✓ Wrote {issue_file}[/green]")
    return issue_file


# ── Stage 2: Check worktree ──────────────────────────────────────────────────

def check_worktree_clean() -> bool:
    """Return True if git worktree is clean."""
    result = subprocess.run(
        ["git", "status", "--porcelain"],
        capture_output=True, text=True,
    )
    return not result.stdout.strip()


# ── Stage 5: Run checks ──────────────────────────────────────────────────────

def run_checks() -> tuple[bool, str]:
    """Run project checks. Returns (passed, output)."""
    output = ""
    for cmd in CHECKS_CMDS:
        result = subprocess.run(cmd, cwd=CHECKS_DIR, capture_output=True, text=True)
        output += result.stdout + result.stderr
        # Stop at the first failing step, matching the old `&&` short-circuit.
        if result.returncode != 0:
            return False, output
    return True, output


# ── Stage 7: Git commit ──────────────────────────────────────────────────────

def git_commit(issue_key: str) -> str:
    """Stage all and commit. Returns commit hash."""
    # Stage all changes
    subprocess.run(["git", "add", "-A"], check=True)

    # Commit with issue key
    message = f"feat({issue_key.lower()}): implement fix for {issue_key}\n\nCo-Authored-By: Claude Opus 4.5 (1M context) <noreply@anthropic.com>"
    result = subprocess.run(
        ["git", "commit", "-m", message],
        capture_output=True, text=True,
    )
    if result.returncode != 0:
        console.print(f"[bold red]✗ Commit failed: {result.stderr}[/bold red]")
        sys.exit(1)

    # Get commit hash
    hash_result = subprocess.run(
        ["git", "rev-parse", "--short", "HEAD"],
        capture_output=True, text=True, check=True,
    )
    return hash_result.stdout.strip()


# ── Stage 8: Push + MR ───────────────────────────────────────────────────────

def push_and_create_mr(issue_key: str) -> str:
    """Push branch and create GitLab MR. Returns MR URL."""
    # Get current branch
    branch_result = subprocess.run(
        ["git", "branch", "--show-current"],
        capture_output=True, text=True, check=True,
    )
    branch = branch_result.stdout.strip()

    console.print(f"[dim]Pushing {branch} to origin...[/dim]")

    # Push with upstream tracking
    push_result = subprocess.run(
        ["git", "push", "-u", "origin", branch],
        capture_output=True, text=True,
    )
    if push_result.returncode != 0:
        console.print(f"[bold red]✗ Push failed: {push_result.stderr}[/bold red]")
        sys.exit(1)
    console.print("[green]✓ Pushed[/green]")

    # Create MR via glab
    console.print("[dim]Creating merge request...[/dim]")
    mr_result = subprocess.run(
        [
            "glab", "mr", "create",
            "--title", f"{issue_key}: Automated fix",
            "--description", f"Automated implementation for {issue_key}\n\n🤖 Generated with [Claude Code](https://claude.com/claude-code)",
            "--yes",  # don't prompt
        ],
        capture_output=True, text=True,
    )
    if mr_result.returncode != 0:
        console.print(f"[bold yellow]⚠ MR creation failed: {mr_result.stderr}[/bold yellow]")
        console.print("[dim]Branch pushed — create MR manually[/dim]")
        return ""

    # Extract MR URL from output
    for line in mr_result.stdout.splitlines():
        if "http" in line:
            return line.strip()
    return mr_result.stdout.strip()


# ── Agent helpers ────────────────────────────────────────────────────────────

async def guard(tool_name: str, tool_input: dict, context) -> PermissionResultAllow | PermissionResultDeny:
    """Tool permission guard — called for tools not in allowed_tools."""
    # Deny interactive questions in headless stages
    if tool_name == "AskUserQuestion":
        console.print("  [bold red]✗ DENIED[/bold red] [yellow]AskUserQuestion[/yellow] [dim]— headless[/dim]")
        return PermissionResultDeny(
            message="headless run — decide yourself and note the assumption"
        )

    # Deny migration edits (project convention)
    path = str(tool_input.get("file_path", "")).replace("\\", "/")
    if tool_name in ("Edit", "Write") and "alembic/versions" in path:
        console.print(f"  [bold red]✗ DENIED[/bold red] [yellow]{tool_name}[/yellow] [dim]— migrations are hand-written[/dim]")
        return PermissionResultDeny(message="migrations are hand-written here")

    return PermissionResultAllow()


async def drain_client(client: ClaudeSDKClient, show_text: bool = True) -> tuple[float, str]:
    """Drain response from client. Returns (cost, final_text)."""
    cost = 0.0
    final_text = ""
    async for message in client.receive_response():
        if isinstance(message, AssistantMessage):
            for block in message.content:
                if isinstance(block, ToolUseBlock):
                    print_tool_call(block)
                elif isinstance(block, TextBlock):
                    if show_text:
                        print_text(block)
                    final_text = block.text
        elif isinstance(message, ResultMessage):
            if message.total_cost_usd:
                cost = message.total_cost_usd
    return cost, final_text


async def drain_query(prompt: str, options: ClaudeAgentOptions, show_text: bool = True) -> tuple[float, str]:
    """Run a one-shot query and drain. Returns (cost, final_text)."""
    cost = 0.0
    final_text = ""
    async for message in query(prompt=prompt, options=options):
        if isinstance(message, AssistantMessage):
            for block in message.content:
                if isinstance(block, ToolUseBlock):
                    print_tool_call(block)
                elif isinstance(block, TextBlock):
                    if show_text:
                        final_text = block.text
        elif isinstance(message, ResultMessage):
            if message.total_cost_usd:
                cost = message.total_cost_usd
            if show_text and final_text:
                pass  # text already captured
    return cost, final_text


# ── Human gates ──────────────────────────────────────────────────────────────

def gate_plan_approval(plan_text: str) -> bool:
    """Human gate 1: approve the plan. Returns True if approved."""
    console.print(Panel(plan_text.strip(), title="[bold]Implementation Plan[/bold]", border_style="blue", padding=(1, 2)))
    console.print()
    while True:
        response = input("Approve this plan? (y/n/edit): ").strip().lower()
        if response == "y":
            return True
        elif response == "n":
            console.print("[yellow]Plan rejected — aborting[/yellow]")
            return False
        elif response == "edit":
            feedback = input("Enter feedback for re-planning: ").strip()
            if feedback:
                console.print(f"[dim]Feedback noted: {feedback}[/dim]")
                # Return feedback to trigger re-plan (handled in main)
                return feedback  # type: ignore
        else:
            console.print("[dim]Enter y, n, or edit[/dim]")


def gate_review_approval(review_text: str) -> bool:
    """Human gate 2: approve the review findings. Returns True if approved."""
    console.print(Panel(review_text.strip(), title="[bold]Code Review[/bold]", border_style="blue", padding=(1, 2)))
    console.print()

    # Check for blockers
    has_blockers = "BLOCKER" in review_text.upper()
    if has_blockers:
        console.print("[bold yellow]⚠ Review contains BLOCKER findings[/bold yellow]")

    while True:
        response = input("Proceed with commit? (y/n): ").strip().lower()
        if response == "y":
            return True
        elif response == "n":
            console.print("[yellow]Commit rejected — changes left uncommitted[/yellow]")
            return False
        else:
            console.print("[dim]Enter y or n[/dim]")


# ── Main workflow ────────────────────────────────────────────────────────────

async def main() -> None:
    # Parse CLI
    if len(sys.argv) < 2:
        console.print("[bold red]Usage: uv run jira_to_commit.py <issue-key>[/bold red]")
        console.print("[dim]Example: uv run jira_to_commit.py KAN-11[/dim]")
        sys.exit(1)

    issue_key = sys.argv[1].upper()
    if not re.match(r"^[A-Z]+-\d+$", issue_key):
        console.print(f"[bold red]Invalid issue key format: {issue_key}[/bold red]")
        console.print("[dim]Expected format: PROJECT-123[/dim]")
        sys.exit(1)

    console.print(Rule(f"[bold blue]Jira → Commit workflow for {issue_key}[/bold blue]"))
    total_cost = 0.0

    # ── Stage 1: Fetch from Jira ─────────────────────────────────────────────
    console.print(Rule("[dim]Stage 1: Fetch issue[/dim]"))
    issue_file = fetch_jira_issue(issue_key)

    # ── Stage 2: Check worktree ──────────────────────────────────────────────
    console.print(Rule("[dim]Stage 2: Check worktree[/dim]"))
    if not check_worktree_clean():
        console.print("[bold red]✗ Dirty worktree — commit or stash first[/bold red]")
        sys.exit(1)
    console.print("[green]✓ Worktree clean[/green]")

    # ── Stage 3: Investigate + Plan ──────────────────────────────────────────
    console.print(Rule("[dim]Stage 3: Investigate + Plan[/dim]"))

    implementer_options = ClaudeAgentOptions(
        model="opus",
        allowed_tools=["Read", "Glob", "Grep", "Bash"],
        can_use_tool=guard,
        max_turns=20,
    )

    plan_text = ""
    async with ClaudeSDKClient(options=implementer_options) as implementer:
        await implementer.query(
            f"Read the issue at {issue_file}. Investigate the codebase to understand "
            f"what needs to change. Then produce a clear implementation plan — what files "
            f"to modify, what changes to make, in what order. Output only the plan."
        )
        cost, plan_text = await drain_client(implementer, show_text=False)
        total_cost += cost

        # ── Human Gate 1: Plan approval ──────────────────────────────────────
        console.print(Rule("[bold]Gate 1: Plan Approval[/bold]"))
        approval = gate_plan_approval(plan_text)

        # Handle edit feedback (re-plan loop)
        while isinstance(approval, str):
            console.print(Rule("[dim]Re-planning with feedback[/dim]"))
            await implementer.query(f"Revise the plan based on this feedback: {approval}")
            cost, plan_text = await drain_client(implementer, show_text=False)
            total_cost += cost
            approval = gate_plan_approval(plan_text)

        if not approval:
            sys.exit(0)

        # ── Stage 4: Implement ───────────────────────────────────────────────
        console.print(Rule("[dim]Stage 4: Implement[/dim]"))

        # Update options to allow writes
        implementer.options = ClaudeAgentOptions(
            model="opus",
            allowed_tools=["Read", "Glob", "Grep", "Bash"],  # Edit/Write fall through to guard
            can_use_tool=guard,
            max_turns=30,
        )

        await implementer.query("Now implement the approved plan. Make all necessary changes.")
        cost, _ = await drain_client(implementer)
        total_cost += cost

        # ── Stage 5: Run checks (with retry loop) ────────────────────────────
        console.print(Rule("[dim]Stage 5: Validation[/dim]"))

        for attempt in range(1, MAX_FIX_ATTEMPTS + 1):
            passed, output = run_checks()
            if passed:
                console.print("[bold green]✓ All checks pass[/bold green]")
                break
            console.print(f"[bold yellow]→ Checks failed ({attempt}/{MAX_FIX_ATTEMPTS})[/bold yellow]")
            if attempt < MAX_FIX_ATTEMPTS:
                await implementer.query(f"The checks failed. Fix them:\n\n{output}")
                cost, _ = await drain_client(implementer)
                total_cost += cost
        else:
            console.print("[bold red]✗ Still failing after retries — stopping[/bold red]")
            console.print(Panel(output[-2000:], title="Last check output", border_style="red"))
            sys.exit(1)

    # ── Stage 6: Review (fresh query) ────────────────────────────────────────
    console.print(Rule("[dim]Stage 6: Code Review[/dim]"))

    review_options = ClaudeAgentOptions(
        model="sonnet",
        allowed_tools=["Read", "Bash", "Glob", "Grep"],
    )

    cost, review_text = await drain_query(
        f"Review the uncommitted changes for issue {issue_key}. "
        "Look at the git diff and the modified files. "
        "List findings worst-first, tagged BLOCKER or NIT.",
        review_options,
        show_text=False,
    )
    total_cost += cost

    # ── Human Gate 2: Review approval ────────────────────────────────────────
    console.print(Rule("[bold]Gate 2: Review Approval[/bold]"))
    if not gate_review_approval(review_text):
        console.print(f"\n[dim]Total cost: ${total_cost:.2f}[/dim]")
        sys.exit(0)

    # ── Stage 7: Commit ──────────────────────────────────────────────────────
    console.print(Rule("[dim]Stage 7: Commit[/dim]"))
    commit_hash = git_commit(issue_key)
    console.print(f"[green]✓ Committed: {commit_hash}[/green]")

    # ── Stage 8: Push + MR ───────────────────────────────────────────────────
    console.print(Rule("[dim]Stage 8: Push + MR[/dim]"))
    mr_url = push_and_create_mr(issue_key)
    if mr_url:
        console.print(f"[green]✓ MR created: {mr_url}[/green]")

    # ── Done ─────────────────────────────────────────────────────────────────
    console.print(Panel(
        f"Issue: {issue_key}\n"
        f"Commit: {commit_hash}\n"
        f"MR: {mr_url or '(create manually)'}\n"
        f"Total cost: [bold green]${total_cost:.2f}[/bold green]",
        title="[bold green]✓ Workflow complete[/bold green]",
        border_style="green",
    ))


if __name__ == "__main__":
    import asyncio
    asyncio.run(main())
