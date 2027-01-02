"""Client for the OPUS gateway's EnOcean over IP REST API.

Gateways before WebUI 2026 serve every endpoint below on one HTTP port (8080 by
default) with basic authentication. Gateways with WebUI 2026 serve the same
paths over HTTPS (port 443) with a user login and a token, and a self-signed
certificate that is pinned by its fingerprint (see ``OpusGatewayClient``).
Responses are JSON objects carrying their own
``header.httpStatus``. Both statuses are checked: the HTTP status line must
report success (2xx) and the document status must be 200, 201 or 202 (phase
R3, finding B-1). ``GET /devices/stream`` keeps the response open and writes one
JSON document per event: first the complete device list, then every telegram
and device change as it happens. The client asks for one document per line
(``delimited=newLine&output=singleLine``) and for unchanged reports
(``duplicates=true``), and falls back to the plain stream only when the gateway
refuses these parameters.

This module only speaks HTTP. It knows nothing about Home Assistant entities
and never repeats a request; the coordinator maps its exceptions to
translated errors.
"""

from __future__ import annotations

import asyncio
import base64
import codecs
import hashlib
import itertools
import logging
import re
import socket
import ssl
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping
from contextlib import aclosing
from dataclasses import dataclass, field
from enum import IntEnum
from math import ceil, isfinite
from time import monotonic
from typing import Final
from urllib.parse import quote

import aiohttp
from aiohttp.abc import AbstractResolver, ResolveResult

from .wire import JsonObject, as_object, parse_json

_LOGGER = logging.getLogger(__name__)


type GatewaySession = aiohttp.ClientSession


class _CheckedResolver(AbstractResolver):
    """Resolve host names with ``resolve``, which returns only allowed addresses."""

    def __init__(self, resolve: Callable[[str], Awaitable[list[str]]]) -> None:
        """Remember how a name is resolved and checked."""
        self._resolve = resolve

    async def resolve(
        self, host: str, port: int = 0, family: socket.AddressFamily = socket.AF_INET
    ) -> list[ResolveResult]:
        """Return the allowed addresses, or raise before anything is connected."""
        addresses = await self._resolve(host)
        if not addresses:
            raise OSError(None, "The name leads to no address in the local network")
        return [
            ResolveResult(
                hostname=host,
                host=address,
                port=port,
                family=socket.AF_INET6 if ":" in address else socket.AF_INET,
                proto=socket.IPPROTO_TCP,
                flags=socket.AI_NUMERICHOST,
            )
            for address in addresses
        ]

    async def close(self) -> None:
        """Nothing to close; the resolver behind it belongs to Home Assistant."""


def create_checked_session(
    resolve: Callable[[str], Awaitable[list[str]]], user_agent: str
) -> GatewaySession:
    """Return a session that connects a host name only to what ``resolve`` returns.

    Basic credentials go out with every request. Checking the name before the
    request would leave the connection free to resolve it again, to another
    address, so the connection itself uses the checked answer. An IP address is
    connected as it is.
    """
    return aiohttp.ClientSession(
        connector=aiohttp.TCPConnector(
            resolver=_CheckedResolver(resolve), use_dns_cache=False, limit=0
        ),
        max_line_size=MAX_HEADER_SIZE,
        max_field_size=MAX_HEADER_SIZE,
        headers={"User-Agent": user_agent},
    )


# The two access profiles of the client. The integration stores them in its
# entry data (``const.py`` re-exports them); the client module itself must not
# import integration code.
GENERATION_LEGACY: Final = "legacy"
GENERATION_WEBUI_2026: Final = "webui2026"

# Bounds for one request/response exchange (seconds).
REQUEST_TIMEOUT: Final = 10.0
# ReCom reads travel over the radio to the device and back; the gateway
# answers them after several seconds.
RECOM_TIMEOUT: Final = 45.0
CONNECT_TIMEOUT: Final = 10.0
# The logout on the way out must not hold up unloading or stopping.
LOGOUT_TIMEOUT: Final = 5.0
# A healthy stream can stay silent for a long time when nothing changes.
# After this many seconds without data it is reopened; the fresh device list
# that every new stream starts with also resynchronises all state.
STREAM_IDLE_TIMEOUT: Final = 900.0
# TCP keepalive of the stream connection (seconds, seconds, count). When a
# firewall drops only this connection, no data and no error arrives while the
# health probe still succeeds. The operating system then ends the connection
# after about 60 + 3 * 10 = 90 s. An empty TCP packet per idle minute, no HTTP
# request and no radio telegram. It proves the connection, not the gateway
# process, so the idle timeout stays.
STREAM_KEEPALIVE_IDLE: Final = 60
STREAM_KEEPALIVE_INTERVAL: Final = 10
STREAM_KEEPALIVE_COUNT: Final = 3
# Maximum length of a gateway message included in an error text.
MAX_GATEWAY_MESSAGE_LENGTH: Final = 200
# Longest ``header.code`` read from a string (documented codes have four digits).
MAX_GATEWAY_CODE_DIGITS: Final = 9
# Upper bound for one streamed JSON document (the full device list of a large
# installation is a few hundred kilobytes).
MAX_DOCUMENT_SIZE: Final = 8 * 1024 * 1024
# Upper bound for the body of one ordinary (non-stream) response.
MAX_RESPONSE_SIZE: Final = MAX_DOCUMENT_SIZE
# As in the sessions of Home Assistant; the default of aiohttp is 8190 bytes.
MAX_HEADER_SIZE: Final = 64 * 1024
_READ_CHUNK_SIZE: Final = 64 * 1024
# Whoever works longer than this at a stretch lets the rest of Home Assistant go on.
SECONDS_BEFORE_PAUSE: Final = 0.01

