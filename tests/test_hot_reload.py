"""Tests for configuration hot reload (diffing, validation, watcher)."""

from __future__ import annotations

import asyncio
import logging
import random
import time
from pathlib import Path
from typing import Any

import pytest

from main import (
    ReloadSummary,
    SchedulerManager,
    format_reload_reply,
    load_config_file,
    parse_config_text,
)
from tests.helpers import (
    FAST_RETRY,
    FakeChannel,
    FakeClient,
    FakeGuild,
    FakeMember,
    FakePermissions,
    block_yaml,
    log_records,
    scheduler_tasks,
    wait_until,
    write_config,
)

A_BLOCK = block_yaml("a", server_id=111, channels=(1001,), message="alpha", loop=60, send_on_start=True)
B_BLOCK = block_yaml("b", server_id=222, channels=(2001,), message="beta", loop=120, send_on_start=True)
C_BLOCK = block_yaml("c", server_id=333, channels=(3001,), message="gamma", loop=300, send_on_start=True)
D_BLOCK = block_yaml("d", server_id=444, channels=(4001,), message="delta", loop=400, send_on_start=True)

CHANNEL_SERVERS = {1001: 111, 2001: 222, 3001: 333, 4001: 444}


def make_manager(tmp_path: Path, **overrides: Any) -> SchedulerManager:
    """Create a manager whose fake client can access every test channel."""
    guilds: dict[int, FakeGuild] = {}
    channels: dict[int, FakeChannel] = {}
    for channel_id, server_id in CHANNEL_SERVERS.items():
        guild = guilds.setdefault(server_id, FakeGuild(server_id, me=FakeMember(1000)))
        channels[channel_id] = FakeChannel(channel_id, guild)
    client = FakeClient(channels, user_id=1000)
    kwargs: dict[str, Any] = dict(
        config_path=tmp_path / "config.yaml",
        retry_policy=FAST_RETRY,
        channel_delay=(0.0, 0.0),
        rng_factory=lambda: random.Random(5),
    )
    kwargs.update(overrides)
    manager = SchedulerManager(client, **kwargs)
    manager.test_channels = channels  # type: ignore[attr-defined]  # convenience for assertions
    return manager


async def start_from_text(manager: SchedulerManager, text: str) -> None:
    result = parse_config_text(text)
    assert result.ok, [str(issue) for issue in result.errors] + [str(result.fatal_error)]
    await manager.start(result.servers, source_text=text, watch_interval=None)


def task_ids(tasks: dict[str, asyncio.Task[None] | None]) -> dict[str, int]:
    return {name: id(task) for name, task in tasks.items()}


# --------------------------------------------------------------------------- #
# Startup and diff-based reload
# --------------------------------------------------------------------------- #


def test_start_spawns_one_independent_task_per_block(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="scheduler")

    async def scenario() -> None:
        manager = make_manager(tmp_path)
        await start_from_text(manager, A_BLOCK + B_BLOCK)
        try:
            assert set(manager.blocks) == {"a", "b"}
            assert set(manager.running_blocks) == {"a", "b"}
            task_a = manager.task_for("a")
            task_b = manager.task_for("b")
            assert task_a is not None and task_b is not None
            assert task_a is not task_b
            assert task_a.get_name() == "scheduler:a"
            assert task_b.get_name() == "scheduler:b"
            assert not task_a.done() and not task_b.done()
            assert manager._watcher_task is None  # no watcher requested
            assert log_records(caplog, contains="Scheduler manager started with 2 server block(s)") 
        finally:
            await manager.stop()

        assert scheduler_tasks() == []
        assert manager.blocks == {}
        assert manager.running_blocks == {}

    asyncio.run(scenario())


