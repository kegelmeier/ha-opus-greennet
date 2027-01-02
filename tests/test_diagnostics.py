"""Tests for downloadable integration diagnostics."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.redact import REDACTED

from custom_components.opus_greennet.diagnostics import (
    _redact_diagnostics,
    async_get_config_entry_diagnostics,
)
from custom_components.opus_greennet.enocean_device import (
    EnOceanChannel,
    EnOceanDevice,
)
from tests.diagnostics_doubles import diagnostics_coordinator, diagnostics_hass
from tests.fake_gateway import FakeGateway, device_object
from tests.ha_helpers import setup_bridge, wait_until


@pytest.mark.asyncio
async def test_diagnostics_are_complete_and_redacted() -> None:
    coordinator = MagicMock()
    coordinator.eag_id = "AABB0011"
    coordinator.gateway_info = {"serial_number": "secret-serial", "model": "EAG"}
    coordinator.gateway_uptime = "12 days"
    coordinator.available = True
    device = EnOceanDevice(
        device_id="DEV1",
        friendly_id="Bedroom",
        eeps=[{"eep": "D2-01-11"}],
        last_command_error="selector missing",
    )
    device.channels[1] = EnOceanChannel(channel_id=1, is_on=True)
    coordinator.devices = {"DEV1": device}
    entry = SimpleNamespace(
        entry_id="entry-id",
        title="My bridge",
        data={
            "eag_id": "AABB0011",
            "host": "192.168.2.10",
            "port": 8080,
            "username": "admin",
            "password": "AABB0011",
        },
        runtime_data=SimpleNamespace(coordinator=coordinator),
    )

    result = await async_get_config_entry_diagnostics(diagnostics_hass(), entry)

    assert result["entry"]["data"] == {
        "eag_id": REDACTED,
        "host": REDACTED,
        "port": 8080,
        "username": REDACTED,
        "password": REDACTED,
    }
    assert result["gateway"]["eag_id"] == REDACTED
    assert result["gateway"]["info"]["serial_number"] == REDACTED
    assert result["devices"][0]["device_id"] == REDACTED
    assert result["devices"][0]["friendly_id"] == REDACTED
    assert result["devices"][0]["last_command_error"] == "selector missing"
    assert result["devices"][0]["channels"][1]["is_on"] is True


@pytest.mark.asyncio
async def test_diagnostics_redact_identifiers_inside_titles_and_raw_errors() -> None:
    """A public diagnostic download must not reveal the default gateway password."""
    gateway_id = "AABB0011"
    device_id = "AABB1122"
    device = EnOceanDevice(
        device_id=device_id,
        friendly_id="Private bedroom",
        last_command_error=json.dumps(
            {
                "message": f"Device {device_id.lower()} failed on {gateway_id}",
                "request": {"accessToken": "private-token", "password": "private-pass"},
            }
        ),
    )
    coordinator = diagnostics_coordinator(
        eag_id=gateway_id,
        available=True,
        devices={device_id: device},
        gateway_info={
            "serialNumber": "private-serial",
            "network": {"ipAddress": "192.168.2.12", "macAddress": "AA:BB:CC:DD:EE:FF"},
            "message": "private-serial at 192.168.2.12",
            "model": "GreenNet",
        },
        gateway_uptime="12 days",
    )
    entry = SimpleNamespace(
        entry_id="entry-id",
        title=f"Opus GreenNet ({gateway_id})",
        data={"eag_id": gateway_id},
        runtime_data=SimpleNamespace(coordinator=coordinator),
    )

    result = await async_get_config_entry_diagnostics(diagnostics_hass(), entry)
    serialized = json.dumps(result).casefold()
    for value in (
        gateway_id,
        device_id,
        "Private bedroom",
        "private-serial",
        "192.168.2.12",
        "AA:BB:CC:DD:EE:FF",
        "private-token",
        "private-pass",
    ):
        assert value.casefold() not in serialized
    assert result["entry"]["title"] == REDACTED
    assert result["gateway"]["info"]["model"] == "GreenNet"
    assert result["gateway"]["uptime"] == "12 days"


@pytest.mark.parametrize("friendly_name", ["Power", "Channels"])
async def test_friendly_names_do_not_rename_diagnostic_schema_fields(friendly_name):
    device = EnOceanDevice(
        device_id="AABB1122",
        friendly_id=friendly_name,
        last_command_error=f"{friendly_name} (aabb1122) on gateway AABB0011",
    )
    device.channels[0] = EnOceanChannel(channel_id=0, power=12.5, power_state="active")
    coordinator = diagnostics_coordinator(
        eag_id="AABB0011",
        available=True,
        devices={device.device_id: device},
        gateway_info={"AABB1122": {"power": 12.5}},
        gateway_uptime="12 days",
    )
    entry = SimpleNamespace(
        entry_id="entry-id",
        title="Bridge",
        data={"eag_id": "AABB0011"},
        runtime_data=SimpleNamespace(coordinator=coordinator),
    )

    result = await async_get_config_entry_diagnostics(diagnostics_hass(), entry)

    diagnostic_device = result["devices"][0]
    assert diagnostic_device["friendly_id"] == REDACTED
    assert diagnostic_device["device_id"] == REDACTED
    assert diagnostic_device["channels"][0]["power"] == 12.5
    assert diagnostic_device["channels"][0]["power_state"] == "active"
    assert diagnostic_device["last_command_error"] == (
        f"{REDACTED} ({REDACTED}) on gateway {REDACTED}"
    )
    assert result["gateway"]["info"] == {REDACTED: REDACTED}


SYSTEM_INFO = {
    "version": "OPUS-GW 2.4.1",
    "homekitPin": "246-80-135",
    "serialNumber": "SN-7731-PRIVATE",
    "baseId": "FF9A1280",
    "network": {"ipAddress": "192.168.2.12", "macAddress": "AA:BB:CC:DD:EE:FF"},
    "status": "paired with HomeKit using 246-80-135",
}


async def test_rest_entry_and_gateway_system_info_are_redacted(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    """Diagnostics of a live REST entry hide credentials and gateway secrets."""
    gateway.password = "s3cr3t-Passw0rd"
    gateway.system_info = SYSTEM_INFO
    gateway.devices = [
        device_object(
            "AABB1122",
            "D2-01-00",
            friendly_id="Private bedroom",
            states=[{"key": "switch", "value": "on"}],
            dbm=-61,
        )
    ]
    entry = await setup_bridge(hass, gateway)

    result = await async_get_config_entry_diagnostics(hass, entry)

    assert result["entry"]["data"] == {
        "eag_id": REDACTED,
        "host": REDACTED,
        "port": gateway.port,
        "username": REDACTED,
        "password": REDACTED,
    }
    info = result["gateway"]["info"]
    assert info == {
        "version": "OPUS-GW 2.4.1",
        "eurid": REDACTED,
        "homekitPin": REDACTED,
        "homekitQR": REDACTED,
        "serialNumber": REDACTED,
        "baseId": REDACTED,
        "network": REDACTED,
        "status": REDACTED,
    }
    assert result["gateway"]["available"] is True
    assert result["gateway"]["uptime"] == "3600"
    device = result["devices"][0]
    assert device["device_id"] == REDACTED
    assert device["friendly_id"] == REDACTED
    assert device["dbm"] == -61
    assert device["channels"][0]["is_on"] is True

    serialized = json.dumps(result).casefold()
    for secret in (
        gateway.eurid,
        gateway.host,
        gateway.password,
        "AABB1122",
        "Private bedroom",
        "246-80-135",
        "SN-7731-PRIVATE",
        "FF9A1280",
        "192.168.2.12",
        "AA:BB:CC:DD:EE:FF",
    ):
        assert secret.casefold() not in serialized


async def test_rest_diagnostics_redact_gateway_errors_and_report_outage(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    """A rejected command keeps the gateway reason, without identifiers."""
    gateway.system_info = {"baseId": "FF9A1280"}
    gateway.devices = [device_object("AABB1122", "D2-01-00")]
    entry = await setup_bridge(hass, gateway)
    coordinator = entry.runtime_data.coordinator
    gateway.responses["/devices/AABB1122/state"] = {
        "header": {
            "httpStatus": 409,
            "message": "AABB1122 busy, base FF9A1280 on AABB0011",
        }
    }
    with pytest.raises(HomeAssistantError):
        await coordinator.async_turn_on("AABB1122")

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(
            "custom_components.opus_greennet.coordinator.STREAM_BACKOFF_MAX",
            0.02,
        )
        await gateway.stop()
        await wait_until(lambda: not coordinator.available)

    result = await async_get_config_entry_diagnostics(hass, entry)
    assert result["gateway"]["available"] is False
    assert result["devices"][0]["last_command_error"] == (
        f"status 409: {REDACTED} busy, base {REDACTED} on <gateway-id>"
    )


async def test_only_known_fields_of_the_gateway_show_their_value(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    """A later firmware can add a field whose name tells nothing."""
    gateway.system_info = {
        "version": "OPUS-GW 2.4.1",
        "averageDbm": -61,
        "processes": [
            {"featureId": "homekit", "state": "running", "owner": "hidden-1"},
            "hidden-2",
        ],
        "supportedHardware": {"hardwareId": "TCM515", "status": {"at": "hidden-3"}},
        "gatewayAddress": "hidden-4",
        "ssid": "hidden-5",
        "pin": 4711001,
        "contact": ["hidden-6@example.org"],
        "location": None,
    }
    gateway.devices = [
        device_object(
            "AABB1122",
            "D2-01-00",
            eeps=[{"eep": "D2-01-00", "version": 1, "room": "hidden-7"}],
            linkTables={
                "inbound": [
                    {
                        "deviceId": "WALL1",
                        "eep": "F6-02-01",
                        "parameters": [
                            {"key": "rocker", "value": "A0AI"},
                            {"key": "label", "value": "hidden-8"},
                        ],
                    }
                ],
                "outbound": [],
            },
        )
    ]
    entry = await setup_bridge(hass, gateway)
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, "note": "hidden-9"}
    )

    result = await async_get_config_entry_diagnostics(hass, entry)

    text = json.dumps(result)
    assert "hidden-" not in text
    assert "4711001" not in text
    info = result["gateway"]["info"]
    assert info["version"] == "OPUS-GW 2.4.1"
    assert info["averageDbm"] == -61
    assert info["processes"] == [
        {"featureId": "homekit", "state": "running", "owner": REDACTED},
        REDACTED,
    ]
    assert info["supportedHardware"] == {"hardwareId": "TCM515", "status": REDACTED}
    assert info["ssid"] == info["pin"] == info["contact"] == REDACTED
    (device,) = result["devices"]
    assert device["eeps"] == [{"eep": "D2-01-00", "version": 1, "room": REDACTED}]
    (link,) = device["link_tables"]["inbound"]
    assert link["parameters"] == {"rocker": "A0AI", "label": REDACTED}
    assert result["entry"]["data"]["note"] == REDACTED


def test_the_certificate_fingerprint_of_a_new_generation_entry_is_redacted() -> None:
    """The remembered certificate identifies the gateway; it is not shared."""
    fingerprint = "ab12" * 16
    data = {
        "entry": {
            "data": {
                "host": "192.0.2.12",
                "port": 443,
                "generation": "webui2026",
                "certificate_fingerprint": fingerprint,
                "password": "s3cr3t-Passw0rd",
            }
        },
        "gateway": {"error": f"certificate {fingerprint.upper()} was rejected"},
    }

    result = _redact_diagnostics(data, set())

    section = result["entry"]
    assert isinstance(section, dict)
    entry = section["data"]
    assert entry["certificate_fingerprint"] == REDACTED
    assert entry["generation"] == "webui2026"
    assert entry["port"] == 443
    assert fingerprint not in json.dumps(result).casefold()


def test_keys_that_name_a_secret_are_redacted_whatever_surrounds_them() -> None:
    """Gateway documents may grow fields; a secret must not need its exact key."""
    secrets = {
        "wifiPassword": "wifi-one",
        "mqtt_secret": "mqtt-two",
        "wpaPsk": "psk-three",
        "authToken": "token-four",
        "Admin-Passwd": "passwd-five",
        "cloudCredentials": {"user": "u", "pass": "credential-six"},
        "privateKey": "pem-seven",
        "wlanPassphrase": "phrase-eight",
        "serviceApiKey": "api-nine",
    }
    kept = {
        "version": "OPUS-GW 2.4.1",
        "functions": [{"key": "switch", "value": "on"}],
        "keyOverrides": [],
        "frequency": 868,
    }
    data = {"gateway": {"info": {**secrets, **kept}}}

    result = _redact_diagnostics(data, set())

    info = result["gateway"]["info"]  # type: ignore[index]
    for key in secrets:
        assert info[key] == REDACTED, key
    for key, value in kept.items():
        assert info[key] == value, key
    text = json.dumps(result)
    for value in ("wifi-one", "mqtt-two", "psk-three", "token-four", "credential-six"):
        assert value not in text
