---
description: Deep read-only code review via the reviewer subagent (defaults to recently changed or specified files)
---

Use the `reviewer` subagent to review: `$ARGUMENTS`

Instructions for the main agent:
1. Determine the scope. If arguments name files, a directory, or a specific concern, pass those exactly. If empty, review the files most recently changed in this session; if nothing changed and the directory is not a git repository, ask the user which files/feature to review instead of guessing.
2. Launch the `reviewer` subagent with: the scope, the project root, pointers to `AGENTS.md`, `README.md` (behaviour contract), and `.opencode/context/project-context.md`, plus the relevant test modules. Ask it to load the `code-review-and-quality` skill and produce severity-ordered findings with `path:line`, failure scenario, and minimal fix. Tell it to stay read-only.
3. While it runs, do useful non-overlapping work only if needed (for example confirm the test baseline); otherwise wait.
4. When the report arrives, verify each Critical/High finding against the code before presenting it (do not forward unverified claims). Present: findings by severity, a short "checked and OK" list, and any open questions.
5. Do not edit code unless the user asks for fixes after the review. If fixes are requested, address confirmed findings with minimal changes and re-run tests per `AGENTS.md`.
