---
name: Discord Bot Development (discord.py / discord.py-self)
description: Build, debug, and review Discord bot code with discord.py and discord.py-self. Use for gateway/intents behaviour, login failures and token-source identity (4004), rate limits and retries, channel permission validation, scheduled delivery, hot reload, graceful shutdown, and Discord-specific testing in this repository.
---

# Discord Bot Development

Use this skill for any Discord-related change, review, or debugging task in this repository. It complements the generic `discord-py` skill with the specifics of this project, which uses **`discord.py-self` 2.1.0** (imported as `discord`) and targets Python 3.11+ asyncio.

Read the relevant `README.md` section before changing behaviour — it is the authoritative contract.

## 1. Library and API surface

- `discord.py-self` is installed as `discord` and supports **user tokens**; official `discord.py` only supports bot tokens (its HTTP client forces the `Bot ` prefix).
- Keep the application free of `discord.py-self`-only APIs so it also runs on official `discord.py`. The only intentional branch is `create_discord_client()` passing `intents` when the installed library is official `discord.py`.
- Exceptions used by the retry logic are the library's own classes: `discord.HTTPException`, `discord.Forbidden`, `discord.NotFound`, `discord.RateLimited` (and network errors such as `aiohttp.ClientError`, `TimeoutError`, `OSError`). Tests raise the real classes against fakes.
- Always scope Discord client state to the client; close it with `await client.close()` during shutdown to release the HTTP session.

## 2. Authentication and client identity (the usual source of 4004 failures)

| Account type | Library | Token | Notes |
| --- | --- | --- | --- |
| Bot | official `discord.py` | Bot token from Developer Portal | Needs privileged intents enabled in the portal if used |
| User (self-bot) | `discord.py-self` | User token from Chrome or the desktop app | Automating a user account can violate Discord's ToS; this project documents the risk |

- Discord binds a user token to the client identity that created it. `discord.py-self` presents a Chrome web identity by default; presenting it with a desktop token closes the gateway with code **4004** and usually **invalidates the token**.
- `TOKEN_SOURCE` selects the identity: `web` (default; aliases `chrome`), `desktop` (resolves per OS to `windows`/`macos`/`linux`), or an explicit `windows`/`macos`/`linux` (aliases `win`, `mac`, `osx`). Unknown values stop startup with exit code 2.
- For desktop sources the project fetches the desktop identity from the same third-party property service `discord.py-self` uses (`cordapi.dolfi.es`) and applies it consistently to REST, `X-Super-Properties`, and the gateway IDENTIFY payload.
- **Fail closed:** if that identity cannot be fetched or is incomplete, startup stops with a clear error *before* sending any request containing the token. Never add a fallback to the Chrome identity — it could kill the desktop token.
- After any 4004, the rejected token is dead: the user must sign in again and copy a fresh token from the matching client. Never tell the user to "test" a fresh token with curl or another script first — a mismatched request can invalidate it.
- Restart required: `DISCORD_TOKEN`, `TOKEN_SOURCE`, `OWNER_ID`, and `--reload-interval` are read at startup only.

## 3. Intents, events, and commands (bot-account context)

- Official `discord.py` 2.x requires explicit intents (`discord.Intents.default()`, plus privileged `message_content` for prefix commands, `members`, `presences`). Privileged intents must also be enabled in the Developer Portal.
- `discord.Client` for events only; `commands.Bot` for prefix commands; `app_commands.CommandTree` for slash commands (respond within 3 seconds or defer first).
- Never name a file `discord.py` — it shadows the library.
- In this project the owner command is a plain `on_message` check for the exact text `!reload` (whitespace-trimmed) from `OWNER_ID`; everything else is ignored silently. Keep it that way unless the spec changes.

## 4. Rate limits, errors, and retries

Classify every send/lookup failure explicitly (see `README.md` → "Errors, retries and backoff"):

| Failure | Kind | Retry? | Delay |
| --- | --- | --- | --- |
| `discord.RateLimited` | rate limit | Yes | `retry_after` from the exception |
| HTTP 429 `discord.HTTPException` | rate limit | Yes | `retry_after` from JSON body, else `Retry-After` / `X-RateLimit-Reset-After` headers, else exponential backoff |
| HTTP 5xx, 408, 425 | transient | Yes | exponential backoff + jitter |
| `aiohttp.ClientError`, `TimeoutError`, `OSError` (DNS, resets, timeouts) | transient | Yes | exponential backoff + jitter |
| `discord.Forbidden`, `discord.NotFound`, other non-429 4xx | permanent | **No** (fails this cycle, retried next scheduled cycle) | — |
| Anything else | unexpected | No; log with traceback, continue with next channel | — |

- Defaults (`RetryPolicy`): `max_attempts=4`, `base_delay=1.0`, `backoff_factor=2.0`, `max_delay=60.0`, `jitter=0.25`, `max_rate_limit_wait=300.0`. Delay after failed attempt *n* = `min(base_delay * backoff_factor ** (n - 1), max_delay)` plus 0–25 % jitter (capped at `max_delay`); rate-limit waits are not jittered.
- The client is created with `max_ratelimit_timeout=30.0`: short 429s sleep inside the library, longer ones raise `discord.RateLimited` for our retry logic.
- Every retry/backoff wait must be interruptible by the shutdown signal. Never add a bare `except Exception` around sends that changes classification or hides cancellation.
- Logs carry `block`, `server_id`, `channel_id` via `ContextLogger`; never log the token or raw exception text that might echo request headers.

