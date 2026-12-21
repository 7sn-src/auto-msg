"""Tests for TOKEN_SOURCE client identity matching and gateway error handling."""

from __future__ import annotations

import asyncio
import logging
import os
from pathlib import Path
from typing import Any

import aiohttp
import discord
import pytest

import main
from main import (
    TokenSourceIdentityError,
    _build_token_source_headers,
    get_token_source,
    install_token_source_identity,
    main as cli_main,
    parse_token_source,
    run_application,
    token_source_label,
)
from tests.helpers import FakeDiscordClient, block_yaml, make_block, write_config

SECRET_TOKEN = "super-secret-user-token-never-print"

DESKTOP_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "discord/1.0.9275 Chrome/152.0.7977.169 Electron/44.13.2 Safari/537.36"
)
DESKTOP_PROPERTIES: dict[str, Any] = {
    "os": "Windows",
    "browser": "Discord Client",
    "release_channel": "stable",
    "client_version": "1.0.9275",
    "browser_user_agent": DESKTOP_USER_AGENT,
    "browser_version": "44.13.2",
    "client_build_number": 698700,
    "native_build_number": 101988,
    "client_launch_id": "launch-id",
    "launch_signature": "launch-signature",
    "client_heartbeat_session_id": "heartbeat-id",
    "client_app_state": "focused",
}
DESKTOP_EXTRA: dict[str, Any] = {
    "is_fast_connect": False,
    "gateway_connect_reasons": "AppSkeleton",
}


def has_discord_self_headers() -> bool:
    return hasattr(getattr(discord, "utils", None), "Headers")


requires_self_headers = pytest.mark.skipif(
    not has_discord_self_headers(),
    reason="discord.py-self Headers class is required for this test",
)


# --------------------------------------------------------------------------- #
# Parsing / environment
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("raw", [None, "", "   ", "\t\n"])
def test_unset_or_blank_token_source_means_web(raw: str | None) -> None:
    assert parse_token_source(raw) == "web"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("web", "web"),
        ("WEB", "web"),
        (" Chrome ", "web"),
        ("windows", "windows"),
        ("Win", "windows"),
        ("windows", "windows"),
        ("macos", "macos"),
        ("mac", "macos"),
        ("osx", "macos"),
        (" Linux ", "linux"),
    ],
)
def test_parse_token_source_aliases(raw: str, expected: str) -> None:
    assert parse_token_source(raw) == expected


@pytest.mark.parametrize(
    ("platform", "expected"),
    [("win32", "windows"), ("darwin", "macos"), ("linux", "linux")],
)
def test_desktop_alias_resolves_to_the_current_operating_system(platform: str, expected: str) -> None:
    assert parse_token_source("desktop", platform=platform) == expected
    assert parse_token_source("DESKTOP", platform=platform) == expected


@pytest.mark.parametrize("raw", ["firefox", "brave", "edge", "discord", "windows10", "nope"])
def test_parse_token_source_rejects_unknown_values(raw: str) -> None:
    with pytest.raises(ValueError) as excinfo:
        parse_token_source(raw)
    message = str(excinfo.value)
    assert "TOKEN_SOURCE must be one of" in message
    assert "web" in message and "desktop" in message and "windows" in message


def test_get_token_source_reads_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TOKEN_SOURCE", raising=False)
    assert get_token_source() == "web"
    monkeypatch.setenv("TOKEN_SOURCE", " Desktop ")
    assert get_token_source() == parse_token_source("desktop")
    monkeypatch.setenv("TOKEN_SOURCE", "linux")
    assert get_token_source() == "linux"


def test_token_source_label_names_the_identity() -> None:
    assert "Chrome" in token_source_label("web")
    assert "TOKEN_SOURCE=web" in token_source_label("web")
    assert "Discord desktop app on Windows" in token_source_label("windows")
    assert "TOKEN_SOURCE=windows" in token_source_label("windows")
    assert "Discord desktop app on macOS" in token_source_label("macos")
    assert "Discord desktop app on Linux" in token_source_label("linux")


# --------------------------------------------------------------------------- #
# Header construction
# --------------------------------------------------------------------------- #


class RecordingHeaders:
    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs


def test_build_token_source_headers_uses_chromium_version_from_desktop_ua() -> None:
    headers = _build_token_source_headers(
        RecordingHeaders, DESKTOP_PROPERTIES, DESKTOP_EXTRA, "ZW5jb2RlZA==", platform="Windows"
    )
    kwargs = headers.kwargs
    assert kwargs["platform"] == "Windows"
    # The Electron version is 44, but the Chromium/Chrome major version is 152.
    assert kwargs["major_version"] == 152
    assert kwargs["super_properties"]["browser"] == "Discord Client"
    assert kwargs["super_properties"]["client_version"] == "1.0.9275"
    assert kwargs["super_properties"] is not DESKTOP_PROPERTIES  # copied
    assert kwargs["extra_gateway_properties"] == DESKTOP_EXTRA
    assert kwargs["extra_gateway_properties"] is not DESKTOP_EXTRA
    assert kwargs["encoded_super_properties"] == "ZW5jb2RlZA=="


