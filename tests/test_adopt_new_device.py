"""Take over a device the gateway has found but not adopted yet.

The gateway lists newly detected devices with ``operable: false`` (REST API
5.3). Home Assistant does not create them; each one is shown under Repairs and
can be taken over on its own after a confirmation: one ``POST /devices/{id}``
with ``operable: true`` and the required ``friendlyId`` (REST API 5.4). No other
field is sent, because the gateway answers an unknown field with code 2005. The
request is never repeated.
"""

from __future__ import annotations

from typing import Any

import pytest
from homeassistant.components.repairs import issue_handler
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import issue_registry as ir

from custom_components.opus_greennet.const import (
    CONF_ALLOW_SETTING_WRITES,
    DOMAIN,
    ISSUE_NEW_DEVICE,
    markdown_placeholders,
)
from tests.fake_gateway import FakeGateway, device_object
from tests.ha_helpers import setup_bridge, wait_for_entity

EEP = "D1-4B-05"


def _humidity(device_id: str, value: int, **fields: object) -> dict[str, Any]:
    return device_object(
        device_id, EEP, states=[{"key": "humidity", "value": value}], **fields
    )


def _issue_id(entry_id: str, device_id: str) -> str:
    return f"{ISSUE_NEW_DEVICE}_{entry_id}_{device_id}"


def _flow_manager(hass: HomeAssistant):
    hass.data["repairs"] = {}
    issue_handler.async_setup(hass)
    repairs_data = hass.data["repairs"]
    # HA 2026.12 stores RepairsData where older versions stored a dict.
    if isinstance(repairs_data, dict):
        return repairs_data["flow_manager"]
    return repairs_data.flow_manager


async def _setup(hass: HomeAssistant, gateway: FakeGateway):
    gateway.devices = [
        _humidity("NEW", 40, operable=False, friendlyId="found_sensor"),
        _humidity("PLAIN", 60),
    ]
    entry = await setup_bridge(hass, gateway)
    await wait_for_entity(hass, "sensor", "AABB0011_PLAIN_humidity")
    await hass.async_block_till_done()
    return entry


async def _start_flow(hass: HomeAssistant, entry_id: str) -> tuple[Any, dict]:
    manager = _flow_manager(hass)
    result = await manager.async_init(
        DOMAIN, data={"issue_id": _issue_id(entry_id, "NEW")}
    )
    return manager, result


