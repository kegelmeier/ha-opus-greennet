"""Concurrent 401 responses on WebUI 2026 must keep a replacement token.

When two requests share an expired token and a replacement login succeeds
between their 401 answers, the late 401 for the older token must not clear
the newer token or leave its 30-day gateway session orphaned on logout.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any

import pytest

from custom_components.opus_greennet.api import OpusTokenExpiredError
from tests.test_gateway_generation_client import (
    INFO,
    TOKEN,
    FakeResponse,
    FakeSession,
    _Context,
    _new,
)


async def test_stale_401_does_not_clear_replacement_token() -> None:
    """A late 401 for an older token keeps the newer token and logs it out."""
    release_first = asyncio.Event()
    release_second = asyncio.Event()
    both_started = asyncio.Event()

    class _Stale401Session(FakeSession):
        def __init__(self) -> None:
            super().__init__()
            self._logins = 0
            self._requests = 0

        def post(self, url: str, **kwargs: Any) -> _Context:
            self.calls.append(SimpleNamespace(method="POST", url=url, **kwargs))
            if url.endswith("/auth/logout"):
                return _Context(FakeResponse(200, ""))
            self._logins += 1
            token = TOKEN if self._logins == 1 else "tok-456"
            return _Context(FakeResponse(200, json.dumps({"token": token})))

        def request(self, method: str, url: str, **kwargs: Any) -> _Context:
            self.calls.append(SimpleNamespace(method=method, url=url, **kwargs))
            self._requests += 1
            request_no = self._requests
            if request_no == 1:
                gate = release_first
            elif request_no == 2:
                both_started.set()
                gate = release_second
            else:
                return _Context(FakeResponse(200, INFO))

            class _Gated401(_Context):
                async def __aenter__(self) -> FakeResponse:
                    await gate.wait()
                    return FakeResponse(401, "")

            return _Gated401(FakeResponse(401, ""))

    session = _Stale401Session()
    client = _new(session)

    # Seed the initial token (tok-123) and start two concurrent requests with it.
    first = asyncio.create_task(client.async_get("/system/info"))
    second = asyncio.create_task(client.async_get("/system/info"))
    await both_started.wait()

    # Request 1 receives 401 and drops tok-123.
    release_first.set()
    with pytest.raises(OpusTokenExpiredError):
        await first

    # Request 3 logs in again and installs tok-456.
    await client.async_get("/system/info")

    # Request 2's stale 401 (from tok-123) must not clear tok-456.
    release_second.set()
    with pytest.raises(OpusTokenExpiredError):
        await second

    # Next request reuses tok-456 without a third login.
    await client.async_get("/system/info")
    logins = [c for c in session.calls if c.url.endswith("/auth/login")]
    assert len(logins) == 2
    assert session.calls[-1].headers == {"Authorization": "Bearer tok-456"}

    # Logout ends the active tok-456 session exactly once.
    await client.async_logout()
    logouts = [c for c in session.calls if c.url.endswith("/auth/logout")]
    assert len(logouts) == 1
    assert logouts[0].headers == {"Authorization": "Bearer tok-456"}


async def test_stale_stream_401_does_not_clear_replacement_token() -> None:
    """A late 401 on the event stream keeps a replacement token."""
    stream_started = asyncio.Event()
    release_stream = asyncio.Event()

    class _StaleStreamSession(FakeSession):
        def __init__(self) -> None:
            super().__init__()
            self._logins = 0
            self._requests = 0

        def post(self, url: str, **kwargs: Any) -> _Context:
            self.calls.append(SimpleNamespace(method="POST", url=url, **kwargs))
            self._logins += 1
            token = TOKEN if self._logins == 1 else "tok-456"
            return _Context(FakeResponse(200, json.dumps({"token": token})))

        def request(self, method: str, url: str, **kwargs: Any) -> _Context:
            self.calls.append(SimpleNamespace(method=method, url=url, **kwargs))
            self._requests += 1
            if self._requests == 1:
                return _Context(FakeResponse(401, ""))
            return _Context(FakeResponse(200, INFO))

        def get(self, url: str, **kwargs: Any) -> _Context:
            self.calls.append(SimpleNamespace(method="GET", url=url, **kwargs))

            class _GatedStream401(_Context):
                async def __aenter__(self) -> FakeResponse:
                    stream_started.set()
                    await release_stream.wait()
                    return FakeResponse(401, "")

            return _GatedStream401(FakeResponse(401, ""))

    session = _StaleStreamSession()
    client = _new(session)

    async def read_stream() -> None:
        async for _ in client.async_stream():
            pass

    stream_task = asyncio.create_task(read_stream())
    await stream_started.wait()

    # An ordinary request fails with 401 (drops tok-123), next one obtains tok-456.
    with pytest.raises(OpusTokenExpiredError):
        await client.async_get("/system/info")
    await client.async_get("/system/info")

    # Now the older stream returns 401 for tok-123; tok-456 must stay active.
    release_stream.set()
    with pytest.raises(OpusTokenExpiredError):
        await stream_task

    await client.async_get("/system/info")
    logins = [c for c in session.calls if c.url.endswith("/auth/login")]
    assert len(logins) == 2
    assert session.calls[-1].headers == {"Authorization": "Bearer tok-456"}
