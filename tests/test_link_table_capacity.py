"""Link table capacity: ``maxSize`` and ``currentLength``, read on request.

``GET /devices/{id}/linkTablesMetadata`` (gateway REST API 1.0, section 5.5)
describes the link tables of a device. The integration reads it only when the
action is called and shows the size and the number of used entries next to
*Wall switch links*. The REST API documents the endpoint for gateway firmware
2.1.002 and newer, so older or unknown firmware is refused before any request.
Writing link tables stays out of scope.
"""

from __future__ import annotations

from copy import deepcopy
from typing import Any

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

from custom_components.opus_greennet import protocol
from custom_components.opus_greennet.api import RECOM_TIMEOUT
from custom_components.opus_greennet.const import DOMAIN
from custom_components.opus_greennet.diagnostics import (
    async_get_config_entry_diagnostics,
)
from custom_components.opus_greennet.sensor import OpusGreenNetWallSwitchLinksSensor
from tests.fake_gateway import FakeGateway, device_object
from tests.test_service_actions import DEVICE_ID, _setup_entry

SERVICE = "get_device_link_table_capacity"
METADATA_PATH = f"/devices/{DEVICE_ID}/linkTablesMetadata"

# The example answer of the REST documentation, section 5.5 (lists shortened).
DOCUMENTED_ANSWER: dict[str, Any] = {
    "header": {
        "httpStatus": 200,
        "content": "linkTablesMetadata",
        "gateway": "GATEWAY v2.1.002",
    },
    "linkTablesMetadata": {
        "inbound": {
            "remoteTeachSupported": True,
            "linkTableSupported": True,
            "currentLength": 2,
            "maxSize": 24,
            "parameters": [],
            "supportedEeps": ["F6-02-01", "A5-02-05"],
        },
        "outbound": {
            "remoteTeachSupported": False,
            "linkTableSupported": False,
            "currentLength": 0,
            "maxSize": 0,
        },
    },
}
READ = {
    "inbound": {"maxSize": 24, "currentLength": 2},
    "outbound": {"maxSize": 0, "currentLength": 0},
}


@pytest.fixture
def metadata_gateway(gateway: FakeGateway) -> FakeGateway:
    """Serve one linked switch and the documented example answer."""
    gateway.devices = [
        device_object(
            DEVICE_ID,
            "D2-01-01",
            states=[{"key": "switch", "value": "off"}],
            linkTables={"inbound": [{"deviceId": "WALL1", "eep": "F6-02-01"}]},
        )
    ]
    gateway.responses[METADATA_PATH] = deepcopy(DOCUMENTED_ANSWER)
    gateway.system_info = {"version": "GATEWAY v2.1.002"}
    return gateway


async def _read(hass: HomeAssistant, device_id: str = DEVICE_ID) -> Any:
    return await hass.services.async_call(
        DOMAIN,
        SERVICE,
        {"device_id": device_id},
        blocking=True,
        return_response=True,
    )


async def test_capacity_is_read_on_request_only_and_shown_next_to_the_links(
    hass: HomeAssistant, metadata_gateway: FakeGateway
) -> None:
    entry = await _setup_entry(hass, metadata_gateway)
    coordinator = entry.runtime_data.coordinator
    device = coordinator.devices[DEVICE_ID]
    sensor = OpusGreenNetWallSwitchLinksSensor(
        coordinator, metadata_gateway.eurid, "gw", device
    )
    assert metadata_gateway.requests_to("GET", METADATA_PATH) == []
    assert sensor.extra_state_attributes is None
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    assert diagnostics["devices"][0]["link_table_capacity"] is None

    assert await _read(hass) == {"linkTablesMetadata": READ}

    assert metadata_gateway.requests_to("GET", METADATA_PATH) == [None]
    assert not [
        method
        for method, path, _ in metadata_gateway.requests
        if method != "GET" and "linkTables" in path
    ]
    attributes = sensor.extra_state_attributes
    assert attributes is not None
    assert attributes.pop("capacity_read_at") is not None
    assert attributes == {
        "inbound_max_size": 24,
        "inbound_current_length": 2,
        "outbound_max_size": 0,
        "outbound_current_length": 0,
    }
    # The number of links still comes from the device list alone.
    assert sensor.native_value == 1
    assert sensor.unique_id == (
        f"{metadata_gateway.eurid}_{DEVICE_ID}_wall_switch_links"
    )
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    assert (
        diagnostics["devices"][0]["link_table_capacity"].items() >= attributes.items()
    )