async def test_found_device_is_offered_under_repairs(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    entry = await _setup(hass, gateway)
    registry = ir.async_get(hass)
    issue = registry.async_get_issue(DOMAIN, _issue_id(entry.entry_id, "NEW"))
    assert issue is not None
    assert issue.is_fixable
    assert issue.translation_key == ISSUE_NEW_DEVICE
    assert issue.translation_placeholders == markdown_placeholders(
        device_id="NEW", name="found_sensor"
    )
    # A device without the field or with ``operable: true`` gets no notice.
    assert registry.async_get_issue(DOMAIN, _issue_id(entry.entry_id, "PLAIN")) is None
    assert gateway.requests_to("POST", "/devices/NEW") == []


async def test_confirmed_adoption_sends_operable_and_name_once(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    entry = await _setup(hass, gateway)
    # The gateway answers with the adopted device (REST API 5.4).
    gateway.responses["/devices/NEW"] = {
        "header": {"httpStatus": 200, "content": "device"},
        "device": _humidity("NEW", 41, operable=True, friendlyId="Flur_Feuchte"),
    }
    manager, result = await _start_flow(hass, entry.entry_id)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "adopt"
    assert result["description_placeholders"] == markdown_placeholders(
        device_id="NEW", name="found_sensor"
    )

    result = await manager.async_configure(
        result["flow_id"], {"friendly_id": "Flur_Feuchte"}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert gateway.requests_to("POST", "/devices/NEW") == [
        {"device": {"operable": True, "friendlyId": "Flur_Feuchte"}}
    ]
    assert (
        ir.async_get(hass).async_get_issue(DOMAIN, _issue_id(entry.entry_id, "NEW"))
        is None
    )
    # The answer creates the device like a device list would.
    await wait_for_entity(hass, "sensor", "AABB0011_NEW_humidity")


async def test_invalid_name_sends_nothing(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    entry = await _setup(hass, gateway)
    manager, result = await _start_flow(hass, entry.entry_id)
    for name in ("", "mit Leerzeichen", "x" * 61):
        result = await manager.async_configure(result["flow_id"], {"friendly_id": name})
        assert result["type"] is FlowResultType.FORM
        assert result["errors"] == {"friendly_id": "invalid_friendly_id"}
    assert gateway.requests_to("POST", "/devices/NEW") == []


async def test_rejected_adoption_is_not_repeated(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    entry = await _setup(hass, gateway)
    gateway.status["/devices/NEW"] = 400
    manager, result = await _start_flow(hass, entry.entry_id)
    result = await manager.async_configure(
        result["flow_id"], {"friendly_id": "found_sensor"}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "adoption_failed"
    assert len(gateway.requests_to("POST", "/devices/NEW")) == 1
    assert "NEW" not in entry.runtime_data.coordinator.devices


async def test_flow_after_unload_sends_nothing(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    entry = await _setup(hass, gateway)
    manager, result = await _start_flow(hass, entry.entry_id)
    assert await hass.config_entries.async_unload(entry.entry_id)
    result = await manager.async_configure(
        result["flow_id"], {"friendly_id": "found_sensor"}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "not_loaded"
    assert gateway.requests_to("POST", "/devices/NEW") == []


async def test_invalid_gateway_name_is_not_suggested(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    gateway.devices = [_humidity("NEW", 40, operable=False, friendlyId="Neu gefunden")]
    entry = await setup_bridge(hass, gateway)
    await hass.async_block_till_done()
    _, result = await _start_flow(hass, entry.entry_id)
    defaults = {
        str(key): key.default() for key in result["data_schema"].schema if key.default
    }
    # A name with a space would be refused (REST API 5.4); the ID is valid.
    assert defaults == {"friendly_id": "NEW"}
    assert result["description_placeholders"]["name"] == "Neu gefunden"


async def test_unclear_outcome_is_not_reported_as_failure(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    entry = await _setup(hass, gateway)
    # The connection breaks after the request may have reached the gateway.
    gateway.drop_connection.add("/devices/NEW")
    manager, result = await _start_flow(hass, entry.entry_id)
    result = await manager.async_configure(
        result["flow_id"], {"friendly_id": "found_sensor"}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "adoption_outcome_unknown"
    assert len(gateway.requests_to("POST", "/devices/NEW")) == 1


async def test_unreadable_or_server_error_answer_is_unknown(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    entry = await _setup(hass, gateway)
    path = "/devices/NEW"
    # HTTP 200 with a body that is no gateway document: the request was taken.
    gateway.responses[path] = "not json"
    manager, result = await _start_flow(hass, entry.entry_id)
    result = await manager.async_configure(
        result["flow_id"], {"friendly_id": "found_sensor"}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "adoption_outcome_unknown"

    # HTTP 500: whether the gateway stored the change is unknown.
    del gateway.responses[path]
    gateway.http_status[path] = 500
    manager, result = await _start_flow(hass, entry.entry_id)
    result = await manager.async_configure(
        result["flow_id"], {"friendly_id": "found_sensor"}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "adoption_outcome_unknown"
    # One request per submitted form, none repeated.
    assert len(gateway.requests_to("POST", path)) == 2


async def test_refusal_in_gateway_document_is_a_failure(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    entry = await _setup(hass, gateway)
    # HTTP 200, but the document reports a refusal (name already used).
    gateway.responses["/devices/NEW"] = {
        "header": {
            "httpStatus": 400,
            "code": 3102,
            "message": "[duplicate](https://example.org)",
        }
    }
    manager, result = await _start_flow(hass, entry.entry_id)
    result = await manager.async_configure(
        result["flow_id"], {"friendly_id": "found_sensor"}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "adoption_failed"
    # The dialog shows it as Markdown: no link of the gateway's choosing.
    assert result["description_placeholders"] is not None
    error = result["description_placeholders"]["error"]
    assert "\\[duplicate\\]\\(https" in error


async def test_rejected_login_is_a_failure(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    entry = await _setup(hass, gateway)
    # The gateway refuses the credentials: the request was not carried out.
    gateway.http_status["/devices/NEW"] = 401
    manager, result = await _start_flow(hass, entry.entry_id)
    result = await manager.async_configure(
        result["flow_id"], {"friendly_id": "found_sensor"}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "adoption_failed"


async def test_form_keeps_working_when_the_notice_is_cleared(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    entry = await _setup(hass, gateway)
    manager, result = await _start_flow(hass, entry.entry_id)
    # Taken over in the web interface while the form is open.
    gateway.devices[0] = _humidity("NEW", 42, operable=True)
    await gateway.push(gateway.devices_document())
    await wait_for_entity(hass, "sensor", "AABB0011_NEW_humidity")
    result = await manager.async_configure(result["flow_id"], {"friendly_id": ""})
    assert result["type"] is FlowResultType.FORM
    assert result["description_placeholders"] == markdown_placeholders(
        device_id="NEW", name="NEW"
    )
    result = await manager.async_configure(result["flow_id"], {"friendly_id": "Office"})
    assert result["reason"] == "no_longer_pending"
    assert gateway.requests_to("POST", "/devices/NEW") == []


@pytest.mark.parametrize("form_open", [False, True])
async def test_adoption_respects_write_access(hass, gateway, form_open):
    entry = await _setup(hass, gateway)
    if form_open:
        manager, form = await _start_flow(hass, entry.entry_id)
    hass.config_entries.async_update_entry(
        entry, options={CONF_ALLOW_SETTING_WRITES: False}
    )
    if form_open:
        result = await manager.async_configure(
            form["flow_id"], {"friendly_id": "Office"}
        )
    else:
        _, result = await _start_flow(hass, entry.entry_id)
    assert result["reason"] == "write_access_disabled"
    with pytest.raises(ServiceValidationError):
        await entry.runtime_data.coordinator.async_adopt_device("NEW", "Office")
    assert not gateway.requests_to("POST", "/devices/NEW")


async def test_access_revoked_in_radio_queue(hass, gateway, monkeypatch):
    entry = await _setup(hass, gateway)
    manager, form = await _start_flow(hass, entry.entry_id)
    checks = iter([True, False])
    monkeypatch.setattr(
        entry.runtime_data.coordinator, "_write_access_allowed", lambda: next(checks)
    )
    result = await manager.async_configure(form["flow_id"], {"friendly_id": "Office"})
    assert result["reason"] == "write_access_disabled"
    assert not gateway.requests_to("POST", "/devices/NEW")


async def test_gateway_self_entry_is_skipped_without_adoption_notice(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    """A device list entry for the gateway itself creates neither child nor repair."""
    gateway.devices = [
        {
            "deviceId": gateway.eurid,
            "friendlyId": "Opus",
            "operable": False,
            "supported": True,
            "states": [],
        },
        _humidity("PLAIN", 60),
    ]
    entry = await setup_bridge(hass, gateway)
    await wait_for_entity(hass, "sensor", "AABB0011_PLAIN_humidity")
    await hass.async_block_till_done()

    coordinator = entry.runtime_data.coordinator
    registry = ir.async_get(hass)
    assert gateway.eurid not in coordinator.devices
    assert (
        registry.async_get_issue(DOMAIN, _issue_id(entry.entry_id, gateway.eurid))
        is None
    )

    # Lowercase or operable=True single-device updates for the gateway EURID
    # are skipped the same way.
    for raw_id, operable in (
        (gateway.eurid.lower(), False),
        (gateway.eurid, True),
    ):
        payload: dict[str, Any] = {
            "deviceId": raw_id,
            "friendlyId": "Opus",
            "operable": operable,
            "states": [],
        }
        await gateway.push({"header": {"content": "device"}, "device": payload})
        await hass.async_block_till_done()
        assert gateway.eurid not in coordinator.devices
        assert gateway.eurid.lower() not in coordinator.devices
        assert (
            registry.async_get_issue(DOMAIN, _issue_id(entry.entry_id, raw_id)) is None
        )