def test_reload_restarts_only_changed_blocks_and_adds_removes_others(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="scheduler")

    async def scenario() -> None:
        manager = make_manager(tmp_path)
        await start_from_text(manager, A_BLOCK + B_BLOCK + C_BLOCK)
        task_a = manager.task_for("a")
        task_b = manager.task_for("b")
        task_c = manager.task_for("c")
        assert task_a and task_b and task_c
        old_b = manager.blocks["b"]

        # a: unchanged, b: loop changed, c: removed, d: added
        new_text = (
            A_BLOCK
            + block_yaml("b", server_id=222, channels=(2001,), message="beta", loop=30, send_on_start=True)
            + D_BLOCK
        )
        try:
            summary = await manager.apply_config_text(new_text, reason="unit-test")

            assert summary.rejected is False
            assert summary.added == ["d"]
            assert summary.updated == ["b"]
            assert summary.removed == ["c"]
            assert summary.restarted == []
            assert summary.unchanged == ["a"]
            assert summary.kept_previous == []
            assert summary.changed is True

            # Unchanged block: exact same task object, still running, same definition.
            assert manager.task_for("a") is task_a
            assert not task_a.done()
            assert manager.blocks["a"].message == "alpha"

            # Changed block: old task stopped, new task running with new settings.
            assert manager.task_for("b") is not task_b
            assert task_b.done()
            assert manager.task_for("b") is not None and not manager.task_for("b").done()  # type: ignore[union-attr]
            assert manager.blocks["b"].loop_minutes == 30.0
            assert manager.blocks["b"].message == old_b.message

            # Removed block: task stopped and forgotten.
            assert manager.task_for("c") is None
            assert task_c.done()
            assert "c" not in manager.blocks

            # Added block: new task running.
            task_d = manager.task_for("d")
            assert task_d is not None and not task_d.done()
            assert manager.blocks["d"].message == "delta"

            assert set(manager.blocks) == {"a", "b", "d"}
            assert set(manager.running_blocks) == {"a", "b", "d"}

            applied = log_records(caplog, contains="Configuration reload applied (unit-test)", level=logging.INFO)
            assert len(applied) == 1
            message = applied[0].getMessage()
            assert "added=[d]" in message
            assert "updated=[b]" in message
            assert "removed=[c]" in message
            assert "unchanged=[1]" in message
            # Lifecycle logs for the affected tasks only.
            assert len(log_records(caplog, contains="Started scheduler task for new block 'd'")) == 1
            assert len(log_records(caplog, contains="Restarted scheduler task for block 'b'")) == 1
            assert len(log_records(caplog, contains="Stopping scheduler task for block 'c' (removed from configuration)")) == 1
        finally:
            await manager.stop()

    asyncio.run(scenario())


def test_unchanged_block_keeps_its_timer_and_task_when_another_block_changes(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="scheduler")

    async def scenario() -> None:
        # Block "a" waits 0.6 minutes? No: 0.01 minutes = 0.6 seconds, send_on_start=False.
        # Block "b" sends immediately and is reconfigured halfway through a's interval.
        block_a = block_yaml("a", server_id=111, channels=(1001,), message="alpha", loop=0.01, send_on_start=False)
        text_v1 = block_a + B_BLOCK
        text_v2 = block_a + block_yaml(
            "b", server_id=222, channels=(2001,), message="beta-v2", loop=120, send_on_start=True
        )
        manager = make_manager(tmp_path)
        await start_from_text(manager, text_v1)
        task_a = manager.task_for("a")
        task_b = manager.task_for("b")
        channel_a: FakeChannel = manager.test_channels[1001]  # type: ignore[attr-defined]
        started = time.monotonic()
        try:
            await asyncio.sleep(0.3)
            assert channel_a.sent == []  # a's 0.6s timer has not elapsed yet

            summary = await manager.apply_config_text(text_v2)
            assert summary.updated == ["b"]
            assert summary.unchanged == ["a"]
            assert manager.task_for("a") is task_a  # untouched
            assert manager.task_for("b") is not task_b
            assert manager.blocks["b"].message == "beta-v2"

            # a must fire at ~0.6s from its ORIGINAL start, not ~0.6s after the reload
            # (which would be ~0.9s).  The reload happened at 0.3s, so a firing now
            # proves its timer was not reset.
            await wait_until(lambda: len(channel_a.sent) == 1, timeout=2.0, description="a's first delivery")
            elapsed = channel_a.send_times[0] - started
            assert 0.45 <= elapsed < 0.95, f"a fired at {elapsed:.3f}s, expected about 0.6s"

            # It was never restarted: still the same task and only one "starting" event for a.
            assert manager.task_for("a") is task_a
            start_logs_a = log_records(caplog, contains="Scheduler task starting", block="a")
            assert len(start_logs_a) == 1
            assert log_records(caplog, contains="Scheduler task starting", block="b")
        finally:
            await manager.stop()

    asyncio.run(scenario())


