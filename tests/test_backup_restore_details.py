"""What a restore in a real Home Assistant must not lose, mix up or hide."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import category_registry as cr
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import floor_registry as fr
from homeassistant.helpers import label_registry as lr
from homeassistant.setup import async_setup_component

from custom_components.opus_greennet.config_backup import ha_engine, manager
from custom_components.opus_greennet.config_backup.client import InternalClient
from custom_components.opus_greennet.config_backup.ha import common
from custom_components.opus_greennet.config_backup.ha_engine import Restorer
from tests.test_backup_restore_home import (
    _automation,
    _dashboard,
    _furnish,
    _Home,
    home,
)
from tests.test_config_backup import _finish, _last, admin, custom_helper

__all__ = ["admin", "custom_helper", "home"]


async def _backup(home: _Home, *, everything: bool = False) -> tuple[str, list[str]]:
    """Back up; return the ID and what the user is told."""
    home.manager.async_create(home.user, everything=everything)
    job = await _finish(home.manager)
    assert job["state"] == "done", job
    return job["result"]["backup_id"], job["result"]["warnings"]


def _saved(home: _Home, backup_id: str) -> dict[str, Any]:
    content: dict[str, Any] = json.loads(home.manager.store.read(backup_id))
    return content


async def _run(
    home: _Home, backup_id: str, *, apply: bool, overwrite: bool = False
) -> dict[str, Any]:
    home.manager.async_restore(
        home.user,
        backup_id,
        apply=apply,
        overwrite=overwrite,
        check_id=_last(home.manager) if home.manager.job else None,
    )
    job = await _finish(home.manager)
    await home.hass.async_block_till_done()
    return job


async def _both(
    home: _Home, backup_id: str, *, overwrite: bool = False
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Check and restore; return both results."""
    results = []
    for apply in (False, True):
        job = await _run(home, backup_id, apply=apply, overwrite=overwrite)
        assert job["state"] == "done" and not job["result"]["errors"], job
        results.append(job["result"])
    checked, restored = results
    return checked, restored


async def _flow(home: _Home, domain: str, *steps: dict[str, Any]) -> str:
    """Create a helper through its dialog and return the ID of its entry."""
    answer = await home.rest("POST", "config_entries/flow", {"handler": domain})
    for step in steps:
        path = f"config_entries/flow/{answer['flow_id']}"
        answer = await home.rest("POST", path, step)
    await home.hass.async_block_till_done()
    assert answer["type"] == "create_entry", answer
    entry_id: str = answer["result"]["entry_id"]
    return entry_id


async def _template(home: _Home, name: str, *, suffix: str = "") -> str:
    state = f"{{{{ is_state('{home.switch.entity_id}', 'on') }}}}{suffix}"
    return await _flow(
        home, "template", {"next_step_id": "sensor"}, {"name": name, "state": state}
    )


def _templates(home: _Home) -> dict[str, str]:
    """Return the state template of every template helper by its entity ID."""
    registry = er.async_get(home.hass)
    return {
        registered.entity_id: entry.options["state"]
        for entry in home.hass.config_entries.async_entries("template")
        for registered in er.async_entries_for_config_entry(registry, entry.entry_id)
    }


async def _rename(home: _Home, old: str, new: str) -> None:
    er.async_get(home.hass).async_update_entity(old, new_entity_id=new)
    await home.hass.async_block_till_done()


# -- helpers -------------------------------------------------------------------------


@pytest.mark.parametrize("overwrite", [False, True])
async def test_a_helper_with_the_id_of_a_missing_one_keeps_its_values(
    home: _Home, overwrite: bool
) -> None:
    """The one that is there moves back to its own ID, then the other is created."""
    first = await _template(home, "Aaa", suffix="1")
    await _template(home, "Bbb", suffix="2")
    assert await async_setup_component(home.hass, "input_number", {})
    for name, low in (("one", 0), ("two", 20)):
        await home.ws("input_number/create", name=name, min=low, max=low + 10)
    backup_id, _ = await _backup(home, everything=True)
    templates = _templates(home)
    numbers = await home.ws("input_number/list")

    await home.hass.config_entries.async_remove(first)
    await _rename(home, "sensor.bbb", "sensor.aaa")
    await home.ws("input_number/delete", input_number_id="one")
    await home.hass.async_block_till_done()
    await _rename(home, "input_number.two", "input_number.one")

    checked, restored = await _both(home, backup_id, overwrite=overwrite)
    assert checked["counts"] == restored["counts"]
    assert restored["counts"] == {"Entities renamed": 2, "Helpers created": 2}
    assert restored["manual"] == []
    assert _templates(home) == templates
    present = await home.ws("input_number/list")
    assert sorted(present, key=lambda n: n["id"]) == sorted(
        numbers, key=lambda n: n["id"]
    )
    for name in ("one", "two"):
        entry = er.async_get(home.hass).entities[f"input_number.{name}"]
        assert entry.unique_id == name
    assert await home.differences(backup_id) == {}


