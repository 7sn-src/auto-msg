---
description: Run the test suite (or a targeted subset) and report results with root-cause notes
---

Run the project's tests with the existing virtual environment. Do not install or upgrade packages.

Target / options: `$ARGUMENTS`

Steps:
1. If a target or `-k` expression was given, run only that selection first, for example:
   `.\.venv\Scripts\python.exe -m pytest tests/test_retry.py -q` or `.\.venv\Scripts\python.exe -m pytest -q -k "reload"`.
   Otherwise run the full suite: `.\.venv\Scripts\python.exe -m pytest -q`.
2. Report the exact command, the pass/fail counts, and the duration. For failures, show the failing test names and the assertion/exception lines (trim noise; do not paste passing output).
3. For each failure, state the failing test, the root-cause hypothesis with evidence, and whether it matches a known pre-existing failure in `.opencode/context/project-context.md` (currently `test_sample_config_file_in_repository_is_valid` due to the user's `config.yaml` duplicate key).
4. If the user asked you to fix failures: follow the `systematic-debugging` and `test-driven-development` skills — add/adjust a failing test first if coverage is missing, make the minimal root-cause fix, re-run the targeted tests, then the full suite. Never weaken or delete tests to get green.
5. Update `.opencode/context/project-context.md` only if the baseline result changed. Do not claim anything passed without quoting the observed result.
