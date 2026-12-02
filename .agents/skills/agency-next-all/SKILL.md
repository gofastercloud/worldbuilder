---
name: agency-next-all
description: Continuously work through ready-for-agent tickets batch by batch until the backlog is drained, a human approval/blocker is hit, or context/usage limits are reached. Use only when the maintainer explicitly runs /agency-next-all or /agency-full-auto calls for it; never start it on your own initiative.
argument-hint: "[max tickets, default 10]"
---

Drain `ready-for-agent` tickets up to `$ARGUMENTS` (`total_max` default `10`) using the streaming DAG worker pool in `.agents/workflows/next_batch.py`.

Execute `.agents/workflows/next_batch.py` via `run_workflow` passing `Args`:
`{"project": ".", "run_all": true, "concurrency": 4, "total_max": <$ARGUMENTS, default 10>}` (`batch_max` accepted as alias).

## Streaming DAG Worker Pool
- **Concurrency:** `concurrency` defaults to `4` (max `6`), dynamically scheduling newly unblocked disjoint tickets as slots open rather than waiting on batch barriers.
- **Pipeline:** `agency-ops` (`sync`, `pick`, `claim`, `ws create`) → `repomap.py pack` → `implementer` (`S` → `flash`, `M` → `inherit` medium default, retry `#2` → `pro`; reserve `pro` strictly for `/agency-spec`, `/agency-architect`, and retry `#2`; never switch models mid-thread past 50k context) → `precheck.py --ws` → `reviewer` (`inherit`) → `agency-gtq verdict` → serial `agency-ops ship`.
- Update `STATUS.md` from `WORKFLOW_SUMMARY` and emit the Final Report.

## Stop Conditions (halt immediately when ANY triggers)
1. **Backlog drained:** no open, unblocked `ready-for-agent` tickets remain.
2. **Human gate needed:** `BLOCKED:` or 2× `precheck`/`reviewer` `FAIL` → label `needs-human` and record question in `STATUS.md`; `3` open draft PRs on a `human-review` repo; or any diff/ask touching protected paths (`.agents/`, `.github/`, `AGENTS.md`, `STATUS.md`), new deps, CI, IaC, or production.
3. **Context budget (~150k tokens):** run `/agency-handoff` (rewrite `STATUS.md` ≤40 lines) and stop.
4. **Ticket cap reached:** `total_max` processed → update `STATUS.md` and report.

## Final Report (at most 10 lines)
List merged PR links, PRs awaiting review, `needs-human` blockers, remaining `ready-for-agent` count, and stop reason.