async def test_a_helper_whose_id_is_taken_is_created_once(home: _Home) -> None:
    """It gets another ID, the check says so, and no copies pile up."""
    entry_id = await _template(home, "Avg")
    backup_id, _ = await _backup(home)
    await home.hass.config_entries.async_remove(entry_id)
    registry = er.async_get(home.hass)
    registry.async_get_or_create("sensor", "other", "1", suggested_object_id="avg")
    checked, restored = await _both(home, backup_id)
    assert checked["counts"] == restored["counts"] == {"Helpers created": 1}
    assert "the ID sensor.avg is already taken" in checked["manual"][0]
    for _ in range(2):
        assert (await _both(home, backup_id))[1]["counts"] == {}
        assert list(_templates(home)) == ["sensor.avg_2"]


async def test_a_restored_helper_is_found_again_after_renaming(home: _Home) -> None:
    """Its entry has a new ID by then, so title and content tell."""
    entry_id = await _template(home, "Avg")
    assert await async_setup_component(home.hass, "input_boolean", {})
    await home.ws("input_boolean/create", name="Holiday")
    registry = er.async_get(home.hass)
    backup_id, _ = await _backup(home, everything=True)
    await home.hass.config_entries.async_remove(entry_id)
    await _both(home, backup_id)
    await _rename(home, "sensor.avg", "sensor.mine")
    await _rename(home, "input_boolean.holiday", "input_boolean.mine")
    _, restored = await _both(home, backup_id)
    assert restored["counts"] == {"Entities renamed": 2}
    assert list(_templates(home)) == ["sensor.avg"]
    assert "input_boolean.holiday" in registry.entities


async def test_an_interrupted_restore_can_be_repeated(home: _Home) -> None:
    """A helper that was created but not yet named is not created twice."""
    entry_id = await _template(home, "Avg")
    await _rename(home, "sensor.avg", "sensor.custom")
    backup_id, _ = await _backup(home)
    await home.hass.config_entries.async_remove(entry_id)
    er.async_get(home.hass).deleted_entities.clear()
    await _run(home, backup_id, apply=False)
    adopt = Restorer.adopt_entity

    async def stop(self: Restorer, current: Any, saved: Any, label: str) -> None:
        if "Avg" in label and not self.dry_run:
            raise RuntimeError("power cut")
        await adopt(self, current, saved, label)

    with patch.object(Restorer, "adopt_entity", stop):
        assert (await _run(home, backup_id, apply=True))["state"] == "failed"
    _, restored = await _both(home, backup_id)
    assert restored["counts"] == {"Entities renamed": 1}
    assert list(_templates(home)) == ["sensor.custom"]


async def test_options_that_only_exist_later_are_restored(home: _Home) -> None:
    """The dialog that creates a trend does not ask for its fine settings."""
    entry_id = await _flow(home, "trend", {"name": "T", "entity_id": "sensor.x"}, {})
    options = "config_entries/options/flow/{}"
    form = await home.rest("POST", "config_entries/options/flow", {"handler": entry_id})
    fine = {"max_samples": 50, "min_samples": 3, "min_gradient": 0.7}
    await home.rest("POST", options.format(form["flow_id"]), fine)
    await home.hass.async_block_till_done()
    entry = home.hass.config_entries.async_get_entry(entry_id)
    assert entry is not None
    wanted = dict(entry.options)
    backup_id, _ = await _backup(home, everything=True)
    await home.hass.config_entries.async_remove(entry_id)
    _, restored = await _both(home, backup_id)
    assert restored["counts"] == {"Helpers created": 1, "Helpers updated": 1}
    (entry,) = home.hass.config_entries.async_entries("trend")
    assert dict(entry.options) == wanted
    assert await home.differences(backup_id) == {}


