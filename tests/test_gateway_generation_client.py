"""REST client of the two gateway generations.

Gateways before WebUI 2026 are reached over plain HTTP with basic
authentication. Gateways with WebUI 2026 are reached over HTTPS, pinned to the
remembered certificate, with a user login and a token. The login endpoint and
the token header are assumptions (see ``api.py``); these tests pin the
contract of the client around them: the credentials go only into the login, the
token stays in memory, a rejected token is never answered by repeating the
request, and nothing secret appears in an error text.

The tests use a fake session, so they need neither Home Assistant nor a TLS
server.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import aiohttp
import pytest

from custom_components.opus_greennet import api
from custom_components.opus_greennet.api import (
    GENERATION_LEGACY,
    GENERATION_WEBUI_2026,
    OpusAuthError,
    OpusCertificateError,
    OpusConnectionError,
    OpusGatewayClient,
    OpusNotReadyError,
    OpusPermissionError,
    OpusRateLimitedError,
    OpusResponseError,
    OpusSetupRequiredError,
    OpusTokenExpiredError,
    async_probe_webui_2026,
    async_probe_webui_2026_status,
    async_read_certificate_fingerprint,
)

PIN = hashlib.sha256(b"certificate of the gateway").hexdigest()
PASSWORD = "S3cret-passw0rd"
TOKEN = "tok-123"
INFO = json.dumps({"header": {"httpStatus": 200}, "systemInfo": {"eurid": "AABB0011"}})
LOGIN_OK = json.dumps({"token": TOKEN})


class FakeResponse:
    """The parts of ``aiohttp.ClientResponse`` the client reads."""

    def __init__(
        self, status: int = 200, body: str = INFO, headers: dict[str, str] | None = None
    ) -> None:
        self.status = status
        self.headers = headers or {}
        self._body = body.encode()
        self.content_length = len(self._body)
        self.content = self
        # aiohttp releases the connection of a response that was read completely.
        self.connection = None

    async def iter_chunked(self, size: int):
        yield self._body

    async def iter_any(self):
        yield self._body


class _Context:
    def __init__(self, outcome: FakeResponse | BaseException) -> None:
        self._outcome = outcome

    async def __aenter__(self) -> FakeResponse:
        if isinstance(self._outcome, BaseException):
            raise self._outcome
        return self._outcome

    async def __aexit__(self, *exc_info: object) -> None:
        return None


class FakeSession:
    """Answers in the order given and records every call."""

    def __init__(self, *outcomes: FakeResponse | BaseException, delay: float = 0):
        self.calls: list[SimpleNamespace] = []
        self._outcomes = list(outcomes)
        self._delay = delay

    def _next(self, method: str, url: str, kwargs: dict[str, Any]) -> _Context:
        self.calls.append(SimpleNamespace(method=method, url=url, **kwargs))
        return _Context(self._outcomes.pop(0))

    def request(self, method: str, url: str, **kwargs: Any) -> _Context:
        return self._next(method, url, kwargs)

    def get(self, url: str, **kwargs: Any) -> _Context:
        return self._next("GET", url, kwargs)

    def post(self, url: str, **kwargs: Any) -> _Context:
        return self._next("POST", url, kwargs)


def _legacy(session: FakeSession, port: int = 8080) -> OpusGatewayClient:
    return OpusGatewayClient(session, "192.168.1.5", port, "admin", "AABB0011")  # type: ignore[arg-type]


def _new(
    session: FakeSession, fingerprint: str | None = PIN, host: str = "192.168.1.5"
) -> OpusGatewayClient:
    return OpusGatewayClient(
        session,  # type: ignore[arg-type]
        host,
        443,
        "installer",
        PASSWORD,
        generation=GENERATION_WEBUI_2026,
        fingerprint=fingerprint,
    )


# ── the earlier generation is unchanged ────────────────────────────────────


async def test_the_earlier_generation_uses_plain_http_and_basic_authentication():
    session = FakeSession(FakeResponse())
    client = _legacy(session)

    await client.async_get("/system/info")

    (call,) = session.calls
    assert call.url == "http://192.168.1.5:8080/system/info"
    assert call.headers["Authorization"].startswith("Basic ")
    assert call.ssl is True
    assert client.generation == GENERATION_LEGACY


async def test_the_default_generation_is_the_earlier_one():
    assert _legacy(FakeSession()).generation == GENERATION_LEGACY


# ── WebUI 2026: login, token, certificate ──────────────────────────────────


async def test_the_first_request_logs_in_and_then_sends_the_token():
    session = FakeSession(FakeResponse(200, LOGIN_OK), FakeResponse())
    client = _new(session)

    await client.async_get("/system/info")

    login, request = session.calls
    assert (login.method, login.url) == ("POST", "https://192.168.1.5:443/auth/login")
    assert login.json == {"username": "installer", "password": PASSWORD}
    assert (request.method, request.url) == (
        "GET",
        "https://192.168.1.5:443/api/core/system/info",
    )
    assert request.headers == {"Authorization": f"Bearer {TOKEN}"}
    # The certificate is pinned for both requests.
    assert isinstance(login.ssl, aiohttp.Fingerprint)
    assert isinstance(request.ssl, aiohttp.Fingerprint)
    assert login.allow_redirects is False
    assert request.allow_redirects is False


async def test_the_token_is_reused():
    session = FakeSession(FakeResponse(200, LOGIN_OK), FakeResponse(), FakeResponse())
    client = _new(session)

    await client.async_get("/system/info")
    await client.async_get("/system/info")

    assert [call.method for call in session.calls] == ["POST", "GET", "GET"]


async def test_requests_made_together_log_in_once():
    class Slow(FakeSession):
        def post(self, url: str, **kwargs: Any) -> _Context:
            self.calls.append(SimpleNamespace(method="POST", url=url, **kwargs))
            return _SlowContext(self._outcomes.pop(0))

    class _SlowContext(_Context):
        async def __aenter__(self) -> FakeResponse:
            await asyncio.sleep(0.01)
            return await super().__aenter__()

    session = Slow(FakeResponse(200, LOGIN_OK), FakeResponse(), FakeResponse())
    client = _new(session)

    await asyncio.gather(
        client.async_get("/system/info"), client.async_get("/system/info")
    )

    assert [call.method for call in session.calls].count("POST") == 1


async def test_a_rejected_token_is_not_retried_but_requested_again_next_time():
    session = FakeSession(
        FakeResponse(200, LOGIN_OK),
        FakeResponse(401, ""),
        FakeResponse(200, json.dumps({"token": "tok-456"})),
        FakeResponse(),
    )
    client = _new(session)

    with pytest.raises(OpusTokenExpiredError):
        await client.async_get("/system/info")
    # The request that met the rejection was sent once and not repeated.
    assert [call.method for call in session.calls] == ["POST", "GET"]

    await client.async_get("/system/info")

    assert [call.method for call in session.calls] == ["POST", "GET", "POST", "GET"]
    assert session.calls[-1].headers == {"Authorization": "Bearer tok-456"}


async def test_a_write_met_by_a_rejected_token_is_not_sent_again():
    session = FakeSession(FakeResponse(200, LOGIN_OK), FakeResponse(401, ""))
    client = _new(session)

    with pytest.raises(OpusTokenExpiredError):
        await client.async_put("/devices/D1/state", {"state": {}})

    assert [call.method for call in session.calls] == ["POST", "PUT"]
    assert session.calls[-1].url == "https://192.168.1.5:443/api/core/devices/D1/state"


def test_a_rejected_token_is_a_connection_problem_not_a_credential_problem():
    """The coordinator treats it as an outage, not as a reason to ask again."""
    assert issubclass(OpusTokenExpiredError, OpusConnectionError)
    assert not issubclass(OpusTokenExpiredError, OpusAuthError)


async def test_403_after_a_login_is_a_permission_error_not_a_new_login():
    """REST API 2.4: 403 means the role is not allowed; the token stays valid."""
    session = FakeSession(
        FakeResponse(200, json.dumps({"token": TOKEN, "role": "viewer"})),
        FakeResponse(403, ""),
        FakeResponse(),
    )
    client = _new(session)

    with pytest.raises(OpusPermissionError) as raised:
        await client.async_get("/system/info")

    assert raised.value.role == "viewer"
    assert not isinstance(raised.value, OpusAuthError | OpusTokenExpiredError)
    assert session.calls[1].url == "https://192.168.1.5:443/api/core/system/info"
    # Not repeated, and the next request reuses the token without a login.
    await client.async_get("/system/info")
    assert [call.method for call in session.calls] == ["POST", "GET", "GET"]
    assert session.calls[-1].headers == {"Authorization": f"Bearer {TOKEN}"}


@pytest.mark.parametrize("role", [None, 5, "", "x" * 33, "admin<br>", "a b"])
async def test_a_missing_or_odd_role_is_reported_as_unknown(role):
    login: dict[str, Any] = {"token": TOKEN}
    if role is not None:
        login["role"] = role
    session = FakeSession(FakeResponse(200, json.dumps(login)), FakeResponse(403, ""))

    with pytest.raises(OpusPermissionError) as raised:
        await _new(session).async_get("/system/info")

    assert raised.value.role is None


async def test_403_on_the_earlier_generation_stays_an_authentication_error():
    session = FakeSession(FakeResponse(403, ""))

    with pytest.raises(OpusAuthError):
        await _legacy(session).async_get("/system/info")


@pytest.mark.parametrize("status", [401, 403])
async def test_a_rejected_login_is_an_authentication_error_without_secrets(status):
    session = FakeSession(FakeResponse(status, ""))
    client = _new(session)

    with pytest.raises(OpusAuthError) as raised:
        await client.async_get("/system/info")

    assert not isinstance(raised.value, OpusTokenExpiredError)
    assert PASSWORD not in str(raised.value)
    assert [call.method for call in session.calls] == ["POST"]


# ── WebUI 2026: login refused for now (REST API 2.4) ───────────────────────


def _rate_limited(
    headers: dict[str, str] | None = None, body: object | None = None
) -> FakeResponse:
    document = {"header": {"httpStatus": 429}, "code": "RATE_LIMITED"}
    if body is not None:
        document["retryAfter"] = body
    return FakeResponse(429, json.dumps(document), headers)


async def test_a_rate_limited_login_is_its_own_error_and_not_repeated():
    session = FakeSession(_rate_limited({"Retry-After": "30"}))

    with patch.object(api, "monotonic", return_value=1000.0):
        with pytest.raises(OpusRateLimitedError) as raised:
            await _new(session).async_get("/system/info")

    # Not a credential problem: no reauthentication.
    assert isinstance(raised.value, OpusConnectionError)
    assert not isinstance(raised.value, OpusAuthError)
    assert raised.value.retry_after == 30.0
    assert PASSWORD not in str(raised.value)
    # Neither the login nor the request it was for is sent again.
    assert [call.method for call in session.calls] == ["POST"]


async def test_no_login_is_sent_while_the_gateway_asks_to_wait():
    session = FakeSession(
        _rate_limited({"Retry-After": "30"}),
        FakeResponse(200, LOGIN_OK),
        FakeResponse(),
    )
    client = _new(session)

    with patch.object(api, "monotonic", return_value=1000.0):
        with pytest.raises(OpusRateLimitedError):
            await client.async_get("/system/info")
    with patch.object(api, "monotonic", return_value=1020.0):
        with pytest.raises(OpusRateLimitedError) as raised:
            await client.async_get("/system/info")
        assert raised.value.retry_after == 10.0
        assert len(session.calls) == 1
    with patch.object(api, "monotonic", return_value=1030.0):
        await client.async_get("/system/info")

    assert [call.method for call in session.calls] == ["POST", "POST", "GET"]


@pytest.mark.parametrize(
    ("headers", "body", "expected"),
    [
        (None, 45, 45.0),
        (None, "12", 12.0),
        ({"Retry-After": "20"}, 45, 20.0),
        (None, None, api.LOGIN_RETRY_AFTER_DEFAULT),
        (
            {"Retry-After": "Wed, 21 Oct 2026 07:28:00 GMT"},
            None,
            api.LOGIN_RETRY_AFTER_DEFAULT,
        ),
        (None, True, api.LOGIN_RETRY_AFTER_DEFAULT),
        (None, -5, api.LOGIN_RETRY_AFTER_DEFAULT),
        (None, "nan", api.LOGIN_RETRY_AFTER_DEFAULT),
        (None, 0, api.LOGIN_RETRY_AFTER_MIN),
        # Too large for a float: unreadable, not an unhandled OverflowError.
        pytest.param(None, 10**400, api.LOGIN_RETRY_AFTER_DEFAULT, id="too-large"),
        ({"Retry-After": "86400"}, None, api.LOGIN_RETRY_AFTER_MAX),
    ],
)
async def test_the_wait_is_read_bounded_and_has_a_default(headers, body, expected):
    session = FakeSession(_rate_limited(headers, body))

    with patch.object(api, "monotonic", return_value=1000.0):
        with pytest.raises(OpusRateLimitedError) as raised:
            await _new(session).async_get("/system/info")

    assert raised.value.retry_after == expected


@pytest.mark.parametrize("body", ["", "not json", "[]"])
async def test_an_unreadable_429_document_means_the_default_wait(body):
    session = FakeSession(FakeResponse(429, body))

    with patch.object(api, "monotonic", return_value=1000.0):
        with pytest.raises(OpusRateLimitedError) as raised:
            await _new(session).async_get("/system/info")

    assert raised.value.retry_after == api.LOGIN_RETRY_AFTER_DEFAULT


async def test_a_starting_gateway_is_not_ready_and_needs_no_reauthentication():
    session = FakeSession(
        FakeResponse(503, json.dumps({"code": "BACKEND_UNAVAILABLE"})),
        FakeResponse(200, LOGIN_OK),
        FakeResponse(),
    )
    client = _new(session)

    with pytest.raises(OpusNotReadyError) as raised:
        await client.async_get("/system/info")

    assert isinstance(raised.value, OpusConnectionError)
    assert not isinstance(raised.value, OpusAuthError)
    assert [call.method for call in session.calls] == ["POST"]
    # No waiting period: the next request logs in again.
    await client.async_get("/system/info")
    assert [call.method for call in session.calls] == ["POST", "POST", "GET"]


async def test_a_gateway_without_a_user_says_to_set_one_up_in_the_webui():
    session = FakeSession(FakeResponse(409, json.dumps({"code": "SETUP_REQUIRED"})))

    with pytest.raises(OpusSetupRequiredError) as raised:
        await _new(session).async_get("/system/info")

    assert isinstance(raised.value, OpusResponseError)
    assert not isinstance(raised.value, OpusAuthError)
    assert raised.value.http_status == 409
    assert "WebUI" in str(raised.value)
    assert PASSWORD not in str(raised.value)
    assert [call.method for call in session.calls] == ["POST"]


@pytest.mark.parametrize(
    "body", ["", "not json", "[]", "{}", json.dumps({"token": ""}), '{"token": 5}']
)
async def test_a_login_without_a_token_is_a_response_error(body):
    session = FakeSession(FakeResponse(200, body))
    client = _new(session)

    with pytest.raises(OpusResponseError) as raised:
        await client.async_get("/system/info")

    assert PASSWORD not in str(raised.value)


async def test_a_login_with_an_http_error_is_a_response_error():
    session = FakeSession(FakeResponse(500, ""))

    with pytest.raises(OpusResponseError):
        await _new(session).async_get("/system/info")


async def test_the_token_is_not_part_of_an_error_text():
    session = FakeSession(FakeResponse(200, LOGIN_OK), FakeResponse(500, ""))

    with pytest.raises(OpusResponseError) as raised:
        await _new(session).async_get("/system/info")

    assert TOKEN not in str(raised.value)
    assert PASSWORD not in str(raised.value)


async def test_a_changed_certificate_is_reported_as_such():
    mismatch = aiohttp.ServerFingerprintMismatch(
        bytes.fromhex(PIN), b"\x00" * 32, "192.168.1.5", 443
    )
    session = FakeSession(mismatch)

    with pytest.raises(OpusCertificateError) as raised:
        await _new(session).async_get("/system/info")

    # An authentication failure: the connection is trusted again only after
    # the user confirmed the certificate.
    assert isinstance(raised.value, OpusAuthError)
    assert PIN not in str(raised.value)


async def test_a_changed_certificate_is_reported_for_a_request_too():
    mismatch = aiohttp.ServerFingerprintMismatch(
        bytes.fromhex(PIN), b"\x00" * 32, "192.168.1.5", 443
    )
    session = FakeSession(FakeResponse(200, LOGIN_OK), mismatch)

    with pytest.raises(OpusCertificateError):
        await _new(session).async_get("/system/info")


@pytest.mark.parametrize("fingerprint", [None, "", "not hex", "ab" * 16, "ab" * 33])
async def test_without_a_valid_pin_nothing_is_sent(fingerprint):
    session = FakeSession()

    with pytest.raises(OpusCertificateError):
        await _new(session, fingerprint).async_get("/system/info")

    assert session.calls == []


async def test_a_fingerprint_with_colons_is_accepted():
    colon = ":".join(PIN[i : i + 2] for i in range(0, len(PIN), 2)).upper()
    session = FakeSession(FakeResponse(200, LOGIN_OK), FakeResponse())

    await _new(session, colon).async_get("/system/info")

    assert len(session.calls) == 2


async def test_a_network_error_during_the_login_is_a_connection_error():
    session = FakeSession(aiohttp.ClientConnectionError("refused"))

    with pytest.raises(OpusConnectionError):
        await _new(session).async_get("/system/info")


async def test_a_login_that_times_out_is_a_timeout_error():
    session = FakeSession(TimeoutError())

    with pytest.raises(api.OpusTimeoutError):
        await _new(session).async_get("/system/info")


async def test_a_changed_certificate_is_reported_for_the_event_stream():
    mismatch = aiohttp.ServerFingerprintMismatch(
        bytes.fromhex(PIN), b"\x00" * 32, "192.168.1.5", 443
    )
    session = FakeSession(FakeResponse(200, LOGIN_OK), mismatch)

    with pytest.raises(OpusCertificateError):
        async for _ in _new(session).async_stream():
            pass


async def test_ipv6_hosts_are_bracketed_in_the_https_address():
    session = FakeSession(FakeResponse(200, LOGIN_OK), FakeResponse())

    await _new(session, host="fe80::1").async_get("/system/info")

    assert session.calls[0].url == "https://[fe80::1]:443/auth/login"


async def test_the_event_stream_uses_the_token_and_the_pin():
    session = FakeSession(FakeResponse(200, LOGIN_OK), FakeResponse(200, "{}"))
    client = _new(session)

    documents = [document async for document in client.async_stream()]

    login, stream = session.calls
    assert login.method == "POST"
    assert (
        stream.url == "https://192.168.1.5:443/api/core/devices/stream"
        "?delimited=newLine&output=singleLine&duplicates=true"
    )
    assert stream.headers == {"Authorization": f"Bearer {TOKEN}"}
    assert isinstance(stream.ssl, aiohttp.Fingerprint)
    assert documents == [{}]


async def test_a_rejected_token_ends_the_event_stream_with_a_connection_error():
    session = FakeSession(FakeResponse(200, LOGIN_OK), FakeResponse(401, ""))

    with pytest.raises(OpusTokenExpiredError):
        async for _ in _new(session).async_stream():
            pass

    # One attempt: the stream is reopened by the coordinator, not by the client.
    assert [call.method for call in session.calls] == ["POST", "GET"]


# ── recognising the generation ─────────────────────────────────────────────


@pytest.mark.parametrize("key", ["setup_required", "setupRequired"])
async def test_the_setup_status_is_read_without_credentials_or_certificate_check(key):
    session = FakeSession(FakeResponse(200, json.dumps({key: False})))

    assert await async_probe_webui_2026(session, "192.168.1.5", 443) is True  # type: ignore[arg-type]

    (call,) = session.calls
    assert call.url == "https://192.168.1.5:443/auth/setup-status"
    assert call.ssl is False
    assert not hasattr(call, "headers")


def _connector_error(os_error: OSError) -> aiohttp.ClientConnectorError:
    return aiohttp.ClientConnectorError(
        SimpleNamespace(host="192.168.1.5", port=443, ssl=False), os_error
    )


_REFUSED = _connector_error(ConnectionRefusedError(111, "refused"))
_UNREACHABLE = _connector_error(OSError(113, "no route to host"))


@pytest.mark.parametrize(
    "outcome",
    [
        FakeResponse(404, "{}"),
        FakeResponse(200, "{}"),
        FakeResponse(200, '{"setup_required":"false"}'),
        FakeResponse(200, "<html>"),
        FakeResponse(200, "[]"),
        aiohttp.ClientConnectionError("refused"),
        TimeoutError(),
    ],
)
async def test_anything_else_is_not_a_webui_2026_gateway(outcome):
    assert (
        await async_probe_webui_2026(FakeSession(outcome), "192.168.1.5", 443) is False
    )  # type: ignore[arg-type]


async def test_a_refused_port_allows_legacy_setup():
    session = FakeSession(_REFUSED)
    assert await async_probe_webui_2026_status(session, "192.168.1.5", 443) is False  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "outcome",
    [
        FakeResponse(404, "{}"),
        FakeResponse(503, "{}"),
        FakeResponse(200, "{}"),
        FakeResponse(200, "<html>"),
        aiohttp.ClientConnectorSSLError(None, OSError("TLS failure")),
        aiohttp.ClientSSLError(None, OSError("TLS failure")),
        TimeoutError(),
        aiohttp.ServerTimeoutError("slow"),
        aiohttp.ServerDisconnectedError(),
        aiohttp.ClientOSError(104, "connection reset"),
        _UNREACHABLE,
    ],
)
async def test_a_disturbed_probe_is_inconclusive(outcome):
    session = FakeSession(outcome)
    assert await async_probe_webui_2026_status(session, "192.168.1.5", 443) is None  # type: ignore[arg-type]


class _Writer:
    def __init__(self, certificate: bytes | None) -> None:
        self.closed = False
        self._certificate = certificate

    def get_extra_info(self, name: str) -> object:
        certificate = self._certificate
        return SimpleNamespace(getpeercert=lambda binary_form: certificate)

    def close(self) -> None:
        self.closed = True


async def test_the_certificate_fingerprint_is_the_sha256_of_the_certificate():
    writer = _Writer(b"certificate of the gateway")

    async def connect(host, port, **kwargs):
        assert (host, port) == ("192.168.1.5", 443)
        assert kwargs["server_hostname"] == ""
        context = kwargs["ssl"]
        assert context.verify_mode.name == "CERT_NONE"
        assert context.check_hostname is False
        return None, writer

    with patch.object(api.asyncio, "open_connection", connect):
        assert await async_read_certificate_fingerprint("192.168.1.5", 443) == PIN

    assert writer.closed


async def test_an_ipv6_literal_is_connected_without_brackets():
    async def connect(host, port, **kwargs):
        assert host == "fe80::1"
        return None, _Writer(b"x")

    with patch.object(api.asyncio, "open_connection", connect):
        await async_read_certificate_fingerprint("[fe80::1]", 443)


async def test_a_failed_handshake_is_a_connection_error():
    async def connect(host, port, **kwargs):
        raise ConnectionRefusedError

    with (
        patch.object(api.asyncio, "open_connection", connect),
        pytest.raises(OpusConnectionError),
    ):
        await async_read_certificate_fingerprint("192.168.1.5", 443)


async def test_a_gateway_without_a_certificate_is_a_response_error():
    writer = _Writer(None)

    async def connect(host, port, **kwargs):
        return None, writer

    with (
        patch.object(api.asyncio, "open_connection", connect),
        pytest.raises(OpusResponseError),
    ):
        await async_read_certificate_fingerprint("192.168.1.5", 443)

    assert writer.closed
