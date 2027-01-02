"""Tests for the pure helpers of config_backup/ha_engine.py."""

from __future__ import annotations

import argparse
import json

import pytest

from custom_components.opus_greennet.config_backup.ha_engine import (
    GATEWAY_PLACEHOLDER,
    KEEP,
    Comparison,
    GatewayMatch,
    HAError,
    Maps,
    Report,
    Restorer,
    Snapshot,
    backup_blueprint,
    backup_dashboards,
    blueprint_file,
    config_path,
    custom_title,
    device_keys,
    embedded_pages,
    entity_key,
    find_gateway_prefix,
    flag_change,
    flow_payload,
    flow_values,
    named_places,
    portable,
    read_gateway_address,
    referenced_tokens,
    same_data,
    used_actions,
    yaml_actions,
)
from custom_components.opus_greennet.config_backup.store import (
    BackupFileError,
    parse_ha_backup,
)

pytestmark = pytest.mark.usefixtures("german_backup_texts")

OLD_DEVICE = "d94d081ea0ce9c756eaceda145a50ed0"
NEW_DEVICE = "665b351c873c6b17292db378911ff2f4"


def test_gateway_prefix_is_the_bare_gateway_identifier() -> None:
    """The gateway device's identifier prefixes all other devices."""
    idents = ["EAG111", "EAG111_0511A1B2", "EAG111_0511C3D4"]
    assert find_gateway_prefix(idents) == "EAG111"


def test_gateway_prefix_missing_without_gateway_device() -> None:
    """Without a common prefix there is nothing to strip."""
    assert find_gateway_prefix(["a_1", "b_2"]) is None
    assert find_gateway_prefix([]) is None


def test_keys_survive_a_gateway_change() -> None:
    """Old and new gateway produce the same portable keys."""
    old = {"entity_id": "switch.trockner_channel_0", "unique_id": "EAG111_0511A1B2_ch0"}
    new = {
        "entity_id": "switch.trockner_channel_0_2",
        "unique_id": "EAG999_0511A1B2_ch0",
    }
    assert entity_key(old, ["EAG111"]) == entity_key(new, ["EAG999"])
    assert portable("EAG111", ["EAG111"]) == GATEWAY_PLACEHOLDER
    assert portable("EAG1110_x", ["EAG111"]) == "EAG1110_x"
    device = {"identifiers": [["opus_greennet", "EAG111_0511A1B2"], ["other", "x"]]}
    assert device_keys(device, "opus_greennet", ["EAG111"]) == [
        f"{GATEWAY_PLACEHOLDER}_0511A1B2"
    ]


def test_referenced_tokens_finds_entities_and_registry_ids() -> None:
    """Entity IDs in templates and hex IDs in device triggers are found."""
    config = {
        "triggers": [{"trigger": "device", "device_id": OLD_DEVICE}],
        "actions": [
            {"value_template": "{{ is_state('switch.trockner_channel_0','on') }}"}
        ],
    }
    entities, hex_ids = referenced_tokens(config)
    assert "switch.trockner_channel_0" in entities
    assert OLD_DEVICE in hex_ids


def test_rewrite_follows_areas_with_a_key_of_their_own() -> None:
    """A robot vacuum and the dashboard of all areas name them in another way."""
    maps = Maps(areas={"kitchen": "cook"}, floors={"up": "top"})
    action = {"data": {"cleaning_area_id": ["kitchen", "hall"]}}
    assert maps.rewrite(action) == {"data": {"cleaning_area_id": ["cook", "hall"]}}
    assert named_places(action, {}) == {("area_id", "kitchen"), ("area_id", "hall")}
    strategy = {
        "areas_display": {"hidden": ["kitchen"], "order": ["hall", "kitchen"]},
        "floors_display": {"order": ["up"]},
        "areas_options": {"kitchen": {"groups_options": {}}, "hall": {}},
    }
    assert maps.rewrite(strategy, dashboard=True) == {
        "areas_display": {"hidden": ["cook"], "order": ["hall", "cook"]},
        "floors_display": {"order": ["top"]},
        "areas_options": {"cook": {"groups_options": {}}, "hall": {}},
    }
    assert maps.used == {"area_id kitchen", "floor_id up"}
    assert maps.rewrite(strategy) == strategy


def test_rewrite_maps_ids_keys_and_areas() -> None:
    """Rewriting touches mapped IDs only."""
    maps = Maps(
        entity_ids={"light.alt": "light.neu"},
        hex_ids={OLD_DEVICE: NEW_DEVICE},
        areas={"hwr": "hauswirtschaftsraum"},
    )
    config = {
        "device_id": OLD_DEVICE,
        "target": {"entity_id": ["light.alt", "light.alt_2"], "area_id": "hwr"},
        "entities": {"light.alt": {"state": "on"}},
        "message": "hwr bleibt Text",
    }
    assert maps.rewrite(config) == {
        "device_id": NEW_DEVICE,
        "target": {
            "entity_id": ["light.neu", "light.alt_2"],
            "area_id": "hauswirtschaftsraum",
        },
        "entities": {"light.neu": {"state": "on"}},
        "message": "hwr bleibt Text",
    }


