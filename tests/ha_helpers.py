"""Public Home Assistant flow helpers for integration tests."""

from __future__ import annotations

import asyncio
from typing import Any

from homeassistant import config_entries
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import restore_state
from homeassistant.helpers.device_registry import DeviceInfo

from custom_components.opus_greennet.const import CONF_ALLOW_SETTING_WRITES, DOMAIN
from tests.fake_gateway import FakeGateway


def device_info_dict(info: DeviceInfo | None) -> dict[str, Any]:
    """Return the fields set on an entity's device info across HA versions."""
    assert info is not None
    # The 2026.10 reference uses a TypedDict. HA 2026.12 uses a dataclass.
    if isinstance(info, dict):
        return dict(info)
    return info.as_dict()


async def submit_connection(
    hass: HomeAssistant, flow_id: str, user_input: dict[str, Any]
) -> dict[str, Any]:
    """Submit a connection form, and go on without HTTPS if that is asked."""
    result = await hass.config_entries.flow.async_configure(flow_id, user_input)
    if result.get("step_id") == "unencrypted_new":
        result = await hass.config_entries.flow.async_configure(flow_id, {})
    return result


async def configure_bridge(
    hass: HomeAssistant,
    gateway: FakeGateway,
    *,
    allow_writes: bool = True,
    **overrides: Any,
) -> dict[str, Any]:
    """Submit a gateway through the actual config flow manager.

    A new entry starts without write access to device settings. Most tests
    write settings, so the helper switches it on after the entry was created;
    ``allow_writes=False`` keeps the default of a real new installation.
    """
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    assert result["type"] is FlowResultType.FORM
    result = await submit_connection(
        hass, result["flow_id"], {**gateway.config, **overrides}
    )
    if allow_writes and result["type"] is FlowResultType.CREATE_ENTRY:
        hass.config_entries.async_update_entry(
            result["result"], options={CONF_ALLOW_SETTING_WRITES: True}
        )
    return result


async def setup_bridge(hass: HomeAssistant, gateway: FakeGateway) -> ConfigEntry:
    """Configure a gateway, wait for its event stream and return the entry."""
    result = await configure_bridge(hass, gateway)
    assert result["type"] is FlowResultType.CREATE_ENTRY, result
    await hass.async_block_till_done()
    await gateway.wait_for_stream()
    await hass.async_block_till_done()
    return hass.config_entries.async_entries(DOMAIN)[0]


async def wait_for_entity(
    hass: HomeAssistant, domain: str, unique_id: str, timeout: float = 6
) -> str:
    """Wait for discovery and entity setup to finish in the real HA registry."""
    registry = er.async_get(hass)
    async with asyncio.timeout(timeout):
        while (
            entity_id := registry.async_get_entity_id(domain, DOMAIN, unique_id)
        ) is None:
            await asyncio.sleep(0.01)
        await hass.async_block_till_done()
    return entity_id


async def wait_until(predicate: Any, timeout: float = 5) -> None:
    """Poll a condition while the event loop keeps running."""
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.01)


def seed_restored_states(
    hass: HomeAssistant, states: dict[str, restore_state.StoredState]
) -> None:
    """Seed what Home Assistant saved for entities before a restart.

    Home Assistant keeps the stored state of a registered entity by its
    registry ID (``last_states_by_entity_registry_id``) and of an unregistered
    one by its entity ID (``last_states_by_entity_id``).
    """
    data: Any = restore_state.async_get(hass)
    registry = er.async_get(hass)
    by_entity_id: dict[str, restore_state.StoredState] = {}
    by_registry_id: dict[str, restore_state.StoredState] = {}
    for entity_id, stored in states.items():
        if (entry := registry.async_get(entity_id)) is None:
            by_entity_id[entity_id] = stored
        else:
            stored.entity_registry_id = entry.id
            by_registry_id[entry.id] = stored
    data.last_states_by_entity_id = by_entity_id
    data.last_states_by_entity_registry_id = by_registry_id
