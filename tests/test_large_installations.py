"""Many devices and reports at once: none is lost, and Home Assistant goes on."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Iterator
from contextlib import suppress
from unittest.mock import patch

import pytest
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir

from custom_components.opus_greennet import api
from custom_components.opus_greennet import coordinator as coordinator_module
from custom_components.opus_greennet.const import DOMAIN
from custom_components.opus_greennet.coordinator import (
    SIGNAL_AVAILABILITY_UPDATE,
    OpusGreenNetCoordinator,
)
from tests.fake_gateway import FakeGateway, device_object, telegram
from tests.ha_helpers import setup_bridge, wait_until


@pytest.fixture
def turns() -> Iterator[list[int]]:
    """Count the turns of everybody else; every pause is due at once."""
    with patch.object(api, "SECONDS_BEFORE_PAUSE", 0.0, create=True):
        yield [0]


@pytest.fixture
async def others(turns: list[int]) -> AsyncIterator[None]:
    """Stand for the rest of Home Assistant."""

    async def work() -> None:
        while True:
            turns[0] += 1
            await asyncio.sleep(0)

    task = asyncio.create_task(work())
    yield
    task.cancel()
    with suppress(asyncio.CancelledError):
        await task


def _devices(number: int) -> list[dict]:
    return [
        device_object(
            f"05{at:06X}", "D2-01-01", states=[{"key": "switch", "value": "off"}]
        )
        for at in range(number)
    ]


def _coordinator(entry: ConfigEntry) -> OpusGreenNetCoordinator:
    return entry.runtime_data.coordinator


async def test_five_hundred_devices_and_all_their_reports_arrive(
    hass: HomeAssistant, gateway: FakeGateway, turns: list[int]
) -> None:
    gateway.devices = _devices(500)
    entry = await setup_bridge(hass, gateway)
    coordinator = _coordinator(entry)
    assert len(coordinator.devices) == 500
    assert coordinator.available

    # Every device reports twice, all in one go; the second report counts.
    reports = [
        telegram(device["deviceId"], [{"key": "switch", "value": value}])
        for value in ("off", "on")
        for device in gateway.devices
    ]
    await gateway.push("".join(map(json.dumps, reports)))
    await wait_until(
        lambda: all(
            device.channels[0].is_on is True for device in coordinator.devices.values()
        )
    )
    # A list brings the state of all of them, whatever its length.
    for device in gateway.devices:
        device["states"] = [{"key": "switch", "value": "off"}]
    await gateway.push(gateway.devices_document())
    await wait_until(
        lambda: all(
            device.channels[0].is_on is False for device in coordinator.devices.values()
        )
    )


async def test_others_go_on_between_the_documents_of_one_chunk(
    gateway: FakeGateway, turns: list[int], others: None
) -> None:
    gateway.stream_preamble = ["{}" * 30 + "[]" * 30 + "{}"]
    client = api.OpusGatewayClient
    async with api.aiohttp.ClientSession() as session:
        stream = client(
            session, gateway.host, gateway.port, gateway.username, gateway.password
        ).async_stream()
        await anext(stream)
        seen = [turns[0]]
        for _ in range(30):
            await anext(stream)
            seen.append(turns[0])
        await stream.aclose()
    assert all(after > before for before, after in zip(seen, seen[1:], strict=False))
    # What is no document takes time as well.
    assert seen[-1] - seen[-2] >= 30


@pytest.mark.parametrize("streamed", [True, False])
async def test_others_go_on_while_a_long_list_is_applied(
    hass: HomeAssistant,
    gateway: FakeGateway,
    turns: list[int],
    others: None,
    streamed: bool,
) -> None:
    gateway.devices = _devices(1)
    coordinator = _coordinator(await setup_bridge(hass, gateway))
    gateway.devices = _devices(100)
    seen: list[int] = []
    real = coordinator._apply_device_object

    def apply(*args, **kwargs) -> None:
        seen.append(turns[0])
        real(*args, **kwargs)

    with patch.object(coordinator, "_apply_device_object", side_effect=apply):
        if streamed:
            await gateway.push(gateway.devices_document())
            await wait_until(lambda: len(coordinator.devices) == 100)
        else:
            await coordinator._async_refresh_device_list()
    assert len(coordinator.devices) == 100
    assert len(set(seen)) >= 5


async def test_a_list_ends_with_the_stream_that_brought_it(
    hass: HomeAssistant, gateway: FakeGateway, turns: list[int]
) -> None:
    gateway.devices = _devices(1)
    entry = await setup_bridge(hass, gateway)
    coordinator = _coordinator(entry)
    document = {"header": {"content": "devices"}, "devices": _devices(60)}
    parts: list[int] = []

    def handle(part: dict) -> None:
        parts.append(len(part["devices"]))
        coordinator._stream_generation += 1

    generation = coordinator._stream_generation
    with patch.object(coordinator, "_handle_document", side_effect=handle):
        assert not await coordinator._async_apply_list(document, generation)
    assert parts == [20]


async def test_reading_a_list_ends_with_the_entry(
    hass: HomeAssistant, gateway: FakeGateway, turns: list[int]
) -> None:
    gateway.devices = _devices(1)
    part = _coordinator(await setup_bridge(hass, gateway))
    gateway.devices = _devices(60)

    def unload(*_: object, **__: object) -> None:
        part._unloaded = True

    with patch.object(part, "_apply_device_list", side_effect=unload):
        await part._async_refresh_device_list()
        assert part._apply_device_list.call_count == 1


async def test_further_devices_than_a_gateway_can_have_are_left_out(
    hass: HomeAssistant, gateway: FakeGateway, caplog: pytest.LogCaptureFixture
) -> None:
    gateway.devices = _devices(4)
    entry = await setup_bridge(hass, gateway)
    registry = ir.async_get(hass)
    issue_id = f"too_many_devices_{entry.entry_id}"

    with patch.object(coordinator_module, "MAX_DEVICES", 3, create=True):
        # Those that were set up before all come back, in whatever order.
        gateway.devices = _devices(30)[::-1]
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        devices = _coordinator(entry).devices
        assert set(devices) >= {device["deviceId"] for device in _devices(4)}
        assert len(devices) == 7
        assert caplog.text.count("lists more than 3 devices") == 1
        issue = registry.async_get_issue(DOMAIN, issue_id)
        assert issue is not None
        assert issue.translation_placeholders == {"most": "3"}
        assert gateway.eurid not in issue.issue_id
        # A device that is known goes on being updated.
        await gateway.push(telegram("05000000", [{"key": "switch", "value": "on"}]))
        assert devices["05000000"].channels[0].is_on is True

    await hass.config_entries.async_unload(entry.entry_id)
    assert registry.async_get_issue(DOMAIN, issue_id) is None


async def test_only_so_many_found_devices_are_offered_at_once(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    gateway.devices = [{**device, "operable": False} for device in _devices(5)]

    def offered() -> list[str]:
        return [
            issue.data["device_id"]
            for issue in ir.async_get(hass).issues.values()
            if issue.translation_key == "new_device" and issue.data
        ]

    with patch.object(coordinator_module, "MAX_OFFERED_DEVICES", 3, create=True):
        coordinator = _coordinator(await setup_bridge(hass, gateway))
        assert offered() == ["05000000", "05000001", "05000002"]
        # The next one comes when one is settled.
        gateway.devices[0]["operable"] = True
        await coordinator._async_refresh_device_list()
    assert sorted(offered()) == ["05000001", "05000002", "05000003"]


async def test_a_deletion_that_is_told_again_writes_no_state(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    gateway.devices = _devices(2)
    entry = await setup_bridge(hass, gateway)
    coordinator = _coordinator(entry)
    deletion = {
        "header": {"content": "device"},
        "device": {"deviceId": "05000000", "deleted": True},
    }
    entity_id = er.async_get(hass).async_get_entity_id(
        "switch", DOMAIN, f"{gateway.eurid}_05000000"
    )
    assert entity_id is not None
    with patch.object(
        coordinator_module,
        "async_dispatcher_send",
        wraps=coordinator_module.async_dispatcher_send,
    ) as sent:
        for _ in range(10):
            coordinator._handle_document(deletion)
        signals = [call.args[1] for call in sent.call_args_list]
        assert signals.count(f"{SIGNAL_AVAILABILITY_UPDATE}_{gateway.eurid}") == 1
        assert hass.states.get(entity_id).state == "unavailable"
        # Listed again, it is there, and a new deletion counts.
        coordinator._handle_document(gateway.devices_document())
        assert hass.states.get(entity_id).state == "off"
        coordinator._handle_document(deletion)
    assert hass.states.get(entity_id).state == "unavailable"
