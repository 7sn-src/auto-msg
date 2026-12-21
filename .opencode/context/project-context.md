# Project context (living notes)

> Automatically loaded into every session. Keep this file short, factual, and current. Update it with `/handoff` or whenever durable decisions/state change. No secrets or tokens.

## Current state (last updated 2026-12-20)

- **Setup done:** OpenCode environment optimized (global skills, 4 read-only subagents, project commands, project config, AGENTS.md, Discord project skill). No application source, tests, `config.yaml`, or `.env` were modified.
- **Verified test baseline:** `.\.venv\Scripts\python.exe -m pytest -q -p no:cacheprovider` -> **314 passed, 1 failed** (6.3 s).
  - Failing test: `tests/test_config.py::test_sample_config_file_in_repository_is_valid`.
  - Cause (pre-existing, not caused by setup): user's `config.yaml` has a duplicate `server_id` key around lines 78/87 -> PyYAML duplicate-key rejection. `main.py --check` exits 1 for the same reason.
  - Action: do **not** edit `config.yaml` unless the user asks; when fixed, update this baseline.
- **Active work / next steps:** _(none yet — record here at session end)_
- **Blockers / open questions:** `config.yaml` duplicate `server_id` key needs the user's decision (remove the duplicate key/block).

## Architecture map (`main.py`, single module)

1. Constants and section banners.
2. Logging: `ContextLogger`, `setup_logging` (logger `scheduler`, context fields `block`, `server_id`, `channel_id`).
3. Configuration model + validation (`ConfigValidationResult`; strict YAML loading, per-block validation).
4. Retry policy and error classification (`RetryPolicy`, rate-limit/transient/permanent/unexpected).
5. Channel validation (cache/fetch lookup, guild match, `send` capability, `view_channel` + `send_messages`, member resolution fallbacks).
6. Message delivery with retries (`send_message_with_retry`, interruptible waits).
7. `ServerScheduler` (per-block task, monotonic fixed deadlines, 1–2 s inter-channel pause).
8. `RunningBlock` (task lifecycle wrapper, crash isolation).
9. `SchedulerManager` (diff-based hot reload, watcher, `stop()`).
10. Owner `!reload` command on `on_message` (exact text, `OWNER_ID` only).
11. Environment helpers (`.env` via python-dotenv, `DISCORD_TOKEN`, `OWNER_ID`, `TOKEN_SOURCE` parsing).
12. `run_application` (wiring, shutdown/cleanup) and token-source identity layer (`TOKEN_SOURCE`, desktop identity, gateway close 4004 handling).
13. CLI: `build_arg_parser`, `main` (exit codes 0/1/2; `--check`).

## Key invariants (see README.md for the full contract)

- Token is passed only to login; never logged/printed, even in error paths. Third-party loggers stay at WARNING+.
- `TOKEN_SOURCE=desktop/windows/macos/linux` fails closed if the identity service is unavailable; never falls back to Chrome identity.
- One `asyncio` task per server block; failures are isolated; timers do not drift; missed slots are skipped (no burst); waits are interruptible on shutdown.
- Hot reload touches only added/changed/removed/restarted blocks; invalid YAML or all-invalid files are rejected with the running schedule kept; previously valid blocks keep their old settings if an edit makes them invalid.
- Permanent send errors are never retried in the loop; transient/rate-limit errors retry with backoff/`retry_after`.
- `--check` validates config only: never reads the token or connects to Discord.

## Test map (see README.md for details)

`test_config.py`, `test_channel_validation.py`, `test_retry.py`, `test_scheduler.py`, `test_hot_reload.py`, `test_owner_command.py`, `test_shutdown.py`, `test_env_cli.py`, `test_token_source.py`; fakes in `tests/helpers.py`; `tests/conftest.py` restores logging state.

## Decisions log

- 2026-12-20: OpenCode setup chose read-only subagents (`reviewer`, `security-auditor`, `debugger`, `codebase-analyst`), global third-party skills (26, MIT sources tracked in `~/.config/opencode/skill-sources.json`), project skill `discord-bot-development`, and project commands (`/test`, `/debug`, `/code-review`, `/security-audit`, `/optimize`, `/refactor`, `/analyze-codebase`, `/handoff`). No Python packages installed (existing `.venv` sufficient).
