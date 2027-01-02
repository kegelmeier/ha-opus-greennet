"""Offer shorter entity IDs for the gateway of an older installation.

The gateway device is named after its entry. Early versions put the whole
identifier of the gateway into that name, and Home Assistant keeps the entity
IDs made from it. New entries only use the last characters. Nothing is renamed
without a confirmation, because automations and dashboards may use these IDs.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Final

import probatio as vol
from homeassistant.components.automation import automations_with_entity
from homeassistant.components.repairs import RepairsFlow, RepairsFlowResult
from homeassistant.components.script import scripts_with_entity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.json import json_dumps

from .const import (
    CONF_EAG_ID,
    DOMAIN,
    EURID_LOG_VISIBLE_CHARS,
    ISSUE_DATA_CONFIG_ENTRY_ID,
    markdown_text,
)

_LOGGER = logging.getLogger(__name__)

ISSUE_LONG_ENTITY_IDS: Final = "long_gateway_entity_ids"


@callback
def long_entity_ids(hass: HomeAssistant, entry: ConfigEntry) -> dict[str, str]:
    """Return the entity IDs with the whole identifier, each with a shorter one."""
    eag_id = str(entry.data[CONF_EAG_ID]).lower()
    whole = re.compile(rf"(?<![a-z0-9]){re.escape(eag_id)}(?![a-z0-9])")
    registry = er.async_get(hass)
    shorter: dict[str, str] = {}
    for entity in er.async_entries_for_config_entry(registry, entry.entry_id):
        domain, _, object_id = entity.entity_id.partition(".")
        short = whole.sub(eag_id[-EURID_LOG_VISIBLE_CHARS:], object_id)
        if short != object_id:
            shorter[entity.entity_id] = registry.async_get_available_entity_id(
                domain, short, reserved_entity_ids=set(shorter.values())
            )
    return shorter


@callback
def async_update_long_entity_ids_issue(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Show or clear the notice; every setup decides again."""
    issue_id = f"{ISSUE_LONG_ENTITY_IDS}_{entry.entry_id}"
    if not long_entity_ids(hass, entry):
        ir.async_delete_issue(hass, DOMAIN, issue_id)
        return
    ir.async_create_issue(
        hass,
        DOMAIN,
        issue_id,
        data={ISSUE_DATA_CONFIG_ENTRY_ID: entry.entry_id},
        is_fixable=True,
        severity=ir.IssueSeverity.WARNING,
        translation_key=ISSUE_LONG_ENTITY_IDS,
    )


async def _async_users(hass: HomeAssistant, entity_ids: set[str]) -> list[str]:
    """Return the names of automations, scripts and dashboards with these IDs."""
    names: set[str] = set()
    for entity_id in entity_ids:
        for find in (automations_with_entity, scripts_with_entity):
            for user in find(hass, entity_id):
                state = hass.states.get(user)
                names.add(state.name if state else user)
    # Only needed here, and not there at all without the frontend.
    from homeassistant.components.lovelace.const import LOVELACE_DATA

    if (lovelace := hass.data.get(LOVELACE_DATA)) is None:
        return sorted(names, key=str.casefold)
    used = re.compile(rf"(?:{'|'.join(map(re.escape, entity_ids))})(?![a-z0-9_])")
    for path, dashboard in list(lovelace.dashboards.items()):
        try:
            text = json_dumps(await dashboard.async_load(False))
        except (HomeAssistantError, OSError, TypeError, ValueError) as err:
            # A dashboard nobody has changed has no configuration of its own.
            _LOGGER.debug("A dashboard could not be read: %s", type(err).__name__)
            continue
        if used.search(text):
            config: dict[str, Any] = dashboard.config or {}
            names.add(str(config.get("title") or path or "Lovelace"))
    return sorted(names, key=str.casefold)


class LongEntityIdsRepairFlow(RepairsFlow):
    """Rename the entities after a confirmation."""

    def __init__(self, config_entry_id: str) -> None:
        """Remember the entry of the notice."""
        self._config_entry_id = config_entry_id

    async def async_step_init(
        self, user_input: dict[str, str] | None = None
    ) -> RepairsFlowResult:
        """Show what would be renamed, and who uses it."""
        entry = self.hass.config_entries.async_get_entry(self._config_entry_id)
        if entry is None:
            return self.async_abort(reason="entry_gone")
        if not (shorter := long_entity_ids(self.hass, entry)):
            # Renamed by hand since the notice appeared.
            return self.async_create_entry(data={})
        users = await _async_users(self.hass, set(shorter))
        return self.async_show_form(
            step_id="used" if users else "confirm",
            data_schema=vol.Schema({}),
            # The present IDs are left out: they are what should not be shown.
            description_placeholders={
                "entities": "\n".join(f"- `{new}`" for new in sorted(shorter.values())),
                "users": "\n".join(f"- {markdown_text(name)}" for name in users),
            },
        )

    async def async_step_used(
        self, user_input: dict[str, str] | None = None
    ) -> RepairsFlowResult:
        """Rename although something uses the entities."""
        return await self.async_step_confirm(user_input)

    async def async_step_confirm(
        self, user_input: dict[str, str] | None = None
    ) -> RepairsFlowResult:
        """Rename the entities; names, settings and unique IDs stay."""
        entry = self.hass.config_entries.async_get_entry(self._config_entry_id)
        if entry is None:
            return self.async_abort(reason="entry_gone")
        registry = er.async_get(self.hass)
        for entity_id, new_entity_id in long_entity_ids(self.hass, entry).items():
            registry.async_update_entity(entity_id, new_entity_id=new_entity_id)
        return self.async_create_entry(data={})
