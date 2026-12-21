"""Tests for retry classification, exponential backoff and delivery retries."""

from __future__ import annotations

import asyncio
import logging
import random
from typing import Any

import aiohttp
import pytest

import main
from main import (
    DEFAULT_RETRY_POLICY,
    ErrorKind,
    RetryPolicy,
    SendResult,
    classify_send_error,
    compute_retry_delay,
    context_logger,
    send_message_with_retry,
)
from tests.helpers import (
    log_records,
    make_forbidden,
    make_http_error,
    make_not_found,
    make_rate_limited,
)

LOGGER = context_logger(block="server-1", server_id=111, channel_id=1001)


class RecordingWait:
    """Drop-in replacement for ``main._wait_for_stop`` that records delays."""

    def __init__(self, result: bool = False) -> None:
        self.delays: list[float] = []
        self.stop_events: list[Any] = []
        self.result = result

    async def __call__(self, stop_event: asyncio.Event | None, timeout: float) -> bool:
        self.stop_events.append(stop_event)
        self.delays.append(timeout)
        return self.result


class FlakySend:
    """Async callable that raises the queued exceptions in order, then succeeds."""

    def __init__(self, *exceptions: BaseException) -> None:
        self.exceptions = list(exceptions)
        self.calls = 0

    async def __call__(self) -> str:
        self.calls += 1
        if self.exceptions:
            exc = self.exceptions.pop(0)
            if isinstance(exc, asyncio.CancelledError):
                raise exc
            raise exc
        return "ok"


def policy(**overrides: Any) -> RetryPolicy:
    values: dict[str, Any] = dict(max_attempts=4, base_delay=0.5, max_delay=10.0, backoff_factor=2.0, jitter=0.0, max_rate_limit_wait=30.0)
    values.update(overrides)
    return RetryPolicy(**values)


# --------------------------------------------------------------------------- #
# RetryPolicy and backoff computation
# --------------------------------------------------------------------------- #


def test_default_retry_policy_is_sane() -> None:
    assert DEFAULT_RETRY_POLICY.max_attempts == 4
    assert DEFAULT_RETRY_POLICY.base_delay == 1.0
    assert DEFAULT_RETRY_POLICY.backoff_factor == 2.0
    assert 0 < DEFAULT_RETRY_POLICY.jitter <= 0.5
    assert DEFAULT_RETRY_POLICY.max_rate_limit_wait >= 60.0


@pytest.mark.parametrize(
    "overrides",
    [
        {"max_attempts": 0},
        {"max_attempts": -1},
        {"base_delay": -0.1},
        {"max_delay": -1},
        {"backoff_factor": 0.5},
        {"jitter": -0.1},
        {"jitter": 1.5},
        {"max_rate_limit_wait": -1},
    ],
)
def test_invalid_retry_policy_is_rejected(overrides: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        RetryPolicy(**overrides)


def test_exponential_backoff_progression_and_cap() -> None:
    p = policy(base_delay=1.0, max_delay=10.0, backoff_factor=2.0, jitter=0.0)
    delays = [compute_retry_delay(p, attempt) for attempt in range(1, 8)]
    assert delays == [1.0, 2.0, 4.0, 8.0, 10.0, 10.0, 10.0]


def test_backoff_jitter_stays_within_bounds() -> None:
    p = policy(base_delay=1.0, max_delay=5.0, backoff_factor=2.0, jitter=0.25)
    rng = random.Random(42)
    for attempt, base in ((1, 1.0), (2, 2.0), (3, 4.0), (4, 5.0), (5, 5.0)):
        for _ in range(25):
            delay = compute_retry_delay(p, attempt, rng=rng)
            assert base <= delay <= min(base * 1.25, p.max_delay) + 1e-9


def test_zero_jitter_is_deterministic() -> None:
    p = policy(base_delay=2.0, backoff_factor=3.0, max_delay=100.0, jitter=0.0)
    assert compute_retry_delay(p, 1) == 2.0
    assert compute_retry_delay(p, 2) == 6.0
    assert compute_retry_delay(p, 3) == 18.0


def test_rate_limit_retry_after_takes_precedence_and_is_capped() -> None:
    p = policy(base_delay=1.0, max_rate_limit_wait=30.0, jitter=0.0)
    assert compute_retry_delay(p, 1, retry_after=0.25) == 0.25
    assert compute_retry_delay(p, 1, retry_after=12.5) == 12.5
    assert compute_retry_delay(p, 1, retry_after=120.0) == 30.0
    assert compute_retry_delay(p, 1, retry_after=-3.0) == 0.0


def test_retry_delay_rejects_invalid_attempt() -> None:
    with pytest.raises(ValueError):
        compute_retry_delay(policy(), 0)


# --------------------------------------------------------------------------- #
# Error classification
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("exc", "kind", "retryable"),
    [
        (make_rate_limited(1.5), ErrorKind.RATE_LIMIT, True),
        (make_forbidden(), ErrorKind.PERMANENT, False),
        (make_not_found(), ErrorKind.PERMANENT, False),
        (make_http_error(500), ErrorKind.TRANSIENT, True),
        (make_http_error(502), ErrorKind.TRANSIENT, True),
        (make_http_error(503), ErrorKind.TRANSIENT, True),
        (make_http_error(408), ErrorKind.TRANSIENT, True),
        (make_http_error(425), ErrorKind.TRANSIENT, True),
        (make_http_error(429), ErrorKind.RATE_LIMIT, True),
        (make_http_error(400), ErrorKind.PERMANENT, False),
        (make_http_error(401), ErrorKind.PERMANENT, False),
        (make_http_error(403, "Missing Permissions"), ErrorKind.PERMANENT, False),
        (make_http_error(404, "Unknown Channel"), ErrorKind.PERMANENT, False),
        (make_http_error(413, "Payload Too Large"), ErrorKind.PERMANENT, False),
        (aiohttp.ClientConnectionError("connection lost"), ErrorKind.TRANSIENT, True),
        (aiohttp.ServerTimeoutError("timeout"), ErrorKind.TRANSIENT, True),
        (ConnectionResetError("reset by peer"), ErrorKind.TRANSIENT, True),
        (TimeoutError("timed out"), ErrorKind.TRANSIENT, True),
        (RuntimeError("boom"), ErrorKind.UNEXPECTED, False),
        (ValueError("bad value"), ErrorKind.UNEXPECTED, False),
    ],
)
def test_classify_send_error(exc: BaseException, kind: ErrorKind, retryable: bool) -> None:
    info = classify_send_error(exc)
    assert info.kind is kind
    assert info.retryable is retryable
    assert info.description


