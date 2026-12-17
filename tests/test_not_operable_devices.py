"""Devices the gateway found but has not taken over yet (``operable: false``).

The device list also holds newly detected devices that were not adopted in the
gateway's web interface (REST API 5.3, 5.4). They are not created as new Home
Assistant devices. A missing field keeps the earlier behaviour, and a device
Home Assistant already has is never dropped.
"""

from __future__ import annotations

from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr

from custom_components.opus_greennet.const import DOMAIN
from tests.fake_gateway import FakeGateway, device_object
from tests.ha_helpers import setup_bridge, wait_for_entity, wait_until

EEP = "D1-4B-05"


def _humidity(device_id: str, value: int, **fields: object) -> dict[str, object]:
    return device_object(
        device_id, EEP, states=[{"key": "humidity", "value": value}], **fields
    )


def _registered(hass: HomeAssistant, entry_id: str, device_id: str) -> bool:
    return (
        dr.async_get(hass).async_get_device_by_identifier(
            (DOMAIN, f"AABB0011_{device_id}"), entry_id
        )
        is not None
    )


async def test_only_explicitly_not_operable_devices_are_skipped(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    gateway.devices = [
        _humidity("NEW", 40, operable=False),
        _humidity("ADOPTED", 50, operable=True),
        _humidity("PLAIN", 60),
    ]
    entry = await setup_bridge(hass, gateway)
    await wait_for_entity(hass, "sensor", "AABB0011_ADOPTED_humidity")
    await wait_for_entity(hass, "sensor", "AABB0011_PLAIN_humidity")
    await hass.async_block_till_done()
    coordinator = entry.runtime_data.coordinator
    assert "NEW" not in coordinator.devices
    assert not _registered(hass, entry.entry_id, "NEW")

    # A single device document is skipped the same way.
    header = {"content": "device"}
    await gateway.push(
        {"header": header, "device": _humidity("NEW", 41, operable=False)}
    )
    await hass.async_block_till_done()
    assert "NEW" not in coordinator.devices

    # Taken over in the web interface: the next list creates it.
    gateway.devices[0] = _humidity("NEW", 42, operable=True)
    await gateway.push(gateway.devices_document())
    await wait_for_entity(hass, "sensor", "AABB0011_NEW_humidity")
    assert _registered(hass, entry.entry_id, "NEW")


async def test_known_device_reporting_not_operable_stays(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    gateway.devices = [_humidity("KNOWN", 50, operable=True)]
    entry = await setup_bridge(hass, gateway)
    entity_id = await wait_for_entity(hass, "sensor", "AABB0011_KNOWN_humidity")
    coordinator = entry.runtime_data.coordinator

    # Same session: the device keeps working and receives the new state.
    gateway.devices = [_humidity("KNOWN", 55, operable=False)]
    await gateway.push(gateway.devices_document())
    await wait_until(lambda: hass.states.get(entity_id).state == "55.0")
    assert "KNOWN" in coordinator.devices

    # After a reload the coordinator starts empty; the registered device is
    # still created, with the same entity.
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    await gateway.wait_for_stream()
    assert await wait_for_entity(hass, "sensor", "AABB0011_KNOWN_humidity") == entity_id
    await wait_until(lambda: "KNOWN" in entry.runtime_data.coordinator.devices)
    assert _registered(hass, entry.entry_id, "KNOWN")
