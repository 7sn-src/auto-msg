"""Discord multi-server scheduled messaging system (user token).

Overview
--------
* ``config.yaml`` holds any number of independent server blocks.  Every block
  posts its ``message`` to all of its ``channels`` every ``loop`` minutes.
* Each block runs in its own ``asyncio`` task with its own timer and keeps
  running even if another block fails.
* Configuration is validated on startup and on every reload.  Invalid blocks
  are reported with descriptive errors and skipped; a broken reload never
  stops the application.
* Channels are validated before scheduling (exist, belong to the configured
  server, are viewable and writable).  Inaccessible channels are skipped with
  a warning.
* Transient send failures (rate limits, 5xx, network errors) are retried with
  exponential backoff; permanent errors (Forbidden, NotFound, other 4xx) are
  never retried.
* ``config.yaml`` is polled for changes (every 2-5 minutes) and only affected
  scheduling tasks are restarted.  The configured owner can also send
  ``!reload`` in Discord to force a reload.
* Ctrl+C triggers a graceful shutdown: tasks are stopped, active work is
  awaited briefly, then the Discord client is closed.

Run ``python main.py --help`` for command line options; see README.md for the
full documentation.  The Discord user token is read from ``.env`` through
``python-dotenv`` and is never logged.
"""

from __future__ import annotations

import argparse
import asyncio
import inspect
import logging
import math
import os
import random
import re
import sys
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any

import aiohttp
import discord
import yaml
from dotenv import load_dotenv

# --------------------------------------------------------------------------- #
# Constants
# --------------------------------------------------------------------------- #

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_CONFIG_PATH = BASE_DIR / "config.yaml"
DEFAULT_ENV_PATH = BASE_DIR / ".env"

LOGGER_NAME = "scheduler"
logger = logging.getLogger(LOGGER_NAME)

REQUIRED_BLOCK_KEYS: tuple[str, ...] = (
    "server_id",
    "channels",
    "message",
    "loop",
    "send_on_start",
)
MAX_MESSAGE_LENGTH = 2000
MIN_SNOWFLAKE = 1
MAX_SNOWFLAKE = (1 << 63) - 1

# Delay between two channel messages inside one delivery cycle (seconds).
DEFAULT_CHANNEL_DELAY: tuple[float, float] = (1.0, 2.0)

OWNER_RELOAD_COMMAND = "!reload"

# How long a scheduler task may take to wind down before it is cancelled.
GRACEFUL_STOP_TIMEOUT = 10.0

# Automatic configuration polling interval.  The specification requires a check
# every 2-5 minutes; the CLI enforces this range for --reload-interval.
DEFAULT_RELOAD_INTERVAL = 180.0
MIN_RELOAD_INTERVAL = 120.0
MAX_RELOAD_INTERVAL = 300.0

# Rate limits with a retry_after above this many seconds are not slept on inside
# discord.py; they raise ``discord.RateLimited`` so our own retry logic handles
# and logs them with exponential backoff.
RATE_LIMIT_HANDOFF_TIMEOUT = 30.0

# Token source / client identity.  Discord binds a user token to the kind of
# client that created it; discord.py-self 2.1.0 always presents a Chrome ("web")
# identity, which makes Discord invalidate tokens copied from the Discord
# desktop app (and reject them at the gateway with close code 4004).  Setting
# TOKEN_SOURCE lets the application present a matching identity instead.
TOKEN_SOURCE_WEB = "web"
TOKEN_SOURCE_WINDOWS = "windows"
TOKEN_SOURCE_MACOS = "macos"
TOKEN_SOURCE_LINUX = "linux"
TOKEN_SOURCE_CHOICES: tuple[str, ...] = ("web", "desktop", "windows", "macos", "linux")
TOKEN_SOURCE_ALIASES: dict[str, str] = {
    "web": TOKEN_SOURCE_WEB,
    "chrome": TOKEN_SOURCE_WEB,
    "desktop": "desktop",
    "windows": TOKEN_SOURCE_WINDOWS,
    "win": TOKEN_SOURCE_WINDOWS,
    "macos": TOKEN_SOURCE_MACOS,
    "mac": TOKEN_SOURCE_MACOS,
    "osx": TOKEN_SOURCE_MACOS,
    "linux": TOKEN_SOURCE_LINUX,
}
_DESKTOP_SOURCE_BY_PLATFORM: dict[str, str] = {
    "win32": TOKEN_SOURCE_WINDOWS,
    "darwin": TOKEN_SOURCE_MACOS,
    "linux": TOKEN_SOURCE_LINUX,
}
_TOKEN_SOURCE_API_KIND: dict[str, str] = {
    TOKEN_SOURCE_WINDOWS: "windows",
    TOKEN_SOURCE_MACOS: "mac",
    TOKEN_SOURCE_LINUX: "linux",
}
_TOKEN_SOURCE_PLATFORM: dict[str, str] = {
    TOKEN_SOURCE_WINDOWS: "Windows",
    TOKEN_SOURCE_MACOS: "macOS",
    TOKEN_SOURCE_LINUX: "Linux",
}
_TOKEN_SOURCE_LABELS: dict[str, str] = {
    TOKEN_SOURCE_WEB: "Chrome web browser",
    TOKEN_SOURCE_WINDOWS: "Discord desktop app on Windows",
    TOKEN_SOURCE_MACOS: "Discord desktop app on macOS",
    TOKEN_SOURCE_LINUX: "Discord desktop app on Linux",
}
# How long to wait for the identity service that discord.py-self itself uses.
TOKEN_SOURCE_IDENTITY_TIMEOUT = 10.0
_CHROME_MAJOR_VERSION_RE = re.compile(r"(?:Chrome|Chromium)/(\d+)")


# --------------------------------------------------------------------------- #
# Logging
# --------------------------------------------------------------------------- #

LOG_FORMAT = (
    "%(asctime)s | %(levelname)-8s | %(name)s | "
    "block=%(block)s server_id=%(server_id)s channel_id=%(channel_id)s | %(message)s"
)
LOG_DATE_FORMAT = "%Y-%m-%d %H:%M:%S"


class _ContextDefaultsFilter(logging.Filter):
    """Give every log record the context fields used by :data:`LOG_FORMAT`."""

    _DEFAULTS = {"block": "-", "server_id": "-", "channel_id": "-"}

    def filter(self, record: logging.LogRecord) -> bool:
        for name, default in self._DEFAULTS.items():
            if not hasattr(record, name):
                setattr(record, name, default)
        return True


class ContextLogger(logging.LoggerAdapter):
    """Logger adapter that attaches block/server/channel context to records."""

    def process(self, msg: Any, kwargs: Any) -> tuple[Any, Any]:
        extra = dict(self.extra or {})
        extra.update(kwargs.get("extra") or {})
        kwargs["extra"] = extra
        return msg, kwargs


def context_logger(
    *,
    block: str | None = None,
    server_id: int | None = None,
    channel_id: int | None = None,
) -> ContextLogger:
    """Return a logger whose records carry the given scheduling context."""
    return ContextLogger(
        logger,
        {
            "block": block if block else "-",
            "server_id": server_id if server_id is not None else "-",
            "channel_id": channel_id if channel_id is not None else "-",
        },
    )


def setup_logging(level: int = logging.INFO) -> None:
    """Configure console logging for the whole application."""
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(logging.Formatter(LOG_FORMAT, datefmt=LOG_DATE_FORMAT))
    handler.addFilter(_ContextDefaultsFilter())

    root = logging.getLogger()
    for existing in list(root.handlers):
        root.removeHandler(existing)
    root.addHandler(handler)
    root.setLevel(level)

    # Keep third-party loggers quiet; warnings and errors still come through.
    for noisy in ("discord", "aiohttp", "curl_cffi", "charset_normalizer"):
        logging.getLogger(noisy).setLevel(max(level, logging.WARNING))


# --------------------------------------------------------------------------- #
# Configuration model and validation
# --------------------------------------------------------------------------- #


class ConfigBlockError(ValueError):
    """Raised internally when a single server block is invalid."""


@dataclass(frozen=True, slots=True)
class ServerConfig:
    """Validated settings for one server block."""

    name: str
    server_id: int
    channels: tuple[int, ...]
    message: str
    loop_minutes: float
    send_on_start: bool

    @property
    def loop_seconds(self) -> float:
        return self.loop_minutes * 60.0


@dataclass(frozen=True, slots=True)
class BlockIssue:
    """A validation problem tied to a named server block."""

    block: str
    message: str

    def __str__(self) -> str:
        return f"{self.block}: {self.message}"