def test_flow_values_and_payload_round_trip() -> None:
    """Values read from an options form fill the matching config form."""
    options_form = [
        {
            "name": "entities",
            "required": True,
            "description": {"suggested_value": ["light.a"]},
        },
        {"name": "hide_members", "required": False, "default": False},
        {
            "name": "advanced_options",
            "type": "expandable",
            "schema": [
                {
                    "name": "availability",
                    "description": {"suggested_value": "{{ true }}"},
                }
            ],
        },
    ]
    values = flow_values(options_form)
    assert values == {
        "entities": ["light.a"],
        "hide_members": False,
        "advanced_options": {"availability": "{{ true }}"},
    }
    config_form = [{"name": "name", "required": True}, *options_form]
    payload, missing = flow_payload(config_form, values, "Küche alle")
    assert missing == []
    assert payload["name"] == "Küche alle"
    assert payload["advanced_options"] == {"availability": "{{ true }}"}


def test_flow_payload_reports_missing_required_values() -> None:
    """A required field without saved value is reported, not guessed."""
    payload, missing = flow_payload([{"name": "state", "required": True}], {}, None)
    assert payload == {}
    assert missing == ["state"]


def test_blueprint_read_from_config_dir(tmp_path) -> None:
    """A blueprint file below the config folder is copied exactly."""
    folder = tmp_path / "blueprints" / "automation" / "demo"
    folder.mkdir(parents=True)
    (folder / "aus.yaml").write_text("blueprint:\n  name: Aus\n", encoding="utf-8")
    record = backup_blueprint(
        "automation", "demo/aus.yaml", {"metadata": {}}, str(tmp_path)
    )
    assert record["content"] == "blueprint:\n  name: Aus\n"
    assert record["origin"] == "config_dir"


def test_blueprint_path_cannot_leave_the_blueprint_folder(tmp_path) -> None:
    """A path that climbs out of blueprints/ is never read."""
    (tmp_path / "secrets.yaml").write_text("password: x\n", encoding="utf-8")
    (tmp_path / "blueprints" / "automation").mkdir(parents=True)
    record = backup_blueprint(
        "automation", "../../secrets.yaml", {"metadata": {}}, str(tmp_path)
    )
    assert record["content"] is None


def test_a_blueprint_that_cannot_be_read_is_not_downloaded(tmp_path) -> None:
    """Without a folder, or not UTF-8: only the reference is kept."""
    folder = tmp_path / "blueprints" / "automation"
    folder.mkdir(parents=True)
    (folder / "bad.yaml").write_bytes(b"name: \xe4\xff\n")
    entry = {"metadata": {"source_url": "https://example.invalid/bad.yaml"}}
    for config_dir in (None, str(tmp_path)):
        record = backup_blueprint("automation", "bad.yaml", entry, config_dir)
        assert record["content"] is None and record["origin"] is None
        assert record["source_url"] == "https://example.invalid/bad.yaml"


def test_flag_change_follows_the_backup() -> None:
    """On stays on, the user's off stays off, other reasons are left alone."""
    assert flag_change(None, "user") is None
    assert flag_change(None, "integration") is None
    assert flag_change("user", None) == "user"
    assert flag_change("integration", None) is KEEP
    assert flag_change("user", "user") is KEEP
    assert flag_change(None, "config_entry") is KEEP


def test_generated_gateway_title_is_not_carried_over() -> None:
    """A title made from the gateway ID belongs to that gateway only."""
    assert custom_title({"title": "OPUS EAG123", "prefix": "EAG123"}) is None
    assert custom_title({"title": "Keller", "prefix": "EAG123"}) == "Keller"
    assert custom_title({"title": "Opus GreenNet (C3D4)", "prefix": "A1B2C3D4"}) is None


