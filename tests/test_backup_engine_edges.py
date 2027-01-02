"""How the backup engine handles odd, missing and refused answers."""

from __future__ import annotations

import argparse
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.util.yaml import Input
from yaml.constructor import SafeConstructor

from custom_components.opus_greennet.config_backup import ha_engine
from custom_components.opus_greennet.config_backup.ha import common
from custom_components.opus_greennet.config_backup.ha_engine import (
    Comparison,
    HAError,
    Maps,
    Report,
    Restorer,
    Snapshot,
    backup_dashboards,
    build_backup,
    category_payload,
    compare_backup,
    custom_title,
    discovered_gateways,
    flow_payload,
    flow_values,
    named_places,
    place_inputs,
    read_entry_options,
    read_gateway_address,
    referenced_tokens,
    same_data,
    select_gateways,
    travel_times,
    used_actions,
    yaml_actions,
)
from custom_components.opus_greennet.config_backup.manager import (
    _load_yaml,
    _yaml_tags,
)
from custom_components.opus_greennet.config_backup.store import parse_ha_backup

OPTIONS = "/api/config/config_entries/options/flow"
FLOW = "/api/config/config_entries/flow"
OLD_ID = "a" * 32
NEW_ID = "b" * 32
DEAD = HAError("down")


class _Home:
    """Answers commands and requests from two tables and notes the changes.

    An answer is a value, an exception to raise or a function of the fields.
    """

    ha_version = "2026.12.3"

    def __init__(
        self,
        ws: dict[str, Any] | None = None,
        rest: dict[tuple[str, str], Any] | None = None,
    ) -> None:
        self.answers = ws or {}
        self.views = rest or {}
        self.stored: dict[str, dict[str, Any]] = {}
        self.sent: list[tuple[str, Any]] = []
        self.times: Any = None
        self.times_kept = True

    async def helper_options(self, entry_id: str) -> dict[str, Any] | None:
        """Return what a helper has stored, if anything is known."""
        return self.stored.get(entry_id)

    async def gateway_travel_times(self, entry_id: str) -> Any:
        """Return the travel times that the gateway entry holds."""
        return self.times

    async def set_gateway_travel_times(self, entry_id: str, times: Any) -> bool:
        """Store them, unless the entry is gone."""
        if self.times_kept:
            self.times = times
        return self.times_kept

    @staticmethod
    def _answer(answer: Any, fields: Any) -> Any:
        if isinstance(answer, Exception):
            raise answer
        return answer(fields) if callable(answer) else answer

    async def ws(self, msg_type: str, **fields: Any) -> Any:
        self.sent.append((msg_type, fields))
        empty: Any = {} if msg_type.endswith("get_entries") else []
        return self._answer(self.answers.get(msg_type, empty), fields)

    async def rest(self, method: str, path: str, body: Any = None) -> tuple[int, Any]:
        self.sent.append((f"{method} {path}", body))
        answer = self._answer(self.views.get((method, path), (404, None)), body)
        status, content = answer
        return status, content

    def sent_to(self, name: str) -> list[Any]:
        """Return the fields of every call with this name."""
        return [fields for command, fields in self.sent if command == name]


def _steps(*answers: Any) -> Callable[[Any], Any]:
    """Answer one after the other; the last one stays."""
    left = list(answers)
    return lambda _: left.pop(0) if len(left) > 1 else left[0]


def _snapshot(**fields: Any) -> Snapshot:
    empty: dict[str, Any] = {
        "entities": [],
        "devices": [],
        "areas": [],
        "floors": [],
        "labels": [],
        "categories": {},
        "states": {},
        "entries": [],
    }
    return Snapshot(**{**empty, **fields})


def _restorer(
    home: _Home,
    backup: dict[str, Any] | None = None,
    *,
    apply: bool = True,
    overwrite: bool = False,
    load_yaml: Any = None,
    **snapshot: Any,
) -> Restorer:
    saved = {"integration": "opus_greennet", "entities": [], "devices": [], "areas": []}
    client: Any = home
    restorer = Restorer(
        client,
        {**saved, **(backup or {})},
        argparse.Namespace(
            apply=apply,
            overwrite=overwrite,
            load_yaml=load_yaml,
            yaml_tags=load_yaml and _yaml_tags,
        ),
    )
    restorer.snap = _snapshot(**snapshot)
    return restorer


def _entity(entity_id: str, **fields: Any) -> dict[str, Any]:
    domain = entity_id.split(".")[0]
    return {
        "entity_id": entity_id,
        "platform": domain,
        "unique_id": entity_id,
        **fields,
    }


# -- forms, maps and reports ---------------------------------------------------------


def test_form_fields_without_name_or_content_are_skipped() -> None:
    """Texts and empty sections of a form hold no values."""
    fields: list[dict[str, Any]] = [
        {"type": "constant"},
        {"name": "empty", "type": "expandable", "schema": []},
        {"name": "size", "default": 1},
        {"name": "note"},
    ]
    assert flow_values(fields) == {"size": 1}
    assert flow_payload(fields, {"size": 2, "empty": "odd"}, None) == ({"size": 2}, [])


def test_a_category_keeps_its_icon_and_a_missing_title_stays_missing() -> None:
    """Only what was set is sent."""
    assert category_payload("automation", {"name": "A", "icon": "mdi:a"}) == {
        "scope": "automation",
        "name": "A",
        "icon": "mdi:a",
    }
    assert category_payload("scene", {"name": "A"}) == {"scope": "scene", "name": "A"}
    assert custom_title({"title": None, "prefix": "A1B2C3D4"}) is None


def test_floors_labels_and_areas_are_mapped_where_they_are_named() -> None:
    """Single values, lists and values that are neither."""
    maps = Maps(areas={"a": "A"}, floors={"f": "F"}, labels={"l": "L"})
    target = {"floor_id": "f", "label_id": ["l", "x", 5], "area_id": None}
    assert maps.rewrite([target, 7]) == [
        {"floor_id": "F", "label_id": ["L", "x", 5], "area_id": None},
        7,
    ]


def test_actions_from_an_input_are_named() -> None:
    """Whoever checks a blueprint sees that its action is not fixed."""
    config = {"actions": [{"action": object()}, {"service": 5}]}
    assert used_actions(config) == {"an action from an input (!input)"}
    for key in ("action", "service", "service_template", "perform_action", "scene"):
        blueprint = _load_yaml(f"actions:\n  - {key}: !input step\n")
        assert used_actions(blueprint) == {"an action from an input (!input)"}
    assert yaml_actions("action: light.turn_on") == {"light.turn_on"}


def test_events_that_a_step_fires_are_named() -> None:
    """They can start automations that are already there."""
    blueprint = _load_yaml("""
triggers:
  - {trigger: calendar, event: start}
  - {platform: sun, event: sunset}
  - {trigger: event, event_type: call}
actions:
  - event: tag_scanned
    event_data: {tag_id: a}
    alias: Scan
    enabled: true
  - choose:
      - sequence: {event: !input name}
""")
    assert used_actions(blueprint) == {
        "fires the event tag_scanned",
        "fires an event from an input (!input)",
    }


async def test_the_check_names_the_web_addresses_of_automations() -> None:
    """Also those in a blueprint, but not what only describes one."""
    site = "https://example.invalid"
    config = {
        "kind": "automation",
        "key": "1",
        "entity_id": "automation.a",
        "config": {
            "alias": "A",
            "description": f"See {site}/manual",
            "actions": [
                {"action": "notify.me", "data": {"image": f"{site}/a.png"}},
                {"action": "notify.me", "data": {"image": "//example.invalid/b"}},
                {"variables": {"half": "{{ 5 //2 }}"}},
            ],
        },
    }
    content = f"""
blueprint:
  name: B
  domain: script
  description: See {site}/forum
  source_url: {site}/source
  input:
    url: {{description: "{site}/help", default: "{site}/c"}}
sequence: &steps
  - {{action: notify.me, data: {{url: "{site}/d"}}}}
variables: {{again: *steps}}
"""
    blueprint = {"domain": "script", "path": "b.yaml", "content": content}
    home = _Home({"blueprint/list": {}})
    restorer = _restorer(
        home,
        {"configs": [config], "blueprints": [blueprint]},
        apply=False,
        load_yaml=_load_yaml,
    )
    await restorer.restore_blueprints()
    await restorer.restore_configs()
    assert restorer.report.actions == {
        "notify.me",
        "Blueprint script/b.yaml",
        f"automation 'A': uses the web address {site}/a.png",
        "automation 'A': uses the web address //example.invalid/b",
        f"Blueprint script/b.yaml: uses the web address {site}/c",
        f"Blueprint script/b.yaml: uses the web address {site}/d",
    }


@pytest.mark.parametrize("apply", [False, True])
async def test_the_check_names_the_web_address_of_a_helper(apply: bool) -> None:
    """Home Assistant loads the picture of a template helper from there."""
    site = "https://example.invalid/?a={{ states('person.a') }}"
    label = "Helper 'Mean' (min_max): "
    for url, line in (
        (site, f"uses the web address {site}"),
        ("{{ 'ht' ~ 'tps://x' }}", "uses an address that is only known when it runs"),
    ):
        home = _helper_home(**{"config/entity_registry/list": []})
        home.views["POST", FLOW] = CREATED
        helper = _helper(options={"values": {"url": url, "state": "{{ 1 }}"}})
        restorer = _restorer(home, {"entry_helpers": [helper]}, apply=apply)
        await restorer.restore_entry_helpers()
        assert restorer.report.actions == {label + line}


@pytest.mark.parametrize("apply", [False, True])
async def test_the_check_names_where_the_picture_of_an_area_is_loaded(
    apply: bool,
) -> None:
    """Everybody who sees the area loads it from there."""
    address = "https://example.invalid/p.png"
    areas = [
        {"area_id": "hall", "name": "Hall", "picture": address},
        {"area_id": "bath", "name": "Bath", "picture": "/api/image/serve/1/512x512"},
    ]
    line = f"'Hall': loads a picture or style from {address}"
    present = [{"area_id": "hall", "name": "Hall", "picture": None}]
    for areas_now, refused in (([], False), (present, False), (present, True)):
        answer: Any = DEAD if refused and apply else {"area_id": "new"}
        home = _Home(
            {
                "config/area_registry/create": answer,
                "config/area_registry/update": answer,
            }
        )
        restorer = _restorer(
            home, {"areas": areas}, apply=apply, overwrite=True, areas=areas_now
        )
        await restorer.restore_structure()
        assert restorer.report.actions == (set() if refused and apply else {line})


def test_repeated_objects_are_compared_once() -> None:
    """YAML aliases of mappings do not multiply the work."""
    old: Any = {"x": 1}
    new: Any = {"x": 1}
    for _ in range(60):
        old, new = {"a": old, "b": old}, {"a": new, "b": new}
    assert same_data(old, new)


@pytest.mark.parametrize("dry_run", [True, False])
def test_the_summary_lists_references_and_open_points(
    caplog: pytest.LogCaptureFixture, dry_run: bool
) -> None:
    """Everything the user has to look at is in the last lines."""
    caplog.set_level("DEBUG")
    report = Report(dry_run)
    report.action("Helpers created", "create x")
    report.actions.add("lock.unlock")
    report.references.append("automation 'A': Lamp → Gate")
    report.todo("log in")
    report.error("refused")
    report.summary()
    text = caplog.text
    assert "  ! lock.unlock" in text and "  ! automation 'A': Lamp → Gate" in text
    # Once where it happened, once in the summary.
    assert text.count("  ! log in") == text.count("  ✗ refused") == 2
    assert ("This was a dry run" in text) is dry_run


# -- reading -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        ((500, "broken"), {"error": "HTTP 500"}),
        (
            (200, {"type": "menu", "flow_id": "1", "menu_options": ["a"]}),
            {"menu": ["a"]},
        ),
        ((200, {"type": "abort"}), {"error": "The options flow ended with abort"}),
    ],
)
async def test_unreadable_options_are_no_empty_options(
    answer: Any, expected: dict[str, Any]
) -> None:
    """The reason is kept, and an open dialog is closed."""
    home: Any = _Home(rest={("POST", OPTIONS): answer})
    assert await read_entry_options(home, "entry") == expected
    assert len(home.sent_to(f"DELETE {OPTIONS}/1")) == int("menu" in expected)


@pytest.mark.parametrize("answer", [(500, None), (200, {"type": "abort"})])
async def test_a_gateway_address_may_be_unknown(answer: Any) -> None:
    """An entry without that dialog has no address, not a wrong one."""
    home: Any = _Home(rest={("POST", FLOW): answer})
    assert await read_gateway_address(home, "opus_greennet", "entry") == {}


async def test_discovered_gateways_are_listed_once() -> None:
    """Other integrations and dialogs without an address do not count."""

    def flow(handler: str, host: str | None) -> dict[str, Any]:
        return {
            "handler": handler,
            "context": {"title_placeholders": {"host": host} if host else None},
        }

    flows = [
        flow("opus_greennet", "192.0.2.1"),
        flow("opus_greennet", "192.0.2.1"),
        flow("opus_greennet", None),
        flow("hue", "192.0.2.2"),
    ]
    home: Any = _Home({"config_entries/flow/progress": flows})
    assert await discovered_gateways(home, "opus_greennet") == ["192.0.2.1"]
    home = _Home({"config_entries/flow/progress": DEAD})
    assert await discovered_gateways(home, "opus_greennet") == []


async def test_dashboards_that_cannot_be_read_or_written_are_told_apart() -> None:
    """An unreadable one is left out, one in YAML is saved with a note."""

    def config(fields: Any) -> Any:
        if fields["url_path"] is None:
            raise HAError("config_not_found")
        return {"entity": "light.a"}

    home: Any = _Home(
        {
            "lovelace/dashboards/list": [{"url_path": "wall", "mode": "yaml"}],
            "lovelace/config": config,
        }
    )
    warnings: list[str] = []
    saved = await backup_dashboards(home, {"light.a"}, False, warnings)
    assert [d["url_path"] for d in saved] == ["wall"]
    assert "'wall' is defined in YAML" in warnings[0]


