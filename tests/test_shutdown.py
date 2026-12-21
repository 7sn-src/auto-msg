"""Tests for graceful shutdown of scheduler tasks, the manager and the app."""

from __future__ import annotations

import asyncio
import logging
import random
from pathlib import Path
from typing import Any

import discord
import pytest

from main import (
    RetryPolicy,
    RunningBlock,
    ServerScheduler,
    close_client,
    load_config_file,
    parse_config_text,
    run_application,
)
from tests.helpers import (
    FAST_RETRY,
    FakeChannel,
    FakeClient,
    FakeDiscordClient,
    FakeGuild,
    FakeMember,
    block_yaml,
    log_records,
    make_block,
    make_http_error,
    make_world,
    scheduler_tasks,
    wait_until,
    write_config,
)
from tests.test_hot_reload import A_BLOCK, B_BLOCK, make_manager


def make_running_block(
    block: Any,
    client: Any,
    *,
    retry_policy: RetryPolicy = FAST_RETRY,
    channel_delay: tuple[float, float] = (0.0, 0.0),
) -> RunningBlock:
    scheduler = ServerScheduler(
        block,
        client,
        retry_policy=retry_policy,
        channel_delay=channel_delay,
        validation_attempts=1,
        rng=random.Random(11),
    )
    return RunningBlock(scheduler)


# --------------------------------------------------------------------------- #
# RunningBlock.stop
# --------------------------------------------------------------------------- #


def test_stop_ends_a_task_waiting_for_a_long_interval_promptly(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG, logger="scheduler")

    async def scenario() -> None:
        client, channels = make_world(111, (1001,))
        block = make_block(name="waiter", channels=(1001,), loop=60, send_on_start=False)
        running = make_running_block(block, client)
        await asyncio.sleep(0.05)  # validated and now sleeping for 60 minutes

        loop = asyncio.get_running_loop()
        stopped_at = loop.time()
        await running.stop(timeout=1.0)
        elapsed = loop.time() - stopped_at

        assert elapsed < 0.3
        assert running.task.done()
        assert not running.is_running
        assert channels[1001].send_calls == 0

    asyncio.run(scenario())

    starting = log_records(caplog, contains="Scheduler task starting", level=logging.INFO)
    assert len(starting) == 1
    assert starting[0].block == "waiter"
    assert starting[0].server_id == 111
    assert starting[0].channel_id == "-"
    stopped = log_records(caplog, contains="Scheduler task stopped", level=logging.INFO)
    assert len(stopped) == 1
    assert stopped[0].block == "waiter"
    assert "did not stop within" not in caplog.text
    assert "cancelled" not in caplog.text


def test_stop_waits_for_an_active_send_to_finish_then_stops() -> None:
    async def scenario() -> None:
        release = asyncio.Event()

        async def slow_send(channel: Any, content: str) -> None:
            await release.wait()

        client, channels = make_world(111, (1001,), send_impl_map={1001: slow_send})
        block = make_block(name="inflight", channels=(1001,), loop=60, send_on_start=True)
        running = make_running_block(block, client)
        channel = channels[1001]

        await asyncio.wait_for(channel.send_started.wait(), timeout=1.0)
        stop_task = asyncio.create_task(running.stop(timeout=2.0))
        await asyncio.sleep(0.05)

        # The active send is still allowed to finish; the task is not killed mid-request.
        assert not stop_task.done()
        assert not running.task.done()

        release.set()
        await asyncio.wait_for(stop_task, timeout=1.0)

        assert running.task.done()
        assert channel.sent == ["hello"]  # the in-flight message was delivered
        assert channel.send_calls == 1  # and no new cycle was started
        await asyncio.sleep(0.05)
        assert channel.send_calls == 1

    asyncio.run(scenario())


