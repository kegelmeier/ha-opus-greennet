"""Too many event streams: HTTP 409 with gateway code 8700.

Gateway REST API 1.0, section 5.7 (firmware 2.1.002 and later). The answer
arrives before any document, so it is recognised before the stream starts:
no plain fallback request, the longest backoff pause, one warning and a
counter in the stream diagnostics. A 409 without that code keeps the previous
behaviour.
"""

from __future__ import annotations

import logging
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest

from custom_components.opus_greennet import api
from custom_components.opus_greennet.api import (
    OpusGatewayClient,
    OpusResponseError,
    OpusStreamLimitError,
)
from custom_components.opus_greennet.coordinator import (
    STREAM_BACKOFF_MAX,
    OpusGreenNetCoordinator,
    stream_retry_delay,
)
from tests.fake_gateway import FakeGateway

MODULE = "custom_components.opus_greennet.coordinator"
STREAM = "/devices/stream"
DEVICES = {"header": {"content": "devices"}, "devices": []}


@pytest.fixture
async def session():
    async with aiohttp.ClientSession() as client_session:
        yield client_session


def _client(session: aiohttp.ClientSession, gateway: FakeGateway):
    config = gateway.config
    return OpusGatewayClient(
        session,
        config["host"],
        config["port"],
        config["username"],
        config["password"],
    )


async def _drain(client: OpusGatewayClient) -> list[dict]:
    return [document async for document in client.async_stream()]


# ── client ──────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("code", [8700, "8700"])
async def test_stream_limit_is_recognised_without_a_fallback_request(
    session: aiohttp.ClientSession, gateway: FakeGateway, code: object
) -> None:
    gateway.status[STREAM] = 409
    gateway.error_codes[STREAM] = code
    client = _client(session, gateway)
    with pytest.raises(OpusStreamLimitError, match="8700") as raised:
        await _drain(client)
    assert raised.value.http_status == 409
    # One line-framed request; no plain request that would need another stream.
    assert len(gateway.requests_to("GET", STREAM)) == 1
    assert client.stream_framing is None


@pytest.mark.parametrize(
    "code",
    [None, 8701, True, "87OO", 8700.5, pytest.param("8" * 5000, id="overlong")],
)
async def test_conflict_without_the_limit_code_falls_back_as_before(
    session: aiohttp.ClientSession, gateway: FakeGateway, code: object
) -> None:
    gateway.status[STREAM] = 409
    if code is not None:
        gateway.error_codes[STREAM] = code
    client = _client(session, gateway)
    with pytest.raises(OpusResponseError, match="status 409") as raised:
        await _drain(client)
    assert not isinstance(raised.value, OpusStreamLimitError)
    # Line framed, then once plain, in the same attempt (unchanged).
    assert len(gateway.requests_to("GET", STREAM)) == 2


@pytest.mark.parametrize("body", ["", "not json", "[]", '{"header": []}'])
def test_unreadable_answers_carry_no_code(body: str) -> None:
    assert api._header_code(body) is None  # noqa: SLF001


def test_an_overlong_digit_string_is_no_code() -> None:
    """Python refuses to convert very long digit strings; that is no code."""
    body = '{"header": {"code": "%s"}}' % ("8" * 5000)
    assert api._header_code(body) is None  # noqa: SLF001


async def test_an_oversized_conflict_answer_is_no_stream_limit(
    session: aiohttp.ClientSession, gateway: FakeGateway
) -> None:
    gateway.status[STREAM] = 409
    gateway.error_codes[STREAM] = 8700
    client = _client(session, gateway)
    with (
        patch.object(api, "MAX_RESPONSE_SIZE", 8),
        pytest.raises(OpusResponseError, match="status 409") as raised,
    ):
        await _drain(client)
    assert not isinstance(raised.value, OpusStreamLimitError)


# ── coordinator ─────────────────────────────────────────────────────────────


async def _run(errors: list[Exception]) -> tuple[OpusGreenNetCoordinator, list]:
    """Run a stream reader that fails with ``errors``; return it and its pauses."""
    coord = OpusGreenNetCoordinator(MagicMock(), MagicMock(), "AABB0011")
    coord.client.async_get = AsyncMock()
    coord.client.stream_framing = None
    pending = list(errors)

    def stream():
        error = pending.pop(0)

        async def play():
            raise error
            yield DEVICES  # pragma: no cover

        return play()

    coord.client.async_stream = stream
    delays: list[float] = []

    async def sleep(delay: float) -> None:
        delays.append(delay)
        if not pending:
            coord._unloaded = True  # noqa: SLF001

    with (
        patch(f"{MODULE}.async_dispatcher_send"),
        patch(f"{MODULE}.asyncio.sleep", sleep),
        patch(f"{MODULE}.random.random", return_value=0.0),
    ):
        await coord._async_run_stream(coord._stream_generation)  # noqa: SLF001
    return coord, delays


def _limit() -> OpusStreamLimitError:
    return OpusStreamLimitError("too many event streams", 409, http_status=409)


async def test_stream_limit_waits_the_longest_pause_and_warns_once(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.DEBUG, logger=MODULE):
        coord, delays = await _run([_limit(), _limit()])

    assert delays == [STREAM_BACKOFF_MAX, STREAM_BACKOFF_MAX]
    warnings = [
        record
        for record in caplog.records
        if record.levelno == logging.WARNING and "8700" in record.getMessage()
    ]
    assert len(warnings) == 1
    assert coord.stream_diagnostics()["limit_rejections"] == 2
    assert coord.stream_attempts == 2


async def test_conflict_without_the_limit_code_keeps_the_normal_backoff(
    caplog: pytest.LogCaptureFixture,
) -> None:
    conflict = OpusResponseError("status 409", 409, http_status=409)
    with caplog.at_level(logging.DEBUG, logger=MODULE):
        coord, delays = await _run([conflict])

    assert delays == [stream_retry_delay(0, 0.0)]
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert coord.stream_diagnostics()["limit_rejections"] == 0
