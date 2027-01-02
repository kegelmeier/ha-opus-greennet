"""A restore must not take one thing for another that looks the same."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from homeassistant.components.automation import DATA_COMPONENT
from homeassistant.components.lovelace.const import LOVELACE_DATA
from homeassistant.components.lovelace.dashboard import LovelaceYAML
from homeassistant.config_entries import ConfigEntry
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import floor_registry as fr
from homeassistant.helpers import label_registry as lr
from homeassistant.helpers import restore_state
from homeassistant.setup import async_setup_component

from custom_components.opus_greennet.config_backup.ha_engine import Restorer
from tests.test_backup_restore_details import (
    _backup,
    _both,
    _flow,
    _rename,
    _run,
    _template,
    _templates,
)
from tests.test_backup_restore_home import _automation, _furnish, _Home, home
from tests.test_config_backup import _finish, admin

__all__ = ["admin", "home"]

EVENING = "automation.evening"
UPDATED = "Floors, labels, categories, areas updated"


async def _same(
    home: _Home, backup_id: str, *, overwrite: bool = False
) -> dict[str, Any]:
    """Check and restore; both must say the same. Return the result."""
    checked, restored = await _both(home, backup_id, overwrite=overwrite)
    assert checked["counts"] == restored["counts"]
    assert checked["manual"] == restored["manual"]
    return restored


async def _interrupt(home: _Home, backup_id: str, step: str) -> None:
    """Restore, but stop when it first comes to this step."""
    await _run(home, backup_id, apply=False)
    original: Callable[..., Awaitable[Any]] = getattr(Restorer, step)

    async def stop(self: Restorer, *args: Any, **kwargs: Any) -> Any:
        if not self.dry_run:
            raise RuntimeError("power cut")
        return await original(self, *args, **kwargs)

    with patch.object(Restorer, step, stop):
        assert (await _run(home, backup_id, apply=True))["state"] == "failed"


def _names(home: _Home) -> dict[str, str]:
    areas = ar.async_get(home.hass)
    return {area.id: area.name for area in areas.async_list_areas()}


def _state(home: _Home, entity_id: str) -> str:
    state = home.hass.states.get(entity_id)
    assert state is not None
    return state.state


def _entry(home: _Home, entry_id: str) -> ConfigEntry:
    entry = home.hass.config_entries.async_get_entry(entry_id)
    assert entry is not None
    return entry


async def _set_options(home: _Home, entry_id: str, *steps: dict[str, Any]) -> None:
    path = "config_entries/options/flow"
    form = await home.rest("POST", path, {"handler": entry_id})
    for step in steps:
        await home.rest("POST", f"{path}/{form['flow_id']}", step)
    await home.hass.async_block_till_done()


async def _turn(home: _Home, service: str) -> None:
    target = {"entity_id": EVENING}
    await home.hass.services.async_call("automation", service, target, blocking=True)


async def _lines(home: _Home, backup_id: str) -> str:
    return "\n".join((await _run(home, backup_id, apply=False))["lines"])


# -- helpers -------------------------------------------------------------------------


async def test_helpers_with_the_same_title_stay_apart(home: _Home) -> None:
    """Also after a restore, when all of them have new entries."""
    entries = [await _template(home, "Same", suffix=n) for n in "123"]
    backup_id, _ = await _backup(home)
    templates = _templates(home)
    for entry_id in entries:
        await home.hass.config_entries.async_remove(entry_id)
    assert (await _same(home, backup_id))["counts"] == {"Helpers created": 3}
    assert _templates(home) == templates

    registry = er.async_get(home.hass)
    first = registry.entities["sensor.same"].config_entry_id
    assert first is not None
    await home.hass.config_entries.async_remove(first)
    assert await home.differences(backup_id) == {
        "Entities": ["- sensor.same"],
        "Helpers": ["- Same (template)"],
    }
    assert (await _same(home, backup_id))["counts"] == {"Helpers created": 1}
    assert _templates(home) == templates


@pytest.mark.parametrize("overwrite", [False, True])
async def test_a_helper_that_is_not_in_the_backup_is_left_alone(
    home: _Home, overwrite: bool
) -> None:
    """It has the same title or the same values as one that is gone."""

    async def template(state: str) -> str:
        values = {"name": "Mode", "state": state}
        return await _flow(home, "template", {"next_step_id": "sensor"}, values)

    saved = await template("{{ now().hour }}")
    await template("{{ 'mine' }}")
    assert await async_setup_component(home.hass, "input_boolean", {})
    for _ in range(2):
        await home.ws("input_boolean/create", name="Guest")
    automation = _automation(home.switch)
    automation["conditions"] = [
        {"condition": "state", "entity_id": name, "state": "on"}
        for name in ("sensor.mode", "input_boolean.guest")
    ]
    await home.rest("POST", "automation/config/1701", automation)
    backup_id, _ = await _backup(home)
    templates = _templates(home)

    await home.hass.config_entries.async_remove(saved)
    await home.ws("input_boolean/delete", input_boolean_id="guest")
    await home.hass.async_block_till_done()
    result = await _same(home, backup_id, overwrite=overwrite)
    assert result["counts"] == {"Helpers created": 2} and result["manual"] == []
    assert _templates(home) == templates
    present = await home.ws("input_boolean/list")
    assert {item["id"] for item in present} == {"guest", "guest_2"}
    for name in ("guest", "guest_2"):
        entity = er.async_get(home.hass).entities[f"input_boolean.{name}"]
        assert entity.unique_id == name


async def test_a_changed_namesake_is_left_to_the_user(home: _Home) -> None:
    """It may be the restored one, or not: nobody but the user can tell."""
    entry_id = await _template(home, "Avg")
    backup_id, _ = await _backup(home)
    await home.hass.config_entries.async_remove(entry_id)
    await _template(home, "Avg", suffix="changed")
    await _rename(home, "sensor.avg", "sensor.mine")
    templates = _templates(home)
    result = await _same(home, backup_id, overwrite=True)
    assert result["counts"] == {}
    assert "there is another one with this title" in result["manual"][0]
    assert _templates(home) == templates


async def test_a_helper_whose_id_belongs_to_yaml_is_named(home: _Home) -> None:
    """The user has to know that it is not back."""
    assert await async_setup_component(home.hass, "input_boolean", {})
    await home.ws("input_boolean/create", name="Guest")
    backup_id, _ = await _backup(home, everything=True)
    await home.ws("input_boolean/delete", input_boolean_id="guest")
    await home.hass.async_block_till_done()
    er.async_get(home.hass).async_get_or_create(
        "input_boolean", "other", "9", suggested_object_id="guest"
    )
    result = await _same(home, backup_id)
    assert result["counts"] == {}
    assert "input_boolean.guest already exists" in result["manual"][0]


async def test_all_steps_of_the_options_are_set_back(home: _Home) -> None:
    """A thermostat asks for its presets on a second page."""
    climate = "sensor.temp"
    home.hass.states.async_set(climate, "20", {"device_class": "temperature"})
    first = {
        "ac_mode": False,
        "target_sensor": climate,
        "heater": home.switch.entity_id,
        "cold_tolerance": 0.3,
        "hot_tolerance": 0.3,
    }
    entry_id = await _flow(
        home, "generic_thermostat", {"name": "T", **first}, {"eco_temp": 17}
    )
    wanted = dict(_entry(home, entry_id).options)
    backup_id, _ = await _backup(home)
    for page, presets in (
        ({**first, "cold_tolerance": 1.5}, {"eco_temp": 17}),
        (first, {"eco_temp": 17, "away_temp": 10}),
        (first, {}),
    ):
        await _set_options(home, entry_id, page, presets)
        assert await home.differences(backup_id) == {
            "Helpers": ["~ T (generic_thermostat)"]
        }
        lines = await _lines(home, backup_id)
        assert "'T' (generic_thermostat) differs from the backup" in lines
        result = await _same(home, backup_id, overwrite=True)
        assert result["counts"] == {"Helpers updated": 1} and not result["manual"]
        assert dict(_entry(home, entry_id).options) == wanted


async def test_missing_options_are_named_after_an_interruption(home: _Home) -> None:
    """Without "Overwrite" they stay missing, but the check says so."""
    entry_id = await _flow(home, "trend", {"name": "T", "entity_id": "sensor.x"}, {})
    fine = {"max_samples": 50, "min_samples": 3, "min_gradient": 0.7}
    await _set_options(home, entry_id, fine)
    wanted = dict(_entry(home, entry_id).options)
    backup_id, _ = await _backup(home, everything=True)
    await home.hass.config_entries.async_remove(entry_id)
    await _interrupt(home, backup_id, "complete_options")
    assert "'T' (trend) differs from the backup" in await _lines(home, backup_id)
    assert (await _same(home, backup_id))["counts"] == {}
    await _same(home, backup_id, overwrite=True)
    (entry,) = home.hass.config_entries.async_entries("trend")
    assert dict(entry.options) == wanted


async def test_the_check_knows_that_a_wrapped_switch_is_renamed(home: _Home) -> None:
    """Home Assistant changes the helper along with it: nothing to report."""
    values = {
        "entity_id": home.switch.entity_id,
        "target_domain": "light",
        "invert": False,
    }
    await _flow(home, "switch_as_x", values)
    backup_id, _ = await _backup(home)
    await _rename(home, home.switch.entity_id, "switch.other")
    result = await _same(home, backup_id, overwrite=True)
    assert result["counts"] == {"Entities renamed": 1} and result["manual"] == []
    assert await home.differences(backup_id) == {}


# -- areas ---------------------------------------------------------------------------


async def test_an_area_with_the_name_of_a_deleted_one_is_not_that_one(
    home: _Home,
) -> None:
    """Otherwise the devices of both end up in one room."""
    areas = ar.async_get(home.hass)
    hall, bath = areas.async_create("Hall"), areas.async_create("Bath")
    er.async_get(home.hass).async_update_entity(
        home.switch.entity_id, name="Lamp", area_id=hall.id
    )
    backup_id, _ = await _backup(home)
    areas.async_delete(hall.id)
    areas.async_update(bath.id, name="Hall")

    result = await _same(home, backup_id)
    assert result["counts"] == {}
    assert "'Hall' is not created" in result["manual"][0]
    assert home.switch.area_id is None

    result = await _same(home, backup_id, overwrite=True)
    assert result["counts"] == {
        UPDATED: 1,
        "Areas created": 1,
        "Entities adjusted": 1,
    }
    assert _names(home) == {"bath": "Bath", "hall": "Hall"}
    assert home.switch.area_id == "hall"


async def test_swapped_area_names_are_swapped_back(home: _Home) -> None:
    """Also when only upper and lower case differ."""
    areas = ar.async_get(home.hass)
    one, two = areas.async_create("One"), areas.async_create("Two")
    backup_id, _ = await _backup(home)
    for area, name in ((one, "x"), (two, "One"), (one, "Two")):
        areas.async_update(area.id, name=name)
    result = await _same(home, backup_id, overwrite=True)
    assert result["counts"] == {UPDATED: 3}
    assert _names(home) == {"one": "One", "two": "Two"}
    areas.async_update(one.id, name="ONE")
    assert (await _same(home, backup_id, overwrite=True))["counts"] == {UPDATED: 1}
    assert await home.differences(backup_id) == {}


async def test_an_area_whose_name_is_taken_gets_the_rest_back(home: _Home) -> None:
    """The check says so and the restore does not fail over it."""
    areas = ar.async_get(home.hass)
    hall = areas.async_create("Hall", icon="mdi:a")
    backup_id, _ = await _backup(home)
    areas.async_update(hall.id, name="Corridor", icon="mdi:b")
    areas.async_create("Hall")
    result = await _same(home, backup_id, overwrite=True)
    assert result["counts"] == {UPDATED: 1}
    assert "'Corridor' cannot get its name 'Hall' back" in result["manual"][0]
    changed = areas.async_get_area(hall.id)
    assert changed is not None
    assert (changed.name, changed.icon) == ("Corridor", "mdi:a")


async def test_the_sensors_of_an_area_are_completed(home: _Home) -> None:
    """After an interruption the area is there, but without its sensors."""
    areas = ar.async_get(home.hass)
    for name in ("temp", "mine"):
        er.async_get(home.hass).async_get_or_create(
            "sensor",
            "demo",
            name,
            suggested_object_id=name,
            original_device_class="temperature",
        )
        home.hass.states.async_set(
            f"sensor.{name}",
            "20",
            {"device_class": "temperature", "unit_of_measurement": "°C"},
        )
    hall = areas.async_create("Hall")
    areas.async_update(hall.id, temperature_entity_id="sensor.temp")
    backup_id, _ = await _backup(home)
    areas.async_delete(hall.id)
    await _interrupt(home, backup_id, "restore_area_sensors")

    def sensor() -> str | None:
        (area,) = areas.async_list_areas()
        return area.temperature_entity_id

    assert sensor() is None
    assert (await _same(home, backup_id))["counts"] == {"Area sensors set": 1}
    assert sensor() == "sensor.temp"
    # Another one was chosen on purpose.
    (area,) = areas.async_list_areas()
    areas.async_update(area.id, temperature_entity_id="sensor.mine")
    assert (await _same(home, backup_id))["counts"] == {}
    result = await _same(home, backup_id, overwrite=True)
    assert result["counts"] == {"Area sensors set": 1}
    assert sensor() == "sensor.temp"


# -- automations ---------------------------------------------------------------------


@pytest.mark.parametrize("step", ["wait_for_entity", "turn"])
async def test_an_automation_that_was_off_never_starts_on(
    home: _Home, step: str
) -> None:
    """Not even if the restore stops right after it was created."""
    await _furnish(home)
    await _turn(home, "turn_off")
    backup_id, _ = await _backup(home)
    saved = await home.rest("GET", "automation/config/1701")
    await home.rest("DELETE", "automation/config/1701")
    await home.hass.async_block_till_done()
    er.async_get(home.hass).deleted_entities.clear()
    await _interrupt(home, backup_id, step)
    assert _state(home, EVENING) == "off"
    await _same(home, backup_id)
    assert _state(home, EVENING) == "off"
    assert await home.rest("GET", "automation/config/1701") == saved
    assert await home.differences(backup_id) == {}


async def test_an_automation_that_was_on_comes_back_on(home: _Home) -> None:
    """Home Assistant remembers that it was off when it was deleted."""
    await _furnish(home)
    backup_id, _ = await _backup(home)
    await _turn(home, "turn_off")
    await home.rest("DELETE", "automation/config/1701")
    await home.hass.async_block_till_done()
    result = await _same(home, backup_id)
    assert result["counts"] == {"Automations/scripts/scenes written": 1}
    assert _state(home, EVENING) == "on"


@pytest.mark.parametrize(
    ("before", "after", "line", "count"),
    [
        ("turn_on", "turn_off", "is off, in the backup it was on", "on"),
        ("turn_off", "turn_on", "is on, in the backup it was off", "off"),
    ],
)
async def test_a_switched_automation_is_shown_and_set_back(
    home: _Home, before: str, after: str, line: str, count: str
) -> None:
    """The comparison names it, and "Overwrite" sets it back."""
    await _furnish(home)
    await _turn(home, before)
    backup_id, _ = await _backup(home)
    state = _state(home, EVENING)
    await _turn(home, after)
    assert await home.differences(backup_id) == {
        "Automations, scripts, scenes": [f"~ {EVENING}"]
    }
    assert line in await _lines(home, backup_id)
    assert (await _same(home, backup_id))["counts"] == {}
    # Also when the automation itself is written.
    changed = {**await home.rest("GET", "automation/config/1701"), "mode": "queued"}
    await home.rest("POST", "automation/config/1701", changed)
    await home.hass.async_block_till_done()
    result = await _same(home, backup_id, overwrite=True)
    assert result["counts"] == {
        "Automations/scripts/scenes written": 1,
        f"Automations turned {count}": 1,
    }
    assert _state(home, EVENING) == state
    assert await home.differences(backup_id) == {}


# -- dashboards ----------------------------------------------------------------------


@pytest.mark.parametrize("overwrite", [False, True])
async def test_a_dashboard_that_is_in_yaml_now_is_named(
    home: _Home, overwrite: bool
) -> None:
    """Home Assistant cannot write there."""
    await _furnish(home)
    backup_id, _ = await _backup(home)
    (saved,) = await home.ws("lovelace/dashboards/list")
    await home.ws("lovelace/dashboards/delete", dashboard_id=saved["id"])
    Path(home.hass.config.path("d.yaml")).write_text("views: []\n")
    url = saved["url_path"]
    config = {
        "mode": "yaml",
        "filename": "d.yaml",
        "title": "Y",
        "show_in_sidebar": True,
        "require_admin": False,
    }
    dashboards = home.hass.data[LOVELACE_DATA].dashboards
    dashboards[url] = LovelaceYAML(home.hass, url, config)
    result = await _same(home, backup_id, overwrite=overwrite)
    assert result["counts"] == {}
    assert "is in YAML now and is not changed" in result["manual"][0]


@pytest.mark.parametrize("initial", [True, False])
@pytest.mark.parametrize("present", ["gone", "edited", "same"])
async def test_an_initial_state_does_not_win_over_the_backup(
    home: _Home, initial: bool, present: str
) -> None:
    """Home Assistant applies it each time it loads the automation again."""
    await _furnish(home)
    path = "automation/config/1701"
    config = {**await home.rest("GET", path), "initial_state": initial}
    await home.rest("POST", path, config)
    await home.hass.async_block_till_done()
    await _turn(home, "turn_off" if initial else "turn_on")
    wanted = _state(home, EVENING)
    backup_id, _ = await _backup(home)
    if present == "gone":
        await home.rest("DELETE", path)
    elif present == "edited":
        await home.rest("POST", path, {**config, "mode": "queued"})
    await home.hass.async_block_till_done()
    await _same(home, backup_id, overwrite=True)
    assert _state(home, EVENING) == wanted
    assert await home.rest("GET", path) == config
    assert await home.differences(backup_id) == {}


async def test_new_ids_do_not_switch_an_automation(home: _Home) -> None:
    """It is not in the backup and only pointed to the new device."""
    await _furnish(home)
    backup_id, _ = await _backup(home)
    path = "automation/config/1709"
    config = {**_automation(home.switch), "alias": "Later", "initial_state": True}
    await home.rest("POST", path, config)
    await home.hass.async_block_till_done()
    target = {"entity_id": "automation.later"}
    await home.hass.services.async_call("automation", "turn_off", target, blocking=True)
    await home.swap_gateway()
    result = await home.restore(backup_id, overwrite=False)
    assert result["counts"]["References repaired"] >= 1
    assert await home.rest("GET", path) != config
    assert _state(home, "automation.later") == "off"


async def test_own_settings_stay_without_overwrite(home: _Home) -> None:
    """Only names, areas, labels and aliases of present entities are set back."""
    await _furnish(home)
    registry = er.async_get(home.hass)
    lamp = home.switch.entity_id
    registry.async_update_entity(lamp, name="Lamp", icon="mdi:lamp")
    backup_id, _ = await _backup(home)
    registry.async_update_entity(lamp, name="Mine", icon="mdi:star")
    registry.async_update_entity_options(lamp, "conversation", {"should_expose": True})
    for overwrite, icon in ((False, "mdi:star"), (True, "mdi:lamp")):
        await _same(home, backup_id, overwrite=overwrite)
        entry = registry.async_get(lamp)
        assert entry is not None and (entry.name, entry.icon) == ("Lamp", icon)
        assert ("conversation" in entry.options) is not overwrite
    # A gateway that was added again has no own settings yet.
    await home.swap_gateway()
    await home.restore(backup_id, overwrite=False)
    assert (home.switch.name, home.switch.icon) == ("Lamp", "mdi:lamp")


async def _device_trigger(home: _Home, **fields: Any) -> None:
    """Save an automation that stops working when the device is gone."""
    trigger = {"trigger": "device", "domain": "switch", "type": "turned_on"}
    trigger |= {"device_id": home.switch.device_id, "entity_id": home.switch.id}
    config = {**_automation(home.switch), "triggers": [trigger], **fields}
    await home.rest("POST", "automation/config/1701", config)


async def _turn_off(home: _Home) -> None:
    target = {"entity_id": "automation.evening"}
    await home.ws(
        "call_service", domain="automation", service="turn_off", target=target
    )


async def _lose_device(home: _Home) -> None:
    """Swap the gateway and load the automations as after a restart."""
    await home.swap_gateway()
    # Home Assistant leaves those alone whose content is still the same.
    evening: Any = home.hass.data[DATA_COMPONENT].get_entity(EVENING)
    evening.raw_config = None
    await home.ws("call_service", domain="automation", service="reload")
    assert _state(home, EVENING) == "unavailable"


def _forget_states(home: _Home) -> None:
    """Home Assistant forgets the last state of what does not work after a week."""
    data = restore_state.async_get(home.hass)
    for name in ("last_states", *(n for n in vars(data) if n.startswith("last_st"))):
        getattr(data, name, {}).clear()


async def test_an_automation_out_of_use_for_long_is_not_turned_on(home: _Home) -> None:
    """Without a last state Home Assistant turns on what works again."""
    await _furnish(home)
    await _device_trigger(home)
    await _turn_off(home)
    backup_id, _ = await _backup(home)
    await _lose_device(home)
    _forget_states(home)
    checked, restored = await _both(home, backup_id)
    assert checked["counts"] == restored["counts"]
    assert restored["counts"]["Automations turned off"] == 1
    assert _state(home, EVENING) == "off"
    assert await home.differences(backup_id) == {}


@pytest.mark.parametrize("present", ["same", "edited", "gone"])
async def test_a_state_the_backup_does_not_know_is_left_to_the_user(
    home: _Home, present: str
) -> None:
    """The automation did not work when the backup was made."""
    await _furnish(home)
    config = await home.rest("GET", "automation/config/1701")
    home.hass.states.async_set(EVENING, "unavailable")
    backup_id, warnings = await _backup(home)
    assert any(line.endswith(f"right now: {EVENING}") for line in warnings)
    if present == "gone":
        await home.rest("DELETE", "automation/config/1701")
    elif present == "edited":
        await home.rest("POST", "automation/config/1701", {**config, "mode": "queued"})
        home.hass.states.async_set(EVENING, "unavailable")
    checked, restored = await _both(home, backup_id, overwrite=True)
    assert checked["manual"] == restored["manual"]
    text = "is not working right now" if present == "same" else "not known whether"
    assert [text in line for line in restored["manual"]].count(True) == 1


async def test_what_still_does_not_work_is_named(home: _Home) -> None:
    """Its content is right, but Home Assistant has to load it again."""
    await _furnish(home)
    await _device_trigger(home)
    backup_id, _ = await _backup(home)
    home.hass.states.async_set(EVENING, "unavailable")
    checked, restored = await _both(home, backup_id)
    assert checked["manual"] == restored["manual"]
    assert "Please reload the automations" in restored["manual"][0]


async def test_an_automation_that_is_enabled_again_gets_its_state(home: _Home) -> None:
    """It was off in the backup, then turned on and disabled."""
    await _furnish(home)
    await _turn(home, "turn_off")
    backup_id, _ = await _backup(home)
    await _turn(home, "turn_on")
    er.async_get(home.hass).async_update_entity(
        EVENING, disabled_by=er.RegistryEntryDisabler.USER
    )
    await home.hass.async_block_till_done()
    checked, restored = await _both(home, backup_id, overwrite=True)
    assert checked["counts"] == restored["counts"]
    assert _state(home, EVENING) == "off"
    assert await home.differences(backup_id) == {}


async def _disable(home: _Home) -> None:
    er.async_get(home.hass).async_update_entity(
        EVENING, disabled_by=er.RegistryEntryDisabler.USER
    )
    await home.hass.async_block_till_done()


async def test_enabling_an_automation_of_unknown_state_is_named(home: _Home) -> None:
    """It comes back on, and the backup cannot tell whether it should."""
    await _furnish(home)
    home.hass.states.async_set(EVENING, "unavailable")
    backup_id, _ = await _backup(home)
    await _disable(home)
    restored = await _same(home, backup_id, overwrite=True)
    assert "not known whether it was on" in "".join(restored["manual"])


async def test_an_automation_registered_again_gets_its_state(home: _Home) -> None:
    """Its entry is new, so it is enabled even without "Overwrite"."""
    await _furnish(home)
    await _turn(home, "turn_off")
    backup_id, _ = await _backup(home)
    await _register_again(home)
    restored = await _same(home, backup_id)
    assert restored["counts"]["Automations turned off"] == 1
    assert _state(home, EVENING) == "off"
    await home.ws("call_service", domain="automation", service="reload")
    assert _state(home, EVENING) == "off"


async def _register_again(home: _Home) -> None:
    """Give the automation a new registry entry, and disable it."""
    registry = er.async_get(home.hass)
    registry.async_remove(EVENING)
    # Otherwise it would get the same registry ID again.
    registry.deleted_entities.clear()
    await home.hass.async_block_till_done()
    await home.ws("call_service", domain="automation", service="reload")
    await _disable(home)


@pytest.mark.parametrize("fields", [{}, {"initial_state": True}])
async def test_an_automation_enabled_and_repaired_gets_its_state(
    home: _Home, fields: dict[str, Any]
) -> None:
    """It only works, and keeps its state, once its trigger is repaired."""
    await _furnish(home)
    await _device_trigger(home, **fields)
    await _turn_off(home)
    backup_id, _ = await _backup(home)
    await _register_again(home)
    await home.swap_gateway()
    restored = await _same(home, backup_id)
    assert restored["counts"]["References repaired"] == 1
    assert restored["counts"]["Automations turned off"] == 1
    assert _state(home, EVENING) == "off"


@pytest.mark.parametrize("fields", [{}, {"initial_state": True}])
async def test_an_automation_turned_on_after_an_interruption_stays_on(
    home: _Home, fields: dict[str, Any]
) -> None:
    """Without "Overwrite" the choice of the user counts."""
    await _furnish(home)
    config = await home.rest("GET", "automation/config/1701")
    await home.rest("POST", "automation/config/1701", {**config, **fields})
    await _turn(home, "turn_off")
    backup_id, _ = await _backup(home)
    await home.rest("DELETE", "automation/config/1701")
    await _interrupt(home, backup_id, "turn")
    await _turn(home, "turn_on")
    restored = await _same(home, backup_id)
    assert "Automations turned off" not in restored["counts"]
    assert _state(home, EVENING) == "on"


@pytest.mark.parametrize("turned_on", [False, True])
async def test_a_disabled_automation_never_runs(home: _Home, turned_on: bool) -> None:
    """It is created switched off, and stays so if the restore is interrupted."""
    await _furnish(home)
    await _disable(home)
    backup_id, _ = await _backup(home)
    # Else Home Assistant creates it as disabled by itself.
    er.async_get(home.hass).async_update_entity(EVENING, disabled_by=None)
    await home.rest("DELETE", "automation/config/1701")
    await _interrupt(home, backup_id, "wait_for_entity")
    await home.hass.async_block_till_done()
    assert _state(home, EVENING) == "off"
    if turned_on:
        await _turn(home, "turn_on")
    await _same(home, backup_id)
    entity = er.async_get(home.hass).async_get(EVENING)
    assert entity is not None and (entity.disabled_by is None) is turned_on


async def test_new_ids_in_templates_are_named(home: _Home) -> None:
    """Templates can name floors, areas and labels by their ID."""
    await _furnish(home)
    floors = fr.async_get(home.hass)
    areas = ar.async_get(home.hass)
    labels = lr.async_get(home.hass)
    floors.async_update(floors.async_create("Before").floor_id, name="After")
    areas.async_update(areas.async_create("Before").id, name="After")
    labels.async_update(labels.async_create("Before").label_id, name="After")
    backup_id, _ = await _backup(home)
    floors.async_delete("before")
    areas.async_delete("before")
    labels.async_delete("before")
    restored = await _same(home, backup_id)
    for function in ("floor_areas", "area_entities", "label_entities"):
        (line,) = [text for text in restored["manual"] if function in text]
        assert line.endswith(": before")


async def test_an_area_that_lost_its_floor_is_named(home: _Home) -> None:
    """The floor is created again, but the area is only set with "Overwrite"."""
    await _furnish(home)
    floor = fr.async_get(home.hass).async_create("Upstairs")
    area = ar.async_get(home.hass).async_create("Hall", floor_id=floor.floor_id)
    assert home.switch.device_id is not None
    dr.async_get(home.hass).async_update_device(home.switch.device_id, area_id=area.id)
    backup_id, _ = await _backup(home)
    fr.async_get(home.hass).async_delete(floor.floor_id)
    assert "'Hall' differs from the backup" in await _lines(home, backup_id)
    await _same(home, backup_id)
    assert "'Hall' differs from the backup" in await _lines(home, backup_id)
    await _same(home, backup_id, overwrite=True)
    assert await home.differences(backup_id) == {}


@pytest.mark.parametrize("swapped", [False, True])
async def test_a_switch_is_hidden_behind_its_helper_again(
    home: _Home, swapped: bool
) -> None:
    """Home Assistant saves the helper before it saves that the switch is hidden."""
    await _furnish(home)
    data = {"entity_id": home.switch.entity_id, "target_domain": "light"}

    async def wrap() -> None:
        await home.hass.config_entries.flow.async_init(
            "switch_as_x", context={"source": "user"}, data={**data, "invert": False}
        )
        await home.hass.async_block_till_done()

    await wrap()
    assert home.switch.hidden_by is er.RegistryEntryHider.INTEGRATION
    backup_id, _ = await _backup(home)
    if swapped:
        await home.swap_gateway()
        await wrap()
    er.async_get(home.hass).async_update_entity(home.switch.entity_id, hidden_by=None)
    if not swapped:
        # It can be the choice of the user.
        lines = await _lines(home, backup_id)
        assert f"{home.switch.entity_id} differs from the backup" in lines
    await _same(home, backup_id, overwrite=not swapped)
    assert home.switch.hidden_by is er.RegistryEntryHider.USER
    assert await home.differences(backup_id) == {}


async def test_a_switch_without_its_helper_is_not_hidden(home: _Home) -> None:
    """The helper stands in for another switch now, so nothing replaces this one."""
    await _furnish(home)
    data = {"entity_id": home.switch.entity_id, "target_domain": "light"}
    await home.hass.config_entries.flow.async_init(
        "switch_as_x", context={"source": "user"}, data={**data, "invert": False}
    )
    await home.hass.async_block_till_done()
    backup_id, _ = await _backup(home)
    registry = er.async_get(home.hass)
    other = registry.async_get_or_create("switch", "demo", "other")
    (entry,) = home.hass.config_entries.async_entries("switch_as_x")
    home.hass.config_entries.async_update_entry(
        entry, options={**entry.options, "entity_id": other.entity_id}
    )
    await home.hass.config_entries.async_reload(entry.entry_id)
    await home.hass.async_block_till_done()
    registry.async_update_entity(home.switch.entity_id, hidden_by=None)
    await _same(home, backup_id, overwrite=True)
    assert home.switch.hidden_by is None


async def test_a_comparison_does_not_doubt_the_backup(home: _Home) -> None:
    """The automation does not work now; the backup still knows its state."""
    await _furnish(home)
    backup_id, _ = await _backup(home)
    home.hass.states.async_set(EVENING, "unavailable")
    home.manager.async_compare(home.user, backup_id)
    job = await _finish(home.manager)
    assert "does not know whether" not in "\n".join(job["lines"])


async def test_an_edited_broken_blueprint_is_not_overwritten(home: _Home) -> None:
    """Home Assistant cannot read it, but somebody is working on it."""
    await _furnish(home)
    backup_id, _ = await _backup(home)
    file = Path(home.hass.config.path("blueprints/automation/demo/off.yaml"))
    file.write_text("blueprint: [")
    home.hass.data["blueprint"]["automation"]._blueprints.clear()
    await _run(home, backup_id, apply=False, overwrite=True)
    file.write_text("blueprint: [1")
    job = await _run(home, backup_id, apply=True, overwrite=True)
    assert "has changed since the check" in job["error"]
    assert file.read_text() == "blueprint: [1"


@pytest.mark.parametrize("changed", ["automation", "dashboard", "entity"])
async def test_an_edit_after_the_check_is_not_overwritten(
    home: _Home, changed: str
) -> None:
    """The steps are the same, but the newer content would be lost."""
    await _furnish(home)
    path = "automation/config/1701"
    saved = await home.rest("GET", path)
    backup_id, _ = await _backup(home)
    registry = er.async_get(home.hass)
    url = {"url_path": "opus-home"}

    async def edit(name: str) -> None:
        if changed == "automation":
            await home.rest("POST", path, {**saved, "description": name})
        elif changed == "dashboard":
            await home.ws("lovelace/config/save", config={"title": name}, **url)
        else:
            registry.async_update_entity(home.switch.entity_id, name=name)

    await edit("First")
    await _run(home, backup_id, apply=False, overwrite=True)
    await edit("Newer")
    job = await _run(home, backup_id, apply=True, overwrite=True)
    assert job["state"] == "failed"
    assert "has changed since the check" in job["error"]


async def test_who_else_uses_a_shared_script_is_not_new(home: _Home) -> None:
    """The backup holds the script because an automation of the gateway needs it."""
    await _furnish(home)
    trigger = [{"trigger": "event", "event_type": "bin"}]
    actions = [{"action": "script.goodnight"}]
    config = {"alias": "Bin", "triggers": trigger, "actions": actions}
    await home.rest("POST", "automation/config/1", config)
    backup_id, _ = await _backup(home)
    assert await home.differences(backup_id) == {}


@pytest.mark.parametrize("overwrite", [False, True])
async def test_an_automation_that_works_again_is_not_turned_on(
    home: _Home, overwrite: bool
) -> None:
    """While its device was gone it was neither on nor off."""
    await _furnish(home)
    await _device_trigger(home, initial_state=True)
    await _turn_off(home)
    backup_id, _ = await _backup(home)
    if overwrite:
        await _device_trigger(home, initial_state=True, mode="queued")
        await _turn_off(home)
    await _lose_device(home)
    checked, restored = await _both(home, backup_id, overwrite=overwrite)
    assert checked["counts"] == restored["counts"]
    assert restored["counts"]["Automations turned off"] == 1
    assert home.hass.states.is_state("automation.evening", "off")
    assert await home.differences(backup_id) == {}


async def test_an_overwritten_automation_does_not_go_back_to_its_last_state(
    home: _Home,
) -> None:
    """It was off in the backup, but on when its device was deleted."""
    await _furnish(home)
    await _device_trigger(home)
    await _turn_off(home)
    backup_id, _ = await _backup(home)
    await _device_trigger(home, mode="queued")
    target = {"entity_id": "automation.evening"}
    await home.ws("call_service", domain="automation", service="turn_on", target=target)
    await _lose_device(home)
    checked, restored = await _both(home, backup_id, overwrite=True)
    assert checked["counts"] == restored["counts"]
    assert home.hass.states.is_state("automation.evening", "off")


async def test_the_state_of_a_foreign_automation_is_left_to_the_user(
    home: _Home,
) -> None:
    """It works again after the restore, but it is not in the backup."""
    await _furnish(home)
    await home.rest("DELETE", "automation/config/1701")
    backup_id, _ = await _backup(home)
    await _device_trigger(home, initial_state=True)
    await _lose_device(home)
    checked, restored = await _both(home, backup_id)
    assert checked["manual"] == restored["manual"]
    assert any("not known whether" in line for line in restored["manual"])


async def test_what_only_names_an_old_device_does_not_differ(home: _Home) -> None:
    """It is repaired in the same run."""
    await _furnish(home)
    backup_id, _ = await _backup(home)
    await home.swap_gateway()
    await _run(home, backup_id, apply=False)
    assert home.manager.job is not None
    assert "differs from the backup" not in "\n".join(home.manager.job["lines"])


async def test_an_input_named_like_an_area_is_followed_once(home: _Home) -> None:
    """The names of two areas were swapped, so their new IDs are as well."""
    file = Path(home.hass.config.path("blueprints/automation/demo/off.yaml"))
    selector = "area_id:\n      selector:\n        area:"
    file.write_text(file.read_text().replace("target: {}", selector))
    file.write_text(file.read_text().replace("entity_id: !input target", "area_id: x"))
    areas = ar.async_get(home.hass)
    kitchen, cellar = (areas.async_create(name) for name in ("Kitchen", "Cellar"))
    dr.async_get(home.hass).async_update_device(
        home.switch.device_id, area_id=kitchen.id
    )
    areas.async_update(kitchen.id, name="Other")
    areas.async_update(cellar.id, name="Kitchen")
    areas.async_update(kitchen.id, name="Cellar")
    used = {"path": "demo/off.yaml", "input": {"area_id": "kitchen"}}
    config = {"alias": "By input", "use_blueprint": used}
    await home.rest("POST", "automation/config/1", config)
    backup_id, _ = await _backup(home)
    for area in ("kitchen", "cellar"):
        areas.async_delete(area)
    checked, restored = await _both(home, backup_id)
    assert checked["references"] == restored["references"]
    assert restored["references"] == ["automation 'By input': kitchen → cellar"]
    config = await home.rest("GET", "automation/config/1")
    assert config["use_blueprint"]["input"] == {"area_id": "cellar"}


async def test_an_updated_blueprint_tells_which_input_is_an_area(home: _Home) -> None:
    """Without "Overwrite" it stays, and with it the areas it takes."""
    file = Path(home.hass.config.path("blueprints/automation/demo/off.yaml"))
    ar.async_get(home.hass).async_create("Kitchen")
    ar.async_get(home.hass).async_update("kitchen", name="Cook")
    await _furnish(home)
    backup_id, _ = await _backup(home)
    room = "target: {}\n    room:\n      selector:\n        area:"
    file.write_text(file.read_text().replace("target: {}", room))
    values = {"target": home.switch.entity_id, "room": "kitchen"}
    config = {
        "alias": "By blueprint",
        "use_blueprint": {"path": "demo/off.yaml", "input": values},
    }
    await home.rest("POST", "automation/config/1702", config)
    ar.async_get(home.hass).async_delete("kitchen")
    await _both(home, backup_id)
    config = await home.rest("GET", "automation/config/1702")
    assert config["use_blueprint"]["input"]["room"] == "cook"


async def test_an_older_backup_says_that_it_holds_less(home: _Home) -> None:
    """What it did not save must not look as if it was added since."""
    await _furnish(home)
    backup_id, _ = await _backup(home)
    backup = json.loads(home.manager.store.read(backup_id))
    assert home.manager.job is not None
    await home.differences(backup_id)
    assert "older version" not in "\n".join(home.manager.job["lines"])
    del backup["unread"]
    older = home.manager.store.write("ha", json.dumps(backup).encode())
    await home.differences(older)
    assert "older version" in "\n".join(home.manager.job["lines"])
