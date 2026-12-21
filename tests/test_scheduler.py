"""Tests for independent per-server scheduling."""

from __future__ import annotations

import asyncio
import logging
import random
import time
from collections.abc import Callable
from typing import Any

import pytest

from main import ServerScheduler, SchedulerManager
from tests.helpers import (
    FAST_RETRY,
    FakeChannel,
    FakeClient,
    FakeGuild,
    FakeMember,
    log_records,
    make_block,
    make_forbidden,
    make_http_error,
    make_world,
    scheduler_tasks,
    wait_until,
)


async def run_for(
    scheduler: ServerScheduler,
    seconds: float,
    *,
    stop_event: asyncio.Event | None = None,
) -> None:
    """Run a scheduler for a fixed duration and stop it cleanly."""
    own_event = stop_event is None
    event = stop_event if stop_event is not None else asyncio.Event()
    task = asyncio.create_task(scheduler.run(event))
    try:
        await asyncio.sleep(seconds)
    finally:
        if own_event:
            event.set()
        await asyncio.wait_for(task, timeout=3)


def make_scheduler(
    block: Any,
    client: Any,
    *,
    channel_delay: tuple[float, float] = (0.0, 0.0),
    seed: int = 7,
) -> ServerScheduler:
    return ServerScheduler(
        block,
        client,
        retry_policy=FAST_RETRY,
        channel_delay=channel_delay,
        validation_attempts=2,
        rng=random.Random(seed),
    )


# --------------------------------------------------------------------------- #
# Basic delivery behaviour
# --------------------------------------------------------------------------- #


def test_send_on_start_true_delivers_immediately_to_every_channel(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG, logger="scheduler")

    async def scenario() -> None:
        client, channels = make_world(111, (1001, 1002, 1003))
        block = make_block(channels=(1001, 1002, 1003), message="hi lol", loop=10, send_on_start=True)
        scheduler = make_scheduler(block, client, channel_delay=(0.03, 0.03))
        event = asyncio.Event()
        started = time.monotonic()
        task = asyncio.create_task(scheduler.run(event))

        try:
            await wait_until(
                lambda: all(len(channels[cid].sent) == 1 for cid in (1001, 1002, 1003)),
                description="one message in every channel",
            )
            first_delivery = min(channels[cid].send_times[0] for cid in (1001, 1002, 1003))
            # Immediate means right after validation, not after the 10 minute interval.
            assert first_delivery - started < 0.5
        finally:
            event.set()
            await asyncio.wait_for(task, timeout=2)

        for channel_id in (1001, 1002, 1003):
            assert channels[channel_id].sent == ["hi lol"]
            assert channels[channel_id].send_calls == 1

        # Messages are sent one after another in configuration order, with the pause in between.
        assert channels[1001].send_times[0] <= channels[1002].send_times[0] <= channels[1003].send_times[0]
        assert channels[1002].send_times[0] - channels[1001].send_times[0] >= 0.025
        assert channels[1003].send_times[0] - channels[1002].send_times[0] >= 0.025

        delivered = log_records(caplog, contains="Message delivered successfully", level=logging.INFO)
        assert len(delivered) == 3
        assert {record.channel_id for record in delivered} == {1001, 1002, 1003}
        assert all(record.block == "server-1" and record.server_id == 111 for record in delivered)
        assert log_records(caplog, contains="Starting delivery cycle (3 channel(s))", level=logging.INFO)
        assert log_records(caplog, contains="Delivery cycle finished: 3/3 channel(s) delivered", level=logging.INFO)

    asyncio.run(scenario())


def test_send_on_start_false_waits_one_full_interval_before_first_send() -> None:
    async def scenario() -> None:
        client, channels = make_world(111, (1001, 1002))
        block = make_block(channels=(1001, 1002), loop=0.006, send_on_start=False)  # 0.36 seconds
        scheduler = make_scheduler(block, client, channel_delay=(0.01, 0.01))
        event = asyncio.Event()
        started = time.monotonic()
        task = asyncio.create_task(scheduler.run(event))

        try:
            await asyncio.sleep(0.15)
            assert channels[1001].send_calls == 0
            assert channels[1002].send_calls == 0

            await wait_until(
                lambda: len(channels[1001].sent) == 1 and len(channels[1002].sent) == 1,
                description="first delayed delivery",
            )
            elapsed = channels[1001].send_times[0] - started
            assert 0.30 <= elapsed < 1.5  # interval is 0.36s; allow scheduling jitter
        finally:
            event.set()
            await asyncio.wait_for(task, timeout=2)

        assert channels[1001].sent == ["hello"]
        assert channels[1002].sent == ["hello"]

    asyncio.run(scenario())


