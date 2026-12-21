"""Shared fakes and helpers for the test-suite.

No test ever connects to Discord: fake clients, guilds and channels model the
small part of the ``discord`` API that the application relies on, and raise
real ``discord`` exception objects so that error handling is exercised exactly
as it would be in production.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import os
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import discord

from main import RetryPolicy, ServerConfig

# Retry policy with tiny delays so retry tests run instantly.
FAST_RETRY = RetryPolicy(
    max_attempts=3,
    base_delay=0.01,
    max_delay=0.05,
    jitter=0.0,
    max_rate_limit_wait=0.05,
)


# --------------------------------------------------------------------------- #
# Discord exception factories
# --------------------------------------------------------------------------- #


def make_response(status: int, reason: str = "", headers: dict[str, str] | None = None) -> Any:
    return SimpleNamespace(status=status, reason=reason, headers=headers or {})


def make_not_found(message: str = "Unknown Channel") -> discord.NotFound:
    return discord.NotFound(make_response(404, "Not Found"), {"message": message, "code": 10003})


def make_forbidden(message: str = "Missing Access") -> discord.Forbidden:
    return discord.Forbidden(make_response(403, "Forbidden"), {"message": message, "code": 50001})


_REASONS = {
    400: "Bad Request",
    401: "Unauthorized",
    404: "Not Found",
    408: "Request Timeout",
    429: "Too Many Requests",
    500: "Internal Server Error",
    502: "Bad Gateway",
    503: "Service Unavailable",
}


def make_http_error(
    status: int,
    message: str = "Server error",
    *,
    payload: Any = None,
    headers: dict[str, str] | None = None,
) -> discord.HTTPException:
    """Build a real ``discord.HTTPException`` (not Forbidden/NotFound) with the given status."""
    reason = _REASONS.get(status, "Error")
    if payload is None:
        payload = {"message": message, "code": 0}
    exc = discord.HTTPException(make_response(status, reason, headers), payload)
    # discord.py-self keeps the raw JSON payload on ``exc.json``; official
    # discord.py does not, so expose it ourselves to keep the fakes equivalent.
    if isinstance(payload, dict) and not isinstance(getattr(exc, "json", None), dict):
        exc.json = payload  # type: ignore[attr-defined]
    return exc


def make_rate_limited(retry_after: float) -> discord.RateLimited:
    return discord.RateLimited(retry_after)


# --------------------------------------------------------------------------- #
# Fakes for channel validation and scheduling
# --------------------------------------------------------------------------- #


class FakeUser:
    def __init__(self, user_id: int = 1000, name: str = "tester") -> None:
        self.id = user_id
        self.name = name

    def __str__(self) -> str:
        return f"{self.name}#0001"


class FakeMember:
    def __init__(self, member_id: int) -> None:
        self.id = member_id


class FakePermissions:
    def __init__(self, *, view_channel: bool = True, send_messages: bool = True) -> None:
        self.view_channel = view_channel
        self.send_messages = send_messages


class FakeGuild:
    def __init__(
        self,
        guild_id: int,
        *,
        me: Any = "auto",
        members: Sequence[Any] | None = None,
        fetch_member_result: Any = None,
    ) -> None:
        self.id = guild_id
        self._fetch_member_result = fetch_member_result
        self._members: dict[int, Any] = {member.id: member for member in (members or [])}
        if me == "auto":
            me = FakeMember(1000)
        self.me = me
        if me is not None:
            self._members.setdefault(me.id, me)

    def get_member(self, user_id: int) -> Any:
        return self._members.get(user_id)

    async def fetch_member(self, user_id: int) -> Any:
        result = self._fetch_member_result
        if result is None:
            result = self._members.get(user_id)
            if result is None:
                raise make_not_found("Unknown Member")
        if isinstance(result, BaseException):
            raise result
        return result


class FakeChannel:
    """Duck-typed text channel.

    ``send_impl(channel, content)`` may return ``None``, raise, return an
    exception instance (which is raised) or return an awaitable.
    """

    def __init__(
        self,
        channel_id: int,
        guild: Any,
        *,
        permissions: FakePermissions | None = None,
        send_impl: Callable[[Any, str], Any] | None = None,
        sendable: bool = True,
    ) -> None:
        self.id = channel_id
        self.guild = guild
        self._permissions = permissions if permissions is not None else FakePermissions()
        self._send_impl = send_impl
        self.sent: list[str] = []
        self.send_calls = 0
        self.send_times: list[float] = []
        self.send_started = asyncio.Event()
        if not sendable:
            # Emulate a channel type without send() (for example a category).
            self.send = None  # type: ignore[assignment]

    def permissions_for(self, member: Any) -> FakePermissions:
        return self._permissions

    async def send(self, content: str, **kwargs: Any) -> Any:
        self.send_calls += 1
        self.send_started.set()
        if self._send_impl is not None:
            result = self._send_impl(self, content)
            if inspect.isawaitable(result):
                result = await result
            if isinstance(result, BaseException):
                raise result
        self.sent.append(content)
        self.send_times.append(time.monotonic())
        return SimpleNamespace(id=len(self.sent), content=content)


class FakeClient:
    """Duck-typed stand-in for ``discord.Client`` used by validators/schedulers."""

    def __init__(
        self,
        channels: dict[int, Any] | None = None,
        *,
        user_id: int = 1000,
        fetch_results: dict[int, Any] | None = None,
    ) -> None:
        self.user = FakeUser(user_id)
        self.channels: dict[int, Any] = dict(channels or {})
        self.fetch_results: dict[int, Any] = dict(fetch_results or {})
        self.get_channel_calls: list[int] = []
        self.fetch_channel_calls: list[int] = []

    def get_channel(self, channel_id: int) -> Any:
        self.get_channel_calls.append(channel_id)
        return self.channels.get(channel_id)

    async def fetch_channel(self, channel_id: int) -> Any:
        self.fetch_channel_calls.append(channel_id)
        if channel_id in self.fetch_results:
            result = self.fetch_results[channel_id]
            if callable(result) and not isinstance(result, BaseException):
                result = result(channel_id)
            if inspect.isawaitable(result):
                result = await result
            if isinstance(result, BaseException):
                raise result
            return result
        if channel_id in self.channels:
            return self.channels[channel_id]
        raise make_not_found()


class FakeDiscordClient:
    """Fake of the part of ``discord.Client`` used by ``run_application``."""

    def __init__(
        self,
        channels: dict[int, Any] | None = None,
        *,
        user_id: int = 555,
        fail_with: BaseException | None = None,
        auto_ready: bool = True,
    ) -> None:
        self.user = FakeUser(user_id, "app-user")
        self.channels: dict[int, Any] = dict(channels or {})
        self.fail_with = fail_with
        self.auto_ready = auto_ready
        self.handlers: dict[str, Any] = {}
        self.start_calls: list[tuple[str, bool]] = []
        self.close_count = 0
        self._stop_requested = asyncio.Event()

    def event(self, coro: Any) -> Any:
        self.handlers[coro.__name__] = coro
        return coro

    def get_channel(self, channel_id: int) -> Any:
        return self.channels.get(channel_id)

    async def fetch_channel(self, channel_id: int) -> Any:
        channel = self.channels.get(channel_id)
        if channel is None:
            raise make_not_found()
        return channel

    async def start(self, token: str, *, reconnect: bool = True) -> None:
        self.start_calls.append((token, reconnect))
        if self.fail_with is not None:
            raise self.fail_with
        if self.auto_ready:
            on_ready = self.handlers.get("on_ready")
            if on_ready is not None:
                await on_ready()
        await self._stop_requested.wait()

    async def close(self) -> None:
        self.close_count += 1
        self._stop_requested.set()


# --------------------------------------------------------------------------- #
# Builders and small utilities
# --------------------------------------------------------------------------- #


def make_block(
    name: str = "server-1",
    *,
    server_id: int = 111,
    channels: Sequence[int] = (1001,),
    message: str = "hello",
    loop: float = 1.0,
    send_on_start: bool = True,
) -> ServerConfig:
    return ServerConfig(
        name=name,
        server_id=server_id,
        channels=tuple(channels),
        message=message,
        loop_minutes=float(loop),
        send_on_start=send_on_start,
    )


def make_world(
    server_id: int = 111,
    channel_ids: Sequence[int] = (1001, 1002),
    *,
    user_id: int = 1000,
    permissions: FakePermissions | None = None,
    send_impl_map: dict[int, Callable[[Any, str], Any]] | None = None,
) -> tuple[FakeClient, dict[int, FakeChannel]]:
    """Create a fake client with one guild and accessible channels."""
    guild = FakeGuild(server_id, me=FakeMember(user_id))
    channels: dict[int, FakeChannel] = {}
    for channel_id in channel_ids:
        channels[channel_id] = FakeChannel(
            channel_id,
            guild,
            permissions=permissions,
            send_impl=(send_impl_map or {}).get(channel_id),
        )
    client = FakeClient(channels, user_id=user_id)
    return client, channels


def block_yaml(
    name: str,
    *,
    server_id: int = 111,
    channels: Sequence[int] = (1001,),
    message: str = "hello",
    loop: float = 60,
    send_on_start: bool = True,
) -> str:
    channel_lines = "\n".join(f"    - {channel_id}" for channel_id in channels)
    return (
        f"{name}:\n"
        f"  server_id: {server_id}\n"
        f"  channels:\n{channel_lines}\n"
        f"  message: {message!r}\n"
        f"  loop: {loop}\n"
        f"  send_on_start: {'true' if send_on_start else 'false'}\n"
    )


def write_config(path: Any, text: str) -> None:
    """Atomically replace the file at ``path`` with ``text``.

    Writing to a temporary file and renaming prevents the watcher from ever
    reading a half-written configuration.
    """
    target = Path(path)
    tmp = target.with_name(target.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, target)


async def wait_until(
    predicate: Callable[[], bool],
    *,
    timeout: float = 3.0,
    interval: float = 0.01,
    description: str = "condition",
) -> None:
    """Poll ``predicate`` until it is true or raise AssertionError after ``timeout``."""
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError(f"{description} was not met within {timeout:.2f}s")
        await asyncio.sleep(interval)


def log_records(
    caplog: Any,
    *,
    contains: str = "",
    level: int | None = None,
    block: str | None = None,
    server_id: int | None = None,
    channel_id: int | None = None,
) -> list[logging.LogRecord]:
    """Filter captured log records by message text and scheduling context."""
    matches: list[logging.LogRecord] = []
    for record in caplog.records:
        if level is not None and record.levelno != level:
            continue
        if contains and contains not in record.getMessage():
            continue
        if block is not None and getattr(record, "block", None) != block:
            continue
        if server_id is not None and getattr(record, "server_id", None) != server_id:
            continue
        if channel_id is not None and getattr(record, "channel_id", None) != channel_id:
            continue
        matches.append(record)
    return matches


def scheduler_tasks() -> list[asyncio.Task[Any]]:
    """All currently alive scheduler / watcher tasks in the running loop."""
    return [
        task
        for task in asyncio.all_tasks()
        if task.get_name().startswith(("scheduler:", "config-watcher"))
    ]
