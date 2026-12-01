---
name: full-auto
description: Opt-in one-shot autonomous mode: research KB & codebase, author spec + ready-for-agent tickets without pausing, drain the queue via /next-all, and finish with /retro and STATUS.md. User-invoked only.
disable-model-invocation: true
argument-hint: "<idea or challenge> [--max N]"
---

One-shot `$ARGUMENTS` from idea to merged PRs and retrospective — **only when explicitly invoked by the maintainer**. Never default to this mode on normal `/spec` or `/next` requests. Always invoke allowlisted commands (`agent-git`, `agent-gh`, `agency-kb`, `agency-gtq`, `agency-ops`, `agency-install`, `make verify`) as bare standalone commands (using `-C <dir>`, `--repo <owner/repo>`, and `--body-file <file>` as needed) — never pipe (`|`), chain (`&&`, `;`, `||`), use `cd ... &&` or `$(...)`, prefix with `VAR=`, or use full binary paths (`/abs/path/.local/bin/...` or `~/.local/bin/...`).

## Routing by runtime

- **Antigravity:** pair `/full-auto` with `/goal` to prevent premature stops across the outer phases (Research → Spec & Tickets → `/next-all` → `/retro`). `/next-all` dispatches `.agents/workflows/next_batch.py` (`run_all: true`). For optional post-ship PR/CI monitoring, schedule bare `agency-ops watch` (falling back to `python3 -I .agents/ops.py watch` when `agency-ops` is absent) via `/schedule`.
- **Claude Code:** drive the outer phases sequentially using `agency-kb`, `scout`, `agent-gh`, and `/next-all` (`agency-ops`). For optional post-ship PR/CI monitoring, run bare `agency-ops watch` (falling back to `python3 -I .agents/ops.py watch`) via `/loop`.
- **Codex:** drive the outer phases via bare `agency-ops` (`python3 -I .agents/ops.py` fallback), `agent-gh`, and `agent-git`, using Codex cron if optional post-ship `agency-ops watch` monitoring is required.

## 1. Research & Design (no grill pause)
1. **Consult the knowledge base:** run bare `agency-kb search "<keywords>" --top 5` (or `agency-kb list`; falling back to `python3 .agents/kb.py search ...` only when `agency-kb` is absent) to pull in proven patterns, library notes, and past pitfalls.
2. **Scout the repo:** send `scout` to map the relevant modules, test harness, and verify command.
3. **Make explicit, conservative decisions:** only pause to ask the maintainer if the request is genuinely contradictory or touches destructive/production/IaC/secrets boundaries. Otherwise, choose the simplest idiomatic design and document every assumption and trade-off in the spec issue.

## 2. Spec & Ready Tickets (straight to `ready-for-agent`)
1. Create one GitHub issue labelled `spec` (≤60 lines: goal, non-goals, decisions + why, assumptions, interfaces, risks).
2. Slice into `S`/`M` vertical-slice tickets using `.github/ISSUE_TEMPLATE/ticket.md` (testable acceptance criteria, verify command, expected files, `Blocked by #n`, size). For any UI, styling, HTML/CSS/JS front-end, or rendered media ticket, tag the ticket body with a `frontend-design` note (`.agents/skills/frontend-design/SKILL.md` / `.claude/skills/frontend-design/SKILL.md`) and include rendered desktop + mobile screenshot checks in the acceptance criteria.
3. Label every ticket **`ready-for-agent`** immediately (skipping the manual approval pause) and link all tickets from the spec issue in a comment (`agent-gh issue comment`).
4. Update `STATUS.md` and emit a 3-line summary of the spec + ticket count before dispatching.

## 3. Execute (`/next-all`)
Run `/next-all` (default cap `10`, or `--max N` if supplied in `$ARGUMENTS`), obeying **every standard safety rail**:
- Isolated worktrees + offline `agent-box` verify (when available) + fresh-context `reviewer` + bare `agency-gtq verdict` logging (falling back to `python3 .agents/gtq.py verdict` only when `agency-gtq` is absent).
- Respect `agent-git` / `agent-gh` per-repo policy (`autonomous` squash-merge vs `human-review` draft PRs capped at 3).
- Halt immediately on protected-path violations, destructive/CI/production asks, 2× `reviewer` `FAIL`, `BLOCKED:`, ~150k context budget (run `/handoff`), or Claude Code's 90% subscription usage stop.

## 4. Retrospective & Closeout (`/retro`)
Once all tickets in the spec are shipped (or the run halts cleanly):
1. Run `/retro` to record reusable patterns, library notes, and pitfalls into `~/.agency-kb/` via bare `agency-kb add` and capture `agency-gtq metrics` (and `agency-gtq report` if needed).
2. Rewrite `STATUS.md` (≤40 lines) with final state.
3. Report in ≤10 lines: spec link, PRs merged (or awaiting review), first-pass reviewer rate, KB notes added, and any remaining `needs-human` items.