@dataclass(slots=True)
class ConfigValidationResult:
    """Outcome of parsing and validating a configuration document."""

    servers: dict[str, ServerConfig] = field(default_factory=dict)
    errors: list[BlockIssue] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    fatal_error: str | None = None
    source_text: str | None = None

    @property
    def ok(self) -> bool:
        """True when the document is usable (no fatal error, at least one valid block)."""
        return self.fatal_error is None and bool(self.servers)


class _UniqueKeyLoader(yaml.SafeLoader):
    """Safe YAML loader that rejects duplicate mapping keys.

    Plain ``yaml.safe_load`` silently overwrites duplicate keys, which would
    hide a copy/paste mistake such as two ``server-1`` blocks.
    """


def _construct_unique_mapping(
    loader: yaml.SafeLoader, node: yaml.MappingNode, deep: bool = False
) -> dict[Any, Any]:
    loader.flatten_mapping(node)
    mapping: dict[Any, Any] = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        try:
            duplicate = key in mapping
        except TypeError as exc:
            raise yaml.constructor.ConstructorError(
                "while constructing a mapping",
                node.start_mark,
                "found an unhashable key",
                key_node.start_mark,
            ) from exc
        if duplicate:
            raise yaml.constructor.ConstructorError(
                "while constructing a mapping",
                node.start_mark,
                f"found duplicate key {key!r}",
                key_node.start_mark,
            )
        mapping[key] = loader.construct_object(value_node, deep=deep)
    return mapping


_UniqueKeyLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_unique_mapping
)


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _describe_value(value: Any) -> str:
    """Short, safe description of a config value for error messages."""
    text = repr(value)
    if len(text) > 60:
        text = text[:57] + "..."
    return f"{text} of type {type(value).__name__}"


def _looks_like_digits(value: str) -> bool:
    stripped = value.strip()
    return bool(stripped) and stripped.isascii() and stripped.isdigit()


def _check_snowflake(key: str, value: Any, problems: list[str]) -> int | None:
    """Validate a Discord ID (snowflake); record a problem and return None if invalid."""
    if not _is_int(value):
        hint = " (write IDs as unquoted integers)" if isinstance(value, str) and _looks_like_digits(value) else ""
        problems.append(f"'{key}' must be an integer Discord ID, got {_describe_value(value)}{hint}")
        return None
    if not MIN_SNOWFLAKE <= value <= MAX_SNOWFLAKE:
        problems.append(f"'{key}' must be a positive 64-bit Discord ID (1..{MAX_SNOWFLAKE}), got {value}")
        return None
    return value


def _validate_block(name: str, raw: Any) -> tuple[ServerConfig, list[str]]:
    """Validate one server block and return its config plus non-fatal warnings.

    Raises:
        ConfigBlockError: if the block is invalid; the message lists every
            problem found in the block.
    """
    if not isinstance(raw, Mapping):
        raise ConfigBlockError(f"expected a mapping of settings, got {type(raw).__name__}")

    problems: list[str] = []
    warnings: list[str] = []

    for key in REQUIRED_BLOCK_KEYS:
        if key not in raw:
            problems.append(f"missing required key '{key}'")

    server_id: int | None = None
    if "server_id" in raw:
        server_id = _check_snowflake("server_id", raw["server_id"], problems)

    channels: list[int] = []
    if "channels" in raw:
        raw_channels = raw["channels"]
        if isinstance(raw_channels, (str, bytes)) or not isinstance(raw_channels, Sequence):
            problems.append(f"'channels' must be a list of channel IDs, got {_describe_value(raw_channels)}")
        elif len(raw_channels) == 0:
            problems.append("'channels' must contain at least one channel ID")
        else:
            seen: set[int] = set()
            for index, item in enumerate(raw_channels):
                channel_id = _check_snowflake(f"channels[{index}]", item, problems)
                if channel_id is None:
                    continue
                if channel_id in seen:
                    warnings.append(f"{name}: channel ID {channel_id} is listed more than once; duplicate ignored")
                    continue
                seen.add(channel_id)
                channels.append(channel_id)

    message: str | None = None
    if "message" in raw:
        raw_message = raw["message"]
        if not isinstance(raw_message, str):
            problems.append(f"'message' must be a string, got {_describe_value(raw_message)}")
        elif not raw_message.strip():
            problems.append("'message' must not be empty or whitespace-only")
        elif len(raw_message) > MAX_MESSAGE_LENGTH:
            problems.append(
                f"'message' must be at most {MAX_MESSAGE_LENGTH} characters (Discord limit), got {len(raw_message)}"
            )
        else:
            message = raw_message

    loop_minutes: float | None = None
    if "loop" in raw:
        raw_loop = raw["loop"]
        if isinstance(raw_loop, bool) or not isinstance(raw_loop, (int, float)):
            problems.append(f"'loop' must be a positive number of minutes, got {_describe_value(raw_loop)}")
        elif not math.isfinite(float(raw_loop)):
            problems.append(f"'loop' must be a finite number of minutes, got {raw_loop!r}")
        elif raw_loop <= 0:
            problems.append(f"'loop' must be greater than 0 minutes, got {raw_loop!r}")
        else:
            loop_minutes = float(raw_loop)

    send_on_start: bool | None = None
    if "send_on_start" in raw:
        raw_send_on_start = raw["send_on_start"]
        if not isinstance(raw_send_on_start, bool):
            problems.append(
                "'send_on_start' must be a boolean (true or false), "
                f"got {_describe_value(raw_send_on_start)}"
            )
        else:
            send_on_start = raw_send_on_start

    if problems:
        raise ConfigBlockError("; ".join(problems))

    # All validated values are present at this point.
    assert server_id is not None and message is not None
    assert loop_minutes is not None and send_on_start is not None

    unknown_keys = sorted(str(key) for key in raw if key not in REQUIRED_BLOCK_KEYS)
    if unknown_keys:
        warnings.append(f"{name}: ignoring unknown key(s): {', '.join(unknown_keys)}")

    return (
        ServerConfig(
            name=name,
            server_id=server_id,
            channels=tuple(channels),
            message=message,
            loop_minutes=loop_minutes,
            send_on_start=send_on_start,
        ),
        warnings,
    )


def validate_config(data: Any) -> ConfigValidationResult:
    """Validate a parsed YAML document.

    Block-level problems are collected in ``errors`` and the affected blocks
    are left out of ``servers``.  Problems that make the whole document
    unusable (empty file, wrong top-level type) are reported in ``fatal_error``.
    """
    result = ConfigValidationResult()
    if data is None:
        result.fatal_error = "configuration file is empty"
        return result
    if not isinstance(data, Mapping):
        result.fatal_error = f"top level must be a mapping of server blocks, got {type(data).__name__}"
        return result
    if not data:
        result.fatal_error = "configuration contains no server blocks"
        return result

    seen_names: set[str] = set()
    for raw_name, raw_block in data.items():
        if not isinstance(raw_name, str) or not raw_name.strip():
            result.errors.append(BlockIssue(repr(raw_name), "block names must be non-empty strings"))
            continue
        name = raw_name.strip()
        if name in seen_names:
            result.errors.append(BlockIssue(name, "duplicate block name (after trimming whitespace); block skipped"))
            continue
        seen_names.add(name)

        try:
            block, warnings = _validate_block(name, raw_block)
        except ConfigBlockError as exc:
            result.errors.append(BlockIssue(name, str(exc)))
            continue
        result.servers[name] = block
        result.warnings.extend(warnings)

    return result


def parse_config_text(text: str) -> ConfigValidationResult:
    """Parse and validate configuration YAML text."""
    if not text.strip():
        return ConfigValidationResult(fatal_error="configuration file is empty", source_text=text)
    try:
        data = yaml.load(text, Loader=_UniqueKeyLoader)  # noqa: S506 - SafeLoader subclass
    except yaml.YAMLError as exc:
        compact = " ".join(str(exc).split())
        return ConfigValidationResult(fatal_error=f"invalid YAML: {compact}", source_text=text)
    result = validate_config(data)
    result.source_text = text
    return result


def read_config_text(path: str | Path) -> str:
    """Read a configuration file (UTF-8, tolerating a byte-order mark)."""
    return Path(path).read_text(encoding="utf-8-sig")


def load_config_file(path: str | Path) -> ConfigValidationResult:
    """Read, parse and validate a configuration file."""
    config_path = Path(path)
    try:
        text = read_config_text(config_path)
    except FileNotFoundError:
        return ConfigValidationResult(fatal_error=f"configuration file not found: {config_path}")
    except OSError as exc:
        return ConfigValidationResult(fatal_error=f"cannot read configuration file {config_path}: {exc}")
    return parse_config_text(text)