GATEWAY = {
    "entry_id": "gw",
    "domain": "opus_greennet",
    "title": "Cellar",
    "state": "loaded",
}


def _built_home() -> _Home:
    """One gateway without devices, and items that hang together."""
    entities = [
        _entity("light.lamp", platform="opus_greennet", config_entry_id="gw", id="1"),
        _entity("sensor.mean", platform="min_max", config_entry_id="h1", id="2"),
        _entity("sensor.other", platform="min_max", config_entry_id="h2", id="3"),
        _entity("sensor.yaml", platform="template", id="4"),
        _entity("automation.a", unique_id="a", id="5"),
        _entity("automation.b", unique_id="b", id="6"),
        _entity("automation.c", unique_id="c", id="7"),
        _entity("automation.yaml", unique_id="gone", id="8"),
        _entity("script.s", unique_id="s", id="9"),
        _entity("input_number.n", unique_id="n", id="10"),
    ]
    helpers = [
        {
            "entry_id": entry,
            "domain": "min_max",
            "title": title,
            "supports_options": True,
        }
        for entry, title in (("h1", "Mean"), ("h2", "Other"))
    ]
    uses = {
        "automation/config/a": ["light.lamp", "script.s", "input_number.n"],
        "automation/config/b": ["automation.a", "sensor.mean", "sensor.other"],
        "automation/config/c": ["sun.sun"],
        "script/config/s": ["sensor.yaml"],
    }

    def options(body: Any) -> Any:
        if body["handler"] == "h1":
            return 200, {
                "type": "form",
                "data_schema": [{"name": "entity_ids", "default": ["light.lamp"]}],
            }
        return 200, {"type": "abort"}

    return _Home(
        {
            "config/entity_registry/list": entities,
            "config/entity_registry/get_entries": lambda fields: {
                entity["entity_id"]: entity
                for entity in entities
                # Removed while the backup was being made.
                if entity["entity_id"] in fields["entity_ids"]
                and entity["entity_id"] != "script.s"
            },
            "config_entries/get": lambda fields: helpers if fields else [GATEWAY],
            "input_number/list": [{"id": "n", "name": "N"}],
            "blueprint/list": DEAD,
        },
        {
            ("POST", OPTIONS): options,
            **{
                ("GET", f"/api/config/{path}"): (200, {"uses": found})
                for path, found in uses.items()
            },
        },
    )


async def test_a_backup_holds_what_hangs_together_and_names_the_rest() -> None:
    """Items are followed in both directions; gaps become notes."""
    home: Any = _built_home()
    args = argparse.Namespace(
        integration="opus_greennet", everything=False, skip=[], config_dir=None
    )
    backup = await build_backup(home, args)
    assert backup is not None
    assert [c["entity_id"] for c in backup["configs"]] == [
        "automation.a",
        "automation.b",
        "script.s",
    ]
    assert [h["title"] for h in backup["entry_helpers"]] == ["Mean", "Other"]
    assert [h["entity_id"] for h in backup["storage_helpers"]] == ["input_number.n"]
    assert "script.s" not in {e["entity_id"] for e in backup["entities"]}
    notes = "\n".join(backup["warnings"])
    assert "No gateway ID was found for 'Cellar'" in notes
    assert "sensor.yaml is defined in YAML" in notes
    assert "The options of helper 'Other' (min_max) could not be read." in notes

    args.skip = ["helpers"]
    backup = await build_backup(home, args)
    assert backup is not None
    assert backup["entry_helpers"] == backup["storage_helpers"] == []
    assert any("Helpers are not backed up" in line for line in backup["warnings"])


async def test_a_blueprint_that_cannot_be_read_is_noted() -> None:
    """The automation is saved, and the user learns what is missing."""
    home: Any = _built_home()
    home.views["GET", "/api/config/automation/config/a"] = (
        200,
        {"use_blueprint": {"path": "x.yaml", "input": {"light": "light.lamp"}}},
    )
    args = argparse.Namespace(
        integration="opus_greennet", everything=False, config_dir=None
    )
    backup = await build_backup(home, args)
    assert backup is not None
    assert [b["path"] for b in backup["blueprints"]] == ["x.yaml"]
    assert any("Blueprint automation/x.yaml" in line for line in backup["warnings"])


async def test_a_blueprint_outside_its_folder_is_left_out() -> None:
    """With it the backup could be made, but not be opened again."""
    home: Any = _built_home()
    home.views["GET", "/api/config/automation/config/a"] = (
        200,
        {"use_blueprint": {"path": "../x.yaml", "input": {"light": "light.lamp"}}},
    )
    args = argparse.Namespace(
        integration="opus_greennet", everything=False, config_dir=None
    )
    backup = await build_backup(home, args)
    assert backup is not None
    assert backup["blueprints"] == []
    assert any("Blueprint automation/../x.yaml" in line for line in backup["warnings"])
    assert parse_ha_backup(json.dumps(backup).encode())


@pytest.mark.parametrize("used", [{}, {"path": None}, {"path": ["x.yaml"]}])
async def test_a_blueprint_without_a_path_does_not_stop_the_backup(used: Any) -> None:
    """One such automation must not keep all others from being saved or put back."""
    home: Any = _built_home()
    use = {**used, "input": {"light": "light.lamp"}}
    view = (200, {"use_blueprint": use})
    home.views["GET", "/api/config/automation/config/a"] = view
    args = argparse.Namespace(
        integration="opus_greennet", everything=False, config_dir=None
    )
    backup = await build_backup(home, args)
    assert backup is not None and backup["blueprints"] == []
    assert backup["configs"][0]["config"]["use_blueprint"] == use


@pytest.mark.parametrize("path", ["", " ", "\t"])
async def test_an_empty_blueprint_path_is_no_blueprint(path: str) -> None:
    """Nothing is missing, so there is no warning; the backup can be opened."""
    home: Any = _built_home()
    use = {"path": path, "input": {"light": "light.lamp"}}
    view = (200, {"use_blueprint": use})
    home.views["GET", "/api/config/automation/config/a"] = view
    args = argparse.Namespace(
        integration="opus_greennet", everything=False, config_dir=None
    )
    backup = await build_backup(home, args)
    assert backup is not None and backup["blueprints"] == []
    assert not any("Blueprint" in line for line in backup["warnings"])
    opened = parse_ha_backup(json.dumps(backup).encode())
    assert opened["configs"][0]["config"]["use_blueprint"] == use


async def test_after_a_swap_all_gateways_are_compared() -> None:
    """If the saved gateway is not there, no present one is left out."""
    home: Any = _built_home()
    home.answers["config_entries/get"] = lambda fields: (
        [] if fields else [GATEWAY, {**GATEWAY, "entry_id": "gw2", "title": "Attic"}]
    )
    saved = {
        "integration": "opus_greennet",
        "gateways": [{"entry_id": "old", "prefix": "A1B2C3D4", "title": "Old"}],
    }
    result = await compare_backup(home, saved, argparse.Namespace(config_dir=None))
    assert result is not None
    assert [g["title"] for g in result.new["gateways"]] == ["Cellar", "Attic"]
    assert result.sections["Gateways"] == ["- Old"]


# -- entities ------------------------------------------------------------------------


async def test_a_taken_id_is_not_overwritten() -> None:
    """What the backup creates then uses the ID the entity has now."""
    lamp, other = _entity("light.lamp_2"), _entity("light.lamp")
    restorer = _restorer(_Home(), entities=[lamp, other])
    await restorer.adopt_entity(lamp, {"entity_id": "light.lamp"}, "Entity")
    assert restorer.maps.entity("light.lamp") == "light.lamp_2"
    assert "already taken" in restorer.report.manual[0]
    assert restorer.report.counts == {}


async def test_a_refused_new_name_keeps_the_settings_on_the_old_one() -> None:
    """The settings go to the entity as it is really called."""
    home = _Home({"config/entity_registry/update": _steps_refuse_rename})
    current = _entity("light.lamp_2")
    restorer = _restorer(home, entities=[current])
    saved = {"entity_id": "light.lamp", "icon": "mdi:lamp"}
    await restorer.adopt_entity(current, saved, "Entity", created=True)
    _, adjusted = home.sent_to("config/entity_registry/update")
    assert adjusted == {"entity_id": "light.lamp_2", "icon": "mdi:lamp"}
    assert restorer.report.counts == {"Entities adjusted": 1}
    assert len(restorer.report.errors) == 1


def _steps_refuse_rename(fields: Any) -> Any:
    if "new_entity_id" in fields:
        raise HAError("refused")
    return {}


async def test_every_setting_of_an_entity_is_restored() -> None:
    """Aliases, device class, categories, options and the on/off state."""
    home = _Home()
    current = _entity(
        "cover.gate",
        categories={"cover": "new"},
        disabled_by="user",
        aliases=["x"],
        options={"cover": {"a": 1}},
    )
    restorer = _restorer(home, entities=[current])
    saved = {
        "entity_id": "cover.gate",
        "aliases": ["gate"],
        "device_class": "garage",
        "disabled_by": None,
        "categories": {"automation": "c1"},
        "options": {
            "cover": {"a": 1},
            "conversation": {"should_expose": True},
            "switch_as_x": {"entity_id": "switch.x"},
            "sensor.private": {"y": 1},
        },
    }
    await restorer.adopt_entity(current, saved, "Entity", created=True)
    assert home.sent_to("config/entity_registry/update") == [
        {
            "entity_id": "cover.gate",
            "aliases": ["gate"],
            "device_class": "garage",
            "disabled_by": None,
            "categories": {"automation": "c1", "cover": None},
        },
        {
            "entity_id": "cover.gate",
            "options_domain": "conversation",
            "options": {"should_expose": True},
        },
    ]


# -- areas, devices and gateways ------------------------------------------------------


async def test_an_area_with_the_same_name_is_used() -> None:
    """Its ID may differ; references follow, templates are mentioned."""
    restorer = _restorer(
        _Home(),
        {"areas": [{"area_id": "bath", "name": "Bath"}]},
        areas=[{"area_id": "bath_2", "name": "BATH"}],
    )
    await restorer.restore_structure()
    assert restorer.maps.area("bath") == "bath_2"
    assert restorer.report.counts == {}
    assert restorer.report.manual[0].endswith("bath")


@pytest.mark.parametrize(
    ("found", "hint"),
    [
        (["192.0.2.9"], "found a gateway at 192.0.2.9"),
        ([], "Address according to the backup: 192.0.2.1"),
    ],
)
async def test_without_a_gateway_the_user_learns_where_it_is(
    found: list[str], hint: str
) -> None:
    """A discovered gateway is the better hint than the old address."""
    flows = [
        {"handler": "opus_greennet", "context": {"title_placeholders": {"host": host}}}
        for host in found
    ]
    home = _Home({"config_entries/flow/progress": flows})
    restorer = _restorer(home, {"gateways": [{"host": "192.0.2.1"}]})
    await restorer.restore_integration()
    assert hint in restorer.report.manual[0]


def _device(device_id: str, ident: str, entry: str = "gw", **fields: Any) -> Any:
    return {
        "id": device_id,
        "identifiers": [["opus_greennet", ident]],
        "config_entry_id": entry,
        **fields,
    }


@pytest.mark.parametrize(
    ("device", "expected"),
    [
        ({"config_entry_id": "gw"}, {"gw"}),
        ({"config_entry_id": "gw", "config_entries": ["gw"]}, {"gw"}),
        ({"config_entries": ["gw", "other"]}, {"gw", "other"}),
        ({"config_entry_id": None, "config_entries": None}, set()),
        ({}, set()),
    ],
)
def test_the_entries_of_a_device(device: dict[str, Any], expected: set[str]) -> None:
    """Home Assistant 2027.8 can take the old list away, only the one entry is left."""
    assert ha_engine.device_entry_ids(device) == expected


async def test_devices_get_their_settings_back() -> None:
    """Name, area, labels and state; a missing device is named."""
    home = _Home()
    saved_devices = [
        {
            "id": OLD_ID,
            "keys": ["@GW@_D1"],
            "name": "Lamp",
            "name_by_user": "Desk",
            "area_id": "bath",
            "labels": ["night"],
            "disabled_by": "user",
        },
        {"id": "c" * 32, "keys": ["@GW@_D2"], "name": "Gone", "area_id": "bath"},
        {"id": "d" * 32, "keys": ["@GW@"], "name": "Gateway"},
    ]
    entities = [{"entity_id": "light.gone", "key": "light|@GW@_D2_0"}]
    restorer = _restorer(
        home,
        {
            "gateways": [{"entry_id": "old", "prefix": "GW1"}],
            "devices": saved_devices,
            "entities": entities,
            "areas": [{"area_id": "bath", "name": "Bath"}],
        },
        entries=[GATEWAY],
        devices=[_device("g", "GW2"), _device(NEW_ID, "GW2_D1", name="Lamp")],
    )
    await restorer.restore_integration()
    assert home.sent_to("config/device_registry/update") == [
        {
            "device_id": NEW_ID,
            "area_id": "bath",
            "name_by_user": "Desk",
            "labels": ["night"],
            "disabled_by": "user",
        }
    ]
    assert restorer.maps.hex_ids[OLD_ID] == NEW_ID
    assert restorer.report.manual == [
        "Device 'Gone (Bath)' is missing on the gateway (not learned in?).",
        "1 saved entities do not exist in the target (devices are missing or "
        "have other functions).",
    ]