_STREAM_PATH: Final = "/devices/stream"
# The MyOPUS WebUI 2026 client uses /api/core for the device and system API
# and authenticates on the gateway root (issue #170).
_WEBUI_CORE_PREFIX: Final = "/api/core"
_SETUP_STATUS_PATH: Final = "/auth/setup-status"
_LOGIN_PATH: Final = "/auth/login"
# Ends the session of a token (Gateway REST API 1.0, section 2.3). Without it
# every login stays on the gateway as a session for 30 days.
_LOGOUT_PATH: Final = "/auth/logout"
_LOGIN_TOKEN_KEY: Final = "token"  # noqa: S105 - JSON key, not a secret
# The login answer names the user's role (REST API 2.5). It is gateway text:
# kept only when it looks like a role name, and used for messages only.
_LOGIN_ROLE_KEY: Final = "role"
_ROLE_PATTERN: Final = re.compile(r"[A-Za-z0-9_.-]{1,32}")
# A login answered with 429 (REST API 2.4, RATE_LIMITED) names its waiting time
# in the ``Retry-After`` header or the ``retryAfter`` field. No login is sent
# before it has passed. The value is bounded; a missing or unreadable one
# means the default (seconds).
LOGIN_RETRY_AFTER_DEFAULT: Final = 60.0
LOGIN_RETRY_AFTER_MIN: Final = 1.0
LOGIN_RETRY_AFTER_MAX: Final = 900.0
_RETRY_AFTER_HEADER: Final = "Retry-After"
_RETRY_AFTER_KEY: Final = "retryAfter"
# Line-delimited stream: one JSON document per line, terminated by CRLF
# (hardware-verified on OPUS-IQ-DOT 1.21.30). The REST API documentation
# (section 5.7, firmware 2.1.002 and later) pairs ``delimited=newLine`` with
# ``output=singleLine``; its default is ``output=formatted``. ``direction`` and
# ``levelOfDetail`` are deliberately not requested (docs/quality/phases).
# ``duplicates=true``: by default the gateway leaves out reports that repeat the
# known value, so the answer to a status query after a missed command never
# arrived (firmware 1.21.31).
_LINE_FRAMING_QUERY: Final = "delimited=newLine&output=singleLine&duplicates=true"
# A line-framed request answered with any other status than 200 is tried once
# more without the parameter, in the same attempt: firmware that does not know
# it may answer 400, 404 or 500 alike. Rejected credentials (401/403) and rate
# limiting (429) say nothing about the parameter and never fall back.
_NO_FALLBACK_STATUSES: Final = frozenset({429})
# Too many event streams open at once: HTTP 409 with ``header.code`` 8700
# (Gateway REST API 1.0, section 5.7, firmware 2.1.002 and later). Another
# stream request, line framed or plain, would only meet the same limit.
STREAM_LIMIT_STATUS: Final = 409
STREAM_LIMIT_CODE: Final = 8700
# Longest digit string read as a gateway code. Python refuses to convert very
# long ones (ValueError); the codes in the gateway documentation are short.
_MAX_CODE_DIGITS: Final = 9

# Queue priorities: lower values are dispatched first. User-initiated control
# commands must never wait behind status queries, and delayed (background)
# reconciliation queries must never compete with either of them.
PRIORITY_COMMAND: Final = 0
PRIORITY_QUERY: Final = 10
PRIORITY_BACKGROUND: Final = 20


class OpusApiError(Exception):
    """Base class for gateway API failures."""


class OpusConnectionError(OpusApiError):
    """The gateway could not be reached or did not answer in time."""


class OpusTimeoutError(OpusConnectionError):
    """The request was sent but no answer arrived (timeout or broken connection).

    Whether the gateway acted on the request is unknown.
    """


class OpusAuthError(OpusApiError):
    """The gateway rejected the credentials."""


class OpusPermissionError(OpusApiError):
    """The gateway accepted the token but the user's role is not allowed (403).

    Logging in again does not help, so it is no authentication failure.
    ``role`` is the role the login answer named, ``None`` when unknown.
    """

    def __init__(self, reason: str, role: str | None = None) -> None:
        """Store the reason and the user's role, if the gateway named it."""
        super().__init__(reason)
        self.role = role


class OpusCertificateError(OpusAuthError):
    """The gateway's certificate is not the remembered one (or none is known).

    It is an authentication failure on purpose: the connection is only trusted
    again after the user confirmed the certificate.
    """


class OpusTokenExpiredError(OpusConnectionError):
    """The gateway rejected the access token (expired or revoked).

    The token is dropped and requested again with the next request; the request
    that met the rejection is not sent again.
    """


class OpusRateLimitedError(OpusConnectionError):
    """The gateway refused the login for now (HTTP 429, too many attempts).

    ``retry_after`` is the remaining waiting time in seconds. Until it has
    passed the client sends no login; the credentials are not in question.
    """

    def __init__(self, reason: str, retry_after: float) -> None:
        """Store the reason and the pause the gateway asks for."""
        super().__init__(reason)
        self.retry_after = retry_after


class OpusNotReadyError(OpusConnectionError):
    """The gateway is starting and cannot log a user in yet (HTTP 503)."""


class OpusResponseError(OpusApiError):
    """The gateway answered with an error status or an invalid document.

    ``status`` is the status that failed: the HTTP status when the status line
    reported an error, otherwise the document status. ``http_status`` and
    ``gateway_status`` keep both values separately (``None`` when unknown, for
    example an unreadable document). ``gateway_code`` is the document's
    ``header.code``, the gateway's reason for the rejection (``None`` when the
    document has none).
    """

    def __init__(
        self,
        reason: str,
        status: int | None = None,
        *,
        http_status: int | None = None,
        gateway_status: int | None = None,
        gateway_code: int | None = None,
    ) -> None:
        """Store the reason and what the gateway answered."""
        super().__init__(reason)
        self.reason = reason
        self.status = status
        self.http_status = http_status
        self.gateway_status = gateway_status
        self.gateway_code = gateway_code


class OpusSetupRequiredError(OpusResponseError):
    """The gateway has no user yet (HTTP 409 on the login, SETUP_REQUIRED).

    The user is set up in the gateway's WebUI; new credentials do not help
    before that.
    """


class OpusStreamLimitError(OpusResponseError):
    """The gateway refused the event stream: too many streams are open."""


class _NotRepeated(aiohttp.ClientError):
    """aiohttp tried to send a request again after its connection broke."""