def test_messages_repeat_every_interval() -> None:
    async def scenario() -> None:
        client, channels = make_world(111, (1001,))
        interval = 0.24  # 0.004 minutes
        block = make_block(channels=(1001,), loop=0.004, send_on_start=True)
        scheduler = make_scheduler(block, client)
        event = asyncio.Event()
        task = asyncio.create_task(scheduler.run(event))
        try:
            await wait_until(lambda: len(channels[1001].sent) >= 3, timeout=3.0, description="three deliveries")
        finally:
            event.set()
            await asyncio.wait_for(task, timeout=2)

        times = channels[1001].send_times
        assert channels[1001].sent[:3] == ["hello", "hello", "hello"]
        assert times[1] - times[0] >= interval - 0.06
        assert times[2] - times[1] >= interval - 0.06
        assert times[1] - times[0] < 1.0
        assert times[2] - times[1] < 1.0

    asyncio.run(scenario())


def test_pause_between_channel_messages_but_not_before_the_first() -> None:
    async def scenario() -> None:
        client, channels = make_world(111, (1001, 1002, 1003))
        block = make_block(channels=(1001, 1002, 1003), loop=10, send_on_start=True)
        scheduler = make_scheduler(block, client, channel_delay=(0.08, 0.08))
        event = asyncio.Event()
        started = time.monotonic()
        task = asyncio.create_task(scheduler.run(event))
        try:
            await wait_until(
                lambda: all(len(channels[cid].sent) == 1 for cid in (1001, 1002, 1003)),
                description="all channels messaged",
            )
        finally:
            event.set()
            await asyncio.wait_for(task, timeout=2)

        t1, t2, t3 = (channels[cid].send_times[0] for cid in (1001, 1002, 1003))
        assert t1 - started < 0.08  # first message is not delayed
        assert t2 - t1 >= 0.07
        assert t3 - t2 >= 0.07
        assert t3 - t1 >= 0.15
        assert channels[1001].send_calls == channels[1002].send_calls == channels[1003].send_calls == 1

    asyncio.run(scenario())


def test_default_channel_delay_is_one_to_two_seconds() -> None:
    client, _ = make_world()
    scheduler = ServerScheduler(make_block(), client)
    assert scheduler.channel_delay == (1.0, 2.0)


def test_invalid_channel_delay_is_rejected() -> None:
    client, _ = make_world()
    with pytest.raises(ValueError):
        ServerScheduler(make_block(), client, channel_delay=(2.0, 1.0))
    with pytest.raises(ValueError):
        ServerScheduler(make_block(), client, channel_delay=(-1.0, 1.0))


def test_delivery_is_retried_after_transient_failure(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG, logger="scheduler")

    async def scenario() -> None:
        attempts = {"count": 0}

        def flaky_send(channel: Any, content: str) -> Any:
            attempts["count"] += 1
            if attempts["count"] == 1:
                return make_http_error(503, "Service Unavailable")
            return None

        client, channels = make_world(111, (1001,), send_impl_map={1001: flaky_send})
        block = make_block(channels=(1001,), loop=10, send_on_start=True)
        scheduler = make_scheduler(block, client)
        event = asyncio.Event()
        task = asyncio.create_task(scheduler.run(event))
        try:
            await wait_until(lambda: len(channels[1001].sent) == 1, description="delivery after retry")
        finally:
            event.set()
            await asyncio.wait_for(task, timeout=2)

        assert channels[1001].send_calls == 2
        warning = log_records(caplog, contains="Send failed (attempt 1/3, kind=transient)", channel_id=1001)
        assert len(warning) == 1
        assert warning[0].levelno == logging.WARNING
        success = log_records(caplog, contains="Message delivered successfully after 2 attempts", channel_id=1001)
        assert len(success) == 1
        assert success[0].levelno == logging.INFO

    asyncio.run(scenario())


# --------------------------------------------------------------------------- #
# Failure isolation
# --------------------------------------------------------------------------- #