def test_reload_without_changes_keeps_every_task(tmp_path: Path) -> None:
    async def scenario() -> None:
        manager = make_manager(tmp_path)
        await start_from_text(manager, A_BLOCK + B_BLOCK)
        tasks = task_ids({name: manager.task_for(name) for name in ("a", "b")})
        try:
            summary = await manager.apply_config_text(A_BLOCK + B_BLOCK)
            assert summary.changed is False
            assert summary.added == summary.updated == summary.removed == summary.restarted == []
            assert summary.unchanged == ["a", "b"]
            assert summary.kept_previous == []
            assert summary.rejected is False
            assert task_ids({name: manager.task_for(name) for name in ("a", "b")}) == tasks
        finally:
            await manager.stop()

    asyncio.run(scenario())


# --------------------------------------------------------------------------- #
# Invalid reloads never break the running schedule
# --------------------------------------------------------------------------- #


def test_invalid_yaml_reload_is_rejected_and_running_tasks_survive(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="scheduler")

    async def scenario() -> None:
        manager = make_manager(tmp_path)
        await start_from_text(manager, A_BLOCK + B_BLOCK)
        before = task_ids({name: manager.task_for(name) for name in ("a", "b")})
        try:
            for broken_text in (
                "a: [unclosed\n",
                "",
                "just a string\n",
                "- not\n- a\n- mapping\n",
                "a:\n  server_id: 1\na:\n  server_id: 2\n",  # duplicate YAML key
            ):
                summary = await manager.apply_config_text(broken_text)
                assert isinstance(summary, ReloadSummary)
                assert summary.rejected is True
                assert summary.changed is False
                assert summary.message
                assert summary.added == summary.updated == summary.removed == []

                # Nothing changed: same task objects, still running, same config.
                assert task_ids({name: manager.task_for(name) for name in ("a", "b")}) == before
                assert all(not manager.task_for(name).done() for name in ("a", "b"))  # type: ignore[union-attr]
                assert set(manager.blocks) == {"a", "b"}

            rejected = log_records(caplog, contains="Configuration reload rejected", level=logging.ERROR)
            assert len(rejected) == 5
            assert "keeping 2 running block(s)" in rejected[0].getMessage()
            assert "invalid YAML" in rejected[0].getMessage()
            assert "configuration file is empty" in rejected[1].getMessage()
            assert "top level must be a mapping" in rejected[2].getMessage()
            assert "top level must be a mapping" in rejected[3].getMessage()
            assert "duplicate key" in rejected[4].getMessage()
        finally:
            await manager.stop()

    asyncio.run(scenario())


def test_reload_where_every_block_is_invalid_is_rejected(tmp_path: Path) -> None:
    async def scenario() -> None:
        manager = make_manager(tmp_path)
        await start_from_text(manager, A_BLOCK + B_BLOCK)
        task_a, task_b = manager.task_for("a"), manager.task_for("b")
        try:
            bad_text = (
                "a:\n  server_id: 111\n  channels: [1001]\n  message: hi\n  loop: -5\n  send_on_start: true\n"
                "b:\n  server_id: nope\n"
            )
            summary = await manager.apply_config_text(bad_text)
            assert summary.rejected is True
            assert "no valid server blocks" in summary.message
            assert summary.kept_previous == ["a", "b"]
            assert manager.task_for("a") is task_a and not task_a.done()  # type: ignore[union-attr]
            assert manager.task_for("b") is task_b and not task_b.done()  # type: ignore[union-attr]
            assert set(manager.blocks) == {"a", "b"}
        finally:
            await manager.stop()

    asyncio.run(scenario())