def report_config_result(
    result: ConfigValidationResult,
    *,
    log: logging.Logger | logging.LoggerAdapter = logger,
) -> None:
    """Log all warnings and errors of a validation result."""
    for warning in result.warnings:
        log.warning("Configuration warning: %s", warning)
    for issue in result.errors:
        log.error("Invalid server block skipped -> %s", issue)
    if result.fatal_error is not None:
        log.error("Configuration error: %s", result.fatal_error)


# --------------------------------------------------------------------------- #
# Retry policy and error classification
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class RetryPolicy:
    """Retry/backoff settings for transient delivery failures.

    ``max_attempts`` counts the initial attempt plus retries.  Backoff for the
    n-th retry is ``base_delay * backoff_factor ** (n - 1)``, capped at
    ``max_delay``, with up to ``jitter`` (fraction) added on top.  Rate limits
    (HTTP 429 / ``discord.RateLimited``) honour Discord's ``retry_after``
    instead, capped at ``max_rate_limit_wait``.
    """

    max_attempts: int = 4
    base_delay: float = 1.0
    max_delay: float = 60.0
    backoff_factor: float = 2.0
    jitter: float = 0.25
    max_rate_limit_wait: float = 300.0

    def __post_init__(self) -> None:
        if self.max_attempts < 1:
            raise ValueError("max_attempts must be at least 1")
        if self.base_delay < 0:
            raise ValueError("base_delay must not be negative")
        if self.max_delay < 0:
            raise ValueError("max_delay must not be negative")
        if self.backoff_factor < 1:
            raise ValueError("backoff_factor must be at least 1")
        if not 0 <= self.jitter <= 1:
            raise ValueError("jitter must be between 0 and 1")
        if self.max_rate_limit_wait < 0:
            raise ValueError("max_rate_limit_wait must not be negative")


DEFAULT_RETRY_POLICY = RetryPolicy()


class ErrorKind(Enum):
    """Classification of an error raised while delivering a message."""

    RATE_LIMIT = "rate_limit"
    TRANSIENT = "transient"
    PERMANENT = "permanent"
    UNEXPECTED = "unexpected"


@dataclass(frozen=True, slots=True)
class ErrorInfo:
    kind: ErrorKind
    description: str
    retryable: bool
    retry_after: float | None = None


@dataclass(frozen=True, slots=True)
class SendResult:
    """Outcome of one delivery attempt sequence."""

    delivered: bool
    attempts: int
    error: str | None = None