def test_rate_limited_carries_retry_after() -> None:
    info = classify_send_error(make_rate_limited(2.75))
    assert info.kind is ErrorKind.RATE_LIMIT
    assert info.retry_after == 2.75


def test_http_429_reads_retry_after_from_json_body() -> None:
    exc = make_http_error(
        429,
        "Too Many Requests",
        payload={"message": "You are being rate limited.", "retry_after": 0.25, "global": False},
    )
    info = classify_send_error(exc)
    assert info.kind is ErrorKind.RATE_LIMIT
    assert info.retryable is True
    assert info.retry_after == 0.25
    assert "retry_after=0.25s" in info.description


def test_http_429_reads_retry_after_from_headers_as_fallback() -> None:
    exc = make_http_error(429, payload={"message": "Too Many Requests"}, headers={"Retry-After": "3.5"})
    info = classify_send_error(exc)
    assert info.retry_after == 3.5

    exc_reset = make_http_error(429, payload={"message": "Too Many Requests"}, headers={"X-RateLimit-Reset-After": "1.25"})
    assert classify_send_error(exc_reset).retry_after == 1.25

    exc_none = make_http_error(429, payload={"message": "Too Many Requests"})
    info_none = classify_send_error(exc_none)
    assert info_none.retryable is True
    assert info_none.retry_after is None


def test_permanent_errors_mention_the_reason() -> None:
    assert "missing permission" in classify_send_error(make_forbidden()).description
    assert "not found" in classify_send_error(make_not_found()).description
    assert "HTTP 400" in classify_send_error(make_http_error(400, "Bad Request")).description


# --------------------------------------------------------------------------- #
# send_message_with_retry
# --------------------------------------------------------------------------- #


def test_success_on_first_attempt_does_not_wait(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger="scheduler")
    wait = RecordingWait()
    monkeypatch.setattr(main, "_wait_for_stop", wait)

    async def scenario() -> None:
        send = FlakySend()
        result = await send_message_with_retry(send, log=LOGGER, policy=policy())
        assert result == SendResult(delivered=True, attempts=1, error=None)
        assert send.calls == 1
        assert wait.delays == []

    asyncio.run(scenario())
    assert log_records(caplog, level=logging.WARNING) == []
    assert log_records(caplog, level=logging.ERROR) == []


