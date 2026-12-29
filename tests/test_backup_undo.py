"""The state before writing is saved first, and what was written can be undone."""

from __future__ import annotations

import errno
import json
from argparse import Namespace
from datetime import datetime, timedelta
from pathlib import Path
from types import MappingProxyType, SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.config_entries import SOURCE_IGNORE, ConfigEntry, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component

from custom_components.opus_greennet.config_backup import (
    gateway_restore,
    ha_engine,
    undo,
    undo_home,
)
from custom_components.opus_greennet.config_backup.client import InternalClient
from custom_components.opus_greennet.config_backup.manager import (
    BackupManager,
    JobError,
)
from custom_components.opus_greennet.config_backup.saved_device import Undo
from custom_components.opus_greennet.config_backup.store import (
    SAFETY,
    SAFETY_DAYS,
    BackupFileError,
    BackupStore,
    decrypt,
    keep_until,
    parse_gateway_backup,
    sealer,
)
from tests.fake_gateway import FakeGateway
from tests.test_backup_restore_home import _furnish, _Home, _settings, home
from tests.test_backup_restore_races import Checked, _check, _restore, checked
from tests.test_config_backup import (
    DEVICE,
    DEVICE_KEY,
    LINK,
    NEW_LINK,
    PASSWORD,
    _finish,
    _learned_again,
    _writes,
    admin,
)

__all__ = ["admin", "checked", "home"]

PATH = f"/devices/{DEVICE}"


def _ids(manager: BackupManager) -> list[str]:
    return [backup["id"] for backup in manager.store.describe_all()]


def _entry_id(manager: BackupManager) -> str:
    return str(manager.gateways()[0]["entry_id"])


async def _written(manager: BackupManager, check_id: str) -> str:
    """Write back and return the backup that was made before."""
    result = await _restore(manager, check_id)
    assert len(result["changes"]) == 3 and not result["errors"]
    assert manager.job is not None
    undo_id: str = manager.job["result"]["undo_id"]
    return undo_id


async def _check_undo(manager: BackupManager, undo_id: str) -> dict[str, Any]:
    manager.async_gateway_check(_entry_id(manager), undo_id, PASSWORD, [DEVICE])
    job = await _finish(manager)
    assert job["state"] == "done" and job["result"]["undo"] is True, job
    (plan,) = job["result"]["devices"]
    assert isinstance(plan, dict)
    return plan


async def _undo(manager: BackupManager) -> dict[str, Any]:
    assert manager.job is not None
    return await _restore(manager, manager.job["id"])


# -- the gateway ---------------------------------------------------------------


async def test_writing_back_can_be_undone_and_redone(
    gateway: FakeGateway, checked: Checked
) -> None:
    """Name, setting and links are as before; other links are never touched."""
    manager, _, check_id = checked
    gateway.devices[0]["location"] = "Hall"
    check_id = await _check(manager)
    before = json.loads(json.dumps(gateway.devices[0]))
    undo_id = await _written(manager, check_id)
    after = json.loads(json.dumps(gateway.devices[0]))
    assert before != after

    plan = await _check_undo(manager, undo_id)
    # The page does not write the room, but still names it.
    assert plan["title"] == "Neues Gerät" and plan["place"].startswith("Hall, ")
    assert plan["changes"] == [
        "Name: Rollo Süd → Neues Gerät",
        "Travel time: 25.5 → 12.0",
        "Button/sensor FEF00001 (F6-02-01, rocker A0AI): remove",
    ]
    assert not plan["manual"] and not plan["errors"]
    gateway.requests.clear()
    result = await _undo(manager)
    assert result["changes"] == plan["changes"] and not result["errors"]
    assert gateway.devices[0] == before
    # Everything exactly once, and the list of links is sent completely.
    assert [path for _, path in _writes(gateway)] == [
        PATH,
        f"{PATH}/configuration",
        f"{PATH}/linkTables",
    ]
    assert not (await _check_undo(manager, undo_id))["changes"]

    # An undo is saved as well, so it can be taken back itself.
    redo_id = next(i for i in _ids(manager) if SAFETY in i and i != undo_id)
    plan = await _check_undo(manager, redo_id)
    assert plan["changes"][2].endswith(": add")
    assert not (await _undo(manager))["errors"]
    assert gateway.devices[0] == after


async def test_the_last_link_is_left_to_the_user(
    gateway: FakeGateway, checked: Checked
) -> None:
    """An empty list is never written; the rest is undone all the same."""
    manager, _, _ = checked
    gateway.devices[0]["linkTables"]["inbound"] = []
    assert manager.job is not None
    check_id = manager.async_gateway_check(
        _entry_id(manager), manager.job["backup_id"], PASSWORD, [DEVICE]
    )
    await _finish(manager)
    undo_id = await _written(manager, check_id)
    plan = await _check_undo(manager, undo_id)
    assert not any("remove" in line for line in plan["changes"])
    (line,) = plan["manual"]
    assert line.startswith(
        "Button/sensor FEF00001 (F6-02-01, rocker A0AI): please remove it by hand"
    )
    linked = json.loads(json.dumps(gateway.devices[0]["linkTables"]))
    gateway.requests.clear()
    result = await _undo(manager)
    assert not result["errors"] and result["manual"] == [line]
    assert [path for _, path in _writes(gateway)] == [PATH, f"{PATH}/configuration"]
    assert gateway.devices[0]["linkTables"] == linked


async def test_an_empty_side_is_not_sent_along(
    gateway: FakeGateway, checked: Checked
) -> None:
    """The gateway keeps a list that is left out."""
    manager, _, _ = checked
    gateway.devices[0]["linkTables"]["outbound"] = []
    undo_id = await _written(manager, await _check(manager))
    await _check_undo(manager, undo_id)
    assert not (await _undo(manager))["errors"]
    bodies = [b for m, p, b in gateway.requests if m == "PUT" and "link" in p]
    assert len(bodies) == 2
    assert all(body["linkTables"].keys() == {"inbound"} for body in bodies)
    assert gateway.devices[0]["linkTables"]["outbound"] == []