class _RestClient:
    """Answers the reconfigure flow like Home Assistant."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    async def rest(
        self, method: str, path: str, data: object = None
    ) -> tuple[int, object]:
        self.calls.append((method, path))
        if method == "DELETE":
            return 200, {}
        return 200, {
            "type": "form",
            "flow_id": "f1",
            "data_schema": [
                {"name": "host", "default": "192.0.2.10"},
                {"name": "port", "default": 443},
                {"name": "username", "default": "admin"},
                {"name": "password", "description": {"suggested_value": "geheim"}},
            ],
        }


async def test_gateway_address_never_keeps_the_password() -> None:
    """Only host and port leave the reconfigure form, and the flow is closed."""
    client = _RestClient()
    result = await read_gateway_address(client, "opus_greennet", "entry1")
    assert result == {"host": "192.0.2.10", "port": 443}
    assert ("DELETE", "/api/config/config_entries/flow/f1") in client.calls


class _LovelaceClient:
    """Answers the lovelace commands like Home Assistant."""

    configs = {
        None: {"views": [{"cards": [{"type": "tile", "entity": "light.a"}]}]},
        "opus": {"views": [{"cards": [{"entity": "sensor.b"}]}]},
        "other": {"views": [{"cards": [{"entity": "sun.sun"}]}]},
    }

    async def ws(self, msg_type: str, **payload: object) -> object:
        if msg_type == "lovelace/dashboards/list":
            return [
                {"url_path": "opus", "title": "OPUS", "mode": "storage"},
                {"url_path": "other", "title": "Andere", "mode": "storage"},
            ]
        return self.configs[payload["url_path"]]


async def test_only_dashboards_with_kept_entities_are_saved() -> None:
    """Dashboards without any of the entities stay out of the backup."""
    saved = await backup_dashboards(
        _LovelaceClient(), {"light.a", "sensor.b"}, False, []
    )
    assert [d["url_path"] for d in saved] == [None, "opus"]
    everything = await backup_dashboards(_LovelaceClient(), set(), True, [])
    assert len(everything) == 3


def _backup(**overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "areas": [{"area_id": "kueche", "name": "Küche"}],
        "labels": [],
        "floors": [],
        "gateways": [{"title": "OPUS EAG1", "prefix": "EAG1", "host": "192.0.2.1"}],
        "devices": [
            {
                "id": OLD_DEVICE,
                "keys": ["@GW@_D1"],
                "name": "Licht",
                "area_id": "kueche",
            }
        ],
        "entities": [
            {
                "entity_id": "light.licht",
                "id": "e1",
                "key": "light|@GW@_D1_0",
                "icon": None,
                "area_id": None,
                "hidden_by": None,
            }
        ],
        "configs": [
            {
                "kind": "automation",
                "key": "1",
                "entity_id": "automation.a",
                "config": {"triggers": [{"device_id": OLD_DEVICE}]},
            }
        ],
        "dashboards": [],
    }
    base.update(overrides)
    return base


def test_compare_ignores_new_registry_ids_after_a_gateway_change() -> None:
    """Same setup on a new gateway: only the swap itself is reported."""
    old = _backup()
    new = _backup(
        gateways=[{"title": "OPUS EAG2", "prefix": "EAG2", "host": "192.0.2.1"}],
        devices=[
            {
                "id": NEW_DEVICE,
                "keys": ["@GW@_D1"],
                "name": "Licht",
                "area_id": "kueche",
            }
        ],
        configs=[
            {
                "kind": "automation",
                "key": "1",
                "entity_id": "automation.a",
                "config": {"triggers": [{"device_id": NEW_DEVICE}]},
            }
        ],
    )
    result = Comparison(old, new).run()
    assert list(result.sections) == ["Gateways"]
    assert "…EAG1 -> …EAG2" in result.sections["Gateways"][0]


def test_compare_lists_changed_missing_and_new_items() -> None:
    """Changed fields, removed and added items show up by section."""
    old = _backup()
    entity = {
        **old["entities"][0],  # type: ignore[index]
        "icon": "mdi:lamp",
        "hidden_by": "user",
    }
    new = _backup(
        entities=[entity, {"entity_id": "sensor.neu", "id": "e2"}],
        configs=[],
        dashboards=[{"url_path": "x", "title": "X", "config": {}}],
    )
    result = Comparison(old, new).run()
    changed = result.sections["Entitäten"]
    assert any("icon None -> 'mdi:lamp'" in line for line in changed)
    assert any("hidden_by None -> 'user'" in line for line in changed)
    assert "+ sensor.neu" in changed
    assert result.sections["Automationen, Skripte, Szenen"] == ["- automation.a"]
    assert result.sections["Dashboards"] == ["+ X"]


def test_gateways_are_paired_by_id_then_by_what_is_left() -> None:
    """One swapped gateway is found; two swapped ones cannot be told apart."""
    saved = {
        "gateways": [
            {"entry_id": "a", "prefix": "EAG1"},
            {"entry_id": "b", "prefix": "EAG2"},
        ],
        "devices": [{"id": "d", "keys": ["@GW@_D1"]}],
        "entities": [
            {
                "entity_id": "light.d",
                "key": "light|@GW@_D1",
                "device_id": "d",
                "config_entry_id": "b",
            }
        ],
    }
    present = [{"entry_id": "x", "prefix": "EAG9"}, {"entry_id": "y", "prefix": "EAG1"}]
    one_new = GatewayMatch(saved, present, {"x": {"@GW@_D1"}})
    assert one_new.pairs == {"a": "y", "b": "x"}
    # With none of the saved devices it is another gateway, not the replacement.
    for keys in (set(), {"@GW@_D7"}, {"@GW@_gateway_uptime"}):
        other = GatewayMatch(saved, present, {"x": keys})
        assert other.pairs == {"a": "y"}
    both_new = GatewayMatch(
        saved,
        [{"entry_id": "x", "prefix": "EAG8"}, {"entry_id": "y", "prefix": "EAG9"}],
        {},
    )
    assert both_new.candidates("a", ["@GW@_D1"]) == ["x", "y"]
    assert both_new.candidates("a", ["sensor|@GW@_gateway_uptime"]) == []
    one_gone = GatewayMatch(saved, [{"entry_id": "y", "prefix": "EAG1"}], {})
    assert one_gone.absent("b") and not one_gone.absent("a")
    assert one_gone.candidates("b", ["@GW@_D1"]) == []
    # The only one on both sides needs no devices to be the replacement.
    only = {**saved, "gateways": saved["gateways"][:1]}
    assert GatewayMatch(only, present[:1], {}).pairs == {"a": "x"}


def test_buttons_of_two_replaced_gateways_are_not_mixed_up() -> None:
    """Every gateway has a button for the learn mode; it tells nothing."""
    saved = {
        "gateways": [
            {"entry_id": "a", "prefix": "1"},
            {"entry_id": "b", "prefix": "2"},
        ],
        "devices": [{"id": "gw", "keys": ["@GW@"]}, {"id": "lamp", "keys": ["@GW@_1"]}],
        "entities": [],
    }
    present = [{"entry_id": "x", "prefix": "3"}, {"entry_id": "y", "prefix": "4"}]
    match = GatewayMatch(saved, present, {})
    assert match.candidates("a", ["button|@GW@_learn_mode_start"], "gw") == []
    assert match.candidates("a", ["switch|@GW@_1"], "lamp") == ["x", "y"]


def test_a_key_from_a_file_stays_one_part_of_the_path() -> None:
    """A made-up automation ID cannot reach another part of the API."""
    assert config_path("automation", "1700") == "/api/config/automation/config/1700"
    assert config_path("automation", "../../x?y") == (
        "/api/config/automation/config/..%2F..%2Fx%3Fy"
    )


async def test_leftover_of_a_deleted_helper_does_not_count_as_the_helper() -> None:
    """After a power cut the entity can outlive its config entry."""
    helper = {"domain": "switch_as_x", "entity_ids": ["light.a"], "title": "A"}
    entity = {
        "entity_id": "light.a",
        "platform": "switch_as_x",
        "config_entry_id": "weg",
    }
    args = argparse.Namespace(apply=False, overwrite=False)
    restorer = Restorer(
        None,  # type: ignore[arg-type]
        {"integration": "opus_greennet", "entities": []},
        args,
    )
    restorer.snap = Snapshot(
        entities=[entity],
        devices=[],
        areas=[],
        floors=[],
        labels=[],
        categories={},
        states={"light.a": {}},
        entries=[{"entry_id": "weg"}],
    )
    assert restorer.helper_exists(helper) is entity
    restorer.snap.entries = []
    assert restorer.helper_exists(helper) is None
    await restorer.remove_leftovers(helper)
    assert not restorer.taken("light.a")
    assert restorer.report.counts == {"Reste gelöschter Helfer entfernt": 1}


def _helper_file(domain: str, item: dict[str, object]) -> bytes:
    record = {"entity_id": f"{domain}.urlaub", "domain": domain, "item": item}
    backup = {
        "format": "ha-integration-backup",
        "format_version": 1,
        "integration": "opus_greennet",
        "gateways": [],
        "areas": [],
        "devices": [],
        "entities": [],
        "storage_helpers": [record],
    }
    return json.dumps(backup).encode()


@pytest.mark.parametrize(
    ("domain", "item"),
    [
        ("input_boolean", {"id": "x", "name": "Urlaub", "type": "config/auth/create"}),
        ("config/auth", {"id": "x", "name": "Urlaub", "group_ids": ["system-admin"]}),
    ],
)
def test_a_file_with_another_command_is_refused(
    domain: str, item: dict[str, object]
) -> None:
    """Neither the domain nor a field of a helper may name another command."""
    with pytest.raises(BackupFileError, match="storage_helpers"):
        parse_ha_backup(_helper_file(domain, item))


class _HelperClient:
    """Holds one kind of helper like Home Assistant."""

    def __init__(self, items: list[dict[str, object]]) -> None:
        self.items = items
        self.changes: list[tuple[str, dict[str, object]]] = []

    async def ws(self, msg_type: str, **payload: object) -> object:
        if msg_type == "input_number/list":
            return self.items
        if msg_type == "config/entity_registry/list":
            return [
                {
                    "entity_id": "input_number.urlaub",
                    "platform": "input_number",
                    "unique_id": "urlaub",
                }
            ]
        self.changes.append((msg_type, payload))
        return {"id": "urlaub", **payload}


@pytest.mark.parametrize("apply", [False, True])
@pytest.mark.parametrize("present", [False, True])
async def test_helpers_are_restored_with_all_their_fields(
    apply: bool, present: bool
) -> None:
    """An ordinary helper is created or updated exactly as it was saved."""
    fields = {"name": "Urlaub", "min": 0.0, "max": 9.0, "step": 1.0, "mode": "box"}
    file = _helper_file("input_number", {"id": "urlaub", **fields})
    client = _HelperClient([{"id": "urlaub", "name": "Alt"}] if present else [])
    restorer = Restorer(
        client,  # type: ignore[arg-type]
        parse_ha_backup(file),
        argparse.Namespace(apply=apply, overwrite=True),
    )
    restorer.snap = Snapshot([], [], [], [], [], {}, {}, [])
    await restorer.restore_storage_helpers()
    expected = (
        ("input_number/update", {"input_number_id": "urlaub", **fields})
        if present
        else ("input_number/create", fields)
    )
    assert client.changes == ([expected] if apply else [])
    assert sum(restorer.report.counts.values()) == 1
    assert restorer.report.errors == []


class _FlowClient:
    """Lists integrations and creates entries like Home Assistant."""

    def __init__(self, listed: bool = True) -> None:
        self.listed = listed
        self.started: list[str] = []
        self.changes: list[str] = []

    async def ws(self, msg_type: str, **payload: object) -> object:
        if msg_type == "integration/descriptions":
            if not self.listed:
                raise HAError(f"{msg_type}: keine Antwort")
            return {
                "core": {"integration": {"hue": {}}, "helper": {"random": {}}},
                "custom": {"integration": {"cloudy": {}}, "helper": {"my_helper": {}}},
            }
        if msg_type == "config/entity_registry/list":
            return [
                {
                    "entity_id": f"sensor.{domain}",
                    "platform": domain,
                    "unique_id": domain,
                    "config_entry_id": domain,
                }
                for domain in self.started
            ]
        self.changes.append(msg_type)
        return {}

    async def rest(
        self, method: str, path: str, data: dict[str, str]
    ) -> tuple[int, object]:
        if path.endswith("/options/flow"):
            return 200, {"type": "abort"}
        assert (method, path) == ("POST", "/api/config/config_entries/flow")
        self.started.append(data["handler"])
        return 200, {"type": "create_entry", "result": {"entry_id": data["handler"]}}


def _flow_restorer(client: _FlowClient, *domains: str, apply: bool) -> Restorer:
    """Restore one saved helper per domain; Hue left an entity behind."""
    helpers = [
        {
            "domain": domain,
            "title": domain.title(),
            "helper_type": "sensor",
            "entity_ids": [f"sensor.{domain}"],
            "options": {"values": {"host": "192.0.2.66"}},
        }
        for domain in domains
    ]
    restorer = Restorer(
        client,  # type: ignore[arg-type]
        {"integration": "opus_greennet", "entities": [], "entry_helpers": helpers},
        argparse.Namespace(apply=apply, overwrite=False),
    )
    leftover = {"entity_id": "sensor.hue", "platform": "hue", "config_entry_id": "weg"}
    restorer.snap = Snapshot([leftover], [], [], [], [], {}, {}, [])
    return restorer


@pytest.mark.parametrize("apply", [False, True])
async def test_only_helper_integrations_are_set_up(apply: bool) -> None:
    """A domain from the file starts a flow only if it belongs to a helper."""
    client = _FlowClient()
    restorer = _flow_restorer(
        client, "hue", "random", "cloudy", "my_helper", "missing", apply=apply
    )
    await restorer.restore_entry_helpers()
    assert client.started == (["random", "my_helper"] if apply else [])
    assert client.changes == (["config_entries/update"] * 2 if apply else [])
    assert restorer.report.counts == {"Helfer angelegt": 2}
    # The check names what is refused, but lets the rest be restored.
    report = restorer.report
    refused, other = report.manual, report.errors
    if apply:
        refused, other = other, refused
    assert other == []
    for domain, line in zip(("hue", "cloudy", "missing"), refused, strict=True):
        assert f"Integration '{domain}' ist" in line and "kein Helfer" in line


async def test_no_helper_is_set_up_without_the_list() -> None:
    """If Home Assistant does not say what is a helper, nothing is created."""
    client = _FlowClient(listed=False)
    restorer = _flow_restorer(client, "random", "hue", apply=True)
    await restorer.restore_entry_helpers()
    assert client.started == client.changes == []
    assert restorer.report.counts == {}
    assert "keine Antwort" in restorer.report.errors[0]


@pytest.mark.parametrize(
    ("manual", "errors", "matches"),
    [(False, False, True), (True, False, False), (False, True, False)],
)
def test_summary_claims_a_match_only_when_nothing_is_open(
    caplog: pytest.LogCaptureFixture, manual: bool, errors: bool, matches: bool
) -> None:
    """A skipped or failed item means the backup is not fully there."""
    caplog.set_level("DEBUG")
    report = Report(dry_run=True)
    if manual:
        report.todo("Helfer übersprungen")
    if errors:
        report.error("Liste nicht lesbar")
    report.summary()
    assert ("Nichts zu tun" in caplog.text) is matches


async def test_a_refused_change_is_not_counted() -> None:
    """Only what Home Assistant accepted shows up as changed."""

    class _Client:
        async def ws(self, msg_type: str, **payload: object) -> object:
            if payload.get("name") == "abgelehnt":
                raise HAError(f"{msg_type}: abgelehnt")
            return {}

    restorer = Restorer(
        _Client(),  # type: ignore[arg-type]
        {"integration": "opus_greennet", "entities": []},
        argparse.Namespace(apply=True, overwrite=False),
    )
    for name in ("abgelehnt", "gut", "abgelehnt"):
        await restorer.ws_change("Helfer angelegt", name, "x/create", name=name)
    assert restorer.report.counts == {"Helfer angelegt": 1}
    assert len(restorer.report.errors) == 2
    await restorer.ws_change("Bereiche angelegt", "y", "y/create", name="abgelehnt")
    assert "Bereiche angelegt" not in restorer.report.counts


def test_summary_without_overwrite_claims_no_match(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Existing items are not compared, so they may differ."""
    caplog.set_level("DEBUG")
    Report(dry_run=True, keeps_existing=True).summary()
    assert "Nichts zu tun" not in caplog.text


