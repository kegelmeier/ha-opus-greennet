"""Backup files with more, longer or other values than this page writes."""

from __future__ import annotations

import json
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import get_ident
from time import process_time, sleep
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.auth.models import User
from homeassistant.core import HomeAssistant

from custom_components.opus_greennet.config_backup import (
    gateway_engine,
    gateway_restore,
    ha_engine,
    store,
    undo_home,
)
from custom_components.opus_greennet.config_backup import manager as manager_module
from custom_components.opus_greennet.config_backup.manager import BackupManager, _masked
from custom_components.opus_greennet.config_backup.store import BackupStore
from custom_components.opus_greennet.coordinator import (
    gateway_mask,
    mask_gateway_identifiers,
)
from tests.test_config_backup import _finish, admin

__all__ = ["admin"]

# Far more than any of this takes on a slow machine.
PATIENCE = 5.0
HOME: dict[str, Any] = {
    "format": "ha-integration-backup",
    "format_version": 1,
    "integration": "opus_greennet",
    "gateways": [],
    "areas": [],
    "devices": [],
    "entities": [],
}


def _file(**values: Any) -> bytes:
    return json.dumps(HOME | values).encode()


def _seconds(work: Callable[[], object]) -> float:
    """Return the computing time, which other processes do not change."""
    start = process_time()
    work()
    return process_time() - start


@pytest.mark.parametrize(
    "prefix", ["actions", "undo", "lock.unlock", "FEEDBEEF (F6-02-01)", ", FEEDBEEF"]
)
def test_a_file_hides_nothing_but_gateway_ids(prefix: str) -> None:
    """Neither a field of the answer nor what a restore would do."""
    backup = {"gateways": [{"title": "Haus", "prefix": prefix}]}
    shown = {"actions": ["lock.unlock: FEEDBEEF (F6-02-01), FEEDBEEF"], "undo": True}
    assert _masked(shown, gateway_mask(*ha_engine.gateway_ids(backup))) == shown
    assert gateway_engine.source_eurid({"eurid": prefix}) is None
    info = {"systemInfo": {"eurid": prefix, "serialNumber": prefix}}
    assert gateway_engine.source_eurid({"system_info": info}) is None
    assert gateway_engine.source_serial({"system_info": info}) is None


def test_ids_are_hidden_wherever_they_are() -> None:
    mask = gateway_mask("a1b2c3d4", "AABB0011", "SN-4711", "OPUS-AABB0011-9", None, "")
    for text, shown in (
        ("x A1B2C3D4, aabb0011!", "x <gateway-id>, <gateway-id>!"),
        ("00A1B2C3D400", "00<gateway-id>00"),
        ("A1B2C3D4AABB0011", "<gateway-id><gateway-id>"),
        ("opus-aabb0011-9 sn-4711", "<gateway-id> <gateway-id>"),
        ("A1B2C3D", "A1B2C3D"),
        ("", ""),
    ):
        assert mask(text) == shown
    assert mask_gateway_identifiers("A1B2C3D4") == "A1B2C3D4"


def test_many_ids_are_hidden_as_fast_as_one() -> None:
    """Home Assistant stands still while a single long search runs."""
    ids = [f"{number:08X}" for number in range(100_000)]
    text = "Z" * 100_000 + ids[-1]

    def work() -> None:
        mask = gateway_mask(*ids)
        assert mask(text) == "Z" * 100_000 + "<gateway-id>"
        for number in range(1000):
            mask(str(number))

    assert _seconds(work) < PATIENCE


def test_many_gateways_do_not_hold_up_the_list(tmp_path: Path) -> None:
    """Their IDs were collected once more for each of them."""
    files = BackupStore(tmp_path / "backups")
    gateways = [{"title": "a", "prefix": f"{n:08X}"} for n in range(200)]
    files.import_file(_file(gateways=gateways))
    calls = 0
    collect = ha_engine.gateway_ids

    def counted(backup: dict[str, Any]) -> set[str]:
        nonlocal calls
        calls += 1
        return collect(backup)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(ha_engine, "gateway_ids", counted)
        (listed,) = files.describe_all()
    assert listed["gateways"] == ["a"] * 200 and calls == 1


def _read(backup: dict[str, Any]) -> None:
    """Read a gateway backup that was decrypted already."""
    with patch.object(store, "decrypt", lambda data, password: data):
        store.parse_gateway_backup(json.dumps(backup).encode(), "")


def _gateway(**values: Any) -> dict[str, Any]:
    device = {"deviceId": "05000001", "eeps": [{"eep": "D2-01-00"}]}
    return {
        "format": gateway_engine.FORMAT_NAME,
        "version": gateway_engine.FORMAT_VERSION,
        "devices": [device],
    } | values


LINK = {"deviceId": "FEF70CE8", "eep": "F6-02-01"}
TOO_MANY = {"linkTables": {"inbound": [LINK] * 501}}


