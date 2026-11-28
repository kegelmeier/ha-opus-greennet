"""The entry title keeps only the last characters of the gateway EURID.

The EURID is the default password of gateways before WebUI 2026. Home
Assistant logs the title of an entry whose setup fails and shows it in repair
notices, so new entries get a shortened title, and entries with the former
title (full EURID) get it on their next start.
"""

from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
from homeassistant import config_entries
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import device_registry as dr

from custom_components.opus_greennet import async_migrate_entry
from custom_components.opus_greennet.config_flow import (
    entry_title,
    former_entry_title,
)
from custom_components.opus_greennet.const import DOMAIN
from tests.fake_gateway import FakeGateway
from tests.ha_helpers import configure_bridge


def _entry(
    gateway: FakeGateway,
    *,
    title: str,
    version: int = 1,
    minor_version: int = 1,
) -> ConfigEntry:
    eag_id = gateway.eurid.upper()
    data: dict[str, Any] = {"eag_id": eag_id, **gateway.config}
    return config_entries.ConfigEntry(
        version=version,
        minor_version=minor_version,
        domain=DOMAIN,
        title=title,
        data=data,
        source=config_entries.SOURCE_USER,
        options={},
        unique_id=eag_id,
        discovery_keys={},
        subentries_data=None,
    )


async def _add(hass: HomeAssistant, entry: ConfigEntry) -> ConfigEntry:
    await hass.config_entries.async_add(entry)
    await hass.async_block_till_done()
    return entry


def test_the_title_keeps_the_last_four_characters() -> None:
    assert entry_title("AABB0011") == "Opus GreenNet (0011)"
    assert former_entry_title("AABB0011") == "Opus GreenNet (AABB0011)"


async def test_a_new_entry_title_does_not_contain_the_eurid(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    result = await configure_bridge(hass, gateway)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    eag_id = result["data"]["eag_id"]
    assert eag_id not in result["title"]
    assert result["title"] == entry_title(eag_id)
    assert result["result"].minor_version == 2


async def test_the_former_title_is_shortened_on_the_next_start(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    eag_id = gateway.eurid.upper()
    entry = await _add(hass, _entry(gateway, title=former_entry_title(eag_id)))
    await gateway.wait_for_stream()
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert entry.title == entry_title(eag_id)
    assert entry.minor_version == 2
    # Data, unique ID and the gateway device stay; the device takes the title.
    assert entry.unique_id == eag_id
    assert entry.data["eag_id"] == eag_id
    device = dr.async_get(hass).async_get(entry.runtime_data.gateway_device_id)
    assert device is not None
    assert device.name == entry_title(eag_id)


async def test_a_title_the_user_chose_stays(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    entry = await _add(hass, _entry(gateway, title="Gateway upstairs"))
    await gateway.wait_for_stream()
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert entry.title == "Gateway upstairs"
    assert entry.minor_version == 2


async def test_an_entry_of_a_newer_major_version_is_not_migrated() -> None:
    hass = MagicMock()
    entry = SimpleNamespace(
        version=2,
        minor_version=1,
        title=former_entry_title("AABB0011"),
        data={"eag_id": "AABB0011"},
    )

    assert await async_migrate_entry(hass, entry) is False
    hass.config_entries.async_update_entry.assert_not_called()


async def test_a_failed_setup_logs_no_full_eurid_from_home_assistant(
    hass: HomeAssistant, gateway: FakeGateway, caplog: pytest.LogCaptureFixture
) -> None:
    """Home Assistant names the entry by its title when the setup fails."""
    gateway.accept_auth = False
    eag_id = gateway.eurid.upper()
    with caplog.at_level(logging.DEBUG, logger="homeassistant.config_entries"):
        entry = await _add(hass, _entry(gateway, title=former_entry_title(eag_id)))

    assert entry.state is ConfigEntryState.SETUP_ERROR
    core_lines = [
        record.getMessage()
        for record in caplog.records
        if record.name == "homeassistant.config_entries"
        and record.levelno >= logging.INFO
    ]
    assert any(entry_title(eag_id) in line for line in core_lines)
    assert not any(eag_id in line for line in core_lines)
