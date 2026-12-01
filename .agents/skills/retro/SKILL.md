---
name: retro
description: Run a post-build retrospective, log reusable patterns, library notes, and pitfalls into the cross-project BM25 knowledge base (~/.agency-kb), and suggest AGENTS.md improvements.
argument-hint: "[optional scope or spec #N]"
---

Run a concise retrospective after a `/next-all` run, completed spec, or repeated reviewer failure so learnings carry over across projects. Always invoke allowlisted commands (`agent-git`, `agent-gh`, `agency-kb`, `agency-gtq`, `agency-install`) as bare standalone commands — never pipe (`|`), chain (`&&`, `;`, `||`), use `cd ... &&` or `$(...)`, prefix with `VAR=`, or use full binary paths (`/Users/.../.local/bin/...` or `~/.local/bin/...`).

1. **Gather signals:**
   - Read `STATUS.md` and recent merged PRs (`agent-gh pr list --state merged --limit 10` or `gh pr list --state merged --limit 10`).
   - Run bare `agency-gtq metrics` (falling back to `python3 .agents/gtq.py metrics` only when `agency-gtq` is absent) to see first-pass reviewer rate, retries, and `.agency/verdicts.csv` failure reasons.
2. **Distil concrete learnings (3–6 max, no fluff):**
   - **Patterns (`--kind pattern`):** architectures, test strategies, or workflows that worked cleanly.
   - **Libraries (`--kind library`):** libraries/CLIs that were easy (or painful) to work with, including exact versions/gotchas.
   - **Pitfalls (`--kind pitfall`):** causes of reviewer `FAIL`s, flaky tests, or subtle bugs to avoid next time.
   - **Project retro (`--kind retro`):** 1 short summary of this build block (what shipped, first-pass rate, key takeaway).
3. **Save to the cross-project knowledge base** (defaults to `~/.agency-kb/` — prefer bare standalone `agency-kb` calls such as `agency-kb add`, `agency-kb search`, and `agency-kb list`, falling back to `python3 .agents/kb.py` only when `agency-kb` is absent):
   ```
   agency-kb add --kind <kind> --title "<short title>" --tags "<tag1,tag2>" --project "<repo-name>" --body "<concise markdown>"
   ```
4. **Propose repo rule updates (optional):** if a pitfall is specific to this repo and happened more than once, propose a 1-line addition to `AGENTS.md` for the maintainer to approve — never edit `AGENTS.md` without approval.
5. **Report** in ≤6 lines what was added to the knowledge base and the repo's current first-pass rate.