def _send_once() -> aiohttp.ClientMiddlewareType:
    """Return a middleware that stops aiohttp from sending a request again.

    aiohttp resends idempotent methods, ``PUT`` included, once when the
    connection breaks. The gateway may already have acted on the first request,
    so a command could run twice and a radio read would be repeated. The
    middleware runs once per attempt and fails the second.
    """
    attempts = 0

    async def middleware(
        request: aiohttp.ClientRequest, handler: aiohttp.ClientHandlerType
    ) -> aiohttp.ClientResponse:
        nonlocal attempts
        attempts += 1
        if attempts > 1:
            raise _NotRepeated
        return await handler(request)

    return middleware


def response_status(data: JsonObject) -> int:
    """Return ``header.httpStatus`` as an integer.

    Accepted representations are an int, an integral float or a numeric
    string (for example 200, 200.0 or "200"). Booleans, fractional or
    non-finite floats and other types raise ValueError.
    """
    header = as_object(data.get("header"))
    if header is None:
        raise ValueError("The gateway response is missing its status")
    raw_status = header.get("httpStatus")
    if isinstance(raw_status, bool) or not isinstance(raw_status, int | float | str):
        # ValueError on purpose: callers treat every malformed answer alike.
        raise ValueError("The gateway returned an invalid status")  # noqa: TRY004
    if isinstance(raw_status, float) and not raw_status.is_integer():
        raise ValueError("The gateway returned an invalid status")
    try:
        return int(raw_status)
    except (ValueError, OverflowError) as err:
        raise ValueError("The gateway returned an invalid status") from err


def decode_response(text: str, *, require_status: bool = True) -> JsonObject:
    """Validate a gateway document and reject a negative status.

    Status 201 is the SoftSmartAck acceptance of the protocol and counts as
    success like 200. Status 202 is the gateway storing a target state for a
    sleeping SoftSmartAck device (e.g. the HOPPE unlock answer), also success.
    """
    try:
        decoded = parse_json(text)
    except ValueError as err:
        raise OpusResponseError("The gateway returned invalid JSON") from err
    data = as_object(decoded)
    if not data:
        raise OpusResponseError("The gateway returned an invalid response object")
    if data.get("header") is not None or require_status:
        try:
            status = response_status(data)
        except ValueError as err:
            raise OpusResponseError(str(err)) from err
        if status not in (200, 201, 202):
            raise OpusResponseError(
                _error_reason(data, status),
                status,
                gateway_status=status,
                gateway_code=_gateway_code(data),
            )
    return data


def _gateway_code(data: JsonObject) -> int | None:
    """Return ``header.code`` as an integer, or ``None`` if it is not one.

    The code only selects a message, so anything but an int or a short string
    of digits (booleans, fractions, other types) is ignored instead of failing.
    The length limit keeps ``int()`` from refusing an oversized digit string,
    which would turn the rejection into an unexpected error.
    """
    header = as_object(data.get("header")) or {}
    code = header.get("code")
    if isinstance(code, bool):
        return None
    if isinstance(code, int):
        return code
    if (
        isinstance(code, str)
        and len(code) <= MAX_GATEWAY_CODE_DIGITS
        and code.isascii()
        and code.isdigit()
    ):
        return int(code)
    return None


def _error_reason(data: JsonObject, status: int) -> str:
    """Return the gateway's own error text for a rejected request."""
    message = _gateway_message(data)
    return f"status {status}: {message}" if message else f"status {status}"


def _gateway_message(data: JsonObject) -> str:
    """Return ``header.message`` as one short, printable line.

    The text is untrusted: it ends up in exceptions, log lines, translated
    errors and the diagnostics. Characters that are not printable (line breaks,
    escape and other control characters, Unicode line separators) become a
    space, so the text cannot start a forged log line. Drop oversized messages
    entirely: truncation could leave part of an identifier that later masking
    can no longer recognise. Both callers still report the status.
    """
    header = as_object(data.get("header")) or {}
    message = header.get("message")
    if not isinstance(message, str) or len(message) > MAX_GATEWAY_MESSAGE_LENGTH:
        return ""
    return "".join(char if char.isprintable() else " " for char in message)


def _header_code(text: str) -> int | None:
    """Return ``header.code`` of a gateway document, or None.

    An int or a string of at most ``_MAX_CODE_DIGITS`` digits is accepted;
    anything else (no document, no header, a boolean, a fraction, an overlong
    string) is no code.
    """
    try:
        data = as_object(parse_json(text)) if text.strip() else None
    except ValueError:
        return None
    header = as_object(data.get("header")) if data is not None else None
    code = header.get("code") if header is not None else None
    if isinstance(code, int) and not isinstance(code, bool):
        return code
    if (
        isinstance(code, str)
        and len(code) <= _MAX_CODE_DIGITS
        and code.isascii()
        and code.isdigit()
    ):
        return int(code)
    return None


async def _is_stream_limit(response: aiohttp.ClientResponse) -> bool:
    """Return whether a stream answer reports too many open streams (8700)."""
    if response.status != STREAM_LIMIT_STATUS:
        return False
    try:
        text = await _read_bounded_text(response)
    except OpusResponseError:
        return False
    return _header_code(text) == STREAM_LIMIT_CODE


def _http_error(text: str, http_status: int) -> OpusResponseError:
    """Describe an answer whose HTTP status line reports a failure.

    The HTTP status decides; the document status and message are kept when
    the body is a readable gateway document. A body that is not one (empty,
    a proxy error page) still yields the HTTP status instead of "invalid JSON".
    """
    gateway_status: int | None = None
    gateway_code: int | None = None
    message = ""
    try:
        data = as_object(parse_json(text)) if text.strip() else None
    except ValueError:
        data = None
    if data:
        message = _gateway_message(data)
        gateway_code = _gateway_code(data)
        try:
            gateway_status = response_status(data)
        except ValueError:
            gateway_status = None
    if gateway_status is None or gateway_status == http_status:
        reason = f"status {http_status}"
    else:
        reason = f"HTTP status {http_status}, gateway status {gateway_status}"
    if message:
        reason = f"{reason}: {message}"
    return OpusResponseError(
        reason,
        http_status,
        http_status=http_status,
        gateway_status=gateway_status,
        gateway_code=gateway_code,
    )