async def test_devices_of_a_missing_gateway_are_mentioned_once() -> None:
    """One line for the gateway instead of one for each of its devices."""
    owner = {"entity_id": "light.a", "key": "light|@GW@_D9", "device_id": OLD_ID}
    restorer = _restorer(
        _Home(),
        {
            "gateways": [
                {"entry_id": "one", "prefix": "GW1", "title": "One"},
                {"entry_id": "two", "prefix": "GW2", "title": "Two"},
            ],
            "devices": [{"id": OLD_ID, "keys": ["@GW@_D9"], "name": "Lamp"}],
            "entities": [{**owner, "config_entry_id": "two"}],
        },
        entries=[GATEWAY],
        devices=[_device("g", "GW1"), _device("x", "GW1_D1")],
    )
    await restorer.restore_integration()
    (line,) = restorer.report.manual
    assert "Gateway 'Two' is not set up" in line


def _form(**values: Any) -> tuple[int, dict[str, Any]]:
    fields = [{"name": name, "default": value} for name, value in values.items()]
    return 200, {"type": "form", "flow_id": "1", "data_schema": fields}


SAVED_GATEWAY = {
    "entry_id": "old",
    "prefix": "GW1",
    "title": "My cellar",
    "host": "192.0.2.1",
    "pref_disable_polling": True,
    "options": {"values": {"interval": 5, "allow_setting_writes": True}},
}


async def _gateway_settings(
    home: _Home, saved: dict[str, Any], *, options: bool = True, overwrite: bool = False
) -> Restorer:
    restorer = _restorer(
        home,
        {"gateways": [saved]},
        overwrite=overwrite,
        entries=[{**GATEWAY, "supports_options": options}],
        devices=[_device("g", "GW1"), _device("x", "GW1_D1")],
    )
    await restorer.restore_integration()
    return restorer


