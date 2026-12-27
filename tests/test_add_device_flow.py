"""Add a device to the gateway by its IoT label (REST API 5.4).

``POST /api/core/devices`` with ``{"device": {"iotLabel", "friendlyId"}}``
creates the device from the label. The step is a config subentry flow of a
WebUI 2026 gateway behind the write access opt-in: the label is typed into a
form and never stored, logged or passed through a service call. The request is
sent at most once; documented error codes become form errors.
"""

from __future__ import annotations

import logging
from typing import Any

import pytest
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

from custom_components.opus_greennet.api import (
    GENERATION_WEBUI_2026,
    OpusPermissionError,
    OpusTokenExpiredError,
)
from custom_components.opus_greennet.config_flow import OpusGreenNetConfigFlow
from custom_components.opus_greennet.const import (
    CONF_ALLOW_SETTING_WRITES,
    CONF_GENERATION,
)
from tests.fake_gateway import FakeGateway, device_object
from tests.ha_helpers import setup_bridge

# A made-up label: device ID, product ID, remote management code, name proposal.
LABEL = "30S0581ABCD+1P000B0001+11Z1234ABCD+20ZKitchen"
KNOWN_ID = "0581ABCD"


async def _webui_entry(hass: HomeAssistant, gateway: FakeGateway) -> ConfigEntry:
    """Return a loaded entry that is marked as a WebUI 2026 gateway."""
    entry = await setup_bridge(hass, gateway)
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_GENERATION: GENERATION_WEBUI_2026}
    )
    return entry


async def _start(hass: HomeAssistant, entry: ConfigEntry) -> dict[str, Any]:
    return await hass.config_entries.subentries.async_init(
        (entry.entry_id, "device"), context={"source": "user"}
    )


async def _submit(
    hass: HomeAssistant, entry: ConfigEntry, label: str, name: str
) -> dict[str, Any]:
    flow = await _start(hass, entry)
    assert flow["type"] is FlowResultType.FORM
    return await hass.config_entries.subentries.async_configure(
        flow["flow_id"], {"iot_label": label, "friendly_id": name}
    )


def _posts(gateway: FakeGateway) -> list[Any]:
    return gateway.requests_to("POST", "/devices")


def _reject(gateway: FakeGateway, code: int, http_status: int = 400) -> None:
    # The gateway text repeats the label: it must not reach a log or a message.
    gateway.responses["POST /devices"] = {
        "header": {"httpStatus": http_status, "code": code, "message": LABEL}
    }
    gateway.http_status["POST /devices"] = http_status


async def test_only_a_webui_2026_gateway_offers_the_step(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    entry = await setup_bridge(hass, gateway)
    assert OpusGreenNetConfigFlow.async_get_supported_subentry_types(entry) == {}

    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_GENERATION: GENERATION_WEBUI_2026}
    )
    assert set(OpusGreenNetConfigFlow.async_get_supported_subentry_types(entry)) == {
        "device"
    }