def gateway_uptime_value(data: JsonObject) -> str:
    """Read and validate the gateway's system uptime response."""
    response = as_object(data.get("systemUptimeResponse"))
    value = response.get("uptime") if response is not None else None
    if isinstance(value, bool) or not isinstance(value, str | int | float):
        raise OpusResponseError("The gateway returned an invalid uptime")
    try:
        uptime = float(value)
    except (ValueError, OverflowError) as err:
        raise OpusResponseError("The gateway returned an invalid uptime") from err
    if not isfinite(uptime) or uptime < 0:
        raise OpusResponseError("The gateway returned an invalid uptime")
    return str(value)


class JsonDocumentSplitter:
    """Cut a stream of back-to-back JSON documents into complete documents.

    The gateway writes pretty-printed objects without any delimiter between
    them. The splitter tracks nesting and string state character by character,
    so each document is parsed exactly once and partial chunks are buffered.
    Every document is limited to ``max_size`` characters, whether it arrives in
    one chunk or grows across several (phase R4).
    """

    def __init__(self, max_size: int = MAX_DOCUMENT_SIZE) -> None:
        """Start with an empty buffer."""
        self._max_size = max_size
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self._parts: list[str] = []
        self._size = 0
        self._depth = 0
        self._in_string = False
        self._escape = False

    def finish(self) -> None:
        """Check that the stream ended between two documents.

        A complete last document needs no terminator: it is returned by
        ``feed`` as soon as its closing bracket arrives. What remains here is
        an unfinished document or stray bytes, which the stream must not drop
        silently.
        """
        tail = self._decoder.decode(b"", final=True)
        if self._depth or tail.strip():
            raise OpusResponseError("The event stream ended inside a document")

    def feed(self, chunk: bytes) -> list[str]:
        """Return every document completed by ``chunk``."""
        text = self._decoder.decode(chunk)
        documents: list[str] = []
        # A document left open by the previous chunk continues at index 0.
        start: int | None = 0 if self._depth else None
        for index, char in enumerate(text):
            if self._depth == 0:
                if char in "{[":
                    start = index
                    self._depth = 1
                elif not char.isspace():
                    raise OpusResponseError("The event stream contains invalid data")
                continue
            if self._in_string:
                if self._escape:
                    self._escape = False
                elif char == "\\":
                    self._escape = True
                elif char == '"':
                    self._in_string = False
            elif char == '"':
                self._in_string = True
            elif char in "{[":
                self._depth += 1
            elif char in "}]":
                self._depth -= 1
                if self._depth == 0:
                    self._parts.append(text[start : index + 1])
                    document = "".join(self._parts)
                    self._parts.clear()
                    self._size = 0
                    start = None
                    # A complete document inside one chunk is bounded too, not
                    # only a remainder growing across chunks (finding B-3).
                    if len(document) > self._max_size:
                        raise OpusResponseError("An event stream document is too large")
                    documents.append(document)
        if start is not None:
            tail = text[start:]
            self._parts.append(tail)
            self._size += len(tail)
            if self._size > self._max_size:
                raise OpusResponseError("An event stream document is too large")
        return documents


class EventLoopPauses:
    """Share the event loop during work that can take long.

    Used while the documents of a stream are applied one after the other: none is
    left out or overtaken, because the next one waits for the pause as well.
    """

    def __init__(self) -> None:
        """Start to work."""
        self._since = monotonic()

    async def async_pause_if_due(self) -> None:
        """Let others go on if the work has taken long since the last pause."""
        if monotonic() - self._since < SECONDS_BEFORE_PAUSE:
            return
        await asyncio.sleep(0)
        self._since = monotonic()


class _LineFramingRefused(Exception):
    """The gateway refused the line-framing parameters before any document."""


class BlindMove(IntEnum):
    """Whether a command moves a blind."""

    NONE = 0
    MOVES = 1
    # Fully, which brings it out of the wind and frees a door.
    OPENS = 2


@dataclass(eq=False, slots=True)
class _Waiter:
    """One request that waits for the lock."""

    priority: int
    urgency: int
    number: int
    device_id: str | None
    future: asyncio.Future[None]
    move: BlindMove = BlindMove.NONE

    @property
    def order(self) -> tuple[int, int, int]:
        """Return the sort key: the lowest goes first."""
        return self.priority, -self.urgency, self.number


class PriorityLock:
    """An asyncio lock whose waiters are woken by priority, urgency, then FIFO."""

    def __init__(self) -> None:
        """Create an unlocked lock without waiters."""
        self._locked = False
        self._waiters: list[_Waiter] = []
        self._counter = itertools.count()

    @property
    def queue_depth(self) -> int:
        """Return the number of waiters."""
        return len(self._waiters)

    def locked(self) -> bool:
        """Return whether the lock is currently held."""
        return self._locked

    async def acquire(
        self,
        priority: int = PRIORITY_COMMAND,
        *,
        urgency: int = 0,
        device_id: str | None = None,
        move: BlindMove = BlindMove.NONE,
    ) -> None:
        """Acquire the lock, queueing by priority while it is held.

        ``urgency`` lets a request overtake others of the same priority, but never
        an earlier one for the same device: that one moves up with it. ``move`` lets
        a blind that opens take the turn of one that moves elsewhere.
        """
        if not self._locked and not self._waiters:
            self._locked = True
            return
        future: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        if device_id is not None:
            for waiter in self._waiters:
                if waiter.priority == priority and waiter.device_id == device_id:
                    waiter.urgency = max(waiter.urgency, urgency)
        entry = _Waiter(priority, urgency, next(self._counter), device_id, future, move)
        self._waiters.append(entry)
        try:
            await future
        except BaseException:
            if future.done() and not future.cancelled():
                # Ownership was handed over just before cancellation.
                self.release()
            elif entry in self._waiters:
                # ``release`` may already have dropped the cancelled entry
                # before this task resumed; then there is nothing to remove.
                self._waiters.remove(entry)
            raise

    def _opening_first(self, entry: _Waiter) -> _Waiter:
        """Return who gets the turn of ``entry``.

        A blind that opens gets the one of another movement, which waits in its
        place then, so nothing else waits longer. The commands for one device keep
        their order.
        """
        if entry.move is not BlindMove.MOVES or entry.urgency:
            return entry
        waiting = sorted(
            (
                waiter
                for waiter in self._waiters
                if waiter.priority == entry.priority and not waiter.future.done()
            ),
            key=lambda waiter: waiter.number,
        )
        opening = next((one for one in waiting if one.move is BlindMove.OPENS), None)
        if opening is None:
            return entry
        device = opening.device_id
        first = next(
            one
            for one in waiting
            if one is opening or (device is not None and one.device_id == device)
        )
        if first is entry:
            return entry
        delayed = [
            one
            for one in waiting
            if one is entry
            or (
                entry.device_id is not None
                and one.device_id == entry.device_id
                and one.number < first.number
            )
        ]
        numbers = sorted(one.number for one in (first, *delayed))
        for one, number in zip((first, *delayed), numbers, strict=True):
            one.number = number
        return first

    def release(self) -> None:
        """Hand the lock to the highest-priority waiter, if any."""
        while self._waiters:
            entry = min(self._waiters, key=lambda waiter: waiter.order)
            if entry.future.done():
                self._waiters.remove(entry)
            else:
                entry = self._opening_first(entry)
                self._waiters.remove(entry)
                # Ownership transfers directly; the lock stays held.
                entry.future.set_result(None)
                return
        self._locked = False