@pytest.mark.parametrize(
    "odd",
    [
        {"gateways": [{"title": "a"}] * 201},
        {"blueprints": [{"domain": "script", "path": "a.yaml"}] * 50_001},
        {"warnings": [""] * 50_001},
        {"areas": [{"area_id": "a", "name": "a" * 10_001}]},
        {"gateways": [{"title": "a", "prefix": "a" * 10_001}]},
        {"more": [{}] * 1_500_000},
    ],
    ids=["gateways", "blueprints", "warnings", "name", "prefix", "values"],
)
def test_a_file_with_more_than_any_installation_is_refused(
    tmp_path: Path, odd: dict[str, Any]
) -> None:
    files = BackupStore(tmp_path / "backups")
    with pytest.raises(store.BackupFileError):
        files.import_file(_file(**odd))
    assert files.describe_all() == []


@pytest.mark.parametrize(
    "odd",
    [
        {"devices": [{"deviceId": "05000001", **TOO_MANY}]},
        {"radio_reads": {"05000001": {"linkTables": TOO_MANY}}},
        {
            "undo": {
                "devices": {"05000001": {"links": {"inbound": {"added": [LINK] * 501}}}}
            }
        },
        {"devices": [{"deviceId": "05000001", "friendlyId": "a" * 10_001}]},
        {"devices": [{"deviceId": "05000001"}] * 5001},
        {"more": [{}] * 1_500_000},
    ],
    ids=["links", "read", "undo", "name", "devices", "values"],
)
def test_a_gateway_backup_with_more_than_any_gateway_is_refused(
    odd: dict[str, Any],
) -> None:
    with pytest.raises(store.BackupFileError):
        _read(_gateway(**odd))


def test_a_large_installation_stays_readable(tmp_path: Path) -> None:
    """Far beyond 500 devices with full link tables, notes and long names."""
    name = "Ein sehr langer Name " * 20
    table = {"inbound": [LINK] * 64, "outbound": [LINK] * 64}
    devices = [
        {"deviceId": f"{n:08X}", "friendlyId": name, "linkTables": table}
        for n in range(1000)
    ]
    reads = {d["deviceId"]: {"linkTables": {"linkTables": table}} for d in devices}
    _read(_gateway(devices=devices, radio_reads=reads))
    files = BackupStore(tmp_path / "backups")
    fields = {f"field_{n}": n for n in range(20)}
    files.import_file(
        _file(
            gateways=[{"title": name}] * 20,
            devices=[{"id": str(n), "keys": [], "name": name} for n in range(5000)],
            entities=[{"entity_id": f"light.a{n}", **fields} for n in range(20_000)],
        )
    )
    (listed,) = files.describe_all()
    assert listed["counts"]["entities"] == 20_000


