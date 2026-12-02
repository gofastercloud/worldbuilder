---
name: agency-spec
description: Turn an idea into a spec issue and context-sized tickets on GitHub using agent-gh. User-invoked.
disable-model-invocation: true
argument-hint: "<one-line idea>"
---

Turn `$ARGUMENTS` into vertical-slice tickets an `implementer` can finish in one fresh session (`agent-gh`, or `gh` fallback). Invoke allowlisted commands (`agent-gh`, `agent-git`, `agency-kb`, `agency-gtq`, `agency-install`, `agency-ops`, `make verify`) as bare standalone commands (`--repo <owner/repo>`, `--body-file <file>`) — never pipe (`|`), chain (`&&`, `;`, `||`), use `cd ... &&`, `$(...)`, `VAR=`, or full paths.

0. **Consult KB:** run bare `agency-kb search "<keywords from idea>" --top 5` (`python3 .agents/kb.py search ...` fallback) for proven patterns and pitfalls.
1. **Grill:** ask at most 10 structured questions via `ask_question` (or `/grill-me`), one at a time, until scope, non-goals, interfaces, and done criteria are unambiguous. Use `scout` for codebase lookups instead of asking the maintainer.
2. **Spec:** create one `spec` issue via `agent-gh issue create --label spec` (≤60 lines: goal, non-goals, decisions + why, interfaces, risks).
3. **Tickets:** slice into `S`/`M` vertical slices using `.github/ISSUE_TEMPLATE/ticket.md` with testable acceptance criteria, verify command, expected files (including tests), and `Blocked by #n`. For UI/styling/rendered-media tickets, require `.agents/skills/agency-frontend-design/SKILL.md` and desktop + mobile screenshot checks.
4. **Approve & label:** show the ticket list; once approved, label every ticket `ready-for-agent` (`agent-gh issue edit --add-label ready-for-agent <N>`) and link them on the spec via `agent-gh issue comment <spec> --body-file <file>`.
5. **Record:** update `STATUS.md` and report how many tickets are ready. Write each ticket so a fresh `reviewer` can judge the diff from it alone.
