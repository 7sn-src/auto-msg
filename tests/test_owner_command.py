"""Tests for the owner-only ``!reload`` command."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from main import (
    handle_owner_reload_command,
    is_owner_reload_command,
    load_config_file,
    run_application,
)
from tests.helpers import (
    FakeDiscordClient,
    FakeChannel,
    FakeGuild,
    FakeMember,
    block_yaml,
    log_records,
    make_forbidden,
    scheduler_tasks,
    wait_until,
    write_config,
)
from tests.test_hot_reload import A_BLOCK, B_BLOCK, make_manager

OWNER_ID = 777


class FakeReplyChannel:
    """Channel used for the bot's confirmation reply to !reload."""

    def __init__(self, fail_with: BaseException | None = None) -> None:
        self.replies: list[str] = []
        self.fail_with = fail_with

    async def send(self, content: str) -> Any:
        if self.fail_with is not None:
            raise self.fail_with
        self.replies.append(content)
        return SimpleNamespace(id=len(self.replies), content=content)


def make_message(
    *,
    author_id: int = OWNER_ID,
    content: str = "!reload",
    channel: Any = None,
    message_id: int = 42,
) -> Any:
    return SimpleNamespace(
        id=message_id,
        author=SimpleNamespace(id=author_id),
        content=content,
        channel=channel if channel is not None else FakeReplyChannel(),
    )


# --------------------------------------------------------------------------- #
# Command matching / owner restriction
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("author_id", "content", "owner_id", "expected"),
    [
        (OWNER_ID, "!reload", OWNER_ID, True),
        (OWNER_ID, "  !reload  ", OWNER_ID, True),
        (OWNER_ID, "!reload\n", OWNER_ID, True),
        (OWNER_ID + 1, "!reload", OWNER_ID, False),  # different user
        (OWNER_ID, "!reload please", OWNER_ID, False),
        (OWNER_ID, "reload", OWNER_ID, False),
        (OWNER_ID, "!RELOAD", OWNER_ID, False),
        (OWNER_ID, "hello !reload", OWNER_ID, False),
        (OWNER_ID, "", OWNER_ID, False),
        (OWNER_ID, "!reload", None, False),  # command disabled
        (0, "!reload", 0, False),  # 0 is not a valid owner id
    ],
)
def test_is_owner_reload_command(author_id: int, content: str, owner_id: int | None, expected: bool) -> None:
    message = make_message(author_id=author_id, content=content)
    assert is_owner_reload_command(message, owner_id) is expected


def test_is_owner_reload_command_is_defensive_about_message_shape() -> None:
    assert is_owner_reload_command(SimpleNamespace(), OWNER_ID) is False
    assert is_owner_reload_command(SimpleNamespace(author=None, content="!reload"), OWNER_ID) is False
    assert is_owner_reload_command(SimpleNamespace(author=SimpleNamespace(id=OWNER_ID), content=None), OWNER_ID) is False
    assert is_owner_reload_command(SimpleNamespace(author=SimpleNamespace(id=OWNER_ID), content=123), OWNER_ID) is False


# --------------------------------------------------------------------------- #
# Handling the command
# --------------------------------------------------------------------------- #


def test_owner_reload_applies_file_changes_and_replies(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="scheduler")

    async def scenario() -> None:
        config_path = tmp_path / "config.yaml"
        write_config(config_path, A_BLOCK)
        initial = load_config_file(config_path)
        manager = make_manager(tmp_path)
        await manager.start(initial.servers, source_text=initial.source_text, watch_interval=None)
        try:
            task_a = manager.task_for("a")
            assert task_a is not None

            changed_a = block_yaml("a", server_id=111, channels=(1001,), message="alpha-v2", loop=60, send_on_start=True)
            write_config(config_path, changed_a + B_BLOCK)

            reply_channel = FakeReplyChannel()
            message = make_message(channel=reply_channel)
            await handle_owner_reload_command(manager, message, owner_id=OWNER_ID)

            assert reply_channel.replies == ["Reload applied -> added: b; updated: a"]
            assert manager.task_for("a") is not task_a and task_a.done()
            task_b = manager.task_for("b")
            assert task_b is not None and not task_b.done()
            assert manager.blocks["a"].message == "alpha-v2"
            assert manager.blocks["b"].message == "beta"

            received = log_records(caplog, contains="Owner reload command received", level=logging.INFO)
            assert len(received) == 1
            result_log = log_records(caplog, contains="Owner reload command result", level=logging.INFO)
            assert len(result_log) == 1
            assert "added: b; updated: a" in result_log[0].getMessage()
            assert log_records(caplog, contains="Configuration reload applied (command)", level=logging.INFO)
        finally:
            await manager.stop()

    asyncio.run(scenario())


def test_messages_from_other_users_or_with_other_content_are_ignored(tmp_path: Path) -> None:
    async def scenario() -> None:
        config_path = tmp_path / "config.yaml"
        write_config(config_path, A_BLOCK)
        initial = load_config_file(config_path)
        manager = make_manager(tmp_path)
        await manager.start(initial.servers, source_text=initial.source_text, watch_interval=None)
        try:
            task_a = manager.task_for("a")
            # The file changes on disk, but no valid owner command is sent.
            write_config(config_path, A_BLOCK + B_BLOCK)

            for message in (
                make_message(author_id=OWNER_ID + 1, channel=FakeReplyChannel()),
                make_message(author_id=OWNER_ID, content="!reload now", channel=FakeReplyChannel()),
                make_message(author_id=OWNER_ID, content="hello", channel=FakeReplyChannel()),
                make_message(author_id=0, channel=FakeReplyChannel()),
            ):
                await handle_owner_reload_command(manager, message, owner_id=OWNER_ID)
                assert message.channel.replies == []

            # Nothing was reloaded and the reply channel stayed silent.
            assert manager.task_for("a") is task_a
            assert manager.task_for("b") is None
            assert set(manager.blocks) == {"a"}

            # With OWNER_ID unset the command is disabled even for the same message.
            owner_message = make_message(channel=FakeReplyChannel())
            await handle_owner_reload_command(manager, owner_message, owner_id=None)
            assert owner_message.channel.replies == []
            assert manager.task_for("b") is None
        finally:
            await manager.stop()

    asyncio.run(scenario())


