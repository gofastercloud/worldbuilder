---
name: agency-research
description: Conduct budgeted, parallel multi-agent research with primary-source verification and straggler cancellation, producing a concise cited brief before /agency-spec or architecture decisions.
argument-hint: "<research question or comparison>"
---

Research `$ARGUMENTS` via parallel read-only tracks and synthesise a grounded, cited brief.

## 1. Orient First
- Narrow single-fact questions: answer directly in 1–2 lookups without spawning a workflow.
- Broad comparisons or design decisions: run one quick lookup, then decompose into **2–4 non-overlapping tracks**.

## 2. Gather in Parallel (`research_batch.py`)
Execute `.agents/workflows/research_batch.py` via `run_workflow` passing `Args` (`question`, `tracks`, `max_steps` default `10` [8–12], `project`). It fans out `await parallel(...)` over `researcher` (web/docs) and `scout` (codebase) agents with strict budgets (**8–12 lookups/track**), primary-source verification (official docs, release notes, source code, RFCs), straggler cancellation, and outputs `RESEARCH_SUMMARY`.

## 3. Synthesise Grounded Brief
From `RESEARCH_SUMMARY`, report:
1. **2-sentence top-line recommendation**;
2. **Key findings & trade-offs** with inline clickable citations and exact numbers/versions;
3. **Unresolved / conflicting gaps** (state unverified items explicitly).

Offer to save durable library notes or pitfalls via `agency-kb add` (or `/agency-retro`).