def _coerce_non_negative_float(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if not math.isfinite(number):
        return None
    return max(0.0, number)


def _retry_after_from_http(exc: discord.HTTPException) -> float | None:
    """Extract ``retry_after`` from a Discord 429 response body or headers."""
    payload = getattr(exc, "json", None)
    if isinstance(payload, Mapping):
        value = _coerce_non_negative_float(payload.get("retry_after"))
        if value is not None:
            return value
    headers = getattr(getattr(exc, "response", None), "headers", None)
    if headers:
        for header in ("Retry-After", "X-RateLimit-Reset-After"):
            try:
                raw = headers.get(header)
            except Exception:  # pragma: no cover - defensive against odd header objects
                continue
            if raw is None:
                continue
            try:
                value = float(raw)
            except (TypeError, ValueError):
                continue
            if math.isfinite(value):
                return max(0.0, value)
    return None


def describe_discord_error(exc: BaseException) -> str:
    """Compact, single-line description of an exception for logs."""
    if isinstance(exc, discord.HTTPException):
        detail = getattr(exc, "text", "") or ""
        base = f"HTTP {getattr(exc, 'status', '?')}"
        return f"{base}: {detail}" if detail else base
    if isinstance(exc, discord.RateLimited):
        return f"rate limited (retry_after={getattr(exc, 'retry_after', 0.0):.2f}s)"
    return f"{type(exc).__name__}: {exc}"


def classify_send_error(exc: BaseException) -> ErrorInfo:
    """Decide whether an exception raised by ``channel.send`` is worth retrying."""
    if isinstance(exc, discord.RateLimited):
        retry_after = _coerce_non_negative_float(getattr(exc, "retry_after", None))
        if retry_after is None:
            retry_after = 0.0
        return ErrorInfo(
            ErrorKind.RATE_LIMIT,
            f"rate limited by Discord (retry_after={retry_after:.2f}s)",
            True,
            retry_after,
        )

    if isinstance(exc, discord.Forbidden):
        return ErrorInfo(ErrorKind.PERMANENT, f"missing permission to send in this channel: {exc}", False)

    if isinstance(exc, discord.NotFound):
        return ErrorInfo(ErrorKind.PERMANENT, f"channel or resource not found: {exc}", False)

    if isinstance(exc, discord.HTTPException):
        status = getattr(exc, "status", 0)
        detail = getattr(exc, "text", "") or str(exc)
        if status == 429:
            retry_after = _retry_after_from_http(exc)
            suffix = f", retry_after={retry_after:.2f}s" if retry_after is not None else ""
            return ErrorInfo(
                ErrorKind.RATE_LIMIT,
                f"rate limited by Discord (HTTP 429{suffix}): {detail}",
                True,
                retry_after,
            )
        if status >= 500 or status in (408, 425):
            return ErrorInfo(
                ErrorKind.TRANSIENT,
                f"Discord server-side error (HTTP {status}): {detail}",
                True,
            )
        # 400, 401, 403, 404, 413, ... are permanent for this message.
        return ErrorInfo(
            ErrorKind.PERMANENT,
            f"Discord rejected the request (HTTP {status}): {detail}",
            False,
        )

    if isinstance(exc, (aiohttp.ClientError, TimeoutError, OSError)):
        return ErrorInfo(ErrorKind.TRANSIENT, f"network error: {type(exc).__name__}: {exc}", True)

    return ErrorInfo(ErrorKind.UNEXPECTED, f"unexpected {type(exc).__name__}: {exc}", False)


def compute_retry_delay(
    policy: RetryPolicy,
    attempt: int,
    *,
    retry_after: float | None = None,
    rng: random.Random | None = None,
) -> float:
    """Delay (seconds) to wait before the retry that follows failed ``attempt``.

    ``attempt`` is 1-based: the first retry follows attempt 1 and waits
    ``base_delay``.  If ``retry_after`` is given (rate limits), it takes
    precedence and is capped at ``max_rate_limit_wait``.
    """
    if attempt < 1:
        raise ValueError("attempt must be at least 1")

    if retry_after is not None:
        return min(max(0.0, float(retry_after)), policy.max_rate_limit_wait)

    raw_delay = policy.base_delay * (policy.backoff_factor ** (attempt - 1))
    delay = min(raw_delay, policy.max_delay)
    chooser = rng if rng is not None else random
    if policy.jitter > 0 and delay > 0:
        delay = min(delay + chooser.uniform(0.0, delay * policy.jitter), policy.max_delay)
    return delay


async def _wait_for_stop(stop_event: asyncio.Event | None, timeout: float) -> bool:
    """Wait up to ``timeout`` seconds; return True if ``stop_event`` was set.

    All scheduler waits go through this helper so that graceful shutdown and
    task cancellation interrupt them immediately instead of sleeping out the
    remaining interval or retry backoff.
    """
    if timeout <= 0:
        return stop_event is not None and stop_event.is_set()
    if stop_event is None:
        await asyncio.sleep(timeout)
        return False
    try:
        await asyncio.wait_for(stop_event.wait(), timeout=timeout)
    except asyncio.TimeoutError:
        return False
    return True


# --------------------------------------------------------------------------- #
# Channel validation
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class ChannelCheckResult:
    """Result of validating one configured channel before scheduling."""

    channel_id: int
    channel: Any | None = None
    ok: bool = False
    reason: str = ""
    transient: bool = False


async def validate_channel(client: Any, server_id: int, channel_id: int) -> ChannelCheckResult:
    """Check that a channel exists, belongs to ``server_id`` and is writable by us.

    The channel is looked up in the client cache first and fetched from the
    API when it is not cached.  Discord and network failures are returned as a
    failed result (``transient=True`` when a retry may help) instead of raising.
    """
    channel: Any = None
    try:
        channel = client.get_channel(channel_id)
        if channel is None:
            channel = await client.fetch_channel(channel_id)
    except discord.NotFound:
        return ChannelCheckResult(channel_id, reason="channel does not exist (NotFound)")
    except discord.Forbidden:
        return ChannelCheckResult(channel_id, reason="no permission to access this channel (Forbidden)")
    except discord.RateLimited as exc:
        retry_after = _coerce_non_negative_float(getattr(exc, "retry_after", None)) or 0.0
        return ChannelCheckResult(
            channel_id,
            reason=f"rate limited while fetching channel (retry_after={retry_after:.2f}s)",
            transient=True,
        )
    except discord.HTTPException as exc:
        status = getattr(exc, "status", 0)
        transient = status == 429 or status >= 500 or status in (408, 425)
        return ChannelCheckResult(
            channel_id,
            reason=f"Discord API error while fetching channel ({describe_discord_error(exc)})",
            transient=transient,
        )
    except (aiohttp.ClientError, TimeoutError, OSError) as exc:
        return ChannelCheckResult(
            channel_id,
            reason=f"network error while fetching channel: {type(exc).__name__}: {exc}",
            transient=True,
        )

    if channel is None:
        return ChannelCheckResult(channel_id, reason="channel could not be resolved")

    # 1. The channel must belong to the configured server.
    guild = getattr(channel, "guild", None)
    if guild is None:
        return ChannelCheckResult(channel_id, reason="not a server (guild) channel")
    channel_server_id = getattr(guild, "id", None)
    if channel_server_id != server_id:
        return ChannelCheckResult(
            channel_id,
            reason=f"channel belongs to server {channel_server_id}, not configured server {server_id}",
        )

    # 2. The channel type must support sending messages (text/voice/thread).
    if not callable(getattr(channel, "send", None)):
        return ChannelCheckResult(channel_id, reason="channel type does not support sending messages")

    # 3. Resolve our own member in the server to evaluate permissions.
    me = getattr(guild, "me", None)
    user = getattr(client, "user", None)
    user_id = getattr(user, "id", None) if user is not None else None
    if me is None and user_id is not None:
        get_member = getattr(guild, "get_member", None)
        if callable(get_member):
            me = get_member(user_id)
    if me is None and user_id is not None:
        fetch_member = getattr(guild, "fetch_member", None)
        if callable(fetch_member):
            try:
                me = await fetch_member(user_id)
            except asyncio.CancelledError:
                raise
            except (discord.HTTPException, aiohttp.ClientError, TimeoutError, OSError):
                me = None
    if me is None:
        return ChannelCheckResult(
            channel_id,
            reason="could not resolve our own membership in the server to check permissions",
        )

    # 4. We need to be able to view the channel and send messages in it.
    permissions_for = getattr(channel, "permissions_for", None)
    if not callable(permissions_for):
        return ChannelCheckResult(channel_id, reason="channel type does not support permission checks")
    try:
        permissions = permissions_for(me)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        return ChannelCheckResult(
            channel_id,
            reason=f"could not evaluate channel permissions: {type(exc).__name__}: {exc}",
        )

    missing: list[str] = []
    if not getattr(permissions, "view_channel", False):
        missing.append("view_channel")
    if not getattr(permissions, "send_messages", False):
        missing.append("send_messages")
    if missing:
        return ChannelCheckResult(channel_id, reason=f"missing required permission(s): {', '.join(missing)}")

    return ChannelCheckResult(channel_id, channel=channel, ok=True)


# --------------------------------------------------------------------------- #
# Message delivery with retries
# --------------------------------------------------------------------------- #


async def send_message_with_retry(
    send: Callable[[], Awaitable[Any]],
    *,
    log: logging.Logger | logging.LoggerAdapter,
    policy: RetryPolicy = DEFAULT_RETRY_POLICY,
    stop_event: asyncio.Event | None = None,
    rng: random.Random | None = None,
) -> SendResult:
    """Deliver one message, retrying transient failures with exponential backoff.

    * Rate limits (``discord.RateLimited`` / HTTP 429) wait for Discord's
      ``retry_after`` value.
    * 5xx responses and network errors are retried with exponential backoff.
    * ``discord.Forbidden``, ``discord.NotFound`` and other 4xx responses are
      permanent and never retried.
    * Unexpected exceptions are logged with a traceback and not retried.
    * If ``stop_event`` is set while waiting to retry, the delivery is abandoned
      promptly so shutdown is not delayed.
    * ``asyncio.CancelledError`` is always propagated.
    """
    chooser: random.Random | Any = rng if rng is not None else random
    attempts = 0

    while attempts < policy.max_attempts:
        attempts += 1
        try:
            await send()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            info = classify_send_error(exc)

            if info.kind is ErrorKind.UNEXPECTED:
                log.exception(
                    "Unexpected error while sending (attempt %d/%d): %s",
                    attempts,
                    policy.max_attempts,
                    info.description,
                )
                return SendResult(False, attempts, info.description)

            if not info.retryable:
                log.error(
                    "Permanent send failure (attempt %d/%d, kind=%s): %s",
                    attempts,
                    policy.max_attempts,
                    info.kind.value,
                    info.description,
                )
                return SendResult(False, attempts, info.description)

            if attempts >= policy.max_attempts:
                log.error(
                    "Giving up after %d attempt(s) (kind=%s): %s",
                    attempts,
                    info.kind.value,
                    info.description,
                )
                return SendResult(False, attempts, info.description)

            delay = compute_retry_delay(policy, attempts, retry_after=info.retry_after, rng=chooser)
            log.warning(
                "Send failed (attempt %d/%d, kind=%s): %s; retrying in %.2fs",
                attempts,
                policy.max_attempts,
                info.kind.value,
                info.description,
                delay,
            )
            if await _wait_for_stop(stop_event, delay):
                log.info("Retry aborted because shutdown was requested")
                return SendResult(False, attempts, "shutdown requested during retry backoff")
        else:
            return SendResult(True, attempts, None)

    return SendResult(False, attempts, "retry attempts exhausted")


# --------------------------------------------------------------------------- #
# Per-server scheduler
# --------------------------------------------------------------------------- #


class ServerScheduler:
    """Independent scheduling loop for one server block.

    Lifecycle of :meth:`run`:

    1. Validate every configured channel; inaccessible channels are skipped
       with a warning, transient validation failures are retried a few times.
    2. Wait ``loop`` minutes (or zero if ``send_on_start`` is true).
    3. Send the message to every usable channel, pausing 1-2 seconds between
       channel messages.  Each send is wrapped in :func:`send_message_with_retry`.
    4. Repeat from step 2, without drifting or bursting if a cycle overran.
    """

    def __init__(
        self,
        block: ServerConfig,
        client: Any,
        *,
        retry_policy: RetryPolicy = DEFAULT_RETRY_POLICY,
        channel_delay: tuple[float, float] = DEFAULT_CHANNEL_DELAY,
        validation_attempts: int = 3,
        rng: random.Random | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        low, high = channel_delay
        if low < 0 or high < low:
            raise ValueError("channel_delay must be a (min, max) pair with 0 <= min <= max")
        self.block = block
        self.client = client
        self.retry_policy = retry_policy
        self.channel_delay = (float(low), float(high))
        self.validation_attempts = max(1, validation_attempts)
        self.rng = rng if rng is not None else random.Random()
        self._clock = clock
        self.log = context_logger(block=block.name, server_id=block.server_id)
        self._channels: list[Any] = []

    async def run(self, stop_event: asyncio.Event) -> None:
        """Run the scheduling loop until ``stop_event`` is set or the task is cancelled."""
        block = self.block
        self.log.info(
            "Scheduler task starting (interval=%.3f min, channels=%d, send_on_start=%s)",
            block.loop_minutes,
            len(block.channels),
            block.send_on_start,
        )
        interval = block.loop_seconds
        try:
            channels = await self._resolve_channels(stop_event)
            if stop_event.is_set():
                self.log.info("Shutdown requested before the first delivery; scheduler task exiting")
                return
            if not channels:
                self.log.error("No accessible channels remain for this block; scheduler task stopping")
                return

            self._channels = channels
            self.log.info(
                "Channel validation finished: %d/%d channel(s) usable",
                len(channels),
                len(block.channels),
            )

            now = self._clock()
            next_due = now if block.send_on_start else now + interval
            if not block.send_on_start:
                self.log.info("First delivery in %.3f min (send_on_start=false)", block.loop_minutes)

            while not stop_event.is_set():
                wait_seconds = next_due - self._clock()
                if wait_seconds > 0 and await _wait_for_stop(stop_event, wait_seconds):
                    break
                if stop_event.is_set():
                    break

                await self._run_cycle(stop_event)
                if stop_event.is_set():
                    break

                after = self._clock()
                next_due += interval
                if next_due <= after:
                    # The cycle took longer than the interval: skip missed slots
                    # instead of sending again immediately.
                    next_due = after + interval
                self.log.debug("Next delivery cycle in %.3f min", max(0.0, next_due - after) / 60.0)
        except asyncio.CancelledError:
            self.log.info("Scheduler task cancelled")
            raise
        finally:
            self.log.info("Scheduler task stopped")

    async def _resolve_channels(self, stop_event: asyncio.Event) -> list[Any]:
        """Validate all configured channels; return the usable ones in config order."""
        accessible: list[Any] = []
        for channel_id in self.block.channels:
            chan_log = context_logger(
                block=self.block.name,
                server_id=self.block.server_id,
                channel_id=channel_id,
            )
            result: ChannelCheckResult | None = None

            for attempt in range(1, self.validation_attempts + 1):
                try:
                    result = await validate_channel(self.client, self.block.server_id, channel_id)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # defensive: validation must never kill the whole task
                    chan_log.exception("Unexpected error while validating channel: %s", exc)
                    result = ChannelCheckResult(
                        channel_id,
                        reason=f"unexpected error: {type(exc).__name__}: {exc}",
                    )
                    break

                if result.ok or not result.transient or attempt >= self.validation_attempts:
                    break

                delay = compute_retry_delay(self.retry_policy, attempt, rng=self.rng)
                chan_log.warning(
                    "Channel validation failed (attempt %d/%d): %s; retrying in %.2fs",
                    attempt,
                    self.validation_attempts,
                    result.reason,
                    delay,
                )
                if await _wait_for_stop(stop_event, delay):
                    return accessible

            if result is not None and result.ok:
                chan_log.info("Channel is accessible and writable; validation passed")
                accessible.append(result.channel)
            elif result is not None and not stop_event.is_set():
                chan_log.warning("Skipping inaccessible channel %s: %s", channel_id, result.reason)

        return accessible

    async def _run_cycle(self, stop_event: asyncio.Event) -> None:
        """Send the block's message once to every usable channel."""
        channels = self._channels
        self.log.info("Starting delivery cycle (%d channel(s))", len(channels))
        delivered = 0

        for index, channel in enumerate(channels):
            if stop_event.is_set():
                break

            channel_id = getattr(channel, "id", None)
            chan_log = context_logger(
                block=self.block.name,
                server_id=self.block.server_id,
                channel_id=channel_id,
            )

            result = await send_message_with_retry(
                lambda target=channel: target.send(self.block.message),
                log=chan_log,
                policy=self.retry_policy,
                stop_event=stop_event,
                rng=self.rng,
            )

            if result.delivered:
                delivered += 1
                if result.attempts > 1:
                    chan_log.info("Message delivered successfully after %d attempts", result.attempts)
                else:
                    chan_log.info("Message delivered successfully")
            else:
                chan_log.error("Message was not delivered to channel %s: %s", channel_id, result.error)

            # Pause 1-2 seconds between channel messages, but not after the last one.
            if index < len(channels) - 1 and not stop_event.is_set():
                delay = self.rng.uniform(*self.channel_delay)
                chan_log.debug("Waiting %.2fs before sending to the next channel", delay)
                if await _wait_for_stop(stop_event, delay):
                    break

        self.log.info("Delivery cycle finished: %d/%d channel(s) delivered", delivered, len(channels))


# --------------------------------------------------------------------------- #
# Task handle
# --------------------------------------------------------------------------- #


class RunningBlock:
    """A running scheduler task together with the stop signal used to end it."""

    def __init__(self, scheduler: ServerScheduler) -> None:
        self.scheduler = scheduler
        self.block = scheduler.block
        self.stop_event = asyncio.Event()
        self.task: asyncio.Task[None] = asyncio.create_task(
            self._run(),
            name=f"scheduler:{self.block.name}",
        )

    @property
    def is_running(self) -> bool:
        return not self.task.done()

    async def _run(self) -> None:
        try:
            await self.scheduler.run(self.stop_event)
        except asyncio.CancelledError:
            raise
        except Exception:
            # A crash in one block must never affect the other blocks or the manager.
            self.scheduler.log.exception(
                "Scheduler task for block '%s' crashed; the task has stopped",
                self.block.name,
            )

    async def stop(self, timeout: float = GRACEFUL_STOP_TIMEOUT) -> None:
        """Stop the task cleanly.

        The stop signal interrupts waits immediately.  In-flight work gets up
        to ``timeout`` seconds to finish before the task is cancelled.
        """
        self.stop_event.set()
        if not self.task.done():
            done, _ = await asyncio.wait({self.task}, timeout=timeout)
            if not done:
                self.scheduler.log.warning(
                    "Scheduler task for block '%s' did not stop within %.1fs; cancelling it",
                    self.block.name,
                    timeout,
                )
                self.task.cancel()
        # Retrieve the result / exception so asyncio never reports it as unhandled.
        await asyncio.gather(self.task, return_exceptions=True)


# --------------------------------------------------------------------------- #
# Scheduler manager and hot reload
# --------------------------------------------------------------------------- #


@dataclass(slots=True)
class ReloadSummary:
    """What a configuration reload changed."""

    added: list[str] = field(default_factory=list)
    updated: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)
    restarted: list[str] = field(default_factory=list)
    unchanged: list[str] = field(default_factory=list)
    kept_previous: list[str] = field(default_factory=list)
    rejected: bool = False
    message: str = ""

    @property
    def changed(self) -> bool:
        """True if any scheduling task was started, stopped or restarted."""
        return bool(self.added or self.updated or self.removed or self.restarted)


class SchedulerManager:
    """Owns the per-block scheduler tasks and applies configuration changes.

    Reloads are diff-based: only blocks whose settings changed are restarted,
    added blocks are started, removed blocks are stopped, and every other task
    keeps running untouched with its existing timer.
    """

    def __init__(
        self,
        client: Any,
        *,
        config_path: str | Path,
        retry_policy: RetryPolicy = DEFAULT_RETRY_POLICY,
        channel_delay: tuple[float, float] = DEFAULT_CHANNEL_DELAY,
        validation_attempts: int = 3,
        stop_timeout: float = GRACEFUL_STOP_TIMEOUT,
        rng_factory: Callable[[], random.Random] = random.Random,
    ) -> None:
        self.client = client
        self.config_path = Path(config_path)
        self.retry_policy = retry_policy
        self.channel_delay = channel_delay
        self.validation_attempts = validation_attempts
        self.stop_timeout = stop_timeout
        self._rng_factory = rng_factory
        self.log = context_logger()
        self._blocks: dict[str, ServerConfig] = {}
        self._running: dict[str, RunningBlock] = {}
        self._lock = asyncio.Lock()
        self._last_parsed_text: str | None = None
        self._watcher_task: asyncio.Task[None] | None = None
        self._watch_stop = asyncio.Event()

    # -- read-only views (also handy for tests) ---------------------------- #

    @property
    def blocks(self) -> dict[str, ServerConfig]:
        return dict(self._blocks)

    @property
    def running_blocks(self) -> dict[str, RunningBlock]:
        return dict(self._running)

    def task_for(self, name: str) -> asyncio.Task[None] | None:
        running = self._running.get(name)
        return running.task if running is not None else None

    # -- lifecycle ---------------------------------------------------------- #

    def _spawn(self, block: ServerConfig) -> RunningBlock:
        scheduler = ServerScheduler(
            block,
            self.client,
            retry_policy=self.retry_policy,
            channel_delay=self.channel_delay,
            validation_attempts=self.validation_attempts,
            rng=self._rng_factory(),
        )
        return RunningBlock(scheduler)

    async def start(
        self,
        blocks: Mapping[str, ServerConfig],
        *,
        source_text: str | None = None,
        watch_interval: float | None = None,
    ) -> None:
        """Start one independent task per block and optionally the config file watcher."""
        async with self._lock:
            self._blocks = dict(blocks)
            self._last_parsed_text = source_text
            for name, block in self._blocks.items():
                if name not in self._running:
                    self._running[name] = self._spawn(block)
            self.log.info(
                "Scheduler manager started with %d server block(s): %s",
                len(self._blocks),
                ", ".join(self._blocks) or "none",
            )
            if watch_interval is not None:
                self._watch_stop = asyncio.Event()
                self._watcher_task = asyncio.create_task(
                    self._watch_loop(watch_interval),
                    name="config-watcher",
                )

    async def stop(self) -> None:
        """Stop the watcher and every scheduler task, waiting for them to finish."""
        if self._watcher_task is None and not self._running:
            return
        self.log.info("Stopping scheduler manager (%d running server block(s))", len(self._running))

        # Stop the watcher first so no reload can race with the shutdown.
        watcher = self._watcher_task
        self._watcher_task = None
        if watcher is not None:
            self._watch_stop.set()
            try:
                await asyncio.wait_for(watcher, timeout=self.stop_timeout)
            except asyncio.TimeoutError:
                self.log.warning(
                    "Configuration watcher did not stop within %.1fs; cancelling it",
                    self.stop_timeout,
                )
                await asyncio.gather(watcher, return_exceptions=True)
            except asyncio.CancelledError:
                watcher.cancel()
                await asyncio.gather(watcher, return_exceptions=True)
                raise

        async with self._lock:
            running = list(self._running.items())
            self._running.clear()
            self._blocks.clear()
            # Signal every task first so they all begin winding down in parallel.
            for _, running_block in running:
                running_block.stop_event.set()
            results = await asyncio.gather(
                *(running_block.stop(self.stop_timeout) for _, running_block in running),
                return_exceptions=True,
            )
            for (name, _), outcome in zip(running, results):
                if isinstance(outcome, BaseException) and not isinstance(outcome, asyncio.CancelledError):
                    self.log.error("Error while stopping scheduler task for block '%s': %r", name, outcome)

        self.log.info("Scheduler manager stopped")

    # -- automatic watcher -------------------------------------------------- #

    async def _watch_loop(self, interval: float) -> None:
        self.log.info(
            "Configuration watcher started: checking '%s' every %.1f seconds",
            self.config_path,
            interval,
        )
        try:
            while not self._watch_stop.is_set():
                if await _wait_for_stop(self._watch_stop, interval):
                    break
                try:
                    await self.reload_from_file(reason="auto-reload")
                except asyncio.CancelledError:
                    raise
                except Exception:
                    # A reload bug or a broken file must never stop the watcher.
                    self.log.exception("Unexpected error during automatic configuration reload; watcher keeps running")
        except asyncio.CancelledError:
            self.log.info("Configuration watcher cancelled")
            raise
        finally:
            self.log.info("Configuration watcher stopped")

    async def reload_from_file(
        self,
        *,
        reason: str = "auto-reload",
        force: bool = False,
    ) -> ReloadSummary | None:
        """Read ``config_path`` and apply it when its content changed.

        Returns ``None`` when the file is unchanged (and ``force`` is false).
        Unreadable files and unusable configurations return a summary with
        ``rejected=True`` and leave the running schedule untouched.
        """
        async with self._lock:
            try:
                text = read_config_text(self.config_path)
            except OSError as exc:
                problem = f"cannot read configuration file '{self.config_path}': {exc}"
                self.log.error(
                    "Configuration reload rejected (%s): %s; keeping the current configuration",
                    reason,
                    problem,
                )
                return ReloadSummary(rejected=True, message=problem)

            if not force and text == self._last_parsed_text:
                self.log.debug("Configuration file unchanged (check: %s)", reason)
                return None

            self._last_parsed_text = text
            return await self._apply_text_locked(text, reason=reason)

    async def apply_config_text(self, text: str, *, reason: str = "manual") -> ReloadSummary:
        """Validate ``text`` and apply it when usable, without touching the config file."""
        async with self._lock:
            self._last_parsed_text = text
            return await self._apply_text_locked(text, reason=reason)

    async def _apply_text_locked(self, text: str, *, reason: str) -> ReloadSummary:
        result = parse_config_text(text)

        if result.fatal_error is not None:
            problem = result.fatal_error
            self.log.error(
                "Configuration reload rejected (%s): %s; keeping %d running block(s)",
                reason,
                problem,
                len(self._running),
            )
            return ReloadSummary(rejected=True, message=problem)

        for warning in result.warnings:
            self.log.warning("Configuration warning: %s", warning)
        for issue in result.errors:
            self.log.error("Invalid server block in new configuration -> %s", issue)

        invalid_names = {issue.block for issue in result.errors}

        if not result.servers and invalid_names:
            # Every block failed validation.  The file is most likely broken, so
            # keep the previous schedule instead of silently stopping everything.
            problem = f"no valid server blocks found ({len(invalid_names)} block(s) invalid); keeping the current configuration"
            self.log.error("Configuration reload rejected (%s): %s", reason, problem)
            return ReloadSummary(
                rejected=True,
                message=problem,
                kept_previous=sorted(name for name in invalid_names if name in self._blocks),
            )

        # A block that was running before but is invalid in the new file keeps its
        # previous valid definition until the typo is fixed.  Removed blocks
        # (absent from the file) are stopped as usual.
        candidate = dict(result.servers)
        kept_previous: list[str] = []
        for invalid_name in sorted(invalid_names):
            if invalid_name in result.servers:
                continue  # duplicate-name complaint; the valid definition is used
            if invalid_name in self._blocks:
                candidate[invalid_name] = self._blocks[invalid_name]
                kept_previous.append(invalid_name)
                self.log.warning(
                    "Block '%s' is invalid in the new configuration; keeping its previous configuration until the file is fixed",
                    invalid_name,
                )

        summary = await self._apply_blocks_locked(candidate)
        summary.kept_previous = kept_previous
        self._log_reload_summary(summary, reason=reason)
        return summary

    async def _apply_blocks_locked(self, new_blocks: dict[str, ServerConfig]) -> ReloadSummary:
        summary = ReloadSummary()
        old_blocks = self._blocks
        old_names = set(old_blocks)
        new_names = set(new_blocks)

        removed = sorted(old_names - new_names)
        updated = sorted(name for name in old_names & new_names if old_blocks[name] != new_blocks[name])
        added = sorted(new_names - old_names)
        same = sorted(name for name in old_names & new_names if old_blocks[name] == new_blocks[name])

        # Stop tasks that are going away or being replaced before starting new ones.
        for name in removed + updated:
            running = self._running.pop(name, None)
            if running is not None:
                action = "removed from configuration" if name in removed else "configuration changed"
                self.log.info("Stopping scheduler task for block '%s' (%s)", name, action)
                await running.stop(self.stop_timeout)

        for name in removed:
            self._blocks.pop(name, None)
            summary.removed.append(name)

        for name in updated:
            self._blocks[name] = new_blocks[name]
            self._running[name] = self._spawn(new_blocks[name])
            summary.updated.append(name)
            self.log.info("Restarted scheduler task for block '%s' with its new configuration", name)

        for name in added:
            self._blocks[name] = new_blocks[name]
            self._running[name] = self._spawn(new_blocks[name])
            summary.added.append(name)
            self.log.info("Started scheduler task for new block '%s'", name)

        for name in same:
            running = self._running.get(name)
            if running is not None and running.is_running:
                summary.unchanged.append(name)
            else:
                # The task had already finished (for example because it had no
                # usable channels).  Give it another chance on this reload.
                self._running[name] = self._spawn(new_blocks[name])
                summary.restarted.append(name)
                self.log.info("Restarted stopped scheduler task for unchanged block '%s'", name)

        return summary

    def _log_reload_summary(self, summary: ReloadSummary, *, reason: str) -> None:
        def names(items: Sequence[str]) -> str:
            return ",".join(items) if items else "-"

        if summary.changed:
            self.log.info(
                "Configuration reload applied (%s): added=[%s] updated=[%s] removed=[%s] restarted=[%s] unchanged=[%d] kept_previous=[%s]",
                reason,
                names(summary.added),
                names(summary.updated),
                names(summary.removed),
                names(summary.restarted),
                len(summary.unchanged),
                names(summary.kept_previous),
            )
        else:
            self.log.info(
                "Configuration reload checked (%s): no scheduling changes (unchanged=%d, kept_previous=[%s])",
                reason,
                len(summary.unchanged),
                names(summary.kept_previous),
            )


def format_reload_reply(summary: ReloadSummary | None) -> str:
    """Short human-readable result used for the owner-only ``!reload`` command."""
    if summary is None:
        return "Reload: no changes."
    if summary.rejected:
        return f"Reload rejected (current schedule kept): {summary.message}"
    if not summary.changed:
        text = "Reload: no scheduling changes."
        if summary.kept_previous:
            text += f" Invalid block(s) kept at previous configuration: {', '.join(summary.kept_previous)}."
        return text

    parts: list[str] = []
    if summary.added:
        parts.append(f"added: {', '.join(summary.added)}")
    if summary.updated:
        parts.append(f"updated: {', '.join(summary.updated)}")
    if summary.removed:
        parts.append(f"removed: {', '.join(summary.removed)}")
    if summary.restarted:
        parts.append(f"restarted: {', '.join(summary.restarted)}")
    text = "Reload applied -> " + "; ".join(parts)
    if summary.kept_previous:
        text += f" (invalid, kept previous: {', '.join(summary.kept_previous)})"
    return text


# --------------------------------------------------------------------------- #
# Owner-only !reload command
# --------------------------------------------------------------------------- #


def is_owner_reload_command(message: Any, owner_id: int | None) -> bool:
    """True only for an exact ``!reload`` message sent by the configured owner."""
    if owner_id is None or isinstance(owner_id, bool) or owner_id < MIN_SNOWFLAKE:
        return False
    author = getattr(message, "author", None)
    if author is None or getattr(author, "id", None) != owner_id:
        return False
    content = getattr(message, "content", None)
    return isinstance(content, str) and content.strip() == OWNER_RELOAD_COMMAND


async def handle_owner_reload_command(
    manager: SchedulerManager,
    message: Any,
    *,
    owner_id: int | None,
) -> None:
    """Reload the configuration when the owner sends ``!reload``; ignore all other messages."""
    if not is_owner_reload_command(message, owner_id):
        return

    log = context_logger()
    log.info("Owner reload command received (message_id=%s)", getattr(message, "id", "?"))
    try:
        summary = await manager.reload_from_file(reason="command", force=True)
    except asyncio.CancelledError:
        raise
    except Exception:
        log.exception("Unexpected error while reloading configuration for the owner command")
        summary = ReloadSummary(rejected=True, message="unexpected internal error; see logs")

    reply = format_reload_reply(summary)
    log.info("Owner reload command result: %s", reply)

    channel = getattr(message, "channel", None)
    send = getattr(channel, "send", None)
    if callable(send):
        try:
            await send(reply)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning("Could not deliver the reload confirmation message: %s", describe_discord_error(exc))


# --------------------------------------------------------------------------- #
# Environment / credentials
# --------------------------------------------------------------------------- #


def load_environment(env_path: str | Path = DEFAULT_ENV_PATH) -> None:
    """Load ``.env`` through python-dotenv (existing environment variables win)."""
    load_dotenv(dotenv_path=str(env_path), override=False)


def get_discord_token() -> str | None:
    """Return the user token from ``DISCORD_TOKEN`` or ``None`` when unset/blank."""
    raw = os.getenv("DISCORD_TOKEN")
    if raw is None:
        return None
    token = raw.strip()
    return token or None


def parse_owner_id(raw: str | None) -> int | None:
    """Parse ``OWNER_ID``; log a warning and return None when it is malformed."""
    if raw is None:
        return None
    value = raw.strip()
    if not value:
        return None
    if not (value.isascii() and value.isdigit()):
        logger.warning(
            "OWNER_ID is not a valid Discord user ID (expected a positive integer); the %s command is disabled",
            OWNER_RELOAD_COMMAND,
        )
        return None
    owner_id = int(value)
    if not MIN_SNOWFLAKE <= owner_id <= MAX_SNOWFLAKE:
        logger.warning(
            "OWNER_ID is outside the valid Discord ID range; the %s command is disabled",
            OWNER_RELOAD_COMMAND,
        )
        return None
    return owner_id


def get_owner_id() -> int | None:
    return parse_owner_id(os.getenv("OWNER_ID"))


# --------------------------------------------------------------------------- #
# Token source / client identity
# --------------------------------------------------------------------------- #


class TokenSourceIdentityError(RuntimeError):
    """The Discord client identity required by ``TOKEN_SOURCE`` is unavailable."""


def parse_token_source(raw: str | None, *, platform: str | None = None) -> str:
    """Resolve ``TOKEN_SOURCE`` to ``web``, ``windows``, ``macos`` or ``linux``.

    Unset or blank means ``web`` (the Chrome identity used by discord.py-self by
    default).  ``desktop`` resolves to the Discord desktop app for the current
    operating system.  Raises :class:`ValueError` with a user-facing message for
    unknown values.
    """
    if raw is None or not raw.strip():
        return TOKEN_SOURCE_WEB
    key = raw.strip().lower()
    resolved = TOKEN_SOURCE_ALIASES.get(key)
    if resolved is None:
        allowed = ", ".join(TOKEN_SOURCE_CHOICES)
        raise ValueError(
            f"TOKEN_SOURCE must be one of {allowed} (got {raw.strip()!r}); use 'web' for a token copied "
            "from the Chrome browser or 'desktop' for a token copied from the Discord desktop app"
        )
    if resolved == "desktop":
        current_platform = sys.platform if platform is None else platform
        resolved = _DESKTOP_SOURCE_BY_PLATFORM.get(current_platform, TOKEN_SOURCE_WINDOWS)
    return resolved


def get_token_source() -> str:
    """Return the canonical token source configured via ``TOKEN_SOURCE``."""
    return parse_token_source(os.getenv("TOKEN_SOURCE"))


def token_source_label(token_source: str) -> str:
    """Human-readable description of a canonical token source for logs."""
    return f"{_TOKEN_SOURCE_LABELS.get(token_source, token_source)} (TOKEN_SOURCE={token_source})"


def _build_token_source_headers(
    headers_cls: type,
    properties: Any,
    extra_gateway_properties: Any,
    encoded_super_properties: str,
    *,
    platform: str,
) -> Any:
    """Build a discord.py-self ``Headers`` instance from desktop client properties."""
    if not isinstance(properties, Mapping) or not properties.get("browser_user_agent"):
        raise ValueError("the identity service did not return browser_user_agent")
    match = _CHROME_MAJOR_VERSION_RE.search(str(properties["browser_user_agent"]))
    if match is None:
        raise ValueError("could not determine the Chromium version from the desktop user agent")
    extras = extra_gateway_properties if isinstance(extra_gateway_properties, Mapping) else {}
    return headers_cls(
        platform=platform,
        major_version=int(match.group(1)),
        super_properties=dict(properties),
        encoded_super_properties=encoded_super_properties,
        extra_gateway_properties=dict(extras),
    )


def _desktop_headers_class(headers_cls: type) -> type:
    """Subclass ``Headers`` so a desktop identity does not claim Google Chrome in its client hints."""

    class _DesktopHeaders(headers_cls):  # type: ignore[misc, valid-type]
        @property
        def client_hints(self) -> dict[str, str]:
            brands = self.generate_brand_version_list(brand=None)
            return {
                "Sec-CH-UA": ", ".join(f'"{brand}";v="{version}"' for brand, version in brands),
                "Sec-CH-UA-Mobile": "?0",
                "Sec-CH-UA-Platform": f'"{self.platform}"',
            }

    return _DesktopHeaders


def install_token_source_identity(token_source: str) -> bool:
    """Make discord.py-self present the client identity that matches ``TOKEN_SOURCE``.

    ``web`` keeps the library's built-in Chrome-on-Windows identity and does
    nothing.  Desktop sources replace ``discord.utils.Headers.default`` with a
    version that fetches the desktop identity (``browser: "Discord Client"``,
    desktop user agent, ``client_version``, ...) from the same property service
    the library uses for ``web``.  The resulting headers are shared by REST
    requests, ``X-Super-Properties`` and the gateway IDENTIFY payload.

    Returns ``True`` when the desktop override was installed.  If the installed
    ``discord`` library has no ``Headers`` class (official ``discord.py`` used
    with a bot account), nothing is patched and ``False`` is returned.
    """
    if token_source == TOKEN_SOURCE_WEB:
        return False

    try:
        from discord import utils as discord_utils

        headers_cls = discord_utils.Headers
    except (ImportError, AttributeError):
        logger.warning(
            "TOKEN_SOURCE=%s only applies to discord.py-self user tokens; "
            "the installed Discord library manages its own client identity",
            token_source,
        )
        return False

    api_kind = _TOKEN_SOURCE_API_KIND[token_source]
    platform = _TOKEN_SOURCE_PLATFORM[token_source]
    desktop_headers_cls = _desktop_headers_class(headers_cls)

    async def default(cls: Any, session: Any, proxy: Any = None, proxy_auth: Any = None) -> Any:
        try:
            properties, extra_gateway_properties, encoded = await asyncio.wait_for(
                cls.get_api_properties(session, api_kind, proxy=proxy, proxy_auth=proxy_auth),
                timeout=TOKEN_SOURCE_IDENTITY_TIMEOUT,
            )
            return _build_token_source_headers(
                desktop_headers_cls,
                properties,
                extra_gateway_properties,
                encoded,
                platform=platform,
            )
        except asyncio.CancelledError:
            raise
        except TokenSourceIdentityError:
            raise
        except Exception as exc:
            # Never fall back to the Chrome identity here: presenting the wrong
            # identity can invalidate a desktop token.
            raise TokenSourceIdentityError(
                f"could not obtain the {token_source} client identity required for TOKEN_SOURCE={token_source}: "
                f"{type(exc).__name__}: {exc}"
            ) from exc

    headers_cls.default = classmethod(default)
    return True


# --------------------------------------------------------------------------- #
# Application orchestration
# --------------------------------------------------------------------------- #


def create_discord_client() -> Any:
    """Create the Discord client used by the application.

    The project depends on ``discord.py-self`` (imported as ``discord``), which
    authenticates with a user token, unlike the official bot-only discord.py.
    Rate limits up to ``RATE_LIMIT_HANDOFF_TIMEOUT`` seconds are handled inside
    the library; longer ones raise ``discord.RateLimited`` so that our retry
    logic backs off and logs them explicitly.
    """
    try:
        return discord.Client(max_ratelimit_timeout=RATE_LIMIT_HANDOFF_TIMEOUT)
    except TypeError:
        # Official discord.py (bot accounts only) additionally requires explicit
        # gateway intents; discord.py-self does not use or accept that concept.
        return discord.Client(
            intents=discord.Intents.all(),  # type: ignore[attr-defined]
            max_ratelimit_timeout=RATE_LIMIT_HANDOFF_TIMEOUT,
        )


async def close_client(client: Any) -> None:
    """Close the Discord client and release its network resources."""
    close = getattr(client, "close", None)
    if not callable(close):
        logger.info("Discord client closed")
        return
    logger.info("Closing Discord client and releasing resources")
    try:
        result = close()
        if inspect.isawaitable(result):
            await result
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.warning("Error while closing the Discord client: %s", describe_discord_error(exc))
    else:
        logger.info("Discord client closed")


async def run_application(
    blocks: Mapping[str, ServerConfig],
    token: str,
    *,
    config_path: str | Path,
    source_text: str | None = None,
    owner_id: int | None = None,
    reload_interval: float | None = DEFAULT_RELOAD_INTERVAL,
    retry_policy: RetryPolicy = DEFAULT_RETRY_POLICY,
    channel_delay: tuple[float, float] = DEFAULT_CHANNEL_DELAY,
    token_source: str = TOKEN_SOURCE_WEB,
    client_factory: Callable[[], Any] | None = None,
) -> None:
    """Connect to Discord, run the schedulers and clean up on exit.

    The schedulers are started only after the client is ready.  Cancelling this
    coroutine (as ``asyncio.run`` does on Ctrl+C) or the client disconnecting
    triggers a graceful shutdown: the manager stops the watcher and every
    scheduler task first, then the Discord client is closed.

    ``token_source`` selects the Discord client identity presented to Discord
    (see :func:`install_token_source_identity`).  ``client_factory`` is an
    injection point for tests; production code uses :func:`create_discord_client`.
    """
    install_token_source_identity(token_source)
    client = client_factory() if client_factory is not None else create_discord_client()
    manager = SchedulerManager(
        client,
        config_path=config_path,
        retry_policy=retry_policy,
        channel_delay=channel_delay,
    )
    ready = asyncio.Event()

    @client.event
    async def on_ready() -> None:
        user = getattr(client, "user", None)
        logger.info("Connected to Discord as %s (id=%s)", user, getattr(user, "id", "?"))
        ready.set()

    @client.event
    async def on_message(message: Any) -> None:
        await handle_owner_reload_command(manager, message, owner_id=owner_id)

    start_task: asyncio.Task[Any] = asyncio.create_task(
        client.start(token, reconnect=True),
        name="discord-client",
    )
    ready_task: asyncio.Task[Any] = asyncio.create_task(ready.wait(), name="discord-ready")

    try:
        done, _ = await asyncio.wait({start_task, ready_task}, return_when=asyncio.FIRST_COMPLETED)
        if ready_task not in done:
            # The client stopped before it ever became ready (for example a bad token).
            if start_task.cancelled():
                return
            exc = start_task.exception()
            if exc is not None:
                raise exc
            logger.warning("Discord client stopped before it became ready")
            return

        logger.info("Discord client is ready; starting schedulers")
        await manager.start(blocks, source_text=source_text, watch_interval=reload_interval)
        await start_task
    finally:
        if not ready_task.done():
            ready_task.cancel()
        await asyncio.gather(ready_task, return_exceptions=True)
        try:
            await manager.stop()
        finally:
            if not start_task.done():
                start_task.cancel()
            results = await asyncio.gather(start_task, return_exceptions=True)
            for outcome in results:
                if isinstance(outcome, BaseException) and not isinstance(outcome, asyncio.CancelledError):
                    logger.debug("Discord client task ended with: %r", outcome)
            await close_client(client)


# --------------------------------------------------------------------------- #
# Command line interface
# --------------------------------------------------------------------------- #


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="main.py",
        description="Discord multi-server scheduled messaging system (user token).",
    )
    parser.add_argument(
        "--config",
        default=str(DEFAULT_CONFIG_PATH),
        help="path to config.yaml (default: %(default)s)",
    )
    parser.add_argument(
        "--env-file",
        default=str(DEFAULT_ENV_PATH),
        help="path to the .env file (default: %(default)s)",
    )
    parser.add_argument(
        "--reload-interval",
        type=float,
        default=DEFAULT_RELOAD_INTERVAL,
        metavar="SECONDS",
        help="seconds between automatic config checks, must be 120-300 (default: %(default)s)",
    )
    parser.add_argument(
        "--log-level",
        default="INFO",
        type=str.upper,
        choices=["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"],
        help="logging level (default: %(default)s)",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="validate the configuration, print the result and exit without connecting to Discord",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Application entry point; returns the process exit code."""
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    setup_logging(getattr(logging, args.log_level))
    load_environment(args.env_file)

    if not MIN_RELOAD_INTERVAL <= args.reload_interval <= MAX_RELOAD_INTERVAL:
        logger.error(
            "--reload-interval must be between %.0f and %.0f seconds (got %s); "
            "config.yaml has to be checked every 2-5 minutes",
            MIN_RELOAD_INTERVAL,
            MAX_RELOAD_INTERVAL,
            args.reload_interval,
        )
        return 2

    config_path = Path(args.config)
    result = load_config_file(config_path)
    report_config_result(result)

    if result.fatal_error is not None:
        logger.error("Cannot use configuration file '%s'; exiting", config_path)
        return 2

    if args.check:
        if result.ok and not result.errors:
            logger.info("Configuration OK: %d valid server block(s)", len(result.servers))
            return 0
        if result.ok:
            logger.warning(
                "Configuration partially valid: %d valid block(s), %d invalid block(s) would be skipped (see errors above)",
                len(result.servers),
                len(result.errors),
            )
            return 1
        logger.error("Configuration invalid: no usable server blocks")
        return 1

    if not result.servers:
        logger.error(
            "No valid server blocks in '%s'; nothing to schedule. Fix the errors above and restart.",
            config_path,
        )
        return 2

    token = get_discord_token()
    if token is None:
        logger.error("DISCORD_TOKEN is not set. Copy .env.example to .env and add your Discord user token.")
        return 2

    try:
        token_source = get_token_source()
    except ValueError as exc:
        logger.error("%s", exc)
        return 2
    logger.info("Token source: %s", token_source_label(token_source))

    owner_id = get_owner_id()
    if owner_id is None:
        logger.info("OWNER_ID is not configured; the %s owner command is disabled", OWNER_RELOAD_COMMAND)
    else:
        logger.info("Owner command %s is enabled for user ID %s", OWNER_RELOAD_COMMAND, owner_id)

    logger.info(
        "Loaded %d valid server block(s) from '%s' (%d invalid block(s) skipped)",
        len(result.servers),
        config_path,
        len(result.errors),
    )

    try:
        asyncio.run(
            run_application(
                result.servers,
                token,
                config_path=config_path,
                source_text=result.source_text,
                owner_id=owner_id,
                reload_interval=args.reload_interval,
                token_source=token_source,
            )
        )
    except KeyboardInterrupt:
        logger.info("Interrupted by user (Ctrl+C); shutdown complete")
        return 0
    except TokenSourceIdentityError as exc:
        logger.error(
            "Cannot connect to Discord: %s. No request containing your token was sent; check your "
            "internet connection and try again",
            exc,
        )
        return 1
    except discord.LoginFailure:
        logger.error(
            "Discord rejected the token in DISCORD_TOKEN. Check that it is a valid, non-expired user token "
            "copied from the client selected by %s.",
            token_source_label(token_source),
        )
        return 1
    except discord.ConnectionClosed as exc:
        code = getattr(exc, "code", None)
        if code == 4004:
            logger.error(
                "Discord rejected the gateway login (WebSocket close code 4004: Authentication failed). "
                "The token in DISCORD_TOKEN is invalid, expired, or was copied from a different client than "
                "the configured token source: %s. Discord binds a user token to the client that created it, "
                "so copy a fresh token from that same client and try again; a mismatched login attempt "
                "usually invalidates the token.",
                token_source_label(token_source),
            )
        else:
            logger.error(
                "Discord closed the gateway connection (close code %s, reason %r)",
                code,
                getattr(exc, "reason", None),
            )
        return 1
    except discord.HTTPException as exc:
        logger.error("Discord API error: %s", describe_discord_error(exc))
        return 1
    except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
        logger.error("Network error while connecting to Discord: %s", describe_discord_error(exc))
        return 1
    except Exception:
        logger.exception("Fatal unexpected error; application stopped")
        return 1

    logger.info("Application stopped cleanly")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
