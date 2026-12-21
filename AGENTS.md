# AGENTS.md — Project instructions

Scope: this file applies to the whole repository (`C:\Users\lain\Documents\Default Project`). Global rules live in `~/.config/opencode/AGENTS.md`; this file adds project-specific requirements. Read `.opencode/context/project-context.md` (auto-loaded) for the current working state.

## Project snapshot

- **What it is:** an asyncio-based scheduled messaging daemon for Discord. It reads server blocks from `config.yaml`, validates channels, delivers messages on independent per-block timers, retries transient failures with backoff, hot-reloads changed blocks, and shuts down gracefully.
- **Code:** `main.py` is the entire application (~1,750 lines, one module, clearly sectioned). `README.md` is the authoritative behaviour specification — treat it as the contract.
- **Runtime:** Python 3.11+ (venv has 3.14.7). Dependencies: `discord.py-self` (imported as `discord`), `PyYAML`, `python-dotenv`; dev: `pytest`. A ready `.venv/` exists at the project root.
- **Tests:** `tests/` with shared fakes in `tests/helpers.py`. The suite never connects to Discord and never reads the real `.env`; it raises real `discord` exceptions against fake clients/guilds/channels.
- **VCS:** the directory is **not** a git repository as of 2026-12-20. Do not run `git init`, commit, or push unless the user asks.

### Commands (PowerShell, from project root)

| Purpose | Command |
| --- | --- |
| Full test suite | `.\.venv\Scripts\python.exe -m pytest -q` |
| Targeted tests | `.\.venv\Scripts\python.exe -m pytest tests/test_retry.py -q` or `-k "pattern"` |
| Validate sample config without logging in | `.\.venv\Scripts\python.exe main.py --check` |
| Run the app (needs real token) | `.\.venv\Scripts\python.exe main.py` |

Do not install or upgrade packages unless the user asks; the existing `.venv` is sufficient for testing.

## 1. Development standards

- Follow the existing architecture and naming in `main.py`: sectioned layout, typed public functions/classes, dataclasses for models, async-first design. Keep changes small and consistent with surrounding code.
- Preserve the documented behaviour in `README.md` unless the user explicitly requests a behaviour change. If behaviour changes intentionally, update `README.md` and the affected tests in the same change.
- Async rules: never block the event loop (no `time.sleep`, blocking I/O, or sync HTTP in coroutines). Every long wait (interval, backoff, channel pause, validation retry) must remain interruptible by shutdown. Always re-raise `asyncio.CancelledError`.
- Reliability rules: keep error classification exact — rate limit (429 / `RateLimited`, honour `retry_after`), transient (5xx, 408, 425, network errors — exponential backoff with jitter), permanent (403/404 and other non-429 4xx — never retried in the loop), unexpected (logged with traceback; cycle continues with next channel).
- Configuration rules: IDs are unquoted positive 64-bit integers; `loop` is minutes; `send_on_start` is a strict boolean; duplicate YAML keys are rejected; invalid blocks are skipped individually, document-level errors stop or reject as documented.
- Logging rules: log through the `scheduler` logger / `ContextLogger` carrying `block`, `server_id`, `channel_id`. Never log tokens or raw exception text that could contain them.
- Backwards compatibility: keep the code free of `discord.py-self`-only APIs where practical so it still runs on official `discord.py` (only `create_discord_client()` may branch on `intents`).

## 2. Project exploration rules

1. Start with `.opencode/context/project-context.md` and the relevant `README.md` section — do not re-derive documented behaviour from scratch.
2. Use targeted search (`grep`/`glob`) before reading. `main.py` and `README.md` are large: **never read them end-to-end by default**. Locate symbols/sections first (for `main.py`: `^class `, `^def `, `^async def `, or section banner comments), then read only the needed line range.
3. Do not read `.env` or any file containing secrets. If a secret is needed for reasoning, refer to the variable name only (for example `DISCORD_TOKEN`).
4. Do not open `.venv/`, `__pycache__/`, `.pytest_cache/`, or binary caches.
5. Map tests to behaviour using the test-module table in `README.md`; read the specific failing test in `tests/` before changing code.
6. Avoid repeating searches/reads already done in the session; check what you already know. For broad multi-file questions, delegate to the `explore` or `codebase-analyst` subagent with a narrow question.

## 3. Testing requirements