async def test_the_device_is_created_from_label_and_name(
    hass: HomeAssistant, gateway: FakeGateway, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    entry = await _webui_entry(hass, gateway)

    result = await _submit(hass, entry, f"  {LABEL} ", "Kitchen_Light-1")

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "device_added"
    assert _posts(gateway) == [
        {"device": {"iotLabel": LABEL, "friendlyId": "Kitchen_Light-1"}}
    ]
    # Nothing is stored: no subentry, no option, no entry data.
    assert not entry.subentries
    assert LABEL not in str(entry.data) and LABEL not in str(entry.options)
    assert "1234ABCD" not in caplog.text


async def test_write_access_off_refuses_before_the_form(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    entry = await _webui_entry(hass, gateway)
    hass.config_entries.async_update_entry(
        entry, options={CONF_ALLOW_SETTING_WRITES: False}
    )

    result = await _start(hass, entry)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "write_access_disabled"
    assert _posts(gateway) == []


async def test_write_access_switched_off_while_the_form_is_open(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    entry = await _webui_entry(hass, gateway)
    flow = await _start(hass, entry)
    hass.config_entries.async_update_entry(
        entry, options={CONF_ALLOW_SETTING_WRITES: False}
    )

    result = await hass.config_entries.subentries.async_configure(
        flow["flow_id"], {"iot_label": LABEL, "friendly_id": "kitchen"}
    )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "write_access_disabled"
    assert _posts(gateway) == []


async def test_an_unloaded_entry_refuses(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    entry = await _webui_entry(hass, gateway)
    await hass.config_entries.async_unload(entry.entry_id)

    result = await _start(hass, entry)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "entry_not_loaded"
    assert _posts(gateway) == []


@pytest.mark.parametrize(
    "name",
    ["", "Küche", "kitchen light", "a" * 61, "kitchen/1", "kitchen.1"],
)
async def test_an_invalid_name_is_refused_before_sending(
    hass: HomeAssistant, gateway: FakeGateway, name: str
) -> None:
    entry = await _webui_entry(hass, gateway)

    result = await _submit(hass, entry, LABEL, name)

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"friendly_id": "invalid_friendly_id"}
    assert _posts(gateway) == []


async def test_the_longest_valid_name_is_sent(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    entry = await _webui_entry(hass, gateway)

    result = await _submit(hass, entry, LABEL, "a" * 60)

    assert result["reason"] == "device_added"
    assert len(_posts(gateway)) == 1


@pytest.mark.parametrize("label", ["", "   ", "30S0581ABCD\n+1P1", "x" * 513])
async def test_an_unusable_label_is_refused_before_sending(
    hass: HomeAssistant, gateway: FakeGateway, label: str
) -> None:
    entry = await _webui_entry(hass, gateway)

    result = await _submit(hass, entry, label, "kitchen")

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"iot_label": "invalid_iot_label"}
    assert _posts(gateway) == []


async def test_a_label_of_a_known_device_is_not_sent(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    """The gateway would change the existing device (5.4), not add one."""
    gateway.devices = [device_object(KNOWN_ID, "D2-01-01")]
    entry = await _webui_entry(hass, gateway)

    result = await _submit(hass, entry, LABEL.lower(), "kitchen")

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"iot_label": "device_already_known"}
    assert _posts(gateway) == []


@pytest.mark.parametrize(
    ("code", "field", "error"),
    [
        (3200, "iot_label", "iot_label_unreadable"),
        (3201, "iot_label", "iot_label_no_device_id"),
        (3202, "iot_label", "iot_label_no_product_id"),
        (3807, "iot_label", "unknown_product"),
        (3102, "friendly_id", "friendly_id_taken"),
    ],
)
async def test_documented_error_codes_become_form_errors(
    hass: HomeAssistant,
    gateway: FakeGateway,
    caplog: pytest.LogCaptureFixture,
    code: int,
    field: str,
    error: str,
) -> None:
    caplog.set_level(logging.DEBUG)
    entry = await _webui_entry(hass, gateway)
    _reject(gateway, code)

    result = await _submit(hass, entry, LABEL, "kitchen")

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {field: error}
    assert len(_posts(gateway)) == 1
    assert LABEL not in str(result) and LABEL not in caplog.text


async def test_another_rejection_names_status_and_code_only(
    hass: HomeAssistant, gateway: FakeGateway, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    entry = await _webui_entry(hass, gateway)
    _reject(gateway, 2005)

    result = await _submit(hass, entry, LABEL, "kitchen")

    assert result["errors"] == {"base": "add_device_rejected"}
    assert result["description_placeholders"] == {"status": "400", "code": "2005"}
    assert len(_posts(gateway)) == 1
    assert LABEL not in str(result) and LABEL not in caplog.text


async def test_a_rejection_without_code_still_names_the_status(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    entry = await _webui_entry(hass, gateway)
    gateway.status["POST /devices"] = 500

    result = await _submit(hass, entry, LABEL, "kitchen")

    assert result["errors"] == {"base": "add_device_rejected"}
    assert result["description_placeholders"] == {"status": "500", "code": "-"}


async def test_a_lost_answer_is_not_sent_again(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    """The gateway may have created the device: the user checks, nothing repeats."""
    entry = await _webui_entry(hass, gateway)
    gateway.drop_connection.add("POST /devices")

    result = await _submit(hass, entry, LABEL, "kitchen")

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "add_device_result_unknown"}
    assert len(_posts(gateway)) == 1


async def test_rejected_credentials_end_the_step(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    entry = await _webui_entry(hass, gateway)
    flow = await _start(hass, entry)
    gateway.accept_auth = False

    result = await hass.config_entries.subentries.async_configure(
        flow["flow_id"], {"iot_label": LABEL, "friendly_id": "kitchen"}
    )

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "invalid_auth"}
    assert not _posts(gateway)


@pytest.mark.parametrize(
    "label",
    [
        "1P000B0001",
        "30S+1P000B0001",
        "30SFFFF0581ABCD+1P1",
        "30S0581ABCD+30S0581ABCE+1P1",
    ],
)
async def test_ambiguous_or_missing_device_id_stops_creation(
    hass: HomeAssistant, gateway: FakeGateway, label: str
) -> None:
    """Only send labels that can be checked against the inventory."""
    gateway.devices = [device_object(KNOWN_ID, "D2-01-01")]
    entry = await _webui_entry(hass, gateway)

    result = await _submit(hass, entry, label, "kitchen")

    assert result["errors"] == {"iot_label": "iot_label_no_device_id"}
    assert not _posts(gateway)


async def test_an_expired_token_asks_to_try_again(
    hass: HomeAssistant, gateway: FakeGateway, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A 401 with a token means the gateway did not take the request."""
    entry = await _webui_entry(hass, gateway)
    client = entry.runtime_data.coordinator.client
    calls: list[Any] = []

    async def expired(path: str, body: Any, **_: Any) -> Any:
        calls.append(body)
        raise OpusTokenExpiredError("The access token was rejected (status 401)")

    monkeypatch.setattr(client, "async_post", expired)

    result = await _submit(hass, entry, LABEL, "kitchen")

    assert result["errors"] == {"base": "login_expired"}
    assert len(calls) == 1


async def test_the_coordinator_refuses_without_write_access(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    entry = await _webui_entry(hass, gateway)
    hass.config_entries.async_update_entry(
        entry, options={CONF_ALLOW_SETTING_WRITES: False}
    )

    with pytest.raises(ServiceValidationError) as raised:
        await entry.runtime_data.coordinator.async_add_device(
            LABEL, "kitchen", KNOWN_ID
        )

    assert raised.value.translation_key == "write_access_disabled"
    assert LABEL not in str(raised.value.translation_placeholders)
    assert _posts(gateway) == []


@pytest.mark.parametrize(
    "answer", ["not json", {"device": {"deviceId": "0581ABCD"}}, {"header": {}}]
)
async def test_an_unreadable_acceptance_is_an_unknown_result(
    hass: HomeAssistant, gateway: FakeGateway, answer: Any
) -> None:
    """HTTP 2xx without a readable status: the device may exist, nothing repeats."""
    entry = await _webui_entry(hass, gateway)
    gateway.responses["POST /devices"] = answer

    result = await _submit(hass, entry, LABEL, "kitchen")

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "add_device_result_unknown"}
    assert len(_posts(gateway)) == 1


@pytest.mark.parametrize(("padding", "operable"), [("0000", True), ("", False)])
async def test_gateway_inventory_includes_new_and_pending_devices(
    hass, gateway, padding, operable
):
    entry = await _webui_entry(hass, gateway)
    # The stream has not yet reported this device to Home Assistant.
    gateway.devices = [device_object("fefca41c", "D2-01-01", operable=operable)]
    result = await _submit(
        hass, entry, f"30S{padding}FEFCA41C+1P004000002001", "Office"
    )
    assert result["errors"] == {"iot_label": "device_already_known"}
    assert not _posts(gateway)


@pytest.mark.parametrize("answer", [{}, {"devices": [{}]}, {"devices": [None]}])
async def test_incomplete_inventory_stops_creation(hass, gateway, answer):
    entry = await _webui_entry(hass, gateway)
    gateway.responses["GET /devices"] = {"header": {"httpStatus": 200}, **answer}
    result = await _submit(hass, entry, LABEL, "Office")
    assert result["errors"] == {"base": "inventory_unavailable"}
    assert not _posts(gateway)


async def test_failed_inventory_read_stops_creation(hass, gateway):
    entry = await _webui_entry(hass, gateway)
    gateway.status["GET /devices"] = 503
    result = await _submit(hass, entry, LABEL, "Office")
    assert result["errors"] == {"base": "inventory_unavailable"}
    assert not _posts(gateway)


async def test_role_cannot_read_inventory(hass, gateway, monkeypatch):
    entry = await _webui_entry(hass, gateway)

    async def forbidden(path):
        raise OpusPermissionError("forbidden")

    monkeypatch.setattr(entry.runtime_data.coordinator.client, "async_get", forbidden)
    result = await _submit(hass, entry, LABEL, "Office")
    assert result["errors"] == {"base": "permission_denied"}
    assert not _posts(gateway)


async def test_consent_revoked_during_inventory_read(hass, gateway):
    entry = await _webui_entry(hass, gateway)

    async def revoke(method, path, body):
        if method == "GET" and path == "/devices":
            hass.config_entries.async_update_entry(
                entry, options={CONF_ALLOW_SETTING_WRITES: False}
            )

    gateway.on_request = revoke
    result = await _submit(hass, entry, LABEL, "Office")
    assert result["reason"] == "write_access_disabled"
    assert not _posts(gateway)


async def test_entry_unloaded_during_inventory_read_stops_creation(hass, gateway):
    """Unloading the entry while GET /devices is in flight must never POST /devices."""
    entry = await _webui_entry(hass, gateway)

    async def unload_during_inventory(method, path, body):
        if method == "GET" and path == "/devices":
            await hass.config_entries.async_unload(entry.entry_id)

    gateway.on_request = unload_during_inventory
    result = await _submit(hass, entry, LABEL, "Office")
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "entry_not_loaded"
    assert not _posts(gateway)


async def test_direct_add_device_after_unload_refuses(hass, gateway):
    """Direct coordinator.async_add_device calls refuse once unloaded."""
    entry = await _webui_entry(hass, gateway)
    coordinator = entry.runtime_data.coordinator
    await hass.config_entries.async_unload(entry.entry_id)

    with pytest.raises(HomeAssistantError) as raised:
        await coordinator.async_add_device(LABEL, "Office", KNOWN_ID)

    assert raised.value.translation_key == "request_cancelled"
    assert not _posts(gateway)
