---
name: prime
description: Prime the agent with afterhours.fm context before planning or implementing. Loads a GitHub issue first if one is given, then walks structure, docs, and recent history in sequence. Use at the start of a session or before non-trivial work.
argument-hint: "[github-issue-number]"
---

# Prime

## Step 0: Load task context (if given)

If a GitHub issue number was passed, load it before anything else, so the rest
of this priming is read against a real target rather than scanned blind:

```
gh issue view <number>
```

Carry forward: the problem statement, acceptance criteria, and any linked PRs
or discussion. If no issue number was given, skip straight to Step 1.

## Step 1: Structure

```
git ls-files
```

Note the shape: single-file backend vs package, where the frontend lives,
where tests live.

## Step 2: Documentation

Read, in this order:
- `CLAUDE.md` (ground rules, architecture map)
- `CLAUDE.md.bak` if a rule or guard in `main.py` needs its rationale (the
  current CLAUDE.md intentionally doesn't repeat per-line reasoning)
- Any `.claude/references/*.md` or `.claude/rules/*.md` relevant to the area
  being touched

## Step 3: Key files

Based on Steps 1–2, read the specific files the task actually touches —
not every file in the map, just the ones in scope for the issue (if any)
or the change being planned.

## Step 4: Recent state

```
git log -10 --oneline
git status
git fetch && git log --oneline main..HEAD
```

## Report

A short, scannable summary, in this order:

1. **Task** — what the issue (if any) asks for, one line
2. **Touches** — which files/areas from the architecture map this affects
3. **Branch state** — clean/dirty, ahead/behind main
4. **Open questions** — anything in CLAUDE.md.bak or the code that contradicts
   the issue, or any assumption that needs the user's confirmation before
   planning

Stop and flag before planning if branch state is dirty in a way that looks
like someone else's in-progress work, or if `make test` isn't currently green.