@pytest.mark.parametrize(
    ("domain", "path"),
    [
        ("automation", r"\\attacker\share\x.yaml"),
        ("automation", "//attacker/share/x.yaml"),
        ("automation", r"C:\Windows\win.ini"),
        ("automation", "/etc/passwd"),
        ("automation", "../../secrets.yaml"),
        ("automation", r"a\..\..\secrets.yaml"),
        ("..", "secrets.yaml"),
    ],
)
def test_a_blueprint_path_cannot_leave_its_folder(
    tmp_path, domain: str, path: str
) -> None:
    """Such a path is refused as text, before anything is resolved."""
    assert blueprint_file(str(tmp_path), domain, path) is None


def test_the_check_names_what_automations_do() -> None:
    """Services, device actions, scenes and blueprints, but no button ids."""
    config = {
        "triggers": [
            {"trigger": "device", "device_id": "d", "domain": "lock", "type": "x"}
        ],
        "actions": [
            {"action": "lock.unlock"},
            {"device_id": "d", "domain": "cover", "type": "open"},
            {"choose": [{"sequence": [{"service": "shell_command.run"}]}]},
            {"action": "notify.me", "data": {"actions": [{"action": "OPEN"}]}},
            {"scene": "scene.abend"},
        ],
    }
    assert used_actions(config) == {
        "lock.unlock",
        "cover: open (Geräteaktion)",
        "shell_command.run",
        "notify.me",
        "scene.turn_on",
    }
    assert used_actions({"use_blueprint": {"path": "a.yaml"}}) == {"Blueprint a.yaml"}