- **Baseline:** run the full suite once before changing code when practical (`.\.venv\Scripts\python.exe -m pytest -q`). As of 2026-12-20 the baseline is **314 passed, 1 failed**: `tests/test_config.py::test_sample_config_file_in_repository_is_valid` fails because the user's `config.yaml` contains a duplicate `server_id` key (around lines 78 and 87), so `main.py --check` also exits 1. This is a pre-existing data issue in `config.yaml`; **do not edit `config.yaml` unless the user asks**. Record it as pre-existing when reporting failures, and update `.opencode/context/project-context.md` if it gets fixed.
- **New behaviour or bug fixes:** test-first (TDD). Write a failing test that captures the requirement/bug, confirm it fails for the right reason, implement the minimal fix, confirm the test passes, then run the full suite.
- **Test style:** mirror existing tests — use the fakes and exception factories in `tests/helpers.py`; use the real `discord` exception classes for classification tests; never hit the network, never read the real `.env`, never send real Discord messages.
- **Async tests:** keep timing deterministic (fake clocks/short waits as the existing tests do). Never add tests that depend on real multi-second sleeps or wall-clock race conditions.
- **Coverage expectations for changes:** every new branch (success, transient retry, rate limit, permanent failure, cancellation/shutdown, invalid input) gets at least one test; update the README test table/count only when counts change materially.
- **Done means:** targeted tests pass and the full suite has no new failures (report the known pre-existing failure separately with its exact name). Run `main.py --check` only when touching config/CLI behaviour.
- Do not delete, skip, or weaken existing tests to make a change pass.

## 4. Debugging procedures

Follow the `systematic-debugging` skill. The short version:

1. **Reproduce first:** run the smallest failing command/test and read the complete error and traceback. Identify the failing module/test and the exact input.
2. **Observe before changing:** inspect the relevant code path and recent edits; for multi-component issues (config -> validation -> scheduler -> delivery -> Discord API), gather evidence at each boundary before proposing a fix.
3. **One hypothesis at a time:** state the suspected root cause with evidence, test it minimally, and do not stack speculative fixes. After 3 failed fix attempts, stop and question the design/assumptions instead of trying a 4th patch.
4. **Fix at the source:** add a regression test that fails before the fix, make the smallest root-cause fix, verify the targeted test, then the full suite.
5. **Use the `debugger` subagent** for unclear, intermittent, or repeated failures — it is read-only and returns reproduction, root cause, proposed test, and minimal fix.
6. **Never** debug by disabling tests, adding broad `except Exception: pass`, printing secrets, or weakening error classification.
7. **Logging secrets:** when debugging startup/token issues, refer to error categories and exit codes from `README.md`; never echo `DISCORD_TOKEN` or `.env` contents.

## 5. Git safety rules

This directory is not a git repository today. If it becomes one (or when working in any git checkout):

- Never run `git init`, `git commit`, `git push`, `git tag`, or open PRs unless the user explicitly asks. `git push`, `git reset --hard`, and `git clean` are configured to require approval.
- Never rewrite published history: no `git push --force`/`--force-with-lease` to shared branches, no history rewrites on `main`, no deleting branches/tags you did not create without confirmation.
- Never discard work: no `git reset --hard`, `git checkout -- .`, `git restore .`, `git clean -fd`, or `git stash drop` on changes you did not make. Prefer inspecting with `git status`, `git diff`, `git log`.
- Before any commit the user requests: check `git status` and `git diff --staged`; stage only intended files; never stage `.env`, `.venv/`, caches, or secrets. Keep commits atomic with clear messages (Conventional Commits style is welcome, e.g. `fix(scheduler): ...`).
- `.env` and `.env.*` (except `.env.example`) must stay untracked and git-ignored. Never commit tokens, logs, or coverage artifacts.
- If conflicts or unexpected local changes appear, stop and report them rather than overwriting.

## 6. Token efficiency guidelines

- Prefer `grep`/`glob` over `read` for discovery; read line ranges with `offset`/`limit`; do not re-read unchanged files.
- Batch independent tool calls in one step; avoid re-running passing tests or repeated `git status` unless something changed.
- Keep shell output small: `-q`, `Select-Object -Last N`, targeted pytest paths, and filters. Summarize long outputs; never paste full logs into the conversation.
- Load skills only when relevant (`systematic-debugging`, `test-driven-development`, `async-python-patterns`, `python-resilience`, `code-review-and-quality`, `security-and-hardening`, `discord-bot-development` for this repo). Don't read skill reference files unless the main `SKILL.md` points to them for the task.
- Keep durable decisions and current state in `.opencode/context/project-context.md` (not only in chat). Update it with `/handoff` at the end of substantial work.
- Concise final reports: what changed, why, verification output, remaining risk/open items.

## 7. Code quality requirements

- Type hints on all public functions/classes/methods; keep `from __future__ import annotations`-style compatibility if present; no new untyped public APIs.
- No new third-party dependencies without explicit user approval. Use the standard library and existing dependencies first.
- Preserve public API contracts (function/class names, CLI flags, exit codes, log format, reply strings) unless the task requires a change; update README and tests together if it does.
- Error handling: catch specific exceptions; never swallow cancellation (`CancelledError`) or unexpected errors silently; keep retry/backoff bounds enforced; ensure tasks are awaited and exceptions retrieved.
- Security: never log, print, or embed secrets; keep `.env` out of code/logs/tests; validate external input at boundaries (YAML config, env vars, CLI args); never weaken the `TOKEN_SOURCE` fail-closed behaviour.
- Resource hygiene: close clients/sessions, cancel/await tasks on shutdown, keep file handles scoped.
- Keep the code readable: small focused functions, clear names, comments only where the reason is non-obvious; avoid duplicating logic that already exists in `main.py`.
- Before claiming completion, verify with actual command output (see §3) and report anything not verified.
