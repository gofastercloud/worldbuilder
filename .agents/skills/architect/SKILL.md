---
name: architect
description: Survey git-churn hotspots to find shallow modules, leaky abstractions, and deepening refactor opportunities (inspired by Ousterhout's A Philosophy of Software Design). Never edits code directly.
disable-model-invocation: true
argument-hint: "[optional path or subsystem]"
---

Survey the codebase (or `$ARGUMENTS` if supplied) for architectural friction and **deepening opportunities**. **Do not edit product code in this session** — output concrete candidates ready to turn into `/spec` tickets.

## 1. Locate Hotspots
1. Check recent git churn (`git log --since="90 days ago" --name-only --pretty=format: | sort | uniq -c | sort -rn | head -25`) to prioritise files that actually change often.
2. Use `scout` to inspect the top 3–5 hotspots and their immediate callers/tests.

## 2. Evaluate Through the Module-Depth Lens
Look specifically for:
- **Shallow modules:** interfaces nearly as complex as the implementation they hide, or pass-through wrappers that add indirection without hiding complexity.
- **Temporal / leaky decomposition:** callers forced to know internal ordering, magic flags, or half-initialised state.
- **Duplicated policy/glue:** the same validation, parsing, or error-handling logic repeated across siblings.
- **Missing seams:** code that cannot be unit-tested cleanly without heavy mocking or live external services.
- **The deletion test:** code, abstractions, or flags that could be deleted outright with zero loss of capability.

## 3. Present 3–5 Ranked Candidates
For each candidate, output (≤6 lines each):
1. **Candidate title** + affected files
2. **Symptom:** why it hurts changeability today (cite `file:line`)
3. **Deepening move:** what interface gets simpler and what complexity moves behind it
4. **Risk & size:** `S` / `M` / `L` (and whether it should be split before `/spec`)

Ask the maintainer which candidate(s) they want to turn into a `/spec` issue (and log any cross-project architectural lesson via `/retro` if warranted).
