---
name: handoff
description: Write STATUS.md so a fresh session can continue, then hand over. Use at the end of a work block, after a batch, or when the context guard says so.
---

Rewrite `STATUS.md` (at most 40 lines; replace stale content, don't append; use repo-relative paths or `~/` — never write absolute home-directory paths) with exactly these sections:

```
# Status (<date> <time>)
## Goal            one line: what this work block is for
## In flight       ticket -> branch -> state (implementing / in review / PR #n)
## Waiting on you  PRs to merge, questions (with issue links)
## Decisions       only ones not recorded in an issue or ADR
## Next            the first 1-3 actions for the next session
```

Then:
1. Make sure every decision that matters is in an issue, PR, or ADR, not only in this conversation.
2. Prefer bare `agency-gtq report --days 1 --by agent_type` (falling back to `python3 .agents/gtq.py report --days 1 --by agent_type` only when `agency-gtq` is absent) and add the total to the Goal line as `(spend today: $X)`. Always invoke allowlisted commands (`agency-gtq`, `agency-ops`, `agency-kb`, `agent-git`, `agent-gh`, `agency-install`) as bare standalone commands — never pipe (`|`), chain (`&&`, `;`, `||`), use `cd ... &&` or `$(...)`, prefix with `VAR=`, or use full binary paths (`/abs/path/.local/bin/...` or `~/.local/bin/...`).
3. Spawn a fresh continuation session automatically on Antigravity: run bare `agency-ops handoff` (falling back to `python3 -I .agents/ops.py handoff` only when `agency-ops` is absent) to spawn a fresh session invisibly via `ConversationService/CreateConversation`.
   - When `spawned: true`, end your turn immediately without surfacing an error or asking the user to start a new session.
   - Only when `agency-ops handoff` reports `spawned: false` (`runtime: "non-antigravity"`), tell the maintainer: "STATUS.md is current. Start a fresh session (`/clear` in Claude Code) to continue." Don't keep working after the handoff.