@dataclass(slots=True)
class GatewayLoginState:
    """Serialize login attempts and respect HTTP 429 across client lifetimes."""

    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    blocked_until: float = 0.0


class OpusGatewayClient:
    """HTTP access to one gateway.

    ``generation`` selects the access: ``GENERATION_LEGACY`` (plain HTTP, basic
    authentication) or ``GENERATION_WEBUI_2026`` (HTTPS pinned to
    ``fingerprint``, SHA-256 of the certificate as hexadecimal text, and a
    token). The token is requested with the first request, kept in memory only
    and requested again after the gateway rejected it. A rejected token is
    reported (``OpusTokenExpiredError``) and the request is never sent again.
    """

    def __init__(
        self,
        session: aiohttp.ClientSession,
        host: str,
        port: int,
        username: str,
        password: str,
        *,
        generation: str = GENERATION_LEGACY,
        fingerprint: str | None = None,
        login_state: GatewayLoginState | None = None,
    ) -> None:
        """Remember the connection details; nothing is sent yet."""
        self._session = session
        self._line_framing_rejected = False
        self._stream_framing: str | None = None
        self.host = host
        self.port = port
        self.generation = generation
        # IPv6 literals need brackets inside a URL.
        url_host = f"[{host}]" if ":" in host and not host.startswith("[") else host
        self._token: str | None = None
        self._role: str | None = None
        self._logged_out = False
        self._login_state = login_state or GatewayLoginState()
        self._pin: aiohttp.Fingerprint | None = None
        if generation == GENERATION_WEBUI_2026:
            self._base_url = f"https://{url_host}:{port}"
            self._core_url = f"{self._base_url}{_WEBUI_CORE_PREFIX}"
            self._credentials: dict[str, str] | None = {
                "username": username,
                "password": password,
            }
            self._headers: dict[str, str] = {}
            self._pin = _pinned_fingerprint(fingerprint)
        else:
            self._base_url = f"http://{url_host}:{port}"
            self._core_url = self._base_url
            self._credentials = None
            basic = base64.b64encode(f"{username}:{password}".encode()).decode()
            self._headers = {"Authorization": f"Basic {basic}"}

    @property
    def _tls(self) -> aiohttp.Fingerprint | bool:
        """Return the ``ssl`` option of a request: the pin, or the default."""
        if self.generation != GENERATION_WEBUI_2026:
            return True
        if self._pin is None:
            raise OpusCertificateError("The gateway certificate is not known")
        return self._pin

    def _has_logged_out(self) -> bool:
        """Return whether ``async_logout`` ran (read anew after every await)."""
        return self._logged_out

    async def _async_auth_headers(self) -> tuple[dict[str, str], str | None]:
        """Return auth headers and the WebUI token they use, logging in if needed."""
        if self._credentials is None:
            return self._headers, None
        if self._has_logged_out():
            # A new login would open a session that nothing ends any more.
            raise _logged_out_error()
        if self._token is None:
            async with self._login_state.lock:
                # A request that waited for the lock may find a logout.
                if self._has_logged_out():
                    raise _logged_out_error()
                if self._token is None:
                    self._raise_if_login_blocked()
                    token = await self._async_login(self._credentials)
                    if self._has_logged_out():
                        # The logout ran while this login was on its way and
                        # found no token: end this session here instead.
                        await self._async_send_logout(token)
                        raise _logged_out_error()
                    self._token = token
        token = self._token
        return {"Authorization": f"Bearer {token}"}, token

    def _raise_if_login_blocked(self) -> None:
        """Refuse to log in while the gateway's waiting time runs (HTTP 429)."""
        remaining = self._login_state.blocked_until - monotonic()
        if remaining > 0:
            raise OpusRateLimitedError(
                "The gateway asked to wait before the next login "
                f"({ceil(remaining)} s left)",
                float(ceil(remaining)),
            )

    async def _async_login(self, credentials: Mapping[str, str]) -> str:
        """Request a token. The credentials never appear in an error text."""
        tls = self._tls
        try:
            async with self._session.post(
                f"{self._base_url}{_LOGIN_PATH}",
                json=credentials,
                allow_redirects=False,
                timeout=aiohttp.ClientTimeout(
                    total=REQUEST_TIMEOUT, connect=CONNECT_TIMEOUT
                ),
                ssl=tls,
            ) as response:
                if response.status in (401, 403):
                    raise OpusAuthError(f"login rejected (status {response.status})")
                text = await _read_bounded_text(response)
                status = response.status
                retry_header = (
                    response.headers.get(_RETRY_AFTER_HEADER) if status == 429 else None
                )
        except TimeoutError as err:
            raise OpusTimeoutError("login timed out") from err
        except aiohttp.ServerFingerprintMismatch as err:
            raise OpusCertificateError("The gateway certificate changed") from err
        except aiohttp.ClientError as err:
            raise OpusConnectionError(f"login failed: {err}") from err
        # REST API 2.4. None of these answers repeats the login or the request
        # it was for.
        if status == 429:
            wait = _retry_after_seconds(retry_header, text)
            self._login_state.blocked_until = monotonic() + wait
            raise OpusRateLimitedError(
                f"The gateway refused the login for now (status 429), "
                f"next login in {wait:g} s",
                wait,
            )
        if status == 503:
            raise OpusNotReadyError(
                "The gateway is starting and not ready for a login (status 503)"
            )
        if status == 409:
            raise OpusSetupRequiredError(
                "The gateway has no user yet (status 409): set up the user "
                "in the gateway's WebUI first",
                status,
                http_status=status,
            )
        if not 200 <= status < 300:
            raise _http_error(text, status)
        try:
            document = as_object(parse_json(text)) if text.strip() else None
        except ValueError as err:
            raise OpusResponseError(
                "The gateway login returned no token", status
            ) from err
        token = None if document is None else document.get(_LOGIN_TOKEN_KEY)
        if not isinstance(token, str) or not token.strip():
            raise OpusResponseError("The gateway login returned no token", status)
        role = None if document is None else document.get(_LOGIN_ROLE_KEY)
        self._role = (
            role if isinstance(role, str) and _ROLE_PATTERN.fullmatch(role) else None
        )
        return token.strip()

    async def async_logout(self) -> None:
        """End the gateway session of the token, at most once.

        Only gateways with WebUI 2026 have sessions; for them the client logs
        in no more afterwards. Without a token nothing is sent. The token is
        dropped before the request, so the logout is never sent twice. A
        failure is only logged: it must not hold up unloading or stopping.
        """
        if self._credentials is None:
            return
        self._logged_out = True
        token = self._token
        self._token = None
        if token is None:
            # A login on its way ends its own session (_async_auth_headers).
            return
        await self._async_send_logout(token)

    async def _async_send_logout(self, token: str) -> None:
        """Send one logout for ``token``; a failure is only logged."""
        try:
            async with self._session.post(
                f"{self._base_url}{_LOGOUT_PATH}",
                headers={"Authorization": f"Bearer {token}"},
                allow_redirects=False,
                timeout=aiohttp.ClientTimeout(
                    total=LOGOUT_TIMEOUT, connect=LOGOUT_TIMEOUT
                ),
                ssl=self._tls,
            ) as response:
                status = response.status
        except TimeoutError:
            _LOGGER.debug("OPUS gateway logout timed out")
            return
        except (OpusApiError, aiohttp.ClientError) as err:
            _LOGGER.debug("OPUS gateway logout failed: %s", type(err).__name__)
            return
        if not 200 <= status < 300:
            _LOGGER.debug("OPUS gateway logout answered with HTTP %s", status)

    def _check_auth(
        self, response: aiohttp.ClientResponse, token: str | None = None
    ) -> None:
        """Map 401/403. A token the gateway rejects is dropped, not retried.

        Only the rejected token itself is dropped: a stale 401 from an older
        request must not clear a newer token that another request already
        obtained. On WebUI 2026, 403 means the user's role is not allowed
        (REST API 2.4): the token stays valid and no new login is asked for.
        """
        if self._credentials is not None and response.status == 401:
            if self._token == token:
                self._token = None
            raise OpusTokenExpiredError("The access token was rejected (status 401)")
        if self._credentials is not None and response.status == 403:
            raise OpusPermissionError(
                "The user's role is not allowed (status 403)", self._role
            )
        _raise_for_auth(response)

    @staticmethod
    def device_path(device_id: str, *parts: str) -> str:
        """Return a device resource path with the identifier safely quoted."""
        return "/".join(("/devices", quote(device_id, safe=""), *parts))

    async def async_get(
        self, path: str, *, timeout: float = REQUEST_TIMEOUT
    ) -> JsonObject:
        """GET one JSON document."""
        return await self._async_request("GET", path, None, timeout)

    async def async_put(
        self,
        path: str,
        body: Mapping[str, object],
        *,
        timeout: float = REQUEST_TIMEOUT,
    ) -> JsonObject:
        """PUT a JSON body and return the acknowledgement document."""
        return await self._async_request("PUT", path, body, timeout)

    async def async_post(
        self,
        path: str,
        body: Mapping[str, object],
        *,
        timeout: float = REQUEST_TIMEOUT,
    ) -> JsonObject:
        """POST a JSON body and return the answer document.

        Like every request other than a plain read, it is sent once and never
        repeated.
        """
        return await self._async_request("POST", path, body, timeout)

    async def async_delete(
        self, path: str, *, timeout: float = REQUEST_TIMEOUT
    ) -> JsonObject:
        """DELETE a resource without a body; sent once, never repeated."""
        return await self._async_request("DELETE", path, None, timeout)

    async def _async_request(
        self,
        method: str,
        path: str,
        body: Mapping[str, object] | None,
        timeout: float,
    ) -> JsonObject:
        headers, token = await self._async_auth_headers()
        # A command or a radio read is never sent again by aiohttp if the
        # connection breaks after the gateway may have taken it.
        radio = method != "GET" or timeout > REQUEST_TIMEOUT
        tls = self._tls
        try:
            async with self._session.request(
                method,
                f"{self._core_url}{path}",
                headers=headers,
                json=body,
                middlewares=(_send_once(),) if radio else None,
                # The gateway never redirects. Following one could send the
                # Authorization header to another host.
                allow_redirects=False,
                timeout=aiohttp.ClientTimeout(total=timeout, connect=CONNECT_TIMEOUT),
                ssl=tls,
            ) as response:
                self._check_auth(response, token)
                text = await _read_bounded_text(response)
        except TimeoutError as err:
            raise OpusTimeoutError(f"{method} {path} timed out") from err
        except aiohttp.ServerFingerprintMismatch as err:
            raise OpusCertificateError("The gateway certificate changed") from err
        except _NotRepeated as err:
            raise OpusTimeoutError(
                f"{method} {path} lost its connection and is not sent again"
            ) from err
        except aiohttp.ClientError as err:
            raise OpusConnectionError(f"{method} {path} failed: {err}") from err
        # Transport success (2xx) and gateway success (document status 200 or
        # 201) are separate conditions; both must hold (B-1). The request is
        # never repeated, whatever the outcome.
        if not 200 <= response.status < 300:
            raise _http_error(text, response.status)
        try:
            return decode_response(text)
        except OpusResponseError as err:
            err.http_status = response.status
            raise

    @property
    def stream_framing(self) -> str | None:
        """Return the framing requested by the last accepted stream.

        ``"line"`` or ``"plain"``; ``None`` until a stream was accepted. This is
        the request, not a proof of the format: firmware that ignores the
        parameter answers in the plain format to a ``"line"`` request, and the
        same splitter reads both.
        """
        return self._stream_framing

    def reset_stream_framing(self) -> None:
        """Offer the line-delimited stream again on the next connection.

        Called when the gateway restarted: a firmware update that happened in
        between may have added what an older firmware rejected.
        """
        self._line_framing_rejected = False

    async def async_stream(self) -> AsyncGenerator[JsonObject]:
        """Yield every document of ``GET /devices/stream`` until it ends.

        The stream is first requested with ``delimited=newLine`` and
        ``output=singleLine`` (one document per line; line framing is
        hardware-verified on 1.21.30), and with ``duplicates=true`` so that
        unchanged reports arrive too. Firmware that ignores a framing parameter
        answers in the legacy or pretty-printed format, which the same splitter
        cuts.
        Any other status than 200 (except rejected credentials, 429 and the
        stream limit 409/8700) gets one plain request in the same attempt; the
        plain stream is remembered until ``reset_stream_framing`` only once it
        delivered a document, so a gateway that was merely failing is offered
        line framing again next time. Timeouts and connection errors never
        switch the framing.

        Closing the generator (``aclose``) releases the HTTP response at once.
        """
        if not self._line_framing_rejected:
            try:
                async with aclosing(self._async_stream_documents(True)) as documents:
                    async for document in documents:
                        yield document
            except _LineFramingRefused:
                pass
            else:
                return
            async with aclosing(self._async_stream_documents(False)) as documents:
                async for document in documents:
                    # Plain works where line framing did not: remember it.
                    self._line_framing_rejected = True
                    yield document
            return
        async with aclosing(self._async_stream_documents(False)) as documents:
            async for document in documents:
                yield document

    async def _async_stream_documents(
        self, line_framing: bool
    ) -> AsyncGenerator[JsonObject]:
        """Open one stream request and yield its documents."""
        splitter = JsonDocumentSplitter()
        url = f"{self._core_url}{_STREAM_PATH}"
        if line_framing:
            url = f"{url}?{_LINE_FRAMING_QUERY}"
        _LOGGER.debug(
            "OPUS event stream requested with %s framing",
            "line" if line_framing else "plain",
        )
        headers, token = await self._async_auth_headers()
        tls = self._tls
        try:
            async with self._session.get(
                url,
                headers=headers,
                allow_redirects=False,
                timeout=aiohttp.ClientTimeout(
                    total=None,
                    connect=CONNECT_TIMEOUT,
                    sock_connect=CONNECT_TIMEOUT,
                    sock_read=STREAM_IDLE_TIMEOUT,
                ),
                ssl=tls,
            ) as response:
                self._check_auth(response, token)
                if await _is_stream_limit(response):
                    # Checked before the fallback: a plain request would be
                    # one more stream the gateway has no room for.
                    raise OpusStreamLimitError(
                        f"status {STREAM_LIMIT_STATUS}: too many event streams "
                        f"(code {STREAM_LIMIT_CODE})",
                        STREAM_LIMIT_STATUS,
                        http_status=STREAM_LIMIT_STATUS,
                    )
                if (
                    line_framing
                    and response.status != 200
                    and response.status not in _NO_FALLBACK_STATUSES
                ):
                    _LOGGER.debug(
                        "OPUS gateway answered the line-framed stream with "
                        "HTTP %s; trying the plain event stream",
                        response.status,
                    )
                    raise _LineFramingRefused
                if response.status != 200:
                    raise OpusResponseError(
                        f"status {response.status}",
                        response.status,
                        http_status=response.status,
                    )
                self._stream_framing = "line" if line_framing else "plain"
                _enable_stream_keepalive(response)
                async for chunk in response.content.iter_any():
                    # Waiting for a chunk was a pause already.
                    pauses = EventLoopPauses()
                    for start in range(0, len(chunk), _READ_CHUNK_SIZE):
                        part = chunk[start : start + _READ_CHUNK_SIZE]
                        for text in splitter.feed(part):
                            document = as_object(parse_json(text))
                            if document is not None:
                                yield document
                            await pauses.async_pause_if_due()
                        await pauses.async_pause_if_due()
                splitter.finish()
        except TimeoutError as err:
            raise OpusTimeoutError("The event stream went silent") from err
        except aiohttp.ServerFingerprintMismatch as err:
            raise OpusCertificateError("The gateway certificate changed") from err
        except aiohttp.ClientError as err:
            raise OpusConnectionError(f"The event stream failed: {err}") from err
        except ValueError as err:
            raise OpusResponseError("The event stream contains invalid JSON") from err


