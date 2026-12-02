---
name: agency-architect
description: Survey git-churn hotspots to find shallow modules, leaky abstractions, and deepening refactor opportunities (inspired by Ousterhout's A Philosophy of Software Design). Never edits code directly.
disable-model-invocation: true
argument-hint: "[optional path or subsystem]"
---

Survey the codebase (or `$ARGUMENTS`) for architectural friction and **deepening opportunities**. **Never edit product code** — output candidates ready for `/agency-spec`.

## 1. Run Audit Workflow
Execute `.agents/workflows/architect_audit.py` via `run_workflow` passing `Args` (`path` from `$ARGUMENTS` if supplied, `days` default `90`, `max_hotspots` default `5`, `project`). It ranks `git log` churn hotspots, fans out read-only `scout` audits (`file`, `symptom`, `deepening_move`, `risk`, `size`), and prints `ARCHITECT_SUMMARY`.

## 2. Evaluate Through the Module-Depth Lens
Prioritise:
- **Shallow modules:** interfaces nearly as complex as their implementation, or pass-through wrappers.
- **Temporal / leaky decomposition:** callers forced to know internal ordering, magic flags, or half-initialised state.
- **Duplicated policy/glue:** repeated validation, parsing, or error handling across siblings.
- **Missing seams:** code untestable without heavy mocking or live services.
- **Deletion test:** abstractions or flags removable with zero capability loss.

## 3. Present 3–5 Ranked Candidates
Per candidate (≤6 lines): title + files, **Symptom** (`file:line`), **Deepening move** (simpler interface + hidden complexity), and **Risk & size** (`S`/`M`/`L`, or split before `/agency-spec`). Ask which candidate(s) to turn into `/agency-spec` issues (and log durable lessons via `/agency-retro`).