## 5. Channel validation before delivery

Validate once when a block's task starts (startup, reload restart/revival). A channel is usable only if all hold:

1. It exists and is reachable — client cache first, then API fetch. `NotFound`/`Forbidden` → skip.
2. `channel.guild.id == block.server_id` — DMs/private channels and other servers are rejected.
3. It supports sending — the object has a callable `send` (text, announcement, voice, stage, threads do; categories do not).
4. The authenticated user can view and send — resolve the guild member (`guild.me` → `get_member` → `fetch_member`) and check `permissions_for(member)` grants both `view_channel` and `send_messages`.

- Transient lookup failures retry up to **3 attempts** with standard backoff (interruptible). Permanent and unexpected lookup errors are not retried as transient.
- Zero usable channels → log error and stop only that block's task. Validation must never send a test message.
- Stopped blocks are revived only on a config change restart, an applied reload diff, or process restart; the `!reload` owner command forces re-validation.

## 6. Scheduling and delivery

- One `asyncio` task per block (`scheduler:<block name>`), crash-isolated via `RunningBlock`.
- `send_on_start: true` → deliver right after validation, then every `loop` minutes; `false` → first delivery after one full `loop` interval.
- Timing uses the monotonic clock and fixed next deadlines (`next_due += interval`) to avoid drift. If a cycle overruns, skip missed slots and schedule the next cycle one full interval after it finishes — never burst catch-up messages.
- Deliver to usable channels in configured order, with a random 1–2 s pause between channels (inclusive), interruptible by shutdown.
- "Loop" units are **minutes** (positive finite number; decimals allowed).

## 7. Hot reload and graceful shutdown

- The watcher checks `config.yaml` every 120–300 s (default 180 s). Unchanged text → no-op. Unreadable/invalid YAML/empty/wrong top-level → reject and keep the current schedule running. All blocks invalid → reject the whole reload.
- Diff semantics: unchanged+alive → same task (timer untouched); changed → stop old + start new; added → start; removed → stop; alive flag false but still in config → fresh task; previously running block made invalid → keep its previous definition (`kept_previous`) until fixed.
- Shutdown (`SchedulerManager.stop()`): stop watcher first, signal all tasks, interrupt waits, allow in-flight deliveries up to `stop_timeout` (default 10 s), cancel the rest, await tasks and retrieve exceptions, then stop the client task and `await client.close()`. The same cleanup runs if the gateway connection ends unexpectedly or login fails before ready.
- Never leave un-awaited tasks or unretrieved exceptions; always re-raise `CancelledError` after cleanup.

## 8. Testing Discord bot code (no network, no real token)

- Never connect to Discord or read the real `.env` in tests. Use the fakes in `tests/helpers.py` (fake client/guild/channel/member) and exception factories that build real `discord` exceptions.
- Test timeouts, backoff, and the 1–2 s inter-channel pause with deterministic fakes/patching (as existing tests do), not real sleeps.
- For each behaviour change cover: success path, rate-limit path (with `retry_after` from body and header), transient retry then success, permanent failure not retried, unexpected exception isolation, cancellation/shutdown during waits, and invalid config input.
- Run targeted tests first (`.\.venv\Scripts\python.exe -m pytest tests/test_retry.py -q`), then the full suite. See `AGENTS.md` for the known pre-existing baseline failure tied to `config.yaml`.

## 9. Security checklist for Discord code

- Token only from environment/`.env`; never printed, logged, included in error messages, or persisted to disk. Startup errors use generic descriptions (e.g. "Discord rejected the token in DISCORD_TOKEN").
- Keep `TOKEN_SOURCE` validation strict and fail closed. Do not add identity fallbacks or "auto-detect" that could burn a token.
- Channel/server IDs must be validated as unquoted positive 64-bit integers; messages as 1–2000-character non-blank strings. Never interpolate config values into shell commands or SQL.
- Owner command must check the exact `OWNER_ID`; malformed `OWNER_ID` disables it with a warning.
- Third-party loggers (`discord`, `aiohttp`, `curl_cffi`, `charset_normalizer`) stay at WARNING or above so tokens/headers are not leaked.
- Be careful with third-party endpoints: the identity service is a trust dependency; failures must stop startup, not degrade silently.

## 10. Quick reference

- Behaviour contract: `README.md` (features, config reference, validation, channel validation, scheduling, retries, hot reload, logging, shutdown, CLI/exit codes, tests, troubleshooting, bot-account alternative).
- Implementation: `main.py` sections listed in `.opencode/context/project-context.md`.
- Official docs (fetch only when the skill lacks a detail): `https://discordpy.readthedocs.io/en/latest/` (api, ext/commands/api, interactions/api, intents, quickstart, faq).
