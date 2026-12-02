---
name: agency-full-auto
description: Opt-in one-shot autonomous mode: research KB & codebase, author spec + ready-for-agent tickets without pausing, drain the queue via /agency-next-all, and finish with /agency-retro and STATUS.md. User-invoked only.
disable-model-invocation: true
argument-hint: "<idea or challenge> [--max N]"
---

One-shot `$ARGUMENTS` from idea to merged PRs and retrospective — **only when explicitly invoked by the maintainer** (pair with `/goal` to avoid premature stops; schedule optional post-ship `agency-ops watch` or `python3 -I .agents/ops.py watch` via `/schedule`). Invoke `agent-git`, `agent-gh`, `agency-kb`, `agency-gtq`, `agency-ops`, `agency-install`, and `make verify` as bare standalone commands (`-C <dir>`, `--repo <owner/repo>`, `--body-file <file>`) — never pipe (`|`), chain (`&&`, `;`, `||`), use `cd ... &&`, `$(...)`, `VAR=`, or full paths.

## 1. Research & Design (no grill pause)
1. Query KB with bare `agency-kb search "<keywords>" --top 5` (`python3 .agents/kb.py search ...` fallback) and `scout` the repo for modules, tests, and verify command.
2. Pause only on genuine contradictions or destructive/production/IaC/secrets boundaries; otherwise pick the simplest idiomatic design and document assumptions in the spec.

## 2. Spec & Ready Tickets
1. Create one `spec` issue via `agent-gh issue create --label spec` (≤60 lines: goal, non-goals, decisions, assumptions, interfaces, risks).
2. Slice into `S`/`M` vertical slices using `.github/ISSUE_TEMPLATE/ticket.md` (`Blocked by #n`, expected files, verify command). For UI/styling/rendered-media tickets, require `.agents/skills/agency-frontend-design/SKILL.md` and desktop + mobile screenshot checks.
3. Label tickets `ready-for-agent`, link them from the spec via `agent-gh issue comment`, update `STATUS.md`, and emit a 3-line summary.

## 3. Execute (`/agency-next-all`)
Dispatch `.agents/workflows/next_batch.py` via `run_workflow` (`run_all: true`, streaming DAG worker pool `concurrency` default `4`, max `6`, `total_max` default `10` or `--max N`), enforcing every safety rail:
- Isolated `.ws/t-<N>` workspaces, offline `agent-box` verify, fresh-context `reviewer`, and bare `agency-gtq verdict` (`python3 .agents/gtq.py verdict` fallback).
- Respect `agent-git` / `agent-gh` policy (`autonomous` squash-merge with `agent-authored` vs `human-review` draft PR cap `3`).
- Halt on protected paths, destructive/CI/production asks, 2× `FAIL` (`needs-human`), `BLOCKED:`, or ~150k context (run `/agency-handoff`).

## 4. Closeout (`/agency-retro`)
Run `/agency-retro` (`agency-kb add`, `agency-gtq metrics`), rewrite `STATUS.md` (≤40 lines), and report in ≤10 lines: spec link, PRs merged/pending, first-pass rate, KB notes, and `needs-human` items.