async def test_the_state_is_saved_encrypted_before_the_first_write(
    gateway: FakeGateway, checked: Checked
) -> None:
    """It is on the disk when the first request leaves, without further reads."""
    manager, coordinator, check_id = checked
    gateway.devices[0]["remanCode"] = DEVICE_KEY
    seen: list[list[str]] = []

    async def look(method: str, path: str, body: Any) -> None:
        if method != "GET":
            seen.append([i for i in _ids(manager) if SAFETY in i])

    gateway.on_request = look
    undo_id = await _written(manager, check_id)
    assert seen == [[undo_id]] * 3
    data = manager.store.read(undo_id)
    assert b"Neues" not in data and b"FEF00002" not in data
    backup = parse_gateway_backup(data, PASSWORD)
    (device,) = backup["devices"]
    assert device["friendlyId"] == "Neues Gerät"
    assert backup["eurid"] == coordinator.eag_id
    assert backup["radio_reads"][DEVICE]["linkTables"]["linkTables"]["inbound"] == [
        NEW_LINK
    ]
    shown = await manager.async_gateway_show(undo_id, PASSWORD)
    assert shown["undo"] is True and [d["id"] for d in shown["devices"]] == [DEVICE]
    (info,) = [b for b in manager.store.describe_all() if b["id"] == undo_id]
    assert info["safety"] is True
    made = datetime.fromisoformat(info["stored_at"])
    assert datetime.fromisoformat(info["keep_until"]) - made == timedelta(days=30)


@pytest.mark.parametrize("failure", ["full", "too large", "read"])
async def test_nothing_is_written_to_the_gateway_without_a_backup(
    gateway: FakeGateway, checked: Checked, failure: str
) -> None:
    """A full disk, a refused file or one that reads differently stop it."""
    manager, _, check_id = checked
    mocks: dict[str, dict[str, Any]] = {
        "full": {"write": OSError(errno.ENOSPC, "No space left on device")},
        "too large": {"write": BackupFileError("too large")},
        "read": {"read": None},
    }
    (name, effect), *_ = mocks[failure].items()
    with patch.object(
        manager.store, name, side_effect=effect, return_value=b"something else"
    ):
        manager.async_gateway_restore(check_id)
        job = await _finish(manager)
    assert job["state"] == "failed"
    assert "could not be saved, so nothing was changed" in job["error"]
    assert _writes(gateway) == []


async def test_no_backup_is_left_if_nothing_was_sent(
    gateway: FakeGateway, checked: Checked
) -> None:
    """There is nothing to undo then."""
    manager, _, check_id = checked
    gateway.devices[0]["friendlyId"] = "Newer"
    result = await _restore(manager, check_id)
    assert result["errors"] and _writes(gateway) == []
    assert manager.job is not None and manager.job["result"]["undo_id"] is None
    assert not [i for i in _ids(manager) if SAFETY in i]


async def test_an_interrupted_writing_back_can_be_undone(
    gateway: FakeGateway, checked: Checked
) -> None:
    """Only the name has arrived; the undo takes back that and nothing else."""
    manager, _, check_id = checked

    async def power_off(method: str, path: str, body: Any) -> None:
        if method == "PUT":
            gateway.drop_connection.update({PATH, *(f"{PATH}/{p}" for p in parts)})

    parts = ("configuration", "linkTables")
    gateway.on_request = power_off
    assert (await _restore(manager, check_id))["errors"]
    assert manager.job is not None
    undo_id = manager.job["result"]["undo_id"]
    gateway.on_request = None
    gateway.drop_connection.clear()
    device = gateway.devices[0]
    device["configuration"] = _learned_again(gateway.eurid)["configuration"]
    device["linkTables"] = _learned_again(gateway.eurid)["linkTables"]
    plan = await _check_undo(manager, undo_id)
    assert plan["changes"] == ["Name: Rollo Süd → Neues Gerät"]


async def test_what_was_changed_since_is_named(
    gateway: FakeGateway, checked: Checked
) -> None:
    """The undo says what it overwrites and what it leaves to the user."""
    manager, _, check_id = checked
    undo_id = await _written(manager, check_id)
    device = gateway.devices[0]
    values = device["configuration"]["parameters"]
    values[0]["value"] = 30.0
    values[1]["value"] = "on"
    device["friendlyId"] = "Mine"
    own = {**NEW_LINK, "deviceId": "FEF00009"}
    changed = {**LINK, "parameters": [*LINK["parameters"], {"key": "x", "value": 1}]}
    device["linkTables"]["inbound"] = [NEW_LINK, changed, own]
    plan = await _check_undo(manager, undo_id)
    drift = " (not the value that was written back)"
    # In the table of the page it stands behind the value.
    assert {value["note"] for value in plan["values"]} == {drift.strip()}
    assert plan["changes"] == [
        f"Name: Mine → Neues Gerät{drift}",
        f"Travel time: 30.0 → 12.0{drift}",
    ]
    assert plan["manual"][0].startswith("Button/sensor FEF00001")
    assert "changed since it was added" in plan["manual"][0]
    assert plan["manual"][1].startswith("Routing is now on, before it was off.")
    assert not (await _undo(manager))["errors"]
    assert device["linkTables"]["inbound"] == [NEW_LINK, changed, own]


async def test_a_gateway_that_keeps_a_removed_link_is_named(
    gateway: FakeGateway, checked: Checked
) -> None:
    """Another firmware may only add links: that is said once, not hidden."""
    manager, _, check_id = checked
    undo_id = await _written(manager, check_id)
    await _check_undo(manager, undo_id)
    full = json.loads(json.dumps(gateway.devices[0]["linkTables"]))

    async def keep(method: str, path: str, body: Any) -> None:
        if method == "GET" and (("PUT", f"{PATH}/linkTables") in _writes(gateway)):
            gateway.devices[0]["linkTables"] = full

    gateway.requests.clear()
    gateway.on_request = keep
    result = await _undo(manager)
    assert result["errors"] == [
        "Not accepted: Button/sensor FEF00001 (F6-02-01, rocker A0AI): remove"
    ]
    assert len(result["changes"]) == 2


