"""Tests for environment handling, credential safety and the CLI entry point."""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any

import discord
import pytest

import main
from main import (
    DEFAULT_RELOAD_INTERVAL,
    MAX_RELOAD_INTERVAL,
    MIN_RELOAD_INTERVAL,
    build_arg_parser,
    create_discord_client,
    get_discord_token,
    get_owner_id,
    load_environment,
    main as cli_main,
    parse_owner_id,
)
from tests.helpers import block_yaml, write_config

SECRET_TOKEN = "super-secret-user-token-should-never-be-logged"


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #


def run_cli(
    monkeypatch: pytest.MonkeyPatch,
    argv: list[str],
) -> tuple[int, dict[str, str | None]]:
    """Run ``main(argv)`` with DISCORD_TOKEN/OWNER_ID isolated from the real environment.

    ``load_dotenv`` writes directly into ``os.environ``; the monkeypatch context
    restores the environment afterwards so the token cannot leak between tests.
    Returns the exit code and the values the variables had right after the call.
    """
    with monkeypatch.context() as patch:
        patch.delenv("DISCORD_TOKEN", raising=False)
        patch.delenv("OWNER_ID", raising=False)
        patch.delenv("TOKEN_SOURCE", raising=False)
        code = cli_main(argv)
        seen = {name: os.environ.get(name) for name in ("DISCORD_TOKEN", "OWNER_ID")}
    return code, seen


def make_config(tmp_path: Path, text: str | None = None) -> Path:
    path = tmp_path / "config.yaml"
    if text is None:
        text = block_yaml("server-1", server_id=111, channels=(1001, 1002), message="hello", loop=60, send_on_start=True)
    write_config(path, text)
    return path


def make_env_file(tmp_path: Path, content: str) -> Path:
    path = tmp_path / "test.env"
    path.write_text(content, encoding="utf-8")
    return path


class FakeRunApplication:
    """Replacement for ``main.run_application`` that records its arguments."""

    def __init__(self, exc: BaseException | None = None) -> None:
        self.calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
        self.exc = exc

    async def __call__(self, *args: Any, **kwargs: Any) -> None:
        self.calls.append((args, kwargs))
        if self.exc is not None:
            raise self.exc


# --------------------------------------------------------------------------- #
# Environment helpers
# --------------------------------------------------------------------------- #


def test_load_environment_reads_token_and_owner_from_env_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env_file = make_env_file(tmp_path, f"DISCORD_TOKEN={SECRET_TOKEN}\nOWNER_ID=123456789012345678\n")
    monkeypatch.delenv("DISCORD_TOKEN", raising=False)
    monkeypatch.delenv("OWNER_ID", raising=False)
    try:
        load_environment(env_file)
        assert os.environ["DISCORD_TOKEN"] == SECRET_TOKEN
        assert get_discord_token() == SECRET_TOKEN
        assert get_owner_id() == 123456789012345678
    finally:
        os.environ.pop("DISCORD_TOKEN", None)
        os.environ.pop("OWNER_ID", None)


def test_existing_environment_variables_win_over_env_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env_file = make_env_file(tmp_path, "DISCORD_TOKEN=from-file\nOWNER_ID=222\n")
    monkeypatch.setenv("DISCORD_TOKEN", "from-environment")
    monkeypatch.delenv("OWNER_ID", raising=False)
    # Simulate a real process environment variable surviving load_dotenv.
    os.environ["OWNER_ID"] = "111"
    try:
        load_environment(env_file)
        assert get_discord_token() == "from-environment"
        assert get_owner_id() == 111
    finally:
        os.environ.pop("OWNER_ID", None)


def test_load_environment_ignores_missing_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DISCORD_TOKEN", raising=False)
    load_environment(tmp_path / "does-not-exist.env")
    assert get_discord_token() is None


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, None),
        ("", None),
        ("   \t\n", None),
        ("abc.def.ghi", "abc.def.ghi"),
        ("  spaced-token  \n", "spaced-token"),
    ],
)
def test_get_discord_token(raw: str | None, expected: str | None, monkeypatch: pytest.MonkeyPatch) -> None:
    if raw is None:
        monkeypatch.delenv("DISCORD_TOKEN", raising=False)
    else:
        monkeypatch.setenv("DISCORD_TOKEN", raw)
    assert get_discord_token() == expected


@pytest.mark.parametrize("raw", ["123456789012345678", " 123456789012345678 ", "1", str((1 << 63) - 1)])
def test_parse_owner_id_accepts_valid_ids(raw: str) -> None:
    assert parse_owner_id(raw) == int(raw.strip())


