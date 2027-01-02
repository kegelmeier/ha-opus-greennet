"""The identifier of the gateway in entity IDs of an early version."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.components.lovelace import LOVELACE_DATA
from homeassistant.components.repairs import issue_handler
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir

from custom_components.opus_greennet.const import CONF_EAG_ID, DOMAIN
from custom_components.opus_greennet.gateway_entity_ids import ISSUE_LONG_ENTITY_IDS
from tests.fake_gateway import FakeGateway
from tests.ha_helpers import setup_bridge

USERS = "custom_components.opus_greennet.gateway_entity_ids"


def _whole(entry: ConfigEntry[Any]) -> str:
    return str(entry.data[CONF_EAG_ID]).lower()


def _issue(hass: HomeAssistant, entry: ConfigEntry[Any]) -> ir.IssueEntry | None:
    return ir.async_get(hass).async_get_issue(
        DOMAIN, f"{ISSUE_LONG_ENTITY_IDS}_{entry.entry_id}"
    )


async def _from_an_early_version(
    hass: HomeAssistant, gateway: FakeGateway
) -> tuple[ConfigEntry[Any], dict[str, str]]:
    """Give two entities of the gateway the IDs of an early version."""
    entry = await setup_bridge(hass, gateway)
    registry = er.async_get(hass)
    whole = _whole(entry)
    old: dict[str, str] = {}
    for suffix in ("uptime", "api_version"):
        entity = next(
            one
            for one in er.async_entries_for_config_entry(registry, entry.entry_id)
            if one.unique_id.endswith(suffix)
        )
        old[f"sensor.opus_greennet_{whole}_{suffix}"] = entity.unique_id
        registry.async_update_entity(
            entity.entity_id, new_entity_id=f"sensor.opus_greennet_{whole}_{suffix}"
        )
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    return entry, old


async def _start(hass: HomeAssistant, entry: ConfigEntry[Any]) -> tuple[Any, Any]:
    hass.data["repairs"] = {}
    issue_handler.async_setup(hass)
    data = hass.data["repairs"]
    # HA 2026.12 stores RepairsData where older versions stored a dict.
    manager = data["flow_manager"] if isinstance(data, dict) else data.flow_manager
    issue_id = f"{ISSUE_LONG_ENTITY_IDS}_{entry.entry_id}"
    return manager, await manager.async_init(DOMAIN, context={"issue_id": issue_id})


async def test_a_new_installation_shows_no_whole_identifier(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    entry = await setup_bridge(hass, gateway)
    whole = _whole(entry)
    entities = er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
    assert entities
    assert [one.entity_id for one in entities if whole in one.entity_id] == []
    device = dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, entry.data[CONF_EAG_ID]), entry.entry_id
    )
    assert device is not None
    assert whole not in str(device.name).lower()
    assert whole not in entry.title.lower()
    assert _issue(hass, entry) is None


async def test_the_ids_change_only_after_a_confirmation(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    entry, old = await _from_an_early_version(hass, gateway)
    registry = er.async_get(hass)
    issue = _issue(hass, entry)
    assert issue is not None
    assert issue.is_fixable is True
    assert set(old) <= set(registry.entities)
    # An ID that is taken already gets a number.
    short = _whole(entry)[-4:]
    hass.states.async_set(f"sensor.opus_greennet_{short}_uptime", "1")

    manager, form = await _start(hass, entry)
    assert form["type"] is FlowResultType.FORM
    assert form["step_id"] == "confirm"
    # Neither the notice nor the form shows what should not be shown.
    told = f"{form['description_placeholders']}{issue.translation_placeholders}"
    assert _whole(entry) not in told.lower()
    assert f"`sensor.opus_greennet_{short}_api_version`" in told
    assert set(old) <= set(registry.entities)

    gateway.requests.clear()
    done = await manager.async_configure(form["flow_id"], {})
    assert done["type"] is FlowResultType.CREATE_ENTRY
    new = {
        registry.async_get_entity_id("sensor", DOMAIN, unique_id)
        for unique_id in old.values()
    }
    assert new == {
        f"sensor.opus_greennet_{short}_uptime_2",
        f"sensor.opus_greennet_{short}_api_version",
    }
    assert _issue(hass, entry) is None
    assert [one for one in gateway.requests if one[0] != "GET"] == []

    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert _issue(hass, entry) is None


async def test_the_form_names_who_uses_the_ids(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    entry, old = await _from_an_early_version(hass, gateway)
    used = next(iter(old))
    hass.states.async_set("automation.night", "on", {"friendly_name": "At *night*"})

    def board(config: Any, title: str | None = None) -> SimpleNamespace:
        return SimpleNamespace(
            async_load=AsyncMock(side_effect=[config]), config={"title": title}
        )

    hass.data[LOVELACE_DATA] = SimpleNamespace(
        dashboards={
            None: board(HomeAssistantError()),
            "house": board({"cards": [{"entity": used}]}, "House"),
            "bare": board({"cards": [{"entity": used}]}),
            "other": board({"cards": [{"entity": f"{used}_2"}]}, "Other"),
        }
    )
    with (
        patch(f"{USERS}.automations_with_entity", return_value=["automation.night"]),
        patch(f"{USERS}.scripts_with_entity", return_value=["script.gone"]),
    ):
        manager, form = await _start(hass, entry)
    assert form["step_id"] == "used"
    users = form["description_placeholders"]["users"]
    assert [line.replace("\\", "") for line in users.split("\n")] == [
        "- At *night*",
        "- bare",
        "- House",
        "- script.gone",
    ]
    assert "\\*night" in users
    done = await manager.async_configure(form["flow_id"], {})
    assert done["type"] is FlowResultType.CREATE_ENTRY
    assert not set(old) & set(er.async_get(hass).entities)


@pytest.mark.parametrize("before_the_form", [True, False])
async def test_nothing_happens_once_the_gateway_is_removed(
    hass: HomeAssistant, gateway: FakeGateway, before_the_form: bool
) -> None:
    entry, _ = await _from_an_early_version(hass, gateway)
    gone = patch.object(hass.config_entries, "async_get_entry", return_value=None)
    if before_the_form:
        with gone:
            _, result = await _start(hass, entry)
    else:
        manager, form = await _start(hass, entry)
        with gone:
            result = await manager.async_configure(form["flow_id"], {})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "entry_gone"


async def test_nothing_is_asked_once_the_ids_were_changed_by_hand(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    entry, old = await _from_an_early_version(hass, gateway)
    registry = er.async_get(hass)
    for number, entity_id in enumerate(old):
        registry.async_update_entity(entity_id, new_entity_id=f"sensor.own_{number}")
    _, result = await _start(hass, entry)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert _issue(hass, entry) is None