async def test_a_name_that_was_missing_is_left_to_the_user(
    gateway: FakeGateway, checked: Checked
) -> None:
    """The page never sends an empty name."""
    manager, _, _ = checked
    assert manager.job is not None
    source = manager.job["backup_id"]
    gateway.devices[0]["friendlyId"] = ""
    check_id = manager.async_gateway_check(
        _entry_id(manager), source, PASSWORD, [DEVICE]
    )
    await _finish(manager)
    undo_id = await _written(manager, check_id)
    plan = await _check_undo(manager, undo_id)
    assert not any(line.startswith("Name") for line in plan["changes"])
    assert "had no name before" in plan["manual"][0]


async def test_open_links_are_not_part_of_an_undo(
    gateway: FakeGateway, checked: Checked
) -> None:
    """What could not be read was not written, so nothing is to be undone."""
    manager, _, _ = checked
    assert manager.job is not None
    source = manager.job["backup_id"]
    gateway.status[f"{PATH}/linkTables"] = 504
    check_id = manager.async_gateway_check(
        _entry_id(manager), source, PASSWORD, [DEVICE]
    )
    await _finish(manager)
    assert len((await _restore(manager, check_id))["changes"]) == 2
    undo_id = manager.job["result"]["undo_id"]
    gateway.status.clear()
    plan = await _check_undo(manager, undo_id)
    assert len(plan["changes"]) == 2 and not plan["open"]


def test_a_damaged_undo_block_does_nothing() -> None:
    """Anything but the expected form is left out."""
    device = {"deviceId": DEVICE, "eeps": [{"eep": "D2-05-02"}]}
    backup: dict[str, Any] = {"devices": [device], "undo": {"devices": {DEVICE: []}}}
    assert undo.undo_devices(backup) == {}
    backup["undo"] = {
        "labels": {"A": 1, "B": "Button"},
        "devices": {
            DEVICE: {
                "name": 5,
                "parameters": [],
                "links": {"inbound": {"added": [1, {}, {"deviceId": 2}]}},
            }
        },
    }
    assert undo.labels(backup) == {"B": "Button"}
    found = undo.undo_devices(backup)[DEVICE]
    assert not found.parameters and found.undo is not None
    assert not any(found.links.values()) and not any(found.undo.remove.values())
    assert not undo.is_undo({"undo": None})
    # The name has to say it too: a file that was renamed is a normal backup.
    assert undo.is_undo(backup, "gateway-20260101-120000-abcd-before-upload")
    assert not undo.is_undo(backup, "gateway-20260101-120000-abcd")


def test_one_of_two_equal_links_is_removed() -> None:
    """The other one was there before."""
    remove = gateway_restore.remove_links
    left, changes, manual = remove([LINK, LINK], [LINK], [LINK])
    assert left == [LINK] and len(changes) == 1 and not manual
    # Done, so checking again offers nothing.
    assert remove([LINK], [LINK], [LINK]) == ([LINK], {}, {})
    # Linked once more by hand: which one the page has added cannot be told.
    left, changes, manual = remove([LINK, LINK], [LINK])
    assert left == [LINK, LINK] and not changes and len(manual) == 1


def test_a_value_rounded_by_the_device_counts_as_set_back() -> None:
    """The device keeps 12.0 when 12.04 is sent and its step is 0.1."""
    plan = gateway_restore.DevicePlan(DEVICE, "Lamp")
    plan.present = {"name": ("Name", "Lamp"), "parameter time": ("Time", 12.0)}
    plan.steps["time"] = 0.1
    took = Undo("Lamp", "Hall", None, {"time": 25.5}, {"time": 12.04}, {}, {})
    gateway_restore._note_undo(plan, took)
    assert not plan.manual
    plan.present["parameter time"] = ("Time", 12.2)
    gateway_restore._note_undo(plan, took)
    assert plan.manual.keys() == {"parameter time"}


# -- files ---------------------------------------------------------------------


def test_only_backups_before_writing_have_a_time_to_keep() -> None:
    """Tidying up can ask for it without opening the file."""
    assert keep_until("gateway-20260101-120000-abcd-v1.21.30") is None
    for backup_id in (
        "gateway-20260101-120000-abcd-v1.21.30-before",
        "ha-20260101-120000-abcd-before",
    ):
        made = datetime(2026, 1, 1, 12)
        assert keep_until(backup_id) == made + timedelta(days=SAFETY_DAYS)


def test_the_mark_survives_downloading_and_uploading(tmp_path: Path) -> None:
    """A gateway backup tells it by its name, one of Home Assistant by itself."""
    files = BackupStore(tmp_path)
    data = sealer(PASSWORD)(b"{}")
    name = "opus-gateway-20260101-120000-abcd-v1.21.30-before.ogwp"
    # Always marked as uploaded, so that the page can say where it comes from.
    assert files.import_file(data, name).endswith("-v1.21.30-before-upload")
    for other in ("", "-before-update", "-old-before"):
        assert SAFETY not in files.import_file(data, name.replace("-before", other))
    assert SAFETY in files.import_file(data, name.replace(".ogwp", " (1).ogwp"))


def test_a_sealer_uses_no_nonce_twice() -> None:
    """The same content looks different each time and opens with the password."""
    seal = sealer(PASSWORD)
    one, two = seal(b"state"), seal(b"state")
    assert one != two
    assert decrypt(one, PASSWORD) == decrypt(two, PASSWORD) == b"state"


def test_replacing_needs_an_existing_backup(tmp_path: Path) -> None:
    """A backup that the user deleted meanwhile does not come back."""
    files = BackupStore(tmp_path)
    backup_id = files.write("ha", b"1", mark=SAFETY)
    files.replace(backup_id, b"2")
    assert files.read(backup_id) == b"2"
    # What a power cut has left of an earlier attempt is not in the way.
    files.path(backup_id).with_suffix(".part").write_bytes(b"half")
    files.replace(backup_id, b"3")
    assert files.read(backup_id) == b"3"
    assert [path.name for path in tmp_path.iterdir()] == [files.path(backup_id).name]
    files.delete(backup_id)
    with pytest.raises(BackupFileError):
        files.replace(backup_id, b"3")


# -- Home Assistant ------------------------------------------------------------


