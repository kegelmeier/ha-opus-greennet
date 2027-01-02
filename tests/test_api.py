"""Tests for the REST client, its error mapping and the stream splitter."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import aiohttp
import pytest

from custom_components.opus_greennet import api
from custom_components.opus_greennet.api import (
    MAX_DOCUMENT_SIZE,
    PRIORITY_BACKGROUND,
    PRIORITY_COMMAND,
    PRIORITY_QUERY,
    BlindMove,
    JsonDocumentSplitter,
    OpusAuthError,
    OpusConnectionError,
    OpusGatewayClient,
    OpusResponseError,
    OpusTimeoutError,
    PriorityLock,
    decode_response,
    gateway_uptime_value,
    response_status,
)
from tests.fake_gateway import FakeGateway, device_object


@pytest.fixture
async def session():
    async with aiohttp.ClientSession() as client_session:
        yield client_session


def _client(session: aiohttp.ClientSession, gateway: FakeGateway, **kw):
    config = {**gateway.config, **kw}
    return OpusGatewayClient(
        session,
        config["host"],
        config["port"],
        config["username"],
        config["password"],
    )


# ── response validation ────────────────────────────────────────────────────


@pytest.mark.parametrize("status", [200, 201, 200.0, "200"])
def test_decode_response_accepts_success(status: object) -> None:
    assert (
        decode_response(json.dumps({"header": {"httpStatus": status}, "x": 1}))["x"]
        == 1
    )


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        ("not json", "invalid JSON"),
        ("[]", "invalid response object"),
        ("{}", "invalid response object"),
        ('{"x": 1}', "missing its status"),
        ('{"header": {"httpStatus": true}}', "invalid status"),
        ('{"header": {"httpStatus": 200.5}}', "invalid status"),
        ('{"header": {"httpStatus": "abc"}}', "invalid status"),
        ('{"header": {"httpStatus": []}}', "invalid status"),
        ('{"header": {"httpStatus": 400}}', "status 400"),
        (
            '{"header": {"httpStatus": 400, "message": "no matching group found"}}',
            "status 400: no matching group found",
        ),
    ],
)
def test_decode_response_rejects(text: str, reason: str) -> None:
    with pytest.raises(OpusResponseError, match=reason):
        decode_response(text)


_GATEWAY_ERROR_TEXT = "no matching group\nplease retry\r\x1b[31m\x00\u2028tab\there"
_OVERSIZED_ERROR_TEXT = _GATEWAY_ERROR_TEXT + "x" * 100_000


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        (
            _GATEWAY_ERROR_TEXT,
            "status 400: no matching group please retry  [31m  tab here",
        ),
        (_OVERSIZED_ERROR_TEXT, "status 400"),
    ],
    ids=["printable", "oversized"],
)
def test_decode_response_sanitizes_the_gateway_message(
    message: str, expected: str
) -> None:
    text = json.dumps({"header": {"httpStatus": 400, "message": message}})
    with pytest.raises(OpusResponseError) as raised:
        decode_response(text)
    assert raised.value.reason == expected
    assert str(raised.value) == expected


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        (
            _GATEWAY_ERROR_TEXT,
            "status 500: no matching group please retry  [31m  tab here",
        ),
        (_OVERSIZED_ERROR_TEXT, "status 500"),
    ],
    ids=["printable", "oversized"],
)
def test_http_error_sanitizes_the_gateway_message(message: str, expected: str) -> None:
    text = json.dumps({"header": {"httpStatus": 500, "message": message}})
    error = api._http_error(text, 500)
    assert error.reason == expected
    assert (error.http_status, error.gateway_status) == (500, 500)


def test_decode_response_without_required_status() -> None:
    assert decode_response('{"x": 1}', require_status=False) == {"x": 1}


def test_response_status_overflow() -> None:
    with pytest.raises(ValueError, match="invalid status"):
        response_status({"header": {"httpStatus": "1e999"}})


@pytest.mark.parametrize("value", [3600, 3600.5, "3600"])
def test_uptime_value(value: object) -> None:
    assert gateway_uptime_value({"systemUptimeResponse": {"uptime": value}}) == str(
        value
    )


@pytest.mark.parametrize(
    "data",
    [
        {},
        {"systemUptimeResponse": []},
        {"systemUptimeResponse": {"uptime": True}},
        {"systemUptimeResponse": {"uptime": "soon"}},
        {"systemUptimeResponse": {"uptime": -1}},
        {"systemUptimeResponse": {"uptime": "nan"}},
        {"systemUptimeResponse": {"uptime": "1e999"}},
    ],
)
def test_uptime_value_rejects(data: dict) -> None:
    with pytest.raises(OpusResponseError, match="invalid uptime"):
        gateway_uptime_value(data)


# ── stream splitter ────────────────────────────────────────────────────────


def test_splitter_handles_split_strings_nesting_and_utf8() -> None:
    documents = [
        {"header": {"content": "devices"}, "devices": [{"deviceId": "A"}]},
        {"text": 'brace } bracket ] quote \\" é', "list": [1, {"a": "]"}]},
        [1, 2, 3],
    ]
    raw = "\n".join(json.dumps(doc, indent=2, ensure_ascii=False) for doc in documents)
    data = raw.encode()
    for size in (1, 2, 3, 7, 64, len(data)):
        splitter = JsonDocumentSplitter()
        found: list[str] = []
        for start in range(0, len(data), size):
            found.extend(splitter.feed(data[start : start + size]))
        assert [json.loads(text) for text in found] == documents


def test_splitter_rejects_garbage_between_documents() -> None:
    with pytest.raises(OpusResponseError, match="invalid data"):
        JsonDocumentSplitter().feed(b'{"a": 1} x')


def test_splitter_limits_document_size() -> None:
    splitter = JsonDocumentSplitter(max_size=10)
    with pytest.raises(OpusResponseError, match="too large"):
        splitter.feed(b'{"a": "0123456789"')


def test_splitter_limits_a_complete_document_within_one_chunk() -> None:
    """Phase R4, finding B-3: not only remainders growing across chunks."""
    splitter = JsonDocumentSplitter(max_size=10)
    with pytest.raises(OpusResponseError, match="too large"):
        splitter.feed(b'{"a": "0123456789"}')


def test_splitter_limits_a_document_completed_in_a_later_chunk() -> None:
    splitter = JsonDocumentSplitter(max_size=12)
    assert splitter.feed(b'{"a": "01') == []
    with pytest.raises(OpusResponseError, match="too large"):
        splitter.feed(b'23456789"}')


def test_splitter_accepts_documents_up_to_the_limit() -> None:
    document = b'{"a": "0123"}'
    splitter = JsonDocumentSplitter(max_size=len(document))
    assert splitter.feed(document + b" " + document) == [document.decode()] * 2
    # The size of one document never adds up across documents.
    assert splitter.feed(document) == [document.decode()]


def test_splitter_default_limit_is_unchanged() -> None:
    assert MAX_DOCUMENT_SIZE == 8 * 1024 * 1024


# ── priority lock ──────────────────────────────────────────────────────────


async def test_an_urgent_waiter_overtakes_other_devices_only() -> None:
    """An earlier command for the same device moves up with the urgent one."""
    lock = PriorityLock()
    await lock.acquire()
    order: list[str] = []

    async def worker(name: str, **options: Any) -> None:
        await lock.acquire(**options)
        order.append(name)
        lock.release()

    tasks = [
        asyncio.create_task(worker("lamp", device_id="LAMP")),
        asyncio.create_task(worker("query", priority=PRIORITY_QUERY, urgency=2)),
        asyncio.create_task(worker("down", device_id="BLIND")),
        asyncio.create_task(worker("up", device_id="OTHER", urgency=1)),
        asyncio.create_task(worker("stop", device_id="BLIND", urgency=2)),
        asyncio.create_task(worker("later", device_id="BLIND")),
    ]
    await asyncio.sleep(0)
    lock.release()
    await asyncio.gather(*tasks)
    assert order == ["down", "stop", "up", "lamp", "later", "query"]


async def test_an_opening_blind_takes_the_turn_of_another_movement() -> None:
    """Everything else keeps its turn, and so does the order for one device."""
    lock = PriorityLock()
    await lock.acquire()
    order: list[str] = []

    async def worker(name: str, **options: Any) -> None:
        await lock.acquire(**options)
        order.append(name)
        lock.release()

    opens, moves = BlindMove.OPENS, BlindMove.MOVES
    given_up = asyncio.create_task(worker("gone", device_id="D", move=opens))
    tasks = [
        asyncio.create_task(worker("lamp", device_id="LAMP")),
        asyncio.create_task(worker("A down", device_id="A", move=moves)),
        asyncio.create_task(worker("heating", device_id="HEATING")),
        asyncio.create_task(worker("B free", device_id="B")),
        asyncio.create_task(worker("C down", device_id="C", move=moves)),
        asyncio.create_task(worker("C up", device_id="C", move=opens)),
        asyncio.create_task(worker("B up", device_id="B", move=opens)),
    ]
    await asyncio.sleep(0)
    given_up.cancel()
    lock.release()
    await asyncio.gather(*tasks)
    assert order == ["lamp", "C down", "heating", "B free", "C up", "B up", "A down"]


async def test_a_movement_that_waits_longer_stays_before_the_next_of_its_device() -> (
    None
):
    lock = PriorityLock()
    await lock.acquire()
    order: list[str] = []

    async def worker(name: str, **options: Any) -> None:
        await lock.acquire(**options)
        order.append(name)
        lock.release()

    opens, moves = BlindMove.OPENS, BlindMove.MOVES
    tasks = [
        asyncio.create_task(worker("A down", device_id="A", move=moves)),
        asyncio.create_task(worker("A free", device_id="A")),
        asyncio.create_task(worker("lamp", device_id="LAMP")),
        asyncio.create_task(worker("B up", device_id="B", move=opens)),
        asyncio.create_task(worker("C up", device_id="C", move=opens)),
    ]
    await asyncio.sleep(0)
    lock.release()
    await asyncio.gather(*tasks)
    assert order == ["B up", "C up", "lamp", "A down", "A free"]


async def test_an_opening_blind_does_not_delay_a_stop() -> None:
    lock = PriorityLock()
    await lock.acquire()
    order: list[str] = []

    async def worker(name: str, **options: Any) -> None:
        await lock.acquire(**options)
        order.append(name)
        lock.release()

    tasks = [
        asyncio.create_task(worker("down", device_id="A", move=BlindMove.MOVES)),
        asyncio.create_task(worker("up", device_id="B", move=BlindMove.OPENS)),
        asyncio.create_task(worker("stop", device_id="A", urgency=2)),
    ]
    await asyncio.sleep(0)
    lock.release()
    await asyncio.gather(*tasks)
    assert order == ["down", "stop", "up"]


async def test_priority_lock_orders_waiters_by_priority_then_fifo() -> None:
    lock = PriorityLock()
    order: list[str] = []
    await lock.acquire()

    async def waiter(name: str, priority: int) -> None:
        await lock.acquire(priority)
        order.append(name)
        lock.release()

    tasks = [
        asyncio.create_task(waiter("background", PRIORITY_BACKGROUND)),
        asyncio.create_task(waiter("query", PRIORITY_QUERY)),
        asyncio.create_task(waiter("command-1", PRIORITY_COMMAND)),
        asyncio.create_task(waiter("command-2", PRIORITY_COMMAND)),
    ]
    await asyncio.sleep(0)
    assert lock.queue_depth == 4
    lock.release()
    await asyncio.gather(*tasks)
    assert order == ["command-1", "command-2", "query", "background"]
    assert not lock.locked()


async def test_priority_lock_cancelled_waiter_leaves_queue() -> None:
    lock = PriorityLock()
    await lock.acquire()
    task = asyncio.create_task(lock.acquire())
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert lock.queue_depth == 0
    lock.release()
    assert not lock.locked()


async def test_priority_lock_cancel_after_handover_releases() -> None:
    lock = PriorityLock()
    await lock.acquire()
    task = asyncio.create_task(lock.acquire())
    await asyncio.sleep(0)
    lock.release()  # hands ownership to the waiter
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not lock.locked()


async def test_priority_lock_cancel_before_a_release_raises_cancelled() -> None:
    """``release`` drops the cancelled waiter before that waiter resumes."""
    lock = PriorityLock()
    await lock.acquire()
    task = asyncio.create_task(lock.acquire())
    await asyncio.sleep(0)
    task.cancel()
    lock.release()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert lock.queue_depth == 0
    assert not lock.locked()


async def test_priority_lock_cancel_before_a_release_hands_over_to_the_next() -> None:
    lock = PriorityLock()
    await lock.acquire()
    cancelled = asyncio.create_task(lock.acquire())
    await asyncio.sleep(0)
    waiting = asyncio.create_task(lock.acquire())
    await asyncio.sleep(0)
    cancelled.cancel()
    lock.release()
    with pytest.raises(asyncio.CancelledError):
        await cancelled
    await waiting
    assert lock.locked()
    assert lock.queue_depth == 0
    lock.release()
    assert not lock.locked()


# ── HTTP ───────────────────────────────────────────────────────────────────


async def test_get_and_put_use_basic_auth(
    session: aiohttp.ClientSession, gateway: FakeGateway
) -> None:
    gateway.devices = [device_object("DEV1", "D2-01-01")]
    client = _client(session, gateway)
    info = await client.async_get("/system/info")
    assert info["systemInfo"]["eurid"] == gateway.eurid
    ack = await client.async_put(
        client.device_path("DEV1", "state"),
        {"state": {"functions": [{"key": "switch", "value": "on"}]}},
    )
    assert ack["header"]["httpStatus"] == 200
    assert gateway.requests[-1] == (
        "PUT",
        "/devices/DEV1/state",
        {"state": {"functions": [{"key": "switch", "value": "on"}]}},
    )


def test_device_path_quotes_identifiers() -> None:
    assert OpusGatewayClient.device_path("A/B", "state") == "/devices/A%2FB/state"


def test_ipv6_host_is_bracketed() -> None:
    client = OpusGatewayClient(None, "fe80::1", 8080, "admin", "pw")  # type: ignore[arg-type]
    assert client._base_url == "http://[fe80::1]:8080"  # noqa: SLF001


async def test_wrong_credentials_raise_auth_error(
    session: aiohttp.ClientSession, gateway: FakeGateway
) -> None:
    client = _client(session, gateway, password="wrong")
    with pytest.raises(OpusAuthError):
        await client.async_get("/system/info")
    with pytest.raises(OpusAuthError):
        async for _ in client.async_stream():
            pass  # pragma: no cover


async def test_error_status_raises_response_error_with_gateway_message(
    session: aiohttp.ClientSession, gateway: FakeGateway
) -> None:
    gateway.status["/devices/DEV1/state"] = 500
    client = _client(session, gateway)
    with pytest.raises(OpusResponseError, match="status 500: forced failure") as err:
        await client.async_put("/devices/DEV1/state", {"state": {}})
    assert err.value.status == 500


async def test_error_status_without_body(
    session: aiohttp.ClientSession, gateway: FakeGateway
) -> None:
    gateway.responses["/system/info"] = ""
    gateway.status.clear()
    client = _client(session, gateway)
    # An empty 200 body is invalid JSON.
    with pytest.raises(OpusResponseError, match="invalid JSON"):
        await client.async_get("/system/info")


async def test_unknown_path_reports_status(
    session: aiohttp.ClientSession, gateway: FakeGateway
) -> None:
    client = _client(session, gateway)
    with pytest.raises(OpusResponseError, match="status 404"):
        await client.async_get("/nothing")


async def test_empty_error_response_reports_http_status(
    session: aiohttp.ClientSession, gateway: FakeGateway
) -> None:
    client = _client(session, gateway)
    gateway.stream_preamble = []
    gateway.status["/devices/stream"] = 503
    with pytest.raises(OpusResponseError, match="status 503"):
        async for _ in client.async_stream():
            pass  # pragma: no cover


async def test_timeout_raises_timeout_error(
    session: aiohttp.ClientSession, gateway: FakeGateway
) -> None:
    gateway.delays["/system/uptime"] = 1
    client = _client(session, gateway)
    with pytest.raises(OpusTimeoutError):
        await client.async_get("/system/uptime", timeout=0.05)


async def test_connection_refused_raises_connection_error(
    session: aiohttp.ClientSession, gateway: FakeGateway
) -> None:
    client = _client(session, gateway)
    await gateway.stop()
    with pytest.raises(OpusConnectionError) as err:
        await client.async_get("/system/info")
    assert not isinstance(err.value, OpusTimeoutError)
    with pytest.raises(OpusConnectionError):
        async for _ in client.async_stream():
            pass  # pragma: no cover


async def test_stream_yields_device_list_then_events(
    session: aiohttp.ClientSession, gateway: FakeGateway
) -> None:
    gateway.devices = [device_object("DEV1", "D2-01-01")]
    client = _client(session, gateway)
    received: list[dict] = []

    async def consume() -> None:
        async for document in client.async_stream():
            received.append(document)

    task = asyncio.create_task(consume())
    await gateway.wait_for_stream()
    # Non-object documents are skipped.
    await gateway.push("[1, 2]")
    await gateway.push({"header": {"content": "telegram"}, "telegram": {}})
    await gateway.close_streams()
    await asyncio.wait_for(task, 5)
    assert [doc["header"]["content"] for doc in received] == ["devices", "telegram"]


async def test_stream_invalid_json_raises_response_error(
    session: aiohttp.ClientSession, gateway: FakeGateway
) -> None:
    client = _client(session, gateway)
    gateway.stream_preamble = ['{"a": tru}']
    with pytest.raises(OpusResponseError, match="invalid JSON"):
        async for _ in client.async_stream():
            pass  # pragma: no cover


async def test_stream_with_too_deep_nesting_raises_response_error(
    session: aiohttp.ClientSession, gateway: FakeGateway
) -> None:
    gateway.stream_preamble = ['{"a": ' + "[" * 200_000 + "]" * 200_000 + "}"]
    with pytest.raises(OpusResponseError, match="invalid JSON"):
        async for _ in _client(session, gateway).async_stream():
            pass


async def test_stream_read_timeout_raises_timeout_error(
    session: aiohttp.ClientSession,
    gateway: FakeGateway,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("custom_components.opus_greennet.api.STREAM_IDLE_TIMEOUT", 0.05)
    client = _client(session, gateway)
    with pytest.raises(OpusTimeoutError, match="silent"):
        async for _ in client.async_stream():
            pass


# ── redirects and response size ────────────────────────────────────────────


async def test_requests_do_not_follow_redirects(
    session: aiohttp.ClientSession, gateway: FakeGateway
) -> None:
    gateway.redirects["/system/info"] = "/elsewhere"
    with pytest.raises(OpusResponseError) as err:
        await _client(session, gateway).async_get("/system/info")
    assert err.value.http_status == 302
    assert gateway.requests_to("GET", "/elsewhere") == []


async def test_stream_does_not_follow_redirects(
    session: aiohttp.ClientSession, gateway: FakeGateway
) -> None:
    gateway.redirects["/devices/stream"] = "/elsewhere"
    with pytest.raises(OpusResponseError, match="status 302"):
        async for _document in _client(session, gateway).async_stream():
            pass
    assert gateway.requests_to("GET", "/elsewhere") == []


@pytest.mark.parametrize("chunked", [False, True])
async def test_oversized_response_is_refused(
    session: aiohttp.ClientSession,
    gateway: FakeGateway,
    monkeypatch: pytest.MonkeyPatch,
    chunked: bool,
) -> None:
    monkeypatch.setattr(api, "MAX_RESPONSE_SIZE", 1024)
    monkeypatch.setattr(api, "_READ_CHUNK_SIZE", 256)
    gateway.responses["/system/info"] = {
        "header": {"httpStatus": 200},
        "padding": "x" * 2048,
    }
    if chunked:
        gateway.chunked.add("/system/info")
    with pytest.raises(OpusResponseError, match="too large"):
        await _client(session, gateway).async_get("/system/info")


async def test_response_up_to_the_limit_is_read(
    session: aiohttp.ClientSession,
    gateway: FakeGateway,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(api, "MAX_RESPONSE_SIZE", 4096)
    monkeypatch.setattr(api, "_READ_CHUNK_SIZE", 256)
    # Multi-byte characters split across chunks decode as a whole.
    gateway.responses["/system/info"] = json.dumps(
        {"header": {"httpStatus": 200}, "padding": "ä" * 1000}, ensure_ascii=False
    )
    gateway.chunked.add("/system/info")
    document = await _client(session, gateway).async_get("/system/info")
    assert document["padding"] == "ä" * 1000
