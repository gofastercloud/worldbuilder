---
name: next-all
description: Continuously work through ready-for-agent tickets batch by batch until the backlog is drained, a human approval/blocker is hit, or context/usage limits are reached. Use only when the maintainer explicitly runs /next-all or /full-auto calls for it; never start it on your own initiative.
argument-hint: "[max tickets, default 10]"
---

Run `/next` continuously in batches (up to 3 disjoint unblocked tickets per batch) until a stop condition is reached. Cap total tickets processed in one run at `$ARGUMENTS` (default `10`).

## Routing by runtime

- **Antigravity (`run_workflow`):** execute `.agents/workflows/next_batch.py` via `run_workflow` passing `Args` (`{"project": ".", "run_all": true, "batch_max": 3, "total_max": <$ARGUMENTS, default 10>}`; `AGENCY_*` env vars remain a fallback). It runs the full `ops.py` (`sync`, `pick`, `claim`, `ship`), `repomap.py` (`pack`), `precheck.py` (`precheck`), size-tiered `implementer` (`S` → `flash`, `M` → `inherit` on a `medium`-default session, never `pro`/`high`; retry `#2` → `pro`, reserved strictly for `/spec`, `/architect`, and retry `#2` escalations), and concurrent `precheck` → `reviewer` (`inherit` / `medium`) → retry `#2` loop with serial `ship` and stop conditions built in; never switch models mid-thread past 50k context. Update `STATUS.md` from `WORKFLOW_SUMMARY` and emit the Final Report.
- **Claude Code / Codex (`agency-ops`):** loop `/next` in batches of up to 3 using `agency-ops` (`sync`, `pick`, `claim`, `ship`), `pack` (`python3 -I .agents/repomap.py pack`), `precheck` (`python3 -I .agents/precheck.py`), and ticket-size model/effort cascading (`S` & `scout` → `haiku`/`low` on Claude Code, `low` on Codex, `flash` on Antigravity; interactive `agy` & `M`-ticket `implementer`/`reviewer` → `sonnet`/`medium`, `inherit` on Antigravity `medium`-default sessions, never `pro`/`high`; `high`/`pro` reserved strictly for `/spec`, `/architect`, and retry `#2` escalations; never switch models mid-thread past 50k context) until `$ARGUMENTS` (default `10`) tickets are processed or a Stop Condition triggers.

## Loop Rules (Claude Code / Codex)

1. Follow every rule in `/next`: `agent-git`, `agent-gh`, bare `agency-ops` (`sync`, `pick`, `claim`, `ship`), bare `agency-gtq` (`verdict`, `metrics`, `report`), bare `agency-kb` (`search`, `add`, `list`), trusted maintainer `--author <owner>`, `implementer` in isolated worktree (`Fast verify` for TDD, full `Verify` once at commit), `precheck` receipt + filtered diff to fresh-context `reviewer`, and `autonomous` vs `human-review` shipping.
2. Always invoke allowlisted commands (`agent-git`, `agent-gh`, `agency-kb`, `agency-gtq`, `agency-install`, `agency-ops`, `make verify`) as bare standalone commands — never pipe (`|`), chain (`&&`, `;`, `||`), use `cd ... &&` or `$(...)`, prefix with `VAR=`, or use full binary paths (`/abs/path/.local/bin/...` or `~/.local/bin/...`).
3. After each batch completes and `STATUS.md` is updated, check **Stop Conditions** before starting the next batch.
4. Keep orchestrator responses between batches brief (≤4 lines) to preserve context.

## Stop Conditions (halt immediately when ANY triggers)

1. **Backlog drained:** no open, unblocked `ready-for-agent` tickets remain.
2. **Human gate / approval needed:**
   - Any ticket reports `BLOCKED:` or fails `precheck` / `reviewer` twice → label it `needs-human`, record the question in `STATUS.md`, and **stop** so the maintainer can unblock it.
   - On a `human-review` repo, once **3** open draft PRs are waiting for maintainer approval, **stop** (never flood the review queue).
   - Any ticket or diff touches protected paths (`.claude/`, `.agents/`, `.github/`, `AGENTS.md`, `CLAUDE.md`, `STATUS.md`) or asks for a new dependency, CI, IaC, or production change → **stop** and ask the maintainer.
3. **Context budget (~150k tokens):** run `/handoff` (rewrite `STATUS.md` ≤40 lines) and **stop** so the next session continues cleanly from a fresh context.
4. **Subscription usage pause (Claude Code):** obey the usage-stop hook immediately (schedule the resume and end the turn).
5. **Ticket cap reached:** processed `$ARGUMENTS` (default `10`) tickets in this run → update `STATUS.md` and report summary.

## Final Report (at most 10 lines)

List: tickets merged (with PR links), PRs awaiting human review, any `needs-human` blockers, remaining `ready-for-agent` count, and the stop reason.
