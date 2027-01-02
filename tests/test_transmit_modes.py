"""Transmit modes of a device as a diagnostic sensor and in the download.

The gateway lists ``transmitModes`` with three switches per function in the
device object. They are shown as listed: a switch the gateway does not list is
unknown, a list without usable modes keeps the known ones, and nothing is
requested for them.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from custom_components.opus_greennet.coordinator import OpusGreenNetCoordinator
from custom_components.opus_greennet.diagnostics import (
    async_get_config_entry_diagnostics,
)
from tests.diagnostics_doubles import diagnostics_coordinator, diagnostics_hass
from tests.fake_gateway import FakeGateway, device_object
from tests.test_service_actions import DEVICE_ID, _setup_entry

MODULE = "custom_components.opus_greennet.coordinator"
EAG_ID = "AABB0011"
# The example of the vendor's REST documentation (5.5), and a partial entry.
TEMPERATURE = {
    "key": "temperature",
    "transmitOnConnect": True,
    "transmitOnEvent": True,
    "transmitOnDuplicate": False,
}
BUTTON = {"key": "buttonA0", "transmitOnEvent": True}
SHOWN = [
    {
        "key": "temperature",
        "transmit_on_connect": True,
        "transmit_on_event": True,
        "transmit_on_duplicate": False,
    },
    {
        "key": "buttonA0",
        "transmit_on_connect": None,
        "transmit_on_event": True,
        "transmit_on_duplicate": None,
    },
]


@pytest.fixture
def coord() -> Iterator[OpusGreenNetCoordinator]:
    coordinator = OpusGreenNetCoordinator(MagicMock(), MagicMock(), EAG_ID)
    coordinator._gateway_available = True  # noqa: SLF001
    with patch(f"{MODULE}.async_dispatcher_send"):
        yield coordinator


def _apply(
    coord: OpusGreenNetCoordinator, *, authoritative: bool = True, **fields: object
) -> None:
    coord._apply_device_list(  # noqa: SLF001
        {
            "header": {"content": "devices"},
            "devices": [device_object(DEVICE_ID, "D2-01-01", **fields)],
        },
        authoritative=authoritative,
    )


async def _download(coord: OpusGreenNetCoordinator) -> object:
    entry = SimpleNamespace(
        entry_id="E",
        title="Gateway",
        data={},
        runtime_data=SimpleNamespace(
            coordinator=diagnostics_coordinator(devices=coord.devices)
        ),
    )
    report = await async_get_config_entry_diagnostics(diagnostics_hass(), entry)
    json.dumps(report)
    return report["devices"][0]["transmit_modes"]


async def test_the_download_lists_the_switches_of_each_function(coord) -> None:
    _apply(coord, transmitModes=[TEMPERATURE, BUTTON])
    assert await _download(coord) == SHOWN


@pytest.mark.parametrize(
    "fields",
    [
        {},
        {"transmitModes": None},
        {"transmitModes": "x"},
        {"transmitModes": []},
        # Value-only slots of the OPUS RWM smoke detector carry no switches.
        {"transmitModes": [{"value": "off"}, {"key": "batteryLow", "value": "ok"}]},
        {
            "transmitModes": [
                "junk",
                {"transmitOnEvent": True},
                {"key": "", "transmitOnEvent": True},
                {"key": 3, "transmitOnEvent": True},
                {"key": "contact", "transmitOnEvent": "true"},
            ]
        },
    ],
)
async def test_a_list_without_usable_modes_is_unknown_and_clears_nothing(
    coord, fields
) -> None:
    _apply(coord, **fields)
    assert await _download(coord) is None

    _apply(coord, transmitModes=[TEMPERATURE, BUTTON])
    _apply(coord, **fields)
    assert await _download(coord) == SHOWN


async def test_a_periodic_refresh_replaces_the_modes(coord) -> None:
    """The 30-minute list is not authoritative for state, but for metadata."""
    _apply(coord, transmitModes=[TEMPERATURE, BUTTON])
    _apply(
        coord,
        authoritative=False,
        transmitModes=[{**TEMPERATURE, "transmitOnDuplicate": True}],
    )
    assert await _download(coord) == [{**SHOWN[0], "transmit_on_duplicate": True}]


async def test_the_sensor_is_disabled_by_default_and_shows_the_list(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    gateway.devices = [
        device_object(DEVICE_ID, "D2-01-01", transmitModes=[TEMPERATURE, BUTTON])
    ]
    entry = await _setup_entry(hass, gateway)
    registry = er.async_get(hass)
    unique_id = f"{gateway.eurid}_{DEVICE_ID}_transmit_modes"
    entity_id = registry.async_get_entity_id("sensor", "opus_greennet", unique_id)
    assert entity_id is not None
    registered = registry.async_get(entity_id)
    assert registered is not None
    assert registered.disabled_by is er.RegistryEntryDisabler.INTEGRATION
    assert registered.entity_category is EntityCategory.DIAGNOSTIC
    assert hass.states.get(entity_id) is None

    registry.async_update_entity(entity_id, disabled_by=None)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()

    state = hass.states.get(entity_id)
    assert state is not None
    assert state.state == "2"
    assert state.attributes["functions"] == SHOWN
    # Only read from the device list: no request of its own, nothing written.
    assert not [
        (method, path)
        for method, path, _ in gateway.requests
        if method != "GET" or "transmitModes" in path
    ]


async def test_the_sensor_is_unknown_without_modes(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    gateway.devices = [device_object(DEVICE_ID, "D2-01-01")]
    with patch(
        "homeassistant.helpers.entity.Entity.entity_registry_enabled_default", True
    ):
        await _setup_entry(hass, gateway)
    entity_id = er.async_get(hass).async_get_entity_id(
        "sensor", "opus_greennet", f"{gateway.eurid}_{DEVICE_ID}_transmit_modes"
    )
    assert entity_id is not None
    state = hass.states.get(entity_id)
    assert state is not None
    assert state.state == "unknown"
    assert "functions" not in state.attributes


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("strings.json", "Transmit modes"),
        ("translations/en.json", "Transmit modes"),
        ("translations/de.json", "Übertragungsmodi"),
    ],
)
def test_the_sensor_is_named_in_every_language(name: str, expected: str) -> None:
    base = Path(__file__).parents[1] / "custom_components" / "opus_greennet"
    data = json.loads((base / name).read_text(encoding="utf-8"))
    assert data["entity"]["sensor"]["transmit_modes"]["name"] == expected