def test_stop_cancels_a_task_that_does_not_finish_within_the_timeout(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG, logger="scheduler")

    async def scenario() -> None:
        never = asyncio.Event()

        async def hanging_send(channel: Any, content: str) -> None:
            await never.wait()

        client, channels = make_world(111, (1001,), send_impl_map={1001: hanging_send})
        block = make_block(name="hung", channels=(1001,), loop=60, send_on_start=True)
        running = make_running_block(block, client)
        channel = channels[1001]
        await asyncio.wait_for(channel.send_started.wait(), timeout=1.0)

        loop = asyncio.get_running_loop()
        stopped_at = loop.time()
        await running.stop(timeout=0.15)
        elapsed = loop.time() - stopped_at

        assert elapsed < 1.0
        assert running.task.done()
        assert running.task.cancelled()
        assert channel.sent == []  # the hung send never completed

    asyncio.run(scenario())

    assert log_records(caplog, contains="did not stop within", level=logging.WARNING)
    assert log_records(caplog, contains="Scheduler task cancelled", level=logging.INFO, block="hung")
    assert log_records(caplog, contains="Scheduler task stopped", level=logging.INFO, block="hung")


def test_stop_aborts_a_long_retry_backoff_immediately(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG, logger="scheduler")

    async def scenario() -> None:
        client, channels = make_world(111, (1001,), send_impl_map={1001: lambda ch, content: make_http_error(503)})
        block = make_block(name="backoff", channels=(1001,), loop=60, send_on_start=True)
        slow_policy = RetryPolicy(max_attempts=3, base_delay=30.0, max_delay=30.0, jitter=0.0)
        running = make_running_block(block, client, retry_policy=slow_policy)
        await wait_until(
            lambda: channels[1001].send_calls == 1
            and bool(log_records(caplog, contains="retrying in 30.00s", channel_id=1001)),
            description="first failed attempt and 30s backoff started",
        )
        await asyncio.sleep(0.02)

        loop = asyncio.get_running_loop()
        stopped_at = loop.time()
        await running.stop(timeout=2.0)
        elapsed = loop.time() - stopped_at

        assert elapsed < 0.5
        assert running.task.done()
        assert channels[1001].send_calls == 1  # no further retry after shutdown was requested
        assert not running.task.cancelled()  # it exited cleanly through the stop signal

    asyncio.run(scenario())

    assert log_records(caplog, contains="Retry aborted because shutdown was requested", level=logging.INFO)
    assert log_records(caplog, contains="did not stop within") == []


def test_stop_interrupts_the_pause_between_channel_messages() -> None:
    async def scenario() -> None:
        client, channels = make_world(111, (1001, 1002, 1003))
        block = make_block(name="spacing", channels=(1001, 1002, 1003), loop=60, send_on_start=True)
        running = make_running_block(block, client, channel_delay=(5.0, 5.0))
        await wait_until(lambda: len(channels[1001].sent) == 1, description="first channel delivery")
        await asyncio.sleep(0.02)  # the task is now in the 5 second pause before channel 1002

        loop = asyncio.get_running_loop()
        stopped_at = loop.time()
        await running.stop(timeout=2.0)
        assert loop.time() - stopped_at < 0.5

        assert channels[1001].sent == ["hello"]
        assert channels[1002].send_calls == 0
        assert channels[1003].send_calls == 0

    asyncio.run(scenario())


def test_stop_before_validation_finishes_stops_cleanly() -> None:
    async def scenario() -> None:
        release = asyncio.Event()

        async def slow_fetch(channel_id: int) -> Any:
            await release.wait()
            return None

        client = FakeClient({}, user_id=1000, fetch_results={1001: slow_fetch})
        block = make_block(name="slow-validate", channels=(1001,), loop=60, send_on_start=True)
        running = make_running_block(block, client)
        await asyncio.sleep(0.02)
        stop_task = asyncio.create_task(running.stop(timeout=0.1))
        await asyncio.wait_for(stop_task, timeout=1.0)
        assert running.task.done()
        assert running.task.cancelled()

    asyncio.run(scenario())


# --------------------------------------------------------------------------- #
# SchedulerManager.stop
# --------------------------------------------------------------------------- #