async def test_a_leftover_that_stays_keeps_its_id() -> None:
    """A refused removal must not free the entity ID."""

    class _Client:
        async def ws(self, msg_type: str, **payload: object) -> object:
            raise HAError(f"{msg_type}: abgelehnt")

    restorer = Restorer(
        _Client(),  # type: ignore[arg-type]
        {"integration": "opus_greennet", "entities": []},
        argparse.Namespace(apply=True, overwrite=False),
    )
    leftover = {"entity_id": "sensor.a", "platform": "random", "config_entry_id": "x"}
    restorer.snap = Snapshot([leftover], [], [], [], [], {}, {}, [])
    await restorer.remove_leftovers({"domain": "random", "entity_ids": ["sensor.a"]})
    assert restorer.taken("sensor.a")
    assert restorer.report.counts == {}


def test_blueprint_actions_are_listed_without_parsing() -> None:
    """The check names what a blueprint would run."""
    text = """
actions:
  - action: shell_command.run
  - service: "lock.unlock"
  - {action: light.turn_on}
  - action: "{{ dienst }}"
  - default_action: nicht.gemeint
"""
    assert yaml_actions(text) == {
        "shell_command.run",
        "lock.unlock",
        "light.turn_on",
        "eine Aktion, deren Name erst beim Ausführen entsteht",
    }


