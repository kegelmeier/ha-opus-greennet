"""Documented gateway error codes reach the user as translated messages.

The gateway reports why it rejected a request in ``header.code`` (REST API
documentation, sections 3.4 and 5.6). Known codes get their own message; the
gateway's text stays in ``{reason}``. A rejection keeps its behaviour: it is
still a rejection (device error, step message of a setting write) and nothing
is sent again. An unknown or missing code keeps the general message.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from homeassistant.exceptions import HomeAssistantError

from custom_components.opus_greennet.api import (
    OpusResponseError,
    _http_error,
    decode_response,
)
from custom_components.opus_greennet.const import GATEWAY_ERROR_KEYS
from custom_components.opus_greennet.coordinator import (
    REQUEST_REJECTED_KEYS,
    OpusGreenNetCoordinator,
)
from custom_components.opus_greennet.enocean_device import EnOceanDevice
from tests.test_coordinator_commands import (
    connected_coordinator as connected_coordinator,
)
from tests.test_coordinator_commands import radio as radio

INTEGRATION = Path(__file__).resolve().parents[1] / "custom_components/opus_greennet"
STRINGS = json.loads((INTEGRATION / "strings.json").read_text(encoding="utf-8"))
LANGUAGES = ("en", "de")

EXPECTED_KEYS = {
    4001: "gateway_error_no_answer",
    4000: "gateway_error_invalid_answer",
    4002: "gateway_error_weak_signal",
    3804: "gateway_error_read_only",
    3126: "gateway_error_invalid_value",
    3128: "gateway_error_invalid_value",
    4011: "gateway_error_invalid_value",
    4012: "gateway_error_invalid_value",
    4010: "gateway_error_unknown_parameter",
}


def _rejection(code: object) -> dict[str, object]:
    return {"header": {"httpStatus": 400, "code": code, "message": "rejected"}}


def _decode_error(document: dict[str, object]) -> OpusResponseError:
    with pytest.raises(OpusResponseError) as raised:
        decode_response(json.dumps(document))
    return raised.value


def test_every_documented_code_has_its_message() -> None:
    assert dict(GATEWAY_ERROR_KEYS) == EXPECTED_KEYS


@pytest.mark.parametrize(("code", "expected"), [(3804, 3804), ("4001", 4001)])
def test_the_document_code_is_kept_on_the_error(code, expected) -> None:
    error = _decode_error(_rejection(code))
    assert error.gateway_code == expected
    # The reason the user and the diagnostics see is unchanged.
    assert error.reason == "status 400: rejected"


@pytest.mark.parametrize(
    "code", [None, True, 4001.5, "abc", "", "9" * 5000, "٤٠٠١", [4001], {"a": 1}]
)
def test_an_unreadable_code_is_ignored(code) -> None:
    assert _decode_error(_rejection(code)).gateway_code is None


def test_a_missing_code_is_ignored() -> None:
    error = _decode_error({"header": {"httpStatus": 400}})
    assert error.gateway_code is None


def test_the_code_is_kept_when_the_status_line_fails() -> None:
    error = _http_error(json.dumps(_rejection(4010)), 400)
    assert error.gateway_code == 4010
    assert _http_error("not json", 502).gateway_code is None


@pytest.mark.parametrize(("code", "key"), sorted(EXPECTED_KEYS.items()))
def test_a_documented_code_is_translated(coordinator, code, key) -> None:
    error = OpusResponseError(
        "status 400: rejected", 400, http_status=400, gateway_code=code
    )
    translated = coordinator._request_error(error, "DEV1")
    assert translated.translation_key == key
    assert translated.translation_placeholders == {
        "device_id": "DEV1",
        "reason": "status 400: rejected",
    }


@pytest.mark.parametrize("code", [None, 9999, 202])
def test_an_unknown_code_keeps_the_general_message(coordinator, code) -> None:
    error = OpusResponseError("status 400: rejected", 400, gateway_code=code)
    translated = coordinator._request_error(error, "DEV1")
    assert translated.translation_key == "request_rejected"
    assert translated.translation_placeholders["reason"] == "status 400: rejected"


def test_the_gateway_text_is_still_masked(coordinator) -> None:
    coord: OpusGreenNetCoordinator = coordinator
    error = OpusResponseError(
        f"status 400: {coord.eag_id} busy", 400, gateway_code=4001
    )
    translated = coord._request_error(error, "DEV1")
    assert coord.eag_id not in translated.translation_placeholders["reason"]


def test_every_message_counts_as_a_rejection() -> None:
    assert {"request_rejected", *EXPECTED_KEYS.values()} == REQUEST_REJECTED_KEYS


@pytest.mark.parametrize("language", LANGUAGES)
@pytest.mark.parametrize("key", sorted(set(EXPECTED_KEYS.values())))
def test_messages_are_translated_with_the_request_placeholders(key, language) -> None:
    translation = json.loads(
        (INTEGRATION / "translations" / f"{language}.json").read_text(encoding="utf-8")
    )
    message = translation["exceptions"][key]["message"]
    placeholders = {part.split("}")[0] for part in message.split("{")[1:]}
    # request_error() supplies exactly these two.
    assert placeholders == {"device_id", "reason"}
    assert key in STRINGS["exceptions"]


async def test_a_command_without_answer_is_still_a_rejection(
    radio, connected_coordinator
) -> None:
    coord = connected_coordinator
    device = coord.devices["DEV1"] = EnOceanDevice(
        "DEV1", "Device", [{"eep": "D2-01-01"}]
    )
    device.get_or_create_channel()
    radio.response = _rejection(4001)

    with pytest.raises(HomeAssistantError) as raised:
        await coord.async_turn_on("DEV1")

    assert raised.value.translation_key == "gateway_error_no_answer"
    assert device.last_command_error == "status 400: rejected"
    # Sent once, not repeated.
    assert len(radio.sent) == 1


async def test_a_read_only_write_keeps_the_step_message(
    radio, connected_coordinator
) -> None:
    coord = connected_coordinator
    device = coord.devices["DEV1"] = EnOceanDevice(
        "DEV1", "Device", [{"eep": "D2-01-01"}]
    )
    device.get_or_create_channel()
    radio.response = _rejection(3804)

    with pytest.raises(HomeAssistantError) as raised:
        await coord.async_set_device_option("DEV1", "ledColor", "green")

    assert raised.value.translation_key == "parameter_write_failed"
    assert raised.value.translation_placeholders == {
        "device_id": "DEV1",
        "reason": "ledColor: status 400: rejected",
    }
    assert isinstance(raised.value.__cause__, HomeAssistantError)
    assert raised.value.__cause__.translation_key == "gateway_error_read_only"
    # No read-back, no repeat.
    assert [method for method, _, _ in radio.sent] == ["PUT"]