def _enable_stream_keepalive(response: aiohttp.ClientResponse) -> None:
    """Let the operating system detect a dead stream connection.

    Set on this one socket only: the session is shared with Home Assistant.
    Best effort: without it the idle timeout still ends a silent stream.
    """
    connection = response.connection
    transport = connection.transport if connection is not None else None
    sock = transport.get_extra_info("socket") if transport is not None else None
    if sock is None:
        return
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        for name, value in (
            ("TCP_KEEPIDLE", STREAM_KEEPALIVE_IDLE),
            ("TCP_KEEPINTVL", STREAM_KEEPALIVE_INTERVAL),
            ("TCP_KEEPCNT", STREAM_KEEPALIVE_COUNT),
        ):
            # Not every platform has all three constants.
            if (option := getattr(socket, name, None)) is not None:
                sock.setsockopt(socket.IPPROTO_TCP, option, value)
    except OSError as err:
        _LOGGER.debug("TCP keepalive for the event stream is unavailable: %s", err)


def _logged_out_error() -> OpusConnectionError:
    return OpusConnectionError("The client has logged out of the gateway")


async def _read_bounded_text(response: aiohttp.ClientResponse) -> str:
    """Read a response body, refusing more than ``MAX_RESPONSE_SIZE`` bytes."""
    declared = response.content_length
    if declared is not None and declared > MAX_RESPONSE_SIZE:
        raise OpusResponseError("The gateway response is too large")
    body = bytearray()
    async for chunk in response.content.iter_chunked(_READ_CHUNK_SIZE):
        body.extend(chunk)
        if len(body) > MAX_RESPONSE_SIZE:
            raise OpusResponseError("The gateway response is too large")
    return body.decode("utf-8", errors="replace")


