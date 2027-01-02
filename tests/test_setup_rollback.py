"""A setup that fails late leaves nothing behind that stops the next one."""

from __future__ import annotations

import asyncio
from unittest.mock import patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant

import custom_components.opus_greennet as integration
from custom_components.opus_greennet.const import DOMAIN, log_eurid
from tests.fake_gateway import FakeGateway, device_object, telegram
from tests.ha_helpers import setup_bridge, wait_for_entity, wait_until


def _background_work(gateway: FakeGateway) -> list[str]:
    """Return the tasks of this gateway that still run."""
    name = f"{DOMAIN} {log_eurid(gateway.eurid)}"
    return [
        task.get_name()
        for task in asyncio.all_tasks()
        if task.get_name().startswith(name)
    ]


@pytest.mark.parametrize(
    "step",
    [
        "async_update_long_entity_ids_issue",
    ],
)
async def test_the_next_setup_works_after_a_late_failure(
    hass: HomeAssistant, gateway: FakeGateway, step: str
) -> None:
    gateway.devices = [
        device_object("DEV1", "D2-01-01", states=[{"key": "switch", "value": "off"}])
    ]
    entry = await setup_bridge(hass, gateway)
    entity = await wait_for_entity(hass, "switch", f"{gateway.eurid}_DEV1")
    assert _background_work(gateway)
    assert await hass.config_entries.async_unload(entry.entry_id)

    with patch.object(integration, step, side_effect=TypeError("odd file")):
        await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert hass.states.get(entity).state == "unavailable"
    assert not _background_work(gateway)

    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    await gateway.wait_for_stream()
    await gateway.push(telegram("DEV1", [{"key": "switch", "value": "on"}]))
    await wait_until(lambda: hass.states.get(entity).state == "on")


async def test_a_failure_before_the_entities_is_cleaned_up_too(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    entry = await setup_bridge(hass, gateway)
    assert await hass.config_entries.async_unload(entry.entry_id)
    with patch.object(
        integration, "_remove_daily_read_entities", side_effect=TypeError
    ):
        await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert not _background_work(gateway)


async def test_a_platform_that_was_not_set_up_does_not_stop_the_cleaning(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    entry = await setup_bridge(hass, gateway)
    assert await hass.config_entries.async_unload(entry.entry_id)
    with patch.object(
        hass.config_entries, "async_forward_entry_setups", side_effect=TypeError
    ):
        await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert not _background_work(gateway)
    assert await hass.config_entries.async_reload(entry.entry_id)
