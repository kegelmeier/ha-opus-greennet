"""Tests for what a gateway backup tells about itself: firmware, names, areas."""

from __future__ import annotations

import json
from pathlib import Path
from types import MappingProxyType
from typing import Any

import pytest
from homeassistant.auth.models import User
from homeassistant.config_entries import SOURCE_IGNORE, ConfigEntry
from homeassistant.const import __version__
from homeassistant.core import HomeAssistant
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr

from custom_components.opus_greennet.config_backup import gateway_engine, store
from custom_components.opus_greennet.config_backup.manager import BackupManager
from custom_components.opus_greennet.config_backup.saved_device import async_places
from custom_components.opus_greennet.config_backup.store import BackupStore
from custom_components.opus_greennet.const import DOMAIN
from tests.fake_gateway import FakeGateway, device_object
from tests.ha_helpers import setup_bridge
from tests.test_config_backup import admin  # noqa: F401

PASSWORD = "correct horse battery"
DEVICE = "0511A001"
REAL = "OPUS-IQ-DOT v1.21.30"


async def _backup(jobs: BackupManager, entry_id: str) -> str:
    jobs.async_gateway_create(entry_id, PASSWORD, radio=False)
    assert jobs._task is not None
    await jobs._task
    assert jobs.job is not None and jobs.job["state"] == "done", jobs.job
    return str(jobs.job["result"]["backup_id"])


@pytest.mark.parametrize(
    ("name", "tail"),
    [
        ("opus-gateway-20250102-030405-abcd-v1.21.30.ogwp", "-v1.21.30"),
        ("opus-gateway-20250102-030405-abcd-v1.21.30 (1).ogwp", "-v1.21.30"),
        ("opus-gateway-20250102-030405-abcd-v2.1-partial.ogwp", "-v2.1-partial"),
        ("opus-gateway-20250102-030405-abcd-v1.21-upload.ogwp", "-v1.21-upload"),
        ("opus-gateway-20250102-030405-abcd.ogwp", ""),
        # No version, so it is not taken over from the name.
        ("opus-gateway-20250102-030405-abcd-v1.2.3.4.5.ogwp", ""),
        ("opus-gateway-20250102-030405-abcd-v12345.1.ogwp", ""),
    ],
)
def test_the_file_name_tells_the_firmware(tmp_path: Path, name: str, tail: str) -> None:
    """Also after it was downloaded and uploaded again."""
    files = BackupStore(tmp_path)
    backup_id = files.import_file(store.encrypt(b"{}", PASSWORD), name)
    assert backup_id.partition("-20")[2][18:].endswith(tail)
    (shown,) = files.describe_all()
    assert shown["firmware"] == (tail.split("-")[1][1:] if tail else None)
    assert shown["partial"] is ("-partial" in tail)
    assert shown["uploaded"] is ("-upload" in tail)


@pytest.mark.parametrize(
    ("info", "header", "expected"),
    [
        ({"systemInfo": {"version": f"{REAL}_2025-07-31T10:52:05Z"}}, None, "1.21.30"),
        ({"systemInfo": {"version": "3.0", "appVersion": "2.1.2"}}, None, "3.0"),
        ({"systemInfo": {"version": "test"}}, REAL, "1.21.30"),
        ({"systemInfo": {"version": 3}}, 5, None),
        (None, "../../1.2", "1.2"),
        (None, "1.2.3.4.5", None),
    ],
)
def test_the_firmware_is_a_plain_version_or_unknown(
    info: Any, header: Any, expected: str | None
) -> None:
    """It becomes part of a file name."""
    backup = {"system_info": info, "gateway_header": header}
    assert gateway_engine.firmware(backup) == expected