def _retry_after_seconds(header: str | None, text: str) -> float:
    """Return the waiting time of a 429 answer, bounded, or the default.

    The ``Retry-After`` header comes first, then the document's ``retryAfter``.
    Only a number of seconds is read; an HTTP date counts as missing.
    """
    body: object = None
    try:
        document = as_object(parse_json(text)) if text.strip() else None
    except ValueError:
        document = None
    if document is not None:
        body = document.get(_RETRY_AFTER_KEY)
    for raw in (header, body):
        seconds = _seconds(raw)
        if seconds is not None:
            return min(max(seconds, LOGIN_RETRY_AFTER_MIN), LOGIN_RETRY_AFTER_MAX)
    return LOGIN_RETRY_AFTER_DEFAULT


def _seconds(raw: object) -> float | None:
    """Read a non-negative, finite number of seconds; anything else is ``None``."""
    if isinstance(raw, bool) or not isinstance(raw, int | float | str):
        return None
    try:
        value = float(raw)
    except ValueError, OverflowError:
        # OverflowError: an integer too large for a float.
        return None
    if not isfinite(value) or value < 0:
        return None
    return value


def _raise_for_auth(response: aiohttp.ClientResponse) -> None:
    if response.status in (401, 403):
        raise OpusAuthError(f"status {response.status}")


