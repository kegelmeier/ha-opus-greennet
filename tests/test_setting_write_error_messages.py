"""A setting the gateway refuses shows why; a radio failure keeps its message.

The gateway answers an invalid setting write with HTTP 400 and a code (REST
API documentation, section 3.4 and ``PUT …/configuration``): 3804 read-only,
4010 unknown key, 4011 value does not match, 4012 out of range or too long.
Such a write is refused, so its own message replaces "parameter_write_failed".
Radio failures (4000 to 4002, HTTP 502 or 504) and rejections without a known
code keep "parameter_write_failed": whether the device got the value is
unknown. Nothing is read back after a refused write and nothing is repeated.
"""

from __future__ import annotations

import pytest
from homeassistant.exceptions import HomeAssistantError

from custom_components.opus_greennet.enocean_device import EnOceanDevice
from tests.test_coordinator_commands import (
    connected_coordinator as connected_coordinator,
)
from tests.test_coordinator_commands import radio as radio

REFUSED = {
    3804: "gateway_error_read_only",
    4010: "gateway_error_unknown_parameter",
    4011: "gateway_error_invalid_value",
    4012: "gateway_error_invalid_value",
}
RADIO = {4000: 502, 4001: 504, 4002: 502}


def _switch() -> EnOceanDevice:
    device = EnOceanDevice("DEV1", "Switch", [{"eep": "D2-01-01"}])
    device.get_or_create_channel()
    return device


def _rejection(http_status: int, code: int) -> dict[str, object]:
    return {"header": {"httpStatus": http_status, "code": code, "message": "no"}}


def _methods(radio) -> list[str]:
    return [method for method, _, _ in radio.sent]


@pytest.mark.parametrize(("code", "key"), sorted(REFUSED.items()))
async def test_a_refused_setting_shows_the_reason(
    radio, connected_coordinator, code, key
) -> None:
    coord = connected_coordinator
    coord.devices["DEV1"] = _switch()
    radio.response = _rejection(400, code)

    with pytest.raises(HomeAssistantError) as raised:
        await coord.async_set_device_option("DEV1", "ledColor", "green")

    assert raised.value.translation_key == key
    assert raised.value.translation_placeholders == {
        "device_id": "DEV1",
        "reason": "ledColor: status 400: no",
    }
    assert _methods(radio) == ["PUT"]


@pytest.mark.parametrize(("code", "http_status"), sorted(RADIO.items()))
async def test_a_radio_failure_keeps_the_write_message(
    radio, connected_coordinator, code, http_status
) -> None:
    coord = connected_coordinator
    coord.devices["DEV1"] = _switch()
    radio.response = _rejection(http_status, code)

    with pytest.raises(HomeAssistantError) as raised:
        await coord.async_set_device_option("DEV1", "ledColor", "green")

    assert raised.value.translation_key == "parameter_write_failed"
    assert _methods(radio) == ["PUT"]


async def test_a_rejection_without_a_known_code_keeps_the_write_message(
    radio, connected_coordinator
) -> None:
    coord = connected_coordinator
    coord.devices["DEV1"] = _switch()
    radio.response = _rejection(400, 2005)

    with pytest.raises(HomeAssistantError) as raised:
        await coord.async_set_device_option("DEV1", "ledColor", "green")

    assert raised.value.translation_key == "parameter_write_failed"


async def test_a_refused_repeater_mode_shows_the_reason(
    radio, connected_coordinator
) -> None:
    coord = connected_coordinator
    coord.devices["DEV1"] = _switch()
    radio.response = _rejection(400, 3804)

    with pytest.raises(HomeAssistantError) as raised:
        await coord.async_set_device_option("DEV1", "repeaterState", "level_1")

    assert raised.value.translation_key == "gateway_error_read_only"
    assert raised.value.translation_placeholders["reason"] == (
        "repeaterState: status 400: no"
    )
    assert _methods(radio) == ["PUT"]


async def test_a_refused_read_back_keeps_its_message(
    radio, connected_coordinator
) -> None:
    coord = connected_coordinator
    coord.devices["DEV1"] = _switch()
    radio.auto_respond = False
    task = coord.hass.async_create_background_task(
        coord.async_set_device_option("DEV1", "ledColor", "green"), "write"
    )
    await radio.wait_sent(1)
    radio.respond({"header": {"httpStatus": 200}})
    await radio.wait_sent(2)
    radio.respond(_rejection(400, 4010))

    with pytest.raises(HomeAssistantError) as raised:
        await task

    assert raised.value.translation_key == "parameter_read_back_failed"
    assert _methods(radio) == ["PUT", "GET"]
