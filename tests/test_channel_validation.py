"""Tests for channel validation (existence, server ownership, permissions)."""

from __future__ import annotations

import asyncio
import logging
import random
from types import SimpleNamespace

import aiohttp
import pytest

import main
from main import ChannelCheckResult, ServerScheduler, validate_channel
from tests.helpers import (
    FAST_RETRY,
    FakeChannel,
    FakeClient,
    FakeGuild,
    FakeMember,
    FakePermissions,
    FakeUser,
    log_records,
    make_block,
    make_forbidden,
    make_http_error,
    make_not_found,
    wait_until,
)

SERVER_ID = 111
CHANNEL_ID = 1001
USER_ID = 1000


def accessible_world(
    *,
    server_id: int = SERVER_ID,
    channel_id: int = CHANNEL_ID,
    guild_id: int | None = None,
    permissions: FakePermissions | None = None,
    sendable: bool = True,
    cache: bool = True,
) -> tuple[FakeClient, FakeChannel]:
    guild = FakeGuild(guild_id if guild_id is not None else server_id, me=FakeMember(USER_ID))
    channel = FakeChannel(channel_id, guild, permissions=permissions, sendable=sendable)
    if cache:
        return FakeClient({channel_id: channel}, user_id=USER_ID), channel
    return FakeClient({}, user_id=USER_ID, fetch_results={channel_id: channel}), channel


# --------------------------------------------------------------------------- #
# validate_channel
# --------------------------------------------------------------------------- #


def test_valid_cached_channel_passes_validation() -> None:
    async def scenario() -> None:
        client, channel = accessible_world()
        result = await validate_channel(client, SERVER_ID, CHANNEL_ID)

        assert isinstance(result, ChannelCheckResult)
        assert result.ok is True
        assert result.channel is channel
        assert result.reason == ""
        assert result.transient is False
        assert client.get_channel_calls == [CHANNEL_ID]
        assert client.fetch_channel_calls == []  # cached channel, no API call needed

    asyncio.run(scenario())


def test_channel_is_fetched_when_not_cached() -> None:
    async def scenario() -> None:
        client, channel = accessible_world(cache=False)
        result = await validate_channel(client, SERVER_ID, CHANNEL_ID)

        assert result.ok is True
        assert result.channel is channel
        assert client.get_channel_calls == [CHANNEL_ID]
        assert client.fetch_channel_calls == [CHANNEL_ID]

    asyncio.run(scenario())


def test_missing_channel_is_skipped_as_non_transient_failure() -> None:
    async def scenario() -> None:
        client = FakeClient({}, user_id=USER_ID)
        result = await validate_channel(client, SERVER_ID, CHANNEL_ID)

        assert result.ok is False
        assert result.channel is None
        assert "does not exist (NotFound)" in result.reason
        assert result.transient is False
        assert client.fetch_channel_calls == [CHANNEL_ID]

    asyncio.run(scenario())


def test_forbidden_fetch_is_reported_without_retry() -> None:
    async def scenario() -> None:
        client = FakeClient({}, user_id=USER_ID, fetch_results={CHANNEL_ID: make_forbidden()})
        result = await validate_channel(client, SERVER_ID, CHANNEL_ID)

        assert result.ok is False
        assert "Forbidden" in result.reason
        assert result.transient is False

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("exc", "expected_transient", "expected_text"),
    [
        (make_http_error(503, "Service Unavailable"), True, "HTTP 503"),
        (make_http_error(500), True, "HTTP 500"),
        (make_http_error(429, "Too Many Requests"), True, "HTTP 429"),
        (make_http_error(408, "Request Timeout"), True, "HTTP 408"),
        (make_http_error(400, "Bad Request"), False, "HTTP 400"),
        (make_http_error(403, "Missing Access"), False, "HTTP 403"),
        (aiohttp.ClientConnectionError("connection reset"), True, "network error"),
        (ConnectionResetError("reset by peer"), True, "network error"),
        (TimeoutError("timed out"), True, "network error"),
    ],
)
def test_fetch_errors_are_classified_as_transient_or_permanent(
    exc: BaseException, expected_transient: bool, expected_text: str
) -> None:
    async def scenario() -> None:
        client = FakeClient({}, user_id=USER_ID, fetch_results={CHANNEL_ID: exc})
        result = await validate_channel(client, SERVER_ID, CHANNEL_ID)

        assert result.ok is False
        assert result.transient is expected_transient
        assert expected_text in result.reason

    asyncio.run(scenario())


