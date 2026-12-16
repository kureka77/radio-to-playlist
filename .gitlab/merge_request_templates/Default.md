## Summary

<!-- What changes and why, in two or three sentences. -->

Closes #<!-- issue IID, or delete this line -->

## Changes

<!-- One bullet per meaningful change. Name the file when it helps a reviewer. -->

-

## How it was validated

- [ ] `make test` passes (pytest + Vitest)
- [ ] `make security` is clean (npm audit)
- [ ] Ran the app (`make dev`) and checked the change by hand, if it is user-visible

<!-- Paste the relevant command output or describe the manual check. -->

## Risk and rollback

<!-- What could break. Call out schema changes (startup migration guards in main.py),
     stations.json edits (it is also the SSRF allowlist) and new external calls. -->

## AI involvement

<!-- If an agent wrote or reviewed part of this MR, say so here. The claude-review
     job's note is advisory; a human still approves the merge. -->