def test_manager_stop_stops_all_blocks_and_the_watcher(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="scheduler")

    async def scenario() -> None:
        config_path = tmp_path / "config.yaml"
        write_config(config_path, A_BLOCK + B_BLOCK)
        initial = load_config_file(config_path)
        manager = make_manager(tmp_path)
        await manager.start(initial.servers, source_text=initial.source_text, watch_interval=0.05)
        await asyncio.sleep(0.07)  # let the watcher loop run at least once

        running = manager.running_blocks
        watcher = manager._watcher_task
        assert set(running) == {"a", "b"}
        assert watcher is not None and not watcher.done()
        tasks = [block.task for block in running.values()]

        loop = asyncio.get_running_loop()
        stopped_at = loop.time()
        await manager.stop()
        assert loop.time() - stopped_at < 1.0

        assert all(task.done() for task in tasks)
        assert watcher.done()
        assert manager.task_for("a") is None and manager.task_for("b") is None
        assert manager.running_blocks == {}
        assert manager.blocks == {}
        assert manager._watcher_task is None
        assert scheduler_tasks() == []

        # Stopping again is a harmless no-op.
        await manager.stop()

        stopped_blocks = {
            record.block
            for record in log_records(caplog, contains="Scheduler task stopped", level=logging.INFO)
        }
        assert {"a", "b"} <= stopped_blocks
        assert len(log_records(caplog, contains="Configuration watcher stopped", level=logging.INFO)) == 1
        assert len(log_records(caplog, contains="Scheduler manager stopped", level=logging.INFO)) == 1

    asyncio.run(scenario())


# --------------------------------------------------------------------------- #
# run_application end-to-end cleanup
# --------------------------------------------------------------------------- #


def test_run_application_cancellation_stops_tasks_and_closes_client(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="scheduler")

    async def scenario() -> None:
        config_path = tmp_path / "config.yaml"
        text = block_yaml("server-1", server_id=111, channels=(1001, 1002), message="hello all", loop=60, send_on_start=True)
        result = parse_config_text(text)
        assert result.ok and result.source_text is not None

        guild = FakeGuild(111, me=FakeMember(1000))
        channel_1 = FakeChannel(1001, guild)
        channel_2 = FakeChannel(1002, guild)
        client = FakeDiscordClient({1001: channel_1, 1002: channel_2}, user_id=1000)
        secret_token = "e2e-secret-token-value"

        app_task = asyncio.create_task(
            run_application(
                result.servers,
                secret_token,
                config_path=config_path,
                source_text=result.source_text,
                owner_id=None,
                reload_interval=120.0,
                channel_delay=(0.0, 0.0),
                client_factory=lambda: client,
            )
        )
        try:
            await wait_until(
                lambda: len(channel_1.sent) == 1 and len(channel_2.sent) == 1,
                description="initial delivery to both channels",
            )
            assert client.start_calls == [(secret_token, True)]
            names = {task.get_name() for task in scheduler_tasks()}
            assert names == {"scheduler:server-1", "config-watcher"}

            # Startup and delivery logs carry timestamps' context fields (block/server/channel).
            delivered = log_records(
                caplog, contains="Message delivered successfully", level=logging.INFO, block="server-1", server_id=111, channel_id=1001
            )
            assert len(delivered) == 1
            assert log_records(caplog, contains="Scheduler task starting", block="server-1", server_id=111, channel_id="-")
            assert log_records(caplog, contains="Connected to Discord as", level=logging.INFO)
            assert log_records(caplog, contains="Discord client is ready; starting schedulers", level=logging.INFO)

            # Simulate Ctrl+C: asyncio.run cancels the main coroutine.
            app_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await app_task
        finally:
            if not app_task.done():
                app_task.cancel()
                await asyncio.gather(app_task, return_exceptions=True)

        assert client.close_count == 1
        assert scheduler_tasks() == []
        assert log_records(caplog, contains="Configuration watcher stopped", level=logging.INFO)
        assert log_records(caplog, contains="Scheduler task stopped", level=logging.INFO, block="server-1")
        assert log_records(caplog, contains="Scheduler manager stopped", level=logging.INFO)
        assert log_records(caplog, contains="Closing Discord client and releasing resources", level=logging.INFO)
        assert log_records(caplog, contains="Discord client closed", level=logging.INFO)

        sent_after_shutdown = (len(channel_1.sent), len(channel_2.sent))
        await asyncio.sleep(0.05)
        assert (len(channel_1.sent), len(channel_2.sent)) == sent_after_shutdown

        # The token is never logged.
        assert secret_token not in caplog.text
        for record in caplog.records:
            assert secret_token not in record.getMessage()
            assert all(secret_token not in str(arg) for arg in record.args or ())

    asyncio.run(scenario())


