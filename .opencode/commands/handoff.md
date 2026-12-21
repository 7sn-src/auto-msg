---
description: Save verified session state to .opencode/context/project-context.md for the next session
---

Before finishing, update the living project context at `.opencode/context/project-context.md` so the next session can resume without re-reading the whole conversation.

Focus / notes to include: `$ARGUMENTS`

Do this now:
1. Read the current `.opencode/context/project-context.md` (it is short). Edit only the sections that need updating; do not rewrite unrelated stable content.
2. Update **Current state**: last-updated date, verified test baseline (quote the last actual result), active work / next steps, blockers / open questions.
3. Append to **Decisions log** only durable decisions made this session, each one line, with the reason. Correct any facts that turned out to be stale.
4. Rules: facts only (verified in this session or clearly labelled as unverified); no secrets, tokens, env values, or large code excerpts; keep the whole file under ~60 lines. Do not edit application source as part of the handoff.
5. Reply with a 3–6 bullet summary of what changed in the context file and the exact state the next session should start from.