def test_invalid_block_keeps_previous_definition_while_other_blocks_apply(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="scheduler")

    async def scenario() -> None:
        manager = make_manager(tmp_path)
        await start_from_text(manager, A_BLOCK + B_BLOCK)
        task_a, task_b = manager.task_for("a"), manager.task_for("b")
        old_b = manager.blocks["b"]
        try:
            # "b" gets a typo (loop is not a number); "a" is unchanged.
            typo_text = A_BLOCK + block_yaml(
                "b", server_id=222, channels=(2001,), message="beta", loop="oops", send_on_start=True
            )
            summary = await manager.apply_config_text(typo_text)
            assert summary.rejected is False
            assert summary.changed is False
            assert summary.kept_previous == ["b"]
            assert summary.unchanged == ["a", "b"]
            assert manager.blocks["b"] == old_b  # previous valid definition is preserved
            assert manager.task_for("b") is task_b and not task_b.done()  # type: ignore[union-attr]
            assert manager.task_for("a") is task_a

            issue_logs = log_records(caplog, contains="Invalid server block in new configuration -> b:", level=logging.ERROR)
            assert len(issue_logs) == 1
            assert "'loop'" in issue_logs[0].getMessage()
            kept_logs = log_records(caplog, contains="keeping its previous configuration", level=logging.WARNING)
            assert len(kept_logs) == 1
            assert "'b'" in kept_logs[0].getMessage()

            # Fixing the typo (and changing the loop) restarts b, while a stays untouched.
            fixed_text = A_BLOCK + block_yaml(
                "b", server_id=222, channels=(2001,), message="beta", loop=5, send_on_start=True
            )
            summary2 = await manager.apply_config_text(fixed_text)
            assert summary2.changed is True
            assert summary2.updated == ["b"]
            assert summary2.unchanged == ["a"]
            assert summary2.kept_previous == []
            assert manager.task_for("b") is not task_b
            assert task_b.done()
            assert manager.blocks["b"].loop_minutes == 5.0
            assert manager.task_for("a") is task_a
        finally:
            await manager.stop()

    asyncio.run(scenario())


def test_new_invalid_block_is_skipped_while_valid_changes_apply(tmp_path: Path) -> None:
    async def scenario() -> None:
        manager = make_manager(tmp_path)
        await start_from_text(manager, A_BLOCK)
        task_a = manager.task_for("a")
        try:
            text = (
                A_BLOCK
                + "bad:\n  server_id: 999\n  channels: []\n  message: hi\n  loop: 1\n  send_on_start: true\n"
                + C_BLOCK
            )
            summary = await manager.apply_config_text(text)
            assert summary.rejected is False
            assert summary.added == ["c"]
            assert summary.unchanged == ["a"]
            assert summary.kept_previous == []
            assert "bad" not in manager.blocks
            assert manager.task_for("bad") is None
            assert manager.task_for("a") is task_a
            assert manager.task_for("c") is not None and not manager.task_for("c").done()  # type: ignore[union-attr]
        finally:
            await manager.stop()

    asyncio.run(scenario())


# --------------------------------------------------------------------------- #
# reload_from_file and the automatic watcher
# --------------------------------------------------------------------------- #