async def _automation(home: _Home, key: str, alias: str) -> None:  # noqa: F811
    await home.rest(
        "POST",
        f"automation/config/{key}",
        {
            "alias": alias,
            "triggers": [{"trigger": "event", "event_type": alias}],
            "conditions": [],
            "actions": [
                {
                    "action": "switch.turn_off",
                    "target": {"entity_id": home.switch.entity_id},
                }
            ],
            "mode": "single",
        },
    )


async def _alias(home: _Home, key: str) -> str:  # noqa: F811
    alias: str = (await home.rest("GET", f"automation/config/{key}"))["alias"]
    return alias


async def _prepared(home: _Home) -> str:  # noqa: F811
    """Back up two automations, change one, delete the other, rename the switch."""
    await _automation(home, "1", "Saved")
    await _automation(home, "2", "Deleted")
    backup_id = await home.backup()
    await _automation(home, "1", "Newer")
    await home.rest("DELETE", "automation/config/2")
    await _automation(home, "3", "Own")
    area = ar.async_get(home.hass).async_create("Hall")
    er.async_get(home.hass).async_update_entity(
        home.switch.entity_id, name="Newer name", area_id=area.id
    )
    return backup_id


async def test_a_restore_of_home_assistant_can_be_undone(home: _Home) -> None:  # noqa: F811
    """What was changed is set back, what was created is named, the rest stays."""
    backup_id = await _prepared(home)
    result = await home.restore(backup_id, overwrite=True)
    assert await _alias(home, "1") == "Saved" and home.switch.name is None
    undo_id = result["undo_id"]
    content = json.loads(home.manager.store.read(undo_id))
    # Only what the restore has changed, not everything there is.
    assert [c["key"] for c in content["configs"]] == ["1"]
    assert content["safety"]["created"] == ["configs automation|2"]

    # Edited after the restore: an undo has no business with it.
    await _automation(home, "3", "Own, edited")
    undone = await home.restore(undo_id, overwrite=True)
    assert await _alias(home, "1") == "Newer"
    assert home.switch.name == "Newer name" and home.switch.area_id is not None
    assert await _alias(home, "3") == "Own, edited"
    assert await _alias(home, "2") == "Deleted"
    assert undone["stays"] == ["Deleted"] and undone["whole"] is False
    assert SAFETY in undone["undo_id"]

    await home.rest("DELETE", "automation/config/2")
    home.manager.async_restore(home.user, undo_id, apply=False, overwrite=True)
    job = await _finish(home.manager)
    assert job["result"]["counts"] == {} and job["result"]["stays"] == []


async def test_a_restore_after_a_new_gateway_can_be_undone(home: _Home) -> None:  # noqa: F811
    """Repaired references and moved names go back, nothing new is deleted."""
    er.async_get(home.hass).async_update_entity(
        home.switch.entity_id, new_entity_id="switch.table", name="Table"
    )
    await _furnish(home)
    await _settings(home)
    backup_id = await home.backup()
    await home.rest("DELETE", "scene/config/1700")
    await home.swap_gateway()
    broken = await home.rest("GET", "automation/config/1701")
    fresh = home.switch
    undo_id = (await home.restore(backup_id, overwrite=False))["undo_id"]
    assert home.switch.entity_id == "switch.table"
    assert await home.rest("GET", "automation/config/1701") != broken

    undone = await home.restore(undo_id, overwrite=True)
    assert undone["stays"] == ["Dark"]
    assert await home.rest("GET", "automation/config/1701") == broken
    now = home.switch
    assert (now.entity_id, now.name) == (fresh.entity_id, fresh.name)


async def test_travel_times_of_blinds_come_back_and_can_be_undone(home: _Home) -> None:  # noqa: F811
    """Home Assistant keeps them in the entry, which is new after a new gateway."""
    manager, key = home.hass.config_entries, "cover_travel_times"

    def times() -> Any:
        (entry,) = manager.async_entries("opus_greennet")
        assert entry.state is ConfigEntryState.LOADED
        return entry.options.get(key)

    (entry,) = manager.async_entries("opus_greennet")
    saved = {DEVICE: {"0": 21.5}}
    manager.async_update_entry(entry, options={**entry.options, key: saved})
    backup_id = await home.backup()
    await home.swap_gateway()
    assert times() is None
    assert await home.differences(backup_id)
    undo_id = (await home.restore(backup_id, overwrite=False))["undo_id"]
    assert times() == saved
    assert not await home.differences(backup_id)
    await home.restore(undo_id, overwrite=True)
    assert times() is None


def test_a_gateway_that_went_away_meanwhile_has_no_changed_travel_times() -> None:
    """Whoever deleted it: the restore has not changed them."""
    assert undo_home._changed_times({"travel_times": {DEVICE: {"0": 5}}}, None) == {}


async def test_an_undo_keeps_travel_times_that_were_set_later(home: _Home) -> None:  # noqa: F811
    """Also after the gateway was added again, which gives it another entry."""
    manager, key = home.hass.config_entries, "cover_travel_times"

    def store(times: dict[str, Any]) -> None:
        (entry,) = manager.async_entries("opus_greennet")
        manager.async_update_entry(entry, options={**entry.options, key: times})

    def times() -> Any:
        (entry,) = manager.async_entries("opus_greennet")
        return entry.options.get(key)

    new, later = "0000AA07", "0000AA08"
    store({DEVICE: {"0": 21.5}, new: {"0": 5}})
    backup_id = await home.backup()
    # The second channel is not in the backup, so it stays as it is.
    store({DEVICE: {"0": 30, "1": 40}})
    undo_id = (await home.restore(backup_id, overwrite=True))["undo_id"]
    assert times() == {DEVICE: {"0": 21.5, "1": 40}, new: {"0": 5}}
    store({DEVICE: {"0": 21.5, "1": 41}, new: {"0": 5, "1": 6}, later: {"0": 7}})
    await home.restore(undo_id, overwrite=True)
    assert times() == {DEVICE: {"0": 30, "1": 41}, new: {"1": 6}, later: {"0": 7}}
    store({DEVICE: {"0": 30}})

    undo_id = (await home.restore(backup_id, overwrite=True))["undo_id"]
    await home.swap_gateway()
    store({later: {"0": 8}})
    await home.restore(undo_id, overwrite=True)
    assert times() == {DEVICE: {"0": 30}, later: {"0": 8}}


