---
description: Systematic root-cause debugging workflow for a bug, failing test, or unexpected behaviour
---

Debug the following issue using the `systematic-debugging` skill: `$ARGUMENTS`

Workflow:
1. **Load the skill** (`systematic-debugging`) and follow its four phases. Do not propose fixes before root cause investigation.
2. **Reproduce:** identify and run the smallest command/test that shows the failure. Capture the exact error/traceback and relevant `scheduler` log lines. Never read `.env` or print `DISCORD_TOKEN`; if a token/startup issue is involved, reason from exit codes and documented error categories in `README.md`.
3. **Investigate:** locate the responsible code with targeted searches in `main.py` and the mapped test module (see `.opencode/context/project-context.md`). Check recent edits, compare with working sibling code/tests, and trace the bad value/state back to its origin.
4. **Delegate when useful:** for unclear, intermittent, or multi-component failures (config -> validation -> scheduler -> delivery -> Discord API), launch the read-only `debugger` subagent with a narrow question and the paths already known. Verify its key claims yourself.
5. **Hypothesis and test:** state one concrete root-cause hypothesis with evidence. Write a failing regression test first (see the `test-driven-development` skill) using the fakes and real `discord` exceptions in `tests/helpers.py`; no network or real sleeps.
6. **Fix minimally:** fix the root cause (not the symptom) with the smallest change. Do not bundle refactoring. If two fix attempts fail, return to evidence gathering; after three, stop and question the design assumptions with the user.
7. **Verify:** run the targeted test, then `.\.venv\Scripts\python.exe -m pytest -q` for the full suite. Report the exact commands and results, separating any pre-existing baseline failure. If the issue is truly environmental or unreproducible, document what was ruled out and what instrumentation to add next.
8. Record a lasting decision or new baseline in `.opencode/context/project-context.md` when relevant.