def test_channel_of_another_server_is_rejected() -> None:
    async def scenario() -> None:
        client, _ = accessible_world(guild_id=999)
        result = await validate_channel(client, SERVER_ID, CHANNEL_ID)

        assert result.ok is False
        assert "belongs to server 999" in result.reason
        assert f"not configured server {SERVER_ID}" in result.reason
        assert result.transient is False

    asyncio.run(scenario())


def test_private_or_non_guild_channel_is_rejected() -> None:
    async def scenario() -> None:
        dm_channel = SimpleNamespace(id=CHANNEL_ID, guild=None, send=lambda content: None)
        client = FakeClient({CHANNEL_ID: dm_channel}, user_id=USER_ID)
        result = await validate_channel(client, SERVER_ID, CHANNEL_ID)

        assert result.ok is False
        assert "not a server (guild) channel" in result.reason

    asyncio.run(scenario())


def test_channel_without_send_support_is_rejected() -> None:
    async def scenario() -> None:
        client, _ = accessible_world(sendable=False)
        result = await validate_channel(client, SERVER_ID, CHANNEL_ID)

        assert result.ok is False
        assert "does not support sending messages" in result.reason

    asyncio.run(scenario())


def test_missing_view_permission_is_rejected() -> None:
    async def scenario() -> None:
        client, _ = accessible_world(permissions=FakePermissions(view_channel=False, send_messages=True))
        result = await validate_channel(client, SERVER_ID, CHANNEL_ID)

        assert result.ok is False
        assert "missing required permission(s): view_channel" in result.reason
        assert "send_messages" not in result.reason.split(":")[-1]

    asyncio.run(scenario())


def test_missing_send_permission_is_rejected() -> None:
    async def scenario() -> None:
        client, _ = accessible_world(permissions=FakePermissions(view_channel=True, send_messages=False))
        result = await validate_channel(client, SERVER_ID, CHANNEL_ID)

        assert result.ok is False
        assert "missing required permission(s): send_messages" in result.reason

    asyncio.run(scenario())


def test_missing_view_and_send_permissions_are_both_listed() -> None:
    async def scenario() -> None:
        client, _ = accessible_world(permissions=FakePermissions(view_channel=False, send_messages=False))
        result = await validate_channel(client, SERVER_ID, CHANNEL_ID)

        assert result.ok is False
        assert "view_channel, send_messages" in result.reason

    asyncio.run(scenario())


def test_own_member_is_resolved_from_get_member_when_guild_me_is_missing() -> None:
    async def scenario() -> None:
        member = FakeMember(USER_ID)
        guild = FakeGuild(SERVER_ID, me=None, members=[member])
        channel = FakeChannel(CHANNEL_ID, guild)
        client = FakeClient({CHANNEL_ID: channel}, user_id=USER_ID)

        result = await validate_channel(client, SERVER_ID, CHANNEL_ID)
        assert result.ok is True

    asyncio.run(scenario())


def test_own_member_is_fetched_when_not_cached() -> None:
    async def scenario() -> None:
        guild = FakeGuild(SERVER_ID, me=None, fetch_member_result=FakeMember(USER_ID))
        channel = FakeChannel(CHANNEL_ID, guild)
        client = FakeClient({CHANNEL_ID: channel}, user_id=USER_ID)

        result = await validate_channel(client, SERVER_ID, CHANNEL_ID)
        assert result.ok is True

    asyncio.run(scenario())


def test_unresolvable_own_member_fails_validation() -> None:
    async def scenario() -> None:
        guild = FakeGuild(SERVER_ID, me=None, fetch_member_result=make_forbidden("Missing Access"))
        channel = FakeChannel(CHANNEL_ID, guild)
        client = FakeClient({CHANNEL_ID: channel}, user_id=USER_ID)

        result = await validate_channel(client, SERVER_ID, CHANNEL_ID)
        assert result.ok is False
        assert "could not resolve our own membership" in result.reason

    asyncio.run(scenario())


def test_permission_evaluation_error_fails_validation_gracefully() -> None:
    async def scenario() -> None:
        guild = FakeGuild(SERVER_ID)
        channel = FakeChannel(CHANNEL_ID, guild)

        def broken_permissions(member: object) -> FakePermissions:
            raise RuntimeError("parent channel not cached")

        channel.permissions_for = broken_permissions  # type: ignore[method-assign]
        client = FakeClient({CHANNEL_ID: channel}, user_id=USER_ID)

        result = await validate_channel(client, SERVER_ID, CHANNEL_ID)
        assert result.ok is False
        assert "could not evaluate channel permissions" in result.reason
        assert result.transient is False

    asyncio.run(scenario())