def test_reload_from_file_detects_changes_and_survives_broken_or_missing_files(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        config_path = tmp_path / "config.yaml"
        write_config(config_path, A_BLOCK + B_BLOCK)
        initial = load_config_file(config_path)
        assert initial.ok and initial.source_text is not None

        manager = make_manager(tmp_path)
        await manager.start(initial.servers, source_text=initial.source_text, watch_interval=None)
        try:
            task_a, task_b = manager.task_for("a"), manager.task_for("b")
            assert task_a and task_b

            # Unchanged file content -> no work, no reload.
            assert await manager.reload_from_file() is None
            assert manager.task_for("a") is task_a

            # Change b's interval, add c.
            v2 = (
                A_BLOCK
                + block_yaml("b", server_id=222, channels=(2001,), message="beta", loop=45, send_on_start=True)
                + C_BLOCK
            )
            write_config(config_path, v2)
            summary = await manager.reload_from_file()
            assert summary is not None
            assert summary.updated == ["b"] and summary.added == ["c"] and summary.unchanged == ["a"]
            task_c = manager.task_for("c")
            assert task_c is not None
            assert manager.task_for("a") is task_a
            assert manager.task_for("b") is not task_b and task_b.done()
            assert manager.blocks["b"].loop_minutes == 45.0

            # Same content again -> unchanged.
            assert await manager.reload_from_file() is None

            # Broken YAML -> rejected, tasks untouched.
            write_config(config_path, "b: [broken\n")
            rejected = await manager.reload_from_file()
            assert rejected is not None and rejected.rejected is True
            assert "invalid YAML" in rejected.message
            assert manager.task_for("a") is task_a
            assert manager.task_for("b") is not None and not manager.task_for("b").done()
            assert manager.task_for("c") is task_c

            # Still the same broken content -> not re-parsed on every tick (returns None).
            assert await manager.reload_from_file() is None
            assert not task_a.done() and not task_c.done()

            # The file is fixed (d added) -> watcher applies it again.
            write_config(config_path, v2 + D_BLOCK)
            fixed = await manager.reload_from_file()
            assert fixed is not None and fixed.rejected is False
            assert fixed.added == ["d"]
            assert fixed.unchanged == ["a", "b", "c"]

            # File temporarily missing -> rejected, nothing is stopped.
            config_path.unlink()
            missing = await manager.reload_from_file()
            assert missing is not None and missing.rejected is True
            assert "cannot read configuration file" in missing.message
            assert all(not manager.task_for(name).done() for name in ("a", "b", "c", "d"))  # type: ignore[union-attr]
            second_missing = await manager.reload_from_file()
            assert second_missing is not None and second_missing.rejected is True

            # File restored -> applied (d is removed again because it is absent).
            write_config(config_path, v2)
            restored = await manager.reload_from_file()
            assert restored is not None and restored.removed == ["d"]
            assert manager.task_for("d") is None
            assert manager.task_for("a") is task_a
        finally:
            await manager.stop()

    asyncio.run(scenario())


def test_force_reload_reports_unchanged_configuration(tmp_path: Path) -> None:
    async def scenario() -> None:
        config_path = tmp_path / "config.yaml"
        text = A_BLOCK + B_BLOCK
        write_config(config_path, text)
        initial = load_config_file(config_path)
        manager = make_manager(tmp_path)
        await manager.start(initial.servers, source_text=initial.source_text, watch_interval=None)
        try:
            task_a = manager.task_for("a")
            summary = await manager.reload_from_file(reason="command", force=True)
            assert summary is not None
            assert summary.rejected is False
            assert summary.changed is False
            assert summary.unchanged == ["a", "b"]
            assert manager.task_for("a") is task_a
            assert format_reload_reply(summary) == "Reload: no scheduling changes."
        finally:
            await manager.stop()

    asyncio.run(scenario())


def test_force_reload_revives_a_task_that_had_stopped(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="scheduler")

    async def scenario() -> None:
        guild = FakeGuild(555, me=FakeMember(1000))
        channel = FakeChannel(5001, guild, permissions=FakePermissions(view_channel=True, send_messages=False))
        client = FakeClient({5001: channel}, user_id=1000)
        config_path = tmp_path / "config.yaml"
        text = block_yaml("x", server_id=555, channels=(5001,), message="revived", loop=60, send_on_start=True)
        write_config(config_path, text)
        initial = load_config_file(config_path)

        manager = SchedulerManager(
            client,
            config_path=config_path,
            retry_policy=FAST_RETRY,
            channel_delay=(0.0, 0.0),
            rng_factory=lambda: random.Random(1),
        )
        await manager.start(initial.servers, source_text=initial.source_text, watch_interval=None)
        try:
            # At startup the channel is not writable, so the task validates, gives up and stops.
            await wait_until(
                lambda: manager.task_for("x") is not None and manager.task_for("x").done(),  # type: ignore[union-attr]
                description="task stopping after channel validation",
            )
            assert channel.sent == []
            stopped_task = manager.task_for("x")

            # Permissions are fixed in Discord; an unchanged file is reloaded with force
            # (!reload) and the stopped block gets a fresh task that validates again.
            channel._permissions = FakePermissions(view_channel=True, send_messages=True)
            summary = await manager.reload_from_file(reason="command", force=True)
            assert summary is not None
            assert summary.rejected is False
            assert summary.restarted == ["x"]
            assert summary.changed is True
            new_task = manager.task_for("x")
            assert new_task is not None and new_task is not stopped_task and not new_task.done()

            await wait_until(lambda: channel.sent == ["revived"], description="revived delivery")
            assert log_records(caplog, contains="Restarted stopped scheduler task for unchanged block 'x'")
        finally:
            await manager.stop()

    asyncio.run(scenario())


def test_watcher_detects_file_changes_and_ignores_temporary_breakage(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="scheduler")

    async def scenario() -> None:
        config_path = tmp_path / "config.yaml"
        write_config(config_path, A_BLOCK + B_BLOCK)
        initial = load_config_file(config_path)
        manager = make_manager(tmp_path)
        await manager.start(initial.servers, source_text=initial.source_text, watch_interval=0.05)
        try:
            watcher = manager._watcher_task
            assert watcher is not None and not watcher.done()
            assert watcher.get_name() == "config-watcher"
            await wait_until(
                lambda: bool(log_records(caplog, contains="Configuration watcher started")),
                timeout=2.0,
                description="watcher startup log",
            )

            task_a = manager.task_for("a")
            task_b = manager.task_for("b")

            # 1. Automatic detection of an updated and an added block.
            v2 = (
                A_BLOCK
                + block_yaml("b", server_id=222, channels=(2001,), message="beta-2", loop=90, send_on_start=True)
                + C_BLOCK
            )
            config_path.write_text(v2, encoding="utf-8")
            await wait_until(
                lambda: manager.task_for("c") is not None and manager.task_for("b") is not task_b,
                timeout=3.0,
                description="watcher applying changed/added blocks",
            )
            assert manager.task_for("a") is task_a
            assert task_b.done()  # type: ignore[union-attr]
            assert manager.blocks["b"].message == "beta-2" and manager.blocks["b"].loop_minutes == 90.0
            assert "c" in manager.blocks
            task_b2 = manager.task_for("b")
            task_c = manager.task_for("c")
            assert log_records(caplog, contains="Configuration reload applied (auto-reload)", level=logging.INFO)

            # 2. Temporarily invalid YAML: rejected, everything keeps running, watcher alive.
            config_path.write_text("a: [broken\n", encoding="utf-8")
            await wait_until(
                lambda: bool(log_records(caplog, contains="rejected (auto-reload)", level=logging.ERROR)),
                timeout=3.0,
                description="watcher reporting the broken file",
            )
            assert not watcher.done()
            assert manager.task_for("a") is task_a and not task_a.done()  # type: ignore[union-attr]
            assert manager.task_for("b") is task_b2 and not task_b2.done()  # type: ignore[union-attr]
            assert manager.task_for("c") is task_c and not task_c.done()  # type: ignore[union-attr]
            assert set(manager.blocks) == {"a", "b", "c"}

            # 3. File fixed and extended: the watcher keeps working after the error.
            v3 = v2 + D_BLOCK
            write_config(config_path, v3)
            await wait_until(
                lambda: manager.task_for("d") is not None,
                timeout=3.0,
                description="watcher applying the fixed file",
            )
            assert manager.task_for("a") is task_a  # still never restarted
            assert "d" in manager.blocks

            # 4. Block removal is detected automatically too.
            write_config(config_path, A_BLOCK)
            await wait_until(
                lambda: set(manager.blocks) == {"a"},
                timeout=3.0,
                description="watcher applying block removals",
            )
            assert manager.task_for("b") is None and manager.task_for("c") is None and manager.task_for("d") is None
            assert manager.task_for("a") is task_a and not task_a.done()  # type: ignore[union-attr]
        finally:
            await manager.stop()

        assert watcher.done()
        assert scheduler_tasks() == []
        assert log_records(caplog, contains="Configuration watcher stopped")
        assert log_records(caplog, contains="Scheduler manager stopped")

    asyncio.run(scenario())


# --------------------------------------------------------------------------- #
# Reply formatting
# --------------------------------------------------------------------------- #


def test_format_reload_reply_variants() -> None:
    assert format_reload_reply(None) == "Reload: no changes."

    rejected = ReloadSummary(rejected=True, message="invalid YAML: bad")
    assert format_reload_reply(rejected) == "Reload rejected (current schedule kept): invalid YAML: bad"

    unchanged = ReloadSummary(unchanged=["a"])
    assert format_reload_reply(unchanged) == "Reload: no scheduling changes."

    unchanged_with_kept = ReloadSummary(unchanged=["a", "b"], kept_previous=["b"])
    assert "Invalid block(s) kept at previous configuration: b" in format_reload_reply(unchanged_with_kept)

    changed = ReloadSummary(added=["d"], updated=["b"], removed=["c"], restarted=["e"], unchanged=["a"])
    assert format_reload_reply(changed) == "Reload applied -> added: d; updated: b; removed: c; restarted: e"

    changed_with_kept = ReloadSummary(updated=["b"], kept_previous=["x"])
    assert format_reload_reply(changed_with_kept) == "Reload applied -> updated: b (invalid, kept previous: x)"