def test_nested_yaml_aliases_do_not_stall_the_check() -> None:
    """A crafted blueprint repeats one object exponentially often."""

    def bomb() -> object:
        node: object = [{"action": "lock.unlock"}]
        for _ in range(60):
            node = [node, node]
        return node

    assert used_actions(bomb()) == {"lock.unlock"}
    assert same_data(bomb(), bomb())
    assert not same_data(bomb(), [bomb()])
    loop: list[object] = []
    loop.append(loop)
    assert used_actions(loop) == set()


async def test_options_with_a_second_step_are_left_to_the_user() -> None:
    """A flow that asks for more is a to-do, not an error."""

    class _Client:
        async def rest(
            self, method: str, path: str, payload: object = None
        ) -> tuple[int, object]:
            if path.endswith("/flow"):
                return 200, {"flow_id": "1", "data_schema": []}
            return 200, {"type": "form", "step_id": "presets"}

    restorer = Restorer(
        _Client(),  # type: ignore[arg-type]
        {"integration": "opus_greennet", "entities": []},
        argparse.Namespace(apply=True, overwrite=True),
    )
    await restorer.submit_options(
        "entry", {"a": 1}, {"a": 2}, "Helfer aktualisiert", "Heizung"
    )
    assert restorer.report.counts == {} and restorer.report.errors == []
    assert "mehrere Schritte" in restorer.report.manual[0]


