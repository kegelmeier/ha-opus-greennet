"""REST client hardening as seen by the coordinator (REST plan phase R3).

The coordinator is set up through the real config flow against the
in-process ``FakeGateway``; only HTTP status lines and delays are forced.
Ported from the fubu2k fork (REST plan R3).
"""

from __future__ import annotations

import asyncio
from contextvars import ContextVar
from typing import Any

import pytest
from homeassistant.auth import auth_manager_from_config
from homeassistant.auth.const import GROUP_ID_ADMIN
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from custom_components.opus_greennet import coordinator
from custom_components.opus_greennet.const import DOMAIN
from custom_components.opus_greennet.coordinator import OpusGreenNetCoordinator
from tests.fake_gateway import FakeGateway, device_object
from tests.ha_helpers import setup_bridge, wait_until

STATE = "/devices/DEV1/state"
SWITCH_ON = {"state": {"functions": [{"key": "switch", "value": "on"}]}}


@pytest.fixture
async def bridge(hass: HomeAssistant, gateway: FakeGateway) -> OpusGreenNetCoordinator:
    gateway.devices = [
        device_object("DEV1", "D2-01-01", states=[{"key": "switch", "value": "off"}])
    ]
    entry = await setup_bridge(hass, gateway)
    return entry.runtime_data.coordinator


async def _probe(coordinator: OpusGreenNetCoordinator) -> None:
    """Run one health probe as the minute timer does."""
    coordinator._async_health_tick(dt_util.utcnow())  # noqa: SLF001
    assert coordinator._probe_task is not None  # noqa: SLF001
    await coordinator._probe_task  # noqa: SLF001


async def test_http_error_with_json_success_fails_the_command(
    gateway: FakeGateway, bridge: OpusGreenNetCoordinator
) -> None:
    """B-1 reproducer: before R3 this HTTP 500 counted as an acknowledgement."""
    gateway.http_status[STATE] = 500
    with pytest.raises(HomeAssistantError) as raised:
        await bridge.async_turn_on("DEV1")
    assert raised.value.translation_key == "request_rejected"
    reason = (raised.value.translation_placeholders or {}).get("reason")
    assert reason == "HTTP status 500, gateway status 200"
    assert bridge.devices["DEV1"].last_command_error == reason
    # No optimistic state, no retry, the gateway stays available.
    assert bridge.devices["DEV1"].channels[0].is_on is not True
    assert bridge.available
    await asyncio.sleep(0.1)
    assert gateway.requests_to("PUT", STATE) == [SWITCH_ON]


