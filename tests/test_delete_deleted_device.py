"""Deleting a device in Home Assistant after the gateway reported it as deleted.

Its entities are unavailable by then. They must go away without showing their
last state again, and come back if the gateway creates the device again.
"""

from __future__ import annotations

from typing import Any

import pytest
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_STATE_CHANGED
from homeassistant.core import Event, EventStateChangedData, HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir

from custom_components.opus_greennet import async_remove_config_entry_device
from custom_components.opus_greennet.const import DOMAIN
from custom_components.opus_greennet.coordinator import ISSUE_DEVICE_DELETED
from tests.fake_gateway import FakeGateway, device_object
from tests.ha_helpers import setup_bridge, wait_for_entity, wait_until

DEVICE = "050BF714"


def _issue_id(entry: ConfigEntry[Any], device_id: str = DEVICE) -> str:
    return f"{ISSUE_DEVICE_DELETED}_{entry.entry_id}_{device_id}"


def _document(device: dict[str, Any]) -> dict[str, Any]:
    return {"header": {"content": "device"}, "device": device}


@pytest.mark.parametrize(
    ("eep", "states", "entity", "last_state"),
    [
        ("D2-01-01", [{"key": "switch", "value": "on"}], ("switch", ""), "on"),
        (
            "F6-05-02",
            [{"key": "smokeAlarm", "value": "alarm"}],
            ("binary_sensor", "_smoke_alarm"),
            "on",
        ),
        (
            "D2-05-00",
            [{"key": "position", "value": 0}],
            ("cover", ""),
            "open",
        ),
    ],
)
async def test_deleting_a_deleted_device_does_not_show_its_last_state_again(
    hass: HomeAssistant,
    gateway: FakeGateway,
    eep: str,
    states: list[dict[str, Any]],
    entity: tuple[str, str],
    last_state: str,
) -> None:
    """An old "on" on the way out would trigger automations."""
    device = device_object(DEVICE, eep, states=states)
    gateway.devices = [device]
    entry = await setup_bridge(hass, gateway)
    domain, suffix = entity
    entity_id = await wait_for_entity(hass, domain, f"AABB0011_{DEVICE}{suffix}")
    assert hass.states.get(entity_id).state == last_state
    await gateway.push(_document({**device, "deleted": True}))
    await wait_until(lambda: hass.states.get(entity_id).state == "unavailable")
    device_registry = dr.async_get(hass)
    child = device_registry.async_get_device_by_identifier(
        (DOMAIN, f"AABB0011_{DEVICE}"), entry.entry_id
    )
    assert child is not None
    entity_ids = {
        item.entity_id
        for item in er.async_entries_for_device(er.async_get(hass), child.id)
    }
    written: list[tuple[str, str]] = []
    removed: set[str] = set()

    @callback
    def _record(event: Event[EventStateChangedData]) -> None:
        if event.data["entity_id"] not in entity_ids:
            return
        if (new_state := event.data["new_state"]) is None:
            removed.add(event.data["entity_id"])
        else:
            written.append((event.data["entity_id"], new_state.state))

    hass.bus.async_listen(EVENT_STATE_CHANGED, _record)

    # Home Assistant asks the integration first and then removes the device.
    assert await async_remove_config_entry_device(hass, entry, child)
    device_registry.async_remove_device(child.id)
    await hass.async_block_till_done()

    assert written == []
    assert entity_id in removed
    assert ir.async_get(hass).async_get_issue(DOMAIN, _issue_id(entry)) is None


async def test_recreated_rocker_event_becomes_available_again(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    """An event entity writes nothing without a press; it needs the signal."""
    rocker = device_object(DEVICE, "F6-02-01")
    gateway.devices = [rocker]
    entry = await setup_bridge(hass, gateway)
    (entity_id,) = (
        item.entity_id
        for item in er.async_entries_for_config_entry(
            er.async_get(hass), entry.entry_id
        )
        if item.domain == "event"
    )
    assert hass.states.get(entity_id).state == "unknown"
    await gateway.push(_document({**rocker, "deleted": True}))
    await wait_until(lambda: hass.states.get(entity_id).state == "unavailable")

    await gateway.push(_document(rocker))
    await wait_until(lambda: hass.states.get(entity_id).state == "unknown")


@pytest.mark.parametrize("from_refresh", [False, True])
@pytest.mark.parametrize("expected", ["off", "unknown"])
async def test_recreated_switch_never_replays_previous_state(
    hass: HomeAssistant, gateway: FakeGateway, from_refresh: bool, expected: str
) -> None:
    """A re-added switch may already be off when it becomes available."""
    switch = device_object(
        DEVICE, "D2-01-01", states=[{"key": "switch", "value": "on"}]
    )
    gateway.devices = [switch]
    entry = await setup_bridge(hass, gateway)
    entity_id = await wait_for_entity(hass, "switch", f"AABB0011_{DEVICE}")
    assert hass.states.get(entity_id).state == "on"
    await gateway.push(_document({**switch, "deleted": True}))
    await wait_until(lambda: hass.states.get(entity_id).state == "unavailable")
    written: list[str] = []

    @callback
    def record(event: Event[EventStateChangedData]) -> None:
        if event.data["entity_id"] == entity_id and (state := event.data["new_state"]):
            written.append(state.state)

    hass.bus.async_listen(EVENT_STATE_CHANGED, record)
    states = [] if expected == "unknown" else [{"key": "switch", "value": "off"}]
    restored = {**switch, "states": states}
    if from_refresh:
        entry.runtime_data.coordinator._apply_device_list(
            {"devices": [restored]}, authoritative=False
        )
    else:
        await gateway.push(_document(restored))
    await wait_until(lambda: hass.states.get(entity_id).state != "unavailable")
    await hass.async_block_till_done()
    assert written == [expected]
