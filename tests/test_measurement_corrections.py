"""Measurement corrections: the read-only action for ``keyOverrides``.

``GET /devices/{id}/keyOverrides`` (gateway REST API 1.0, section 5.5) lists a
factor, an offset, the decimal places and the unit for every measurement of a
device that can be corrected. The integration reads the list only when the
action is called and passes on these four documented fields. The REST API
documents the endpoint for gateway firmware 2.1.002 and newer; firmware 1.21.30
answers HTTP 400 with code 2000 (unknown path, read on 2026-12-17), so older or
unknown firmware is refused before any request. Writing is not offered: ``PUT``
replaces the whole list.
"""

from __future__ import annotations

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError

from custom_components.opus_greennet import protocol
from custom_components.opus_greennet.const import DOMAIN
from tests.fake_gateway import FakeGateway, device_object
from tests.test_service_actions import DEVICE_ID, _setup_entry

SERVICE = "get_device_measurement_corrections"
KEY_OVERRIDES_PATH = f"/devices/{DEVICE_ID}/keyOverrides"

# The example answer of the REST documentation, section 5.5.
DOCUMENTED_ANSWER = {
    "header": {
        "httpStatus": 200,
        "content": "keyOverrides",
        "gateway": "GATEWAY v2.1.002",
    },
    "keyOverrides": {
        "humidity": {"factor": 1.2, "offset": 0.0, "decimalPlaces": 2, "unit": "%"},
        "temperature": {
            "factor": 1.0,
            "offset": 0.0,
            "decimalPlaces": 2,
            "unit": "°C",
        },
    },
}


@pytest.fixture
def answering_gateway(gateway: FakeGateway) -> FakeGateway:
    """Serve one switch and the documented example answer."""
    gateway.devices = [
        device_object(DEVICE_ID, "D2-01-00", states=[{"key": "switch", "value": "off"}])
    ]
    gateway.responses[KEY_OVERRIDES_PATH] = DOCUMENTED_ANSWER
    gateway.system_info = {"version": "OPUS-GW 2.1.002"}
    return gateway


async def test_action_reads_the_corrections_on_request_only(
    hass: HomeAssistant, answering_gateway: FakeGateway
) -> None:
    await _setup_entry(hass, answering_gateway)
    assert answering_gateway.requests_to("GET", KEY_OVERRIDES_PATH) == []

    response = await hass.services.async_call(
        DOMAIN,
        SERVICE,
        {"device_id": DEVICE_ID},
        blocking=True,
        return_response=True,
    )

    assert response == {"keyOverrides": DOCUMENTED_ANSWER["keyOverrides"]}
    assert answering_gateway.requests_to("GET", KEY_OVERRIDES_PATH) == [None]
    assert answering_gateway.requests_to("PUT", KEY_OVERRIDES_PATH) == []


async def test_action_refuses_an_unknown_device_without_a_request(
    hass: HomeAssistant, answering_gateway: FakeGateway
) -> None:
    await _setup_entry(hass, answering_gateway)
    with pytest.raises(ServiceValidationError) as error:
        await hass.services.async_call(
            DOMAIN,
            SERVICE,
            {"device_id": "DEADBEEF"},
            blocking=True,
            return_response=True,
        )
    assert error.value.translation_key == "device_not_found"
    assert answering_gateway.requests_to("GET", "/devices/DEADBEEF/keyOverrides") == []


@pytest.mark.parametrize(
    "version",
    [
        "OPUS-IQ-DOT v1.21.30_2025-07-31T10:52:05Z",
        "OPUS-GW 2.1.001",
        "OPUS-GW test",
        "OPUS-GW v1.21.34",
    ],
)
async def test_older_or_unknown_firmware_is_refused_without_a_request(
    hass: HomeAssistant, answering_gateway: FakeGateway, version: str
) -> None:
    answering_gateway.system_info = {"version": version, "apiVersion": "2.6.9.0"}
    await _setup_entry(hass, answering_gateway)
    with pytest.raises(ServiceValidationError) as error:
        await hass.services.async_call(
            DOMAIN,
            SERVICE,
            {"device_id": DEVICE_ID},
            blocking=True,
            return_response=True,
        )
    assert error.value.translation_key == "key_overrides_not_supported"
    assert answering_gateway.requests_to("GET", KEY_OVERRIDES_PATH) == []


@pytest.mark.parametrize(
    ("version", "supported"),
    [
        ("GATEWAY v2.1.002", True),
        ("OPUS-GW v2.1.002_2026-12-17T02:00:19Z", True),
        ("OPUS-GW 2.1.002", True),
        ("2.1.10", True),
        ("OPUS-GW 2.2.0_2026-12-01", True),
        ("OPUS-GW 3.0.0", True),
        ("OPUS-GW 2.1.001", False),
        ("OPUS-IQ-DOT v1.21.30_2025-07-31T10:52:05Z", False),
        ("OPUS-IQ-DOT v1.21.34", False),
        (f"GATEWAY v{'9' * 5000}.1.2", False),
        ("2.1", False),
        ("OPUS-GW", False),
        ("", False),
        (None, False),
        (2, False),
    ],
)
def test_supported_firmware_starts_at_2_1_002(version: object, supported: bool) -> None:
    assert protocol.key_overrides_supported(version) is supported


def test_only_documented_fields_with_valid_values_are_kept() -> None:
    document = {
        "keyOverrides": {
            "temperature": {
                "factor": 1,
                "offset": -0.5,
                "decimalPlaces": 1,
                "unit": "°C",
                "comment": "ignore me",
            },
            "humidity": {
                "factor": True,
                "offset": float("nan"),
                "decimalPlaces": 1.5,
                "unit": 3,
            },
            "illumination": {"offset": 10, "decimalPlaces": -1},
            "": {"factor": 2.0},
            "voltage": "not an object",
        }
    }

    assert protocol.key_overrides(document) == {
        "temperature": {
            "factor": 1,
            "offset": -0.5,
            "decimalPlaces": 1,
            "unit": "°C",
        },
        "humidity": {},
        "illumination": {"offset": 10},
    }


@pytest.mark.parametrize(
    "document",
    [{}, {"keyOverrides": None}, {"keyOverrides": []}, {"keyOverrides": "x"}],
)
def test_a_missing_or_unusable_block_reads_as_no_corrections(document: dict) -> None:
    assert protocol.key_overrides(document) == {}