async def test_travel_times_are_only_kept_for_a_gateway(home: _Home) -> None:  # noqa: F811
    """Not for an entry that is gone or that belongs to something else."""
    other = ConfigEntry(
        version=1,
        minor_version=1,
        domain="demo",
        title="Other",
        data={},
        options={},
        source=SOURCE_IGNORE,
        unique_id="other",
        discovery_keys=MappingProxyType({}),
        subentries_data=None,
    )
    await home.hass.config_entries.async_add(other)
    for entry_id in ("gone", other.entry_id):
        read = await home._call(lambda e=entry_id: home.client.gateway_travel_times(e))
        write = await home._call(
            lambda e=entry_id: home.client.set_gateway_travel_times(e, {})
        )
        assert (read, write) == (None, False)


async def test_an_undo_sets_back_only_what_the_restore_changed(home: _Home) -> None:  # noqa: F811
    """Not what was edited or deleted later, but also names of automations."""
    areas, entities = ar.async_get(home.hass), er.async_get(home.hass)
    office, hall = areas.async_create("Office"), areas.async_create("Hall")
    await _automation(home, "1", "Evening")
    backup_id = await home.backup()
    entity_id = entities.async_get_entity_id("automation", "automation", "1")
    assert entity_id is not None
    entities.async_update_entity(entity_id, name="Mine", icon="mdi:sofa")
    undo_id = (await home.restore(backup_id, overwrite=True))["undo_id"]
    entry = entities.async_get(entity_id)
    assert entry is not None and entry.name is None

    areas.async_update(office.id, name="Studio")
    areas.async_delete(hall.id)
    entities.async_update_entity(home.switch.entity_id, name="Later")
    (gateway_entry,) = home.hass.config_entries.async_entries("opus_greennet")
    home.hass.config_entries.async_update_entry(gateway_entry, title="Cellar")
    undone = await home.restore(undo_id, overwrite=True)
    assert undone["counts"] == {"Entities adjusted": 1} and not undone["manual"]
    entry = entities.async_get(entity_id)
    assert entry is not None and (entry.name, entry.icon) == ("Mine", "mdi:sofa")
    assert {area.name for area in areas.async_list_areas()} == {"Studio"}
    assert home.switch.name == "Later" and gateway_entry.title == "Cellar"


async def test_an_area_that_is_needed_comes_back(home: _Home) -> None:  # noqa: F811
    """The area from before was deleted since, so an undo creates it again."""
    areas, entities = ar.async_get(home.hass), er.async_get(home.hass)
    backup_id = await home.backup()
    hall = areas.async_create("Hall")
    entities.async_update_entity(home.switch.entity_id, name="Newer", area_id=hall.id)
    undo_id = (await home.restore(backup_id, overwrite=True))["undo_id"]
    assert home.switch.area_id is None
    areas.async_delete(hall.id)
    await home.restore(undo_id, overwrite=True)
    assert home.switch.area_id is not None
    (area,) = areas.async_list_areas()
    assert (area.id, area.name) == (home.switch.area_id, "Hall")


def _two_gateways() -> dict[str, Any]:
    names = {"a": "Cellar", "b": "Attic"}
    return {
        "gateways": [
            {"entry_id": key, "title": f"Opus GreenNet ({key * 4})", "prefix": key * 8}
            for key in names
        ],
        "areas": [],
        "devices": [
            {"id": f"d{key}", "keys": ["<gateway>"], "name": name, "disabled_by": None}
            for key, name in names.items()
        ],
        "entities": [
            {
                "id": f"{key}{number}",
                "entity_id": f"sensor.{key}{number}",
                "key": f"sensor|{number}",
                "device_id": f"d{key}",
                "config_entry_id": key,
                "disabled_by": "integration",
                "hidden_by": "integration",
            }
            for key in names
            for number in (1, 2)
        ],
    }


def test_devices_of_two_gateways_are_told_apart() -> None:
    """Which one they belong to stays known, though nothing of them was changed."""
    state = undo_home.mark(_two_gateways(), "x")
    kept = undo_home.narrow(state, _two_gateways())
    assert ha_engine.device_owners(kept) == {"da": "a", "db": "b"}
    assert len(kept["entities"]) == 2 and not kept["safety"]["changed"]


def test_what_home_assistant_cannot_set_back_is_named() -> None:
    """What the integration had switched off, and the title it had generated."""
    after = _two_gateways()
    after["gateways"][0]["title"] = "Cellar"
    after["entities"][0] |= {"disabled_by": None, "hidden_by": None}
    kept = undo_home.narrow(undo_home.mark(_two_gateways(), "x"), after)
    lines = undo_home.by_hand(kept, after)
    assert len(lines) == 3 and "(aaaa)" in lines[0] and "sensor.a1" in lines[1]
    assert not undo_home.by_hand(kept, _two_gateways())


def test_options_that_were_not_read_are_named() -> None:
    """An undo has nothing to set them back to, whatever ID the entry has now."""
    lost = {"error": "HTTP 500"}
    helper = {"domain": "group", "title": "All", "entity_ids": [], "options": {}}
    before = _two_gateways()
    before["gateways"][0] |= {"entry_id": "new", "options": lost}
    before["entry_helpers"] = [
        {**helper, "entry_id": "h1", "options": lost},
        {**helper, "entry_id": "h2", "title": "Other", "options": lost},
    ]
    saved = _two_gateways() | {"entry_helpers": [helper]}
    first, second = undo_home.options_lost(before, saved)
    assert "(aaaa)" in first and "'All'" in second
    # A helper without an ID is told apart by domain and title.
    assert undo_home.leave_out(saved, [])[0] == saved
    assert not undo_home.narrow(undo_home.mark(saved, "x"), saved)["safety"]["changed"]