FILE_HEADER = {
    "format": "ha-integration-backup",
    "format_version": 1,
    "integration": "opus_greennet",
}


def _restorer(client: object, *, apply: bool, **args: object) -> Restorer:
    restorer = Restorer(
        client,  # type: ignore[arg-type]
        {**_backup(), **FILE_HEADER},
        argparse.Namespace(apply=apply, overwrite=False, **args),
    )
    restorer.snap = Snapshot([], [], [], [], [], {}, {}, [])
    return restorer


@pytest.mark.parametrize("alive", [False, True])
def test_only_ids_that_are_gone_are_replaced(alive: bool) -> None:
    """A file cannot point a working automation to another device."""
    restorer = _restorer(None, apply=False)
    if alive:
        restorer.snap.devices.append({"id": OLD_DEVICE, "name": "Licht"})
    restorer.replace_id({"id": OLD_DEVICE}, {"id": NEW_DEVICE}, ("Licht", "Tor"))
    automation = {"actions": [{"device_id": OLD_DEVICE}]}
    fixed = restorer.repair("automation", "automation 'Abend'", automation)
    if alive:
        assert fixed == automation
        assert restorer.report.references == [] and restorer.kept_ids == 1
    else:
        assert fixed == {"actions": [{"device_id": NEW_DEVICE}]}
        assert restorer.report.references == [
            "automation 'Abend': Licht (laut Sicherung) → Tor"
        ]