async def test_gateway_settings_come_back_except_the_write_access(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Title and options are set; what needs a confirmation is left alone."""
    caplog.set_level("DEBUG")
    home = _Home(
        rest={
            ("POST", FLOW): _form(host="192.0.2.2"),
            ("POST", OPTIONS): _form(interval=1, allow_setting_writes=False),
            ("POST", f"{OPTIONS}/1"): (200, {"type": "create_entry"}),
        }
    )
    restorer = await _gateway_settings(home, SAVED_GATEWAY)
    assert "now runs at 192.0.2.2, the backup has 192.0.2.1" in caplog.text
    assert home.sent_to("config_entries/update") == [
        {"entry_id": "gw", "title": "My cellar", "pref_disable_polling": True}
    ]
    assert home.sent_to(f"POST {OPTIONS}/1") == [
        {"interval": 5, "allow_setting_writes": False}
    ]
    assert "'allow_setting_writes' was on in the backup" in restorer.report.manual[0]
    assert restorer.report.counts == {"Gateway settings applied": 2}


@pytest.mark.parametrize("overwrite", [False, True])
async def test_the_present_gateway_keeps_its_settings_without_overwrite(
    overwrite: bool, caplog: pytest.LogCaptureFixture
) -> None:
    """And the write access is never switched off, not even with it."""
    caplog.set_level("DEBUG")
    home = _Home(
        rest={
            ("POST", OPTIONS): _form(interval=1, allow_setting_writes=True),
            ("POST", f"{OPTIONS}/1"): (200, {"type": "create_entry"}),
        }
    )
    options = {"values": {"interval": 5, "allow_setting_writes": False}}
    saved = {**SAVED_GATEWAY, "entry_id": "gw", "options": options}
    restorer = await _gateway_settings(home, saved, overwrite=overwrite)
    kept = "Gateway 'Cellar' differs from the backup" in caplog.text
    assert kept is not overwrite
    assert home.sent_to(f"POST {OPTIONS}/1") == (
        [{"interval": 5, "allow_setting_writes": True}] if overwrite else []
    )
    assert restorer.report.counts == (
        {"Gateway settings applied": 2} if overwrite else {}
    )
    assert restorer.report.manual == []


async def test_gateway_options_behind_the_options_menu_are_read_and_written() -> None:
    """The options dialog of the integration opens with a menu."""
    menu = (
        200,
        {"type": "menu", "flow_id": "1", "menu_options": ["write_access", "rooms"]},
    )
    form = _form(allow_setting_writes=True, interval=1)
    done = (200, {"type": "create_entry"})
    home = _Home(
        rest={
            ("POST", OPTIONS): menu,
            ("POST", f"{OPTIONS}/1"): lambda body: (
                form if "next_step_id" in body else done
            ),
        }
    )
    client: Any = home
    assert (await read_entry_options(client, "gw"))["values"] == {
        "allow_setting_writes": True,
        "interval": 1,
    }
    restorer = await _gateway_settings(home, SAVED_GATEWAY)
    assert home.sent_to(f"POST {OPTIONS}/1")[-1] == SAVED_GATEWAY["options"]["values"]
    assert restorer.report.counts["Gateway settings applied"] == 2


async def test_an_options_menu_that_fails_is_closed() -> None:
    menu = (200, {"type": "menu", "flow_id": "1", "menu_options": ["write_access"]})
    home = _Home(rest={("POST", OPTIONS): menu, ("POST", f"{OPTIONS}/1"): (500, None)})
    client: Any = home
    assert await read_entry_options(client, "gw") == {"error": "HTTP 500"}
    assert len(home.sent_to(f"DELETE {OPTIONS}/1")) == 1


async def test_gateway_options_are_only_written_when_they_differ() -> None:
    """Unreadable, equal or only waiting for a confirmation: nothing is sent."""
    saved = {**SAVED_GATEWAY, "title": "Cellar", "pref_disable_polling": None}
    del saved["host"]
    equal = _form(interval=5, allow_setting_writes=True)
    unconfirmed = _form(interval=5, allow_setting_writes=False)
    # Already confirmed there, so only the other option is written.
    home = _Home(
        rest={
            ("POST", OPTIONS): _form(interval=1, allow_setting_writes=True),
            ("POST", f"{OPTIONS}/1"): (200, {"type": "create_entry"}),
        }
    )
    restorer = await _gateway_settings(home, saved)
    assert home.sent_to(f"POST {OPTIONS}/1") == [saved["options"]["values"]]
    assert restorer.report.manual == []
    for answer in ((500, None), equal, unconfirmed):
        home = _Home(rest={("POST", OPTIONS): answer})
        restorer = await _gateway_settings(home, saved)
        assert restorer.report.counts == {}
        assert len(restorer.report.manual) == int(answer is unconfirmed)
    home = _Home()
    restorer = await _gateway_settings(home, saved, options=False)
    assert restorer.report.counts == {} and home.sent_to(f"POST {OPTIONS}") == []


@pytest.mark.parametrize(
    ("start", "end", "message"),
    [
        ((500, None), None, "options cannot be changed (HTTP 500)"),
        (_form(a=1), (400, "bad"), "options: HTTP 400: bad"),
        (_form(a=1), (200, {"type": "abort"}), "options not accepted (abort)"),
        (
            _form(a=1),
            (200, {"type": "form", "errors": {"a": "bad"}}),
            "options not accepted (form)",
        ),
    ],
)
async def test_refused_options_are_an_error_and_not_counted(
    start: Any, end: Any, message: str
) -> None:
    """Nothing claims to be changed that Home Assistant did not take."""
    home = _Home(rest={("POST", OPTIONS): start, ("POST", f"{OPTIONS}/1"): end})
    restorer = _restorer(home)
    await restorer.submit_options("e", {"a": 1}, {"a": 2}, "Helpers updated", "X")
    assert restorer.report.counts == {}
    assert restorer.report.errors == [f"X: {message}"]


# -- helpers -------------------------------------------------------------------------


def _number(key: str) -> dict[str, Any]:
    return {
        "entity_id": f"input_number.{key}",
        "domain": "input_number",
        "item": {"id": key, "name": key},
    }


@pytest.mark.parametrize("apply", [False, True])
async def test_no_helper_is_created_while_the_list_is_unreadable(apply: bool) -> None:
    """It might be there already and would then exist twice."""
    home = _Home({"input_number/list": DEAD})
    backup = {"storage_helpers": [_number("a"), _number("b")]}
    restorer = _restorer(home, backup, apply=apply)
    await restorer.restore_storage_helpers()
    assert [name for name, _ in home.sent] == ["input_number/list"]
    assert restorer.report.counts == {}
    assert restorer.report.errors == ["input_number not available: down"]


async def test_helpers_from_yaml_or_refused_ones_are_not_created() -> None:
    """An ID in use stays, and a refusal is no reason to wait."""
    home = _Home({"input_number/create": DEAD})
    restorer = _restorer(
        home,
        {"storage_helpers": [_number("a"), _number("b")]},
        states={"input_number.a": {}},
    )
    await restorer.restore_storage_helpers()
    assert home.sent_to("input_number/create") == [{"name": "b"}]
    assert home.sent_to("config/entity_registry/list") == []
    assert restorer.report.errors == ["create input_number.b ('b'): down"]


async def test_a_present_helper_is_left_alone_without_overwrite() -> None:
    """Its values may differ; a new one may not show up in time."""
    home = _Home(
        {
            "input_number/list": [{"id": "a", "name": "Changed"}],
            "input_number/create": {"id": "b"},
        }
    )
    backup = {
        "storage_helpers": [_number("a"), _number("b")],
        "entities": [{"entity_id": "input_number.b", "icon": "mdi:b"}],
    }
    restorer = _restorer(home, backup)
    with pytest.MonkeyPatch.context() as patches:
        patches.setattr(common, "REGISTRY_WAIT_SECONDS", -1)
        await restorer.restore_storage_helpers()
    changes = [name for name, _ in home.sent if name.endswith(("/update", "/create"))]
    assert changes == ["input_number/create"]
    assert restorer.report.errors == [] and restorer.planned == set()


def _helper(domain: str = "min_max", **fields: Any) -> dict[str, Any]:
    return {
        "domain": domain,
        "title": "Mean",
        "helper_type": "sensor",
        "entity_ids": ["sensor.mean"],
        "options": {"values": {"a": 1}},
        **fields,
    }


SWITCH_AS_LIGHT = {
    "domain": "switch_as_x",
    "title": "Lamp",
    "helper_type": "light",
    "entity_ids": ["light.lamp"],
    "source_entity_id": "switch.lamp",
    "options": {"menu": []},
}


def test_a_switch_that_is_already_a_light_is_found_by_its_source() -> None:
    """The helper may have another entity ID than in the backup."""
    options = {"switch_as_x": {"entity_id": "switch.lamp"}}
    fields: dict[str, Any] = {"platform": "switch_as_x", "options": options}
    light = _entity("light.other", **fields)
    restorer = _restorer(_Home(), entities=[_entity("fan.lamp", **fields), light])
    assert restorer.helper_exists(SWITCH_AS_LIGHT) is light
    restorer.snap = _snapshot(entities=[_entity("light.other")])
    assert restorer.helper_exists(SWITCH_AS_LIGHT) is None
    # Older backups do not say whether the switch was inverted.
    assert "invert" not in restorer.helper_values(SWITCH_AS_LIGHT)
    inverted = {**SWITCH_AS_LIGHT, "invert": True}
    assert restorer.helper_values(inverted)["invert"] is True


def _helper_home(**answers: Any) -> _Home:
    listed: dict[str, Any] = {"helper": {"min_max": {}, "switch_as_x": {}}}
    return _Home(
        {
            "integration/descriptions": {"core": listed, "custom": {"helper": {}}},
            **answers,
        }
    )


async def test_helpers_wait_for_the_ones_they_use() -> None:
    """The order in the file does not matter; a missing source is named."""
    first = _helper(entity_ids=["sensor.one"], title="One")
    second = _helper(
        entity_ids=["sensor.two"],
        title="Two",
        options={"values": {"entity_ids": ["sensor.one"]}},
    )
    entities = [
        {"entity_id": "sensor.one"},
        {"entity_id": "sensor.two"},
        {"entity_id": "switch.lamp"},
    ]
    restorer = _restorer(
        _helper_home(),
        {"entry_helpers": [second, SWITCH_AS_LIGHT, first], "entities": entities},
        apply=False,
    )
    await restorer.restore_entry_helpers()
    assert restorer.report.steps == [
        "Helpers created: create Helper 'One' (min_max)",
        "Helpers created: create Helper 'Two' (min_max)",
    ]
    assert restorer.report.manual == [
        "Helper 'Lamp' (switch_as_x): switch.lamp is still missing, helper not created."
    ]


async def test_a_helper_without_saved_options_is_left_to_the_user() -> None:
    """Guessed options would make another helper."""
    home = _helper_home()
    helper = _helper(options={"error": "HTTP 500"})
    restorer = _restorer(home, {"entry_helpers": [helper]})
    await restorer.restore_entry_helpers()
    assert "the options are missing in the backup" in restorer.report.manual[0]
    assert restorer.report.counts == {}


CREATED = (200, {"type": "create_entry", "result": {"entry_id": "new"}})


async def test_a_new_helper_keeps_working_without_its_title(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A refused title is an error, the entity still gets its ID back."""
    monkeypatch.setattr(common, "REGISTRY_WAIT_SECONDS", 0)
    new = _entity("sensor.new", config_entry_id="new")
    home = _helper_home(
        **{"config_entries/update": DEAD, "config/entity_registry/list": [new]}
    )
    home.views["POST", FLOW] = CREATED
    entities = [{"entity_id": "sensor.mean"}, {"entity_id": "binary_sensor.mean"}]
    helper = _helper(entity_ids=[e["entity_id"] for e in entities])
    restorer = _restorer(home, {"entry_helpers": [helper], "entities": entities})
    await restorer.restore_entry_helpers()
    label = "Helper 'Mean' (min_max)"
    assert restorer.report.errors == [f"{label}: title not set (down)"]
    # The binary sensor did not appear, so only the sensor is renamed.
    assert home.sent_to("config/entity_registry/update") == [
        {"entity_id": "sensor.new", "new_entity_id": "sensor.mean"}
    ]


STEP = f"{FLOW}/1"
MENU = {"type": "menu", "flow_id": "1", "menu_options": ["sensor"]}
REFUSED = {"type": "form", "step_id": "user", "errors": {"base": "bad"}}
NEEDS_B = {"type": "form", "data_schema": [{"name": "b", "required": True}]}


@pytest.mark.parametrize(
    ("answers", "message", "closed"),
    [
        ([(500, "x")], "the flow does not start (HTTP 500: x)", False),
        ([(200, {"type": "abort", "reason": "full"})], "aborted (full)", False),
        ([(200, {**MENU, "menu_options": ["light"]})], "is not in the menu", True),
        ([_form(a=1), (200, REFUSED)], "refused {'base': 'bad'}", True),
        ([(200, MENU), (200, NEEDS_B)], "values are missing for ['b']", True),
        ([_form(a=1), (200, {"type": "progress"})], "unexpected answer", True),
        ([_form(a=1), (400, "bad")], "HTTP 400: bad", True),
        ([(200, MENU)], "the flow does not end", True),
    ],
)
async def test_a_flow_that_does_not_finish_creates_nothing(
    answers: list[Any], message: str, closed: bool
) -> None:
    """Every dead end is reported and an open dialog is closed."""
    if len(answers) > 1 and answers[1][1] is REFUSED:
        # The first form is the same step as the refused one.
        answers = [(200, {**answers[0][1], "step_id": "user"}), answers[1]]
    home = _helper_home()
    home.views["POST", FLOW] = answers[0]
    home.views["POST", STEP] = answers[-1]
    home.views["DELETE", STEP] = (200, {})
    restorer = _restorer(home, {"entry_helpers": [_helper()]})
    await restorer.restore_entry_helpers()
    (error,) = restorer.report.errors
    assert message in error
    assert restorer.report.counts == {}
    assert len(home.sent_to(f"DELETE {STEP}")) == int(closed)


async def _update_helper(
    home: _Home, options: dict[str, Any], **fields: Any
) -> Restorer:
    existing = _entity("sensor.mean", platform="min_max", **fields)
    restorer = _restorer(
        home,
        {"entry_helpers": [_helper(options=options)]},
        overwrite=True,
        entities=[existing],
        entries=[{"entry_id": "h", "domain": "min_max", "title": "Mean"}],
    )
    await restorer.restore_entry_helpers()
    return restorer


async def test_options_of_a_present_helper_are_only_set_when_known() -> None:
    """Unknown options on either side are left to the user."""
    values = {"values": {"a": 1}}
    home = _helper_home()
    home.views["POST", OPTIONS] = (500, None)
    for options, entry in (({"error": "x"}, "h"), (values, "h")):
        restorer = await _update_helper(home, options, config_entry_id=entry)
        assert "could not be compared" in restorer.report.manual[0]
    # A helper without any options, and one that is not a config entry.
    for options, entry in (({}, "h"), (values, None)):
        restorer = await _update_helper(home, options, config_entry_id=entry)
        assert restorer.report.manual == [] and restorer.report.counts == {}

    home.views["POST", OPTIONS] = _form(a=1)
    restorer = await _update_helper(home, values, config_entry_id="h")
    assert restorer.report.counts == {}

    # What was refused does not count as something the backup runs.
    home.views["POST", OPTIONS] = _form(a=2)
    home.views["POST", f"{OPTIONS}/1"] = (400, "bad")
    action = {"values": {"a": {"action": "lock.unlock"}}}
    restorer = await _update_helper(home, action, config_entry_id="h")
    assert restorer.report.errors and restorer.report.actions == set()


# -- automations, dashboards, blueprints --------------------------------------------


async def test_a_refused_automation_is_an_error() -> None:
    """It is neither counted nor waited for."""
    home = _Home()
    config = {
        "kind": "automation",
        "key": "1",
        "entity_id": "automation.a",
        "config": {"alias": "A"},
    }
    restorer = _restorer(home, {"configs": [config]})
    await restorer.restore_configs()
    assert restorer.report.errors == ["automation 'A': HTTP 404: None"]
    assert restorer.report.counts == {}
    assert home.sent_to("config/entity_registry/list") == []


async def test_the_check_counts_on_an_automation_that_is_not_loaded() -> None:
    """Its configuration is there, so a helper that uses it is not held back."""
    config = {
        "kind": "automation",
        "key": "1",
        "entity_id": "automation.a",
        "config": {"alias": "A"},
    }
    path = "/api/config/automation/config/1"
    home = _Home(rest={("GET", path): (200, {"alias": "A"})})
    backup = {"configs": [config], "entities": [{"entity_id": "automation.a"}]}
    restorer = _restorer(home, backup, apply=False)
    await restorer.restore_configs()
    assert restorer.planned == {"automation.a"}
    assert restorer.report.counts == {}


async def test_dead_references_are_repaired_where_possible() -> None:
    """Items from YAML are skipped, a refusal is reported, live IDs are named."""
    entities = [
        _entity("automation.yaml", unique_id="yaml"),
        _entity("automation.a", unique_id="a"),
        _entity("automation.b", unique_id="b"),
    ]
    path = "/api/config/automation/config/"
    home = _Home(
        {"automation/config": {"config": {"target": {"device_id": OLD_ID}}}},
        rest={
            ("GET", f"{path}a"): (200, {"alias": "A", "device_id": OLD_ID}),
            ("GET", f"{path}b"): (200, {"alias": "B"}),
            ("POST", f"{path}a"): (400, "bad"),
        },
    )
    for apply in (False, True):
        unknown = (
            []
            if apply
            else [
                "automation 'A': it is not known whether it was on. Please check after "
                "the restore whether it is on or off."
            ]
        )
        restorer = _restorer(home, apply=apply, entities=entities)
        restorer.replace_id({"id": OLD_ID}, {"id": NEW_ID}, ("Lamp", "Lamp"))
        restorer.kept_ids = 2
        await restorer.repair_references(set())
        assert "2 devices or entities" in restorer.report.manual[0]
        assert (
            restorer.report.manual[1:]
            == [
                "automation.yaml is in a YAML file and still names what is gone. "
                f"Please replace it there: {OLD_ID} → {NEW_ID}"
            ]
            + unknown
        )
        assert len(restorer.report.references) == 1
        assert restorer.report.counts == ({} if apply else {"References repaired": 1})
        errors = ["automation 'A': HTTP 400: bad"] if apply else []
        assert restorer.report.errors == errors
    assert home.sent_to(f"POST {path}a") == [{"alias": "A", "device_id": NEW_ID}]


def _dashboard(url: str | None = "wall", **fields: Any) -> dict[str, Any]:
    return {"url_path": url, "title": url, "config": {"title": "saved"}, **fields}


async def _restore_dashboards(
    home: _Home, *saved: dict[str, Any], overwrite: bool = False
) -> Restorer:
    restorer = _restorer(home, {"dashboards": list(saved)}, overwrite=overwrite)
    await restorer.restore_dashboards()
    return restorer


async def test_dashboards_are_never_written_blindly() -> None:
    """No list, YAML, a refused creation or an unreadable one: no write."""
    restorer = await _restore_dashboards(
        _Home({"lovelace/dashboards/list": DEAD}), _dashboard()
    )
    assert restorer.report.errors == ["Dashboards cannot be read: down"]

    home = _Home({"lovelace/dashboards/create": DEAD, "lovelace/config": DEAD})
    restorer = await _restore_dashboards(
        home, _dashboard("yaml", mode="yaml"), _dashboard(), _dashboard(None)
    )
    assert restorer.report.manual == [
        "Dashboard 'yaml' is YAML, please copy it by hand."
    ]
    assert restorer.report.errors == [
        "create Dashboard 'wall': down",
        "Dashboard 'Overview': cannot be read (down)",
    ]
    assert home.sent_to("lovelace/config/save") == []


async def test_the_overview_is_written_only_when_it_is_empty_or_different() -> None:
    """A generated overview has no configuration yet."""
    home = _Home({"lovelace/config": HAError("lovelace/config: config_not_found")})
    await _restore_dashboards(home, _dashboard(None))
    assert home.sent_to("lovelace/config/save") == [
        {"url_path": None, "config": {"title": "saved"}}
    ]
    home = _Home({"lovelace/config": {"title": "saved"}})
    restorer = await _restore_dashboards(home, _dashboard(None))
    assert restorer.report.counts == {}


async def _restore_blueprint(
    home: _Home, *, load_yaml: Any = None, overwrite: bool = True, **fields: Any
) -> Restorer:
    record = {"domain": "script", "path": "a.yaml", "content": "a: 1", **fields}
    restorer = _restorer(
        home, {"blueprints": [record]}, overwrite=overwrite, load_yaml=load_yaml
    )
    await restorer.restore_blueprints()
    return restorer


async def test_a_blueprint_is_searched_as_text_without_a_loader() -> None:
    """The check says that it only had a rough look."""
    content = "actions:\n  - action: lock.unlock\n"
    home = _Home({"blueprint/list": DEAD})
    restorer = await _restore_blueprint(
        home, content=content, source_url="https://a.invalid"
    )
    assert restorer.report.actions == {
        "Blueprint script/a.yaml",
        "lock.unlock",
        "blueprint only searched roughly, please have a look",
    }
    assert home.sent_to("blueprint/save") == [
        {
            "domain": "script",
            "path": "a.yaml",
            "yaml": content,
            "source_url": "https://a.invalid",
        }
    ]


@pytest.mark.parametrize(
    ("content", "reason"),
    [
        ("a: !input [x]\nb: !includ%65 secrets.yaml\n", "with !include"),
        ("a: !input {q: 1}\nb: !<!secre%74> password\n", "with !secret"),
        ("%TAG !e! !env_\n---\na: !input [x]\nb: !e!var HOME\n", "with !env_var"),
        ("? [1, 2]\n: 1\nb: !includ%65 secrets.yaml\n", "could not be checked"),
        ("a: !!python/name:os.system x\n", "could not be checked"),
        ("a: [\n", "could not be checked"),
        ("# nothing\n", "could not be checked"),
        # Home Assistant follows the first of two equal keys as well.
        ("a: !include_dir_list /\na: 1\n", "with !include_dir_list"),
        ("a: !!pairs [x: !include secrets.yaml]\n", "could not be checked"),
        ("a: !!omap [x: !include secrets.yaml]\n", "could not be checked"),
        ("a: !!set {? !env_var HOME}\n", "could not be checked"),
        ("a: &a {x: *a}\n", "could not be checked"),
        pytest.param(
            "a: " + "[" * 250 + "]" * 250, "could not be checked", id="nested"
        ),
        pytest.param(
            f"a: &a {'x' * 100_000}\nb: [{'*a, ' * 1000}]\n",
            "could not be checked",
            id="repeated",
        ),
        pytest.param(f"a: 1 # {' ' * 5_000_000}\n", "could not be checked", id="long"),
    ],
)
async def test_a_blueprint_that_hides_a_tag_is_not_written(
    content: str, reason: str
) -> None:
    """Home Assistant might follow what the check could not read."""
    home = _Home({"blueprint/list": {}})
    restorer = await _restore_blueprint(home, content=content, load_yaml=_load_yaml)
    assert home.sent_to("blueprint/save") == []
    assert restorer.report.counts == {} and restorer.report.actions == set()
    assert reason in restorer.report.errors[0]


def _nested(merge: bool) -> str:
    """Return a few lines that stand for a hundred million values."""
    lines = ["a0: &a0 {k: 1}"]
    for n in range(1, 9):
        parts = ", ".join([f"*a{n - 1}"] * 10)
        lines.append(
            f"a{n}: &a{n} " + (f"{{<<: [{parts}]}}" if merge else f"[{parts}]")
        )
    return "\n".join(lines)


@pytest.mark.parametrize("merge", [False, True])
async def test_a_blueprint_too_large_with_its_aliases_is_not_written(
    merge: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Home Assistant would write all of it out."""
    copied = 0
    flatten = SafeConstructor.flatten_mapping

    def counted(self: Any, node: Any) -> None:
        nonlocal copied
        flatten(self, node)
        copied += len(node.value)
        assert copied < 300_000

    monkeypatch.setattr(SafeConstructor, "flatten_mapping", counted)
    home = _Home({"blueprint/list": {}})
    restorer = await _restore_blueprint(
        home, content=_nested(merge), load_yaml=_load_yaml
    )
    assert home.sent_to("blueprint/save") == []
    assert "could not be checked" in restorer.report.errors[0]


def test_ordinary_yaml_of_a_blueprint_is_read_as_before() -> None:
    """Anchors, merge keys, inputs and equal keys are in use."""
    text = """
blueprint: {name: A, domain: script, input: {lamp: {selector: {area: {}}}}}
base: &base {action: light.turn_on, target: &to {area_id: !input lamp}}
sequence:
  - <<: *base
    target: *to
  - {<<: [*base, {data: {a: 1}}], alias: B}
mode: single
mode: queued
since: 2026-01-01
"""
    parsed = _load_yaml(text)
    target = {"area_id": Input("lamp")}
    assert parsed["mode"] == "queued"
    assert parsed["sequence"] == [
        {"action": "light.turn_on", "target": target},
        {
            "action": "light.turn_on",
            "target": target,
            "data": {"a": 1},
            "alias": "B",
        },
    ]
    assert _yaml_tags(text) == set()
    assert place_inputs(parsed) == {"lamp": "area_id"}


def test_large_blueprints_are_read() -> None:
    """Those of this project, and one many times as large as any in use."""
    files = list(Path("blueprints").rglob("*.yaml"))
    assert files
    step = """
  - alias: Step
    if: [{condition: template, value_template: "{{ is_state('light.a', 'on') }}"}]
    then: [{action: light.turn_off, target: {entity_id: !input lamp}}]
"""
    for text in (*(f.read_text("utf-8") for f in files), "a:" + step * 5000):
        assert _load_yaml(text) is not None and _yaml_tags(text) == set()


def test_sections_of_a_blueprint_are_searched_once() -> None:
    """A group of inputs that contains itself has an end."""

    class _Group(dict[str, Any]):
        looks = 0

        def items(self) -> Any:
            self.looks += 1
            assert self.looks < 10
            return super().items()

    area = {"selector": {"area": {}}}
    group = _Group(room=area)
    group["part"] = {"input": group}
    assert place_inputs({"blueprint": {"input": group}}) == {"room": "area_id"}
    sections = {"part": {"input": {"room": area, "deeper": {"input": {"x": area}}}}}
    assert place_inputs({"blueprint": {"input": sections}}) == {"room": "area_id"}


async def test_what_is_no_blueprint_at_all_is_left_to_home_assistant() -> None:
    """It refuses such a text itself."""
    home = _Home({"blueprint/list": {}, "blueprint/save": DEAD})
    restorer = await _restore_blueprint(home, content="- a\n", load_yaml=_load_yaml)
    assert restorer.report.errors and restorer.report.actions == set()
    home.answers["blueprint/save"] = {}
    restorer = await _restore_blueprint(home, content="- a\n", load_yaml=_load_yaml)
    assert restorer.report.actions == {"Blueprint script/a.yaml"}


async def test_the_list_of_blueprints_is_read_once() -> None:
    """Several of one kind do not ask again."""
    home = _Home({"blueprint/list": {}})
    records = [
        {"domain": "script", "path": path, "content": "a: 1"} for path in ("a", "b")
    ]
    restorer = _restorer(home, {"blueprints": records})
    await restorer.restore_blueprints()
    assert len(home.sent_to("blueprint/list")) == 1
    assert restorer.report.counts == {"Blueprints created": 2}


async def test_a_broken_blueprint_is_replaced_only_with_overwrite() -> None:
    """Home Assistant lists it with an error; the refusal is reported."""
    for overwrite in (False, True):
        home = _Home(
            {"blueprint/list": {"a.yaml": {"error": "x"}}, "blueprint/save": DEAD}
        )
        restorer = await _restore_blueprint(home, overwrite=overwrite)
        sent = home.sent_to("blueprint/save")
        assert restorer.report.actions == set()
        if overwrite:
            assert sent[0]["allow_override"] and len(restorer.report.errors) == 1
        else:
            assert sent == [] and "cannot read it" in restorer.report.manual[0]


async def test_a_present_blueprint_needs_a_file_to_compare_with(tmp_path: Any) -> None:
    """Without the folder nobody can tell whether it changed."""
    home = _Home({"blueprint/list": {"a.yaml": {"metadata": {}}}})
    restorer = await _restore_blueprint(home)
    assert "could not be compared" in restorer.report.manual[0]

    file = tmp_path / "blueprints/script/a.yaml"
    file.parent.mkdir(parents=True)
    for present, writes in (("a: 1\n", 0), ("a: 2\n", 1)):
        file.write_text(present)
        home.sent.clear()
        record = {"domain": "script", "path": "a.yaml", "content": "a: 1"}
        source = {"origin": "config_dir", "source_url": "https://a.invalid"}
        restorer = _restorer(home, {"blueprints": [{**record, **source}]})
        restorer.overwrite = True
        restorer.args.config_dir = str(tmp_path)
        await restorer.restore_blueprints()
        sent = home.sent_to("blueprint/save")
        assert len(sent) == writes and restorer.report.manual == []
    assert sent[0]["source_url"] == "https://a.invalid"


# -- compare -------------------------------------------------------------------------


def test_the_comparison_names_what_is_gone_new_or_renamed() -> None:
    """Floors, gateways, devices and entities, with the new ID after a rename."""
    old: dict[str, Any] = {
        "floors": [{"name": "Attic"}],
        "gateways": [
            {"entry_id": "a", "prefix": "GW1", "title": "One"},
            {"entry_id": "b", "prefix": "GW2", "title": "Two", "options": {}},
        ],
        "devices": [{"id": OLD_ID, "keys": ["@GW@_D1"], "name": "Lamp"}],
        "entities": [
            {"entity_id": "light.a", "key": "light|@GW@_D1", "config_entry_id": "b"},
            {"entity_id": "light.gone"},
        ],
        "configs": [
            {
                "kind": "script",
                "key": "s",
                "entity_id": "script.s",
                "config": {"entity_id": "light.a"},
            }
        ],
    }
    script = {**old["configs"][0], "config": {"entity_id": "light.b"}}
    new: dict[str, Any] = {
        "floors": [{"name": "Cellar"}],
        "gateways": [
            {
                "entry_id": "b",
                "prefix": "GW2",
                "title": "Two",
                "options": {"values": {"interval": 5}},
            }
        ],
        "devices": [{"id": NEW_ID, "keys": ["@GW@_D2"], "name": "Gate"}],
        "entities": [
            {"entity_id": "light.b", "key": "light|@GW@_D1", "config_entry_id": "b"}
        ],
        "configs": [script],
    }
    assert Comparison(old, new).run().sections == {
        "Floors": ["+ Cellar", "- Attic"],
        "Gateways": ["- One", "~ Two: options"],
        "Devices": ["- Lamp", "+ Gate"],
        "Entities": ["- light.gone", "~ light.a: entity_id 'light.a' -> 'light.b'"],
    }
    script["config"] = {"entity_id": "light.c"}
    sections = Comparison(old, new).run().sections
    assert sections["Automations, scripts, scenes"] == ["~ script.s"]


@pytest.mark.parametrize(
    ("change", "same"),
    [
        ({"content": "a:   1 # note"}, True),
        ({"content": "a: 2"}, False),
        ({"content": "a: ["}, False),
        ({"content": None}, True),
        ({"content": "a: 2", "origin": "source_url"}, True),
    ],
)
def test_blueprints_are_compared_by_what_they_say(
    change: dict[str, Any], same: bool
) -> None:
    """Home Assistant writes the file anew; that alone is no difference."""

    def load(text: str) -> Any:
        return None if text == "a: [" else text.partition("#")[0].split()

    record = {
        "domain": "script",
        "path": "a.yaml",
        "content": "a: 1",
        "origin": "config_dir",
    }
    old, new = {"blueprints": [record]}, {"blueprints": [{**record, **change}]}
    sections = Comparison(old, new, load).run().sections
    assert sections == ({} if same else {"Blueprints": ["~ script/a.yaml"]})


# -- unreadable is not the same as missing -------------------------------------------


async def test_a_backup_says_what_it_could_not_read() -> None:
    """Otherwise it would look complete; a helper that is off is no gap."""
    home: Any = _built_home()
    home.answers |= {
        "input_number/list": HAError("input_number/list: no answer"),
        "counter/list": HAError("counter/list: unknown_command Unknown command."),
        "lovelace/dashboards/list": DEAD,
    }
    args = argparse.Namespace(
        integration="opus_greennet", everything=False, skip=[], config_dir=None
    )
    backup = await build_backup(home, args)
    assert backup is not None
    assert "Dashboards cannot be read: down" in backup["warnings"]
    helpers = [line for line in backup["warnings"] if "not available" in line]
    assert helpers == ["input_number not available: input_number/list: no answer"]


async def test_a_dashboard_that_could_not_be_read_is_named() -> None:
    """One that was never saved is not worth a note."""

    def config(fields: Any) -> Any:
        raise HAError("config_not_found" if fields["url_path"] is None else "down")

    listed = [{"url_path": "wall", "title": "Wall"}, {"url_path": "hall"}]
    home: Any = _Home({"lovelace/dashboards/list": listed, "lovelace/config": config})
    warnings: list[str] = []
    assert await backup_dashboards(home, {"light.a"}, False, warnings) == []
    assert warnings == [
        "Dashboard 'Wall': cannot be read (down)",
        "Dashboard 'hall': cannot be read (down)",
    ]


@pytest.mark.parametrize("apply", [False, True])
async def test_an_automation_that_cannot_be_read_is_not_written(apply: bool) -> None:
    """It may be there already and would be overwritten without being asked."""
    config = {
        "kind": "automation",
        "key": "1",
        "entity_id": "automation.a",
        "config": {"alias": "A"},
    }
    path = "/api/config/automation/config/1"
    home = _Home(rest={("GET", path): (500, "broken")})
    restorer = _restorer(home, {"configs": [config]}, apply=apply)
    await restorer.restore_configs()
    assert [name for name, _ in home.sent] == [f"GET {path}"]
    assert restorer.report.counts == {}
    assert restorer.report.errors == [
        "automation 'A': cannot be read (HTTP 500: broken)"
    ]


# -- found in review -----------------------------------------------------------------

UPDATE = "config/entity_registry/update"


def _registry(*entities: dict[str, Any], **answers: Any) -> _Home:
    """Answer like the entity registry: an ID can only be used once."""
    known = {entity["entity_id"]: dict(entity) for entity in entities}

    def update(fields: Any) -> Any:
        entity = known[fields["entity_id"]]
        if (new_id := fields.get("new_entity_id")) is not None:
            if new_id in known:
                raise HAError("already registered")
            known[new_id] = {**known.pop(entity["entity_id"]), "entity_id": new_id}
        return {}

    return _Home(
        {
            UPDATE: update,
            "config/entity_registry/get_entries": lambda fields: {
                entity_id: known.get(entity_id) for entity_id in fields["entity_ids"]
            },
            "config/entity_registry/list": lambda _: list(known.values()),
            **answers,
        }
    )


def _lamps(*names: str) -> list[dict[str, Any]]:
    """Return lamps whose registry ID tells which one it is."""
    return [
        _entity(f"light.{name}", platform="opus_greennet", id=str(number))
        for number, name in enumerate(names)
    ]


@pytest.mark.parametrize("apply", [False, True])
@pytest.mark.parametrize(
    ("present", "saved"),
    [
        # Two that swapped, three in a circle, and a chain with a free end.
        (("a", "b"), ("b", "a")),
        (("a", "b", "c"), ("b", "c", "a")),
        (("a", "b", "c"), ("b", "c", "d")),
        # The place to step aside to is in use as well.
        (("a", "b", "a_moving"), ("b", "a", "a_moving")),
    ],
)
async def test_entities_get_each_others_ids_back(
    present: tuple[str, ...], saved: tuple[str, ...], apply: bool
) -> None:
    """An ID that becomes free during the restore is not taken."""
    lamps = _lamps(*present)
    home = _registry(*lamps)
    restorer = _restorer(home, apply=apply, entities=lamps)
    pairs = [
        (lamp, {"entity_id": f"light.{name}"})
        for lamp, name in zip(lamps, saved, strict=True)
    ]
    await restorer.rename_in_order(pairs)
    for lamp, record in pairs:
        await restorer.adopt_entity(lamp, record, "Entity")
    wanted = [f"light.{name}" for name in saved]
    assert restorer.report.errors == restorer.report.manual == []
    assert [lamp["entity_id"] for lamp in lamps] == wanted
    # The check goes on with the new IDs, though Home Assistant has the old ones.
    await restorer.refresh()
    found = sorted((e["id"], e["entity_id"]) for e in restorer.snap.entities)
    assert [entity_id for _, entity_id in found] == wanted
    assert bool(home.sent_to(UPDATE)) is apply


async def test_a_refused_rename_is_reported_once() -> None:
    """Neither a second try nor the rest of the circle adds to the noise."""
    lamps = _lamps("a", "b")
    home = _registry(*lamps, **{UPDATE: _steps_refuse_rename})
    restorer = _restorer(home, entities=lamps)
    pairs = [(lamps[0], {"entity_id": "light.c"})]
    await restorer.rename_in_order(pairs)
    await restorer.adopt_entity(*pairs[0], "Entity")
    assert len(restorer.report.errors) == 1
    # Two that want the same ID: the first gets it, the second is named.
    home = _registry(*lamps)
    restorer = _restorer(home, entities=lamps)
    pairs = [(lamp, {"entity_id": "light.c"}) for lamp in lamps]
    await restorer.rename_in_order(pairs)
    for pair in pairs:
        await restorer.adopt_entity(*pair, "Entity")
    assert restorer.report.errors == []
    assert "already taken" in restorer.report.manual[0]


@pytest.mark.parametrize(
    "refused",
    [("a", "a_moving"), ("b", "a"), ("a_moving", "b"), None],
)
async def test_the_one_that_stepped_aside_goes_back(
    refused: tuple[str, str] | None,
) -> None:
    """If a swap fails halfway, it gets its ID back unless that is in use."""
    lamps = _lamps("a", "b")
    home = _registry(*lamps)
    allowed = home.answers[UPDATE]

    def update(fields: Any) -> Any:
        names = fields["entity_id"], fields["new_entity_id"]
        if refused and names == tuple(f"light.{name}" for name in refused):
            raise HAError("refused")
        return allowed(fields)

    home.answers[UPDATE] = update
    # In the last case both want an ID that belongs to something else.
    other = _entity("light.c", id="9")
    restorer = _restorer(home, entities=[*lamps, other])
    names = ("light.b", "light.a") if refused else ("light.c", "light.c")
    await restorer.rename_in_order(
        [(lamp, {"entity_id": n}) for lamp, n in zip(lamps, names, strict=True)]
    )
    ids = [lamp["entity_id"] for lamp in lamps]
    if refused == ("a_moving", "b"):
        assert ids == ["light.a_moving", "light.a"]
    else:
        assert ids == ["light.a", "light.b"]


async def test_the_check_follows_the_states_of_renamed_entities() -> None:
    """After a swap each state is found under the new ID."""
    lamps = _lamps("a", "b")
    states = [{"entity_id": f"light.{n}", "attributes": {"was": n}} for n in "ab"]
    home = _registry(*lamps, get_states=states)
    restorer = _restorer(home, apply=False, entities=lamps)
    await restorer.rename_in_order(
        [(lamps[0], {"entity_id": "light.b"}), (lamps[1], {"entity_id": "light.a"})]
    )
    await restorer.refresh()
    assert {k: v["attributes"]["was"] for k, v in restorer.snap.states.items()} == {
        "light.b": "a",
        "light.a": "b",
    }


async def test_the_full_entry_is_read_before_the_rename() -> None:
    """Afterwards nobody answers to the old ID, and settings would look different."""
    lamp = _entity("light.lamp_2", id="1", icon="mdi:lamp")
    home = _registry(lamp)
    restorer = _restorer(home, entities=[_entity("light.lamp_2", id="1")])
    saved = {"entity_id": "light.lamp", "icon": "mdi:lamp"}
    await restorer.adopt_entity(restorer.snap.entities[0], saved, "Entity")
    assert len(home.sent_to(UPDATE)) == 1


async def test_the_check_names_references_to_new_items() -> None:
    """A new item gets a new registry ID; what points to it is changed."""
    restorer = _restorer(_Home(), apply=False)
    saved = {"entity_id": "light.lamp", "id": OLD_ID}
    await restorer.adopt_entity(None, saved, "Helper")
    assert restorer.repair("scene", "Scene", {"entity_id": OLD_ID}) != {
        "entity_id": OLD_ID
    }
    assert len(restorer.report.references) == 1


def test_entities_in_templates_are_found_and_rewritten() -> None:
    """Also behind a line break and in the form states.light.lamp.state."""
    text = "{{ states.light.lamp.state }}\nlight.other"
    entities, _ = referenced_tokens({"x": [text], "light.key": 1})
    assert entities >= {"light.lamp", "light.other", "light.key"}
    maps = Maps()
    maps.entity_ids |= {"light.lamp": "light.new", "light.other": "light.o2"}
    assert maps.rewrite(text) == "{{ states.light.new.state }}\nlight.o2"
    assert maps.rewrite("my.states.light.lamp") == "my.states.light.lamp"


def test_an_ignored_discovery_is_no_gateway() -> None:
    """There is nothing to back up behind it."""
    ignored = {**GATEWAY, "entry_id": "x", "source": "ignore"}
    assert select_gateways([GATEWAY, ignored], "opus_greennet") == [GATEWAY]


async def test_settings_that_no_form_shows_are_saved_and_used() -> None:
    """What was chosen in a later step is only stored."""
    home: Any = _built_home()
    home.stored = {"h2": {"group_type": "light", "all": True}}
    home.answers["config/entity_registry/list"].pop(2)
    home.views["GET", "/api/config/automation/config/b"] = (
        200,
        {"uses": ["light.lamp"]},
    )
    args = argparse.Namespace(
        integration="opus_greennet", everything=True, skip=[], config_dir=None
    )
    backup = await build_backup(home, args)
    assert backup is not None
    (other,) = [h for h in backup["entry_helpers"] if h["entry_id"] == "h2"]
    # Without an entity the stored kind tells which menu item it was.
    assert other["helper_type"] == "light"
    assert not any("could not be read" in line for line in backup["warnings"])
    restorer = _restorer(_Home())
    other["options"]["values"] = {"all": False}
    assert restorer.helper_values(other) == {"group_type": "light", "all": False}


async def test_a_helper_with_gaps_in_an_old_backup_is_named() -> None:
    """The form shows a field that the backup knows nothing about."""
    home = _helper_home()
    home.views["POST", FLOW] = _form(a=1, name="", tariffs=[])
    home.views["POST", STEP] = CREATED
    for options, open_points in (
        ({"values": {"a": 1}}, 1),
        ({"values": {"a": 1}, "stored": {"a": 1}}, 0),
    ):
        helper = _helper(options=options, entity_ids=[])
        restorer = _restorer(home, {"entry_helpers": [helper]})
        await restorer.restore_entry_helpers()
        assert restorer.report.counts == {"Helpers created": 1}
        assert len(restorer.report.manual) == open_points
        assert all("tariffs" in line for line in restorer.report.manual)


async def test_settings_that_cannot_be_set_back_are_named() -> None:
    """The options form does not offer them; the user learns the names."""
    home = _helper_home()
    home.views["POST", OPTIONS] = _form(a=1)
    home.stored = {"h": {"a": 1, "tariffs": ["day"]}}
    for saved, open_points in ((["day"], 0), (["night"], 1)):
        options = {"values": {"a": 1}, "stored": {"a": 1, "tariffs": saved}}
        restorer = await _update_helper(home, options, config_entry_id="h")
        assert len(restorer.report.manual) == open_points
        assert all("tariffs differ" in line for line in restorer.report.manual)


async def test_a_renamed_helper_is_not_created_twice() -> None:
    """Its entry tells that it is there; every entity gets its ID back."""
    entities = [
        _entity("sensor.new", platform="min_max", config_entry_id="h", id="1"),
        _entity("select.new", platform="min_max", config_entry_id="h", id="2"),
    ]
    home = _registry(*entities, **_helper_home().answers)
    saved = [
        {**entity, "entity_id": entity["entity_id"].replace("new", "old")}
        for entity in entities
    ]
    saved.append(_entity("sensor.never", platform="min_max", id="3"))
    ids = [entity["entity_id"] for entity in saved]
    restorer = _restorer(
        home,
        {"entry_helpers": [_helper(entry_id="h", entity_ids=ids)], "entities": saved},
        entities=entities,
        entries=[{"entry_id": "h", "domain": "min_max", "title": "Mean"}],
    )
    await restorer.restore_entry_helpers()
    assert restorer.report.counts == {"Entities renamed": 2}


async def test_helpers_without_entities_are_found_by_their_title() -> None:
    """There is nothing else to tell them by after a new start."""
    entry = {"entry_id": "now", "domain": "min_max", "title": "Mean"}
    for title, created in (("Mean", 0), ("Another", 1)):
        restorer = _restorer(
            _helper_home(),
            {"entry_helpers": [_helper(entry_id="was", title=title, entity_ids=[])]},
            apply=False,
            entries=[entry],
        )
        await restorer.restore_entry_helpers()
        assert restorer.report.counts.get("Helpers created", 0) == created


async def test_a_helper_that_was_created_again_is_set_back_under_its_new_id() -> None:
    """Home Assistant may give it another internal ID; the entity ID stays."""
    home = _Home({"input_number/list": [{"id": "new", "name": "Changed"}]})
    helper = _number("old")
    restorer = _restorer(
        home,
        {"storage_helpers": [helper]},
        overwrite=True,
        entities=[_entity(helper["entity_id"], unique_id="new")],
    )
    await restorer.restore_storage_helpers()
    (update,) = home.sent_to("input_number/update")
    assert update["input_number_id"] == "new"
    assert home.sent_to("input_number/create") == []
    # And the comparison does not call it different for that.
    same = {**helper, "item": {**helper["item"], "id": "new"}}
    result = Comparison({"storage_helpers": [helper]}, {"storage_helpers": [same]})
    assert result.run().sections == {}


def test_helpers_with_the_same_title_are_all_compared() -> None:
    """One of two that is gone or renamed is not hidden by the other."""
    first, second = _helper(entry_id="1"), _helper(entry_id="2")
    changed = {**second, "options": {"values": {"a": 2}}}

    def lines(old: list[Any], new: list[Any]) -> int:
        result = Comparison({"entry_helpers": old}, {"entry_helpers": new}).run()
        return len(result.sections.get("Helpers", []))

    assert lines([first, second], [first, second]) == 0
    assert lines([first, second], [first]) == 1
    assert lines([first, second], [first, changed]) == 1
    assert lines([first], [{**first, "title": "Renamed"}]) == 1
    # Created again: other entry IDs, but the same two helpers.
    again = [{**first, "entry_id": "3"}, {**second, "entry_id": "4"}]
    assert lines([first, second], again) == 0
    stored = {"values": {"a": 1}, "stored": {"tariffs": ["day"]}}
    other = {"values": {"a": 1}, "stored": {"tariffs": ["night"]}}
    assert lines([{**first, "options": stored}], [{**first, "options": other}]) == 1
    assert lines([{**first, "options": stored}], [{**first, "options": stored}]) == 0


async def test_an_own_area_that_is_refused_does_not_cost_the_rest() -> None:
    """Since 2026.12 it may differ from the device only with an own name."""

    def refuse_area(fields: Any) -> Any:
        if "area_id" in fields:
            raise HAError("invalid_info")
        return {}

    home = _Home({UPDATE: refuse_area})
    current = _entity("light.lamp")
    restorer = _restorer(home, entities=[current])
    saved = {"entity_id": "light.lamp", "icon": "mdi:lamp", "area_id": "hall"}
    await restorer.adopt_entity(current, saved, "Entity", created=True)
    assert restorer.report.errors == []
    assert "set the area on the device" in restorer.report.manual[0]
    assert restorer.report.counts == {"Entities adjusted": 1}


async def test_what_could_not_be_created_is_not_assigned() -> None:
    """Home Assistant would store IDs of areas and labels that do not exist."""
    home = _Home(
        {
            f"config/{kind}_registry/create": DEAD
            for kind in ("area", "floor", "label", "category")
        }
    )

    def create_area(fields: Any) -> Any:
        if fields["name"] == "Hall":
            raise DEAD
        return {"area_id": "new"}

    home.answers["config/area_registry/create"] = create_area
    lamp = _entity("light.lamp", area_id="here")
    device = {"id": NEW_ID, "area_id": "here"}
    restorer = _restorer(
        home,
        {
            "floors": [{"floor_id": "f", "name": "Up"}],
            "labels": [{"label_id": "l", "name": "Night"}],
            "categories": {"light": [{"category_id": "c", "name": "Lights"}]},
            "areas": [
                {"area_id": "hall", "name": "Hall"},
                {"area_id": "attic", "name": "Attic", "floor_id": "f"},
            ],
        },
        entities=[lamp],
        devices=[device],
    )
    await restorer.restore_structure()
    assert len(restorer.report.errors) == 4
    assert "floor_id" not in home.sent_to("config/area_registry/create")[1]
    saved = {
        "entity_id": "light.lamp",
        "area_id": "hall",
        "labels": ["l"],
        "categories": {"light": "c"},
    }
    await restorer.adopt_entity(lamp, saved, "Entity")
    assert home.sent_to(UPDATE) == []


async def test_names_are_compared_like_home_assistant_does() -> None:
    """It refuses a second 'living room' next to 'Living Room'."""
    restorer = _restorer(
        _Home(),
        {"areas": [{"area_id": "old", "name": "Living Room"}]},
        areas=[{"area_id": "new", "name": "livingroom"}],
    )
    await restorer.restore_structure()
    assert restorer.maps.area("old") == "new"
    assert restorer.report.counts == {}


async def test_a_new_area_gets_its_picture_and_sensors() -> None:
    """The sensors come last, because they may be part of the restore."""
    home = _Home({"config/area_registry/create": {"area_id": "new"}})
    area = {
        "area_id": "old",
        "name": "Hall",
        "picture": "/local/hall.jpg",
        "temperature_entity_id": "sensor.t",
        "humidity_entity_id": "sensor.gone",
    }
    for entities, sent in (([_entity("sensor.t")], 1), ([], 0)):
        restorer = _restorer(home, {"areas": [area]}, entities=entities)
        await restorer.restore_structure()
        home.sent = [call for call in home.sent if not call[0].endswith("/update")]
        await restorer.restore_area_sensors()
        assert len(home.sent_to("config/area_registry/update")) == sent
        missing = [line for line in restorer.report.manual if "its sensor" in line]
        assert "sensor.gone" in "".join(missing)
        assert len(missing) == 2 - sent
        if sent:
            (update,) = home.sent_to("config/area_registry/update")
            assert update == {"area_id": "new", "temperature_entity_id": "sensor.t"}
    created = home.sent_to("config/area_registry/create")[0]
    assert created["picture"] == "/local/hall.jpg"


async def test_a_dashboard_with_an_address_of_one_word_comes_back() -> None:
    """Home Assistant only creates one if it is told that this is meant."""
    home = _Home({"lovelace/dashboards/create": {"id": "x"}})
    boards = [
        {"url_path": url, "title": url, "mode": "storage", "config": {"views": []}}
        for url in ("cellar", "opus-home")
    ]
    restorer = _restorer(home, {"dashboards": boards})
    await restorer.restore_dashboards()
    single, usual = home.sent_to("lovelace/dashboards/create")
    assert single["allow_single_word"] is True
    assert "allow_single_word" not in usual


# -- helpers, dashboards and floors that could be mixed up ---------------------------


async def test_helpers_of_the_same_name_are_told_apart() -> None:
    """Two saved ones are both created; a changed one is left to the user."""
    twin = {**_number("b"), "item": {"id": "b", "name": "a"}}
    created = iter([{"id": "a"}, {"id": "a_2"}])
    home = _Home({"input_number/create": lambda _: next(created)})
    restorer = _restorer(home, {"storage_helpers": [_number("a"), twin]})
    with pytest.MonkeyPatch.context() as patches:
        patches.setattr(common, "REGISTRY_WAIT_SECONDS", -1)
        await restorer.restore_storage_helpers()
    assert restorer.report.counts == {"Helpers created": 2}

    present = {"id": "a_2", "name": "a", "min": 5}
    home = _Home({"input_number/list": [present]})
    restorer = _restorer(home, {"storage_helpers": [_number("a")]})
    await restorer.restore_storage_helpers()
    assert restorer.report.counts == {}
    assert "another helper named 'a'" in restorer.report.manual[0]


async def test_a_moved_storage_helper_is_not_taken_for_another_one() -> None:
    """The ID it has now belongs to a saved helper that is gone."""
    entity = _entity("input_number.a", unique_id="new")
    home = _Home({"input_number/list": [{"id": "new", "name": "a", "min": 5}]})
    restorer = _restorer(
        home, {"storage_helpers": [_number("a")]}, entities=[entity], overwrite=True
    )
    await restorer.restore_storage_helpers()
    assert home.sent_to("input_number/update") == [
        {"input_number_id": "new", "name": "a"}
    ]


def _entry(entry_id: str, domain: str = "min_max") -> dict[str, Any]:
    return {"entry_id": entry_id, "domain": domain, "title": "Mean"}


def test_a_helper_is_known_by_title_only_if_it_does_the_same() -> None:
    """Same title, but another kind, other entities or already spoken for."""
    helper = _helper(entry_id="old", options={"values": {"entity_ids": ["sensor.one"]}})
    renamed = _entity("sensor.renamed", platform="min_max", config_entry_id="new")
    restorer = _restorer(
        _Home(),
        {"entry_helpers": [helper]},
        entities=[renamed],
        entries=[_entry("new")],
    )
    # Nothing is known about what it does.
    assert restorer.helper_entry(helper) is None
    restorer.present_options["new"] = {"name": "Old", "entity_ids": ["sensor.one"]}
    assert restorer.helper_entry(helper) == "new"
    restorer.present_options["new"] = {"entity_ids": ["sensor.one", "sensor.two"]}
    assert restorer.helper_entry(helper) is None
    restorer.present_options["new"] = {"entity_ids": ["sensor.two"]}
    assert restorer.helper_entry(helper) is None
    restorer.present_options.clear()
    restorer.claimed["new"] = _helper()
    assert restorer.helper_entry(helper) is None
    restorer.claimed.clear()
    renamed["entity_id"] = "binary_sensor.renamed"
    assert restorer.helper_entry(helper) is None
    restorer.snap = _snapshot(entries=[_entry("new", "switch_as_x")])
    assert restorer.helper_entry({**SWITCH_AS_LIGHT, "title": "Mean"}) is None


async def test_the_overview_has_two_names() -> None:
    """Older backups hold it twice; without its own entry it is written as such."""
    listed = {"url_path": "lovelace", "id": "lovelace", "title": "Overview"}
    old = [_dashboard(None), _dashboard("lovelace")]
    home = _Home({"lovelace/dashboards/list": [listed], "lovelace/config": {}})
    await _restore_dashboards(home, *old, overwrite=True)
    await _restore_dashboards(home, _dashboard(None), overwrite=True)
    saves = home.sent_to("lovelace/config/save")
    assert [save["url_path"] for save in saves] == ["lovelace", "lovelace"]
    assert home.sent_to("lovelace/dashboards/create") == []

    home = _Home({"lovelace/config": HAError("config_not_found")})
    await _restore_dashboards(home, _dashboard("lovelace"))
    (save,) = home.sent_to("lovelace/config/save")
    assert save["url_path"] is None

    warnings: list[str] = []
    home = _Home({"lovelace/dashboards/list": [listed], "lovelace/config": {}})
    client: Any = home
    saved = await backup_dashboards(client, set(), True, warnings)
    assert [dash["url_path"] for dash in saved] == ["lovelace"]
    result = Comparison({"dashboards": [_dashboard(None)]}, {"dashboards": old}).run()
    assert result.sections == {}


async def test_dashboards_outside_the_backup_are_repaired_or_named() -> None:
    """YAML is skipped, an unreadable one is named, one without IDs is left."""
    listed = [
        {"url_path": "yaml", "mode": "yaml"},
        {"url_path": "broken", "title": "Broken"},
        {"url_path": "fine"},
        {"url_path": "dead"},
    ]

    def config(fields: Any) -> Any:
        if (url := fields["url_path"]) == "broken":
            raise DEAD
        if url is None:
            raise HAError("config_not_found")
        return {"device_id": OLD_ID if url == "dead" else "x"}

    home = _Home({"lovelace/dashboards/list": listed, "lovelace/config": config})
    restorer = _restorer(home)
    restorer.replace_id({"id": OLD_ID}, {"id": NEW_ID}, ("Lamp", "Lamp"))
    await restorer.restore_dashboards()
    assert restorer.report.manual == ["Dashboard 'Broken': cannot be read (down)"]
    assert home.sent_to("lovelace/config/save") == [
        {"url_path": "dead", "config": {"device_id": NEW_ID}}
    ]
    listed[:] = [{"url_path": "lovelace"}]
    restorer = _restorer(home)
    restorer.replace_id({"id": OLD_ID}, {"id": NEW_ID}, ("Lamp", "Lamp"))
    await restorer.restore_dashboards()
    asked = [fields["url_path"] for fields in home.sent_to("lovelace/config")]
    assert asked == ["broken", "fine", "dead", None, "lovelace"]
    home = _Home({"lovelace/dashboards/list": HAError("unknown_command")})
    restorer = _restorer(home)
    restorer.replace_id({"id": OLD_ID}, {"id": NEW_ID}, ("Lamp", "Lamp"))
    await restorer.restore_dashboards()
    assert restorer.report.errors == []


async def test_a_name_is_set_back_too() -> None:
    """A renamed floor has the same ID, so it is the same floor."""
    home = _Home()
    floor = {"floor_id": "f", "name": "Attic", "level": 0}
    restorer = _restorer(
        home,
        {"floors": [floor]},
        overwrite=True,
        floors=[{"floor_id": "f", "name": "Roof", "level": 0}],
    )
    await restorer.restore_structure()
    assert home.sent_to("config/floor_registry/update") == [
        {"floor_id": "f", "name": "Attic"}
    ]


async def test_swapped_names_that_cannot_be_swapped_are_reported() -> None:
    """Home Assistant refuses the first step, so both keep what they have."""

    def label(key: str, name: str) -> dict[str, Any]:
        return {"label_id": key, "name": name, "icon": None}

    home = _Home({"config/label_registry/update": DEAD})
    taken = label("c", "A (…)")
    restorer = _restorer(
        home,
        {"labels": [label("a", "A"), label("b", "B")]},
        overwrite=True,
        labels=[label("a", "B"), label("b", "A"), taken],
    )
    await restorer.restore_structure()
    assert restorer.report.counts == {}
    assert "'A (…)…'" in restorer.report.errors[0]
    assert len(restorer.report.manual) == 2


async def test_a_swap_that_fails_halfway_leaves_no_other_name() -> None:
    """The first one gets its name back if the second one is refused."""

    def label(key: str, name: str) -> dict[str, Any]:
        return {"label_id": key, "name": name, "icon": None}

    names = {"a": "B", "b": "A"}

    def update(fields: dict[str, Any]) -> dict[str, Any]:
        if fields["label_id"] == "b":
            raise HAError("refused")
        names[fields["label_id"]] = fields["name"]
        return {}

    restorer = _restorer(
        _Home({"config/label_registry/update": update}),
        {"labels": [label("a", "A"), label("b", "B")]},
        overwrite=True,
        labels=[label("a", "B"), label("b", "A")],
    )
    await restorer.restore_structure()
    assert names == {"a": "B", "b": "A"}
    assert len(restorer.report.errors) == 1
    assert "'B' cannot get its name 'A' back" in restorer.report.manual[0]


async def test_a_repaired_automation_that_is_not_loaded_is_not_turned_on() -> None:
    """Its reload is refused, and so is a new state for the content before."""
    home = _Home({"call_service": DEAD})
    record = {"kind": "automation", "key": "a", "config": {}, "enabled": True}
    restorer = _restorer(home, {"configs": [record]})
    await restorer.set_unknown_state("a", "automation.a", "A")
    assert len(home.sent_to("call_service")) == len(restorer.report.errors) == 1


async def test_the_state_is_left_alone_if_the_content_is_not_loaded() -> None:
    """Turning it on could start what it did before."""

    def call(fields: dict[str, Any]) -> None:
        if fields["service"] == "reload":
            raise HAError("down")

    entity = _entity("automation.a", unique_id="a")
    path = "/api/config/automation/config/a"
    home = _Home(
        {"call_service": call, "config/entity_registry/list": [entity]},
        {("GET", path): (200, {"alias": "B"}), ("POST", path): (200, {})},
    )
    record = {"kind": "automation", "key": "a", "config": {"alias": "A"}}
    record |= {"entity_id": "automation.a", "enabled": True}
    states = {"automation.a": {"state": "off"}}
    restorer = _restorer(
        home, {"configs": [record]}, overwrite=True, entities=[entity], states=states
    )
    await restorer.restore_configs()
    assert "could not be loaded again (down)" in restorer.report.errors[0]
    assert [sent["service"] for sent in home.sent_to("call_service")] == ["reload"]


def test_which_inputs_of_a_blueprint_take_a_place() -> None:
    """Also inside a section; odd content of a file does no harm."""
    fields = {
        "room": {"selector": {"area": None}},
        "more": {"input": {"mark": {"selector": {"label": {}}}, "odd": 1}},
        "text": None,
        "bare": {"selector": "area"},
    }
    inputs = place_inputs({"blueprint": {"input": fields}})
    assert inputs == {"room": "area_id", "mark": "label_id"}
    for odd in (None, [], {"blueprint": None}, {"blueprint": {"input": [1]}}):
        assert place_inputs(odd) == {}
    used = {"path": "a.yaml", "input": {"room": ["hall", 1], "text": "mark"}}
    config = {"use_blueprint": used, "floor_id": "up", "max": 3}
    places = {("area_id", "hall"), ("floor_id", "up")}
    assert named_places(config, inputs) == places
    fixed = Maps(areas={"hall": "h"}).rewrite_config(config, inputs)
    assert fixed["use_blueprint"]["input"] == {"room": ["h", 1], "text": "mark"}


async def test_yaml_is_only_named_for_what_is_gone(tmp_path: Path) -> None:
    """With the blueprint in the folder, if the backup does not hold it."""
    file = tmp_path / "blueprints/automation/a.yaml"
    file.parent.mkdir(parents=True)
    file.write_text("blueprint: {input: {room: {selector: {area: }}}}")

    def config(fields: dict[str, Any]) -> dict[str, Any]:
        room = {"automation.a": "hall", "automation.b": "attic"}
        if (name := fields["entity_id"]) not in room:
            raise HAError("not_found")
        values = {"room": room[name]}
        return {"config": {"use_blueprint": {"path": "a.yaml", "input": values}}}

    entities = [_entity(f"automation.{name}", unique_id=name) for name in "abc"]
    restorer = _restorer(
        _Home({"automation/config": config}), load_yaml=_load_yaml, entities=entities
    )
    restorer.args.config_dir = str(tmp_path)
    restorer.maps.areas["hall"] = "corridor"
    restorer.replaced["area_id hall"] = "hall → corridor"
    await restorer.repair_references(set())
    (line,) = restorer.report.manual
    assert line.startswith("automation.a is") and line.endswith("hall → corridor")


async def test_the_check_knows_the_ids_of_new_areas() -> None:
    """Home Assistant makes them from the name, with a number if it is taken."""
    saved = [
        {"area_id": "old", "name": "Living Room"},
        {"area_id": "older", "name": "Living-Room"},
    ]
    restorer = _restorer(_Home(), {"areas": saved}, apply=False)
    await restorer.restore_structure()
    assert restorer.maps.areas == {"old": "living_room", "older": "living_room_2"}


async def test_a_later_step_without_saved_values_is_left_to_the_user() -> None:
    """Nothing is made up for a field the backup knows nothing about."""
    start = 200, {"flow_id": "1", "data_schema": [{"name": "a"}]}
    schema = [{"name": "size", "required": True}]
    step = 200, {"type": "form", "data_schema": schema}
    home = _Home(rest={("POST", OPTIONS): start, ("POST", f"{OPTIONS}/1"): step})
    restorer = _restorer(home)
    await restorer.submit_options("e", {"a": 1}, {"a": 2}, "X", "Y", {"a": 2})
    assert restorer.report.counts == {}
    assert "several steps" in restorer.report.manual[0]
    assert len(home.sent_to(f"POST {OPTIONS}/1")) == 1


async def test_options_without_an_end_are_given_up() -> None:
    """A dialog that shows the same form again and again."""
    start = 200, {"flow_id": "1", "data_schema": []}
    step = 200, {"type": "form", "data_schema": []}
    home = _Home(rest={("POST", OPTIONS): start, ("POST", f"{OPTIONS}/1"): step})
    restorer = _restorer(home)
    await restorer.submit_options("e", {"a": 1}, {"a": 2}, "X", "Y", {"a": 2})
    assert restorer.report.counts == {}
    assert "several steps" in restorer.report.manual[0]


@pytest.mark.parametrize("enabled", [False, True])
async def test_a_new_automation_that_cannot_be_finished_is_an_error(
    enabled: bool,
) -> None:
    """It says so instead of leaving a half finished one behind silently."""
    path = "/api/config/automation/config/1"
    answers = iter([(200, None), (500, "full")])
    home = _Home(
        {
            "call_service": DEAD if enabled else None,
            "config/entity_registry/list": [
                _entity("automation.a", platform="automation", unique_id="1")
            ],
        },
        {("POST", path): lambda _: next(answers)},
    )
    record = {
        "entity_id": "automation.a",
        "kind": "automation",
        "key": "1",
        "config": {"alias": "A"},
        "enabled": enabled,
    }
    restorer = _restorer(home, {"configs": [record]})
    await restorer.restore_configs()
    (error,) = restorer.report.errors
    assert ("could not be turned on" if enabled else "HTTP 500: full") in error


@pytest.mark.parametrize("answer", [None, DEAD])
async def test_a_name_wanted_twice_does_not_go_on_forever(answer: Any) -> None:
    """Only a damaged backup has it; two others hold each other's names."""
    saved = [("c", "A"), ("a", "A"), ("b", "B")]
    present = [("c", "C"), ("a", "B"), ("b", "A")]
    home = _Home({"config/label_registry/update": answer})
    restorer = _restorer(
        home,
        {"labels": [{"label_id": key, "name": name} for key, name in saved]},
        overwrite=True,
        labels=[{"label_id": key, "name": name} for key, name in present],
    )
    await restorer.restore_structure()
    assert "cannot get its name 'A' back" in restorer.report.manual[0]
    assert len(home.sent) <= 5


async def test_a_refused_new_name_is_an_error() -> None:
    """The name counts as taken by nobody else."""
    home = _Home({"config/label_registry/update": DEAD})
    restorer = _restorer(
        home,
        {"labels": [{"label_id": "a", "name": "A"}]},
        overwrite=True,
        labels=[{"label_id": "a", "name": "B"}],
    )
    await restorer.restore_structure()
    assert len(restorer.report.errors) == 1 and restorer.report.manual == []


@pytest.mark.parametrize(
    ("dead", "on", "message"),
    [
        ("reload", False, "A: could not be loaded again (refused)"),
        ("turn_off", False, "A: could not be turned off (refused)"),
        ("turn_on", True, "A: could not be turned on (refused)"),
    ],
)
async def test_a_state_that_cannot_be_set_is_an_error(
    dead: str, on: bool, message: str
) -> None:
    """The automation may be on now although it was off in the backup."""

    def answer(fields: Any) -> Any:
        if fields["service"] == dead:
            raise HAError("refused")
        return {}

    home = _Home({"call_service": answer})
    restorer = _restorer(home)
    await restorer.outlast_reload("automation.a", "1", "A", on)
    assert restorer.report.errors == [message]
    await restorer.outlast_reload("automation.a", "1", "A", None)
    assert len(home.sent_to("call_service")) == (1 if dead == "reload" else 2)


async def test_a_present_device_stays_disabled_without_overwrite() -> None:
    """Only one that was added again gets the saved state."""
    for overwrite, saved_id, sent in ((False, "d", 0), (True, "d", 1), (False, "x", 1)):
        home = _Home()
        device = {**_device("d", "GW1_D1"), "disabled_by": "user"}
        saved = {**_device("d", "GW1_D1"), "id": saved_id, "keys": ["@GW@_D1"]}
        restorer = _restorer(
            home,
            {"devices": [{**saved, "name": "Lamp", "disabled_by": None}]},
            overwrite=overwrite,
            entries=[GATEWAY],
            devices=[_device("g", "GW1"), device],
        )
        await restorer.restore_integration()
        assert len(home.sent_to("config/device_registry/update")) == sent


async def test_an_unknown_state_in_the_backup_leaves_the_present_one() -> None:
    """The automation was unavailable then; writing it must not switch it."""
    path = "/api/config/automation/config/1"
    listed = [_entity("automation.a", platform="automation", unique_id="1")]
    home = _Home(
        {"config/entity_registry/list": listed},
        {("GET", path): (200, {"alias": "Old"}), ("POST", path): (200, None)},
    )
    record = {
        "entity_id": "automation.a",
        "kind": "automation",
        "key": "1",
        "config": {"alias": "A", "initial_state": False},
        "enabled": None,
    }
    restorer = _restorer(home, {"configs": [record]}, overwrite=True, entities=listed)
    restorer.snap.states["automation.a"] = {"state": "on"}
    await restorer.restore_configs()
    calls = [call["service"] for call in home.sent_to("call_service")]
    assert calls == ["reload", "turn_on"] and restorer.report.errors == []


async def test_what_uses_a_moved_entity_id_is_named() -> None:
    """The ID stands for something else then, and nobody would notice."""
    listed = [
        _entity(f"{kind}.{name}", id=f"{kind}{name}", platform=platform, unique_id=name)
        for kind, name, platform in (
            ("automation", "same", "automation"),
            ("automation", "mine", "automation"),
            ("automation", "other", "automation"),
            ("script", "yaml", "script"),
            ("scene", "yaml", "homeassistant"),
            ("switch", "a", "opus_greennet"),
            ("switch", "b", "opus_greennet"),
            ("switch", "c", "opus_greennet"),
        )
    ]

    def uses(*names: str) -> dict[str, Any]:
        return {"alias": "X", "actions": [{"entity_id": list(names)}]}

    def script(fields: dict[str, Any]) -> Any:
        if fields["entity_id"] != "script.yaml":
            raise DEAD
        return {"config": uses("switch.a", "switch.c")}

    def dashboard(fields: dict[str, Any]) -> Any:
        if fields["url_path"] == "gone":
            raise DEAD
        return {"views": [{"entity": "switch.b"}]}

    boards = [{"url_path": url, "title": url} for url in ("saved", "gone")]
    path = "/api/config/automation/config/"
    home = _Home(
        {
            "script/config": script,
            "scene/config": DEAD,
            "lovelace/dashboards/list": boards,
            "lovelace/config": dashboard,
        },
        {
            ("GET", f"{path}same"): (200, uses("switch.a")),
            ("GET", f"{path}mine"): (200, uses("switch.a", "light.x")),
            ("GET", f"{path}other"): (200, uses("light.x")),
        },
    )
    saved = {
        "configs": [
            {
                "entity_id": "automation.same",
                "kind": "automation",
                "key": "same",
                "config": uses("switch.a"),
            }
        ],
        "dashboards": [
            {"url_path": "saved", "config": {"views": [{"entity": "switch.b"}]}}
        ],
    }
    restorer = _restorer(home, saved, apply=False, entities=listed)
    by_id = restorer.snap.by_entity_id
    pairs = [
        (by_id["switch.a"], {"entity_id": "switch.b"}),
        (by_id["switch.b"], {"entity_id": "switch.a"}),
        (by_id["switch.c"], {"entity_id": "switch.d"}),
    ]
    await restorer.rename_in_order(pairs)
    await restorer.restore_configs()
    text = (
        "{} names entities whose ID changes with the restore. Please check it: {}"
    ).format
    first = "switch.a → switch.b, switch.a is another entity then"
    assert restorer.report.manual == [
        text("script.yaml", f"{first}; switch.c → switch.d"),
        text("automation.mine", first),
        text(
            "Dashboard 'Overview'",
            "switch.b → switch.a, switch.b is another entity then",
        ),
    ]

    # An overview that is a dashboard of its own is only read once.
    home.sent.clear()
    boards.append({"url_path": "lovelace", "title": None})
    await restorer.name_moved_ids()
    read = [fields["url_path"] for fields in home.sent_to("lovelace/config")]
    assert read == ["gone", "lovelace"]

    # Nobody can tell which dashboards there are: the rest is still named.
    home.answers["lovelace/dashboards/list"] = DEAD
    restorer.report.manual.clear()
    await restorer.name_moved_ids()
    assert len(restorer.report.manual) == 2


async def test_a_renamed_entity_that_got_its_id_back_is_not_named() -> None:
    """One that only stepped aside for a moment has not moved."""
    home = _Home()
    restorer = _restorer(home, entities=[_entity("switch.a", id="a")])
    entity = restorer.snap.by_entity_id["switch.a"]
    for wanted in ("switch.a_moving", "switch.a"):
        await restorer.rename(entity, wanted)
    home.sent.clear()
    await restorer.name_moved_ids()
    assert not home.sent


async def test_finishing_an_interrupted_automation_is_not_called_overwriting() -> None:
    """The user may have set ``initial_state`` too, so the check says what it does."""
    path = "/api/config/automation/config/1"
    listed = [_entity("automation.a", platform="automation", unique_id="1")]
    record = {
        "entity_id": "automation.a",
        "kind": "automation",
        "key": "1",
        "config": {"alias": "A"},
        "enabled": False,
    }
    now = {"alias": "A", "initial_state": False}
    for overwrite, word in ((False, "take out 'initial_state"), (True, "overwrite")):
        home = _Home(rest={("GET", path): (200, now)})
        restorer = _restorer(
            home,
            {"configs": [record]},
            apply=False,
            overwrite=overwrite,
            entities=listed,
        )
        await restorer.restore_configs()
        assert word in str(restorer.report.plan)


def test_a_saved_device_is_named_with_its_room() -> None:
    """Two lamps of the same name can only be told apart by it."""
    areas = [{"area_id": "a", "name": "Küche"}, {"area_id": "b", "name": None}]
    names = ha_engine.area_names({"areas": areas})
    device = {"id": "x", "name": "Lamp", "area_id": "a"}
    assert ha_engine.device_title(device, names) == "Lamp (Küche)"
    assert ha_engine.device_title({**device, "area_id": "b"}, names) == "Lamp"
    assert ha_engine.device_title({}, names) == "?"
    assert ha_engine.area_names({}) == {}


def test_a_gateway_id_is_never_named_in_full() -> None:
    """It is the factory password of the gateway."""
    assert ha_engine._short_id("A1B2C3D4") == "…C3D4"
    assert ha_engine._short_id(None) == "?"


def test_a_generated_title_is_known_without_the_gateway_id() -> None:
    """A gateway without devices is saved without its ID."""
    for title in ("Opus GreenNet (A1B2C3D4)", "Opus GreenNet (C3D4)"):
        assert custom_title({"title": title, "prefix": None}) is None
    assert custom_title({"title": "Opus GreenNet (Bad)", "prefix": None})
    gateways = [
        {"title": "Opus GreenNet (A1B2C3D4)", "prefix": None},
        {"title": "Opus GreenNet (0011)", "prefix": "AABB0011"},
    ]
    ids = ha_engine.gateway_ids({"gateways": gateways})
    assert ids == {"A1B2C3D4", "AABB0011"} and ha_engine.gateway_ids({}) == set()


def test_an_odd_area_is_no_room() -> None:
    assert ha_engine.device_title({"name": "Lamp", "area_id": ["a"]}, {}) == "Lamp"


# -- travel times ----------------------------------------------------------------

TIMES = {"0000AA01": {"0": 21.5}}


def test_only_valid_travel_times_are_taken_from_a_file() -> None:
    """The integration would ignore the others, but they would stay stored."""
    odd = {"0": True, "1": "3", "2": 0, "3": 301, "x": 5, "4": float("nan"), "5": 7}
    given = {"0000AA01": odd, "0000AA02": {"0": 0}, "0000AA03": 5, "odd": {"0": 5}}
    assert travel_times(given) == {"0000AA01": {"5": 7}}
    assert travel_times(None) == travel_times([1]) == {}


async def _set_times(home: _Home, saved: dict[str, Any], **options: Any) -> Restorer:
    restorer = await _gateway_settings(
        home, {**SAVED_GATEWAY, "options": {}, **saved}, options=False, **options
    )
    await restorer.load_gateways()
    return restorer


async def test_a_blind_that_is_not_in_the_backup_keeps_its_travel_time() -> None:
    """They come back for a gateway that was added again, and count at once."""
    path = "/api/config/config_entries/entry/gw/reload"
    home = _Home(rest={("POST", path): (200, {})})
    home.times = {"0000AA01": {"0": 3}, "0000AA02": {"0": 9}}
    restorer = await _set_times(home, {"travel_times": TIMES})
    assert home.times == {**TIMES, "0000AA02": {"0": 9}}
    assert restorer.report.counts["Gateway settings applied"] == 2
    assert len(home.sent_to(f"POST {path}")) == 1 and not restorer.report.manual

    # A second run has nothing left to do, and an older backup knows of none.
    for saved in ({"travel_times": TIMES}, {}):
        home.sent.clear()
        await _set_times(home, saved)
        assert not home.sent_to(f"POST {path}") and len(home.times) == 2


async def test_an_undo_only_touches_the_times_that_were_changed() -> None:
    """Also at a gateway with another ID; a file can hold anything."""
    home = _Home()
    home.times = {"0000AA01": {"0": 3, "1": 4}, "0000AA02": {"0": 9}}
    before = {"0000AA01": {"0": None, "1": 5}, "0000AA02": 1, "0000AA03": {"0": None}}
    await _set_times(home, {"travel_times_before": before})
    assert home.times == {"0000AA01": {"1": 5}, "0000AA02": {"0": 9}}
    for nothing in ({}, None):
        await _set_times(home, {"travel_times_before": nothing})
        assert home.times == {"0000AA01": {"1": 5}, "0000AA02": {"0": 9}}


async def test_gateways_are_loaded_again_if_the_restore_stops_halfway() -> None:
    """The next run finds the times in place and would not do it any more."""
    restorer = _restorer(_Home(), {})
    loaded = AsyncMock()
    with (
        patch.multiple(
            restorer,
            refresh=AsyncMock(side_effect=[None, HAError("timeout")]),
            restore_structure=AsyncMock(),
            restore_integration=AsyncMock(),
            load_gateways=loaded,
        ),
        pytest.raises(HAError),
    ):
        await restorer.run()
    loaded.assert_awaited_once()


async def test_travel_times_that_cannot_be_set_are_named() -> None:
    """The entry is gone, or it does not load again."""
    home = _Home()
    restorer = await _set_times(home, {"travel_times": TIMES})
    assert "please reload the entry" in restorer.report.manual[-1]
    home.times, home.times_kept = None, False
    restorer = await _set_times(home, {"travel_times": TIMES})
    assert "travel times cannot be stored" in restorer.report.errors[0]
    assert restorer.report.counts == {"Gateway settings applied": 1}


async def test_the_present_gateway_keeps_its_travel_times_without_overwrite() -> None:
    """The check names it instead."""
    home = _Home()
    saved = {"entry_id": "gw", "travel_times": TIMES}
    await _set_times(home, saved)
    assert home.times is None
    await _set_times(home, saved, overwrite=True)
    assert home.times == TIMES


async def test_a_gateway_that_is_not_loaded_is_not_loaded_for_travel_times() -> None:
    """It reads them anyway when it is set up."""
    home = _Home()
    restorer = _restorer(home, {})
    target = {**GATEWAY, "state": "setup_retry"}
    await restorer.set_travel_times(target, {}, TIMES, "Gateway")
    await restorer.load_gateways()
    assert home.times == TIMES
    assert not home.sent and not restorer.report.manual