def test_permanent_failure_on_one_channel_is_not_retried_and_other_channels_continue(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG, logger="scheduler")

    async def scenario() -> None:
        guild = FakeGuild(111, me=FakeMember(1000))
        forbidden_channel = FakeChannel(1001, guild, send_impl=lambda channel, content: make_forbidden())
        good_channel = FakeChannel(1002, guild)
        client = FakeClient({1001: forbidden_channel, 1002: good_channel}, user_id=1000)
        block = make_block(channels=(1001, 1002), loop=0.004, send_on_start=True)  # 0.24s
        scheduler = make_scheduler(block, client)
        event = asyncio.Event()
        task = asyncio.create_task(scheduler.run(event))
        try:
            await wait_until(
                lambda: forbidden_channel.send_calls >= 2 and len(good_channel.sent) >= 2,
                timeout=3.0,
                description="two delivery cycles",
            )
        finally:
            event.set()
            await asyncio.wait_for(task, timeout=2)

        assert forbidden_channel.sent == []
        assert len(good_channel.sent) >= 2
        assert all(message == "hello" for message in good_channel.sent)

        # Exactly one send attempt per cycle for the forbidden channel: no retry storm.
        failures = log_records(
            caplog,
            contains="Permanent send failure",
            level=logging.ERROR,
            channel_id=1001,
        )
        assert len(failures) == forbidden_channel.send_calls
        assert all("kind=permanent" in record.getMessage() for record in failures)
        assert not log_records(caplog, contains="kind=transient", channel_id=1001)
        not_delivered = log_records(caplog, contains="Message was not delivered", level=logging.ERROR, channel_id=1001)
        assert len(not_delivered) == forbidden_channel.send_calls
        delivered = log_records(caplog, contains="Message delivered successfully", level=logging.INFO, channel_id=1002)
        assert len(delivered) == len(good_channel.sent)
        assert log_records(caplog, contains="1/2 channel(s) delivered", level=logging.INFO)

    asyncio.run(scenario())


def test_unexpected_exception_is_logged_and_cycle_continues_with_next_channel(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG, logger="scheduler")

    async def scenario() -> None:
        guild = FakeGuild(111, me=FakeMember(1000))
        exploding = FakeChannel(1001, guild, send_impl=lambda channel, content: RuntimeError("boom"))
        good = FakeChannel(1002, guild)
        client = FakeClient({1001: exploding, 1002: good}, user_id=1000)
        block = make_block(channels=(1001, 1002), loop=10, send_on_start=True)
        scheduler = make_scheduler(block, client)
        event = asyncio.Event()
        task = asyncio.create_task(scheduler.run(event))
        try:
            await wait_until(lambda: len(good.sent) == 1, description="good channel delivery")
            await asyncio.sleep(0.02)
            assert not task.done()  # the scheduler task survived the unexpected error
        finally:
            event.set()
            await asyncio.wait_for(task, timeout=2)

        assert exploding.send_calls == 1
        assert good.sent == ["hello"]
        records = log_records(caplog, contains="Unexpected error while sending", level=logging.ERROR, channel_id=1001)
        assert len(records) == 1
        assert records[0].exc_info is not None
        assert records[0].exc_info[0] is RuntimeError
        assert records[0].block == "server-1"
        assert records[0].server_id == 111

    asyncio.run(scenario())


def test_server_blocks_run_independently_with_their_own_intervals(
    tmp_path: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG, logger="scheduler")

    async def scenario() -> None:
        guild = FakeGuild(111, me=FakeMember(1000))
        fast_channel = FakeChannel(2001, guild)
        slow_channel = FakeChannel(2002, guild)
        broken_channel = FakeChannel(2003, guild, send_impl=lambda channel, content: make_forbidden())
        client = FakeClient({2001: fast_channel, 2002: slow_channel, 2003: broken_channel}, user_id=1000)

        blocks = {
            "fast": make_block("fast", channels=(2001,), message="fast msg", loop=0.002, send_on_start=True),
            "slow": make_block("slow", channels=(2002,), message="slow msg", loop=0.012, send_on_start=True),
            "broken": make_block("broken", channels=(2003,), message="broken msg", loop=0.002, send_on_start=True),
        }
        manager = SchedulerManager(
            client,
            config_path=tmp_path / "config.yaml",
            retry_policy=FAST_RETRY,
            channel_delay=(0.0, 0.0),
            rng_factory=lambda: random.Random(3),
        )
        await manager.start(blocks)
        try:
            # slow sends at t=0 and t=0.72s.  By then fast (every 0.12s) has sent many
            # more times, while broken never succeeded but kept cycling without retries.
            await wait_until(
                lambda: len(slow_channel.sent) >= 2,
                timeout=3.0,
                description="slow block's second delivery",
            )

            assert len(fast_channel.sent) >= 4
            assert len(slow_channel.sent) >= 2
            assert len(fast_channel.sent) > len(slow_channel.sent)
            assert set(fast_channel.sent) == {"fast msg"}
            assert set(slow_channel.sent) == {"slow msg"}
            assert broken_channel.sent == []
            assert broken_channel.send_calls >= 4

            for name in ("fast", "slow", "broken"):
                task = manager.task_for(name)
                assert task is not None and not task.done()
            # One task per block: they are genuinely separate asyncio tasks.
            assert len({id(manager.task_for(name)) for name in ("fast", "slow", "broken")}) == 3

            # Traceability: the failing block logs its own name/server/channel and the
            # healthy blocks keep logging successful deliveries for theirs.
            broken_errors = log_records(
                caplog, contains="Permanent send failure", block="broken", server_id=111, channel_id=2003
            )
            assert len(broken_errors) == broken_channel.send_calls
            fast_success = log_records(
                caplog, contains="Message delivered successfully", block="fast", server_id=111, channel_id=2001
            )
            assert len(fast_success) == len(fast_channel.sent)
            slow_success = log_records(
                caplog, contains="Message delivered successfully", block="slow", server_id=111, channel_id=2002
            )
            assert len(slow_success) == len(slow_channel.sent)
        finally:
            await manager.stop()

        assert scheduler_tasks() == []
        for channel in (fast_channel, slow_channel, broken_channel):
            calls_at_stop = channel.send_calls
            await asyncio.sleep(0.05)
            assert channel.send_calls == calls_at_stop  # nothing keeps sending after stop

    asyncio.run(scenario())