def test_transient_errors_are_retried_with_exponential_backoff(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger="scheduler")
    wait = RecordingWait()
    monkeypatch.setattr(main, "_wait_for_stop", wait)

    async def scenario() -> None:
        send = FlakySend(make_http_error(503), make_http_error(500), make_http_error(502))
        result = await send_message_with_retry(send, log=LOGGER, policy=policy(max_attempts=4))
        assert result == SendResult(delivered=True, attempts=4, error=None)
        assert send.calls == 4

    asyncio.run(scenario())
    assert wait.delays == [0.5, 1.0, 2.0]

    warnings = log_records(caplog, level=logging.WARNING)
    assert len(warnings) == 3
    for index, record in enumerate(warnings, start=1):
        message = record.getMessage()
        assert f"attempt {index}/4" in message
        assert "kind=transient" in message
        assert "retrying in" in message
        assert record.block == "server-1"
        assert record.server_id == 111
        assert record.channel_id == 1001
    assert "retrying in 0.50s" in warnings[0].getMessage()
    assert "retrying in 1.00s" in warnings[1].getMessage()
    assert "retrying in 2.00s" in warnings[2].getMessage()


def test_persistent_server_error_gives_up_after_max_attempts(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger="scheduler")
    wait = RecordingWait()
    monkeypatch.setattr(main, "_wait_for_stop", wait)

    async def scenario() -> None:
        send = FlakySend(*[make_http_error(503) for _ in range(10)])
        result = await send_message_with_retry(send, log=LOGGER, policy=policy(max_attempts=3))
        assert result.delivered is False
        assert result.attempts == 3
        assert result.error is not None and "HTTP 503" in result.error
        assert send.calls == 3

    asyncio.run(scenario())
    assert wait.delays == [0.5, 1.0]  # no wait after the final failed attempt
    giving_up = log_records(caplog, contains="Giving up after 3 attempt(s)", level=logging.ERROR)
    assert len(giving_up) == 1
    assert "kind=transient" in giving_up[0].getMessage()


def test_rate_limited_exception_waits_retry_after_and_succeeds(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger="scheduler")
    wait = RecordingWait()
    monkeypatch.setattr(main, "_wait_for_stop", wait)

    async def scenario() -> None:
        send = FlakySend(make_rate_limited(1.5))
        result = await send_message_with_retry(send, log=LOGGER, policy=policy(jitter=0.5))
        assert result == SendResult(delivered=True, attempts=2, error=None)

    asyncio.run(scenario())
    assert wait.delays == [1.5]  # honours retry_after exactly, regardless of jitter
    warnings = log_records(caplog, contains="kind=rate_limit", level=logging.WARNING)
    assert len(warnings) == 1
    assert "retry_after=1.50s" in warnings[0].getMessage()
    assert "retrying in 1.50s" in warnings[0].getMessage()


def test_http_429_waits_for_retry_after_from_body(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger="scheduler")
    wait = RecordingWait()
    monkeypatch.setattr(main, "_wait_for_stop", wait)

    async def scenario() -> None:
        exc = make_http_error(429, payload={"message": "You are being rate limited.", "retry_after": 0.75})
        send = FlakySend(exc)
        result = await send_message_with_retry(send, log=LOGGER, policy=policy())
        assert result.delivered is True
        assert result.attempts == 2

    asyncio.run(scenario())
    assert wait.delays == [0.75]
    assert log_records(caplog, contains="kind=rate_limit", level=logging.WARNING)


def test_rate_limit_retry_after_is_capped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wait = RecordingWait()
    monkeypatch.setattr(main, "_wait_for_stop", wait)

    async def scenario() -> None:
        send = FlakySend(make_rate_limited(9999.0))
        result = await send_message_with_retry(send, log=LOGGER, policy=policy(max_rate_limit_wait=12.0))
        assert result.delivered is True

    asyncio.run(scenario())
    assert wait.delays == [12.0]


@pytest.mark.parametrize(
    ("exc", "expected_kind"),
    [
        (make_forbidden("Missing Permissions"), "permanent"),
        (make_not_found("Unknown Channel"), "permanent"),
        (make_http_error(400, "Cannot send an empty message"), "permanent"),
        (make_http_error(403, "Missing Access"), "permanent"),
        (make_http_error(413, "Payload Too Large"), "permanent"),
    ],
)
def test_permanent_errors_are_never_retried(
    exc: BaseException,
    expected_kind: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG, logger="scheduler")
    wait = RecordingWait()
    monkeypatch.setattr(main, "_wait_for_stop", wait)

    async def scenario() -> None:
        send = FlakySend(exc, exc, exc)
        result = await send_message_with_retry(send, log=LOGGER, policy=policy(max_attempts=4))
        assert result.delivered is False
        assert result.attempts == 1
        assert send.calls == 1

    asyncio.run(scenario())
    assert wait.delays == []
    failure = log_records(caplog, contains="Permanent send failure", level=logging.ERROR)
    assert len(failure) == 1
    assert f"kind={expected_kind}" in failure[0].getMessage()
    assert "attempt 1/4" in failure[0].getMessage()
    assert log_records(caplog, level=logging.WARNING) == []