async def test_a_backup_shows_the_firmware_of_its_gateway(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    gateway.system_info = {"version": REAL, "appVersion": "2.15.1.0"}
    gateway.devices = [device_object(DEVICE, "D2-05-02")]
    entry = await setup_bridge(hass, gateway)
    jobs = BackupManager(hass)
    backup_id = await _backup(jobs, entry.entry_id)
    (listed,) = (await jobs.async_info())["backups"]
    assert jobs.gateways()[0]["firmware"] == "1.21.30"
    assert listed["id"].endswith("-v1.21.30") and listed["firmware"] == "1.21.30"
    shown = await jobs.async_gateway_show(backup_id, PASSWORD)
    assert shown["firmware"] == "1.21.30"
    # The check before writing back names it even if the file name does not.
    old = jobs.store.write("gateway", jobs.store.read(backup_id))
    assert "-v" not in old
    jobs.async_gateway_check(entry.entry_id, old, PASSWORD, [shown["devices"][0]["id"]])
    assert jobs._task is not None
    await jobs._task
    assert jobs.job is not None and jobs.job["result"]["firmware"] == "1.21.30"


async def test_devices_carry_their_name_and_area_from_home_assistant(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    """In the opened backup; the gateway itself is not among them, its ID is secret."""
    gateway.devices = [
        device_object(
            DEVICE,
            "D2-05-02",
            friendly_id="Rollo Süd",
            location="Bad",
            linkTables={"inbound": [{"deviceId": "FEF00001"}]},
        )
    ]
    entry_id = (await setup_bridge(hass, gateway)).entry_id
    manager = BackupManager(hass)
    backup_id = await _backup(manager, entry_id)
    registry = dr.async_get(hass)
    (device,) = (
        device
        for device in dr.async_entries_for_config_entry(registry, entry_id)
        if (DOMAIN, f"{gateway.eurid}_{DEVICE}") in device.identifiers
    )
    area = ar.async_get(hass).async_create("Dachbad")
    registry.async_update_device(device.id, name_by_user="Rollo oben", area_id=area.id)
    registry.async_get_or_create(
        config_entry_id=entry_id,
        identifiers={(DOMAIN, f"{gateway.eurid}_FEF00001")},
        name="Taster Tür",
    )
    places = async_places(hass, None)
    assert places == {
        DEVICE: ("Rollo oben", "Dachbad"),
        "FEF00001": ("Taster Tür", None),
    }
    shown = (await manager.async_gateway_show(backup_id, PASSWORD))["devices"][0]
    assert (shown["name"], shown["location"]) == ("Rollo Süd", "Bad")
    assert (shown["ha_name"], shown["ha_area"]) == ("Rollo oben", "Dachbad")
    assert shown["values"]["inbound"][0].startswith("Taster Tür, FEF00001")


async def test_the_gateway_of_the_backup_names_its_devices(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    """Another gateway may know the same device by another name."""
    gateway.devices = []
    own = await setup_bridge(hass, gateway)
    # Ignored, so it is only registered and not set up.
    other = ConfigEntry(
        version=1,
        minor_version=1,
        domain=DOMAIN,
        title="Other",
        data={},
        options={},
        source=SOURCE_IGNORE,
        unique_id="AABB0011",
        discovery_keys=MappingProxyType({}),
        subentries_data=None,
    )
    await hass.config_entries.async_add(other)
    registry = dr.async_get(hass)
    for entry, eurid, name in (
        (own, gateway.eurid, "Rollo Bad"),
        (other, "AABB0011", "Rollo Keller"),
    ):
        registry.async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={(DOMAIN, f"{eurid}_{DEVICE}")},
            name=name,
        )
    assert async_places(hass, own.entry_id)[DEVICE][0] == "Rollo Bad"
    assert async_places(hass, other.entry_id)[DEVICE][0] == "Rollo Keller"


@pytest.mark.parametrize("info_available", [True, False])
async def test_the_gateway_is_not_counted_as_a_device(
    hass: HomeAssistant, gateway: FakeGateway, info_available: bool
) -> None:
    """Some firmware lists the gateway itself, without a profile."""
    gateway.devices = [
        device_object(DEVICE, "D2-01-0E", friendly_id="Licht"),
        {"deviceId": gateway.eurid, "friendlyId": "Gateway", "operable": False},
    ]
    entry = await setup_bridge(hass, gateway)
    if not info_available:
        gateway.status["/system/info"] = 500
    manager = BackupManager(hass)
    manager.async_gateway_create(entry.entry_id, PASSWORD, radio=False)
    assert manager._task is not None
    await manager._task
    job = manager.job
    assert job is not None and job["state"] == "done", job
    lines = "\n".join(job["lines"])
    assert "Device list read: 1 devices." in lines
    assert "Devices: 1 (with name 1," in lines
    assert "Profiles: 1 x D2-01-0E\n" in lines
    shown = await manager.async_gateway_show(job["result"]["backup_id"], PASSWORD)
    assert [device["id"] for device in shown["devices"]] == [DEVICE]
    assert shown["summary"][1].startswith("Devices: 1 ")
    # The file still holds what the gateway delivered.
    data = manager.store.read(job["result"]["backup_id"])
    assert gateway.eurid.encode() in store.decrypt(data, PASSWORD)


async def test_an_id_does_not_count_as_a_name(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    """The integration uses it for a device without a name on the gateway."""
    gateway.devices = []
    entry = await setup_bridge(hass, gateway)
    dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, f"{gateway.eurid}_{DEVICE}")},
        name=DEVICE,
    )
    places = async_places(hass, entry.entry_id)
    assert places[DEVICE] == (None, None)
    backup = {
        "devices": [{"deviceId": DEVICE, "location": "Bad"}],
        "errors": [{"path": f"/devices/{DEVICE}/linkTables", "error": "502"}],
    }
    lines = gateway_engine.summary(backup, places)
    (line,) = (line for line in lines if line.endswith(": 502"))
    assert line.count(DEVICE) == 1 and "(Bad)" in line


async def test_a_backup_shows_the_version_of_home_assistant(
    admin: User,  # noqa: F811
    hass: HomeAssistant,
    gateway: FakeGateway,
) -> None:
    """The one it was made with, and the present one to compare with."""
    await setup_bridge(hass, gateway)
    jobs = BackupManager(hass)
    jobs.async_create(admin, everything=False)
    assert jobs._task is not None
    await jobs._task
    info = await jobs.async_info()
    (listed,) = info["backups"]
    assert listed["ha_version"] == info["ha_version"] == __version__

    content = json.loads(jobs.store.read(listed["id"]))
    for foreign in ({"a": 1}, 5, " ", None):
        data = json.dumps({**content, "ha_version": foreign}).encode()
        jobs.store.delete(jobs.store.describe_all()[0]["id"])
        jobs.store.import_file(data)
        assert jobs.store.describe_all()[0]["ha_version"] is None
