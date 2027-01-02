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
from homeassistant.setup import async_setup_component

from custom_components.opus_greennet.config_backup import (
    DATA_MANAGER,
    PANEL_URL_PATH,
    async_setup_backup_page,
    gateway_engine,
    store,
)
from custom_components.opus_greennet.config_backup.gateway_restore import merge_links
from custom_components.opus_greennet.config_backup.manager import (
    BackupManager,
    JobError,
)
from custom_components.opus_greennet.config_backup.saved_device import setting_text
from custom_components.opus_greennet.config_backup.store import (
    BackupFileError,
    BackupStore,
)
from custom_components.opus_greennet.const import CONF_ALLOW_SETTING_WRITES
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
            "notes": [],
        }
    ]
    assert DEVICE_KEY not in json.dumps(shown)
    await manager.async_delete(backup_id)
    assert (await manager.async_info())["backups"] == []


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
