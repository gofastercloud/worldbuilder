---
name: research
description: Conduct budgeted, parallel multi-agent research with primary-source verification and straggler cancellation, producing a concise cited brief before /spec or architecture decisions.
argument-hint: "<research question or comparison>"
---

Research `$ARGUMENTS` rigorously using parallel read-only subagents (or direct tool calls if subagents are unavailable) and synthesise a grounded, cited brief.

## Routing by runtime

- **Antigravity (`run_workflow`):** for broad multi-track questions (2–4 tracks), orient first (at most 1 quick lookup), then execute `.agents/workflows/research_batch.py` via `run_workflow` passing `Args` (`question`, `tracks`, `max_steps` default `10` [8–12], `project`). It fans out `await parallel(...)` over read-only `researcher`/`scout` track agents with strict JSON schema (`track`, `findings`, `citations`, `gaps`) and prints `RESEARCH_SUMMARY`. Synthesise the grounded brief below from `RESEARCH_SUMMARY`. (For narrow single-fact lookups, answer directly in 1–2 calls without `run_workflow`.)
- **Claude Code / Codex:** run the parallel read-only subagent workflow below (`researcher` for web and docs tracks, `scout` for codebase tracks on Claude Code; read-only subagent equivalents on Codex) with the same **8–12 lookups/track** budget, primary-source verification, straggler cancellation, and grounded brief output.

## 1. Orient First
- If the question is narrow or single-fact, answer directly (at most 1–2 lookups) — do not spin up a research swarm for trivial lookups.
- For broad comparisons, library evaluations, or architecture decisions, run one quick search to map the landscape, then decompose into **2–4 non-overlapping tracks** (cap at 2–3 on slower reasoning models).

## 2. Gather in Parallel (Strict Budgets)
- Spawn one read-only subagent per track (Claude Code: `researcher` for web and docs tracks, `scout` for codebase tracks; Antigravity and Codex: their read-only subagent equivalents) with:
  - a distinct angle, scope, and timeframe;
  - a hard budget of **8–12 web/file lookups** per track;
  - a requirement to verify claims against **primary sources** (official docs, release notes, source code, RFCs) rather than secondary snippets.
- **Straggler cancellation:** read findings as they arrive. If most subagents finish and one track stalls, cancel the straggler and move on rather than hanging.

## 3. Synthesise Grounded Brief
- Output a concise report with:
  1. **2-sentence top-line recommendation**;
  2. **Key findings & trade-offs** with inline clickable citations and exact numbers/versions from primary sources;
  3. **Unresolved / conflicting gaps** (explicitly note anything unverified rather than guessing).
- If the research surfaced durable library ergonomics or pitfalls, offer to save a 1-paragraph note into `~/.agency-kb/` via `agency-kb add` (or `/retro`).
