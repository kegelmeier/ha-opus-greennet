"""Automations, scripts, scenes and dashboards in a real Home Assistant.

Everything is created the way the user interface does it, backed up, removed or
left behind by a deleted gateway, and restored.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from homeassistant.auth.models import User
from homeassistant.core import HomeAssistant
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import category_registry as cr
from homeassistant.helpers import condition, trigger
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import floor_registry as fr
from homeassistant.helpers import label_registry as lr
from homeassistant.setup import async_setup_component

from custom_components.opus_greennet.config_backup.client import InternalClient
from custom_components.opus_greennet.config_backup.manager import BackupManager
from tests.fake_gateway import FakeGateway, device_object
from tests.ha_helpers import setup_bridge, wait_for_entity, wait_until
from tests.test_config_backup import DEVICE, _finish, _last, admin

__all__ = ["admin"]

BLUEPRINT = """
blueprint:
  name: Switch off
  domain: automation
  input:
    target: {}
triggers:
  - trigger: event
    event_type: evening
actions:
  - action: switch.turn_off
    target:
      entity_id: !input target
"""


class _Home:
    """A Home Assistant with one switch, and what the user built around it."""

    def __init__(self, hass: HomeAssistant, gateway: FakeGateway, user: User) -> None:
        self.hass = hass
        self.gateway = gateway
        self.user = user
        self.client = InternalClient(hass, user)
        self.manager = BackupManager(hass)
        self.unique_id = ""

    async def _call(self, work: Callable[[], Awaitable[Any]]) -> Any:
        async def run() -> Any:
            return await work()

        result = await self.hass.async_add_executor_job(lambda: asyncio.run(run()))
        await self.hass.async_block_till_done()
        return result

    async def ws(self, command: str, **fields: Any) -> Any:
        """Send a command like the user interface."""
        return await self._call(lambda: self.client.ws(command, **fields))

    async def rest(self, method: str, path: str, body: Any = None) -> Any:
        """Call a view like the user interface."""
        path = f"/api/config/{path}"
        status, answer = await self._call(lambda: self.client.rest(method, path, body))
        assert status == 200, answer
        return answer

    @property
    def switch(self) -> er.RegistryEntry:
        """The registry entry of the switch."""
        registry = er.async_get(self.hass)
        entity_id = registry.async_get_entity_id(
            "switch", "opus_greennet", self.unique_id
        )
        assert entity_id is not None
        return registry.entities[entity_id]

    async def add_gateway(self) -> None:
        """Set up the gateway and wait for its switch."""
        await setup_bridge(self.hass, self.gateway)
        registry = er.async_get(self.hass)
        await wait_until(
            lambda: any(e.domain == "switch" for e in registry.entities.values())
        )
        self.unique_id = next(
            e.unique_id for e in registry.entities.values() if e.domain == "switch"
        )
        await wait_for_entity(self.hass, "switch", self.unique_id)

    async def swap_gateway(self) -> None:
        """Delete the gateway and add it again as if it was never known."""
        (entry,) = self.hass.config_entries.async_entries("opus_greennet")
        await self.hass.config_entries.async_remove(entry.entry_id)
        await self.hass.async_block_till_done()
        # Home Assistant remembers what was deleted for a month; let it pass.
        er.async_get(self.hass).deleted_entities.clear()
        with patch.object(dr, "ORPHANED_DEVICE_KEEP_SECONDS", -1):
            dr.async_get(self.hass).async_purge_expired_orphaned_devices()
        await self.add_gateway()

    async def backup(self) -> str:
        """Save everything that belongs to the gateway."""
        self.manager.async_create(self.user, everything=False)
        job = await _finish(self.manager)
        assert job["state"] == "done" and not job["result"]["warnings"], job
        backup_id: str = job["result"]["backup_id"]
        return backup_id

    async def restore(self, backup_id: str, *, overwrite: bool) -> dict[str, Any]:
        """Check, restore, and return the result of the restore."""
        results = []
        for apply in (False, True):
            self.manager.async_restore(
                self.user,
                backup_id,
                apply=apply,
                overwrite=overwrite,
                check_id=_last(self.manager),
            )
            job = await _finish(self.manager)
            assert job["state"] == "done" and not job["result"]["errors"], job
            results.append(job["result"])
        await self.hass.async_block_till_done()
        checked, restored = results
        # New items get their name and settings only once they exist.
        assert checked["counts"].items() <= restored["counts"].items()
        assert checked["actions"] == restored["actions"]
        return restored

    async def differences(self, backup_id: str) -> dict[str, Any]:
        """Compare the backup with the present state."""
        self.manager.async_compare(self.user, backup_id)
        job = await _finish(self.manager)
        assert job["state"] == "done", job
        sections: dict[str, Any] = job["result"]["sections"]
        return sections


@pytest.fixture
async def home(
    hass: HomeAssistant,
    gateway: FakeGateway,
    admin: User,  # noqa: F811
) -> _Home:
    """Set up the parts of Home Assistant that the user interface edits."""
    config = Path(hass.config.config_dir)
    (config / "configuration.yaml").write_text(
        "automation: !include automations.yaml\n"
        "script: !include scripts.yaml\n"
        "scene: !include scenes.yaml\n"
    )
    for name, empty in (("automations", "[]"), ("scripts", "{}"), ("scenes", "[]")):
        (config / f"{name}.yaml").write_text(empty)
    blueprint = config / "blueprints/automation/demo/off.yaml"
    blueprint.parent.mkdir(parents=True)
    blueprint.write_text(BLUEPRINT)
    # The page itself is not tested here, only what the dashboards need of it.
    hass.config.skip_pip = True
    hass.config.components |= {"frontend", "onboarding"}
    await trigger.async_setup(hass)
    await condition.async_setup(hass)
    for domain in ("homeassistant", "automation", "script", "scene", "lovelace"):
        assert await async_setup_component(hass, domain, {})
    gateway.devices = [device_object(DEVICE, "D2-01-0E", friendly_id="Lamp")]
    home = _Home(hass, gateway, admin)
    await home.add_gateway()
    return home


def _automation(switch: er.RegistryEntry) -> dict[str, Any]:
    return {
        "alias": "Evening",
        "triggers": [{"trigger": "event", "event_type": "evening"}],
        "conditions": [],
        "actions": [
            {
                "action": "switch.turn_off",
                "target": {"device_id": switch.device_id},
            },
            {"action": "script.goodnight"},
        ],
        "mode": "single",
    }


def _dashboard(switch: er.RegistryEntry) -> dict[str, Any]:
    cards = [
        {"type": "tile", "entity": switch.entity_id},
        {
            "type": "button",
            "tap_action": {
                "action": "perform-action",
                "perform_action": "switch.toggle",
                "target": {"device_id": switch.device_id},
            },
        },
    ]
    return {"views": [{"title": "Home", "cards": cards}]}


async def _furnish(home: _Home) -> None:
    """Build one item of every kind around the switch."""
    switch = home.switch
    await home.rest(
        "POST",
        "script/config/goodnight",
        {"alias": "Good night", "sequence": [{"action": "switch.turn_off"}]},
    )
    await home.rest(
        "POST",
        "scene/config/1700",
        {"name": "Dark", "entities": {switch.entity_id: {"state": "off"}}},
    )
    await home.rest("POST", "automation/config/1701", _automation(switch))
    await home.rest(
        "POST",
        "automation/config/1702",
        {
            "alias": "By blueprint",
            "use_blueprint": {
                "path": "demo/off.yaml",
                "input": {"target": switch.entity_id},
            },
        },
    )
    await home.ws(
        "lovelace/dashboards/create",
        url_path="opus-home",
        title="OPUS",
        icon="mdi:home",
        mode="storage",
        require_admin=True,
    )
    await home.ws(
        "lovelace/config/save", url_path="opus-home", config=_dashboard(switch)
    )


async def _settings(home: _Home) -> dict[str, Any]:
    """Give the automation everything a user can set, and return it."""
    hass = home.hass
    floor = fr.async_get(hass).async_create("Upstairs", level=1)
    label = lr.async_get(hass).async_create("Night", icon="mdi:moon")
    area = ar.async_get(hass).async_create(
        "Hall", floor_id=floor.floor_id, labels={label.label_id}
    )
    category = cr.async_get(hass).async_create(
        scope="automation", name="Lights", icon="mdi:lamp"
    )
    registry = er.async_get(hass)
    entity_id = registry.async_get_entity_id("automation", "automation", "1701")
    assert entity_id is not None
    registry.async_update_entity(
        entity_id,
        new_entity_id="automation.my_evening",
        icon="mdi:weather-night",
        area_id=area.id,
        labels={label.label_id},
        categories={"automation": category.category_id},
        hidden_by=er.RegistryEntryHider.USER,
    )
    return _automation_settings(home)


def _automation_settings(home: _Home) -> dict[str, Any]:
    """Describe the settings by name, because the IDs may change."""
    hass = home.hass
    entry = er.async_get(hass).entities["automation.my_evening"]
    areas = ar.async_get(hass)
    assert entry.area_id is not None
    area = areas.async_get_area(entry.area_id)
    assert area is not None and area.floor_id is not None
    floor = fr.async_get(hass).async_get_floor(area.floor_id)
    assert floor is not None

    def labels(ids: set[str]) -> list[Any]:
        found = (lr.async_get(hass).async_get_label(label) for label in ids)
        return [(label.name, label.icon) for label in found if label is not None]

    category = cr.async_get(hass).async_get_category(
        scope="automation", category_id=entry.categories["automation"]
    )
    assert category is not None
    return {
        "icon": entry.icon,
        "hidden_by": entry.hidden_by,
        "labels": labels(entry.labels),
        "area": (area.name, labels(area.labels)),
        "floor": (floor.name, floor.level),
        "category": (category.name, category.icon),
    }


async def test_everything_built_around_the_gateway_comes_back(home: _Home) -> None:
    """Deleted items are created again and point to the new device."""
    await _furnish(home)
    settings = await _settings(home)
    backup_id = await home.backup()
    contents = (await home.manager.async_show(backup_id))["contents"]
    assert contents["Automations"] == ["By blueprint", "Evening"]
    assert contents["Scripts"] == ["Good night"]
    assert contents["Scenes"] == ["Dark"]
    assert contents["Blueprints"] == ["demo/off.yaml"]
    assert contents["Dashboards"] == ["OPUS"]
    assert await home.differences(backup_id) == {}

    hass = home.hass
    old = home.switch
    for path in (
        "automation/config/1701",
        "automation/config/1702",
        "script/config/goodnight",
        "scene/config/1700",
    ):
        await home.rest("DELETE", path)
    (dashboard,) = await home.ws("lovelace/dashboards/list")
    await home.ws("lovelace/dashboards/delete", dashboard_id=dashboard["id"])
    file = Path(hass.config.path("blueprints/automation/demo/off.yaml"))
    file.unlink()
    for area in list(ar.async_get(hass).async_list_areas()):
        ar.async_get(hass).async_delete(area.id)
    for floor in list(fr.async_get(hass).async_list_floors()):
        fr.async_get(hass).async_delete(floor.floor_id)
    for label in list(lr.async_get(hass).async_list_labels()):
        lr.async_get(hass).async_delete(label.label_id)
    categories = cr.async_get(hass)
    for category in list(categories.async_list_categories(scope="automation")):
        categories.async_delete(scope="automation", category_id=category.category_id)
    await home.swap_gateway()
    new = home.switch
    assert new.device_id != old.device_id
    gone = await home.differences(backup_id)
    assert set(gone) >= {
        "Areas",
        "Floors",
        "Labels",
        "Automations, scripts, scenes",
        "Blueprints",
        "Dashboards",
    }

    result = await home.restore(backup_id, overwrite=False)
    assert result["counts"]["Automations/scripts/scenes written"] == 4
    assert result["counts"]["Dashboards created"] == 1
    assert result["counts"]["Blueprints created"] == 1
    assert "switch.turn_off" in result["actions"]
    assert "switch (scene)" in result["actions"]
    assert "Dashboard 'OPUS': switch.toggle" in result["actions"]
    written = await home.rest("GET", "automation/config/1701")
    assert written == {"id": "1701", **_automation(new)}
    assert file.is_file()
    assert _automation_settings(home) == settings
    (dashboard,) = await home.ws("lovelace/dashboards/list")
    assert (dashboard["icon"], dashboard["require_admin"]) == ("mdi:home", True)
    config = await home.ws("lovelace/config", url_path="opus-home")
    assert config == _dashboard(new)
    assert await home.differences(backup_id) == {}


async def test_items_that_stayed_are_pointed_to_the_new_device(home: _Home) -> None:
    """After a swap only the dead IDs change; own edits stay."""
    await _furnish(home)
    backup_id = await home.backup()
    old = home.switch
    await home.swap_gateway()
    new = home.switch

    # Edited since the backup, but still with the old device in it.
    edited = {**_automation(old), "alias": "Edited"}
    await home.rest("POST", "automation/config/1701", edited)
    config = {**_dashboard(old), "title": "Edited"}
    await home.ws("lovelace/config/save", url_path="opus-home", config=config)

    result = await home.restore(backup_id, overwrite=False)
    assert result["counts"]["References repaired"] == 1
    assert result["counts"]["Dashboards written"] == 1
    assert len(result["references"]) == 2
    fixed = await home.rest("GET", "automation/config/1701")
    assert fixed == {"id": "1701", **_automation(new), "alias": "Edited"}
    config = await home.ws("lovelace/config", url_path="opus-home")
    assert config == {**_dashboard(new), "title": "Edited"}

    # Nothing is left to repair, and the edits are only mentioned.
    result = await home.restore(backup_id, overwrite=False)
    assert result["counts"] == {} and result["references"] == []
    changed = await home.differences(backup_id)
    assert set(changed) == {"Automations, scripts, scenes", "Dashboards"}

    # With "Overwrite" the saved versions come back.
    result = await home.restore(backup_id, overwrite=True)
    assert result["counts"] == {
        "Automations/scripts/scenes written": 1,
        "Dashboards written": 1,
    }
    written = await home.rest("GET", "automation/config/1701")
    assert written == {"id": "1701", **_automation(new)}
    assert await home.differences(backup_id) == {}


async def test_swapped_and_unusual_items_come_back(home: _Home) -> None:
    """Entity IDs in a circle, a template, a short address and an own area."""
    hass = home.hass
    registry = er.async_get(hass)
    switch = home.switch
    template = f"{{{{ states.{switch.entity_id}.state }}}}"
    await home.rest(
        "POST",
        "automation/config/1",
        {
            "alias": "Template",
            "triggers": [{"trigger": "template", "value_template": template}],
            "conditions": [],
            "actions": [],
            "mode": "single",
        },
    )
    await home.ws(
        "lovelace/dashboards/create",
        url_path="cellar",
        title="Cellar",
        mode="storage",
        allow_single_word=True,
    )
    await home.ws("lovelace/config/save", url_path="cellar", config=_dashboard(switch))
    device = next(
        e for e in registry.entities.values() if e.platform == "opus_greennet"
    ).device_id
    first, second, *_ = (
        e.entity_id
        for e in registry.entities.values()
        if e.device_id == device and e.domain == "sensor"
    )
    backup_id = await home.backup()

    # Swap two entity IDs and remove the dashboard.
    registry.async_update_entity(first, new_entity_id="sensor.way")
    registry.async_update_entity(second, new_entity_id=first)
    registry.async_update_entity("sensor.way", new_entity_id=second)
    swapped = {e.entity_id: e.unique_id for e in registry.entities.values()}
    (dashboard,) = await home.ws("lovelace/dashboards/list")
    await home.ws("lovelace/dashboards/delete", dashboard_id=dashboard["id"])
    result = await home.restore(backup_id, overwrite=False)
    # Three, because one of the two steps aside first.
    assert result["counts"] == {
        "Entities renamed": 3,
        "Dashboards created": 1,
        "Dashboards written": 1,
    }
    now = {e.entity_id: e.unique_id for e in registry.entities.values()}
    assert (now[first], now[second]) == (swapped[second], swapped[first])
    assert await home.differences(backup_id) == {}

    # After a swap of the gateway the template follows the new entity ID.
    await home.swap_gateway()
    registry.async_update_entity(home.switch.entity_id, new_entity_id="switch.taken")
    result = await home.restore(backup_id, overwrite=False)
    assert home.switch.entity_id == switch.entity_id
    assert await home.differences(backup_id) == {}