@pytest.mark.parametrize("raw", [None, "", "   ", "abc", "12.5", "-5", "0", "1_000", "١٢٣", str(1 << 63), "1e10"])
def test_parse_owner_id_rejects_invalid_values(raw: str | None, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING, logger="scheduler")
    assert parse_owner_id(raw) is None
    if raw is not None and raw.strip():
        assert any("OWNER_ID" in record.getMessage() for record in caplog.records)


# --------------------------------------------------------------------------- #
# --check mode
# --------------------------------------------------------------------------- #


def test_check_mode_returns_zero_for_fully_valid_config(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, preserve_logging: None
) -> None:
    config_path = make_config(tmp_path)
    code, seen = run_cli(monkeypatch, ["--check", "--config", str(config_path), "--env-file", str(tmp_path / "none.env")])
    output = capsys.readouterr().out
    assert code == 0
    assert "Configuration OK: 1 valid server block(s)" in output
    assert seen == {"DISCORD_TOKEN": None, "OWNER_ID": None}


def test_check_mode_returns_one_when_some_blocks_are_invalid(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, preserve_logging: None
) -> None:
    text = block_yaml("good", server_id=111, channels=(1001,), message="hi", loop=60, send_on_start=False) + (
        "bad:\n  server_id: nope\n  channels: []\n  message: ''\n  loop: 0\n  send_on_start: maybe\n"
    )
    config_path = make_config(tmp_path, text)
    code, _ = run_cli(monkeypatch, ["--check", "--config", str(config_path), "--env-file", str(tmp_path / "none.env")])
    output = capsys.readouterr().out
    assert code == 1
    assert "Invalid server block skipped -> bad" in output
    assert "Configuration partially valid: 1 valid block(s), 1 invalid block(s)" in output


def test_check_mode_returns_one_when_no_block_is_valid(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, preserve_logging: None
) -> None:
    config_path = make_config(tmp_path, "bad:\n  server_id: nope\n")
    code, _ = run_cli(monkeypatch, ["--check", "--config", str(config_path), "--env-file", str(tmp_path / "none.env")])
    output = capsys.readouterr().out
    assert code == 1
    assert "Configuration invalid: no usable server blocks" in output


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        ("server-1: [broken\n", "invalid YAML"),
        ("", "configuration file is empty"),
        ("- a\n- b\n", "top level must be a mapping"),
        ("{}", "configuration contains no server blocks"),
    ],
)
def test_fatal_configuration_errors_return_two(
    content: str,
    expected: str,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    preserve_logging: None,
) -> None:
    config_path = make_config(tmp_path, content)
    code, _ = run_cli(monkeypatch, ["--check", "--config", str(config_path), "--env-file", str(tmp_path / "none.env")])
    output = capsys.readouterr().out
    assert code == 2
    assert expected in output
    assert "Cannot use configuration file" in output


def test_missing_configuration_file_returns_two(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, preserve_logging: None
) -> None:
    code, _ = run_cli(
        monkeypatch,
        ["--check", "--config", str(tmp_path / "missing.yaml"), "--env-file", str(tmp_path / "none.env")],
    )
    output = capsys.readouterr().out
    assert code == 2
    assert "not found" in output


@pytest.mark.parametrize("bad_interval", ["119.9", "0", "-5", "300.1", "nan", "inf"])
def test_reload_interval_outside_two_to_five_minutes_is_rejected(
    bad_interval: str,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    preserve_logging: None,
) -> None:
    config_path = make_config(tmp_path)
    code, _ = run_cli(
        monkeypatch,
        [
            "--config",
            str(config_path),
            "--env-file",
            str(tmp_path / "none.env"),
            "--reload-interval",
            bad_interval,
        ],
    )
    output = capsys.readouterr().out
    assert code == 2
    assert "--reload-interval must be between 120 and 300 seconds" in output
    assert "config.yaml has to be checked every 2-5 minutes" in output


@pytest.mark.parametrize("good_interval", [str(MIN_RELOAD_INTERVAL), str(MAX_RELOAD_INTERVAL), "180", "240.5"])
def test_reload_interval_within_range_is_accepted(
    good_interval: str,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    preserve_logging: None,
) -> None:
    config_path = make_config(tmp_path)
    code, _ = run_cli(
        monkeypatch,
        [
            "--check",
            "--config",
            str(config_path),
            "--env-file",
            str(tmp_path / "none.env"),
            "--reload-interval",
            good_interval,
        ],
    )
    assert code == 0
    capsys.readouterr()


