"""The commands of Home Assistant that the backup uses still exist.

They are not part of an interface Home Assistant promises to keep. This runs
against the newest version, so that a change shows here first.
"""

from __future__ import annotations

import asyncio
import re
from pathlib import Path
from typing import Any

import pytest
from homeassistant.auth.models import User
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component

from custom_components.opus_greennet.config_backup import ha_engine
from custom_components.opus_greennet.config_backup.client import InternalClient
from tests.fake_gateway import FakeGateway
from tests.ha_helpers import setup_bridge
from tests.test_config_backup import admin

__all__ = ["admin"]

# Written out as "part/part" in the engine; REST paths begin with a slash.
COMMAND = re.compile(r'"((?:config|config_entries|lovelace|blueprint)/[a-z_/]+)"')
USED = sorted(
    set(
        COMMAND.findall(
            "".join(
                file.read_text("utf-8")
                for file in sorted(
                    (Path(ha_engine.__file__).parent / "ha").glob("*.py")
                )
            )
        )
    )
)
READS: dict[str, dict[str, Any]] = {
    "blueprint/list": {"domain": "automation"},
    "config/category_registry/list": {"scope": "automation"},
    "config/entity_registry/get_entries": {"entity_ids": []},
    "config_entries/get": {"type_filter": ["helper"]},
    "get_states": {},
    "integration/descriptions": {},
    **{
        f"config/{kind}_registry/list": {}
        for kind in ("area", "device", "entity", "floor", "label")
    },
    "config_entries/flow/progress": {},
    "lovelace/dashboards/list": {},
}


@pytest.fixture
async def client(
    hass: HomeAssistant,
    gateway: FakeGateway,
    admin: User,  # noqa: F811
) -> InternalClient:
    await setup_bridge(hass, gateway)
    for domain in ("automation", "lovelace"):
        assert await async_setup_component(hass, domain, {})
    return InternalClient(hass, admin)


async def test_every_command_exists(client: InternalClient) -> None:
    assert set(ha_engine.NEEDED_COMMANDS) <= set(USED)
    assert client.missing([*USED, *READS]) == []


@pytest.mark.parametrize("command", READS)
async def test_every_reading_command_answers(
    hass: HomeAssistant, client: InternalClient, command: str
) -> None:
    """Called the way the engine does it, from a thread of its own."""
    answer = await hass.async_add_executor_job(
        lambda: asyncio.run(client.ws(command, **READS[command]))
    )
    assert isinstance(answer, list | dict)
