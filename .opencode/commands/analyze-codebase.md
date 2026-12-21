---
description: Structured codebase analysis/onboarding using the codebase-analyst subagent
---

Analyze the codebase: `$ARGUMENTS`

Instructions for the main agent:
1. If arguments define a focus (whole project, a specific feature/flow, or change impact for a planned edit), include them; otherwise analyze the whole project at a high level.
2. Launch the read-only `codebase-analyst` subagent with the project root, the focus, and pointers: start from `.opencode/context/project-context.md` and the relevant `README.md` sections; use `codebase-design` / `improve-codebase-architecture` skills if useful; never read `.env`; use symbol searches before reading sections of `main.py` (it is ~1,750 lines).
3. Ask for the structured brief: purpose and scope, architecture map with `path:line`, key end-to-end flows including error paths, invariants/contracts, test coverage map, and ranked risks/open questions. For change-impact questions, list affected functions/tests/config and what could break.
4. Verify the subagent's key structural claims with your own targeted reads before presenting them; correct anything stale.
5. Present a compact summary to the user (tables/lists; no file-by-file dump). If the analysis reveals durable new facts (new invariant, architectural decision, corrected baseline), update `.opencode/context/project-context.md` — keep it short and factual. Do not edit application source as part of analysis.
