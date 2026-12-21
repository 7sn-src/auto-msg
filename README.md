# Discord Scheduled Messaging System

A production-quality, asyncio-based scheduled messaging daemon for Discord. It reads a YAML
file containing any number of independent **server blocks** and sends each block's message to
its configured channels on its own timer. It validates configuration and channels up front,
retries transient failures with exponential backoff, hot-reloads changed blocks without
disturbing the others, and shuts down cleanly on `Ctrl+C`.

> **⚠️ Important — user tokens and Discord's Terms of Service**
>
> This project authenticates with a **Discord user token** (a "self-bot"), because the
> requested behaviour is to send messages as your user account using a user token.
> Automating a normal user account this way can violate
> [Discord's Terms of Service](https://discord.com/terms) and may result in your account being
> limited or terminated. Use it only on servers where you accept that risk, or adapt it to a
> bot account (see [Using a bot account instead](#using-a-bot-account-instead)). Never share
> your token, and never commit your `.env` file.

---

## Table of contents

1. [Features](#features)
2. [Why `discord.py-self`?](#why-discordpyself)
3. [Requirements](#requirements)
4. [Setup](#setup)
5. [Quick start](#quick-start)
6. [Configuration reference (`config.yaml`)](#configuration-reference-configyaml)
7. [How validation works](#how-validation-works)
8. [Channel validation](#channel-validation)
9. [Scheduling behaviour](#scheduling-behaviour)
10. [Errors, retries and backoff](#errors-retries-and-backoff)
11. [Hot reload and the owner `!reload` command](#hot-reload-and-the-owner-reload-command)
12. [Logging](#logging)
13. [Graceful shutdown](#graceful-shutdown)
14. [Command-line options and exit codes](#command-line-options-and-exit-codes)
15. [Running the tests](#running-the-tests)
16. [Project structure](#project-structure)
17. [Troubleshooting and limitations](#troubleshooting-and-limitations)
18. [Using a bot account instead](#using-a-bot-account-instead)

---

## Features

- **Unlimited server blocks** in `config.yaml`; each block is an independent `asyncio` task
  with its own timer, state, and error isolation.
- **Credentials from `.env`** via `python-dotenv`. The token is never printed or logged, and
  `.env` is git-ignored.
- **Strict startup validation** with descriptive per-block errors. Invalid blocks are skipped
  (the valid ones still run); document-level problems stop startup with a clear message.
- **Channel validation before scheduling**: every channel must exist, belong to the configured
  server, and the authenticated user must have `View Channel` and `Send Messages`. Inaccessible
  channels are skipped with a warning.
- **Reliable delivery**: 1–2 second randomised pause between channel messages, per-channel
  retry with exponential backoff and jitter, rate-limit (`429`) handling that honours
  `retry_after`, and **no retry** for permanent permission/not-found errors.
- **Hot reload** every 2–5 minutes: only added, changed, or removed blocks are touched;
  unaffected tasks keep running with their timers intact. Invalid YAML is rejected without
  disturbing the running schedule.
- **Optional owner-only `!reload`** command (enabled by setting `OWNER_ID` in `.env`).
- **Matching client identity (`TOKEN_SOURCE`)**: Discord now invalidates a user token when it
  is presented by a different client than the one that created it. `TOKEN_SOURCE=web` (default)
  matches a token copied from Chrome; `TOKEN_SOURCE=desktop` makes the app present the Discord
  desktop app identity, so desktop tokens are accepted instead of failing with close code 4004.
- **Structured logging** through `logging`, with timestamps, block name, server ID, channel ID,
  delivery results, retries, reload events, and task lifecycle.
- **Graceful shutdown** on `Ctrl+C`: waits briefly for in-flight work, cancels the rest, stops
  the watcher, and closes the Discord client cleanly.
- **315 automated tests** covering configuration validation, channel validation, retries,
  independent scheduling, hot reload, the owner command, token source / identity matching,
  gateway error handling, shutdown, and the CLI.

---

## Why `discord.py-self`?

The official `discord.py` library only supports bot tokens: its HTTP client always prefixes
the `Authorization` header with `Bot `. It cannot authenticate a user token. The project
therefore depends on [`discord.py-self`](https://pypi.org/project/discord.py-self/), which is
imported as `discord` and provides the same `Client`, `HTTPException`, `Forbidden`,
`NotFound`, and `RateLimited` APIs while supporting user tokens.

The code deliberately avoids `discord.py-self`-only APIs, so it also runs against the official
`discord.py` (only `create_discord_client()` needs a fallback for the `intents` argument that
official `discord.py` requires). Sending with official `discord.py` would require a bot token.

Since December 2026 Discord also invalidates a user token when it is used with the wrong
client identity. `discord.py-self 2.1.0` always presents a Chrome-on-Windows browser identity
(`browser: "Chrome"`), so a token copied from the Discord desktop app gets the session closed
with WebSocket code `4004 (Authentication failed)` and is invalidated. This application adds a
small `TOKEN_SOURCE` layer around the library's own `Headers` class: for desktop sources it
fetches the matching desktop identity (`browser: "Discord Client"`, the `discord/<version>`
user agent, `client_version`, ...) from the same property service the library already uses and
uses it consistently for REST, `X-Super-Properties`, and the gateway IDENTIFY payload. See
[Token source and client identity](#token-source-and-client-identity-token_source).

---

## Requirements

- **Python 3.11 or newer** (developed and tested on Python 3.14).
- Runtime dependencies (see `requirements.txt`):
  - `discord.py-self>=2.1.0,<3.0.0` — Discord user-account API wrapper (imported as `discord`).
  - `PyYAML>=6.0` — configuration parsing.
  - `python-dotenv>=1.0` — `.env` loading.
- Development dependency (see `requirements-dev.txt`): `pytest>=8.0`.

A ready-to-use virtual environment with all of the above is already present in `.venv/`.

---

## Setup

### 1. Install dependencies (skip if using the existing `.venv`)

Windows PowerShell:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements-dev.txt
```

macOS / Linux:

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements-dev.txt
```

### 2. Create `.env`

Copy `.env.example` to `.env` and fill it in:

```dotenv
# Required: your Discord USER token (not a bot token). Treat it like a password.
DISCORD_TOKEN=your-user-token-here

# Client that created the token: "web" (Chrome browser) or "desktop" (Discord desktop app).
TOKEN_SOURCE=web

# Optional: Discord user ID allowed to run the `!reload` command in chat.
OWNER_ID=
```

- `.env` is listed in `.gitignore` (together with `.env.*`, except `.env.example`). Keep it
  that way and never share it.
- Real process environment variables take precedence over `.env` (`override=False`), which is
  convenient for container/CI deployments.
- `TOKEN_SOURCE` must match the client you copied the token from — see the next section.
- `OWNER_ID` is optional. Leave it empty to disable the `!reload` command. It is deliberately
  kept out of `config.yaml` so that every top-level YAML key can be a freely chosen block name.

### Token source and client identity (`TOKEN_SOURCE`)

Discord binds a user token to the kind of client that created it. If the token is later
presented by a different client, Discord invalidates it and closes the gateway with
`4004 (Authentication failed.)`. `discord.py-self` presents a **Chrome browser** identity by
default, so:

| Where you copied the token | `TOKEN_SOURCE` | Value used |
| --- | --- | --- |
| Chrome (or Chromium) at `discord.com/app`, via DevTools | `web` (default) | `web` |
| Discord desktop app, via its DevTools console (`Ctrl+Shift+I`) | `desktop` | `windows` / `macos` / `linux`, depending on your OS |
| Discord desktop app with an explicit OS | `windows`, `macos`, `linux` (aliases: `win`, `mac`, `osx`) | same |

- The value is case-insensitive; blank or unset means `web`. `chrome` is accepted as an alias
  for `web`. Unknown values stop startup with exit code `2`.
- **Always copy a fresh token after changing `TOKEN_SOURCE` or after any failed login attempt
  that returned 4004** — by the time Discord closes the gateway with 4004, the token it
  rejected has usually already been invalidated (the browser/app session may be logged out;
  sign in again if needed).
- Do not log out of the browser/app the token came from (closing the tab or app is fine), and
  do not "test" a fresh token with curl/another script first — presenting a different client
  identity can invalidate it before the app even starts.
- Example for a token copied from the Discord desktop app on Windows:

  ```dotenv
  DISCORD_TOKEN=<fresh token copied from the Discord desktop app>
  TOKEN_SOURCE=desktop
  ```

- On `--log-level INFO` the chosen source is logged at startup, e.g.
  `Token source: Discord desktop app on Windows (TOKEN_SOURCE=windows)`.
- For desktop sources the application fetches the desktop identity from the same third-party
  property service (`cordapi.dolfi.es`) that `discord.py-self` uses for `web`. If that service
  is unreachable, startup stops with a clear error **before** any request containing the token
  is sent; it never falls back to the Chrome identity, because that could invalidate the
  desktop token.
- Brave, Edge, Firefox, and other browsers are not supported as token sources (the library
  only knows how to present Chrome and desktop identities). Use Chrome or the Discord desktop
  app, or switch to a bot account (see the end of this document).
- `TOKEN_SOURCE` is read at startup only; changing it requires a restart.

### 3. Edit `config.yaml`

The repository ships with a valid two-block sample. Replace the IDs and messages with your
own. To get IDs, enable **Settings → Advanced → Developer Mode** in Discord, then right-click
a server/channel and choose **Copy Server ID** / **Copy Channel ID**. Your own user ID is
available from your profile's context menu (**Copy User ID**).

### 4. Check the configuration

```powershell
.\.venv\Scripts\python.exe main.py --check
```

Example output:

```text
2026-12-20 16:33:47 | INFO     | scheduler | block=- server_id=- channel_id=- | Configuration OK: 2 valid server block(s)
```

### 5. Run

```powershell
.\.venv\Scripts\python.exe main.py
```

Press `Ctrl+C` to stop it gracefully.

---

## Configuration reference (`config.yaml`)

Every **top-level key** is a server block name. There is no limit on the number of blocks.
Names are trimmed of surrounding whitespace; names that are empty or not strings are rejected.

```yaml
server-1:
  server_id: 123456789012345678
  channels:
    - 238000000000000000
    - 239000000000000000
  message: "hi lol"
  loop: 60
  send_on_start: false

server-2:
  server_id: 234567890123456789
  channels:
    - 248000000000000000
  message: "hello again"
  loop: 120
  send_on_start: true
```

### Required keys per block

| Key | Type | Rules |
| --- | --- | --- |
| `server_id` | integer | Discord server (guild) ID written as an **unquoted** positive 64-bit integer (`1` to `9223372036854775807`). Strings such as `"123456789012345678"`, floats, booleans, zero, and negative values are rejected. A quoted all-digit ID gets a hint to remove the quotes. |
| `channels` | list of integers | Must be a **non-empty YAML list** of unquoted positive 64-bit integer channel IDs. Each entry is validated individually (`channels[0]`, `channels[1]`, …). Duplicate channel IDs inside one block are removed with a warning (first occurrence wins). |
| `message` | string | Must be a string with at least one non-whitespace character and at most **2000** characters (Discord's limit). The text is sent exactly as written; leading/trailing whitespace is preserved. |
| `loop` | positive number | Interval in **minutes** (always minutes, never seconds). Integers and decimals are accepted (for example `60`, `0.5`, `1.25`). Must be finite and greater than `0`; strings, booleans, `nan`, and infinity are rejected. |
| `send_on_start` | boolean | YAML `true` or `false` only. `true`: deliver immediately after startup/restart, then every `loop` minutes. `false`: wait one full `loop` interval before the first delivery. Strings like `"true"`/`"yes"` and numbers are rejected. |

Unknown keys inside a block are ignored and produce a warning. A block with any missing or
invalid required key is **skipped as a whole**; every problem found in that block is reported
in one error message.

### Example error messages

```text
Configuration warning: server-1: ignoring unknown key(s): priority
Configuration warning: server-1: channel ID 238000000000000000 is listed more than once; duplicate ignored
Invalid server block skipped -> server-2: 'server_id' must be an integer Discord ID, got '234567890123456789' of type str (write IDs as unquoted integers); 'loop' must be greater than 0 minutes, got 0; 'send_on_start' must be a boolean (true or false), got 'yes' of type str
```

### YAML rules

- The file must be UTF-8 (a BOM is tolerated).
- The top level must be a mapping of block names to mappings of settings.
- Duplicate YAML keys (for example two blocks with the same name, or a repeated key inside a
  block) are rejected as invalid YAML rather than silently overwriting the first value.
- Aliases/anchors may be used as normal YAML; each block is validated after resolution.
- The file is watched for changes, so keep it valid while the bot runs (see
  [Hot reload](#hot-reload-and-the-owner-reload-command)).

---

## How validation works

Validation runs at startup, during `--check`, and before every hot reload. It distinguishes
three kinds of problems:

| Kind | Examples | Effect |
| --- | --- | --- |
| **Fatal (document-level)** | File missing/unreadable, empty file, YAML syntax error, duplicate YAML keys, top level is not a mapping, top level mapping is empty; and, in a normal run or during hot reload, every block being invalid | Nothing is scheduled. A normal run exits with code `2`; during hot reload the reload is **rejected** and the running schedule is kept. In `--check` mode these problems return `2`, except that usable YAML whose blocks are all invalid returns `1`. |
| **Block error** | Missing/invalid key, block is not a mapping, invalid block name, duplicate block name after trimming whitespace | That block is skipped with an error and a descriptive message. Valid blocks in the same file are used. |
| **Warning** | Unknown keys, duplicate channel IDs inside a block | The block is still used; the warning is logged. |

When two block names collide after trimming whitespace (`" server-1 "` and `"server-1"`), the
first definition is used and the duplicate is reported as an error.

At startup with a mix of valid and invalid blocks, the valid blocks run and the invalid ones
are logged and skipped. With zero usable blocks, a normal run stops before connecting to
Discord (exit code `2`), and `--check` exits with code `1`.

---

## Channel validation

Each block validates **all** of its configured channels once when its task starts (at
startup, after a block is restarted by a reload, or when a previously stopped task is
revived). A channel is used only if all of the following hold:

1. **It exists and is reachable** — looked up in the client cache first, then fetched from
   Discord if not cached. `NotFound` and `Forbidden` mean the channel is skipped.
2. **It belongs to the configured server** — the channel's `guild.id` must equal the block's
   `server_id`. Private/DM channels are rejected, as are channels from any other server.
3. **It supports sending messages** — the channel object must have a callable `send` (text,
   announcement, voice, stage, and thread channels do; categories do not).
4. **You can view and send in it** — the user's own guild member is resolved
   (`guild.me`, then `get_member`, then `fetch_member`) and `permissions_for(member)` must
   grant both `view_channel` and `send_messages`.

Inaccessible channels are skipped with a warning, while the remaining channels of that block
are still used:

```text
WARNING  scheduler | block=server-1 server_id=123456789012345678 channel_id=239000000000000000 | Skipping inaccessible channel 239000000000000000: missing required permission(s): send_messages
```

- **Transient lookup failures** (HTTP 429, HTTP 5xx, HTTP 408/425, and network errors such as
  `aiohttp.ClientError`, `TimeoutError`, `OSError`) are retried up to **3 attempts** with the
  standard exponential backoff (interruptible by shutdown).
- **Permanent lookup failures** (`NotFound`, `Forbidden`, other 4xx) and unexpected errors
  (logged with a traceback) are not retried as transient.
- If **no channel** of a block is usable after validation, the task logs an error
  (`No accessible channels remain for this block; scheduler task stopping`) and ends. Other
  blocks are unaffected. Validation is not retried periodically on its own; the block is
  re-validated when the task is restarted by a config change, when an unchanged-but-stopped
  block is revived during a reload (`!reload`, or any applied file change that triggers a
  diff), or when the process is restarted.

The configured message is **not** sent during validation, so validation never produces a test
message in your channels.

---

## Scheduling behaviour

- **One `asyncio` task per block**, named `scheduler:<block name>`. A failure or exception in
  one task never affects another block or the manager (`RunningBlock` catches and logs crashes).
- **First delivery**:
  - `send_on_start: true` — immediately after that block's channel validation, then every
    `loop` minutes.
  - `send_on_start: false` — after one full `loop` interval, then every `loop` minutes.
- **Per-cycle delivery**: the message is sent once to every usable channel in the order listed
  in `channels`. After each channel message except the last, the task waits a random delay
  between **1 and 2 seconds** (inclusive) before sending to the next channel. Validation order
  and channel order are preserved even if some channels were skipped.
- **Timing** uses the monotonic clock and a fixed next-deadline (`next_due += interval`), so
  normal cycles do not drift. If a delivery cycle takes longer than the interval (for example
  because of retries), missed slots are skipped and the next cycle is scheduled one full
  interval after the current cycle finishes — there is never a burst of catch-up messages.
- Each channel delivery is independent: a failure for one channel is logged and the cycle
  continues with the next channel.
- After a hot reload, timers of untouched blocks continue from their original schedule; a
  changed block gets a new task and restarts its timer from the moment it is restarted.

Example log from a healthy block:

```text
2026-12-20 16:35:12 | INFO     | scheduler | block=server-1 server_id=123456789012345678 channel_id=- | Scheduler task starting (interval=60.000 min, channels=2, send_on_start=False)
2026-12-20 16:35:12 | INFO     | scheduler | block=server-1 server_id=123456789012345678 channel_id=238000000000000000 | Channel is accessible and writable; validation passed
2026-12-20 16:35:12 | INFO     | scheduler | block=server-1 server_id=123456789012345678 channel_id=239000000000000000 | Channel is accessible and writable; validation passed
2026-12-20 16:35:12 | INFO     | scheduler | block=server-1 server_id=123456789012345678 channel_id=- | Channel validation finished: 2/2 channel(s) usable
2026-12-20 16:35:12 | INFO     | scheduler | block=server-1 server_id=123456789012345678 channel_id=- | First delivery in 60.000 min (send_on_start=false)
2026-12-20 16:36:12 | INFO     | scheduler | block=server-1 server_id=123456789012345678 channel_id=- | Starting delivery cycle (2 channel(s))
2026-12-20 16:36:12 | INFO     | scheduler | block=server-1 server_id=123456789012345678 channel_id=238000000000000000 | Message delivered successfully
2026-12-20 16:36:14 | INFO     | scheduler | block=server-1 server_id=123456789012345678 channel_id=239000000000000000 | Message delivered successfully
2026-12-20 16:36:14 | INFO     | scheduler | block=server-1 server_id=123456789012345678 channel_id=- | Delivery cycle finished: 2/2 channel(s) delivered
```

---

## Errors, retries and backoff

Every `channel.send(...)` call is wrapped in `send_message_with_retry`. Errors are classified
as follows:

| Failure | Kind | Retried within the cycle? | Delay before retry |
| --- | --- | --- | --- |
| `discord.RateLimited` | `rate_limit` | Yes | `retry_after` from the exception |
| HTTP 429 (`discord.HTTPException`) | `rate_limit` | Yes | `retry_after` from the JSON body (`retry_after`), or the `Retry-After` / `X-RateLimit-Reset-After` response header; if none is available, exponential backoff |
| HTTP 5xx, HTTP 408, HTTP 425 | `transient` | Yes | Exponential backoff with jitter |
| Network errors: `aiohttp.ClientError`, `TimeoutError`, `OSError` (including `ConnectionResetError`, DNS failures, timeouts) | `transient` | Yes | Exponential backoff with jitter |
| `discord.Forbidden`, `discord.NotFound`, other HTTP 4xx (400, 401, 403, 404, 413, …) | `permanent` | **No** — fails immediately for this cycle and is tried again next scheduled cycle | — |
| Any other exception (a bug) | `unexpected` | **No** — logged with traceback; the cycle continues with the next channel | — |

Rate-limit waits are capped by `max_rate_limit_wait` (default 300 s). The Discord client is
created with `max_ratelimit_timeout=30.0`: `discord.py-self` sleeps internally for short rate
limits, and longer ones raise `discord.RateLimited`, which is then logged and handled by the
retry logic above.

### Retry policy defaults

Defined by `RetryPolicy` in `main.py` (not exposed in `config.yaml` to keep the file focused
on scheduling):

| Setting | Default | Meaning |
| --- | --- | --- |
| `max_attempts` | `4` | Total attempts per channel delivery: the initial attempt plus up to 3 retries. |
| `base_delay` | `1.0` s | Delay after the first failed attempt. |
| `backoff_factor` | `2.0` | Multiplier applied for each subsequent retry. |
| `max_delay` | `60.0` s | Upper bound for exponential backoff delays (including jitter). |
| `jitter` | `0.25` | Adds a random `0`–`25 %` on top of each exponential delay, capped at `max_delay`. |
| `max_rate_limit_wait` | `300.0` s | Upper bound for honouring Discord's `retry_after` (jitter is not applied to rate-limit waits). |

Delay after failed attempt `n` (1-based) is
`min(base_delay * backoff_factor ** (n - 1), max_delay)` plus jitter. With the defaults, waits
are about 1 s, 2 s, and 4 s (± jitter). After the final failed attempt the error is logged
(`Giving up after 4 attempt(s)`) and the cycle moves on to the next channel. Permanent errors
are never retried in a loop.

Retry/backoff waits are interruptible: if shutdown is requested the wait ends immediately and
the delivery is abandoned. If retries are exhausted for one channel, that channel is reported
as not delivered and the next channel in the block is still attempted. The block's next cycle
continues on schedule.

---

## Hot reload and the owner `!reload` command

### Automatic watcher

While running, the manager checks `config.yaml` every **2–5 minutes** (default **180 s**,
configurable with `--reload-interval`, which is validated to the 120–300 s range). The first
check happens one interval after startup. Each check reads the file:

- **Unchanged text** since the last parse: nothing happens (debug log only).
- **Unreadable file** (deleted, locked, permission error): the reload is rejected and the
  current schedule keeps running. The check is retried on the next tick.
- **Invalid file** (invalid YAML, duplicate keys, empty file, wrong top-level type): rejected
  with an error; running tasks are untouched. The same broken content is not re-logged on
  every tick; it is parsed again as soon as the content changes.
- **Valid file**: blocks are diffed against the running configuration and **only the
  affected tasks** are touched:

| Block state | Action | Timer effect |
| --- | --- | --- |
| Unchanged and still running | Kept as the exact same task object (`unchanged`) | Original timer continues untouched |
| Changed (`server_id`, `channels`, `message`, `loop`, or `send_on_start`) | Old task stopped, new task started (`updated`) | Timer restarts with the new settings |
| Added | New task started (`added`) | Starts from zero per `send_on_start` |
| Removed from the file | Task stopped and forgotten (`removed`) | — |
| Unchanged but its task had stopped earlier (for example, it had no accessible channels) | A fresh task is started (`restarted`) | Validation runs again |
| New block that fails validation | Skipped with an error, not scheduled | — |
| Previously running block that is invalid in the new file | Previous valid definition is kept (`kept_previous`) until the file is fixed | Original timer continues untouched |

- If the file is valid YAML but **every** block is invalid, the reload is rejected as a whole
  (it is treated as a broken edit) and all running tasks continue with their previous config.
- If at least one block is valid, the valid changes are applied; the invalid new blocks are
  skipped and the previously-running invalid ones keep their previous definitions.
- Individual task errors during reload logging never stop the watcher; unexpected exceptions
  are logged with a traceback and the watcher continues.

Reload events are logged, for example:

```text
INFO  scheduler | block=- server_id=- channel_id=- | Configuration reload applied (auto-reload): added=[server-3] updated=[server-2] removed=[server-1] restarted=[-] unchanged=[1] kept_previous=[-]
ERROR scheduler | block=- server_id=- channel_id=- | Configuration reload rejected (auto-reload): invalid YAML: ...; keeping 2 running block(s)
```

### Owner-only `!reload`

If you set `OWNER_ID` in `.env` to your Discord user ID, the account listens for the exact
message `!reload` (case-sensitive, surrounding whitespace ignored) from that user ID. Messages
from anyone else, other text, or `!reload` when `OWNER_ID` is unset/invalid are ignored
silently. A malformed `OWNER_ID` logs a warning at startup and disables the command.

When triggered, the command forces a reload from `config.yaml` even if the file text has not
changed since the last check (this is useful after fixing channel permissions, because
stopped blocks are revived and re-validated), then replies in the same channel:

| Situation | Reply |
| --- | --- |
| Changes applied | `Reload applied -> added: server-3; updated: server-2; removed: server-1` |
| Applied, but some invalid block kept its old settings | `Reload applied -> updated: server-2 (invalid, kept previous: server-3)` |
| Valid file, no scheduling changes | `Reload: no scheduling changes.` (plus ` Invalid block(s) kept at previous configuration: …` if any) |
| Invalid file / rejected | `Reload rejected (current schedule kept): <reason>` |

The confirmation reply is best-effort: if it cannot be sent, a warning is logged and the
reload result stands. The handler is attached to the client's `on_message` event and only
reacts to exact `!reload` messages from `OWNER_ID`; everything else is ignored. If you do not
set `OWNER_ID`, automatic file watching still works normally.

> Tip: you can also trigger a reload simply by saving the file with a harmless change (for
> example a comment). The watcher picks it up within `--reload-interval` seconds.

---

## Logging

All logs go to **stdout** through Python's `logging` module under the logger name `scheduler`.
Format:

```text
%(asctime)s | %(levelname)-8s | %(name)s | block=%(block)s server_id=%(server_id)s channel_id=%(channel_id)s | %(message)s
```

Every record carries `block`, `server_id`, and `channel_id` (shown as `-` when not applicable,
for example for manager-level events or before a channel is selected). This includes
delivery successes, per-channel failures, retry attempts with kind/delay, channel validation
problems, reload events, task start/stop/cancel events, and shutdown steps.

The settings, connection, and shutdown events look like this:

```text
2026-12-20 16:30:02 | INFO     | scheduler | block=- server_id=- channel_id=- | Loaded 2 valid server block(s) from 'C:\...\config.yaml' (0 invalid block(s) skipped)
2026-12-20 16:30:02 | INFO     | scheduler | block=- server_id=- channel_id=- | OWNER_ID is not configured; the !reload owner command is disabled
2026-12-20 16:30:02 | INFO     | scheduler | block=- server_id=- channel_id=- | Token source: Chrome web browser (TOKEN_SOURCE=web)
2026-12-20 16:30:04 | INFO     | scheduler | block=- server_id=- channel_id=- | Connected to Discord as myuser#0001 (id=123...)
2026-12-20 16:30:04 | INFO     | scheduler | block=- server_id=- channel_id=- | Discord client is ready; starting schedulers
```

Retry and failure examples:

```text
WARNING  scheduler | block=server-1 server_id=123456789012345678 channel_id=238000000000000000 | Send failed (attempt 1/4, kind=transient): Discord server-side error (HTTP 503): Service Unavailable; retrying in 1.08s
INFO     scheduler | block=server-1 server_id=123456789012345678 channel_id=238000000000000000 | Message delivered successfully after 2 attempts
WARNING  scheduler | block=server-1 server_id=123456789012345678 channel_id=238000000000000000 | Send failed (attempt 1/4, kind=rate_limit): rate limited by Discord (HTTP 429, retry_after=2.50s): You are being rate limited.; retrying in 2.50s
ERROR    scheduler | block=server-1 server_id=123456789012345678 channel_id=239000000000000000 | Permanent send failure (attempt 1/4, kind=permanent): missing permission to send in this channel: 403 Forbidden (error code: 50013): Missing Permissions
ERROR    scheduler | block=server-1 server_id=123456789012345678 channel_id=239000000000000000 | Message was not delivered to channel 239000000000000000: missing permission to send in this channel: ...
```

**Credentials:** the token is read from `DISCORD_TOKEN`, passed only to
`client.start(token, ...)`, and never logged or printed. Startup/CLI errors log generic
messages (for example `Discord rejected the token in DISCORD_TOKEN`, or the `4004` gateway
explanation) without echoing exception text that could contain the token. Third-party loggers
(`discord`, `aiohttp`, `curl_cffi`, `charset_normalizer`) are kept at `WARNING` or above.

Use `--log-level DEBUG` for extra detail (channel lookup decisions, per-wait timing, unchanged
config checks, `Channel validation finished` details).

---

## Graceful shutdown

Pressing `Ctrl+C` (or sending SIGINT/SIGTERM so that `asyncio.run` cancels the main coroutine)
triggers this sequence:

1. `run_application`'s `finally` block runs.
2. `SchedulerManager.stop()` first stops the config watcher (so no reload races with
   shutdown), then signals **all** block tasks at once.
3. Each task's waits (interval sleeps, retry backoffs, channel validation retry backoffs, the
   1–2 s pause between channels) are interrupted immediately by its stop signal. A delivery
   that is currently in flight is allowed up to `stop_timeout` (default 10 s) to finish before
   the task is cancelled.
4. Resulting tasks are awaited and their exceptions retrieved, so asyncio never prints
   "Task exception was never retrieved".
5. The Discord client task is cancelled if still running, then `close_client()` calls
   `client.close()` to close the HTTP session and release resources.
6. `main()` catches `KeyboardInterrupt`, logs `Interrupted by user (Ctrl+C); shutdown
   complete`, and exits with code `0`.

```text
INFO scheduler | block=- ... | Stopping scheduler manager (2 running server block(s))
INFO scheduler | block=- ... | Configuration watcher stopped
INFO scheduler | block=server-1 ... | Scheduler task stopped
INFO scheduler | block=server-2 ... | Scheduler task stopped
INFO scheduler | block=- ... | Scheduler manager stopped
INFO scheduler | block=- ... | Closing Discord client and releasing resources
INFO scheduler | block=- ... | Discord client closed
INFO scheduler | block=- ... | Interrupted by user (Ctrl+C); shutdown complete
```

The same cleanup runs if the Discord connection ends unexpectedly (the client's `start()`
returns): the manager is stopped, the client is closed, and the application exits cleanly.
If the client stops before it ever became ready (for example a rejected token), schedulers
are never started, the client is still closed, and the error is reported once.

---

## Command-line options and exit codes

```text
python main.py [--config PATH] [--env-file PATH] [--reload-interval SECONDS]
               [--log-level {DEBUG,INFO,WARNING,ERROR,CRITICAL}] [--check]
```

| Option | Default | Description |
| --- | --- | --- |
| `--config PATH` | `config.yaml` next to `main.py` | Configuration file to load and watch. |
| `--env-file PATH` | `.env` next to `main.py` | Environment file loaded by `python-dotenv`. Real environment variables win. |
| `--reload-interval SECONDS` | `180` | Seconds between automatic config checks. Must be between `120` and `300` (2–5 minutes); anything else exits with code `2` before loading anything. |
| `--log-level LEVEL` | `INFO` | Console log level; case-insensitive. |
| `--check` | off | Validate the configuration, print warnings/errors and exit without reading the token or connecting to Discord. |

Exit codes:

| Code | Meaning |
| --- | --- |
| `0` | Clean exit: `--check` found no errors; or a normal run stopped cleanly / was interrupted with `Ctrl+C`. |
| `1` | `--check` found invalid block(s) or no usable block; or a normal run failed because Discord rejected the token (`LoginFailure`), the gateway closed the connection (for example `4004 Authentication failed` because the token does not match `TOKEN_SOURCE`), the desktop identity could not be fetched, a network error or HTTP error escaped, or an unexpected fatal error occurred. `ConnectionClosed`, `LoginFailure`, `TokenSourceIdentityError`, and network errors are reported as clean log lines, not tracebacks. |
| `2` | Invalid command line (argparse), `--reload-interval` outside 120–300 s, configuration file error (missing/unreadable/invalid YAML/empty/no blocks), `DISCORD_TOKEN` missing in a normal run, or an invalid `TOKEN_SOURCE` value. |

In `--check` mode the exit codes are: `0` = every block valid, `1` = document is usable YAML
but at least one block is invalid (including when all blocks are invalid), `2` =
document-level/fatal error (missing/unreadable file, empty file, invalid YAML, duplicate YAML
keys, top level is not a mapping, or the top-level mapping is empty).

---

## Running the tests

The test-suite never connects to Discord or reads the real `.env`. Fake clients, guilds, and
channels simulate the Discord API, and the real `discord` exception objects are raised so
error classification and retry logic are exercised exactly as in production.

With the project virtual environment:

```powershell
.\.venv\Scripts\python.exe -m pytest
```

or with the system Python (installs `pytest` into a temporary directory and runs against the
installed official `discord.py` 2.7.1 to verify the code avoids `discord.py-self`-only APIs):

```powershell
$target = Join-Path $env:TEMP 'dps_pytest_target'
python -m pip install --quiet --target $target "pytest>=8.0"
$env:PYTHONPATH = $target
python -m pytest -q -p no:cacheprovider
```

Current result: **315 passed** with `discord.py-self 2.1.0` (`.venv` and the system Python
installation). The original 268 tests were also verified against official `discord.py 2.7.1`;
the tests in `test_token_source.py` that touch `discord.py-self`'s `Headers` class skip
themselves automatically when official `discord.py` is installed.

| Test module | Coverage |
| --- | --- |
| `tests/test_config.py` | Valid multi-block configs, every invalid key/type/range, missing keys, non-mapping blocks, duplicate names/keys, YAML errors, missing files, BOM, warnings, the repository's sample `config.yaml`. |
| `tests/test_channel_validation.py` | Cache vs. fetch lookup, `NotFound`/`Forbidden`, transient vs. permanent HTTP/network errors, guild mismatch, DM channels, missing `view_channel`/`send_messages`, member resolution fallbacks, permission evaluation errors, scheduler integration (skip warnings, validation retries, zero-usable-channel stop, unexpected errors, shutdown during validation backoff). |
| `tests/test_retry.py` | Error classification (429/RateLimited, 5xx, 4xx, Forbidden, NotFound, network, unexpected), `retry_after` from bodies/headers, exponential backoff progression and jitter bounds, retry success/exhaustion, permanent errors never retried, traceback logging, shutdown aborting backoff, cancellation propagation. |
| `tests/test_scheduler.py` | `send_on_start` true/false, repeated intervals, channel order and 1–2 s spacing, default delay, transient delivery retry, permanent failure isolation across cycles/channels/blocks, unexpected exceptions, independent blocks with different intervals, no bursting after overrun, lifecycle logs and prompt stop. |
| `tests/test_hot_reload.py` | Add/update/remove/unchanged diffing, task identity and timer preservation, invalid YAML/empty/duplicate-key rejection, all-invalid rejection, `kept_previous`, new invalid blocks skipped, stopped-task revival, file reload change detection, broken/missing file survival, automatic watcher recovery, `!reload` reply formatting. |
| `tests/test_owner_command.py` | Command matching and owner restriction, reload application and reply, ignored messages, invalid-file rejection reply, failed confirmation reply tolerance, end-to-end wiring through `run_application` (`on_message`), token never logged. |
| `tests/test_shutdown.py` | Prompt task stop during long waits, in-flight send grace period, forced cancellation after timeout, backoff and inter-channel pause interruption, manager stopping watcher and all tasks (idempotent), end-to-end `run_application` cancellation/disconnect cleanup, login failure before ready, `close_client` error tolerance. |
| `tests/test_env_cli.py` | `.env` loading and precedence, token/owner parsing and validation, `--check` exit codes, bad `--reload-interval`, missing token/no-block/missing-file failures, argument forwarding to `run_application`, `KeyboardInterrupt`/`LoginFailure`/HTTP/error exit codes, token never printed, log format and third-party logger levels, client factory. |
| `tests/test_token_source.py` | `TOKEN_SOURCE` parsing/aliases/`desktop` OS resolution and invalid values, desktop header construction (Chromium version from the desktop user agent), installed identity shared by REST/client hints/gateway, fail-closed behaviour when the identity service is down or returns incomplete data, `run_application` installing the requested identity, CLI rejection of bad values, and clean handling of gateway close `4004`/other close codes, identity errors, and network errors without tracebacks or token leaks. |

`tests/helpers.py` contains the shared fakes and exception factories; `tests/conftest.py`
restores logging state after tests that exercise `setup_logging`/`main`.

---

## Project structure

```text
.
├── main.py               # Entire application: config, retry, validation, scheduler, manager, CLI
├── config.yaml           # Your server blocks (sample values shipped; replace with your IDs)
├── .env.example          # Template for DISCORD_TOKEN, TOKEN_SOURCE and optional OWNER_ID
├── .env                  # Your secrets (create from .env.example; git-ignored)
├── .gitignore            # Ignores .env, .venv, caches, logs, editors
├── requirements.txt      # Runtime dependencies
├── requirements-dev.txt  # Runtime dependencies + pytest
├── pytest.ini            # Pytest configuration (testpaths=tests, pythonpath=.)
├── README.md             # This document
├── .venv/                # Pre-built local virtual environment (Python 3.14.7, discord.py-self 2.1.0, pytest 9.2.0)
└── tests/
    ├── __init__.py
    ├── conftest.py
    ├── helpers.py        # Fake Discord client/channel/guild, exception factories, utilities
    ├── test_config.py
    ├── test_channel_validation.py
    ├── test_retry.py
    ├── test_scheduler.py
    ├── test_hot_reload.py
    ├── test_owner_command.py
    ├── test_shutdown.py
    ├── test_env_cli.py
    └── test_token_source.py
```

`main.py` is organised into clearly separated sections: constants, logging (`ContextLogger`,
`setup_logging`), configuration model and validation, retry policy/error classification,
channel validation, message delivery with retries, `ServerScheduler`, `RunningBlock`,
`SchedulerManager` (diff-based hot reload + watcher), the owner `!reload` command, environment
helpers, `run_application`, and the CLI (`build_arg_parser`, `main`). All public functions and
classes carry type hints; the code targets Python 3.11+ and is async-first.

---

## Troubleshooting and limitations

- **"DISCORD_TOKEN is not set"** — create `.env` from `.env.example` and paste your user token
  after `DISCORD_TOKEN=`. Make sure you are running from the project directory or pass
  `--env-file`.
- **"Discord rejected the token in DISCORD_TOKEN"** — the REST login was refused: the token is
  invalid, expired, or was reset after a password change (or after a failed login from a
  different client identity). Copy a fresh token from the client selected by `TOKEN_SOURCE`.
  Never share it.
- **`ConnectionClosed: WebSocket closed with 4004 (reason: 'Authentication failed.')` / "Discord
  rejected the gateway login (WebSocket close code 4004)"** — Discord accepted the token for the
  first REST call but killed it at the gateway because the client identity did not match where
  the token came from. The rejected token is now dead, and the Discord session it came from may
  have been logged out. Fix:
  1. Set `TOKEN_SOURCE` to the client you copy the token from: `web` for Chrome, `desktop` for
     the Discord desktop app (this repository's `.env` already uses `TOKEN_SOURCE=desktop`).
  2. Sign back in to that client if it was logged out. Do **not** log out of it afterwards
     (closing a tab or the app window is fine).
  3. Copy a **fresh** token from that same client (in the Discord desktop app or Chrome, press
     `Ctrl+Shift+I` → Console, run your `getToken()` snippet, or take the raw `Authorization`
     header value from the Network tab — no `Bearer ` prefix, no quotes). Never test it with
     curl or another script first; a mismatched request can invalidate it.
  4. Replace `DISCORD_TOKEN` in `.env` and run the app. If the token came from the Discord
     desktop app, the startup log should say
     `Token source: Discord desktop app on Windows (TOKEN_SOURCE=windows)`.
- **"Cannot connect to Discord: could not obtain the ... client identity"** — the third-party
  identity service `discord.py-self` uses (`cordapi.dolfi.es`) could not be reached or returned
  incomplete data. No request with your token was sent. Check your connection and try again, or
  copy a fresh token from Chrome and set `TOKEN_SOURCE=web`.
- **`TOKEN_SOURCE must be one of ...`** — the value in `.env` is not recognised. Use `web`,
  `desktop`, `windows`, `macos`, or `linux` (aliases `chrome`, `win`, `mac`, `osx`).
- **"Invalid server block skipped"** — read the message; it names the block and every invalid
  key. Common causes: IDs quoted as strings (`server_id: "123..."`) or written as floats
  (`server_id: 123.0`), `send_on_start: yes` instead of `true`, empty `channels`, an empty
  message, or a message over 2000 characters. (`loop: 60.0` is fine because `loop` accepts
  any positive number of minutes.)
- **"Skipping inaccessible channel ..."** — check that the channel ID belongs to the same
  server as `server_id`, that the channel is a text/announcement/voice/thread channel (not a
  category), and that your account has View Channel and Send Messages there. After fixing
  permissions, use `!reload` (with `OWNER_ID` set) or restart the app, because tasks that
  stopped due to having no accessible channels are only revived on a reload/restart.
- **Scheduled message fails with "Missing Permissions" / "Missing Access"** — channel
  permissions changed after startup (or a timeout/ban/mute prevents sending). The failure is
  logged and not retried in a loop within the cycle; it is tried again next cycle. The block
  stays scheduled, and other channels/blocks continue.
- **Message content never updates after `!reload`** — the owner command requires
  `OWNER_ID` to match your user ID exactly and the message content to be exactly `!reload`.
  Automatic file watching does not depend on the command.
- **Rate limits**: Discord's per-channel and global rate limits are respected; short rate
  limits are handled inside `discord.py-self`, longer ones (`> 30 s`) are raised and handled
  by the retry logic with logging. Very aggressive `loop` values (for example a few seconds)
  across many channels may still hit rate limits; the retry logic will back off accordingly.
- **Message length**: exactly one message is sent per channel per cycle; messages must be
  1–2000 characters (Discord's limit). There is no automatic splitting or embedding.
- **Channel list changes**: channel validation happens only when a block's task starts, and
  a running task keeps sending to the channel objects resolved then. Editing a block's
  `channels` marks that block as changed, so a reload restarts that task and validates the
  new list (including newly created channels, which are fetched from the API when they are
  not in the local cache yet).
- **Reload granularity**: any change to a block's `server_id`, `channels`, `message`, `loop`,
  or `send_on_start` restarts that block's timer. To change only one block without disturbing
  others, edit only that block; untouched blocks are never restarted.
- **Config changes requiring restart**: `DISCORD_TOKEN`, `TOKEN_SOURCE`, `OWNER_ID`,
  `--reload-interval`, and code-level retry constants are read at startup only.
- **`discord.py-self` is an unofficial library** that can break when Discord changes its
  internal API. Keep the pinned major version and update deliberately. Running it against a
  normal user account carries the ToS risk described at the top.

---

## Using a bot account instead

If account termination risk is unacceptable, switch to an official bot account:

1. Create an application and bot at the
   [Discord Developer Portal](https://discord.com/developers/applications), enable the
   **Message Content** intent if you want the `!reload` command, and invite the bot to your
   servers with View Channel, Send Messages, and Read Message History permissions.
2. Replace `discord.py-self` with official `discord.py` (`pip install "discord.py>=2.4"`).
3. `create_discord_client()` already falls back to passing `intents=discord.Intents.all()`
   when the installed `discord` is official `discord.py`. For production use with a bot,
   prefer narrower intents (for example `Intents.default()` plus `message_content` if you use
   `!reload`), and put the **bot token** in `DISCORD_TOKEN`.
4. `TOKEN_SOURCE` is not needed for bot tokens (official `discord.py` has no identity-matching
   hook); it is ignored with a warning if set.

All scheduling, validation, retry, reload, logging, and shutdown behaviour is identical.
