"""Tests for the backup page (custom_components/opus_greennet/config_backup)."""

from __future__ import annotations

import asyncio
import json
import socket
import stat
from pathlib import Path
from typing import Any

import pytest
from homeassistant.auth import auth_manager_from_config
from homeassistant.auth.models import User
from homeassistant.components.frontend import DATA_PANELS, async_panel_exists
from homeassistant.core import HomeAssistant
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.setup import async_setup_component

from custom_components.opus_greennet.config_backup import (
    DATA_MANAGER,
    PANEL_URL_PATH,
    async_setup_backup_page,
    gateway_engine,
    store,
)
from custom_components.opus_greennet.config_backup.manager import (
    BackupManager,
    JobError,
)
from custom_components.opus_greennet.config_backup.saved_device import async_places
from custom_components.opus_greennet.config_backup.store import (
    BackupFileError,
    BackupStore,
)
from custom_components.opus_greennet.const import CONF_ALLOW_SETTING_WRITES, DOMAIN
from tests.fake_gateway import FakeGateway, device_object
from tests.ha_helpers import configure_bridge, setup_bridge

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
    [
        "",
        "../secrets",
        "gateway-20260101-000000-abcd/../x",
        "gateway-20260101-000000-abcd\n",
    ],
)
def test_only_backup_ids_become_paths(tmp_path: Path, backup_id: str) -> None:
    """Nothing outside the folder can be named."""
    with pytest.raises(BackupFileError, match="Unbekannte Sicherung"):
        BackupStore(tmp_path).path(backup_id)


def test_store_round_trip(tmp_path: Path) -> None:
    """Files are private, listed newest first and can be deleted."""
    files = BackupStore(tmp_path / "backups")
    assert files.describe_all() == []
    new = files.import_file(store.encrypt(b"{}", PASSWORD))
    assert stat.S_IMODE(files.path(new).stat().st_mode) == 0o600
    assert stat.S_IMODE(files.folder.stat().st_mode) == 0o700
    old = "gateway-20250101-000000-abcd"
    files.path(old).write_bytes(b"x")
    (files.folder / "fremd.ogwp").write_text("{}")
    assert [b["id"] for b in files.describe_all()] == [new, old]
    files.delete(new)
    for action in (files.delete, files.read):
        with pytest.raises(BackupFileError, match="nicht mehr"):
            action(new)


def test_symlinks_are_not_followed(tmp_path: Path) -> None:
    """A link in the folder never exposes another file."""
    files = BackupStore(tmp_path)
    secret = tmp_path / "secret"
    secret.write_bytes(store.encrypt(b"{}", PASSWORD))
    backup_id = "gateway-20250101-000000-abcd"
    files.path(backup_id).symlink_to(secret)
    assert files.describe_all() == []
    with pytest.raises(BackupFileError, match="nicht lesbar"):
        files.read(backup_id)


@pytest.mark.parametrize("data", [b"", b"kein json", b"{}"])
def test_import_refuses_other_files(tmp_path: Path, data: bytes) -> None:
    """Nothing is written for a file that is not an encrypted backup."""
    with pytest.raises(BackupFileError, match="keine verschlüsselte"):
        BackupStore(tmp_path / "backups").import_file(data)
    assert not (tmp_path / "backups").exists()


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


async def _finish(manager: BackupManager) -> dict[str, Any]:
    async with asyncio.timeout(20):
        while manager.running:
            await asyncio.sleep(0.02)
    assert manager.job is not None
    return manager.job


@pytest.fixture
async def admin(hass: HomeAssistant) -> User:
    """Set up the WebSocket API and return an administrator."""
    hass.auth = await auth_manager_from_config(hass, [], [])
    with socket.create_server(("127.0.0.1", 0)) as free:
        port = free.getsockname()[1]
    assert await async_setup_component(
        hass, "http", {"http": {"server_host": "127.0.0.1", "server_port": port}}
    )
    assert await async_setup_component(hass, "websocket_api", {})
    return await hass.auth.async_create_user("Admin", group_ids=["system-admin"])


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
            "notes": [
                "Per Funk nicht gelesen, gesichert ist der Stand aus dem Speicher "
                "des Gateways: Verknüpfungen (Stand unbekannt)"
            ],
        }
    ]
    assert DEVICE_KEY not in json.dumps(shown)
    await manager.async_delete(backup_id)
    assert (await manager.async_info())["backups"] == []


# -- opening a backup ------------------------------------------------------------

LINK = {
    "deviceId": "FEF00001",
    "eep": "F6-02-01",
    "parameters": [{"key": "rocker", "value": "A0AI"}],
}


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


async def test_devices_carry_their_name_and_area_from_home_assistant(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    """In the opened backup; the gateway itself is not among them, its ID is secret."""
    manager, entry_id, backup_id = await _gateway_backup(hass, gateway)
    registry = dr.async_get(hass)
    device = registry.async_get_device({(DOMAIN, f"{gateway.eurid}_{DEVICE}")})
    assert device is not None
    area = ar.async_get(hass).async_create("Dachbad")
    registry.async_update_device(device.id, name_by_user="Rollo oben", area_id=area.id)
    registry.async_get_or_create(
        config_entry_id=entry_id,
        identifiers={(DOMAIN, f"{gateway.eurid}_FEF00001")},
        name="Taster Tür",
    )
    places = async_places(hass)
    assert places == {
        DEVICE: ("Rollo oben", "Dachbad"),
        "FEF00001": ("Taster Tür", None),
    }
    shown = (await manager.async_gateway_show(backup_id, PASSWORD))["devices"][0]
    assert (shown["name"], shown["location"]) == ("Rollo Süd", "Bad")
    assert (shown["ha_name"], shown["ha_area"]) == ("Rollo oben", "Dachbad")
    assert shown["values"]["inbound"][0].startswith("Taster Tür, FEF00001")


async def test_gateway_backup_opens_while_the_gateway_is_off(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    """An unreachable gateway is named; its devices are not called missing."""
    manager, entry_id, backup_id = await _gateway_backup(hass, gateway)
    gateway.drop_connection.add("/devices")
    shown = await manager.async_gateway_show(backup_id, PASSWORD)
    assert shown["unreachable"] == [entry_id]
    assert [device["id"] for device in shown["devices"]] == [DEVICE]