def test_unexpected_exception_is_logged_with_traceback_and_not_retried(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger="scheduler")
    wait = RecordingWait()
    monkeypatch.setattr(main, "_wait_for_stop", wait)

    async def scenario() -> None:
        send = FlakySend(RuntimeError("boom"))
        result = await send_message_with_retry(send, log=LOGGER, policy=policy(max_attempts=4))
        assert result.delivered is False
        assert result.attempts == 1
        assert send.calls == 1
        assert "RuntimeError" in (result.error or "")

    asyncio.run(scenario())
    assert wait.delays == []
    records = log_records(caplog, contains="Unexpected error while sending", level=logging.ERROR)
    assert len(records) == 1
    assert records[0].exc_info is not None
    assert records[0].exc_info[0] is RuntimeError
    assert records[0].block == "server-1"
    assert records[0].channel_id == 1001


def test_network_interruption_is_retried(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger="scheduler")
    wait = RecordingWait()
    monkeypatch.setattr(main, "_wait_for_stop", wait)

    async def scenario() -> None:
        send = FlakySend(aiohttp.ClientConnectionError("connection reset"), ConnectionResetError("peer reset"))
        result = await send_message_with_retry(send, log=LOGGER, policy=policy())
        assert result.delivered is True
        assert result.attempts == 3
        assert send.calls == 3

    asyncio.run(scenario())
    assert wait.delays == [0.5, 1.0]
    warnings = log_records(caplog, contains="network error", level=logging.WARNING)
    assert len(warnings) == 2
    assert all("kind=transient" in record.getMessage() for record in warnings)


def test_stop_event_during_backoff_aborts_retry_immediately(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG, logger="scheduler")

    async def scenario() -> None:
        stop_event = asyncio.Event()
        stop_event.set()  # shutdown requested while the backoff would be running

        async def send() -> str:
            raise make_http_error(503)

        loop = asyncio.get_running_loop()
        started = loop.time()
        result = await send_message_with_retry(
            send,
            log=LOGGER,
            policy=policy(max_attempts=4, base_delay=30.0, max_delay=30.0, jitter=0.0),
            stop_event=stop_event,
        )
        elapsed = loop.time() - started
        assert result.delivered is False
        assert result.attempts == 1
        assert "shutdown requested" in (result.error or "")
        assert elapsed < 0.5

    asyncio.run(scenario())
    aborted = log_records(caplog, contains="Retry aborted because shutdown was requested", level=logging.INFO)
    assert len(aborted) == 1


def test_cancellation_during_backoff_propagates_immediately() -> None:
    async def scenario() -> None:
        started = asyncio.Event()

        async def send() -> str:
            started.set()
            raise make_http_error(503)

        task = asyncio.create_task(
            send_message_with_retry(
                send,
                log=LOGGER,
                policy=policy(max_attempts=4, base_delay=30.0, max_delay=30.0, jitter=0.0),
            )
        )
        await asyncio.wait_for(started.wait(), timeout=1)
        await asyncio.sleep(0.02)  # let the retry enter its 30s backoff wait
        loop = asyncio.get_running_loop()
        cancelled_at = loop.time()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert loop.time() - cancelled_at < 0.5

    asyncio.run(scenario())


def test_cancelled_error_from_send_is_not_treated_as_failure() -> None:
    async def scenario() -> None:
        send = FlakySend(asyncio.CancelledError())
        with pytest.raises(asyncio.CancelledError):
            await send_message_with_retry(send, log=LOGGER, policy=policy())
        assert send.calls == 1

    asyncio.run(scenario())


def test_stop_event_is_passed_to_backoff_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    wait = RecordingWait()
    monkeypatch.setattr(main, "_wait_for_stop", wait)

    async def scenario() -> None:
        stop_event = asyncio.Event()

        async def send() -> str:
            raise make_http_error(503)

        await send_message_with_retry(send, log=LOGGER, policy=policy(max_attempts=2), stop_event=stop_event)
        assert wait.stop_events == [stop_event]

    asyncio.run(scenario())
