"""TCP keepalive of the event stream connection.

A firewall that drops only the long stream connection leaves the health probe
green. The operating system has to notice it; these tests check the socket
options and what follows when the kernel gives the connection up.
"""

from __future__ import annotations

import errno
import socket
from collections.abc import AsyncIterator
from unittest.mock import MagicMock

import aiohttp
import pytest
from homeassistant.core import HomeAssistant

from custom_components.opus_greennet import api
from custom_components.opus_greennet.api import OpusConnectionError, OpusGatewayClient
from tests.fake_gateway import FakeGateway, device_object, telegram
from tests.ha_helpers import setup_bridge, wait_for_entity, wait_until

SWITCH = "050BF714"


@pytest.fixture
async def session() -> AsyncIterator[aiohttp.ClientSession]:
    async with aiohttp.ClientSession() as client_session:
        yield client_session


@pytest.fixture
def streams(monkeypatch: pytest.MonkeyPatch) -> list[aiohttp.ClientResponse]:
    """Collect the responses whose connection gets keepalive."""
    responses: list[aiohttp.ClientResponse] = []
    enable = api._enable_stream_keepalive

    def record(response: aiohttp.ClientResponse) -> None:
        enable(response)
        responses.append(response)

    monkeypatch.setattr(api, "_enable_stream_keepalive", record)
    return responses


def _client(session: aiohttp.ClientSession, gateway: FakeGateway) -> OpusGatewayClient:
    return OpusGatewayClient(
        session, gateway.host, gateway.port, gateway.username, gateway.password
    )


def _drop(response: aiohttp.ClientResponse) -> None:
    """End a connection the way asyncio does after failed keepalive probes."""
    assert response.connection is not None
    protocol = response.connection.protocol
    assert protocol is not None
    protocol.connection_lost(TimeoutError(errno.ETIMEDOUT, "Connection timed out"))


async def test_only_the_stream_socket_gets_keepalive(
    session: aiohttp.ClientSession,
    gateway: FakeGateway,
    streams: list[aiohttp.ClientResponse],
) -> None:
    client = _client(session, gateway)
    await client.async_get("/system/uptime")
    assert streams == []

    stream = client.async_stream()
    await anext(stream)
    (response,) = streams
    assert response.connection is not None
    assert response.connection.transport is not None
    sock = response.connection.transport.get_extra_info("socket")
    assert sock.getsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE) != 0
    for name, value in (
        ("TCP_KEEPIDLE", 60),
        ("TCP_KEEPINTVL", 10),
        ("TCP_KEEPCNT", 3),
    ):
        if (option := getattr(socket, name, None)) is not None:
            assert sock.getsockopt(socket.IPPROTO_TCP, option) == value
    await stream.aclose()


async def test_connection_given_up_by_the_kernel_ends_the_stream(
    session: aiohttp.ClientSession,
    gateway: FakeGateway,
    streams: list[aiohttp.ClientResponse],
) -> None:
    stream = _client(session, gateway).async_stream()
    await anext(stream)
    _drop(streams[0])
    with pytest.raises(OpusConnectionError):
        await anext(stream)


async def test_dropped_stream_is_reopened_and_resynchronised(
    hass: HomeAssistant,
    gateway: FakeGateway,
    streams: list[aiohttp.ClientResponse],
) -> None:
    gateway.devices = [
        device_object(SWITCH, "D2-01-01", states=[{"key": "switch", "value": "off"}])
    ]
    entry = await setup_bridge(hass, gateway)
    coordinator = entry.runtime_data.coordinator
    entity_id = await wait_for_entity(hass, "switch", f"AABB0011_{SWITCH}")
    await gateway.push(telegram(SWITCH, [{"key": "switch", "value": "on"}]))
    await wait_until(lambda: hass.states.get(entity_id).state == "on")

    # Switched off while the connection was dead; only the gateway knows.
    gateway.devices[0]["states"] = [{"key": "switch", "value": "off"}]
    connects = coordinator.stream_connects
    _drop(streams[-1])
    await wait_until(lambda: hass.states.get(entity_id).state == "off")
    assert coordinator.stream_connects == connects + 1
    assert coordinator.available


def test_missing_socket_or_options_are_tolerated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    api._enable_stream_keepalive(MagicMock(connection=None))

    response = MagicMock()
    sock = response.connection.transport.get_extra_info.return_value
    sock.setsockopt.side_effect = OSError("not supported")
    api._enable_stream_keepalive(response)
    sock.setsockopt.assert_called_once()

    sock.setsockopt.reset_mock(side_effect=True)
    for name in ("TCP_KEEPIDLE", "TCP_KEEPINTVL", "TCP_KEEPCNT"):
        monkeypatch.delattr(socket, name, raising=False)
    api._enable_stream_keepalive(response)
    sock.setsockopt.assert_called_once_with(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
