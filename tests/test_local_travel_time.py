"""Travel time entered in Home Assistant for blinds that report none."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir

from custom_components.opus_greennet import async_remove_config_entry_device
from custom_components.opus_greennet.const import (
    CONF_ALLOW_SETTING_WRITES,
    CONF_COVER_TRAVEL_TIMES,
    DOMAIN,
    ISSUE_WRITE_ACCESS_OFF,
)
from custom_components.opus_greennet.diagnostics import (
    async_get_config_entry_diagnostics,
)
from custom_components.opus_greennet.enocean_device import EnOceanDevice
from custom_components.opus_greennet.number import (
    OpusGreenNetLocalTravelTimeNumber,
)
from custom_components.opus_greennet.travel_time import local_travel_times
from tests.fake_gateway import FakeGateway, device_object, telegram
from tests.ha_helpers import setup_bridge, wait_for_entity, wait_until

UNIQUE_ID = "AABB0011_BLIND1_local_travel_time"
CLOSED = {"key": "position", "value": 100}


async def _setup(hass: HomeAssistant, gateway: FakeGateway) -> ConfigEntry:
    gateway.devices = [
        device_object("BLIND1", "D2-05-02", states=[{"functions": [CLOSED]}])
    ]
    entry = await setup_bridge(hass, gateway)
    await wait_for_entity(hass, "cover", "AABB0011_BLIND1")
    return entry


async def _reload(hass: HomeAssistant, gateway: FakeGateway, entry) -> None:
    assert await hass.config_entries.async_reload(entry.entry_id)
    await gateway.wait_for_stream()
    await hass.async_block_till_done()


async def _enable(hass: HomeAssistant, gateway: FakeGateway, entry) -> str:
    """Enable the number, which is disabled by default, and load it."""
    registry = er.async_get(hass)
    entity_id = await wait_for_entity(hass, "number", UNIQUE_ID)
    registered = registry.async_get(entity_id)
    assert registered.disabled_by is er.RegistryEntryDisabler.INTEGRATION
    registry.async_update_entity(entity_id, disabled_by=None)
    await _reload(hass, gateway, entry)
    return entity_id


async def _set(hass: HomeAssistant, entity_id: str, value: float) -> None:
    await hass.services.async_call(
        "number", "set_value", {"entity_id": entity_id, "value": value}, blocking=True
    )


async def test_the_entered_time_is_used_and_survives_a_reload(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    """A full run shows its movement; nothing but the command is sent."""
    entry = await _setup(hass, gateway)
    cover = er.async_get(hass).async_get_entity_id("cover", DOMAIN, "AABB0011_BLIND1")
    number = await _enable(hass, gateway, entry)
    assert hass.states.get(number).state == "0"
    writes = [request for request in gateway.requests if request[0] != "GET"]

    await _set(hass, number, 22.5)

    assert hass.states.get(number).state == "22.5"
    assert [r for r in gateway.requests if r[0] != "GET"] == writes
    assert entry.options == {
        CONF_ALLOW_SETTING_WRITES: True,
        CONF_COVER_TRAVEL_TIMES: {"BLIND1": {"0": 22.5}},
    }
    await _reload(hass, gateway, entry)
    assert hass.states.get(number).state == "22.5"

    await gateway.push(telegram("BLIND1", [CLOSED]))
    await wait_until(lambda: hass.states.get(cover).state == "closed")
    await hass.services.async_call(
        "cover", "open_cover", {"entity_id": cover}, blocking=True
    )
    coordinator = entry.runtime_data.coordinator
    assert hass.states.get(cover).state == "opening"
    assert hass.states.get(cover).attributes["current_position"] == 0
    assert coordinator._cover_movements["BLIND1", 0].travel == pytest.approx(22.5)

    await gateway.push(telegram("BLIND1", [{"key": "position", "value": 0}]))
    await wait_until(lambda: hass.states.get(cover).state == "open")
    # No status check ran during the travel, so the run time is recorded.
    assert coordinator.last_cover_runs["BLIND1", 0].full_travel is True


async def test_a_run_with_an_entered_time_keeps_moving_until_the_end_report(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    """The first check waits for the end; clearing the time hides no movement."""
    entry = await _setup(hass, gateway)
    number = await _enable(hass, gateway, entry)
    cover = er.async_get(hass).async_get_entity_id("cover", DOMAIN, "AABB0011_BLIND1")
    await _set(hass, number, 22)
    await gateway.push(telegram("BLIND1", [CLOSED]))
    await wait_until(lambda: hass.states.get(cover).state == "closed")
    coordinator = entry.runtime_data.coordinator
    device = coordinator.devices["BLIND1"]

    with patch(
        "custom_components.opus_greennet.coordinator.async_call_later",
        side_effect=lambda *_args: MagicMock(),
    ) as call_later:
        await hass.services.async_call(
            "cover", "open_cover", {"entity_id": cover}, blocking=True
        )
    # Estimate (22 s + 7 s at an end stop), checks 10 and 20 s later, expiry.
    delays = [call.args[1] for call in call_later.call_args_list]
    assert delays == pytest.approx([29, 39, 49, 59], abs=0.5)

    await _set(hass, number, 0)
    received = device.last_update_received_monotonic
    await gateway.push(telegram("BLIND1", [{"key": "position", "value": "unknown"}]))
    await wait_until(lambda: device.last_update_received_monotonic != received)
    assert hass.states.get(cover).state == "opening"

    await gateway.push(telegram("BLIND1", [{"key": "position", "value": 0}]))
    await wait_until(lambda: hass.states.get(cover).state == "open")


async def test_a_time_that_rounds_to_zero_is_not_kept(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    entry = await _setup(hass, gateway)
    number = await _enable(hass, gateway, entry)
    await _set(hass, number, 0.04)
    assert CONF_COVER_TRAVEL_TIMES not in entry.options
    assert entry.runtime_data.coordinator.devices["BLIND1"].travel_time() is None


async def test_the_options_dialog_keeps_the_times(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    entry = await _setup(hass, gateway)
    number = await _enable(hass, gateway, entry)
    await _set(hass, number, 22)
    flow = await hass.config_entries.options.async_init(entry.entry_id)
    await hass.config_entries.options.async_configure(
        flow["flow_id"], {CONF_ALLOW_SETTING_WRITES: False}
    )
    await hass.async_block_till_done()
    assert local_travel_times(entry, "BLIND1") == {0: 22}
    # It writes nothing to a device: no notice, and it still can be changed.
    issue = f"{ISSUE_WRITE_ACCESS_OFF}_{entry.entry_id}"
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue) is None
    await _set(hass, number, 0)
    assert entry.options == {CONF_ALLOW_SETTING_WRITES: False}
    assert hass.states.get(number).state == "0"


async def test_a_reported_time_wins(hass: HomeAssistant, gateway: FakeGateway) -> None:
    """The number is unavailable once the gateway reports a travel time."""
    entry = await _setup(hass, gateway)
    number = await _enable(hass, gateway, entry)
    await _set(hass, number, 22)
    device = entry.runtime_data.coordinator.devices["BLIND1"]

    await gateway.push(
        telegram("BLIND1", [{"key": "verticalMovementTime", "value": 40.0}])
    )
    await wait_until(lambda: hass.states.get(number).state == "unavailable")
    assert device.travel_time() == 40


async def test_no_number_for_a_blind_with_a_reported_time(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    gateway.devices = [
        device_object(
            "BLIND1",
            "D2-05-02",
            configuration={
                "parameters": [{"key": "verticalMovementTime", "value": 25.0}]
            },
        )
    ]
    await setup_bridge(hass, gateway)
    await wait_for_entity(hass, "cover", "AABB0011_BLIND1")
    await hass.async_block_till_done()
    registry = er.async_get(hass)
    assert registry.async_get_entity_id("number", DOMAIN, UNIQUE_ID) is None


async def test_removing_the_device_removes_its_time(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    entry = await _setup(hass, gateway)
    number = await _enable(hass, gateway, entry)
    await _set(hass, number, 22)
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    assert diagnostics["devices"][0]["local_travel_times"] == {0: 22}
    device = dr.async_get(hass).async_get(
        er.async_get(hass).async_get(number).device_id
    )

    assert await async_remove_config_entry_device(hass, entry, device)

    assert CONF_COVER_TRAVEL_TIMES not in entry.options


@pytest.mark.parametrize(
    ("stored", "expected"),
    [
        (None, {}),
        ("x", {}),
        ({"BLIND1": "x"}, {}),
        ({"OTHER": {"0": 20}}, {}),
        ({"BLIND1": {"0": 20, "1": 21.5}}, {0: 20, 1: 21.5}),
        (
            {
                "BLIND1": {
                    "0": 23.1,
                    "1": 10**500,
                    "2": 0.01,
                    "3": float("inf"),
                    "4": 0.1,
                    "31": 300,
                    "32": 20,
                    "0" * 4800: 25,
                }
            },
            {0: 23.1, 4: 0.1, 31: 300},
        ),
        (
            {
                "BLIND1": {
                    "0": 0,
                    "1": -1,
                    "2": True,
                    "3": "20",
                    "4": float("nan"),
                    "5": 301,
                    "x": 20,
                }
            },
            {},
        ),
    ],
)
def test_only_usable_stored_times_count(stored, expected) -> None:
    entry = MagicMock(options={CONF_COVER_TRAVEL_TIMES: stored})
    assert local_travel_times(entry, "BLIND1") == expected


def test_a_reported_zero_is_no_travel_time() -> None:
    device = EnOceanDevice("BLIND1", "Blind", [{"eep": "D2-05-02"}])
    assert device.travel_time() is None
    device.local_travel_times = {0: 22.0}
    assert device.travel_time() == 22
    device.get_or_create_channel().vertical_movement_time = 0
    assert device.travel_time() == 22
    device.get_or_create_channel().vertical_movement_time = 25
    assert device.travel_time() == 25


def test_every_channel_has_its_own_time(monkeypatch) -> None:
    monkeypatch.setattr(EnOceanDevice, "channel_count", 2)
    device = EnOceanDevice("BLIND1", "Blind", [{"eep": "D2-05-02"}])
    device.local_travel_times = {1: 22.0}
    first, second = (
        OpusGreenNetLocalTravelTimeNumber(
            MagicMock(), "AABB0011", "gateway", device, channel, MagicMock()
        )
        for channel in (0, 1)
    )
    assert (first.native_value, second.native_value) == (0, 22)
    assert second.unique_id == f"{UNIQUE_ID}_ch1"
    assert second.translation_key == "local_travel_time_channel"
    assert second.translation_placeholders == {"channel": "1"}


@pytest.mark.parametrize("travel_time", [None, 22.0])
async def test_the_first_command_to_a_blind_without_any_state(
    hass: HomeAssistant, gateway: FakeGateway, travel_time: float | None
) -> None:
    """The estimate is not lost when no report created the channel before."""
    gateway.devices = [device_object("BLIND1", "D2-05-02")]
    entry = await setup_bridge(hass, gateway)
    cover = await wait_for_entity(hass, "cover", "AABB0011_BLIND1")
    device = entry.runtime_data.coordinator.devices["BLIND1"]
    assert device.channels == {}
    if travel_time is not None:
        device.local_travel_times = {0: travel_time}

    await hass.services.async_call(
        "cover", "open_cover", {"entity_id": cover}, blocking=True
    )

    expected = "open" if travel_time is None else "opening"
    assert hass.states.get(cover).state == expected


@pytest.mark.parametrize("queried", [False, True])
async def test_a_foreign_status_query_makes_the_run_time_unusable(
    hass: HomeAssistant, gateway: FakeGateway, queried: bool
) -> None:
    """A moving motor may answer with its target long before it arrives."""
    entry = await _setup(hass, gateway)
    coordinator = entry.runtime_data.coordinator
    device = coordinator.devices["BLIND1"]
    await gateway.push(telegram("BLIND1", [CLOSED]))
    await wait_until(lambda: device.channels[0].position == 100)
    await coordinator.async_set_cover_position("BLIND1", 0, 0)

    if queried:
        query = [{"key": "query", "value": "status"}]
        await gateway.push(telegram("BLIND1", query, direction="to"))
    await gateway.push(telegram("BLIND1", [{"key": "position", "value": 0}]))
    await wait_until(lambda: device.channels[0].position == 0)

    assert (("BLIND1", 0) in coordinator.last_cover_runs) is not queried