async def test_a_helper_with_hidden_settings_is_named(
    home: _Home,
    custom_helper: str,  # noqa: F811
) -> None:
    """Such as a one-time password, whose key no dialog shows again."""
    flows = home.hass.config_entries.flow
    data = {"name": "O", "token": "hidden-key"}
    await flows.async_init(custom_helper, context={"source": "user"}, data=data)
    await home.hass.async_block_till_done()
    backup_id, warnings = await _backup(home, everything=True)
    assert warnings == ["The options of helper 'O' (my_helper) could not be read."]
    assert "hidden-key" not in json.dumps(_saved(home, backup_id))
    (entry,) = home.hass.config_entries.async_entries(custom_helper)
    await home.hass.config_entries.async_remove(entry.entry_id)
    checked, _ = await _both(home, backup_id)
    assert "the options are missing in the backup" in checked["manual"][0]
    assert home.hass.config_entries.async_entries(custom_helper) == []


# -- automations and scripts ---------------------------------------------------------


async def test_an_automation_that_was_off_stays_off(home: _Home) -> None:
    """A new automation starts switched on, so it is switched off again."""
    await _furnish(home)
    registry = er.async_get(home.hass)
    entity_id = registry.async_get_entity_id("automation", "automation", "1701")
    target = {"entity_id": entity_id}
    call = home.hass.services.async_call
    await call("automation", "turn_off", target, blocking=True)
    backup_id, _ = await _backup(home)
    records = {c["key"]: c.get("enabled") for c in _saved(home, backup_id)["configs"]}
    assert records["1701"] is False and records["1702"] is True
    await home.rest("DELETE", "automation/config/1701")
    await home.hass.async_block_till_done()
    registry.deleted_entities.clear()
    checked, restored = await _both(home, backup_id)
    for result in (checked, restored):
        assert result["counts"]["Automations turned off"] == 1
    assert entity_id is not None
    state = home.hass.states.get(entity_id)
    assert state is not None and state.state == "off"


async def test_a_renamed_script_is_found_by_its_service(home: _Home) -> None:
    """An automation calls it by its key, not by the ID of the entity."""
    await home.rest(
        "POST", "script/config/goodnight", {"alias": "Good night", "sequence": []}
    )
    await home.rest("POST", "automation/config/1701", _automation(home.switch))
    registry = er.async_get(home.hass)
    entity_id = registry.async_get_entity_id("script", "script", "goodnight")
    assert entity_id is not None
    await _rename(home, entity_id, "script.bedtime")
    backup_id, _ = await _backup(home)
    names = {c["entity_id"] for c in _saved(home, backup_id)["configs"]}
    assert names == {"automation.evening", "script.bedtime"}


async def test_what_cannot_be_saved_is_named(home: _Home) -> None:
    """Helpers in YAML, automations in packages and files with secrets."""
    yaml = {
        "input_boolean": {"holiday": {"name": "Holiday"}},
        "automation": [
            {"id": "77", "alias": "In a package", "triggers": [], "actions": []}
        ],
    }
    assert await async_setup_component(home.hass, "input_boolean", yaml)
    automation = _automation(home.switch)
    automation["conditions"] = [
        {"condition": "state", "entity_id": "input_boolean.holiday", "state": "on"}
    ]
    await home.rest("POST", "automation/config/1701", automation)
    registry = er.async_get(home.hass)
    for key, name in (("77", "package"), ("78", "deleted")):
        registry.async_get_or_create(
            "automation", "automation", key, suggested_object_id=name
        )
    home.hass.states.async_set("automation.package", "on")
    _, warnings = await _backup(home)
    assert len(warnings) == 2
    assert "does not edit" in warnings[0]
    assert warnings[0].endswith("automation.package")
    assert "input_boolean.holiday is defined in YAML" in warnings[1]

    file = Path(home.hass.config.path("automations.yaml"))
    unreadable = "\n- id: '99'\n  alias: x\n  triggers: []\n  actions: !secret foo\n"
    file.write_text(file.read_text() + unreadable)
    _, warnings = await _backup(home)
    assert "could not read them (HTTP 500)" in warnings[0]
    assert "automation.evening" in warnings[0]


# -- dashboards ----------------------------------------------------------------------