def test_build_token_source_headers_tolerates_missing_extra_properties() -> None:
    headers = _build_token_source_headers(
        RecordingHeaders, DESKTOP_PROPERTIES, None, "encoded", platform="Linux"
    )
    assert headers.kwargs["platform"] == "Linux"
    assert headers.kwargs["extra_gateway_properties"] == {}


@pytest.mark.parametrize(
    "properties",
    [None, [], "text", {}, {"browser": "Discord Client"}, {"browser_user_agent": "curl/8.0"}],
)
def test_build_token_source_headers_rejects_incomplete_identity(properties: Any) -> None:
    with pytest.raises(ValueError):
        _build_token_source_headers(RecordingHeaders, properties, {}, "encoded", platform="Windows")


# --------------------------------------------------------------------------- #
# Library hook
# --------------------------------------------------------------------------- #


def test_install_token_source_identity_web_does_not_patch_the_library() -> None:
    from discord import utils as discord_utils

    headers_cls = getattr(discord_utils, "Headers", None)
    before = headers_cls.__dict__["default"] if headers_cls is not None else None
    assert install_token_source_identity("web") is False
    if headers_cls is not None:
        assert headers_cls.__dict__["default"] is before


def test_install_token_source_identity_without_headers_support(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from discord import utils as discord_utils

    caplog.set_level(logging.WARNING, logger="scheduler")
    monkeypatch.delattr(discord_utils, "Headers", raising=False)
    assert install_token_source_identity("windows") is False
    assert any("TOKEN_SOURCE=windows" in record.getMessage() for record in caplog.records)


@requires_self_headers
def test_installed_desktop_identity_is_shared_by_rest_client_hints_and_gateway(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from discord import utils as discord_utils

    headers_cls = discord_utils.Headers
    original_default = headers_cls.__dict__["default"]
    seen_kinds: list[str] = []

    async def fake_get_api_properties(
        cls: Any, session: Any, kind: str, *, proxy: Any = None, proxy_auth: Any = None
    ) -> tuple[dict[str, Any], dict[str, Any], str]:
        seen_kinds.append(kind)
        assert proxy is None and proxy_auth is None
        return dict(DESKTOP_PROPERTIES), dict(DESKTOP_EXTRA), "ZW5jb2RlZA=="

    try:
        monkeypatch.setattr(headers_cls, "get_api_properties", classmethod(fake_get_api_properties))
        assert install_token_source_identity("windows") is True
        headers = asyncio.run(headers_cls.default(object(), None, None))
    finally:
        headers_cls.default = original_default

    assert seen_kinds == ["windows"]
    # Identity used for X-Super-Properties and the gateway IDENTIFY payload.
    assert headers.super_properties["browser"] == "Discord Client"
    assert headers.super_properties["client_version"] == "1.0.9275"
    assert headers.gateway_properties["browser"] == "Discord Client"
    assert headers.gateway_properties["is_fast_connect"] is False
    assert headers.encoded_super_properties == "ZW5jb2RlZA=="
    # REST headers.
    assert headers.user_agent == DESKTOP_USER_AGENT
    hints = headers.client_hints
    assert hints["Sec-CH-UA-Platform"] == '"Windows"'
    assert hints["Sec-CH-UA-Mobile"] == "?0"
    assert "Chromium" in hints["Sec-CH-UA"] and 'v="152"' in hints["Sec-CH-UA"]
    assert "Google Chrome" not in hints["Sec-CH-UA"]


@requires_self_headers
def test_installed_desktop_identity_fails_closed_when_the_identity_service_is_down(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from discord import utils as discord_utils

    headers_cls = discord_utils.Headers
    original_default = headers_cls.__dict__["default"]
    seen_kinds: list[str] = []

    async def failing_get_api_properties(
        cls: Any, session: Any, kind: str, *, proxy: Any = None, proxy_auth: Any = None
    ) -> tuple[dict[str, Any], dict[str, Any], str]:
        seen_kinds.append(kind)
        raise RuntimeError("identity service unreachable")

    try:
        monkeypatch.setattr(headers_cls, "get_api_properties", classmethod(failing_get_api_properties))
        assert install_token_source_identity("linux") is True
        with pytest.raises(TokenSourceIdentityError) as excinfo:
            asyncio.run(headers_cls.default(object(), None, None))
    finally:
        headers_cls.default = original_default

    assert seen_kinds == ["linux"]
    message = str(excinfo.value)
    assert "TOKEN_SOURCE=linux" in message
    assert "linux client identity" in message
    assert "RuntimeError: identity service unreachable" in message
    assert SECRET_TOKEN not in message


@requires_self_headers
def test_installed_desktop_identity_rejects_incomplete_properties(monkeypatch: pytest.MonkeyPatch) -> None:
    from discord import utils as discord_utils

    headers_cls = discord_utils.Headers
    original_default = headers_cls.__dict__["default"]

    async def empty_get_api_properties(
        cls: Any, session: Any, kind: str, *, proxy: Any = None, proxy_auth: Any = None
    ) -> tuple[dict[str, Any], dict[str, Any], str]:
        return {}, {}, "encoded"

    try:
        monkeypatch.setattr(headers_cls, "get_api_properties", classmethod(empty_get_api_properties))
        assert install_token_source_identity("windows") is True
        with pytest.raises(TokenSourceIdentityError) as excinfo:
            asyncio.run(headers_cls.default(object(), None, None))
    finally:
        headers_cls.default = original_default

    assert "browser_user_agent" in str(excinfo.value)


def test_run_application_installs_the_requested_token_source_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    installed: list[str] = []

    def fake_install(token_source: str) -> bool:
        installed.append(token_source)
        return False

    monkeypatch.setattr(main, "install_token_source_identity", fake_install)
    client = FakeDiscordClient(fail_with=discord.LoginFailure("bad token"))

    async def scenario() -> None:
        with pytest.raises(discord.LoginFailure):
            await run_application(
                {"server-1": make_block()},
                SECRET_TOKEN,
                config_path=tmp_path / "config.yaml",
                token_source="windows",
                client_factory=lambda: client,
            )

    asyncio.run(scenario())
    assert installed == ["windows"]
    assert client.close_count == 1
    assert SECRET_TOKEN not in str(client.start_calls) or client.start_calls == [(SECRET_TOKEN, True)]


# --------------------------------------------------------------------------- #
# CLI integration
# --------------------------------------------------------------------------- #


def run_cli(
    monkeypatch: pytest.MonkeyPatch, argv: list[str]
) -> tuple[int, dict[str, str | None]]:
    """Run ``main(argv)`` with credential/source env vars isolated from the host."""
    with monkeypatch.context() as patch:
        patch.delenv("DISCORD_TOKEN", raising=False)
        patch.delenv("OWNER_ID", raising=False)
        patch.delenv("TOKEN_SOURCE", raising=False)
        code = cli_main(argv)
        seen = {name: os.environ.get(name) for name in ("DISCORD_TOKEN", "OWNER_ID", "TOKEN_SOURCE")}
    return code, seen


def make_config(tmp_path: Path) -> Path:
    path = tmp_path / "config.yaml"
    write_config(
        path,
        block_yaml("server-1", server_id=111, channels=(1001,), message="hello", loop=60, send_on_start=True),
    )
    return path


def make_env_file(tmp_path: Path, content: str) -> Path:
    path = tmp_path / "test.env"
    path.write_text(content, encoding="utf-8")
    return path


class FakeRunApplication:
    def __init__(self, exc: BaseException | None = None) -> None:
        self.calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
        self.exc = exc

    async def __call__(self, *args: Any, **kwargs: Any) -> None:
        self.calls.append((args, kwargs))
        if self.exc is not None:
            raise self.exc


def test_invalid_token_source_exits_with_two_before_connecting(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    preserve_logging: None,
) -> None:
    config_path = make_config(tmp_path)
    env_file = make_env_file(tmp_path, f"DISCORD_TOKEN={SECRET_TOKEN}\nTOKEN_SOURCE=firefox\n")
    fake = FakeRunApplication()
    monkeypatch.setattr(main, "run_application", fake)

    code, _ = run_cli(monkeypatch, ["--config", str(config_path), "--env-file", str(env_file)])
    output = capsys.readouterr().out
    assert code == 2
    assert "TOKEN_SOURCE must be one of" in output
    assert "firefox" in output
    assert fake.calls == []
    assert SECRET_TOKEN not in output


def test_token_source_desktop_is_resolved_and_passed_to_the_application(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    preserve_logging: None,
) -> None:
    config_path = make_config(tmp_path)
    env_file = make_env_file(tmp_path, f"DISCORD_TOKEN={SECRET_TOKEN}\nTOKEN_SOURCE=desktop\n")
    fake = FakeRunApplication()
    monkeypatch.setattr(main, "run_application", fake)

    code, _ = run_cli(monkeypatch, ["--config", str(config_path), "--env-file", str(env_file)])
    output = capsys.readouterr().out
    assert code == 0
    assert len(fake.calls) == 1
    expected = parse_token_source("desktop")
    assert fake.calls[0][1]["token_source"] == expected
    assert "Token source:" in output
    assert f"TOKEN_SOURCE={expected}" in output
    assert SECRET_TOKEN not in output


def test_token_source_defaults_to_web_when_unset(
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
    assert fake.calls[0][1]["token_source"] == "web"
    assert "Token source: Chrome web browser (TOKEN_SOURCE=web)" in output
    assert SECRET_TOKEN not in output


def test_gateway_close_4004_is_reported_cleanly_without_a_traceback(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    preserve_logging: None,
) -> None:
    config_path = make_config(tmp_path)
    env_file = make_env_file(tmp_path, f"DISCORD_TOKEN={SECRET_TOKEN}\nTOKEN_SOURCE=desktop\n")
    fake = FakeRunApplication(exc=discord.ConnectionClosed(4004, "Authentication failed."))
    monkeypatch.setattr(main, "run_application", fake)

    code, _ = run_cli(monkeypatch, ["--config", str(config_path), "--env-file", str(env_file)])
    output = capsys.readouterr().out
    assert code == 1
    assert "Discord rejected the gateway login (WebSocket close code 4004: Authentication failed)" in output
    assert f"TOKEN_SOURCE={parse_token_source('desktop')}" in output
    assert "Traceback" not in output
    assert SECRET_TOKEN not in output


def test_other_gateway_close_codes_are_reported_cleanly(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    preserve_logging: None,
) -> None:
    config_path = make_config(tmp_path)
    env_file = make_env_file(tmp_path, f"DISCORD_TOKEN={SECRET_TOKEN}\n")
    fake = FakeRunApplication(exc=discord.ConnectionClosed(4001, "Unknown error"))
    monkeypatch.setattr(main, "run_application", fake)

    code, _ = run_cli(monkeypatch, ["--config", str(config_path), "--env-file", str(env_file)])
    output = capsys.readouterr().out
    assert code == 1
    assert "Discord closed the gateway connection (close code 4001, reason 'Unknown error')" in output
    assert "Traceback" not in output
    assert SECRET_TOKEN not in output


def test_identity_service_failure_is_reported_cleanly(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    preserve_logging: None,
) -> None:
    config_path = make_config(tmp_path)
    env_file = make_env_file(tmp_path, f"DISCORD_TOKEN={SECRET_TOKEN}\nTOKEN_SOURCE=windows\n")
    fake = FakeRunApplication(
        exc=TokenSourceIdentityError(
            "could not obtain the windows client identity required for TOKEN_SOURCE=windows: "
            "RuntimeError: identity service unreachable"
        )
    )
    monkeypatch.setattr(main, "run_application", fake)

    code, _ = run_cli(monkeypatch, ["--config", str(config_path), "--env-file", str(env_file)])
    output = capsys.readouterr().out
    assert code == 1
    assert "Cannot connect to Discord: could not obtain the windows client identity" in output
    assert "No request containing your token was sent" in output
    assert "Traceback" not in output
    assert SECRET_TOKEN not in output


def test_network_error_during_connect_is_reported_cleanly(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    preserve_logging: None,
) -> None:
    config_path = make_config(tmp_path)
    env_file = make_env_file(tmp_path, f"DISCORD_TOKEN={SECRET_TOKEN}\n")
    fake = FakeRunApplication(exc=aiohttp.ClientConnectionError("connection reset by peer"))
    monkeypatch.setattr(main, "run_application", fake)

    code, _ = run_cli(monkeypatch, ["--config", str(config_path), "--env-file", str(env_file)])
    output = capsys.readouterr().out
    assert code == 1
    assert "Network error while connecting to Discord: ClientConnectionError: connection reset by peer" in output
    assert "Traceback" not in output
    assert SECRET_TOKEN not in output


def test_login_failure_message_mentions_the_configured_token_source(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    preserve_logging: None,
) -> None:
    config_path = make_config(tmp_path)
    env_file = make_env_file(tmp_path, f"DISCORD_TOKEN={SECRET_TOKEN}\nTOKEN_SOURCE=web\n")
    fake = FakeRunApplication(exc=discord.LoginFailure(f"Improper token: {SECRET_TOKEN}"))
    monkeypatch.setattr(main, "run_application", fake)

    code, _ = run_cli(monkeypatch, ["--config", str(config_path), "--env-file", str(env_file)])
    output = capsys.readouterr().out
    assert code == 1
    assert "Discord rejected the token in DISCORD_TOKEN" in output
    assert "Chrome web browser (TOKEN_SOURCE=web)" in output
    assert SECRET_TOKEN not in output