def test_cycles_do_not_burst_when_the_interval_is_shorter_than_a_cycle() -> None:
    async def scenario() -> None:
        client, channels = make_world(111, (1001, 1002))
        # Interval 0.06s but each cycle takes 0.12s because of the inter-channel pause.
        block = make_block(channels=(1001, 1002), loop=0.001, send_on_start=True)
        scheduler = make_scheduler(block, client, channel_delay=(0.12, 0.12))
        await run_for(scheduler, 0.55)

        first = channels[1001].send_times
        second = channels[1002].send_times
        assert len(first) == len(second)
        assert 2 <= len(first) <= 4
        # A new cycle starts only after the pause following the previous cycle:
        # start times are >= 0.12s + 0.06s apart, never back-to-back.
        for earlier, later in zip(first, first[1:]):
            assert later - earlier >= 0.15

    asyncio.run(scenario())


# --------------------------------------------------------------------------- #
# Scheduler task lifecycle
# --------------------------------------------------------------------------- #


def test_stop_event_during_long_wait_exits_promptly_and_logs_lifecycle(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG, logger="scheduler")

    async def scenario() -> None:
        client, channels = make_world(111, (1001,))
        block = make_block(name="nightly", channels=(1001,), loop=60, send_on_start=False)
        scheduler = make_scheduler(block, client)
        event = asyncio.Event()
        task = asyncio.create_task(scheduler.run(event))
        await wait_until(
            lambda: bool(log_records(caplog, contains="Channel validation finished", level=logging.INFO)),
            description="scheduler ready and waiting",
        )

        loop = asyncio.get_running_loop()
        stopped_at = loop.time()
        event.set()
        await asyncio.wait_for(task, timeout=1.0)
        assert loop.time() - stopped_at < 0.3
        assert channels[1001].send_calls == 0

    asyncio.run(scenario())

    starting = log_records(caplog, contains="Scheduler task starting", level=logging.INFO)
    assert len(starting) == 1
    assert starting[0].block == "nightly"
    assert starting[0].server_id == 111
    assert "interval=60.000 min" in starting[0].getMessage()
    assert "send_on_start=False" in starting[0].getMessage()
    stopped = log_records(caplog, contains="Scheduler task stopped", level=logging.INFO)
    assert len(stopped) == 1
    assert stopped[0].block == "nightly"
    assert stopped[0].server_id == 111
    assert log_records(caplog, contains="First delivery in 60.000 min", level=logging.INFO)


def test_task_started_with_stop_event_already_set_exits_without_sending() -> None:
    async def scenario() -> None:
        client, channels = make_world(111, (1001,))
        block = make_block(channels=(1001,), loop=0.001, send_on_start=True)
        scheduler = make_scheduler(block, client)
        event = asyncio.Event()
        event.set()
        task = asyncio.create_task(scheduler.run(event))
        await asyncio.wait_for(task, timeout=1.0)
        assert channels[1001].send_calls == 0

    asyncio.run(scenario())
