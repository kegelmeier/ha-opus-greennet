"""Delete a removed device on the gateway as well, after a confirmation.

"Delete" on a child device keeps removing it from Home Assistant only. With
write access enabled, a notice under Repairs then offers to delete the device
on the gateway too (REST API 5.4, ``DELETE /api/core/devices/{id}``). Nothing is
sent before the user confirms. 3804 (read-only) is only reported. 3808 (the
device belongs to a host device) asks a second time; only then the request is
sent again with ``forceDelete=true``. No request is ever repeated on its own.
"""

from __future__ import annotations

from typing import Any

from homeassistant.components.repairs import issue_handler
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import issue_registry as ir

from custom_components.opus_greennet import async_remove_config_entry_device
from custom_components.opus_greennet.const import CONF_ALLOW_SETTING_WRITES, DOMAIN
from custom_components.opus_greennet.repairs import ISSUE_REMOVE_DEVICE
from tests.fake_gateway import FakeGateway, device_object
from tests.ha_helpers import setup_bridge, wait_for_entity, wait_until

PATH = "/devices/OLD"


def _issue_id(entry_id: str) -> str:
    return f"{ISSUE_REMOVE_DEVICE}_{entry_id}_OLD"


def _flow_manager(hass: HomeAssistant) -> Any:
    hass.data["repairs"] = {}
    issue_handler.async_setup(hass)
    repairs_data = hass.data["repairs"]
    # HA 2026.12 stores RepairsData where older versions stored a dict.
    if isinstance(repairs_data, dict):
        return repairs_data["flow_manager"]
    return repairs_data.flow_manager


def _deletes(gateway: FakeGateway) -> list[str]:
    """Return the query string of every DELETE of the removed device."""
    return [
        query
        for method, path, query in gateway.request_queries
        if method == "DELETE" and path == PATH
    ]


def _refusal(code: int) -> dict[str, Any]:
    return {"header": {"httpStatus": 400, "code": code, "message": "refused"}}


async def _remove_in_home_assistant(hass: HomeAssistant, gateway: FakeGateway):
    gateway.devices = [
        device_object("OLD", "D1-4B-05", states=[{"key": "humidity", "value": 50}])
    ]
    entry = await setup_bridge(hass, gateway)
    await wait_for_entity(hass, "sensor", "AABB0011_OLD_humidity")
    registry = dr.async_get(hass)
    child = registry.async_get_device_by_identifier(
        (DOMAIN, "AABB0011_OLD"), entry.entry_id
    )
    assert await async_remove_config_entry_device(hass, entry, child)
    registry.async_remove_device(child.id)
    await hass.async_block_till_done()
    return entry


async def _start_flow(hass: HomeAssistant, entry_id: str) -> tuple[Any, dict]:
    manager = _flow_manager(hass)
    result = await manager.async_init(DOMAIN, data={"issue_id": _issue_id(entry_id)})
    return manager, result


