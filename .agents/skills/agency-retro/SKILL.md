---
name: agency-retro
description: Run a post-build retrospective, log reusable patterns, library notes, and pitfalls into the cross-project BM25 knowledge base (~/.agency-kb), and suggest AGENTS.md improvements.
argument-hint: "[optional scope or spec #N]"
---

Run a concise retrospective after `/agency-next-all`, a completed spec, or repeated reviewer failures. Invoke allowlisted commands (`agent-git`, `agent-gh`, `agency-kb`, `agency-gtq`, `agency-install`) as bare standalone commands — never pipe (`|`), chain (`&&`, `;`, `||`), use `cd ... &&`, `$(...)`, `VAR=`, or full paths.

1. **Gather signals:** read `STATUS.md`, list recent merged PRs (`agent-gh pr list --state merged --limit 10`), and run bare `agency-gtq metrics` (`python3 .agents/gtq.py metrics` fallback) for first-pass rate and `.agency/verdicts.csv` failure reasons.
2. **Distil 3–6 concrete learnings** across `--kind pattern` (architectures/test strategies), `library` (CLI/library versions & gotchas), `pitfall` (reviewer `FAIL` causes/flaky bugs), and `retro` (1 build-block summary).
3. **Save to KB (`~/.agency-kb/`)** with bare `agency-kb` (`python3 .agents/kb.py` fallback):
   ```
   agency-kb add --kind <kind> --title "<short title>" --tags "<tag1,tag2>" --project "<repo-name>" --body "<concise markdown>"
   ```
4. **Propose rule updates (optional):** suggest a 1-line `AGENTS.md` addition for repeated repo pitfalls — never edit `AGENTS.md` without approval.
5. **Report** in ≤6 lines what was saved and the current first-pass rate.