def test_channel_without_permissions_for_is_rejected() -> None:
    async def scenario() -> None:
        guild = FakeGuild(SERVER_ID)
        channel = SimpleNamespace(id=CHANNEL_ID, guild=guild, send=lambda content: None)
        client = FakeClient({CHANNEL_ID: channel}, user_id=USER_ID)

        result = await validate_channel(client, SERVER_ID, CHANNEL_ID)
        assert result.ok is False
        assert "does not support permission checks" in result.reason

    asyncio.run(scenario())


def test_user_agent_like_client_without_user_still_works_when_guild_me_exists() -> None:
    async def scenario() -> None:
        guild = FakeGuild(SERVER_ID, me=FakeMember(USER_ID))
        channel = FakeChannel(CHANNEL_ID, guild)
        client = SimpleNamespace(get_channel=lambda cid: channel, fetch_channel=None, user=None)

        result = await validate_channel(client, SERVER_ID, CHANNEL_ID)
        assert result.ok is True

    asyncio.run(scenario())


# --------------------------------------------------------------------------- #
# Scheduler integration: inaccessible channels are skipped with warnings
# --------------------------------------------------------------------------- #


def test_scheduler_skips_inaccessible_channels_and_sends_only_to_usable_ones(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="scheduler")

    async def scenario() -> None:
        good_guild = FakeGuild(SERVER_ID, me=FakeMember(USER_ID))
        good = FakeChannel(1001, good_guild)
        other_guild_channel = FakeChannel(1003, FakeGuild(999, me=FakeMember(USER_ID)))
        no_send_perm = FakeChannel(
            1004, good_guild, permissions=FakePermissions(view_channel=True, send_messages=False)
        )
        client = FakeClient(
            {1001: good, 1003: other_guild_channel, 1004: no_send_perm},
            user_id=USER_ID,
            # 1002 does not exist anywhere -> NotFound
        )
        block = make_block(channels=(1001, 1002, 1003, 1004), loop=60, send_on_start=True)
        scheduler = ServerScheduler(
            block,
            client,
            retry_policy=FAST_RETRY,
            channel_delay=(0.0, 0.0),
            validation_attempts=1,
            rng=random.Random(1),
        )
        stop_event = asyncio.Event()
        task = asyncio.create_task(scheduler.run(stop_event))

        try:
            await wait_until(lambda: len(good.sent) == 1, description="good channel message")
        finally:
            stop_event.set()
            await asyncio.wait_for(task, timeout=2)

        assert good.sent == ["hello"]
        assert other_guild_channel.send_calls == 0
        assert no_send_perm.send_calls == 0
        # The non-existent channel was only looked up during validation, never sent to.
        assert client.fetch_channel_calls.count(1002) == 1

        # Each inaccessible channel produced a warning with its own channel context.
        for channel_id in (1002, 1003, 1004):
            warnings = log_records(
                caplog,
                contains="Skipping inaccessible channel",
                level=logging.WARNING,
                block="server-1",
                server_id=SERVER_ID,
                channel_id=channel_id,
            )
            assert len(warnings) == 1, f"missing warning for channel {channel_id}"
            assert str(channel_id) in warnings[0].getMessage()

        assert "does not exist (NotFound)" in log_records(caplog, channel_id=1002)[0].getMessage()
        assert "belongs to server 999" in log_records(caplog, channel_id=1003)[0].getMessage()
        assert "send_messages" in log_records(caplog, channel_id=1004)[0].getMessage()

        usable = log_records(caplog, contains="1/4 channel(s) usable", level=logging.INFO)
        assert len(usable) == 1
        assert usable[0].block == "server-1"
        assert usable[0].server_id == SERVER_ID

    asyncio.run(scenario())


def test_scheduler_retries_transient_channel_validation_then_succeeds(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="scheduler")

    async def scenario() -> None:
        guild = FakeGuild(SERVER_ID, me=FakeMember(USER_ID))
        channel = FakeChannel(1001, guild)
        calls = {"count": 0}

        def flaky_fetch(channel_id: int) -> object:
            calls["count"] += 1
            if calls["count"] == 1:
                return make_http_error(503, "Service Unavailable")
            return channel

        policy = FAST_RETRY
        client = FakeClient({}, user_id=USER_ID, fetch_results={1001: flaky_fetch})
        block = make_block(channels=(1001,), loop=60, send_on_start=True)
        scheduler = ServerScheduler(
            block,
            client,
            retry_policy=policy,
            channel_delay=(0.0, 0.0),
            validation_attempts=3,
            rng=random.Random(1),
        )
        stop_event = asyncio.Event()
        task = asyncio.create_task(scheduler.run(stop_event))
        try:
            await wait_until(lambda: len(channel.sent) == 1, description="message after retry")
        finally:
            stop_event.set()
            await asyncio.wait_for(task, timeout=2)

        assert calls["count"] == 2
        assert client.fetch_channel_calls == [1001, 1001]
        retry_logs = log_records(caplog, contains="Channel validation failed (attempt 1/3)", channel_id=1001)
        assert len(retry_logs) == 1
        assert retry_logs[0].levelno == logging.WARNING

    asyncio.run(scenario())