def test_only_what_is_named_comes_back() -> None:
    """A deleted label does not return because a device class has its name."""
    label = {"label_id": "battery", "name": "Battery"}
    area = {"area_id": "hall", "name": "Hall", "floor_id": "up"}
    before = _two_gateways()
    before |= {"labels": [label], "areas": [area]}
    before["floors"] = [{"floor_id": "up", "name": "Up"}]
    before["categories"] = {"sensor": [{"category_id": "c1", "name": "Mine"}]}
    before["entities"][0]["original_device_class"] = "battery"
    after = _two_gateways()
    after["entities"][0]["name"] = "Restored"
    places = {key: before[key] for key in ("labels", "areas", "floors", "categories")}
    # All of them were deleted after the restore.
    kept = undo_home.narrow(undo_home.mark(before, "x"), after | places)
    ready = undo_home.prepare(kept, after)
    assert not ready["labels"] and not ready["areas"] and not ready["floors"]
    assert ready["categories"] == {"sensor": []}

    before["entities"][0] |= {
        "labels": ["battery"],
        "area_id": "hall",
        "categories": {"sensor": "c1"},
    }
    kept = undo_home.narrow(undo_home.mark(before, "x"), after | places)
    ready = undo_home.prepare(kept, after)
    assert ready["labels"] == [label] and ready["areas"] == [area]
    assert ready["floors"] == before["floors"]
    assert ready["categories"] == before["categories"]


def test_places_are_found_where_the_engine_looks_for_them() -> None:
    """Also in the inputs of a blueprint and in the settings of a dashboard."""
    items = [
        {
            "config": {
                "use_blueprint": {
                    "path": "x",
                    "input": {"room": ["kitchen"], "wait": 120, "on": True, "no": None},
                }
            }
        },
        {"labels": True, "area_id": 1.5},
        {"config": {"actions": [{"data": {"cleaning_area_id": "bath"}}]}},
        {
            "config": {
                "areas_display": {"hidden": ["attic"]},
                "areas_options": {"hall": {}},
            }
        },
        {"config": {"floors_display": {"order": ["up"]}, "label_id": ["mine"]}},
        {"original_device_class": "battery", "name": "cellar"},
    ]
    found = undo_home._references(items)
    assert found["areas"] == {"x", "kitchen", "bath", "attic", "hall"}
    assert found["floors"] == {"x", "kitchen", "up"}
    assert found["labels"] == {"x", "kitchen", "mine"}


def test_an_answer_that_failed_once_is_told_from_a_change() -> None:
    """Options and address of an entry are asked from it, which can fail."""
    before = _two_gateways()
    before["gateways"][0] |= {"host": "gateway.example", "port": 8080, "options": {}}
    helper = {"entry_id": "h", "domain": "group", "title": "All", "entity_ids": []}
    before["entry_helpers"] = [{**helper, "options": {"values": {"all": True}}}]
    after = _two_gateways()
    after["gateways"][0]["options"] = {"error": "HTTP 500"}
    after["entry_helpers"] = [{**helper, "options": {"error": "HTTP 500"}}]
    state = undo_home.mark(before, "x")
    assert undo_home.unanswered(state, after) == ["Opus GreenNet (aaaa)", "All"]
    # What is stored was read without the form, so it tells.
    before["entry_helpers"][0]["options"]["stored"] = {"all": True}
    after["gateways"][0]["options"] = {}
    for stored, changed in ((True, []), (False, ["entry_helpers h"])):
        after["entry_helpers"][0]["options"] = {
            "error": "HTTP 500",
            "stored": {"all": stored},
        }
        assert not undo_home.unanswered(state, after)
        assert undo_home.narrow(state, after)["safety"]["changed"] == changed
    after["entry_helpers"][0]["options"] = {"values": {"all": False}}
    after["gateways"][0] |= {"host": "other.example", "port": 8080}
    changed = undo_home.narrow(state, after)["safety"]["changed"]
    assert changed == ["entry_helpers h", "gateways a"]
    # One that is gone is a change in any case.
    assert undo_home.narrow(state, _two_gateways())["safety"]["changed"] == [
        "entry_helpers h",
    ]


async def test_the_engine_leaves_alone_what_was_not_saved() -> None:
    """Neither a dashboard nor an automation is repaired then."""
    failed = {"dashboards", "configs automation|1"}
    args = Namespace(apply=True, overwrite=False, failed=failed)
    backup = _two_gateways() | {"integration": "x"}
    restorer = ha_engine.Restorer(cast(Any, None), backup, args)
    restorer.maps.hex_ids["old"] = "new"
    entity = {"platform": "automation", "entity_id": "automation.a", "unique_id": "1"}
    restorer.snap = cast(Any, SimpleNamespace(entities=[entity]))
    # No client: nothing is even read.
    await restorer.repair_dashboards({"mine": {"title": "Mine"}}, set())
    await restorer.repair_references(set())
    assert len(restorer.report.errors) == 3 and not restorer.report.counts


async def test_the_state_before_needs_a_gateway(home: _Home) -> None:  # noqa: F811
    """Without one there is nothing that could be saved."""
    client = InternalClient(home.hass, home.user)
    with (
        patch.object(ha_engine, "build_backup", AsyncMock(return_value=None)),
        pytest.raises(JobError),
    ):
        await home.manager._async_home(client)


def test_what_was_not_saved_is_not_repaired() -> None:
    """Neither a blueprint of a kind whose list could not be read."""
    failed = {"dashboards", "blueprints automation", "configs script|1"}
    args = Namespace(apply=False, overwrite=False, failed=failed)
    restorer = ha_engine.Restorer(
        cast(Any, None), _two_gateways() | {"integration": "x"}, args
    )
    assert restorer.left_alone("dashboards lovelace", "Dashboard")
    assert restorer.left_alone("configs script|1", "script.one")
    assert not restorer.left_alone("configs script|12", "script.other")
    assert len(restorer.report.errors) == 2
    blueprint = {"domain": "automation", "path": "demo/off.yaml"}
    saved = {"blueprints": [blueprint, {**blueprint, "domain": "script"}]}
    kept, names = undo_home.leave_out(saved, failed)
    assert names == ["Blueprint automation/demo/off.yaml"]
    assert kept["blueprints"] == [{**blueprint, "domain": "script"}]