async def test_all_dashboards_and_areas_follow_the_new_ids(home: _Home) -> None:
    """Also a dashboard that is not in the backup, and an area card."""
    await _furnish(home)
    areas = ar.async_get(home.hass)
    area = areas.async_create("Hall")
    areas.async_update(area.id, name="Corridor")
    config = _dashboard(home.switch)
    config["views"][0]["cards"].append({"type": "area", "area": area.id})
    await home.ws("lovelace/config/save", url_path="opus-home", config=config)
    backup_id, _ = await _backup(home)
    await home.ws(
        "lovelace/dashboards/create", url_path="new-one", title="New", mode="storage"
    )
    await home.ws(
        "lovelace/config/save", url_path="new-one", config=_dashboard(home.switch)
    )
    await home.ws(
        "lovelace/dashboards/create", url_path="empty-one", title="E", mode="storage"
    )
    saved_id = next(
        dash["id"]
        for dash in await home.ws("lovelace/dashboards/list")
        if dash["url_path"] == "opus-home"
    )
    await home.ws("lovelace/dashboards/delete", dashboard_id=saved_id)
    areas.async_delete(area.id)
    old = home.switch.device_id
    await home.swap_gateway()
    checked, restored = await _both(home, backup_id)
    assert checked["references"] == restored["references"]
    assert "Dashboard 'New'" in "\n".join(checked["references"])
    new = await home.ws("lovelace/config", url_path="new-one")
    assert new == _dashboard(home.switch) and home.switch.device_id != old
    config = await home.ws("lovelace/config", url_path="opus-home")
    (created,) = areas.async_list_areas()
    assert created.id != area.id
    assert config["views"][0]["cards"][-1] == {"type": "area", "area": created.id}
    assert await home.differences(backup_id) == {"Dashboards": ["+ New"]}


# -- comparing and overwriting -------------------------------------------------------


async def test_every_shown_difference_can_be_set_back(home: _Home) -> None:
    """Floors, areas, labels, categories, titles and options."""
    hass = home.hass
    await _furnish(home)
    entry_id = await _template(home, "Avg")
    floors, areas = fr.async_get(hass), ar.async_get(hass)
    labels, categories = lr.async_get(hass), cr.async_get(hass)
    one, two = (floors.async_create(name, level=1) for name in ("One", "Two"))
    label = labels.async_create("Night", icon="mdi:moon")
    area = areas.async_create(
        "Hall", floor_id=one.floor_id, icon="mdi:a", labels={label.label_id}
    )
    category = categories.async_create(scope="automation", name="Lights", icon="mdi:l")
    registry = er.async_get(hass)
    registry.async_update_entity(
        "automation.evening",
        area_id=area.id,
        categories={"automation": category.category_id},
    )
    backup_id, _ = await _backup(home)

    entry = hass.config_entries.async_get_entry(entry_id)
    assert entry is not None
    hass.config_entries.async_update_entry(entry, title="Other")
    switch = home.switch.entity_id
    registry.async_update_entity_options(switch, "switch", {"x": 1})
    floors.async_update(one.floor_id, level=5, icon="mdi:b", aliases={"First"})
    areas.async_update(area.id, floor_id=two.floor_id, icon=None, labels=set())
    labels.async_update(label.label_id, color="red", icon=None)
    categories.async_update(
        scope="automation", category_id=category.category_id, icon="mdi:x"
    )
    (dash,) = await home.ws("lovelace/dashboards/list")
    changes = {"title": "X", "require_admin": False, "icon": "mdi:y"}
    await home.ws("lovelace/dashboards/update", dashboard_id=dash["id"], **changes)

    changed = await home.differences(backup_id)
    assert set(changed) >= {
        "Areas",
        "Dashboards",
        "Entities",
        "Floors",
        "Helpers",
        "Labels",
    }
    # Without "Overwrite" the user's own changes stay.
    assert (await _both(home, backup_id))[1]["counts"] == {}
    checked, restored = await _both(home, backup_id, overwrite=True)
    assert checked["counts"] == restored["counts"]
    assert restored["counts"] == {
        "Floors, labels, categories, areas updated": 4,
        "Entity options set": 1,
        "Helpers updated": 1,
        "Dashboards written": 1,
    }
    assert await home.differences(backup_id) == {}
    assert "switch" not in home.switch.options
    floor = floors.async_get_floor(one.floor_id)
    assert floor is not None and (floor.level, floor.aliases) == (1, set())
    found = categories.async_get_category(
        scope="automation", category_id=category.category_id
    )
    assert found is not None and found.icon == "mdi:l"


