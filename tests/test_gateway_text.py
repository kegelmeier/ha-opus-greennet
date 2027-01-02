"""Text of the gateway that Home Assistant could not store."""

from __future__ import annotations

import json
from typing import Any

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.json import json_bytes

from custom_components.opus_greennet.wire import parse_json
from tests.fake_gateway import FakeGateway, device_object
from tests.ha_helpers import setup_bridge

HALF = "X\ud83d"


def test_half_an_emoji_is_replaced_and_a_whole_one_stays() -> None:
    assert parse_json(json.dumps({"a": [HALF], HALF: 1})) == {"a": ["X?"], "X?": 1}
    assert parse_json(json.dumps({"a": "💡 Küche", "b": "\\ud83d"})) == {
        "a": "💡 Küche",
        "b": "\\ud83d",
    }
    assert parse_json(json.dumps({"a": "💡"}).encode()) == {"a": "💡"}


def test_half_an_emoji_is_left_out_of_a_name_but_not_of_an_id() -> None:
    device = {"deviceId": HALF, "friendlyId": "Lampe \ud83d"}
    assert parse_json(json.dumps({"devices": [device, {"friendlyId": "A "}]})) == {
        "devices": [{"deviceId": "X?", "friendlyId": "Lampe"}, {"friendlyId": "A "}]
    }


@pytest.mark.parametrize(
    "field",
    [
        "friendlyId",
        "manufacturer",
        "productId",
        "softwareRevision",
        "hardwareRevision",
        "location",
        "deviceId",
        "version",
        "serialNumber",
    ],
)
async def test_the_registries_can_be_saved(
    hass: HomeAssistant, gateway: FakeGateway, field: str
) -> None:
    device = device_object("DD000001", "D2-01-01", states=[])
    if field in ("version", "serialNumber"):
        gateway.system_info = {field: HALF}
    else:
        device[field] = HALF
    gateway.devices = [device]

    entry = await setup_bridge(hass, gateway)

    assert entry.state is ConfigEntryState.LOADED
    registries: list[Any] = [dr.async_get(hass), er.async_get(hass)]
    for registry in registries:
        json_bytes(registry._data_to_save())  # noqa: SLF001