async def test_the_read_is_queued_like_a_radio_request(
    hass: HomeAssistant,
    metadata_gateway: FakeGateway,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Whether the gateway asks the device is not documented: assume it does."""
    entry = await _setup_entry(hass, metadata_gateway)
    coordinator = entry.runtime_data.coordinator
    timeouts: list[float | None] = []
    original = coordinator.client.async_get

    async def recording_get(path: str, **kwargs: Any) -> Any:
        if path == METADATA_PATH:
            timeouts.append(kwargs.get("timeout"))
        return await original(path, **kwargs)

    monkeypatch.setattr(coordinator.client, "async_get", recording_get)
    await _read(hass)
    assert timeouts == [RECOM_TIMEOUT]
    assert [item["request"] for item in coordinator.radio_journal()] == [
        "link_table_capacity_read"
    ]


async def test_a_failed_or_empty_read_keeps_the_known_values(
    hass: HomeAssistant, metadata_gateway: FakeGateway
) -> None:
    entry = await _setup_entry(hass, metadata_gateway)
    device = entry.runtime_data.coordinator.devices[DEVICE_ID]
    await _read(hass)
    known = device.link_table_capacity
    assert known is not None

    metadata_gateway.responses[METADATA_PATH] = {"header": {"httpStatus": 200}}
    assert await _read(hass) == {"linkTablesMetadata": {}}
    assert device.link_table_capacity is known

    metadata_gateway.status[METADATA_PATH] = 504
    with pytest.raises(HomeAssistantError):
        await _read(hass)
    assert device.link_table_capacity is known
    # One request per call, a failed one is never repeated.
    assert len(metadata_gateway.requests_to("GET", METADATA_PATH)) == 3

    # A field the gateway leaves out keeps its earlier value.
    del metadata_gateway.status[METADATA_PATH]
    metadata_gateway.responses[METADATA_PATH] = {
        "header": {"httpStatus": 200},
        "linkTablesMetadata": {"inbound": {"currentLength": 3}},
    }
    await _read(hass)
    updated = device.link_table_capacity
    assert updated is not None
    assert (updated.inbound_max_size, updated.inbound_current_length) == (24, 3)
    assert updated.outbound_max_size == 0


async def test_an_unknown_device_is_refused_without_a_request(
    hass: HomeAssistant, metadata_gateway: FakeGateway
) -> None:
    await _setup_entry(hass, metadata_gateway)
    with pytest.raises(ServiceValidationError) as error:
        await _read(hass, "DEADBEEF")
    assert error.value.translation_key == "device_not_found"
    assert not [p for _, p, _ in metadata_gateway.requests if "DEADBEEF" in p]


@pytest.mark.parametrize(
    "version",
    ["OPUS-IQ-DOT v1.21.30_2025-07-31T10:52:05Z", "GATEWAY v2.1.001", "GATEWAY"],
)
async def test_older_or_unknown_firmware_is_refused_without_a_request(
    hass: HomeAssistant, metadata_gateway: FakeGateway, version: str
) -> None:
    metadata_gateway.system_info = {"version": version}
    await _setup_entry(hass, metadata_gateway)
    with pytest.raises(ServiceValidationError) as error:
        await _read(hass)
    assert error.value.translation_key == "link_table_capacity_not_supported"
    assert metadata_gateway.requests_to("GET", METADATA_PATH) == []


@pytest.mark.parametrize(
    ("version", "supported"),
    [
        ("GATEWAY v2.1.002", True),
        ("2.1.10", True),
        ("GATEWAY v3.0.0", True),
        ("GATEWAY v2.1.001", False),
        ("OPUS-IQ-DOT v1.21.34", False),
        ("2.1", False),
        (f"GATEWAY v{'9' * 5000}.1.2", False),
        ("", False),
        (None, False),
        (2, False),
    ],
)
def test_supported_firmware_starts_at_2_1_002(version: object, supported: bool) -> None:
    assert protocol.link_table_capacity_supported(version) is supported


@pytest.mark.parametrize(
    "block",
    [
        None,
        [],
        "x",
        {},
        {"inbound": None, "outbound": "x"},
        {"inbound": {"maxSize": True, "currentLength": -1}},
        {"inbound": {"maxSize": "24", "currentLength": 2.0}},
        # Home Assistant cannot serialize integers beyond 64 bits.
        {"inbound": {"maxSize": 2**64, "currentLength": 0x10000}},
    ],
)
def test_unusable_values_are_left_out(block: Any) -> None:
    assert protocol.link_table_capacity({"linkTablesMetadata": block}) == {}