async def test_a_comparison_names_the_change_and_not_what_hangs_on_it(
    home: _Home,
) -> None:
    """An edit or a new entity ID does not make other items look lost."""
    assert await async_setup_component(home.hass, "input_boolean", {})
    await home.ws("input_boolean/create", name="Holiday")
    await _furnish(home)
    automation = _automation(home.switch)
    automation["conditions"] = [
        {"condition": "state", "entity_id": "input_boolean.holiday", "state": "on"}
    ]
    await home.rest("POST", "automation/config/1701", automation)
    backup_id, _ = await _backup(home)
    # The automation has nothing to do with the gateway any more.
    edited = {**automation, "actions": []}
    await home.rest("POST", "automation/config/1701", edited)
    assert await home.differences(backup_id) == {
        "Automations, scripts, scenes": ["~ automation.evening"]
    }
    await home.rest("POST", "automation/config/1701", automation)
    await _rename(home, "input_boolean.holiday", "input_boolean.away")
    assert await home.differences(backup_id) == {
        "Entities": [
            "~ input_boolean.holiday: entity_id 'input_boolean.holiday' -> "
            "'input_boolean.away'"
        ]
    }


async def test_a_comparison_says_what_it_could_not_read(home: _Home) -> None:
    """Otherwise an automation would only look deleted."""
    await _furnish(home)
    backup_id, _ = await _backup(home)
    file = Path(home.hass.config.path("automations.yaml"))
    file.write_text(file.read_text() + "\n- id: '99'\n  alias: !secret foo\n")
    home.manager.async_compare(home.user, backup_id)
    job = await _finish(home.manager)
    assert "could not read them (HTTP 500)" in "\n".join(job["lines"])
    assert job["result"]["sections"] == {}
    # The other way round: it was not readable when the backup was made.
    unread, _ = await _backup(home)
    file.write_text(file.read_text().replace("!secret foo", "Foo"))
    shown = json.dumps(await home.differences(unread))
    assert '"+ automation.' not in shown


async def test_a_comparison_names_changed_categories(home: _Home) -> None:
    """By name, because the ID can change."""
    await _furnish(home)
    categories, registry = cr.async_get(home.hass), er.async_get(home.hass)
    lights = categories.async_create(scope="automation", name="Lights")
    evening = "automation.evening"
    chosen = {"automation": lights.category_id}
    registry.async_update_entity(evening, categories=chosen)
    backup_id, _ = await _backup(home)
    assert await home.differences(backup_id) == {}
    registry.async_update_entity(evening, categories={})
    categories.async_update(
        scope="automation", category_id=lights.category_id, name="Lamps"
    )
    assert await home.differences(backup_id) == {
        "Categories": ["+ Lamps", "- Lights"],
        "Entities": [f"~ {evening}: categories {{'automation': 'Lights'}} -> {{}}"],
    }
    await _both(home, backup_id, overwrite=True)
    assert await home.differences(backup_id) == {}


# -- what belongs to the gateway without naming it -----------------------------------

ROOM_BLUEPRINT = """
blueprint:
  name: Room off
  domain: automation
  input:
    place:
      name: Where
      input:
        room:
          selector:
            area:
    note:
      selector:
        text:
triggers:
  - trigger: event
    event_type: evening
actions:
  - action: switch.turn_off
    target:
      area_id: !input room
"""


def _by_target(**target: Any) -> dict[str, Any]:
    return {
        "alias": "By target",
        "triggers": [{"trigger": "event", "event_type": "x"}],
        "conditions": [],
        "actions": [{"action": "switch.turn_off", "target": target}],
        "mode": "single",
    }


async def _rooms(home: _Home) -> dict[str, str]:
    """Put the switch into an area on a floor and give it a label."""
    floor = fr.async_get(home.hass).async_create("Upstairs")
    label = lr.async_get(home.hass).async_create("Quiet")
    area = ar.async_get(home.hass).async_create("Hall", floor_id=floor.floor_id)
    dr.async_get(home.hass).async_update_device(
        home.switch.device_id, area_id=area.id, labels={label.label_id}
    )
    file = Path(home.hass.config.path("blueprints/automation/demo/room.yaml"))
    file.write_text(ROOM_BLUEPRINT)
    return {
        "area_id": area.id,
        "floor_id": floor.floor_id,
        "label_id": label.label_id,
    }