def test_only_one_reads_the_files_for_the_list(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Page and sensors ask at once; each would keep all of a file in memory."""
    files = BackupStore(tmp_path / "backups")
    files.import_file(_file())
    parse = store.parse_ha_backup
    calls = 0

    def slow(data: bytes) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        sleep(0.1)
        return parse(data)

    monkeypatch.setattr(store, "parse_ha_backup", slow)
    with ThreadPoolExecutor(4) as pool:
        listed = list(pool.map(lambda _: files.describe_all(), range(4)))
    assert calls == 1 and all(one == listed[0] != [] for one in listed)


async def test_a_backup_is_shown_without_holding_up_home_assistant(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Names, IDs and texts of a large file are put together in a worker thread."""
    manager = BackupManager(hass)
    areas = [{"area_id": str(n), "name": f"Raum {n}"} for n in range(300)]
    devices = [{"id": f"d{n}", "keys": [], "area_id": str(n)} for n in range(300)]
    backup_id = await manager.async_import(_file(areas=areas, devices=devices))
    threads = []
    calls = 0
    masked, names = manager_module._masked, ha_engine.area_names

    def noted(value: Any, mask: Callable[[str], str]) -> Any:
        threads.append(get_ident())
        return masked(value, mask)

    def counted(backup: dict[str, Any]) -> dict[str, str]:
        nonlocal calls
        calls += 1
        return names(backup)

    monkeypatch.setattr(manager_module, "_masked", noted)
    monkeypatch.setattr(ha_engine, "area_names", counted)
    shown = await manager.async_show(backup_id)
    assert shown["contents"]["Devices"][0] == "d0 (Raum 0)"
    assert threads and get_ident() not in threads and calls == 1


def test_many_equal_items_are_compared_at_once() -> None:
    """Each one was numbered by counting up from the first."""
    same = [{"domain": "script", "path": "a.yaml", "content": "a"}] * 20_000
    old, new = HOME | {"blueprints": same}, HOME | {"blueprints": same[1:]}
    found = ha_engine.Comparison(old, new)

    def work() -> None:
        found._diff_keyed(
            "Blueprints", "blueprints", lambda i: i["path"], str, lambda i: i["path"]
        )

    assert _seconds(work) < PATIENCE
    assert found.sections == {"Blueprints": ["- a.yaml"]}


def test_many_notes_of_an_undo_are_looked_up() -> None:
    """Everything here was searched for in lists that a file can make endless."""
    entries = [f"areas x{n}" for n in range(20_000)]
    areas = [{"area_id": f"a{n}", "name": f"Raum {n}"} for n in range(5000)]
    now = HOME | {"areas": areas}
    whole = {undo_home.KEY: {"present": entries, "unread": entries}}
    narrowed = {undo_home.KEY: {"changed": [], "created": entries}}

    def work() -> None:
        assert len(undo_home.stays(whole, now)) == 5000
        assert undo_home.stays(narrowed, now) == []

    assert _seconds(work) < PATIENCE


@pytest.mark.parametrize(
    ("key", "unread"),
    [
        ("configs automation|1", True),
        ("floor_plans/EG", True),
        ("dashboards x", True),
        ("dashboards", True),
        ("dashboardsx", False),
        ("configs automation", False),
        ("floor_plans", False),
    ],
)
def test_what_could_not_be_read_is_found_by_its_beginning(
    key: str, unread: bool
) -> None:
    failed = ["configs automation", "floor_plans/EG", "dashboards"]
    if key == "configs automation":
        failed[0] = "configs automation|1"
    assert ha_engine.unread_before(key, failed) is unread
    assert not ha_engine.unread_before(key, [])


async def _checked(hass: HomeAssistant, user: User, **values: Any) -> dict[str, Any]:
    """Return the job that checks a backup."""
    manager = BackupManager(hass)
    manager.async_restore(
        user, await manager.async_import(_file(**values)), apply=False, overwrite=False
    )
    job = await _finish(manager)
    assert job["state"] == "done", job
    return job


AREAS = [{"area_id": f"a{n}", "name": f"Raum {n}"} for n in range(5)]


@pytest.mark.parametrize("notes", [["\n" * 20_000], ["x"] * 20_000])
async def test_notes_of_a_file_do_not_push_the_steps_out_of_the_log(
    hass: HomeAssistant,
    admin: User,  # noqa: F811
    notes: list[str],
) -> None:
    job = await _checked(hass, admin, areas=AREAS, warnings=notes)
    text = "\n".join(job["lines"])
    assert all(area["name"] in text for area in AREAS)
    assert job["result"]["log_cut"] is False and len(job["lines"]) < 300


async def test_a_log_that_is_cut_off_says_so(
    hass: HomeAssistant,
    admin: User,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(manager_module, "MAX_LINES", 5)
    job = await _checked(hass, admin, areas=AREAS)
    assert job["lines"][5:] == [
        "! The log is too long. What came after this is missing."
    ]
    assert job["result"]["log_cut"] is True


def _links(number: int, rocker: str = "A0AI") -> list[dict[str, Any]]:
    parameters = [{"key": "rocker", "value": rocker}]
    return [
        {"deviceId": f"{n:08X}", "eep": "F6-02-01", "parameters": parameters}
        for n in range(number)
    ]


def test_long_link_tables_are_compared_in_one_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Else Home Assistant stands still while a check compares them."""
    calls = 0
    identity = gateway_restore._link_identity

    def counted(link: Any) -> tuple[Any, ...] | None:
        nonlocal calls
        calls += 1
        return identity(link)

    monkeypatch.setattr(gateway_restore, "_link_identity", counted)
    links, others = _links(300), _links(300, "B0BI")
    filler: list[Any] = [0] * 300
    merged, changes, _ = gateway_restore.merge_links(links, others)
    assert merged == [*links, *others] and len(changes) == 300
    left, changes, _ = gateway_restore.remove_links([*filler, *links], links)
    assert left == filler and len(changes) == 300
    assert calls < 20 * 300


@pytest.mark.parametrize(("number", "read"), [(500, True), (501, False)])
async def test_a_table_longer_than_any_device_holds_counts_as_not_read(
    number: int, read: bool
) -> None:
    coordinator = MagicMock()
    coordinator.async_get_device_link_tables = AsyncMock(
        return_value={"linkTables": {"inbound": [LINK] * number}}
    )
    found = await gateway_restore._read_links(coordinator, "05000001")
    assert (found is not None) is read


def test_a_link_with_an_unusual_value_is_compared_too() -> None:
    """The gateway can report a list where a text is expected."""
    (link,) = _links(1)
    odd = {**link, "parameters": [{"key": "rocker", "value": ["A0AI"]}]}
    merge, remove = gateway_restore.merge_links, gateway_restore.remove_links
    assert merge([odd, None], [odd]) == ([odd, None], {}, {})
    assert len(merge([odd], [link])[1]) == 1
    assert remove([odd, link], [odd])[0] == [link]