def test_run_application_cleans_up_when_discord_disconnects(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="scheduler")

    async def scenario() -> None:
        text = block_yaml("a", server_id=111, channels=(1001,), message="alpha", loop=60, send_on_start=True)
        result = parse_config_text(text)
        guild = FakeGuild(111, me=FakeMember(1000))
        channel = FakeChannel(1001, guild)
        client = FakeDiscordClient({1001: channel}, user_id=1000)

        app_task = asyncio.create_task(
            run_application(
                result.servers,
                "token-value",
                config_path=tmp_path / "config.yaml",
                source_text=result.source_text,
                reload_interval=None,  # no watcher in this scenario
                channel_delay=(0.0, 0.0),
                client_factory=lambda: client,
            )
        )
        await wait_until(lambda: channel.sent == ["alpha"], description="initial delivery")
        assert all(task.get_name() != "config-watcher" for task in scheduler_tasks())

        # The gateway connection drops: client.start() returns and the app must clean up.
        await client.close()
        await asyncio.wait_for(app_task, timeout=2.0)

        assert scheduler_tasks() == []
        assert client.close_count == 2  # manual disconnect + final close in run_application
        assert len(channel.sent) == 1
        assert log_records(caplog, contains="Scheduler manager stopped", level=logging.INFO)
        assert log_records(caplog, contains="Discord client closed", level=logging.INFO)

    asyncio.run(scenario())


def test_run_application_login_failure_propagates_without_starting_schedulers(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="scheduler")

    async def scenario() -> None:
        text = block_yaml("a", server_id=111, channels=(1001,), message="alpha", loop=60, send_on_start=True)
        result = parse_config_text(text)
        client = FakeDiscordClient({}, fail_with=discord.LoginFailure("Improper token has been passed."))
        secret_token = "bad-secret-token"

        with pytest.raises(discord.LoginFailure):
            await asyncio.wait_for(
                run_application(
                    result.servers,
                    secret_token,
                    config_path=tmp_path / "config.yaml",
                    source_text=result.source_text,
                    reload_interval=120.0,
                    client_factory=lambda: client,
                ),
                timeout=2.0,
            )

        assert client.close_count == 1
        assert client.start_calls == [(secret_token, True)]
        assert scheduler_tasks() == []
        assert log_records(caplog, contains="Scheduler manager started") == []
        assert log_records(caplog, contains="Discord client closed", level=logging.INFO)
        assert secret_token not in caplog.text

    asyncio.run(scenario())


def test_run_application_returns_if_client_stops_before_ready(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="scheduler")

    async def scenario() -> None:
        text = block_yaml("a", server_id=111, channels=(1001,), message="alpha", loop=60, send_on_start=True)
        result = parse_config_text(text)
        client = FakeDiscordClient({}, auto_ready=False)

        app_task = asyncio.create_task(
            run_application(
                result.servers,
                "token-value",
                config_path=tmp_path / "config.yaml",
                source_text=result.source_text,
                reload_interval=120.0,
                client_factory=lambda: client,
            )
        )
        await asyncio.sleep(0.05)
        assert not app_task.done()  # connected but not ready yet: schedulers are not started
        assert scheduler_tasks() == []

        await client.close()  # connection ends before READY
        await asyncio.wait_for(app_task, timeout=2.0)

        assert scheduler_tasks() == []
        assert client.close_count == 2
        assert log_records(caplog, contains="Discord client stopped before it became ready", level=logging.WARNING)
        assert log_records(caplog, contains="Scheduler manager started") == []

    asyncio.run(scenario())


def test_close_client_tolerates_errors_and_missing_close(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG, logger="scheduler")

    async def scenario() -> None:
        class BrokenClose:
            async def close(self) -> None:
                raise RuntimeError("socket already closed")

        await close_client(BrokenClose())
        assert log_records(caplog, contains="Error while closing the Discord client", level=logging.WARNING)
        await close_client(object())  # no close attribute -> no exception
        assert log_records(caplog, contains="Discord client closed", level=logging.INFO)

    asyncio.run(scenario())