async def test_an_automation_for_a_room_belongs_to_what_is_in_it(home: _Home) -> None:
    """By area, floor or label, also through a blueprint; not one next door."""
    places = await _rooms(home)
    ar.async_get(home.hass).async_create("Cellar")
    for key, value in places.items():
        config = _by_target(**{key: [value]})
        await home.rest("POST", f"automation/config/{key}", config)
    await home.rest("POST", "automation/config/other", _by_target(area_id="cellar"))
    for key, room in (("in", "hall"), ("out", "cellar")):
        used = {"path": "demo/room.yaml", "input": {"room": room, "note": "hall"}}
        config = {"alias": key, "use_blueprint": used}
        await home.rest("POST", f"automation/config/{key}", config)
    backup_id, _ = await _backup(home)
    keys = {config["key"] for config in _saved(home, backup_id)["configs"]}
    assert keys == {*places, "in"}


async def test_a_helper_that_is_only_on_a_dashboard_is_saved(home: _Home) -> None:
    """Also if the dashboards themselves are left out; scripts are not."""
    assert await async_setup_component(home.hass, "input_boolean", {})
    await home.ws("input_boolean/create", name="Holiday")
    await _furnish(home)
    script = {"alias": "Other", "sequence": [{"action": "notify.x"}]}
    await home.rest("POST", "script/config/other", script)
    config = _dashboard(home.switch)
    for entity in ("input_boolean.holiday", "script.other", "sun.sun"):
        config["views"][0]["cards"].append({"type": "tile", "entity": entity})
    await home.ws("lovelace/config/save", url_path="opus-home", config=config)
    for skip in ([], ["dashboards"]):
        home.manager.async_create(home.user, everything=False, skip=skip)
        job = await _finish(home.manager)
        saved = _saved(home, job["result"]["backup_id"])
        (helper,) = saved["storage_helpers"]
        assert helper["entity_id"] == "input_boolean.holiday"
        assert len(saved["dashboards"]) == (0 if skip else 1)
        assert "other" not in {config["key"] for config in saved["configs"]}


async def test_automations_follow_an_area_with_a_new_id(home: _Home) -> None:
    """In a target and as the input of a blueprint; the check names it."""
    places = await _rooms(home)
    areas = ar.async_get(home.hass)
    areas.async_update(places["area_id"], name="Corridor")
    stays = _by_target(area_id="hall", entity_id=home.switch.entity_id)
    await home.rest("POST", "automation/config/stays", stays)
    for key in ("kept", "gone"):
        used = {"path": "demo/room.yaml", "input": {"room": "hall", "note": "hall"}}
        config = {"alias": key, "use_blueprint": used}
        await home.rest("POST", f"automation/config/{key}", config)
    backup_id, _ = await _backup(home)
    areas.async_delete("hall")
    await home.rest("DELETE", "automation/config/gone")
    checked, restored = await _both(home, backup_id)
    assert checked["references"] == restored["references"]
    assert sorted(restored["references"]) == [
        "automation 'By target': hall → corridor",
        "automation 'kept': hall → corridor",
    ]
    config = await home.rest("GET", "automation/config/stays")
    assert config["actions"][0]["target"]["area_id"] == "corridor"
    for key in ("kept", "gone"):
        config = await home.rest("GET", f"automation/config/{key}")
        expected = {"room": "corridor", "note": "hall"}
        assert config["use_blueprint"]["input"] == expected
    assert await home.differences(backup_id) == {}


# -- what cannot be written ----------------------------------------------------------


async def test_an_automation_that_does_not_appear_is_an_error(home: _Home) -> None:
    """The file is written, but nothing includes it."""
    await _furnish(home)
    backup_id, _ = await _backup(home)
    await home.rest("DELETE", "automation/config/1701")
    configuration = Path(home.hass.config.path("configuration.yaml"))
    text = configuration.read_text()
    configuration.write_text(text.replace("!include automations.yaml", "[]"))
    with patch.object(common, "REGISTRY_WAIT_SECONDS", 0):
        await _run(home, backup_id, apply=False)
        job = await _run(home, backup_id, apply=True)
    (error,) = job["result"]["errors"]
    assert "does not load it" in error and "automations.yaml" in error
    assert job["result"]["counts"] == {}