async def test_an_incomplete_look_afterwards_keeps_the_whole_state(home: _Home) -> None:  # noqa: F811
    """What could not be read after the restore would count as changed by it."""
    backup_id = await _prepared(home)
    manager = home.manager
    real = manager._async_home
    calls = 0

    async def read(client: Any, failed: set[str] | None = None) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        if failed is not None:
            failed.add("dashboards broken")
            if calls == 2:
                failed.add("storage_helpers input_number")
        return await real(client, failed)

    with patch.object(manager, "_async_home", read):
        undo_id = (await home.restore(backup_id, overwrite=True))["undo_id"]
    assert undo_home.is_whole(json.loads(manager.store.read(undo_id)))

    # The same if an entry does not tell its options any more.
    await _automation(home, "1", "Newer")
    with patch.object(undo_home, "unanswered", return_value=["All"]):
        undo_id = (await home.restore(backup_id, overwrite=True))["undo_id"]
    assert undo_home.is_whole(json.loads(manager.store.read(undo_id)))

    # What could not be read before either does not count: it is always so.
    async def always(client: Any, failed: set[str] | None = None) -> dict[str, Any]:
        if failed is not None:
            failed.add("dashboards broken")
        return await real(client, failed)

    await _automation(home, "1", "Newer again")
    with patch.object(manager, "_async_home", always):
        undo_id = (await home.restore(backup_id, overwrite=True))["undo_id"]
    assert not undo_home.is_whole(json.loads(manager.store.read(undo_id)))


async def test_a_writing_back_that_breaks_off_leaves_only_what_was_sent(
    gateway: FakeGateway, checked: Checked
) -> None:
    """Here nothing was sent, so no backup is left that could undo anything."""
    manager, _, check_id = checked
    with patch.object(manager, "_async_restore_device", side_effect=RuntimeError):
        manager.async_gateway_restore(check_id)
        job = await _finish(manager)
    assert job["state"] == "failed" and not _writes(gateway)
    assert not any(SAFETY in backup_id for backup_id in _ids(manager))


@pytest.mark.parametrize("always", [True, False])
async def test_what_cannot_be_saved_is_not_overwritten(
    home: _Home,  # noqa: F811
    always: bool,
) -> None:
    """If only the state before lacks it, the check no longer holds either."""
    assert await async_setup_component(home.hass, "input_number", {})
    await home.ws("input_number/create", name="Level", min=0, max=10)
    await _automation(home, "1", "Saved")
    manager = home.manager
    manager.async_create(home.user, everything=True)
    backup_id = (await _finish(manager))["result"]["backup_id"]
    await home.ws(
        "input_number/update", input_number_id="level", name="New", max=20, min=0
    )
    await _automation(home, "1", "Newer")
    real = InternalClient.ws
    broken = always

    async def ws(self: InternalClient, command: str, **fields: Any) -> Any:
        lists = ("input_number/list", "blueprint/list" if always else "")
        if broken and command in lists:
            raise ha_engine.HAError("timeout")
        return await real(self, command, **fields)

    with patch.object(InternalClient, "ws", ws):
        check_id = manager.async_restore(
            home.user, backup_id, apply=False, overwrite=True
        )
        await _finish(manager)
        broken = True
        manager.async_restore(
            home.user, backup_id, apply=True, overwrite=True, check_id=check_id
        )
        job = await _finish(manager)
    (level,) = await home.ws("input_number/list")
    assert level["name"] == "New"
    if not always:
        assert "has changed since the check" in job["error"]
        assert await _alias(home, "1") == "Newer"
        return
    assert job["state"] == "done", (job["error"], job["lines"][-6:])
    # The check took the blueprints for missing, as it could not list them.
    assert job["result"]["errors"] == [
        f"{name} cannot be read and was left alone."
        for name in (
            "Level",
            "Blueprint automation/demo/off.yaml",
            "Blueprint script/homeassistant/confirmable_notification.yaml",
        )
    ]
    assert await _alias(home, "1") == "Saved"
    # It was there before, so it is not taken for something new.
    undone = await home.restore(job["result"]["undo_id"], overwrite=True)
    assert undone["stays"] == [] and await _alias(home, "1") == "Newer"


async def test_an_interrupted_restore_can_be_undone(home: _Home) -> None:  # noqa: F811
    """Without knowing what was changed, the whole state before is kept."""
    backup_id = await _prepared(home)
    with patch.object(
        undo_home, "narrow", side_effect=OSError(errno.ENOSPC, "No space left")
    ):
        undo_id = (await home.restore(backup_id, overwrite=True))["undo_id"]
    content = json.loads(home.manager.store.read(undo_id))
    assert {c["key"] for c in content["configs"]} == {"1", "3"}
    undone = await home.restore(undo_id, overwrite=True)
    assert undone["whole"] is True and undone["stays"] == ["Deleted"]
    assert await _alias(home, "1") == "Newer"


@pytest.mark.parametrize("failure", ["read", "write"])
async def test_nothing_is_restored_without_a_backup(home: _Home, failure: str) -> None:  # noqa: F811
    """Neither if the present state cannot be read nor if it cannot be stored."""
    backup_id = await _prepared(home)
    manager = home.manager
    check_id = manager.async_restore(home.user, backup_id, apply=False, overwrite=True)
    await _finish(manager)
    broken = (
        patch.object(ha_engine, "build_backup", side_effect=ha_engine.HAError("no"))
        if failure == "read"
        else patch.object(manager.store, "write", side_effect=OSError("full"))
    )
    with broken:
        manager.async_restore(
            home.user, backup_id, apply=True, overwrite=True, check_id=check_id
        )
        job = await _finish(manager)
    assert job["state"] == "failed" and "nothing was changed" in job["error"]
    assert await _alias(home, "1") == "Newer" and home.switch.name == "Newer name"
    assert _ids(manager) == [backup_id]