def test_default_reload_interval_is_between_two_and_five_minutes() -> None:
    args = build_arg_parser().parse_args([])
    assert args.reload_interval == DEFAULT_RELOAD_INTERVAL
    assert MIN_RELOAD_INTERVAL <= args.reload_interval <= MAX_RELOAD_INTERVAL
    assert args.log_level == "INFO"
    assert args.check is False
    assert args.config == str(main.DEFAULT_CONFIG_PATH)
    assert args.env_file == str(main.DEFAULT_ENV_PATH)


def test_invalid_log_level_is_rejected_by_argparse() -> None:
    with pytest.raises(SystemExit) as excinfo:
        build_arg_parser().parse_args(["--log-level", "VERBOSE"])
    assert excinfo.value.code == 2


# --------------------------------------------------------------------------- #
# Normal (non-check) startup paths
# --------------------------------------------------------------------------- #


def test_missing_token_exits_with_two_without_connecting(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    preserve_logging: None,
) -> None:
    config_path = make_config(tmp_path)
    fake = FakeRunApplication()
    monkeypatch.setattr(main, "run_application", fake)

    code, _ = run_cli(monkeypatch, ["--config", str(config_path), "--env-file", str(tmp_path / "none.env")])
    output = capsys.readouterr().out
    assert code == 2
    assert "DISCORD_TOKEN is not set" in output
    assert fake.calls == []


def test_no_usable_block_exits_with_two_before_checking_token(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    preserve_logging: None,
) -> None:
    config_path = make_config(tmp_path, "bad:\n  loop: 0\n")
    fake = FakeRunApplication()
    monkeypatch.setattr(main, "run_application", fake)
    code, _ = run_cli(monkeypatch, ["--config", str(config_path), "--env-file", str(tmp_path / "none.env")])
    output = capsys.readouterr().out
    assert code == 2
    assert "No valid server blocks" in output
    assert fake.calls == []


def test_normal_run_passes_configuration_token_and_owner_to_application(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    preserve_logging: None,
) -> None:
    text = block_yaml("good", server_id=111, channels=(1001,), message="hi", loop=30, send_on_start=True) + (
        "bad:\n  server_id: nope\n"
    )
    config_path = make_config(tmp_path, text)
    env_file = make_env_file(tmp_path, f"DISCORD_TOKEN={SECRET_TOKEN}\nOWNER_ID=424242\n")
    fake = FakeRunApplication()
    monkeypatch.setattr(main, "run_application", fake)

    code, seen = run_cli(
        monkeypatch,
        ["--config", str(config_path), "--env-file", str(env_file), "--reload-interval", "150", "--log-level", "debug"],
    )
    output = capsys.readouterr().out

    assert code == 0
    assert seen["DISCORD_TOKEN"] == SECRET_TOKEN
    assert len(fake.calls) == 1
    args, kwargs = fake.calls[0]
    blocks, token = args
    assert token == SECRET_TOKEN
    assert list(blocks) == ["good"]
    assert blocks["good"].loop_minutes == 30.0
    assert kwargs["config_path"] == config_path
    assert kwargs["source_text"] == text
    assert kwargs["owner_id"] == 424242
    assert kwargs["reload_interval"] == 150.0

    assert "Loaded 1 valid server block(s)" in output
    assert "Owner command !reload is enabled for user ID 424242" in output
    assert "Application stopped cleanly" in output
    assert SECRET_TOKEN not in output  # the token is never logged
    assert "DEBUG" in output  # --log-level debug was applied (case-insensitive)
    assert "| INFO " in output or "| DEBUG" in output  # timestamp | level | logger | context format


def test_without_owner_id_the_owner_command_is_reported_disabled(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    preserve_logging: None,
) -> None:
    config_path = make_config(tmp_path)
    env_file = make_env_file(tmp_path, f"DISCORD_TOKEN={SECRET_TOKEN}\n")
    fake = FakeRunApplication()
    monkeypatch.setattr(main, "run_application", fake)

    code, _ = run_cli(monkeypatch, ["--config", str(config_path), "--env-file", str(env_file)])
    output = capsys.readouterr().out
    assert code == 0
    assert fake.calls[0][1]["owner_id"] is None
    assert "OWNER_ID is not configured; the !reload owner command is disabled" in output