async def test_a_blueprint_that_cannot_be_read_is_left_to_the_user(
    home: _Home,
) -> None:
    """It is there, so only "Overwrite" may replace it."""
    await _furnish(home)
    backup_id, _ = await _backup(home)
    file = Path(home.hass.config.path("blueprints/automation/demo/off.yaml"))
    before = file.read_text()
    file.write_text("blueprint: [")
    home.hass.data["blueprint"]["automation"]._blueprints.clear()
    checked, restored = await _both(home, backup_id)
    assert checked["counts"] == restored["counts"] == {}
    assert checked["manual"] == restored["manual"]
    assert "cannot read it" in checked["manual"][0]
    await _both(home, backup_id, overwrite=True)
    assert ha_engine.same_yaml(before, file.read_text(), manager._load_blueprint)


async def test_yaml_with_an_old_device_is_named(home: _Home) -> None:
    """Home Assistant does not write there, so the user has to."""
    old = home.switch.device_id
    configuration = Path(home.hass.config.path("configuration.yaml"))
    configuration.write_text(
        configuration.read_text() + "automation manual:\n"
        "  - id: manual\n    alias: Manual\n"
        "    triggers: [{trigger: event, event_type: q}]\n"
        "    actions: [{action: switch.turn_off, target: {device_id: "
        f"{old}}}}}]\n"
    )
    await home.ws("call_service", domain="automation", service="reload")
    backup_id, _ = await _backup(home)
    await home.swap_gateway()
    checked, restored = await _both(home, backup_id)
    for result in (checked, restored):
        (line,) = (text for text in result["manual"] if "YAML" in text)
        assert "automation.manual" in line
        assert f"{old} → {home.switch.device_id}" in line


async def test_the_state_is_set_after_the_content(home: _Home) -> None:
    """If the content is refused, the present one is not turned on."""
    await _furnish(home)
    backup_id, _ = await _backup(home)
    evening = "automation.evening"
    changed = {**_automation(home.switch), "mode": "queued"}
    await home.rest("POST", "automation/config/1701", changed)
    await home.ws(
        "call_service",
        domain="automation",
        service="turn_off",
        target={"entity_id": evening},
    )
    real = InternalClient.rest

    async def refuse(self: Any, method: str, path: str, body: Any = None) -> Any:
        if method == "POST" and path.endswith("/1701"):
            return 500, "no"
        return await real(self, method, path, body)

    await _run(home, backup_id, apply=False, overwrite=True)
    with patch.object(InternalClient, "rest", refuse):
        job = await _run(home, backup_id, apply=True, overwrite=True)
    assert len(job["result"]["errors"]) == 1 and job["result"]["counts"] == {}
    assert home.hass.states.is_state(evening, "off")

    _, restored = await _both(home, backup_id, overwrite=True)
    assert restored["counts"] == {
        "Automations turned on": 1,
        "Automations/scripts/scenes written": 1,
    }
    assert home.hass.states.is_state(evening, "on")
    assert await home.differences(backup_id) == {}


async def test_what_else_differs_on_a_repaired_dashboard_is_said(home: _Home) -> None:
    """The references are repaired, the user's own cards stay."""
    await _furnish(home)
    backup_id, _ = await _backup(home)
    config = _dashboard(home.switch)
    config["views"][0]["cards"].append({"type": "clock"})
    await home.ws("lovelace/config/save", url_path="opus-home", config=config)
    await home.swap_gateway()
    await _both(home, backup_id)
    assert home.manager.job is not None
    lines = "\n".join(home.manager.job["lines"])
    assert "Dashboard 'OPUS' differs from the backup" in lines


async def test_a_renamed_helper_is_not_different_after_a_restore(home: _Home) -> None:
    """Its options keep the first name, and that is another one then."""
    entry_id = await _template(home, "First")
    entry = home.hass.config_entries.async_get_entry(entry_id)
    assert entry is not None
    home.hass.config_entries.async_update_entry(entry, title="Second")
    backup_id, _ = await _backup(home)
    await home.hass.config_entries.async_remove(entry_id)
    await _both(home, backup_id)
    assert await home.differences(backup_id) == {}