async def test_removal_offers_gateway_deletion_without_sending(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    entry = await _remove_in_home_assistant(hass, gateway)
    issue = ir.async_get(hass).async_get_issue(DOMAIN, _issue_id(entry.entry_id))
    assert issue is not None
    assert issue.is_fixable
    assert not issue.is_persistent
    assert issue.translation_key == ISSUE_REMOVE_DEVICE
    assert issue.translation_placeholders["device_id"] == "OLD"
    # Without a confirmation nothing reaches the gateway (today's behaviour).
    assert _deletes(gateway) == []


async def test_confirmed_deletion_is_sent_once(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    entry = await _remove_in_home_assistant(hass, gateway)
    manager, result = await _start_flow(hass, entry.entry_id)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "confirm"
    assert result["description_placeholders"]["device_id"] == "OLD"
    assert _deletes(gateway) == []

    result = await manager.async_configure(result["flow_id"], {"confirm_delete": True})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert _deletes(gateway) == [""]
    assert gateway.requests_to("DELETE", PATH) == [None]
    assert ir.async_get(hass).async_get_issue(DOMAIN, _issue_id(entry.entry_id)) is None


async def test_read_only_device_is_reported_without_force(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    entry = await _remove_in_home_assistant(hass, gateway)
    gateway.http_status[PATH] = 400
    gateway.responses[PATH] = _refusal(3804)
    manager, result = await _start_flow(hass, entry.entry_id)
    result = await manager.async_configure(result["flow_id"], {"confirm_delete": True})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "device_read_only"
    assert _deletes(gateway) == [""]


async def test_host_device_needs_a_second_confirmation(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    entry = await _remove_in_home_assistant(hass, gateway)
    gateway.http_status[PATH] = 400
    gateway.responses[PATH] = _refusal(3808)
    manager, result = await _start_flow(hass, entry.entry_id)
    result = await manager.async_configure(result["flow_id"], {"confirm_delete": True})
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "force"
    # The refusal deleted nothing; no forced request without the second yes.
    assert _deletes(gateway) == [""]

    result = await manager.async_configure(result["flow_id"], {"confirm_delete": False})
    assert result["step_id"] == "force"
    assert result["errors"] == {"confirm_delete": "confirmation_required"}
    assert _deletes(gateway) == [""]

    del gateway.http_status[PATH], gateway.responses[PATH]
    result = await manager.async_configure(result["flow_id"], {"confirm_delete": True})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert _deletes(gateway) == ["", "forceDelete=true"]


async def test_unclear_outcome_is_not_repeated(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    entry = await _remove_in_home_assistant(hass, gateway)
    gateway.status[PATH] = 500
    manager, result = await _start_flow(hass, entry.entry_id)
    result = await manager.async_configure(result["flow_id"], {"confirm_delete": True})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "removal_outcome_unknown"
    assert _deletes(gateway) == [""]


async def test_other_refusal_is_reported(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    entry = await _remove_in_home_assistant(hass, gateway)
    gateway.http_status[PATH] = 404
    gateway.responses[PATH] = {
        "header": {
            "httpStatus": 404,
            "code": 3100,
            "message": "[unknown](https://example.org)",
        }
    }
    manager, result = await _start_flow(hass, entry.entry_id)
    result = await manager.async_configure(result["flow_id"], {"confirm_delete": True})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "removal_failed"
    # The dialog shows it as Markdown: no link of the gateway's choosing.
    assert result["description_placeholders"] is not None
    error = result["description_placeholders"]["error"]
    assert "\\[unknown\\]\\(https" in error
    assert _deletes(gateway) == [""]


async def test_no_offer_without_write_access(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    gateway.devices = [
        device_object("OLD", "D1-4B-05", states=[{"key": "humidity", "value": 50}])
    ]
    entry = await setup_bridge(hass, gateway)
    await wait_for_entity(hass, "sensor", "AABB0011_OLD_humidity")
    hass.config_entries.async_update_entry(
        entry, options={CONF_ALLOW_SETTING_WRITES: False}
    )
    await hass.async_block_till_done()
    registry = dr.async_get(hass)
    child = registry.async_get_device_by_identifier(
        (DOMAIN, "AABB0011_OLD"), entry.entry_id
    )
    assert await async_remove_config_entry_device(hass, entry, child)
    assert ir.async_get(hass).async_get_issue(DOMAIN, _issue_id(entry.entry_id)) is None
    assert _deletes(gateway) == []


async def test_no_offer_for_a_device_the_gateway_already_deleted(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    """A device the gateway reported as deleted is not offered for deletion."""
    gateway.devices = [
        device_object("OLD", "D1-4B-05", states=[{"key": "humidity", "value": 50}])
    ]
    entry = await setup_bridge(hass, gateway)
    await wait_for_entity(hass, "sensor", "AABB0011_OLD_humidity")
    coordinator = entry.runtime_data.coordinator
    await gateway.push(
        {
            "header": {"content": "device"},
            "device": device_object("OLD", "D1-4B-05", deleted=True),
        }
    )
    await wait_until(lambda: coordinator.device_deleted_on_gateway("OLD"))
    registry = dr.async_get(hass)
    child = registry.async_get_device_by_identifier(
        (DOMAIN, "AABB0011_OLD"), entry.entry_id
    )
    assert await async_remove_config_entry_device(hass, entry, child)
    registry.async_remove_device(child.id)
    await hass.async_block_till_done()

    # Write access is on, but there is nothing left to delete on the gateway.
    assert ir.async_get(hass).async_get_issue(DOMAIN, _issue_id(entry.entry_id)) is None
    assert not coordinator.device_deleted_on_gateway("OLD")
    assert _deletes(gateway) == []


async def test_write_access_turned_off_before_confirming_sends_nothing(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    entry = await _remove_in_home_assistant(hass, gateway)
    hass.config_entries.async_update_entry(
        entry, options={CONF_ALLOW_SETTING_WRITES: False}
    )
    await hass.async_block_till_done()
    manager, result = await _start_flow(hass, entry.entry_id)
    result = await manager.async_configure(result["flow_id"], {"confirm_delete": True})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "write_access_disabled"
    assert _deletes(gateway) == []


async def test_lost_connection_leaves_the_outcome_unknown(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    entry = await _remove_in_home_assistant(hass, gateway)
    # The gateway took the request, then the connection broke without answer.
    gateway.drop_connection.add(PATH)
    manager, result = await _start_flow(hass, entry.entry_id)
    result = await manager.async_configure(result["flow_id"], {"confirm_delete": True})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "removal_outcome_unknown"
    assert _deletes(gateway) == [""]


async def test_rejected_login_counts_as_refusal(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    entry = await _remove_in_home_assistant(hass, gateway)
    gateway.accept_auth = False
    manager, result = await _start_flow(hass, entry.entry_id)
    result = await manager.async_configure(result["flow_id"], {"confirm_delete": True})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "removal_failed"
    assert _deletes(gateway) == [""]


async def test_unloaded_entry_sends_nothing(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    entry = await _remove_in_home_assistant(hass, gateway)
    manager, result = await _start_flow(hass, entry.entry_id)
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    result = await manager.async_configure(result["flow_id"], {"confirm_delete": True})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "not_loaded"
    assert _deletes(gateway) == []


async def test_default_confirmation_never_deletes(hass, gateway):
    entry = await _remove_in_home_assistant(hass, gateway)
    manager, form = await _start_flow(hass, entry.entry_id)
    for fields in ({}, {"confirm_delete": False}):
        form = await manager.async_configure(form["flow_id"], fields)
        assert form["step_id"] == "confirm"
        assert form["errors"] == {"confirm_delete": "confirmation_required"}
        assert not _deletes(gateway)


async def test_delete_access_revoked_while_queued(hass, gateway, monkeypatch):
    entry = await _remove_in_home_assistant(hass, gateway)
    manager, form = await _start_flow(hass, entry.entry_id)
    checks = iter([True, False])
    monkeypatch.setattr(
        entry.runtime_data.coordinator, "_write_access_allowed", lambda: next(checks)
    )
    result = await manager.async_configure(form["flow_id"], {"confirm_delete": True})
    assert result["reason"] == "write_access_disabled"
    assert not _deletes(gateway)
