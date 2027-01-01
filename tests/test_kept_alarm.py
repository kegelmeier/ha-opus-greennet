"""A reported alarm stays over a restart until the sensor reports again."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, State
from homeassistant.helpers.restore_state import RestoreEntity

from tests.fake_gateway import FakeGateway, device_object, telegram
from tests.ha_helpers import setup_bridge, wait_for_entity, wait_until

# Profile, entity, key, and the values of an alarm and of its end.
WATER = ("F6-05-01", "liquid_detected", "liquidDetected", "true", "false")
SMOKE = ("F6-05-02", "smoke_alarm", "smokeAlarm", "alarm", "idle")

type Sensor = tuple[str, str, str, str, str]


@pytest.fixture(params=[WATER, SMOKE], ids=["water", "smoke"])
def sensor(request: pytest.FixtureRequest) -> Sensor:
    """Return a leak sensor and a smoke detector, one after the other."""
    found: Sensor = request.param
    return found


async def _start(
    hass: HomeAssistant, gateway: FakeGateway, sensor: Sensor
) -> tuple[ConfigEntry, str]:
    gateway.devices = [device_object("DEV1", sensor[0], states=[])]
    entry = await setup_bridge(hass, gateway)
    unique_id = f"{gateway.eurid}_DEV1_{sensor[1]}"
    return entry, await wait_for_entity(hass, "binary_sensor", unique_id)


async def _report(
    hass: HomeAssistant, gateway: FakeGateway, sensor: Sensor, entity: str, state: str
) -> None:
    value = sensor[3] if state == "on" else sensor[4]
    await gateway.push(telegram("DEV1", [{"key": sensor[2], "value": value}]))
    await wait_until(lambda: hass.states.get(entity).state == state)


async def _reload(hass: HomeAssistant, entry: ConfigEntry, entity: str) -> State:
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    await wait_until(
        lambda: (
            (now := hass.states.get(entity)) is not None and now.state != "unavailable"
        )
    )
    state = hass.states.get(entity)
    assert state is not None
    return state


async def test_an_alarm_stays_until_the_sensor_reports_its_end(
    hass: HomeAssistant, gateway: FakeGateway, sensor: Sensor
) -> None:
    entry, entity = await _start(hass, gateway, sensor)
    await _report(hass, gateway, sensor, entity, "on")
    assert "from_before_restart" not in hass.states.get(entity).attributes

    for _ in range(2):
        state = await _reload(hass, entry, entity)
        assert state.state == "on"
        assert state.attributes["from_before_restart"] is True

    await gateway.wait_for_stream()
    await _report(hass, gateway, sensor, entity, "off")
    assert "from_before_restart" not in hass.states.get(entity).attributes
    assert (await _reload(hass, entry, entity)).state != "on"


async def test_a_repeated_alarm_is_a_report(
    hass: HomeAssistant, gateway: FakeGateway, sensor: Sensor
) -> None:
    entry, entity = await _start(hass, gateway, sensor)
    await _report(hass, gateway, sensor, entity, "on")
    await _reload(hass, entry, entity)
    await gateway.wait_for_stream()

    await gateway.push(telegram("DEV1", [{"key": sensor[2], "value": sensor[3]}]))
    await wait_until(
        lambda: "from_before_restart" not in hass.states.get(entity).attributes
    )
    assert hass.states.get(entity).state == "on"


async def test_an_outage_before_the_restart_does_not_lose_the_alarm(
    hass: HomeAssistant, gateway: FakeGateway, sensor: Sensor
) -> None:
    entry, entity = await _start(hass, gateway, sensor)
    await _report(hass, gateway, sensor, entity, "on")
    entry.runtime_data.coordinator._set_gateway_available(False)  # noqa: SLF001
    await hass.async_block_till_done()
    assert hass.states.get(entity).state == "unavailable"

    assert (await _reload(hass, entry, entity)).state == "on"


async def test_no_alarm_is_not_kept(
    hass: HomeAssistant, gateway: FakeGateway, sensor: Sensor
) -> None:
    """Nobody knows whether there still is none: the smoke detector is unknown."""
    entry, entity = await _start(hass, gateway, sensor)
    await _report(hass, gateway, sensor, entity, "on")
    await _report(hass, gateway, sensor, entity, "off")

    state = await _reload(hass, entry, entity)
    assert state.state == ("off" if sensor is WATER else "unknown")
    assert "from_before_restart" not in state.attributes


@pytest.mark.parametrize(
    ("before", "extra", "expected"),
    [
        ("on", None, "on"),
        ("unavailable", None, None),
        ("unavailable", {"alarm": True}, "on"),
        ("on", {"alarm": 1}, None),
    ],
)
async def test_what_an_earlier_version_saved(
    hass: HomeAssistant,
    gateway: FakeGateway,
    sensor: Sensor,
    before: str,
    extra: dict[str, object] | None,
    expected: str | None,
) -> None:
    data = None if extra is None else SimpleNamespace(as_dict=lambda: extra)
    with (
        patch.object(
            RestoreEntity,
            "async_get_last_state",
            AsyncMock(return_value=State("binary_sensor.x", before)),
        ),
        patch.object(
            RestoreEntity, "async_get_last_extra_data", AsyncMock(return_value=data)
        ),
    ):
        _, entity = await _start(hass, gateway, sensor)
    state = hass.states.get(entity).state
    assert (state == "on") is (expected == "on")
