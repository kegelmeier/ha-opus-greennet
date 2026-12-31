"""Tests for the backup page (custom_components/opus_greennet/config_backup)."""

from __future__ import annotations

import asyncio
import io
import json
import socket
import stat
from argparse import Namespace
from collections.abc import AsyncIterator
from dataclasses import replace
from pathlib import Path
from types import MappingProxyType, ModuleType
from typing import Any
from unittest.mock import AsyncMock

import probatio as vol
import pytest
from homeassistant import loader
from homeassistant.auth import auth_manager_from_config
from homeassistant.auth.models import User
from homeassistant.components.frontend import DATA_PANELS, async_panel_exists
from homeassistant.config_entries import (
    HANDLERS,
    SOURCE_USER,
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import category_registry as cr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import floor_registry as fr
from homeassistant.helpers import label_registry as lr
from homeassistant.loader import Integration
from homeassistant.setup import async_setup_component

from custom_components.opus_greennet.config_backup import (
    DATA_MANAGER,
    PANEL_URL_PATH,
    async_setup_backup_page,
    gateway_engine,
    ha_engine,
    store,
)
from custom_components.opus_greennet.config_backup.client import InternalClient
from custom_components.opus_greennet.config_backup.gateway_restore import merge_links
from custom_components.opus_greennet.config_backup.ha import common
from custom_components.opus_greennet.config_backup.ha_engine import HAError
from custom_components.opus_greennet.config_backup.manager import (
    CHECK_SECONDS,
    BackupManager,
    JobError,
    _load_yaml,
)
from custom_components.opus_greennet.config_backup.saved_device import setting_text
from custom_components.opus_greennet.config_backup.store import (
    BackupFileError,
    BackupStore,
)
from custom_components.opus_greennet.const import CONF_ALLOW_SETTING_WRITES, DOMAIN
from tests.fake_gateway import FakeGateway, device_object
from tests.ha_helpers import configure_bridge, setup_bridge, wait_for_entity

pytestmark = pytest.mark.usefixtures("german_backup_texts")

ROOT = Path(__file__).resolve().parents[1]
PASSWORD = "korrekt-pferd-batterie"


@pytest.fixture(autouse=True)
def _no_rests(monkeypatch: pytest.MonkeyPatch) -> None:
    """The gateway of these tests needs no rest between failed reads."""
    monkeypatch.setattr(gateway_engine, "FAILED_REST", 0)
    monkeypatch.setattr(gateway_engine, "AGAIN_REST", 0)


DEVICE = "0511A001"
DEVICE_KEY = "DEADBEEF"

MINIMAL = {
    "format": "ha-integration-backup",
    "format_version": 1,
    "integration": "opus_greennet",
    "gateways": [],
    "areas": [],
    "devices": [],
    "entities": [],
}
# Helpers that would send another command than the one to create them.
FOREIGN_COMMANDS = [
    {
        "entity_id": "input_boolean.x",
        "domain": "input_boolean",
        "item": {
            "id": "x",
            "type": "config/auth/create",
            "name": "Urlaub",
            "group_ids": ["system-admin"],
        },
    },
    {
        "entity_id": "input_boolean.x",
        "domain": "config/auth",
        "item": {"id": "x", "name": "Urlaub", "group_ids": ["system-admin"]},
    },
]
# One helper of each kind, with the fields besides its name.
HELPERS: dict[str, dict[str, Any]] = {
    "input_boolean": {"initial": True, "icon": "mdi:beach"},
    "input_button": {"icon": "mdi:beach"},
    "input_datetime": {"has_date": True, "has_time": True, "icon": "mdi:beach"},
    "input_number": {
        "min": 1,
        "max": 9,
        "initial": 2,
        "step": 0.5,
        "unit_of_measurement": "°C",
        "mode": "box",
    },
    "input_select": {"options": ["a", "b"], "initial": "b"},
    "input_text": {"min": 1, "max": 9, "pattern": "[a-z]+", "mode": "password"},
    "counter": {"initial": 1, "minimum": 0, "maximum": 9, "restore": False, "step": 2},
    "timer": {"duration": "0:05:00", "restore": True},
    "schedule": {"monday": [{"from": "08:00:00", "to": "09:00:00", "data": {"a": 1}}]},
}


# -- files ---------------------------------------------------------------------


def test_encryption_needs_the_right_password_and_an_untouched_file() -> None:
    """A wrong password, a changed header and a changed body are all refused."""
    data = store.encrypt(b"geheim", PASSWORD)
    assert b"geheim" not in data
    assert store.decrypt(data, PASSWORD) == b"geheim"
    assert store.encrypt(b"geheim", PASSWORD) != data
    with pytest.raises(BackupFileError, match="Falsches Passwort"):
        store.decrypt(data, PASSWORD + "x")
    for index in (len(store.MAGIC), len(data) - 1):
        changed = bytearray(data)
        changed[index] ^= 1
        with pytest.raises(BackupFileError, match="Falsches Passwort"):
            store.decrypt(bytes(changed), PASSWORD)
    with pytest.raises(BackupFileError, match="keine verschlüsselte"):
        store.decrypt(data[:30], PASSWORD)
    with pytest.raises(BackupFileError, match="mindestens 12"):
        store.encrypt(b"geheim", "zu kurz")


@pytest.mark.parametrize(
    "backup_id",
    ["", "../secrets", "ha-20260101-000000-abcd/../x", "ha-20260101-000000-abcd\n"],
)
def test_only_backup_ids_become_paths(tmp_path: Path, backup_id: str) -> None:
    """Nothing outside the folder can be named."""
    with pytest.raises(BackupFileError, match="Unbekannte Sicherung"):
        BackupStore(tmp_path).path(backup_id)


def test_store_round_trip(tmp_path: Path) -> None:
    """Files are private, listed newest first and can be deleted."""
    files = BackupStore(tmp_path / "backups")
    assert files.describe_all() == []
    first = files.import_file(json.dumps(MINIMAL).encode())
    second = files.import_file(store.encrypt(b"{}", PASSWORD))
    assert stat.S_IMODE(files.path(first).stat().st_mode) == 0o600
    assert stat.S_IMODE(files.folder.stat().st_mode) == 0o700
    (files.folder / "fremd.json").write_text("{}")
    (files.folder / "ha-20250101-000000-abcd.json").write_text("kaputt")
    listed = files.describe_all()
    assert {b["id"] for b in listed[:2]} == {first, second}
    assert listed[2]["error"] == "Die Datei ist kein gültiges JSON."
    assert len(listed) == 3
    assert files.describe_all() == listed
    files.delete(first)
    for action in (files.delete, files.read):
        with pytest.raises(BackupFileError, match="nicht mehr"):
            action(first)


@pytest.mark.parametrize(
    "created_at",
    [
        "0001-01-01T00:00:00+23:00",
        "0999-01-01T00:00:00+00:00",
        "2020-13-01T00:00:00+00:00",
        "9999-12-31T23:59:59-23:00",
        {"a": 1},
    ],
)
def test_an_impossible_date_counts_as_unknown(tmp_path: Path, created_at: Any) -> None:
    """The backup itself can still be used."""
    files = BackupStore(tmp_path)
    data = json.dumps({**MINIMAL, "created_at": created_at}).encode()
    backup_id = files.import_file(data)
    (shown,) = files.describe_all()
    assert shown["uploaded"] and "error" not in shown
    assert files.read(backup_id) == data


def test_symlinks_are_not_followed(tmp_path: Path) -> None:
    """A link in the folder never exposes another file."""
    files = BackupStore(tmp_path)
    secret = tmp_path / "secret"
    secret.write_text(json.dumps(MINIMAL))
    backup_id = "ha-20250101-000000-abcd"
    files.path(backup_id).symlink_to(secret)
    assert files.describe_all() == []
    with pytest.raises(BackupFileError, match="nicht lesbar"):
        files.read(backup_id)


@pytest.mark.parametrize(
    ("data", "message"),
    [
        (b"kein json", "JSON"),
        (b"{}", "keine OPUS-Sicherung"),
        (json.dumps({**MINIMAL, "format_version": 2}).encode(), "neueren"),
        (json.dumps({**MINIMAL, "integration": "hue"}).encode(), "anderen"),
        (json.dumps({**MINIMAL, "areas": "x"}).encode(), "unvollständig"),
        (json.dumps({**MINIMAL, "entry_helpers": 5}).encode(), "entry_helpers"),
        (json.dumps({**MINIMAL, "devices": [{}]}).encode(), "devices"),
        (json.dumps({**MINIMAL, "skipped": 5}).encode(), "skipped"),
        *(
            (
                json.dumps({**MINIMAL, "storage_helpers": [h]}).encode(),
                "storage_helpers",
            )
            for h in FOREIGN_COMMANDS
        ),
        (json.dumps({**MINIMAL, "categories": {"x": 1}}).encode(), "categories"),
    ],
)
def test_import_refuses_other_files(tmp_path: Path, data: bytes, message: str) -> None:
    """Nothing is written for a file that is not a usable backup."""
    with pytest.raises(BackupFileError, match=message):
        BackupStore(tmp_path / "backups").import_file(data)
    assert not (tmp_path / "backups").exists()


def test_a_damaged_file_does_not_hide_the_others(tmp_path: Path) -> None:
    """One bad file in the folder is listed with its error, not as a crash."""
    files = BackupStore(tmp_path)
    good = files.write("ha", json.dumps(MINIMAL).encode())
    bad = files.write("ha", json.dumps({**MINIMAL, "configs": 5}).encode())
    listed = {entry["id"]: entry.get("error") for entry in files.describe_all()}
    assert listed[good] is None
    assert "configs" in str(listed[bad])


@pytest.mark.parametrize(
    "content", [b"kein json", b'{"format": 1,', b'{"format": "x"}', b"[]"]
)
def test_an_encrypted_file_with_other_content_is_refused(content: bytes) -> None:
    """The right password does not make any content a gateway backup."""
    with pytest.raises(BackupFileError, match="keine Gateway-Sicherung"):
        store.parse_gateway_backup(store.encrypt(content, PASSWORD), PASSWORD)


# -- with a real Home Assistant core and a fake gateway --------------------------


async def test_no_page_without_the_frontend(hass: HomeAssistant) -> None:
    """The integration itself keeps working without a frontend."""
    await async_setup_backup_page(hass)
    assert DATA_MANAGER not in hass.data


async def test_page_does_not_depend_on_the_write_access(
    hass: HomeAssistant, gateway: FakeGateway, admin: User
) -> None:
    """Administrators see the page as long as a gateway is set up."""
    hass.config.components.add("frontend")
    entry = await setup_bridge(hass, gateway)
    assert DATA_MANAGER in hass.data
    for allowed in (False, True):
        hass.config_entries.async_update_entry(
            entry, options={CONF_ALLOW_SETTING_WRITES: allowed}
        )
        panel = hass.data[DATA_PANELS][PANEL_URL_PATH]
        assert panel.require_admin
    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert not async_panel_exists(hass, PANEL_URL_PATH)

    # A gateway that was added again starts without write access.
    await configure_bridge(hass, gateway, allow_writes=False)
    await hass.async_block_till_done()
    assert async_panel_exists(hass, PANEL_URL_PATH)
    assert hass.data[DATA_PANELS][PANEL_URL_PATH].require_admin


def _last(manager: BackupManager) -> str:
    """The ID of the last job, which a restore has to name as its check."""
    assert manager.job is not None
    job_id: str = manager.job["id"]
    return job_id


async def _finish(manager: BackupManager) -> dict[str, Any]:
    async with asyncio.timeout(20):
        while manager.running:
            await asyncio.sleep(0.02)
    assert manager.job is not None
    return manager.job


@pytest.fixture
async def admin(hass: HomeAssistant) -> User:
    """Set up the ``config`` API and return an administrator."""
    hass.auth = await auth_manager_from_config(hass, [], [])
    for registry in (cr, fr, lr):
        await registry.async_load(hass, load_empty=True)
    with socket.create_server(("127.0.0.1", 0)) as free:
        port = free.getsockname()[1]
    assert await async_setup_component(
        hass, "http", {"http": {"server_host": "127.0.0.1", "server_port": port}}
    )
    assert await async_setup_component(hass, "websocket_api", {})
    assert await async_setup_component(hass, "config", {})
    return await hass.auth.async_create_user("Admin", group_ids=["system-admin"])


async def test_backup_delete_gateway_and_restore(
    hass: HomeAssistant, gateway: FakeGateway, admin: User
) -> None:
    """Names, entity IDs and areas come back after the gateway was added again."""
    gateway.devices = [device_object(DEVICE, "D2-01-0E", friendly_id="Licht")]
    entry = await setup_bridge(hass, gateway)
    unique_id = f"{gateway.eurid}_{DEVICE}_ch0"
    registry = er.async_get(hass)
    entity_id = next(
        e.entity_id
        for e in er.async_entries_for_config_entry(registry, entry.entry_id)
        if e.domain == "switch"
    )
    unique_id = registry.entities[entity_id].unique_id
    area = ar.async_get(hass).async_create("Werkstatt")
    registry.async_update_entity(
        entity_id, new_entity_id="switch.werkbank", name="Werkbank", area_id=area.id
    )

    manager = BackupManager(hass)
    manager.async_create(admin, everything=False)
    with pytest.raises(JobError, match="läuft schon"):
        manager.async_create(admin, everything=False)
    job = await _finish(manager)
    assert job["state"] == "done", job
    backup_id = job["result"]["backup_id"]

    with pytest.raises(JobError, match="zuerst prüfen"):
        manager.async_restore(
            admin, backup_id, apply=True, overwrite=False, check_id=_last(manager)
        )

    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert "switch.werkbank" not in registry.entities
    manager.async_compare(admin, backup_id)
    assert "kein OPUS-Gateway" in (await _finish(manager))["error"]
    manager.async_restore(admin, backup_id, apply=False, overwrite=False)
    assert (await _finish(manager))["result"]["manual"]
    with pytest.raises(JobError, match="nicht verbunden"):
        manager.async_restore(
            admin, backup_id, apply=True, overwrite=False, check_id=_last(manager)
        )

    # Home Assistant remembers removed entities; a fresh one proves the restore.
    registry.deleted_entities.clear()
    await setup_bridge(hass, gateway)
    assert await wait_for_entity(hass, "switch", unique_id) != "switch.werkbank"
    manager.async_restore(admin, backup_id, apply=False, overwrite=False)
    assert (await _finish(manager))["result"]["counts"]["Entitäten umbenannt"] == 1
    assert "switch.werkbank" not in registry.entities
    with pytest.raises(JobError, match="zuerst prüfen"):
        manager.async_restore(
            admin, backup_id, apply=True, overwrite=True, check_id=_last(manager)
        )
    manager.async_restore(
        admin, backup_id, apply=True, overwrite=False, check_id=_last(manager)
    )
    job = await _finish(manager)
    assert job["state"] == "done" and not job["result"]["errors"], job
    restored = registry.entities["switch.werkbank"]
    assert (restored.name, restored.area_id) == ("Werkbank", area.id)

    manager.async_compare(admin, backup_id)
    assert (await _finish(manager))["result"]["sections"] == {}


@pytest.fixture
async def custom_helper(hass: HomeAssistant) -> AsyncIterator[str]:
    """Install a helper that is a custom integration, in memory only."""
    domain = "my_helper"

    class Flow(ConfigFlow, domain=domain):
        async def async_step_user(self, user_input: Any = None) -> ConfigFlowResult:
            if user_input is None:
                return self.async_show_form(
                    step_id="user", data_schema=vol.Schema({vol.Required("name"): str})
                )
            return self.async_create_entry(title=user_input["name"], data=user_input)

    manifest: Any = {
        "domain": domain,
        "name": "My helper",
        "config_flow": True,
        "integration_type": "helper",
        "version": "1.0.0",
    }
    module = ModuleType(f"custom_components.{domain}")
    vars(module).update(
        DOMAIN=domain,
        async_setup_entry=AsyncMock(return_value=True),
        async_unload_entry=AsyncMock(return_value=True),
    )
    integration = Integration(hass, module.__name__, Path(domain), manifest, set())
    (await loader.async_get_custom_components(hass))[domain] = integration
    hass.data[loader.DATA_INTEGRATIONS][domain] = integration
    hass.data[loader.DATA_COMPONENTS][domain] = module
    hass.data[loader.DATA_COMPONENTS][f"{domain}.config_flow"] = ModuleType("flow")
    yield domain
    HANDLERS.pop(domain)


async def test_core_and_custom_helpers_come_back(
    hass: HomeAssistant,
    gateway: FakeGateway,
    admin: User,
    custom_helper: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every kind of helper that a backup holds is created again."""
    # The custom helper has no entity to wait for.
    monkeypatch.setattr(common, "REGISTRY_WAIT_SECONDS", 1.0)
    assert await async_setup_component(hass, "homeassistant", {})
    gateway.devices = [device_object(DEVICE, "D2-01-0E", friendly_id="Licht")]
    await setup_bridge(hass, gateway)
    registry = er.async_get(hass)
    switch = next(
        e.entity_id for e in registry.entities.values() if e.domain == "switch"
    )
    flows = hass.config_entries.flow
    user = {"source": SOURCE_USER}
    values = {"entity_id": switch, "target_domain": "light", "invert": False}
    await flows.async_init("switch_as_x", context=user, data=values)
    menu = await flows.async_init("random", context=user)
    form = await flows.async_configure(menu["flow_id"], {"next_step_id": "sensor"})
    await flows.async_configure(form["flow_id"], {"name": "Würfel", "maximum": 6})
    await flows.async_init(custom_helper, context=user, data={"name": "Eigener"})
    # The options form of a meter does not show the tariffs again.
    form = await flows.async_init("utility_meter", context=user)
    meter = {"name": "Zähler", "source": "sensor.wurfel", "cycle": "daily"}
    meter |= {"offset": 0, "tariffs": ["Tag", "Nacht"]}
    await flows.async_configure(form["flow_id"], meter)
    await hass.async_block_till_done()

    def helpers() -> dict[str, tuple[str, dict[str, Any]]]:
        return {
            entry.domain: (entry.title, {**entry.data, **entry.options})
            for entry in hass.config_entries.async_entries()
            if entry.domain != DOMAIN
        }

    before = helpers()
    assert set(before) == {"switch_as_x", "random", "utility_meter", custom_helper}
    entities = set(registry.entities)
    manager = BackupManager(hass)
    manager.async_create(admin, everything=True)
    job = await _finish(manager)
    assert job["state"] == "done", job
    backup_id = job["result"]["backup_id"]
    saved = json.loads(manager.store.read(backup_id))
    assert {h["domain"] for h in saved["entry_helpers"]} == set(before)

    for entry in hass.config_entries.async_entries():
        if entry.domain != DOMAIN:
            await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert helpers() == {}
    for apply in (False, True):
        manager.async_restore(
            admin, backup_id, apply=apply, overwrite=False, check_id=_last(manager)
        )
        job = await _finish(manager)
        assert job["state"] == "done" and not job["result"]["errors"], job
        assert job["result"]["counts"]["Helfer angelegt"] == 4
    await hass.async_block_till_done()
    assert helpers() == before
    assert set(registry.entities) == entities

    # Changed options of an existing helper come back only with overwrite.
    (dice,) = hass.config_entries.async_entries("random")
    # One value changed, one optional field filled in that was empty before.
    changed = {**dice.options, "maximum": 99, "unit_of_measurement": "m"}
    hass.config_entries.async_update_entry(dice, options=changed)
    await hass.async_block_till_done()
    for overwrite in (False, True):
        for apply in (False, True):
            manager.async_restore(
                admin,
                backup_id,
                apply=apply,
                overwrite=overwrite,
                check_id=_last(manager),
            )
            job = await _finish(manager)
            assert job["state"] == "done" and not job["result"]["errors"], job
        await hass.async_block_till_done()
        assert job["result"]["counts"].get("Helfer aktualisiert", 0) == int(overwrite)
        assert (helpers() == before) is overwrite


async def test_a_changed_blueprint_comes_back_with_overwrite(
    hass: HomeAssistant, gateway: FakeGateway, admin: User
) -> None:
    """The page reads the folder, so it can tell whether a blueprint changed."""
    assert await async_setup_component(hass, "homeassistant", {})
    await setup_bridge(hass, gateway)
    file = Path(hass.config.path("blueprints/automation/opus/test.yaml"))
    original = (
        "blueprint:\n  name: Test\n  domain: automation\n"
        "triggers: []\n# Kommentar\nactions: []\n"
    )
    file.parent.mkdir(parents=True)
    file.write_text(original)
    assert await async_setup_component(hass, "automation", {})
    manager = BackupManager(hass)
    manager.async_create(admin, everything=True)
    job = await _finish(manager)
    assert job["state"] == "done", job
    backup_id = job["result"]["backup_id"]

    file.write_text(original.replace("name: Test", "name: Anders"))
    for overwrite in (False, True):
        for apply in (False, True):
            manager.async_restore(
                admin,
                backup_id,
                apply=apply,
                overwrite=overwrite,
                check_id=_last(manager),
            )
            job = await _finish(manager)
            assert job["state"] == "done" and not job["result"]["errors"], job
        await hass.async_block_till_done()
        assert ("name: Test" in file.read_text()) is overwrite

    # Home Assistant wrote the file anew; that alone is not a difference.
    manager.async_restore(admin, backup_id, apply=False, overwrite=True)
    result = (await _finish(manager))["result"]
    assert result["counts"] == {} and result["actions"] == []


async def test_restore_sets_up_nothing_but_helpers(
    hass: HomeAssistant, admin: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A made-up helper cannot connect Home Assistant to a foreign host."""
    helper = {
        "domain": DOMAIN,
        "title": "Nachtlicht",
        "helper_type": "light",
        "entity_ids": [],
        "options": {"values": {"host": "192.0.2.66", "username": "x", "password": "y"}},
    }
    backup = store.parse_ha_backup(
        json.dumps({**MINIMAL, "entry_helpers": [helper]}).encode()
    )
    touched: list[str] = []
    real_open = io.open
    readable = (ROOT, Path(loader.__file__).parent, Path(hass.config.config_dir))

    def guarded_open(file: Any, *args: Any, **kwargs: Any) -> Any:
        if not isinstance(file, int) and not any(
            Path(file).resolve().is_relative_to(folder) for folder in readable
        ):
            touched.append(f"open {file}")
            raise PermissionError(file)
        return real_open(file, *args, **kwargs)

    def no_connection(*args: Any) -> None:
        touched.append(f"connect {args[1:]}")
        raise ConnectionRefusedError

    def restore(apply: bool) -> ha_engine.Report:
        args = Namespace(apply=apply, overwrite=False)
        client: Any = InternalClient(hass, admin)
        restorer = ha_engine.Restorer(client, backup, args)
        asyncio.run(restorer.run())
        return restorer.report

    start = AsyncMock()
    with monkeypatch.context() as patches:
        patches.setattr(hass.config_entries.flow, "async_init", start)
        patches.setattr(socket.socket, "connect", no_connection)
        patches.setattr(socket.socket, "connect_ex", no_connection)
        patches.setattr(socket, "getaddrinfo", no_connection)
        patches.setattr(io, "open", guarded_open)
        patches.setattr("builtins.open", guarded_open)
        for apply in (False, True):
            report = await BackupManager(hass).async_executor(restore, apply)
            assert report.counts == {}
            lines = report.errors if apply else report.manual
            refused = [line for line in lines if "'Nachtlicht'" in line]
            assert len(refused) == 1 and f"Integration '{DOMAIN}'" in refused[0]
    start.assert_not_called()
    assert touched == []
    assert hass.config_entries.async_entries() == []


async def test_restore_refuses_a_file_changed_after_the_check(
    hass: HomeAssistant, gateway: FakeGateway, admin: User
) -> None:
    """What was checked is what gets restored."""
    await setup_bridge(hass, gateway)
    manager = BackupManager(hass)
    backup_id = await manager.async_import(json.dumps(MINIMAL).encode())
    manager.async_restore(admin, backup_id, apply=False, overwrite=False)
    job = await _finish(manager)
    assert job["state"] == "done", job["error"]
    manager.store.path(backup_id).write_text(json.dumps({**MINIMAL, "x": 1}))
    manager.async_restore(
        admin, backup_id, apply=True, overwrite=False, check_id=_last(manager)
    )
    assert "geändert" in (await _finish(manager))["error"]


async def test_restore_needs_its_own_fresh_check(
    hass: HomeAssistant,
    gateway: FakeGateway,
    admin: User,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Another check, another user, an old check and a changed state all stop it."""
    await setup_bridge(hass, gateway)
    other = await hass.auth.async_create_user("Zweiter", group_ids=["system-admin"])
    manager = BackupManager(hass)
    area = {"area_id": "werkstatt", "name": "Werkstatt"}
    data = json.dumps({**MINIMAL, "areas": [area]}).encode()
    backup_id = await manager.async_import(data)
    options: Any = {"apply": True, "overwrite": False}

    async def check() -> str:
        manager.async_restore(admin, backup_id, apply=False, overwrite=False)
        job = await _finish(manager)
        assert job["result"]["counts"] == {"Bereiche angelegt": 1}, job
        return _last(manager)

    check_id = await check()
    for user, named in ((admin, None), (admin, "andere"), (other, check_id)):
        with pytest.raises(JobError, match="zuerst prüfen"):
            manager.async_restore(user, backup_id, check_id=named, **options)
    checked = manager._checked
    assert checked is not None
    old = replace(checked, time=checked.time - CHECK_SECONDS - 1)
    monkeypatch.setattr(manager, "_checked", old)
    with pytest.raises(JobError, match="zuerst prüfen"):
        manager.async_restore(admin, backup_id, check_id=check_id, **options)

    check_id = await check()
    areas = ar.async_get(hass)
    created = areas.async_create("Werkstatt")
    manager.async_restore(admin, backup_id, check_id=check_id, **options)
    assert "hat sich seit dem Prüfen" in (await _finish(manager))["error"]
    areas.async_delete(created.id)

    check_id = await check()
    manager.async_restore(admin, backup_id, check_id=check_id, **options)
    job = await _finish(manager)
    assert job["state"] == "done" and not job["result"]["errors"], job
    assert areas.async_get_area_by_name("Werkstatt") is not None


def test_a_blueprint_is_parsed_without_opening_files(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Tags that name a file or a secret stay unread."""
    monkeypatch.setattr("builtins.open", AsyncMock(side_effect=AssertionError))
    parsed = _load_yaml("a: !include /etc/passwd\nb: !secret x\nc: !input d\n")
    assert ha_engine.unread_tags(parsed) == {"!include", "!secret"}
    assert parsed["c"].name == "d"
    hidden = "%TAG !e! !\n---\na: !e!include x\nb: !<!secret> y\n"
    assert ha_engine.unread_tags(_load_yaml(hidden)) == {"!include", "!secret"}
    assert _load_yaml("a: !!python/name:os.system") is None
    assert _load_yaml("a: [") is None


async def test_gateway_backup_is_encrypted_and_only_reads(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    """Device keys are in the encrypted file only and nothing is written."""
    gateway.devices = [
        device_object(
            DEVICE,
            "D2-01-0E",
            friendly_id="Licht",
            location="Bad",
            remanCode=DEVICE_KEY,
            linkTables={"inbound": []},
        )
    ]
    entry = await setup_bridge(hass, gateway)
    manager = BackupManager(hass)
    with pytest.raises(JobError, match="mindestens 12"):
        manager.async_gateway_create(entry.entry_id, "kurz", radio=False)
    with pytest.raises(JobError, match="nicht verbunden"):
        manager.async_gateway_create("unbekannt", PASSWORD, radio=False)
    gateway.requests.clear()
    manager.async_gateway_create(entry.entry_id, PASSWORD, radio=True)
    job = await _finish(manager)
    assert job["state"] == "done", job
    assert {method for method, _, _ in gateway.requests} == {"GET"}
    assert gateway.requests_to("GET", f"/devices/{DEVICE}/configuration")
    assert DEVICE_KEY not in json.dumps(job)
    backup_id = job["result"]["backup_id"]
    data = manager.store.read(backup_id)
    assert DEVICE_KEY.encode() not in data
    assert DEVICE_KEY.encode() in store.decrypt(data, PASSWORD)

    shown = await manager.async_gateway_show(backup_id, PASSWORD)
    assert shown["devices"] == [
        {
            "id": DEVICE,
            "name": "Licht",
            "location": "Bad",
            "ha_name": "Licht",
            "ha_area": None,
            "eep": "D2-01-0E",
            "parameters": 0,
            "links": 0,
            "present_on": [entry.entry_id],
            "values": {"settings": [], "inbound": [], "outbound": []},
            "notes": [],
        }
    ]
    assert DEVICE_KEY not in json.dumps(shown)
    await manager.async_delete(backup_id)
    assert (await manager.async_info())["backups"] == []


async def test_internal_client_keeps_permission_checks(
    hass: HomeAssistant, admin: User
) -> None:
    """The user's rights decide, not the fact that the call is internal."""
    guest = await hass.auth.async_create_user("Gast", group_ids=["system-users"])
    flow = ("POST", "/api/config/config_entries/flow", {"handler": "group"})

    async def calls(client: InternalClient) -> tuple[Any, int]:
        try:
            created: Any = await client.ws("config/area_registry/create", name="Neu")
        except HAError as err:
            created = str(err)
        return created, (await client.rest(*flow))[0]

    def run(user: User) -> tuple[Any, int]:
        return asyncio.run(calls(InternalClient(hass, user)))

    created, status = await hass.async_add_executor_job(run, guest)
    assert "unauthorized" in created and status == 401
    assert ar.async_get(hass).async_get_area_by_name("Neu") is None
    created, status = await hass.async_add_executor_job(run, admin)
    assert created["name"] == "Neu" and status != 401


async def test_internal_client_survives_a_broken_view(
    hass: HomeAssistant, admin: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One flow that crashes is an answer, not the end of the backup."""
    client = InternalClient(hass, admin)
    monkeypatch.setattr(
        hass.config_entries.flow, "async_init", AsyncMock(side_effect=KeyError("x"))
    )
    status, answer = await hass.async_add_executor_job(
        lambda: asyncio.run(
            client.rest(
                "POST", "/api/config/config_entries/flow", {"handler": "random"}
            )
        )
    )
    assert status == 500 and "'x'" not in answer


def _entry(domain: str, data: dict[str, Any], options: dict[str, Any]) -> ConfigEntry:
    return ConfigEntry(
        version=1,
        minor_version=1,
        domain=domain,
        title="Test",
        data=data,
        options=options,
        source=SOURCE_USER,
        unique_id=None,
        discovery_keys=MappingProxyType({}),
        subentries_data=None,
    )


async def test_only_helpers_tell_what_they_have_stored(
    hass: HomeAssistant, admin: User, custom_helper: str
) -> None:
    """Other integrations may keep passwords there."""
    client = InternalClient(hass, admin)
    entries = {
        "helper": _entry("min_max", {}, {"round_digits": 2}),
        "with data": _entry("min_max", {"x": 1}, {"round_digits": 2}),
        "odd": _entry("min_max", {}, {"x": object()}),
        "other": _entry("sun", {}, {"password": "secret"}),
    }
    ids = {name: entry.entry_id for name, entry in entries.items()}
    for entry in entries.values():
        hass.config_entries._entries[entry.entry_id] = entry

    async def ask(entry_id: str) -> Any:
        return await hass.async_add_executor_job(
            lambda: asyncio.run(client.helper_options(entry_id))
        )

    assert await ask(ids["helper"]) == {"round_digits": 2}
    for name in ("with data", "odd", "other"):
        assert await ask(ids[name]) is None
    assert await ask("unknown") is None


async def test_internal_client_sends_the_command_it_was_given(
    hass: HomeAssistant, admin: User
) -> None:
    """A field called ``type`` cannot turn a call into another command."""
    assert await async_setup_component(hass, "input_boolean", {"input_boolean": {}})
    users = await hass.auth.async_get_users()

    def run(**fields: Any) -> Any:
        client = InternalClient(hass, admin)
        return asyncio.run(client.ws("input_boolean/create", name="Urlaub", **fields))

    foreign = {"type": "config/auth/create", "id": 7}
    created = await hass.async_add_executor_job(lambda: run(**foreign))
    assert created == {"id": "urlaub", "name": "Urlaub"}
    # Home Assistant itself refuses fields that the helper does not have.
    with pytest.raises(HAError, match="input_boolean/create: invalid_format"):
        await hass.async_add_executor_job(
            lambda: run(**foreign, group_ids=["system-admin"])
        )
    assert await hass.auth.async_get_users() == users


@pytest.mark.parametrize("helper", FOREIGN_COMMANDS)
async def test_check_and_restore_refuse_a_file_with_another_command(
    hass: HomeAssistant, gateway: FakeGateway, admin: User, helper: dict[str, Any]
) -> None:
    """A backup changed in its folder stops at the check, not at the restore."""
    await setup_bridge(hass, gateway)
    assert await async_setup_component(hass, "input_boolean", {"input_boolean": {}})
    users = await hass.auth.async_get_users()
    manager = BackupManager(hass)
    data = json.dumps({**MINIMAL, "storage_helpers": [helper]}).encode()
    backup_id = await hass.async_add_executor_job(manager.store.write, "ha", data)
    manager.async_restore(admin, backup_id, apply=False, overwrite=False)
    assert "storage_helpers" in (await _finish(manager))["error"]
    with pytest.raises(JobError, match="zuerst prüfen"):
        manager.async_restore(
            admin, backup_id, apply=True, overwrite=False, check_id=_last(manager)
        )
    assert await hass.auth.async_get_users() == users


async def test_every_kind_of_helper_comes_back(
    hass: HomeAssistant, gateway: FakeGateway, admin: User
) -> None:
    """Deleted helpers are created again, changed ones are set back."""
    await setup_bridge(hass, gateway)
    for domain in HELPERS:
        assert await async_setup_component(hass, domain, {domain: {}})
    client = InternalClient(hass, admin)

    async def ws(command: str, **fields: Any) -> Any:
        return await hass.async_add_executor_job(
            lambda: asyncio.run(client.ws(command, **fields))
        )

    async def stored() -> dict[str, Any]:
        return {domain: await ws(f"{domain}/list") for domain in HELPERS}

    for domain, fields in HELPERS.items():
        await ws(f"{domain}/create", name="Urlaub", **fields)
    saved = await stored()
    manager = BackupManager(hass)
    manager.async_create(admin, everything=True)
    backup_id = (await _finish(manager))["result"]["backup_id"]

    async def restore(overwrite: bool) -> dict[str, int]:
        for apply in (False, True):
            manager.async_restore(
                admin,
                backup_id,
                apply=apply,
                overwrite=overwrite,
                check_id=_last(manager),
            )
            job = await _finish(manager)
            assert job["state"] == "done" and not job["result"]["errors"], job
        counts: dict[str, int] = job["result"]["counts"]
        return counts

    for domain in HELPERS:
        await ws(f"{domain}/delete", **{f"{domain}_id": "urlaub"})
    await hass.async_block_till_done()
    assert not any((await stored()).values())
    assert (await restore(overwrite=False))["Helfer angelegt"] == len(HELPERS)
    assert await stored() == saved

    for domain, fields in HELPERS.items():
        changed = {**fields, "name": "Anders", f"{domain}_id": "urlaub"}
        await ws(f"{domain}/update", **changed)
    assert (await restore(overwrite=True))["Helfer aktualisiert"] == len(HELPERS)
    assert await stored() == saved


async def test_parts_can_be_left_out(
    hass: HomeAssistant, gateway: FakeGateway, admin: User
) -> None:
    """A backup without helpers says so and compares without false differences."""
    gateway.devices = [device_object(DEVICE, "D2-01-0E", friendly_id="Licht")]
    await setup_bridge(hass, gateway)
    assert await async_setup_component(hass, "input_boolean", {"input_boolean": {}})
    ws = InternalClient(hass, admin)

    def add_helper() -> Any:
        return asyncio.run(ws.ws("input_boolean/create", name="Urlaub"))

    await hass.async_add_executor_job(add_helper)
    manager = BackupManager(hass)
    counts = []
    for skip in ([], ["helpers", "configs", "dashboards"]):
        manager.async_create(admin, everything=True, skip=skip)
        job = await _finish(manager)
        assert job["state"] == "done", job
        backup_id = job["result"]["backup_id"]
        info = next(
            b for b in (await manager.async_info())["backups"] if b["id"] == backup_id
        )
        assert info["skipped"] == sorted(skip)
        counts.append(info["counts"]["helpers"])
        manager.async_compare(admin, backup_id)
        assert (await _finish(manager))["result"]["sections"] == {}
        shown = await manager.async_show(backup_id)
        assert shown["contents"]["Geräte"]
        assert ("Helfer" in shown["contents"]) is not bool(skip)
    assert counts == [1, 0]


# -- gateway restore -------------------------------------------------------------

LINK = {
    "deviceId": "FEF00001",
    "eep": "F6-02-01",
    "parameters": [{"key": "rocker", "value": "A0AI"}],
}
NEW_LINK = {**LINK, "deviceId": "FEF00002"}


def _with(link: dict[str, Any], **parameters: Any) -> dict[str, Any]:
    rows = [{"key": key, "value": value} for key, value in parameters.items()]
    return {**link, "parameters": rows}


def test_present_links_stay_exactly_as_they_are() -> None:
    """Doubled and odd entries are kept, another value is never changed."""
    present = [LINK, LINK, "seltsam", {"deviceId": 5}]
    saved = [LINK, _with(LINK, rocker="A0AI", centralOn=True), NEW_LINK]
    merged, changes, manual = merge_links(present, saved)
    assert merged == [*present, NEW_LINK]
    assert list(changes.values()) == ["FEF00002 (F6-02-01, Wippe A0AI) ergänzen"]
    assert len(manual) == 1 and "centralOn = true" in str(manual)


@pytest.mark.parametrize(
    "change",
    [
        {"deviceId": "FEF00001/x"},
        {"eep": "beliebig"},
        {"eep": None},
        {"channel": [1]},
        {"command": "x"},
        {"parameters": "x"},
        {"parameters": [{"key": "a", "value": {"b": 1}}]},
        {"parameters": [{"key": "a", "value": 1, "c": 2}]},
    ],
)
def test_unusual_saved_links_are_not_written(change: dict[str, Any]) -> None:
    """Only links with known fields and values reach the gateway."""
    merged, changes, manual = merge_links([], [{**LINK, **change}])
    assert (merged, changes, len(manual)) == ([], {}, 1)


def test_a_setting_is_shown_as_words_or_with_its_unit() -> None:
    """Not as the gateway writes it; what is not known stays as it is."""
    units = {"timer": "s"}
    shown = [
        setting_text(key, value, units)
        for key, value in (
            ("ledColor", "red"),
            ("functionRockerA#1", "channelsAll"),
            ("ledColor", "blue"),
            ("timer", 5.0),
            ("odd", True),
        )
    ]
    assert shown == ["Rot", "Kanal 1 + 2", "blue", "5.0 s", "true"]


@pytest.mark.parametrize(
    "change",
    [
        {"eep": "f6-02-01"},
        {"deviceId": "fef00001"},
        {"channel": 0},
        {"channel": "0"},
        {"channel": None},
    ],
)
def test_a_link_in_another_spelling_is_not_added_twice(change: dict[str, Any]) -> None:
    """No channel is channel 0, and upper or lower case makes no other link."""
    other = {**LINK, **change}
    assert merge_links([LINK], [other]) == ([LINK], {}, {})
    assert merge_links([other], [LINK]) == ([other], {}, {})


def test_a_function_that_is_off_makes_no_other_link() -> None:
    """The gateway stores a function that is off, a backup can leave it out."""
    for off in (False, "false"):
        other = _with(LINK, rocker="A0AI", centralOn=off)
        assert merge_links([LINK], [other]) == ([LINK], {}, {})
        assert merge_links([other], [LINK]) == ([other], {}, {})


def test_one_button_can_be_linked_to_both_channels() -> None:
    """The gateway names the channel among the parameters."""
    first, second = (_with(LINK, rocker="A0AI", channel=n) for n in (0, 1))
    merged, changes, manual = merge_links([first], [first, second])
    assert merged == [first, second]
    assert len(changes) == 1 and not manual
    # Channel 0 is what a link without a channel means.
    assert merge_links([LINK], [first]) == ([LINK], {}, {})


def test_only_the_link_of_a_wall_switch_has_a_rocker() -> None:
    sensor = {**LINK, "eep": "A5-07-01", "parameters": []}
    other = _with(sensor, rocker="A0AI")
    assert merge_links([sensor], [other]) == ([sensor], {}, {})


def test_a_saved_link_is_written_without_its_explanations() -> None:
    """Everything that is written is named, explanations are left out."""
    noted = {**LINK["parameters"][0], "meaning": "x", "description": "y"}
    link = {**LINK, "channel": 1, "friendlyId": "Taster", "parameters": [noted]}
    merged, changes, _ = merge_links([], [link])
    assert merged == [{**LINK, "channel": 1}]
    assert list(changes.values()) == [
        "FEF00001 (F6-02-01, Kanal 1, Wippe A0AI) ergänzen"
    ]


def _saved_state(eurid: str) -> dict[str, Any]:
    return device_object(
        DEVICE,
        "D2-05-02",
        friendly_id="Rollo Süd",
        location="Bad",
        remanCode=DEVICE_KEY,
        configuration={
            "parameters": [
                {"key": "verticalMovementTime", "value": 25.5},
                {"key": "routingTime", "value": "off"},
                {"key": "functionRockerA", "value": 0},
                {"key": "lastVerticalMovementTime", "value": 19.1},
            ]
        },
        linkTables={
            "inbound": [LINK],
            "outbound": [{"deviceId": eurid, "eep": "D2-05-02"}],
        },
    )


def _learned_again(eurid: str) -> dict[str, Any]:
    return device_object(
        DEVICE,
        "D2-05-02",
        friendly_id="Neues Gerät",
        configuration={
            "parameters": [
                {"key": "verticalMovementTime", "value": 12.0},
                {"key": "routingTime", "value": "off"},
                {"key": "functionRockerA", "value": "inactive"},
                {"key": "lastVerticalMovementTime", "value": 0.0},
            ]
        },
        linkTables={
            "inbound": [NEW_LINK],
            "outbound": [{"deviceId": eurid, "eep": "D2-05-02"}],
        },
    )


async def _gateway_backup(
    hass: HomeAssistant, gateway: FakeGateway
) -> tuple[BackupManager, str, str]:
    """Back up one device, then delete it on the gateway."""
    gateway.devices = [_saved_state(gateway.eurid)]
    gateway.responses[f"/devices/{DEVICE}/parameters"] = json.loads(
        (ROOT / "tests/fixtures/parameters_d2_05_02.json").read_text()
    )
    entry = await setup_bridge(hass, gateway)
    manager = BackupManager(hass)
    manager.async_gateway_create(entry.entry_id, PASSWORD, radio=True)
    job = await _finish(manager)
    assert job["state"] == "done", job
    gateway.devices.clear()
    gateway.requests.clear()
    return manager, entry.entry_id, job["result"]["backup_id"]


def _writes(gateway: FakeGateway) -> list[tuple[str, str]]:
    return [(m, path) for m, path, _ in gateway.requests if m != "GET"]


async def test_gateway_restore_after_learning_in_again(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    """Name, settings and links come back; present links and gateway stay."""
    manager, entry_id, backup_id = await _gateway_backup(hass, gateway)

    manager.async_gateway_check(entry_id, backup_id, PASSWORD, [DEVICE])
    job = await _finish(manager)
    assert (
        job["result"]["missing"] == ["Rollo Süd (Bad)"] and not job["result"]["devices"]
    )
    assert job["lines"][-1] == "  ✗ Fehlt am Gateway: zuerst anlernen"

    gateway.devices.append(_learned_again(gateway.eurid))
    with pytest.raises(JobError, match="mindestens ein"):
        manager.async_gateway_check(entry_id, backup_id, PASSWORD, [])
    check_id = manager.async_gateway_check(entry_id, backup_id, PASSWORD, [DEVICE])
    job = await _finish(manager)
    assert job["state"] == "done", job
    (plan,) = job["result"]["devices"]
    assert plan["changes"] == [
        "Name: Neues Gerät → Rollo Süd",
        "Laufzeit: 12.0 → 25.5",
        "Taster/Sensor FEF00001 (F6-02-01, Wippe A0AI) ergänzen",
    ]
    assert len(plan["manual"]) == 2 and not plan["errors"]
    assert DEVICE_KEY not in json.dumps(job)
    assert _writes(gateway) == []

    with pytest.raises(JobError, match="zuerst prüfen"):
        manager.async_gateway_restore("andere")
    manager.async_gateway_restore(check_id)
    job = await _finish(manager)
    assert job["state"] == "done", job
    (result,) = job["result"]["devices"]
    assert not result["errors"] and result["changes"] == plan["changes"]
    device = gateway.devices[0]
    assert device["friendlyId"] == "Rollo Süd"
    assert device["configuration"]["parameters"][0]["value"] == 25.5
    assert device["linkTables"] == {
        "inbound": [NEW_LINK, LINK],
        "outbound": [{"deviceId": gateway.eurid, "eep": "D2-05-02"}],
    }
    # Each write exactly once, and a check is only good for one restore.
    assert _writes(gateway) == [
        ("POST", f"/devices/{DEVICE}"),
        ("PUT", f"/devices/{DEVICE}/configuration"),
        ("PUT", f"/devices/{DEVICE}/linkTables"),
    ]
    with pytest.raises(JobError, match="zuerst prüfen"):
        manager.async_gateway_restore(check_id)
    check_id = manager.async_gateway_check(entry_id, backup_id, PASSWORD, [DEVICE])
    assert (await _finish(manager))["result"]["devices"][0]["changes"] == []

    # What is left to do by hand stays in the result of a restore.
    manager.async_gateway_restore(check_id)
    (left,) = (await _finish(manager))["result"]["devices"]
    assert left["manual"] and not left["changes"]
    gateway.devices.clear()
    check_id = manager.async_gateway_check(entry_id, backup_id, PASSWORD, [DEVICE])
    await _finish(manager)
    manager.async_gateway_restore(check_id)
    assert (await _finish(manager))["result"]["missing"] == ["Rollo Süd (Bad)"]


async def test_gateway_restore_leaves_a_changed_device_alone(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    """What was checked is what gets written, or nothing."""
    manager, entry_id, backup_id = await _gateway_backup(hass, gateway)
    gateway.devices.append(_learned_again(gateway.eurid))
    check_id = manager.async_gateway_check(entry_id, backup_id, PASSWORD, [DEVICE])
    await _finish(manager)
    gateway.devices[0]["linkTables"]["inbound"].clear()
    manager.async_gateway_restore(check_id)
    (result,) = (await _finish(manager))["result"]["devices"]
    assert "seit dem Prüfen" in result["errors"][0] and result["changes"] == []
    assert _writes(gateway) == []


async def test_gateway_restore_reports_a_refused_write(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    """A write the gateway ignores or refuses is not reported as done."""
    manager, entry_id, backup_id = await _gateway_backup(hass, gateway)
    gateway.devices.append(_learned_again(gateway.eurid))
    check_id = manager.async_gateway_check(entry_id, backup_id, PASSWORD, [DEVICE])
    await _finish(manager)

    async def refuse(method: str, path: str, body: Any) -> None:
        if method == "PUT" and path.endswith("/linkTables"):
            gateway.status[path] = 400
        else:
            gateway.status.pop(f"/devices/{DEVICE}/linkTables", None)

    gateway.on_request = refuse
    manager.async_gateway_restore(check_id)
    (result,) = (await _finish(manager))["result"]["devices"]
    assert any("Verknüpfungen" in line for line in result["errors"])
    assert any("Nicht übernommen" in line for line in result["errors"])
    assert len(result["changes"]) == 2


async def test_gateway_restore_needs_write_access_and_the_same_profile(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    """Write access off and another profile both stop before any write."""
    manager, entry_id, backup_id = await _gateway_backup(hass, gateway)
    gateway.devices.append(_learned_again(gateway.eurid))
    check_id = manager.async_gateway_check(entry_id, backup_id, PASSWORD, [DEVICE])
    await _finish(manager)
    entry = hass.config_entries.async_get_entry(entry_id)
    assert entry is not None
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, "allow_setting_writes": False}
    )
    with pytest.raises(JobError, match="Schreibzugriff"):
        manager.async_gateway_restore(check_id)

    gateway.devices[0]["eeps"][0]["eep"] = "D2-01-01"
    manager.async_gateway_check(entry_id, backup_id, PASSWORD, [DEVICE])
    (plan,) = (await _finish(manager))["result"]["devices"]
    assert "anderen Profil" in plan["errors"][0] and plan["changes"] == []
    assert _writes(gateway) == []


async def test_gateway_restore_never_writes_over_an_unreadable_table(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    """Links that cannot be read stay open, they are not an empty table."""
    manager, entry_id, backup_id = await _gateway_backup(hass, gateway)
    gateway.devices.append(_learned_again(gateway.eurid))
    ok = {"header": {"httpStatus": 200}}
    for answer in (
        ok,
        {**ok, "linkTables": {}},
        {**ok, "linkTables": {"lastUpdateTime": "2026-01-01T00:00:00Z"}},
        {**ok, "linkTables": {"inbound": [], "outbound": None}},
    ):
        gateway.responses[f"/devices/{DEVICE}/linkTables"] = answer
        check_id = manager.async_gateway_check(entry_id, backup_id, PASSWORD, [DEVICE])
        (plan,) = (await _finish(manager))["result"]["devices"]
        assert "nicht lesbar" in plan["open"][0] and not plan["errors"]
        # Name and settings are known, so they can be written all the same.
        assert len(plan["changes"]) == 2
        manager.async_gateway_restore(check_id)
        (result,) = (await _finish(manager))["result"]["devices"]
        assert result["changes"] == plan["changes"] and not result["errors"]
        assert result["open"] == plan["open"]
        assert ("PUT", f"/devices/{DEVICE}/linkTables") not in _writes(gateway)
        gateway.devices[:] = [_learned_again(gateway.eurid)]


async def test_a_value_stored_differently_is_not_confirmed(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    """The text of a change names the value before, so it is no proof."""
    manager, entry_id, backup_id = await _gateway_backup(hass, gateway)
    gateway.devices.append(_learned_again(gateway.eurid))
    check_id = manager.async_gateway_check(entry_id, backup_id, PASSWORD, [DEVICE])
    await _finish(manager)

    async def round_off(method: str, path: str, body: Any) -> None:
        device = gateway.devices[0]
        if method == "GET" and path.endswith("/configuration") and _writes(gateway):
            device["configuration"]["parameters"][0]["value"] = 20.0
        tables = ("PUT", f"/devices/{DEVICE}/linkTables")
        if (
            method == "GET"
            and path.endswith("/linkTables")
            and (tables in _writes(gateway))
        ):
            device["linkTables"]["inbound"] = [
                NEW_LINK,
                _with(LINK, rocker="A0AI", x=1),
            ]

    gateway.on_request = round_off
    manager.async_gateway_restore(check_id)
    (result,) = (await _finish(manager))["result"]["devices"]
    assert result["changes"] == ["Name: Neues Gerät → Rollo Süd"]
    assert [line.split(":")[0] for line in result["errors"]] == ["Nicht übernommen"] * 2
    assert "20.0 → 25.5" in result["errors"][0]
    assert "schon mit anderen Werten" in result["errors"][1]


async def test_home_assistant_shows_what_a_restore_wrote(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    """An older device list does not bring the value from before back."""
    manager, entry_id, backup_id = await _gateway_backup(hass, gateway)
    entry = hass.config_entries.async_get_entry(entry_id)
    assert entry is not None
    coordinator = entry.runtime_data.coordinator
    gateway.devices.append(_learned_again(gateway.eurid))
    # Learned in a moment ago: the gateway had not read its settings yet.
    device = coordinator.get_device(DEVICE)
    device.reported_settings = frozenset()
    check_id = manager.async_gateway_check(entry_id, backup_id, PASSWORD, [DEVICE])
    await _finish(manager)
    manager.async_gateway_restore(check_id)
    (result,) = (await _finish(manager))["result"]["devices"]
    assert not result["errors"] and len(result["changes"]) == 3
    assert device.setting_reading("verticalMovementTime") == 25.5
    coordinator._apply_device_object(_learned_again(gateway.eurid), authoritative=False)
    device = coordinator.get_device(DEVICE)
    assert device.setting_reading("verticalMovementTime") == 25.5


async def test_gateway_restore_claims_nothing_when_the_gateway_goes_down(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    """Sent but not read back is not reported as written, nor sent again."""
    manager, entry_id, backup_id = await _gateway_backup(hass, gateway)
    gateway.devices.append(_learned_again(gateway.eurid))
    check_id = manager.async_gateway_check(entry_id, backup_id, PASSWORD, [DEVICE])
    await _finish(manager)
    path = f"/devices/{DEVICE}"

    async def power_off(method: str, requested: str, body: Any) -> None:
        if method == "PUT":
            gateway.drop_connection.update(
                {path, f"{path}/configuration", f"{path}/linkTables"}
            )

    gateway.on_request = power_off
    manager.async_gateway_restore(check_id)
    (result,) = (await _finish(manager))["result"]["devices"]
    assert result["changes"] == []
    assert "nicht auslesen" in result["errors"][-1]
    writes = _writes(gateway)
    assert len(writes) == len(set(writes))


async def test_gateway_backup_opens_while_the_gateway_is_off(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    """An unreachable gateway is named; its devices are not called missing."""
    manager, entry_id, backup_id = await _gateway_backup(hass, gateway)
    gateway.drop_connection.add("/devices")
    shown = await manager.async_gateway_show(backup_id, PASSWORD)
    assert shown["unreachable"] == [entry_id]
    assert [device["id"] for device in shown["devices"]] == [DEVICE]


async def test_two_gateways_keep_their_own_settings(
    hass: HomeAssistant, gateway: FakeGateway, admin: User
) -> None:
    """Every gateway has the same diagnostic entities; they must not mix."""
    other = FakeGateway(eurid="AABB0022", password="AABB0022")
    await other.start()
    try:
        gateway.devices = [device_object(DEVICE, "D2-01-0E", friendly_id="Eins")]
        other.devices = [device_object(DEVICE, "D2-01-0E", friendly_id="Zwei")]
        await setup_bridge(hass, gateway)
        await setup_bridge(hass, other)
        registry = er.async_get(hass)
        names = {}
        for eurid in (gateway.eurid, other.eurid):
            unique_id = f"{eurid}_gateway_uptime"
            entity_id = await wait_for_entity(hass, "sensor", unique_id)
            names[entity_id] = f"Laufzeit {eurid}"
            registry.async_update_entity(entity_id, name=names[entity_id])

        manager = BackupManager(hass)
        manager.async_create(admin, everything=False)
        backup_id = (await _finish(manager))["result"]["backup_id"]
        manager.async_compare(admin, backup_id)
        assert (await _finish(manager))["result"]["sections"] == {}
        for entity_id in names:
            registry.async_update_entity(entity_id, name=None)
        for apply in (False, True):
            manager.async_restore(
                admin, backup_id, apply=apply, overwrite=False, check_id=_last(manager)
            )
            job = await _finish(manager)
            assert job["state"] == "done" and job["result"]["manual"] == [], job
        assert {e: registry.entities[e].name for e in names} == names

        entry = next(
            e
            for e in hass.config_entries.async_entries("opus_greennet")
            if other.eurid in str(e.unique_id)
        )
        await hass.config_entries.async_remove(entry.entry_id)
        await hass.async_block_till_done()
        manager.async_restore(admin, backup_id, apply=False, overwrite=False)
        (manual,) = (await _finish(manager))["result"]["manual"]
        assert "nicht eingerichtet" in manual
    finally:
        await other.stop()


@pytest.mark.parametrize(
    ("version", "named"),
    [
        ("OPUS-IQ-DOT v1.21.30", {"deviceId": DEVICE, "friendlyId": "Saved"}),
        ("unknown", {"deviceId": DEVICE, "friendlyId": "Saved"}),
        ("2.1.002", {"friendlyId": "Saved"}),
    ],
)
async def test_a_name_is_sent_the_way_the_firmware_takes_it(
    hass: HomeAssistant, gateway: FakeGateway, version: str, named: dict[str, str]
) -> None:
    """Firmware 1.21 answers 400 "missing device ID" without the ID in the body."""
    gateway.system_info = {"version": version}
    gateway.devices = [device_object(DEVICE, "D2-01-01")]
    entry = await setup_bridge(hass, gateway)
    await entry.runtime_data.coordinator.async_rename_gateway_device(DEVICE, "Saved")
    assert gateway.requests_to("POST", f"/devices/{DEVICE}") == [{"device": named}]