def test_scheduler_stops_when_no_channel_is_accessible_after_validation_retries(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="scheduler")

    async def scenario() -> None:
        client = FakeClient(
            {},
            user_id=USER_ID,
            fetch_results={1001: make_http_error(503, "Service Unavailable")},
        )
        block = make_block(channels=(1001,), loop=60, send_on_start=True)
        scheduler = ServerScheduler(
            block,
            client,
            retry_policy=FAST_RETRY,
            channel_delay=(0.0, 0.0),
            validation_attempts=3,
            rng=random.Random(1),
        )
        stop_event = asyncio.Event()
        task = asyncio.create_task(scheduler.run(stop_event))

        # The task finishes on its own because there is nothing it could send to.
        await asyncio.wait_for(task, timeout=2)
        assert task.done()
        assert client.fetch_channel_calls == [1001, 1001, 1001]

        retry_logs = log_records(caplog, contains="Channel validation failed", channel_id=1001)
        assert len(retry_logs) == 2
        assert "attempt 1/3" in retry_logs[0].getMessage()
        assert "attempt 2/3" in retry_logs[1].getMessage()
        skipped = log_records(caplog, contains="Skipping inaccessible channel", level=logging.WARNING, channel_id=1001)
        assert len(skipped) == 1
        assert "HTTP 503" in skipped[0].getMessage()

        stopping = log_records(caplog, contains="No accessible channels remain", level=logging.ERROR)
        assert len(stopping) == 1
        assert stopping[0].block == "server-1"
        assert stopping[0].server_id == SERVER_ID

    asyncio.run(scenario())


def test_scheduler_survives_unexpected_exception_during_validation(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="scheduler")

    async def scenario() -> None:
        guild = FakeGuild(SERVER_ID, me=FakeMember(USER_ID))
        good = FakeChannel(1002, guild)
        calls = {"count": 0}

        def exploding_fetch(channel_id: int) -> object:
            calls["count"] += 1
            raise RuntimeError("unexpected fetch failure")

        client = FakeClient({1002: good}, user_id=USER_ID, fetch_results={1001: exploding_fetch})
        block = make_block(channels=(1001, 1002), loop=60, send_on_start=True)
        scheduler = ServerScheduler(
            block,
            client,
            retry_policy=FAST_RETRY,
            channel_delay=(0.0, 0.0),
            validation_attempts=3,
            rng=random.Random(1),
        )
        stop_event = asyncio.Event()
        task = asyncio.create_task(scheduler.run(stop_event))
        try:
            await wait_until(lambda: len(good.sent) == 1, description="good channel message")
        finally:
            stop_event.set()
            await asyncio.wait_for(task, timeout=2)

        assert calls["count"] == 1  # unexpected errors are not retried as transient
        assert good.sent == ["hello"]
        crash = log_records(caplog, contains="Unexpected error while validating channel", channel_id=1001)
        assert len(crash) == 1
        assert crash[0].exc_info is not None
        skipped = log_records(caplog, contains="Skipping inaccessible channel 1001", channel_id=1001)
        assert len(skipped) == 1
        assert "unexpected error" in skipped[0].getMessage()

    asyncio.run(scenario())


def test_stop_event_aborts_validation_retry_backoff() -> None:
    async def scenario() -> None:
        client = FakeClient({}, user_id=USER_ID, fetch_results={1001: make_http_error(503)})
        slow_policy = main.RetryPolicy(max_attempts=3, base_delay=30.0, max_delay=30.0, jitter=0.0)
        block = make_block(channels=(1001,), loop=60, send_on_start=True)
        scheduler = ServerScheduler(
            block,
            client,
            retry_policy=slow_policy,
            channel_delay=(0.0, 0.0),
            validation_attempts=3,
            rng=random.Random(1),
        )
        stop_event = asyncio.Event()
        task = asyncio.create_task(scheduler.run(stop_event))
        await wait_until(lambda: len(client.fetch_channel_calls) == 1, description="first validation attempt")
        await asyncio.sleep(0.02)
        stopped_at = asyncio.get_running_loop().time()
        stop_event.set()
        await asyncio.wait_for(task, timeout=1)
        elapsed = asyncio.get_running_loop().time() - stopped_at

        assert elapsed < 0.5
        assert client.fetch_channel_calls == [1001]

    asyncio.run(scenario())