async def test_command_timeout_is_never_repeated(
    gateway: FakeGateway,
    bridge: OpusGreenNetCoordinator,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A PUT that timed out may have reached the actuator: no second PUT."""
    original = bridge.client.async_put

    async def short_put(path, body, *, timeout=0.05):
        return await original(path, body, timeout=0.05)

    monkeypatch.setattr(bridge.client, "async_put", short_put)
    gateway.delays[STATE] = 0.3
    with pytest.raises(HomeAssistantError) as raised:
        await bridge.async_turn_on("DEV1")
    assert raised.value.translation_key == "request_timeout"
    assert bridge.available
    await asyncio.sleep(0.5)
    assert gateway.requests_to("PUT", STATE) == [SWITCH_ON]
    await wait_until(lambda: not bridge._radio_queue.locked())  # noqa: SLF001


async def test_health_probe_rejects_http_error_with_json_success(
    gateway: FakeGateway, bridge: OpusGreenNetCoordinator
) -> None:
    """An uptime answer with HTTP 500 is a failed probe even if its body is valid."""
    streams = len(gateway.requests_to("GET", "/devices/stream"))
    gateway.http_status["/system/uptime"] = 500
    await _probe(bridge)
    # One lost answer is no outage: the stream still delivers.
    assert bridge.available
    assert len(gateway.requests_to("GET", "/devices/stream")) == streams
    await _probe(bridge)
    assert not bridge.available
    # Unchanged recovery path: the stream is replaced and reconnects.
    await wait_until(
        lambda: len(gateway.requests_to("GET", "/devices/stream")) > streams
    )
    await wait_until(lambda: bridge.available)
    del gateway.http_status["/system/uptime"]
    await _probe(bridge)
    assert bridge.available


async def test_only_missed_probes_in_a_row_count(
    gateway: FakeGateway, bridge: OpusGreenNetCoordinator
) -> None:
    """An answered probe between two lost ones starts anew."""
    for _ in range(2):
        gateway.http_status["/system/uptime"] = 500
        await _probe(bridge)
        assert bridge.available
        del gateway.http_status["/system/uptime"]
        await _probe(bridge)


CONFIGURATION = "/devices/DEV2/configuration"


async def _behind_a_read(
    gateway: FakeGateway,
    bridge: OpusGreenNetCoordinator,
    monkeypatch: pytest.MonkeyPatch,
) -> asyncio.Future[Any]:
    """Let a read hold the radio longer than a command may wait for it."""
    gateway.devices.append(
        device_object("DEV2", "D2-01-01", states=[{"key": "switch", "value": "off"}])
    )
    bridge.devices["DEV2"] = bridge.devices["DEV1"]
    monkeypatch.setattr(coordinator, "COMMAND_MAX_QUEUE_SECONDS", 0.1)
    gateway.delays[CONFIGURATION] = 0.4
    read = asyncio.ensure_future(bridge.async_get_device_configuration("DEV2"))
    await wait_until(lambda: bool(gateway.requests_to("GET", CONFIGURATION)))
    return read


async def test_a_command_expires_behind_a_long_read(
    gateway: FakeGateway,
    bridge: OpusGreenNetCoordinator,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Switching long after somebody asked would only surprise."""
    read = await _behind_a_read(gateway, bridge, monkeypatch)
    monkeypatch.setattr(coordinator, "COMMANDED_BY_HAND", ContextVar("t", default=True))
    with pytest.raises(HomeAssistantError) as raised:
        await bridge.async_turn_on("DEV1")
    assert raised.value.translation_key == "command_expired"
    await asyncio.gather(read, return_exceptions=True)
    assert gateway.requests_to("PUT", STATE) == []
    # The radio is free again, and the wait of before does not count any more.
    await bridge.async_turn_on("DEV1")
    assert gateway.requests_to("PUT", STATE) == [SWITCH_ON]


async def test_only_what_a_person_asked_for_expires(
    hass: HomeAssistant,
    gateway: FakeGateway,
    bridge: OpusGreenNetCoordinator,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An automation that protects the house comes late rather than never."""
    entity_id = next(
        entity.entity_id
        for entity in er.async_get(hass).entities.values()
        if entity.platform == DOMAIN and entity.domain == "switch"
    )

    hass.auth = await auth_manager_from_config(hass, [], [])
    owner = await hass.auth.async_create_user("Anna", group_ids=[GROUP_ID_ADMIN])

    async def turn_on(context: Context) -> None:
        await hass.services.async_call(
            "switch",
            "turn_on",
            {"entity_id": entity_id},
            blocking=True,
            context=context,
        )

    read = await _behind_a_read(gateway, bridge, monkeypatch)
    by_hand = turn_on(Context(user_id=owner.id))
    results = await asyncio.gather(by_hand, turn_on(Context()), return_exceptions=True)
    await asyncio.gather(read, return_exceptions=True)
    assert isinstance(results[0], HomeAssistantError)
    assert results[0].translation_key == "command_expired"
    assert results[1] is None
    assert gateway.requests_to("PUT", STATE) == [SWITCH_ON]


async def test_a_late_stop_is_still_sent(
    gateway: FakeGateway,
    bridge: OpusGreenNetCoordinator,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stop that comes late is better than none."""
    read = await _behind_a_read(gateway, bridge, monkeypatch)
    monkeypatch.setattr(coordinator, "COMMANDED_BY_HAND", ContextVar("t", default=True))
    await bridge.async_stop_cover("DEV1")
    await asyncio.gather(read, return_exceptions=True)
    assert len(gateway.requests_to("PUT", STATE)) == 1


async def test_commands_wait_for_each_other_without_expiring(
    gateway: FakeGateway,
    bridge: OpusGreenNetCoordinator,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Many lamps at once take their time, and all of them are switched."""
    monkeypatch.setattr(coordinator, "COMMANDED_BY_HAND", ContextVar("t", default=True))
    monkeypatch.setattr(coordinator, "COMMAND_MAX_QUEUE_SECONDS", 0.05)
    gateway.delays[STATE] = 0.1
    await asyncio.gather(*(bridge.async_turn_on("DEV1") for _ in range(3)))
    assert gateway.requests_to("PUT", STATE) == [SWITCH_ON] * 3


async def test_a_flood_of_commands_is_refused(
    gateway: FakeGateway,
    bridge: OpusGreenNetCoordinator,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Somebody who presses without end cannot fill the queue without end."""
    monkeypatch.setattr(coordinator, "COMMANDED_BY_HAND", ContextVar("t", default=True))
    monkeypatch.setattr(coordinator, "MAX_WAITING_COMMANDS", 2)
    gateway.delays[STATE] = 0.1
    results = await asyncio.gather(
        *(bridge.async_turn_on("DEV1") for _ in range(5)), return_exceptions=True
    )
    refused = [r for r in results if isinstance(r, HomeAssistantError)]
    assert [error.translation_key for error in refused] == ["gateway_busy"] * 2
    assert len(gateway.requests_to("PUT", STATE)) == 3
    await bridge.async_turn_on("DEV1")
