---
description: Behavior-preserving refactoring workflow with baseline tests and small verified steps
---

Refactor: `$ARGUMENTS`

Workflow:
1. **Scope and safety net:** confirm the exact target and desired outcome. Run the relevant tests first (or the full suite) to record the baseline; note the known pre-existing failure in `tests/test_config.py::test_sample_config_file_in_repository_is_valid` (caused by the user's `config.yaml`). Do not refactor code that has no test coverage without adding characterization tests first.
2. **Load the relevant skill(s):** `code-simplification`, `py-complexity` / `py-code-health`, or the `py-refactor` orchestrator when the task spans several quality dimensions. Read `py-refactor/WORKFLOWS.md` only if you need the broader workflow.
3. **Analyze before editing:** use targeted searches and the README contract to find duplication, dead code, deep nesting, long functions, or unclear boundaries. Note that the `py-*` skills may suggest tools (ruff, radon, vulture, bandit, mutmut, uv) that are **not installed** here — do not install them or change the project's tooling unless the user asks; use stdlib (`ast`, `compileall`, `cProfile`, `trace`) or existing pytest instead.
4. **Preserve behaviour and contracts:** do not change public API names/signatures, CLI flags/exit codes, log formats/messages, reply strings, retry/backoff semantics, task lifecycle, or YAML validation outcomes. Refactoring must be behaviour-preserving; intentional behaviour changes need a separate explicit request and README/test updates.
5. **Small steps:** make one mechanical refactor at a time; run the targeted tests after each step, then the full suite at the end. Keep the diff focused — do not mix in unrelated cleanups.
6. **Report:** what moved/changed and why, tests run with observed results, any follow-up opportunities left undone, and any risk areas that remain.
