"""The ID of a gateway is its factory password, so the page never shows it."""

from __future__ import annotations

import json
from typing import Any

from homeassistant.auth.models import User
from homeassistant.core import HomeAssistant
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from custom_components.opus_greennet.config_backup.manager import BackupManager
from tests.fake_gateway import FakeGateway
from tests.ha_helpers import setup_bridge
from tests.test_backup_api import _finish, admin, manager  # noqa: F401


async def test_an_installation_that_began_with_version_1_0_shows_no_gateway_id(
    hass: HomeAssistant,
    gateway: FakeGateway,
    admin: User,  # noqa: F811
    manager: BackupManager,  # noqa: F811
) -> None:
    """Entry, device and entities were named after the whole ID there."""
    entry = await setup_bridge(hass, gateway)
    entities, devices = er.async_get(hass), dr.async_get(hass)
    eurid = gateway.eurid
    title = f"Opus GreenNet ({eurid})"
    hass.config_entries.async_update_entry(entry, title=title)
    found = er.async_entries_for_config_entry(entities, entry.entry_id)[0]
    old = f"{found.domain}.opus_greennet_{eurid.lower()}_uptime"
    entities.async_update_entity(found.entity_id, new_entity_id=old)
    area = ar.async_get(hass).async_create("Küche")
    device = dr.async_entries_for_config_entry(devices, entry.entry_id)[0]
    devices.async_update_device(device.id, name_by_user=title, area_id=area.id)

    shown: list[Any] = []

    async def job() -> dict[str, Any]:
        done: dict[str, Any] = await _finish(manager)
        assert done["state"] == "done", done
        # Local time without an offset.
        assert "+00:00" not in "".join(done["lines"])
        shown.append(done)
        result: dict[str, Any] = done["result"]
        return result

    manager.async_create(admin, everything=False)
    backup_id = (await job())["backup_id"]
    shown.append(await manager.async_show(backup_id))
    assert "Opus GreenNet (<gateway-id>) (Küche)" in json.dumps(
        shown[-1], ensure_ascii=False
    )
    shown.append((await manager.async_info())["backups"])
    # The saved file keeps it: a restore needs it.
    assert eurid in manager.store.read(backup_id).decode()

    hass.config_entries.async_update_entry(entry, title="Opus GreenNet")
    entities.async_update_entity(old, new_entity_id=f"{found.domain}.new")
    devices.async_update_device(device.id, name_by_user="Neu")
    manager.async_compare(admin, backup_id)
    sections = json.dumps((await job())["sections"], ensure_ascii=False)
    assert "Opus GreenNet (<gateway-id>) (Küche)" in sections
    check_id = manager.async_restore(admin, backup_id, apply=False, overwrite=True)
    await job()
    manager.async_restore(
        admin, backup_id, apply=True, overwrite=True, check_id=check_id
    )
    await job()
    assert entities.async_get(old) is not None
    text = json.dumps(shown, default=str).casefold()
    assert eurid.casefold() not in text and "<gateway-id>" in text
