---
name: agency-handoff
description: Write STATUS.md so a fresh session can continue, then hand over. Use at the end of a work block, after a batch, or when the context guard says so.
---

Rewrite `STATUS.md` (≤40 lines; replace stale content; use repo-relative paths or `~/`, never absolute home-directory paths) with these sections:

```
# Status (<date> <time>)
## Goal            one line: what this work block is for
## In flight       ticket -> branch -> state (implementing / in review / PR #n)
## Waiting on you  PRs to merge, questions (with issue links)
## Decisions       only ones not recorded in an issue or ADR
## Next            the first 1-3 actions for the next session
```

Then:
1. Ensure every key decision lives in an issue, PR, or ADR.
2. Run bare `agency-gtq report --days 1 --by agent_type` (`python3 .agents/gtq.py report --days 1 --by agent_type` fallback) and append `(spend today: $X)` to the Goal line. Invoke allowlisted CLIs (`agency-gtq`, `agency-ops`, `agency-kb`, `agent-git`, `agent-gh`, `agency-install`) as bare standalone commands — never pipe, chain, substitute, prefix `VAR=`, or use full paths.
3. Run bare `agency-ops handoff` (`python3 -I .agents/ops.py handoff` fallback) to spawn a fresh continuation session via `ConversationService/CreateConversation`.
   - When `spawned: true`, end your turn immediately without asking the maintainer to open a new session.
   - Only when `spawned: false`, report: "STATUS.md is current. Start a fresh session to continue." Stop working after handoff.
