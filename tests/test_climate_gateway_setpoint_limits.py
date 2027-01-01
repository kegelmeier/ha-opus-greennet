"""Setpoint limits of the gateway narrow the range of the heat zones.

``/system/info`` reports ``temperatureSetpointLowerLimit`` and
``temperatureSetpointUpperLimit`` (Gateway REST API 1.0, sections 4.1 and
6.3). The integration reads it every 30 minutes anyway; the limits never widen
the range of the gateway profile, and a missing field means no limit is set.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError

from custom_components.opus_greennet.api import OpusConnectionError
from custom_components.opus_greennet.climate import OpusGreenNetClimate
from custom_components.opus_greennet.coordinator import OpusGreenNetCoordinator
from tests.fake_gateway import EURID, FakeGateway, device_object
from tests.ha_helpers import setup_bridge, wait_for_entity

LOWER = "temperatureSetpointLowerLimit"
UPPER = "temperatureSetpointUpperLimit"


def _climate(make_device, eep: str, gateway_info: dict[str, object]):
    coordinator = MagicMock()
    coordinator.available = True
    coordinator.gateway_info = gateway_info
    device = make_device(eep, device_id="DEV1")
    return OpusGreenNetClimate(coordinator, "AABB0011", "gw", device), coordinator


def _range(entity: OpusGreenNetClimate) -> tuple[float, float]:
    return entity.min_temp, entity.max_temp


@pytest.mark.parametrize(
    ("eep", "info", "expected"),
    [
        # Both limits inside the profile range narrow it.
        ("D1-4B-05", {LOWER: 12, UPPER: 26}, (12, 26)),
        ("D1-4B-03", {LOWER: "8.5", UPPER: "24"}, (8.5, 24)),
        # One limit: only that side changes.
        ("D1-4B-05", {LOWER: 15}, (15, 40)),
        ("D1-4B-05", {UPPER: 25.5}, (0, 25.5)),
        ("D1-4B-03", {UPPER: 28}, (5, 28)),
        # No limit (fields missing): the profile range applies.
        ("D1-4B-05", {}, (0, 40)),
        ("D1-4B-03", {"version": "1.21.30"}, (5, 30)),
        # Never wider than the profile.
        ("D1-4B-03", {LOWER: 0, UPPER: 40}, (5, 30)),
        ("D1-4B-06", {LOWER: -10, UPPER: 60}, (0, 40)),
        # Equal limits fix the setpoint.
        ("D1-4B-07", {LOWER: 21, UPPER: 21}, (21, 21)),
    ],
)
def test_gateway_limits_narrow_the_profile_range(
    make_device, eep: str, info: dict[str, object], expected: tuple[float, float]
) -> None:
    entity, _ = _climate(make_device, eep, info)

    assert _range(entity) == expected


@pytest.mark.parametrize(
    ("eep", "info", "expected"),
    [
        # Lower limit above the upper one: both are ignored.
        ("D1-4B-05", {LOWER: 25, UPPER: 18}, (0, 40)),
        ("D1-4B-03", {LOWER: "29", UPPER: "6"}, (5, 30)),
        # A limit outside the profile range would leave no valid setpoint.
        ("D1-4B-03", {LOWER: 35}, (5, 30)),
        ("D1-4B-03", {UPPER: 2}, (5, 30)),
    ],
)
def test_contradictory_limits_keep_the_profile_range(
    make_device, eep: str, info: dict[str, object], expected: tuple[float, float]
) -> None:
    entity, _ = _climate(make_device, eep, info)

    assert _range(entity) == expected


@pytest.mark.parametrize("value", [None, True, "", "off", float("nan"), [], {}])
def test_unreadable_limit_counts_as_no_limit(make_device, value: object) -> None:
    entity, _ = _climate(make_device, "D1-4B-05", {LOWER: value, UPPER: 30})

    assert _range(entity) == (0, 30)


def test_refreshed_gateway_information_updates_the_range(make_device) -> None:
    entity, coordinator = _climate(make_device, "D1-4B-05", {})
    assert _range(entity) == (0, 40)

    coordinator.gateway_info = {LOWER: 10, UPPER: 28}
    with patch.object(entity, "async_write_ha_state") as write:
        entity._handle_gateway_info_update()
    assert _range(entity) == (10, 28)
    write.assert_called_once()

    # An unchanged range is not written again.
    with patch.object(entity, "async_write_ha_state") as write:
        entity._handle_gateway_info_update()
    write.assert_not_called()

    # The limit was lifted (field gone): back to the profile range.
    coordinator.gateway_info = {}
    with patch.object(entity, "async_write_ha_state") as write:
        entity._handle_gateway_info_update()
    assert _range(entity) == (0, 40)
    write.assert_called_once()


@pytest.mark.asyncio
async def test_climate_entity_listens_for_gateway_information(
    hass, make_device
) -> None:
    entity, _ = _climate(make_device, "D1-4B-05", {})
    entity.hass = hass
    entity.entity_id = "climate.zone"

    with patch(
        "custom_components.opus_greennet.climate.async_dispatcher_connect",
        return_value=MagicMock(),
    ) as connect:
        await entity.async_added_to_hass()

    signals = [call.args[1] for call in connect.call_args_list]
    assert "opus_greennet_gateway_info_update_AABB0011" in signals


# ── the 30 minute refresh of /system/info ────────────────────────────────────


@pytest.fixture
def coord() -> OpusGreenNetCoordinator:
    coordinator = OpusGreenNetCoordinator(MagicMock(), MagicMock(), "AABB0011")
    coordinator._gateway_available = True  # noqa: SLF001
    coordinator.gateway_info = {
        "eurid": "AABB0011",
        "version": "FW 1",
        "x": 1,
        LOWER: 16,
        UPPER: 25,
    }
    return coordinator


def _reply(coord: OpusGreenNetCoordinator, info: dict[str, object]) -> None:
    coord.client.async_get = AsyncMock(
        return_value={"systemInfo": {"eurid": "AABB0011", **info}}
    )


async def test_a_lifted_limit_is_removed_with_the_refresh(coord, make_device) -> None:
    """The gateway leaves a limit out when none is set (REST API 4.1)."""
    entity, _ = _climate(make_device, "D1-4B-05", coord.gateway_info)
    entity._coordinator = coord  # noqa: SLF001
    assert _range(entity) == (16, 25)

    _reply(coord, {"version": "FW 2", LOWER: 16})
    await coord._async_refresh_system_info()  # noqa: SLF001

    # Only the missing limit is gone; other missing fields keep their value.
    assert coord.gateway_info == {
        "eurid": "AABB0011",
        "version": "FW 2",
        "x": 1,
        LOWER: 16,
    }
    with patch.object(entity, "async_write_ha_state") as write:
        entity._handle_gateway_info_update()  # noqa: SLF001
    assert _range(entity) == (16, 40)
    write.assert_called_once()


async def test_reported_limits_are_taken_over(coord) -> None:
    _reply(coord, {LOWER: 18, UPPER: 23})
    await coord._async_refresh_system_info()  # noqa: SLF001

    assert (coord.gateway_info[LOWER], coord.gateway_info[UPPER]) == (18, 23)
    assert coord.gateway_info["x"] == 1


async def test_a_failed_or_empty_read_keeps_the_limits(coord) -> None:
    coord.client.async_get = AsyncMock(side_effect=OpusConnectionError("down"))
    await coord._async_refresh_system_info()  # noqa: SLF001
    coord.client.async_get = AsyncMock(return_value={"header": {}})
    await coord._async_refresh_system_info()  # noqa: SLF001

    assert (coord.gateway_info[LOWER], coord.gateway_info[UPPER]) == (16, 25)


@pytest.mark.parametrize("value", [float("nan"), float("inf")])
async def test_a_setpoint_that_is_no_number_is_refused(
    hass: HomeAssistant, gateway: FakeGateway, value: float
) -> None:
    """A template can yield "nan", which passes every comparison with a limit."""
    gateway.devices = [
        device_object(
            "0511A003",
            "D1-4B-05",
            states=[
                {"key": "temperatureSetpoint", "value": "20"},
                {"key": "heaterMode", "value": "heating"},
            ],
        )
    ]
    await setup_bridge(hass, gateway)
    entity_id = await wait_for_entity(hass, "climate", f"{EURID}_0511A003")
    gateway.requests.clear()

    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            "climate",
            "set_temperature",
            {"entity_id": entity_id, "temperature": value},
            blocking=True,
        )

    assert not [request for request in gateway.requests if request[0] == "PUT"]