def _pinned_fingerprint(fingerprint: str | None) -> aiohttp.Fingerprint | None:
    """Return the pin for a SHA-256 fingerprint in hexadecimal text, if valid."""
    if not isinstance(fingerprint, str):
        return None
    try:
        digest = bytes.fromhex(fingerprint.replace(":", "").strip())
        return aiohttp.Fingerprint(digest)
    except ValueError:
        # Not hexadecimal or not a SHA-256 length: treated as no pin at all.
        return None


def _tls_probe_context() -> ssl.SSLContext:
    """Return a context that reads a certificate without checking it."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    return context


async def async_read_certificate_fingerprint(host: str, port: int) -> str:
    """Return the SHA-256 fingerprint of the certificate a gateway presents.

    Nothing is sent: the TLS handshake is made and closed again. The result is
    only as trustworthy as the first contact with the gateway; later contacts
    are pinned to it.
    """
    literal = host[1:-1] if host.startswith("[") and host.endswith("]") else host
    try:
        async with asyncio.timeout(CONNECT_TIMEOUT):
            _, writer = await asyncio.open_connection(
                literal, port, ssl=_tls_probe_context(), server_hostname=""
            )
    except (OSError, ssl.SSLError, TimeoutError) as err:
        raise OpusConnectionError(f"TLS handshake with {host} failed") from err
    try:
        ssl_object = writer.get_extra_info("ssl_object")
        certificate = ssl_object.getpeercert(binary_form=True) if ssl_object else None
    finally:
        writer.close()
    if not certificate:
        raise OpusResponseError("The gateway presented no certificate")
    return hashlib.sha256(certificate).hexdigest()


async def async_probe_webui_2026_status(
    session: aiohttp.ClientSession, host: str, port: int
) -> bool | None:
    """Return whether a WebUI 2026 gateway answers at ``host``:``port``.

    ``GET /auth/setup-status`` needs no login and carries no credentials. The
    certificate is not checked here (it is not known yet); a successful answer
    only tells the generation apart from other devices.

    True identifies WebUI 2026. False permits the legacy path. None means
    the generation is uncertain and setup must withhold credentials.
    """
    url_host = f"[{host}]" if ":" in host and not host.startswith("[") else host
    try:
        async with session.get(
            f"https://{url_host}:{port}{_SETUP_STATUS_PATH}",
            allow_redirects=False,
            ssl=False,
            timeout=aiohttp.ClientTimeout(
                total=REQUEST_TIMEOUT, connect=CONNECT_TIMEOUT
            ),
        ) as response:
            if response.status != 200:
                return None
            text = await _read_bounded_text(response)
        data = as_object(parse_json(text)) or {}
        if any(
            isinstance(data.get(key), bool)
            for key in ("setup_required", "setupRequired")
        ):
            return True
    except aiohttp.ClientConnectorSSLError as err:
        # On an explicitly selected HTTP port a plain server answers our
        # TLS handshake with HTTP. Other handshake failures are ambiguous.
        if (
            port != 443
            and getattr(err.os_error, "reason", None) == "WRONG_VERSION_NUMBER"
        ):
            return False
        return None
    except aiohttp.ClientSSLError:
        return None
    except aiohttp.ClientConnectorError as err:
        return False if isinstance(err.os_error, ConnectionRefusedError) else None
    except TimeoutError, aiohttp.ClientError, OpusApiError, ValueError:
        return None
    else:
        return None


async def async_probe_webui_2026(
    session: aiohttp.ClientSession, host: str, port: int
) -> bool:
    """Return whether a WebUI 2026 gateway answers at ``host``:``port``."""
    return await async_probe_webui_2026_status(session, host, port) is True