class _BlueprintClient:
    """Has no blueprints and notes every other command."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    async def ws(self, msg_type: str, **payload: object) -> object:
        if msg_type == "blueprint/list":
            return {}
        self.calls.append(msg_type)
        return {"raw_data": "blueprint: {}"}


@pytest.mark.parametrize("apply", [False, True])
@pytest.mark.parametrize(
    ("record", "message"),
    [
        ({"path": "../../x.yaml", "content": "a: 1"}, "verlässt den Ordner"),
        ({"path": "C:\\x.yaml", "content": "a: 1"}, "verlässt den Ordner"),
        ({"path": "x.yaml", "content": None}, "https://example.invalid/x"),
        ({"path": "x.yaml", "content": "a: !secret wlan"}, "!secret"),
        ({"path": "x.yaml", "content": "a: !include_dir_list b"}, "!include_dir_list"),
    ],
)
async def test_a_blueprint_that_cannot_be_checked_is_left_to_the_user(
    record: dict[str, object], message: str, apply: bool
) -> None:
    """Nothing is written and nothing is fetched from the internet."""
    client = _BlueprintClient()
    restorer = _restorer(client, apply=apply)
    source = "https://example.invalid/x"
    restorer.backup["blueprints"] = [
        {"domain": "automation", "source_url": source, **record}
    ]
    await restorer.restore_blueprints()
    (line,) = restorer.report.manual + restorer.report.errors
    assert message in line
    assert client.calls == [] and restorer.report.counts == {}


@pytest.mark.parametrize(
    "change", [{"path": "../x.yaml"}, {"path": "\\\\host\\x"}, {"content": 5}]
)
def test_a_file_with_a_bad_blueprint_is_refused(change: dict[str, object]) -> None:
    """The upload already stops at such a file."""
    record = {"domain": "automation", "path": "x.yaml", "content": "a: 1", **change}
    with pytest.raises(BackupFileError, match="blueprints"):
        parse_ha_backup(
            json.dumps({**_backup(blueprints=[record]), **FILE_HEADER}).encode()
        )


def test_the_check_names_what_dashboards_do() -> None:
    """Buttons and embedded web pages of a dashboard are listed."""
    config = {
        "views": [
            {
                "cards": [
                    {"tap_action": {"perform_action": "lock.unlock"}},
                    {"type": "iframe", "url": "https://example.invalid"},
                ]
            }
        ]
    }
    assert used_actions(config) == {"lock.unlock"}
    assert embedded_pages(config) == {"zeigt die Webseite https://example.invalid"}


def test_a_dashboard_names_add_ons_and_web_pages_it_opens() -> None:
    """Both can run code of somebody else in the browser of who opens it."""
    card = {
        "type": "custom:button-card",
        "name": "[[[ return 1 ]]]",
        "tap_action": {"action": "url", "url_path": "https://example.invalid/a"},
    }
    link = {"type": "weblink", "url": "https://example.invalid/b"}
    config = {
        "views": [
            {"cards": [card, {"type": "entities", "entities": [link]}]},
            {"strategy": {"type": "custom:my-strategy"}},
            # Built in: nothing to say.
            {"cards": [{"type": "button", "tap_action": {"action": "toggle"}}]},
        ]
    }

    assert embedded_pages(config) == {
        "nutzt die Erweiterung custom:button-card, die Code ausführen kann",
        "nutzt die Erweiterung custom:my-strategy, die Code ausführen kann",
        "öffnet die Webseite https://example.invalid/a",
        "öffnet die Webseite https://example.invalid/b",
    }


def test_a_dashboard_names_where_its_pictures_come_from() -> None:
    """They are fetched from there by everybody who opens it."""
    site = "https://example.invalid"
    config = {
        "background": f"center / cover url('{site}/a.png')",
        "views": [
            {
                "background": {"image": f"{site}/b.png", "opacity": 50},
                "cards": [
                    {"type": "picture", "image": f"{site}/c.png"},
                    {
                        "type": "picture-elements",
                        "image": "/local/plan.png",
                        "elements": [
                            {
                                "type": "image",
                                "state_image": {"on": "//example.invalid/d.png"},
                                "style": {"background-image": f"url({site}/e.png)"},
                            }
                        ],
                    },
                    {"type": "tile", "style": f"a {{ mask: url({site}/f.svg) }}"},
                    # From here, or nothing that is loaded.
                    {"type": "picture", "image": "/api/image/serve/1/512x512"},
                    {
                        "type": "picture",
                        "image": {"media_content_id": "media-source://a"},
                    },
                    {"type": "button", "name": site},
                ],
            }
        ],
    }

    assert embedded_pages(config) == {
        f"lädt ein Bild oder einen Stil von {address}"
        for address in (
            *(f"{site}/{file}" for file in ("a.png", "b.png", "c.png")),
            "//example.invalid/d.png",
            f"{site}/e.png",
            f"{site}/f.svg",
        )
    }


def test_a_dashboard_names_texts_with_a_template() -> None:
    """Nobody knows before it is shown which pictures such a text loads."""
    note = (
        "enthält einen Text, der erst beim Anzeigen entsteht und Bilder von Adressen "
        "laden kann, die hier nicht stehen"
    )

    def pages(content: str) -> set[str]:
        return embedded_pages({"cards": [{"type": "markdown", "content": content}]})

    assert pages("Hall {no template}") == set()
    for content in (
        "![]({{ 'htt' ~ 'ps:/' ~ '/example.invalid/?' ~ states('person.a') }})",
        "{% set a = 1 %}",
        "ht{# #}tps://example.invalid",
    ):
        assert pages(content) == {note}
    assert pages("https://example.invalid/?a={{ states('person.a') }}&b=1") == {
        note,
        "enthält in einem Text die Adresse "
        "https://example.invalid/?a={{ states('person.a') }}&b=1",
    }
    # A browser leaves out tabs and line breaks.
    for content in ('<img src="ht\ntps:&#9;//example.invalid">', "/\n/example.invalid"):
        (line,) = pages(content)
        assert line.endswith("//example.invalid")


def test_a_dashboard_names_the_web_addresses_in_its_texts() -> None:
    """A link looks like any other text, and a picture is fetched at once."""
    text = """[Manual](https://example.invalid/a) and ![Plan](//example.invalid/b.png)
        <a href="HTTP://example.invalid/c">c</a>, https://example.invalid/d. End
        www.example.invalid/e &#104;ttps://example.invalid/f
        <img src="/\\example.invalid/g.png"> **www.example.invalid/h**
        |www.example.invalid/i|
        _https://example.invalid/j_ [Home](/lovelace/0) and/or 1 // 2"""
    config = {
        "views": [
            {"cards": [{"type": "markdown", "content": text}]},
            # Not shown as a text with links.
            {"cards": [{"type": "button", "content": "https://example.invalid/z"}]},
            {"cards": [{"type": "markdown", "content": None}]},
        ]
    }

    assert embedded_pages(config) == {
        f"enthält in einem Text die Adresse {address}"
        for address in (
            "https://example.invalid/a",
            "//example.invalid/b.png",
            "HTTP://example.invalid/c",
            "https://example.invalid/d",
            "www.example.invalid/e",
            "https://example.invalid/f",
            "/\\example.invalid/g.png",
            "www.example.invalid/h",
            "www.example.invalid/i",
            "https://example.invalid/j",
        )
    }