def test_owner_reload_with_invalid_file_is_rejected_and_reports_error(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="scheduler")

    async def scenario() -> None:
        config_path = tmp_path / "config.yaml"
        write_config(config_path, A_BLOCK)
        initial = load_config_file(config_path)
        manager = make_manager(tmp_path)
        await manager.start(initial.servers, source_text=initial.source_text, watch_interval=None)
        try:
            task_a = manager.task_for("a")
            write_config(config_path, "a: [broken\n")
            reply_channel = FakeReplyChannel()
            await handle_owner_reload_command(manager, make_message(channel=reply_channel), owner_id=OWNER_ID)

            assert len(reply_channel.replies) == 1
            reply = reply_channel.replies[0]
            assert reply.startswith("Reload rejected (current schedule kept): invalid YAML")
            assert manager.task_for("a") is task_a and not task_a.done()  # type: ignore[union-attr]
            assert set(manager.blocks) == {"a"}
            assert log_records(caplog, contains="Owner reload command received")
        finally:
            await manager.stop()

    asyncio.run(scenario())


def test_failure_to_send_confirmation_reply_is_only_logged(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="scheduler")

    async def scenario() -> None:
        config_path = tmp_path / "config.yaml"
        write_config(config_path, A_BLOCK)
        initial = load_config_file(config_path)
        manager = make_manager(tmp_path)
        await manager.start(initial.servers, source_text=initial.source_text, watch_interval=None)
        try:
            write_config(config_path, A_BLOCK + B_BLOCK)
            reply_channel = FakeReplyChannel(fail_with=make_forbidden("Cannot send messages in this channel"))
            await handle_owner_reload_command(manager, make_message(channel=reply_channel), owner_id=OWNER_ID)

            # The reload itself succeeded even though the confirmation could not be posted.
            assert manager.task_for("b") is not None and not manager.task_for("b").done()  # type: ignore[union-attr]
            assert reply_channel.replies == []
            warnings = log_records(caplog, contains="Could not deliver the reload confirmation", level=logging.WARNING)
            assert len(warnings) == 1
            assert "HTTP 403" in warnings[0].getMessage()
        finally:
            await manager.stop()

    asyncio.run(scenario())


# --------------------------------------------------------------------------- #
# End-to-end through run_application
# --------------------------------------------------------------------------- #


def test_on_message_handler_is_wired_up_in_run_application(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="scheduler")

    async def scenario() -> None:
        config_path = tmp_path / "config.yaml"
        write_config(config_path, block_yaml("x", server_id=555, channels=(5001,), message="first", loop=60, send_on_start=True))
        initial = load_config_file(config_path)
        assert initial.ok and initial.source_text is not None and "x" in initial.servers

        guild = FakeGuild(555, me=FakeMember(1000))
        channel = FakeChannel(5001, guild)
        client = FakeDiscordClient({5001: channel}, user_id=1000)
        secret_token = "super-secret-user-token-value"

        app_task = asyncio.create_task(
            run_application(
                initial.servers,
                secret_token,
                config_path=config_path,
                source_text=initial.source_text,
                owner_id=OWNER_ID,
                reload_interval=120.0,
                channel_delay=(0.0, 0.0),
                client_factory=lambda: client,
            )
        )
        try:
            await wait_until(lambda: channel.sent == ["first"], description="initial delivery")
            on_message = client.handlers["on_message"]

            # 1. A message from a non-owner is ignored (even with the right text).
            write_config(
                config_path,
                block_yaml("x", server_id=555, channels=(5001,), message="second", loop=60, send_on_start=True)
                + block_yaml("y", server_id=555, channels=(5001,), message="why", loop=60, send_on_start=False),
            )
            intruder_reply = FakeReplyChannel()
            await on_message(make_message(author_id=OWNER_ID + 1, channel=intruder_reply))
            assert intruder_reply.replies == []
            await asyncio.sleep(0.05)
            assert channel.sent == ["first"]  # no reload happened

            # 2. The owner's !reload applies the change and replies in the same channel.
            owner_reply = FakeReplyChannel()
            await on_message(make_message(channel=owner_reply))
            assert len(owner_reply.replies) == 1
            assert "added: y" in owner_reply.replies[0]
            assert "updated: x" in owner_reply.replies[0]

            await wait_until(lambda: "second" in channel.sent, description="updated block delivery")
            assert channel.sent[0] == "first"
            assert manager_task_names()  # scheduler tasks for x and y are alive
        finally:
            app_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await app_task

        assert client.close_count == 1
        assert scheduler_tasks() == []
        assert secret_token not in caplog.text
        assert all(secret_token not in record.getMessage() for record in caplog.records)

    def manager_task_names() -> list[str]:
        return [task.get_name() for task in scheduler_tasks() if task.get_name().startswith("scheduler:")]

    asyncio.run(scenario())
