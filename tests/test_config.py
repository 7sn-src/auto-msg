"""Tests for configuration parsing and validation."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from main import (
    MAX_MESSAGE_LENGTH,
    MAX_SNOWFLAKE,
    ConfigValidationResult,
    load_config_file,
    parse_config_text,
    report_config_result,
    validate_config,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def valid_block(**overrides: object) -> dict[str, object]:
    block: dict[str, object] = {
        "server_id": 111111111111111111,
        "channels": [222222222222222222, 333333333333333333],
        "message": "hello world",
        "loop": 60,
        "send_on_start": False,
    }
    block.update(overrides)
    return block


def single_block(**overrides: object) -> ConfigValidationResult:
    return validate_config({"server-1": valid_block(**overrides)})


# --------------------------------------------------------------------------- #
# Valid configurations
# --------------------------------------------------------------------------- #


def test_valid_config_keeps_all_blocks_and_values() -> None:
    text = (
        "server-1:\n"
        "  server_id: 123456789012345678\n"
        "  channels:\n"
        "    - 238000000000000000\n"
        "    - 239000000000000000\n"
        "  message: \"hi lol\"\n"
        "  loop: 60\n"
        "  send_on_start: false\n"
        "server-2:\n"
        "  server_id: 234567890123456789\n"
        "  channels:\n"
        "    - 248000000000000000\n"
        "  message: \"hello again\"\n"
        "  loop: 120\n"
        "  send_on_start: true\n"
    )
    result = parse_config_text(text)

    assert result.ok and result.fatal_error is None
    assert result.errors == [] and result.warnings == []
    assert list(result.servers) == ["server-1", "server-2"]

    first = result.servers["server-1"]
    assert first.name == "server-1"
    assert first.server_id == 123456789012345678
    assert first.channels == (238000000000000000, 239000000000000000)
    assert first.message == "hi lol"
    assert first.loop_minutes == 60.0
    assert first.loop_seconds == 3600.0
    assert first.send_on_start is False

    second = result.servers["server-2"]
    assert second.server_id == 234567890123456789
    assert second.channels == (248000000000000000,)
    assert second.message == "hello again"
    assert second.loop_minutes == 120.0
    assert second.loop_seconds == 7200.0
    assert second.send_on_start is True
    assert result.source_text == text


def test_unlimited_number_of_blocks_are_supported() -> None:
    data = {f"server-{index}": valid_block(server_id=1000 + index, loop=index + 1) for index in range(50)}
    result = validate_config(data)

    assert result.ok
    assert result.errors == []
    assert len(result.servers) == 50
    assert list(result.servers) == [f"server-{index}" for index in range(50)]
    assert result.servers["server-49"].loop_minutes == 50.0


def test_loop_accepts_fractions_and_integers_as_minutes() -> None:
    result = validate_config(
        {
            "fraction": valid_block(loop=0.5),
            "integer": valid_block(loop=2),
            "float": valid_block(loop=1.25),
        }
    )
    assert result.ok
    assert result.servers["fraction"].loop_minutes == 0.5
    assert result.servers["fraction"].loop_seconds == 30.0
    assert result.servers["integer"].loop_minutes == 2.0
    assert isinstance(result.servers["integer"].loop_minutes, float)
    assert result.servers["float"].loop_seconds == 75.0


def test_message_at_discord_limit_is_accepted() -> None:
    message = "x" * MAX_MESSAGE_LENGTH
    result = single_block(message=message)
    assert result.ok
    assert result.servers["server-1"].message == message


def test_send_on_start_true_and_false_are_accepted() -> None:
    assert single_block(send_on_start=True).servers["server-1"].send_on_start is True
    assert single_block(send_on_start=False).servers["server-1"].send_on_start is False


def test_duplicate_channels_are_removed_with_warning() -> None:
    result = single_block(channels=[222222222222222222, 333333333333333333, 222222222222222222])
    assert result.ok
    assert result.servers["server-1"].channels == (222222222222222222, 333333333333333333)
    assert result.errors == []
    assert len(result.warnings) == 1
    assert "listed more than once" in result.warnings[0]


def test_unknown_keys_produce_warning_but_block_stays_valid() -> None:
    block = valid_block()
    block["priority"] = 5
    block["note"] = "ignored"
    result = validate_config({"server-1": block})
    assert result.ok
    assert result.errors == []
    assert any("unknown key(s): note, priority" in warning for warning in result.warnings)


def test_block_names_are_trimmed() -> None:
    result = validate_config({"  server-1  ": valid_block()})
    assert result.ok
    assert list(result.servers) == ["server-1"]


def test_sample_config_file_in_repository_is_valid() -> None:
    result = load_config_file(PROJECT_ROOT / "config.yaml")
    assert result.ok, [str(issue) for issue in result.errors] + [str(result.fatal_error)]
    assert result.errors == []
    assert set(result.servers) == {"server-1", "server-2"}
    assert result.servers["server-2"].send_on_start is True


# --------------------------------------------------------------------------- #
# Invalid blocks
# --------------------------------------------------------------------------- #


def test_missing_required_keys_are_all_reported() -> None:
    result = validate_config({"server-1": {"server_id": 111, "channels": [222]}})
    assert not result.ok
    assert result.servers == {}
    assert len(result.errors) == 1
    issue = result.errors[0]
    assert issue.block == "server-1"
    for key in ("message", "loop", "send_on_start"):
        assert f"missing required key '{key}'" in issue.message
    assert "server_id" not in issue.message
    assert "channels" not in issue.message


@pytest.mark.parametrize(
    ("server_id", "expected"),
    [
        ("123456789012345678", "must be an integer Discord ID"),
        ("not-a-number", "must be an integer Discord ID"),
        (123456789012345678.0, "must be an integer Discord ID"),
        (True, "must be an integer Discord ID"),
        (None, "must be an integer Discord ID"),
        ([123], "must be an integer Discord ID"),
        (0, "positive 64-bit Discord ID"),
        (-123456789012345678, "positive 64-bit Discord ID"),
        (MAX_SNOWFLAKE + 1, "positive 64-bit Discord ID"),
    ],
)
def test_invalid_server_id_is_rejected(server_id: object, expected: str) -> None:
    result = single_block(server_id=server_id)
    assert result.servers == {}
    assert len(result.errors) == 1
    assert result.errors[0].block == "server-1"
    assert expected in result.errors[0].message
    assert "'server_id'" in result.errors[0].message


def test_quoted_server_id_gets_helpful_hint() -> None:
    result = single_block(server_id="123456789012345678")
    assert "write IDs as unquoted integers" in result.errors[0].message


@pytest.mark.parametrize(
    ("channels", "expected"),
    [
        ([], "must contain at least one channel ID"),
        ("222222222222222222", "must be a list of channel IDs"),
        (222222222222222222, "must be a list of channel IDs"),
        ({"first": 222222222222222222}, "must be a list of channel IDs"),
        (None, "must be a list of channel IDs"),
        ([222222222222222222, "333333333333333333"], "'channels[1]'"),
        ([222222222222222222, 333.0], "'channels[1]'"),
        ([222222222222222222, False], "'channels[1]'"),
        ([222222222222222222, 0], "'channels[1]'"),
        ([-5], "'channels[0]'"),
        ([222222222222222222, MAX_SNOWFLAKE + 1], "'channels[1]'"),
    ],
)
def test_invalid_channels_are_rejected(channels: object, expected: str) -> None:
    result = single_block(channels=channels)
    assert result.servers == {}
    assert len(result.errors) == 1
    assert expected in result.errors[0].message


@pytest.mark.parametrize(
    ("loop", "expected"),
    [
        (0, "greater than 0"),
        (-5, "greater than 0"),
        (-0.001, "greater than 0"),
        ("60", "positive number of minutes"),
        ("abc", "positive number of minutes"),
        (True, "positive number of minutes"),
        (False, "positive number of minutes"),
        (None, "positive number of minutes"),
        ([60], "positive number of minutes"),
        (float("nan"), "finite number of minutes"),
        (float("inf"), "finite number of minutes"),
        (float("-inf"), "finite number of minutes"),
    ],
)
def test_invalid_loop_is_rejected(loop: object, expected: str) -> None:
    result = single_block(loop=loop)
    assert result.servers == {}
    assert len(result.errors) == 1
    assert "'loop'" in result.errors[0].message
    assert expected in result.errors[0].message


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("", "must not be empty"),
        ("   \n\t ", "must not be empty"),
        ("x" * (MAX_MESSAGE_LENGTH + 1), "at most 2000 characters"),
        (123, "must be a string"),
        (None, "must be a string"),
        (["hi"], "must be a string"),
        (True, "must be a string"),
    ],
)
def test_invalid_message_is_rejected(message: object, expected: str) -> None:
    result = single_block(message=message)
    assert result.servers == {}
    assert len(result.errors) == 1
    assert "'message'" in result.errors[0].message
    assert expected in result.errors[0].message


@pytest.mark.parametrize("value", ["true", "false", "yes", 1, 0, None, [True]])
def test_invalid_send_on_start_is_rejected(value: object) -> None:
    result = single_block(send_on_start=value)
    assert result.servers == {}
    assert len(result.errors) == 1
    assert "'send_on_start' must be a boolean" in result.errors[0].message


def test_block_must_be_a_mapping() -> None:
    result = validate_config({"server-1": "just a string", "server-2": [1, 2, 3]})
    assert result.servers == {}
    assert len(result.errors) == 2
    assert "expected a mapping of settings, got str" in result.errors[0].message
    assert "expected a mapping of settings, got list" in result.errors[1].message


def test_multiple_problems_in_one_block_are_reported_together() -> None:
    result = validate_config(
        {
            "broken": {
                "server_id": "abc",
                "channels": [],
                "message": "   ",
                "loop": -1,
                "send_on_start": "yes",
            }
        }
    )
    assert result.errors and len(result.errors) == 1
    message = result.errors[0].message
    assert "'server_id'" in message
    assert "'channels'" in message
    assert "'message'" in message
    assert "'loop'" in message
    assert "'send_on_start'" in message


def test_invalid_blocks_are_skipped_while_valid_blocks_are_kept() -> None:
    result = validate_config(
        {
            "good-1": valid_block(),
            "bad-server-id": valid_block(server_id="nope"),
            "bad-loop": valid_block(loop=0),
            "bad-channels": valid_block(channels=[]),
            "bad-message": valid_block(message=""),
            "bad-flag": valid_block(send_on_start="yes"),
            "not-a-mapping": 42,
            "good-2": valid_block(loop=5, send_on_start=True),
        }
    )
    assert result.ok
    assert result.fatal_error is None
    assert list(result.servers) == ["good-1", "good-2"]
    assert {issue.block for issue in result.errors} == {
        "bad-server-id",
        "bad-loop",
        "bad-channels",
        "bad-message",
        "bad-flag",
        "not-a-mapping",
    }
    for issue in result.errors:
        assert issue.block in issue.message or issue.block in str(issue)


def test_non_string_and_empty_block_names_are_rejected() -> None:
    result = validate_config({123: valid_block(), "": valid_block(), "   ": valid_block(), None: valid_block()})
    assert result.servers == {}
    assert len(result.errors) == 4
    assert all("block names must be non-empty strings" in issue.message for issue in result.errors)


def test_duplicate_block_name_after_trimming_is_rejected() -> None:
    result = validate_config({" server-1 ": valid_block(), "server-1": valid_block(loop=5)})
    assert result.ok
    assert list(result.servers) == ["server-1"]
    assert result.servers["server-1"].loop_minutes == 60.0
    assert len(result.errors) == 1
    assert "duplicate block name" in result.errors[0].message


# --------------------------------------------------------------------------- #
# Document-level (fatal) problems
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("text", ["", "   \n\t\n", "# only a comment\n"])
def test_empty_file_is_fatal(text: str) -> None:
    result = parse_config_text(text)
    assert not result.ok
    assert result.fatal_error is not None
    assert "empty" in result.fatal_error


@pytest.mark.parametrize("text", ["[]", "- a\n- b\n", "just a string", "42"])
def test_non_mapping_top_level_is_fatal(text: str) -> None:
    result = parse_config_text(text)
    assert not result.ok
    assert result.fatal_error is not None
    assert "top level must be a mapping" in result.fatal_error


def test_empty_mapping_is_fatal() -> None:
    result = validate_config({})
    assert not result.ok
    assert result.fatal_error == "configuration contains no server blocks"
    assert validate_config(None).fatal_error == "configuration file is empty"


def test_invalid_yaml_syntax_is_fatal_and_reported_compactly() -> None:
    result = parse_config_text("server-1:\n  server_id: 1\n  channels: [1001\n")
    assert not result.ok
    assert result.servers == {}
    assert result.fatal_error is not None
    assert result.fatal_error.startswith("invalid YAML:")
    assert "\n" not in result.fatal_error
    assert "invalid YAML" in str(result)
    assert result.source_text is not None


def test_duplicate_yaml_keys_are_rejected() -> None:
    text = (
        "server-1:\n"
        "  server_id: 1\n"
        "  channels: [2]\n"
        "  message: hi\n"
        "  loop: 1\n"
        "  send_on_start: false\n"
        "server-1:\n"
        "  server_id: 3\n"
        "  channels: [4]\n"
        "  message: hey\n"
        "  loop: 2\n"
        "  send_on_start: true\n"
    )
    result = parse_config_text(text)
    assert not result.ok
    assert result.fatal_error is not None
    assert "invalid YAML" in result.fatal_error
    assert "duplicate key 'server-1'" in result.fatal_error


# --------------------------------------------------------------------------- #
# File loading and reporting
# --------------------------------------------------------------------------- #


def test_load_config_file_reads_valid_file_with_bom(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(
        "server-1:\n"
        "  server_id: 1\n"
        "  channels: [2]\n"
        "  message: hi\n"
        "  loop: 1\n"
        "  send_on_start: false\n",
        encoding="utf-8-sig",
    )
    result = load_config_file(path)
    assert result.ok
    assert result.servers["server-1"].server_id == 1
    assert result.source_text is not None


def test_load_config_file_missing_or_unreadable(tmp_path: Path) -> None:
    missing = load_config_file(tmp_path / "does-not-exist.yaml")
    assert missing.fatal_error is not None
    assert "not found" in missing.fatal_error

    directory = load_config_file(tmp_path)
    assert directory.fatal_error is not None
    assert "cannot read configuration file" in directory.fatal_error


def test_report_config_result_logs_warnings_errors_and_fatal(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="scheduler")
    result = validate_config(
        {
            "ok": {"server_id": 1, "channels": [2, 2], "message": "hi", "loop": 1, "send_on_start": False, "x": 1},
            "bad": {"server_id": "x"},
        }
    )
    report_config_result(result)

    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert any("listed more than once" in message for message in warnings)
    assert any("unknown key(s): x" in message for message in warnings)
    assert any("Invalid server block skipped -> bad:" in message for message in errors)

    caplog.clear()
    fatal = parse_config_text("server-1: [oops")
    report_config_result(fatal)
    assert any("Configuration error: invalid YAML" in r.getMessage() for r in caplog.records)