def test_keyboard_interrupt_returns_zero_and_logs_clean_shutdown(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    preserve_logging: None,
) -> None:
    config_path = make_config(tmp_path)
    env_file = make_env_file(tmp_path, f"DISCORD_TOKEN={SECRET_TOKEN}\n")
    fake = FakeRunApplication(exc=KeyboardInterrupt())
    monkeypatch.setattr(main, "run_application", fake)

    code, _ = run_cli(monkeypatch, ["--config", str(config_path), "--env-file", str(env_file)])
    output = capsys.readouterr().out
    assert code == 0
    assert "Interrupted by user (Ctrl+C); shutdown complete" in output
    assert SECRET_TOKEN not in output


def test_login_failure_returns_one_and_never_logs_the_token(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    preserve_logging: None,
) -> None:
    config_path = make_config(tmp_path)
    env_file = make_env_file(tmp_path, f"DISCORD_TOKEN={SECRET_TOKEN}\n")
    fake = FakeRunApplication(exc=discord.LoginFailure(f"Improper token has been passed: {SECRET_TOKEN}"))
    monkeypatch.setattr(main, "run_application", fake)

    code, _ = run_cli(monkeypatch, ["--config", str(config_path), "--env-file", str(env_file)])
    output = capsys.readouterr().out
    assert code == 1
    assert "Discord rejected the token in DISCORD_TOKEN" in output
    assert SECRET_TOKEN not in output  # even an exception message containing the token is not echoed


def test_http_error_returns_one(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    preserve_logging: None,
) -> None:
    from tests.helpers import make_http_error

    config_path = make_config(tmp_path)
    env_file = make_env_file(tmp_path, f"DISCORD_TOKEN={SECRET_TOKEN}\n")
    fake = FakeRunApplication(exc=make_http_error(503, "Service Unavailable"))
    monkeypatch.setattr(main, "run_application", fake)

    code, _ = run_cli(monkeypatch, ["--config", str(config_path), "--env-file", str(env_file)])
    output = capsys.readouterr().out
    assert code == 1
    assert "Discord API error" in output
    assert "HTTP 503" in output
    assert SECRET_TOKEN not in output


def test_unexpected_error_returns_one(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    preserve_logging: None,
) -> None:
    config_path = make_config(tmp_path)
    env_file = make_env_file(tmp_path, f"DISCORD_TOKEN={SECRET_TOKEN}\n")
    fake = FakeRunApplication(exc=RuntimeError("kaboom"))
    monkeypatch.setattr(main, "run_application", fake)

    code, _ = run_cli(monkeypatch, ["--config", str(config_path), "--env-file", str(env_file)])
    output = capsys.readouterr().out
    assert code == 1
    assert "Fatal unexpected error; application stopped" in output
    assert "RuntimeError: kaboom" in output
    assert SECRET_TOKEN not in output


# --------------------------------------------------------------------------- #
# Logging setup / client factory
# --------------------------------------------------------------------------- #


def test_setup_logging_formats_context_fields_and_keeps_third_party_quiet(
    capsys: pytest.CaptureFixture[str], preserve_logging: None
) -> None:
    from main import context_logger, setup_logging

    setup_logging(logging.DEBUG)
    logging.getLogger("discord").debug("noisy library detail")
    logging.getLogger("aiohttp").info("noisy aiohttp detail")
    context_logger(block="nightly", server_id=111, channel_id=1001).debug("hello from a channel")
    context_logger().warning("no context here")
    output = capsys.readouterr().out

    assert "noisy library detail" not in output
    assert "noisy aiohttp detail" not in output
    assert "| DEBUG    | scheduler | block=nightly server_id=111 channel_id=1001 | hello from a channel" in output
    assert "| WARNING  | scheduler | block=- server_id=- channel_id=- | no context here" in output
    # "YYYY-MM-DD HH:MM:SS | LEVEL | name | block=... server_id=... channel_id=... | message"
    first_line = next(line for line in output.splitlines() if "hello from a channel" in line)
    assert first_line[4] == "-" and first_line[7] == "-" and first_line[10] == " " and first_line[13] == ":"
    assert "scheduler" in first_line


def test_create_discord_client_hands_long_rate_limits_to_our_retry_logic() -> None:
    import main as app

    client = create_discord_client()
    assert isinstance(client, discord.Client)
    # discord.py sleeps on short rate limits itself; anything longer is raised as
    # discord.RateLimited so our own retry/backoff logic logs and handles it.
    assert client.http.max_ratelimit_timeout == app.RATE_LIMIT_HANDOFF_TIMEOUT
