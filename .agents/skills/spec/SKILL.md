---
name: spec
description: Turn an idea into a spec issue and context-sized tickets on GitHub using agent-gh. User-invoked.
disable-model-invocation: true
argument-hint: "<one-line idea>"
---

Turn `$ARGUMENTS` into tickets an `implementer` can finish in one fresh session. Use `agent-gh` when installed (Groundhog), otherwise fall back to `gh`. Always invoke allowlisted commands (`agent-gh`, `agent-git`, `agency-kb`, `agency-gtq`, `agency-install`, `agency-ops`, `make verify`) as bare standalone commands (using `--repo <owner/repo>` and `--body-file <file>` for multi-line issue bodies) — never pipe (`|`), chain (`&&`, `;`, `||`), use `cd ... &&` or `$(...)`, prefix with `VAR=`, or use full binary paths (`/abs/path/.local/bin/...` or `~/.local/bin/...`).

## Routing by runtime

- **Antigravity:** use `ask_question` (or `/grill-me` style structured multiple-choice questions) to resolve scope, non-goals, interfaces, and acceptance criteria in minimal round-trips.
- **Claude Code:** use `AskUserQuestion` for structured multiple-choice decisions where clear options exist.
- **Codex:** fall back to plain one-at-a-time text questions (at most 10) when no structured multiple-choice prompt tool is available.

0. **Consult the knowledge base.** Prefer bare `agency-kb search "<keywords from idea>" --top 5` (or `agency-kb list`; falling back to `python3 .agents/kb.py search "<keywords from idea>" --top 5` only when `agency-kb` is absent) so proven patterns, preferred libraries, and past pitfalls from previous projects inform your design.
1. **Grill.** Ask the maintainer one question at a time (structured multiple-choice via `ask_question` / `/grill-me` on Antigravity or `AskUserQuestion` on Claude Code; plain text fallback on Codex), at most 10, until scope, non-goals, interfaces, and the definition of done are unambiguous. Use the `scout` role for anything the code can answer; don't ask the maintainer what you can look up.
2. **Spec.** Create one issue labelled `spec` via `agent-gh issue create --label spec`: goal, non-goals, decisions (with why), interfaces, risks. Keep it under 60 lines.
3. **Tickets.** Slice into vertical slices: each one is a demonstrable behaviour that touches every layer it needs. One issue per slice, using `.github/ISSUE_TEMPLATE/ticket.md`:
   - acceptance criteria, testable;
   - the verify command;
   - the files it is expected to touch (including expected test files);
   - `Blocked by #n` lines;
   - a size of S or M. Anything bigger is two tickets. "Phase 1 of 3" means the slice is too big.
   - for any UI, styling, HTML/CSS/JS front-end, or rendered media ticket, tag the ticket body with a `frontend-design` note (`.agents/skills/frontend-design/SKILL.md` / `.claude/skills/frontend-design/SKILL.md`, using the "UI / frontend-design" section) and include rendered desktop + mobile screenshot checks in the acceptance criteria.
4. Show the maintainer the ticket list. Once they approve it, label every ticket `ready-for-agent` (`agent-gh issue edit --add-label ready-for-agent <N>`), blocked ones included: `/next` skips a ticket until its blockers are closed. Link every ticket from the spec issue with a comment (`agent-gh issue comment <spec> --body-file <file>`); the orchestrator may only change issue labels, not issue text.
5. Add the spec and tickets to `STATUS.md` and tell the maintainer how many tickets are ready.

Write a ticket body so a `reviewer` who never saw this conversation can judge the result from it alone.