async def test_a_stale_check_leaves_no_backup(home: _Home) -> None:  # noqa: F811
    """If Home Assistant has changed since the check, there is nothing to undo."""
    backup_id = await _prepared(home)
    manager = home.manager
    check_id = manager.async_restore(home.user, backup_id, apply=False, overwrite=True)
    await _finish(manager)
    await _automation(home, "1", "Even newer")
    manager.async_restore(
        home.user, backup_id, apply=True, overwrite=True, check_id=check_id
    )
    assert "has changed since the check" in (await _finish(manager))["error"]
    assert _ids(manager) == [backup_id]


async def test_a_check_and_its_key_are_forgotten_in_time(
    hass: HomeAssistant, checked: Checked
) -> None:
    """The key from the password does not stay until the next check or restart."""
    manager, _, check_id = checked
    timer = manager._forget_check
    assert manager._gateway_check is not None and timer is not None
    assert 890 < timer.when() - hass.loop.time() <= 900
    timer._run()
    assert manager._gateway_check is None and manager._forget_check is None
    with pytest.raises(JobError):
        manager.async_gateway_restore(check_id)


async def test_an_uploaded_file_removes_links_only_under_its_own_name(
    gateway: FakeGateway, checked: Checked
) -> None:
    """Renamed, it is a backup like any other, which never takes a link away."""
    manager, _, check_id = checked
    data = manager.store.read(await _written(manager, check_id))
    name = "opus-gateway-20260101-120000-abcd-v1.21.30{}.ogwp"
    for mark, removes in (("", False), ("-before", True)):
        backup_id = manager.store.import_file(data, name.format(mark))
        manager.async_gateway_check(_entry_id(manager), backup_id, PASSWORD, [DEVICE])
        result = (await _finish(manager))["result"]
        assert result["undo"] is removes
        changes = result["devices"][0]["changes"]
        assert len(changes) == 2 + removes
        assert any(line.endswith(": remove") for line in changes) is removes
        (listed,) = (b for b in manager.store.describe_all() if b["id"] == backup_id)
        # The page warns about one that is both.
        assert (listed["safety"], listed["uploaded"]) == (removes, removes)


async def test_an_undo_needs_its_own_check(
    hass: HomeAssistant, gateway: FakeGateway, checked: Checked
) -> None:
    """Like every other writing."""
    manager, _, check_id = checked
    undo_id = await _written(manager, check_id)
    with pytest.raises(JobError):
        manager.async_gateway_restore(check_id)
    await _check_undo(manager, undo_id)
    assert manager.job is not None
    undo_check = manager.job["id"]
    await manager.async_delete(undo_id)
    assert manager.job is None
    with pytest.raises(JobError):
        manager.async_gateway_restore(undo_check)


def test_a_downloaded_backup_of_home_assistant_keeps_its_mark(tmp_path: Path) -> None:
    """The file itself says that it was made before a restore."""
    backup = {
        "format": ha_engine.FORMAT_NAME,
        "format_version": ha_engine.FORMAT_VERSION,
        "integration": ha_engine.DEFAULT_INTEGRATION,
        "gateways": [],
        "areas": [],
        "devices": [],
        "entities": [],
        "safety": {"source": "x", "present": 1},
    }
    files = BackupStore(tmp_path)
    backup_id = files.import_file(json.dumps(backup).encode(), "renamed.json")
    assert backup_id.endswith("-before-upload")
    # A damaged list of what was there names everything rather than nothing.
    now = {
        "areas": [{"area_id": "a", "name": "Hall"}],
        "categories": {"script": [{"category_id": "c", "name": "Lights"}]},
    }
    assert undo_home.stays(backup, now) == ["Hall", "Lights"]


async def test_an_undo_leaves_out_what_was_not_written(
    gateway: FakeGateway, checked: Checked
) -> None:
    """A device that was left alone, or a part that was not sent, is not undone."""
    manager, _, _ = checked
    other = "05000099"
    assert manager.job is not None
    backup = parse_gateway_backup(
        manager.store.read(manager.job["backup_id"]), PASSWORD
    )
    second = json.loads(json.dumps(backup["devices"][0]).replace(DEVICE, other))
    backup["devices"].append(second)
    backup["radio_reads"][other] = backup["radio_reads"][DEVICE]
    source = manager.store.write(
        "gateway", sealer(PASSWORD)(json.dumps(backup).encode())
    )
    present = json.loads(json.dumps(gateway.devices[0]).replace(DEVICE, other))
    gateway.devices.append(present)
    gateway.responses[f"/devices/{other}/parameters"] = gateway.responses[
        f"{PATH}/parameters"
    ]
    check_id = manager.async_gateway_check(
        _entry_id(manager), source, PASSWORD, [DEVICE, other]
    )
    await _finish(manager)
    # Renamed by the user after the check, so nothing is written to it.
    present["friendlyId"] = "Mine"
    added = {**NEW_LINK, "deviceId": "FEF00009"}

    async def link(method: str, path: str, body: Any) -> None:
        if method == "PUT" and path == f"{PATH}/configuration":
            gateway.devices[0]["linkTables"]["inbound"].append(added)

    gateway.on_request = link
    manager.async_gateway_restore(check_id)
    result = (await _finish(manager))["result"]
    gateway.on_request = None
    assert "Changed since the check." in result["devices"][1]["errors"]
    backup = parse_gateway_backup(manager.store.read(result["undo_id"]), PASSWORD)
    assert [device["deviceId"] for device in backup["devices"]] == [DEVICE]
    assert backup["radio_reads"].keys() == {DEVICE}
    assert backup["undo"]["devices"].keys() == {DEVICE}
    written = backup["undo"]["devices"][DEVICE]
    assert written["name"] == "Rollo Süd" and written["parameters"]
    # The links were not sent: a button was linked meanwhile.
    assert written["links"] == {}


async def test_the_whole_state_stays_if_it_cannot_be_narrowed(
    gateway: FakeGateway, checked: Checked
) -> None:
    """Writing back has worked, so it does not fail because of its backup."""
    manager, _, check_id = checked
    with patch.object(
        manager.store, "replace", side_effect=OSError(errno.ENOSPC, "No space left")
    ):
        undo_id = await _written(manager, check_id)
    assert manager.job is not None
    assert any("not written in the end" in line for line in manager.job["lines"])
    assert len((await _check_undo(manager, undo_id))["changes"]) == 3
