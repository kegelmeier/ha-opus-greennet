"""What the backup page does when Home Assistant, a file or the gateway fails."""

from __future__ import annotations

import asyncio
import json
import os
import threading
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from aiohttp import web
from homeassistant.auth.models import User
from homeassistant.components import websocket_api
from homeassistant.components.frontend import async_panel_exists
from homeassistant.components.http import HomeAssistantView
from homeassistant.components.websocket_api.connection import current_connection
from homeassistant.config_entries import (
    SIGNAL_CONFIG_ENTRY_CHANGED,
    SOURCE_IGNORE,
    ConfigEntryChange,
)
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import label_registry as lr
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.util.yaml import dump

from custom_components.opus_greennet.api import (
    REQUEST_TIMEOUT,
    OpusApiError,
    OpusAuthError,
    OpusCertificateError,
    OpusConnectionError,
    OpusNotReadyError,
    OpusPermissionError,
    OpusRateLimitedError,
    OpusTimeoutError,
    OpusTokenExpiredError,
)
from custom_components.opus_greennet.config_backup import (
    PANEL_URL_PATH,
    client,
    errors,
    gateway_engine,
    gateway_restore,
    manager,
    store,
)
from custom_components.opus_greennet.config_backup.client import InternalClient
from custom_components.opus_greennet.config_backup.errors import async_error_text
from custom_components.opus_greennet.config_backup.gateway_restore import DevicePlan
from custom_components.opus_greennet.config_backup.ha_engine import HAError
from custom_components.opus_greennet.config_backup.manager import (
    BackupManager,
    JobError,
)
from custom_components.opus_greennet.config_backup.saved_device import (
    SavedDevice,
    saved_devices,
    saved_values,
)
from custom_components.opus_greennet.config_backup.store import (
    BackupFileError,
    BackupStore,
)
from custom_components.opus_greennet.config_backup.texts import (
    LANGUAGE,
    set_language,
)
from tests.fake_gateway import FakeGateway, device_object
from tests.ha_helpers import setup_bridge
from tests.test_config_backup import (
    DEVICE,
    LINK,
    MINIMAL,
    PASSWORD,
    _finish,
    _gateway_backup,
    _learned_again,
    _no_rests,
    _writes,
    admin,
)

__all__ = ["_no_rests", "admin"]

type Say = Callable[[str], None]


# -- Home Assistant ----------------------------------------------------------------


async def test_the_page_ignores_other_integrations(
    hass: HomeAssistant,
    gateway: FakeGateway,
    admin: User,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Changes to entries of other integrations do not touch the sidebar."""
    hass.config.components.add("frontend")
    await setup_bridge(hass, gateway)
    assert async_panel_exists(hass, PANEL_URL_PATH)
    wanted = "custom_components.opus_greennet.config_backup._async_page_wanted"
    monkeypatch.setattr(wanted, lambda _: False)
    change = ConfigEntryChange.UPDATED
    for domain, shown in (("hue", True), ("opus_greennet", False)):
        entry = SimpleNamespace(domain=domain)
        async_dispatcher_send(hass, SIGNAL_CONFIG_ENTRY_CHANGED, change, entry)
        assert async_panel_exists(hass, PANEL_URL_PATH) is shown


async def test_internal_client_waits_for_the_result(
    hass: HomeAssistant,
    admin: User,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An event before the result is skipped; no answer at all is an error."""

    @websocket_api.websocket_command({"type": "test/event_first"})
    def event_first(hass: HomeAssistant, connection: Any, msg: dict[str, Any]) -> None:
        connection.send_event(msg["id"], {"result": "event"})
        connection.send_result(msg["id"], "result")

    @websocket_api.websocket_command({"type": "test/silent"})
    def silent(hass: HomeAssistant, connection: Any, msg: dict[str, Any]) -> None:
        """Never answer."""

    websocket_api.async_register_command(hass, event_first)
    websocket_api.async_register_command(hass, silent)
    internal = InternalClient(hass, admin)
    assert await internal.ws("test/event_first") == "result"
    monkeypatch.setattr(client, "COMMAND_TIMEOUT", 0.05)
    with pytest.raises(HAError, match="test/silent: no answer"):
        await internal.ws("test/silent")


async def test_internal_client_does_nothing_more_when_home_assistant_stops(
    hass: HomeAssistant,
    admin: User,  # noqa: F811
) -> None:
    """The worker thread would otherwise go on with the restore."""
    stopping = threading.Event()
    internal = InternalClient(hass, admin, stopping)
    create = "config/label_registry/create"
    after: list[str] = []

    async def engine() -> None:
        await internal.ws(create, name="Before")
        stopping.set()
        for name in ("After", "Later"):
            try:
                await internal.ws(create, name=name)
            except Exception:
                # As the engine does with what could not be written.
                after.append(name)

    with pytest.raises(asyncio.CancelledError):
        await hass.async_add_executor_job(lambda: asyncio.run(engine()))
    assert after == []
    assert [label.name for label in lr.async_get(hass).async_list_labels()] == [
        "Before"
    ]


async def test_stopping_home_assistant_ends_a_job(hass: HomeAssistant) -> None:
    """What the jobs hand to the engine is told as well."""
    jobs = BackupManager(hass)
    assert not jobs._stopping.is_set()
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
    await hass.async_block_till_done()
    assert jobs._stopping.is_set()


async def test_a_restore_looks_for_the_commands_first(
    hass: HomeAssistant,
    gateway: FakeGateway,
    admin: User,  # noqa: F811
) -> None:
    """A Home Assistant without them would fail halfway."""
    await setup_bridge(hass, gateway)
    jobs = BackupManager(hass)
    backup_id = await jobs.async_import(json.dumps(MINIMAL).encode())
    del hass.data[websocket_api.DOMAIN]["config/area_registry/create"]
    jobs.async_restore(admin, backup_id, apply=False, overwrite=False)
    job = await _finish(jobs)
    assert job["state"] == "failed"
    assert "config/area_registry/create" in job["error"]


async def test_internal_client_returns_plain_text(
    hass: HomeAssistant,
    admin: User,  # noqa: F811
) -> None:
    """An answer that is not JSON arrives as text, with its status."""

    class _TextView(HomeAssistantView):
        url = "/api/test_text"
        name = "api:test_text"

        async def get(self, request: web.Request) -> web.Response:
            return web.Response(status=500, text="broken")

    hass.http.register_view(_TextView())
    answer = await InternalClient(hass, admin).rest("GET", "/api/test_text")
    assert answer == (500, "broken")


# -- jobs --------------------------------------------------------------------------


async def test_the_log_tells_who_started_a_job(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """The page itself does not name the user."""
    jobs = BackupManager(hass)
    caplog.set_level("INFO")

    async def work(say: Say) -> dict[str, Any]:
        return {}

    jobs._start("test", work)
    assert "id" in (await _finish(jobs))
    assert "started by the integration itself" in caplog.text
    asked: Any = SimpleNamespace(user=SimpleNamespace(id="user-1"))
    token = current_connection.set(asked)
    try:
        jobs._start("test", work)
    finally:
        current_connection.reset(token)
    assert "user-1" not in str(await _finish(jobs))
    assert "started by user user-1" in caplog.text


async def test_a_crashed_job_names_no_details(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """The page points to the log; the exception itself is only there."""
    jobs = BackupManager(hass)

    async def work(say: Say) -> dict[str, Any]:
        raise RuntimeError("internal detail")

    jobs._start("create", work)
    job = await _finish(jobs)
    assert job["state"] == "failed"
    assert job["error"] == "Unexpected error, see the Home Assistant log for details."
    assert "internal detail" in caplog.text


async def test_a_cancelled_job_does_not_stay_running(hass: HomeAssistant) -> None:
    """When Home Assistant stops, the job ends as failed."""
    jobs = BackupManager(hass)

    async def work(say: Say) -> dict[str, Any]:
        await asyncio.Event().wait()
        return {}

    jobs._start("create", work)
    await asyncio.sleep(0)
    with pytest.raises(JobError, match="Nothing can be deleted"):
        await jobs.async_delete("ha-20260101-000000-abcd")
    assert jobs._task is not None
    jobs._task.cancel()
    job = await _finish(jobs)
    assert (job["state"], job["error"]) == ("failed", "The job was cancelled.")


async def test_the_output_of_a_job_is_limited(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Endless output does not fill the memory."""
    monkeypatch.setattr(manager, "MAX_LINES", 2)
    jobs = BackupManager(hass)

    async def work(say: Say) -> dict[str, Any]:
        for number in range(5):
            say(str(number))
        return {}

    jobs._start("create", work)
    assert (await _finish(jobs))["lines"] == [
        "0",
        "1",
        "! The log is too long. What came after this is missing.",
    ]


async def test_nothing_is_saved_without_a_gateway(
    hass: HomeAssistant,
    admin: User,  # noqa: F811
) -> None:
    """A backup without any gateway would be of no use."""
    jobs = BackupManager(hass)
    jobs.async_create(admin, everything=False)
    job = await _finish(jobs)
    assert job["error"] == "No OPUS gateway is set up, there is nothing to back up."
    assert not jobs.store.folder.exists()


def test_a_blueprint_is_the_same_with_its_defaults_written_out() -> None:
    """Home Assistant before 2026.12 adds them when it saves a blueprint."""
    head = "blueprint:\n  name: A\n  domain: script\n"
    short = head + "  input:\n    x:\n      selector:\n        entity:\n"
    long = head + (
        "  input:\n    x:\n      selector:\n"
        "        entity:\n          multiple: false\n          reorder: false\n"
    )
    loaded = manager._load_blueprint(short)
    assert loaded == manager._load_blueprint(dump(loaded))
    assert loaded == manager._load_blueprint(long)
    assert manager._load_blueprint(head)["blueprint"]["input"] == {}
    # Not a blueprint, or one that Home Assistant would refuse: as it is.
    assert manager._load_blueprint("- a") == ["a"]
    assert manager._load_blueprint("a: 1") == {"a": 1}


def test_a_crafted_blueprint_does_not_stall_the_comparison() -> None:
    """Nested aliases would make the defaults an endless task."""
    lines = ["blueprint:", "  name: A", "  x0: &a0 {k: 1}"]
    lines += [f"  x{n}: &a{n} [*a{n - 1}, *a{n - 1}]" for n in range(1, 60)]
    assert manager._load_blueprint("\n".join(lines)) is None


# -- files -------------------------------------------------------------------------


def test_a_failed_write_leaves_nothing_behind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A full disk does not leave half a backup in the list."""

    def full(_: int) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(os, "fsync", full)
    files = BackupStore(tmp_path / "backups")
    with pytest.raises(OSError, match="No space left"):
        files.write("ha", b"{}")
    assert list(files.folder.iterdir()) == []


def test_a_file_with_the_wrong_ending_is_not_listed(tmp_path: Path) -> None:
    """Only files that can also be opened again are offered."""
    files = BackupStore(tmp_path)
    (tmp_path / "ha-20260101-000000-abcd.txt").write_text(json.dumps(MINIMAL))
    assert files.describe_all() == []


def test_one_odd_file_does_not_hide_the_others(tmp_path: Path) -> None:
    """The date of a file renamed by hand may not exist."""
    files = BackupStore(tmp_path)
    good = files.write("gateway", b"x")
    (tmp_path / "gateway-20260230-120000-abcd.ogwp").write_text("x")
    assert [backup["id"] for backup in files.describe_all()] == [good]


@pytest.mark.parametrize(
    ("name", "stored_at"),
    [
        ("opus-gateway-20250102-030405-abcd.ogwp", "2025-01-02T03:04:05"),
        ("opus-gateway-20250102-030405-abcd (1).ogwp", "2025-01-02T03:04:05"),
        ("opus-gateway-20250102-030405-abcd-upload.ogwp", None),
        ("opus-gateway-20250230-030405-abcd.ogwp", None),
        ("opus-gateway-29990102-030405-abcd.ogwp", None),
        ("my gateway.ogwp", None),
    ],
)
def test_an_old_backup_does_not_pass_for_a_new_one(
    tmp_path: Path, name: str, stored_at: str | None
) -> None:
    """An upload keeps its own time, or is marked as uploaded."""
    files = BackupStore(tmp_path)
    backup_id = files.import_file(store.encrypt(b"{}", PASSWORD), name)
    (shown,) = files.describe_all()
    assert (shown["id"], shown["uploaded"]) == (backup_id, stored_at is None)
    assert stored_at in (None, shown["stored_at"])
    assert files.read(backup_id)


@pytest.mark.parametrize(
    ("name", "uploaded"),
    [
        ("opus-gateway-20250102-030405-abcd-partial.ogwp", False),
        ("opus-gateway-20250102-030405-abcd-partial (1).ogwp", False),
        ("opus-gateway-20250102-030405-abcd-partial-upload.ogwp", True),
    ],
)
def test_an_incomplete_backup_stays_marked(
    tmp_path: Path, name: str, uploaded: bool
) -> None:
    """Also after it was downloaded and uploaded again."""
    files = BackupStore(tmp_path)
    data = store.encrypt(b"{}", PASSWORD)
    backup_id = files.import_file(data, name)
    (shown,) = files.describe_all()
    assert (shown["id"], shown["partial"]) == (backup_id, True)
    assert shown["uploaded"] is uploaded
    files.delete(backup_id)
    files.import_file(data, name.replace("-partial", ""))
    assert files.describe_all()[0]["partial"] is False


def test_a_backup_that_could_not_be_opened_again_is_not_stored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The limit counts for the encrypted file, for new and uploaded ones."""
    files = BackupStore(tmp_path / "backups")
    data = store.encrypt(b"{}", PASSWORD)

    def write(data: bytes) -> str:
        return files.write("gateway", data)

    monkeypatch.setattr(store, "MAX_FILE_BYTES", len(data) - 1)
    for keep in (write, files.import_file):
        with pytest.raises(BackupFileError, match="too large"):
            keep(data)
    assert not files.folder.exists()
    monkeypatch.setattr(store, "MAX_FILE_BYTES", len(data))
    for keep in (write, files.import_file):
        assert files.read(keep(data)) == data


def test_an_upload_that_was_cut_off_is_refused(tmp_path: Path) -> None:
    """The start of a file alone does not make it a backup."""
    files = BackupStore(tmp_path / "backups")
    with pytest.raises(BackupFileError, match="not an encrypted"):
        files.import_file(store.MAGIC + b"x" * 43)
    assert files.describe_all() == []


def test_damaged_backups_are_refused(tmp_path: Path) -> None:
    """An unknown kind of configuration and a broken device list."""
    config = {"kind": "shell", "key": "1", "entity_id": "shell.x", "config": {}}
    with pytest.raises(BackupFileError, match=r"damaged \(configs\)"):
        store.parse_ha_backup(json.dumps({**MINIMAL, "configs": [config]}).encode())
    content = {
        "format": gateway_engine.FORMAT_NAME,
        "version": gateway_engine.FORMAT_VERSION,
        "devices": ["x"],
    }
    data = store.encrypt(json.dumps(content).encode(), PASSWORD)
    with pytest.raises(BackupFileError, match="gateway backup is damaged"):
        store.parse_gateway_backup(data, PASSWORD)


# -- the gateway through the manager -------------------------------------------------


async def test_without_the_device_list_there_is_no_backup(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    """The job fails with the reason and leaves no file."""
    entry = await setup_bridge(hass, gateway)
    jobs = BackupManager(hass)
    gateway.drop_connection.add("/devices")
    jobs.async_gateway_create(entry.entry_id, PASSWORD, radio=False)
    job = await _finish(jobs)
    assert (job["state"], job["error"]) == ("failed", "The gateway does not answer.")
    assert not jobs.store.folder.exists()


async def test_an_unexpected_read_error_is_logged_and_reported(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """The backup carries on with other documents, whatever went wrong."""
    coordinator: Any = SimpleNamespace(
        client=SimpleNamespace(),
        mask_gateway_identifiers=str,
        unloaded=False,
        available=True,
        outages=0,
    )
    coordinator.client.async_get = AsyncMock(side_effect=ValueError("odd"))
    reader = manager._GatewayReader(hass, coordinator)
    caplog.set_level("DEBUG")
    with pytest.raises(gateway_engine.GatewayError, match="^odd$"):
        await reader.get("/devices")
    assert "Gateway request of the backup page failed" in caplog.text


async def test_a_gateway_check_stops_on_a_wrong_choice_or_a_dead_gateway(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    """Neither leaves a check behind that could be written back."""
    jobs, entry_id, backup_id = await _gateway_backup(hass, gateway)
    check_id = jobs.async_gateway_check(entry_id, backup_id, PASSWORD, ["0511FFFF"])
    job = await _finish(jobs)
    assert job["error"] == "A selected device is not in the backup."
    gateway.drop_connection.add("/devices")
    second = jobs.async_gateway_check(entry_id, backup_id, PASSWORD, [DEVICE])
    job = await _finish(jobs)
    assert job["error"] == "The gateway does not answer."
    for failed in (check_id, second):
        with pytest.raises(JobError, match="Please check first"):
            jobs.async_gateway_restore(failed)


async def test_a_device_that_vanished_after_the_check_is_not_written(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    """An answer without the device says that it is gone."""
    jobs, entry_id, backup_id = await _gateway_backup(hass, gateway)
    gateway.devices.append(_learned_again(gateway.eurid))
    check_id = jobs.async_gateway_check(entry_id, backup_id, PASSWORD, [DEVICE])
    assert (await _finish(jobs))["result"]["devices"][0]["changes"]
    gateway.responses[f"/devices/{DEVICE}"] = {"header": {"httpStatus": 200}}
    jobs.async_gateway_restore(check_id)
    (result,) = (await _finish(jobs))["result"]["devices"]
    assert result["changes"] == []
    assert result["errors"] == [
        "The gateway did not return the requested device.",
        "Nothing is written to this device. Please check again.",
    ]
    assert _writes(gateway) == []


async def test_an_unchanged_device_is_not_mentioned_after_a_restore(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    """Without differences there is nothing to write and nothing to show."""
    gateway.devices = [device_object(DEVICE, "D2-01-0E", friendly_id="Lamp")]
    entry = await setup_bridge(hass, gateway)
    jobs = BackupManager(hass)
    jobs.async_gateway_create(entry.entry_id, PASSWORD, radio=False)
    backup_id = (await _finish(jobs))["result"]["backup_id"]
    check_id = jobs.async_gateway_check(entry.entry_id, backup_id, PASSWORD, [DEVICE])
    await _finish(jobs)
    jobs.async_gateway_restore(check_id)
    assert (await _finish(jobs))["result"]["devices"] == []
    assert _writes(gateway) == []


async def test_a_backup_too_large_to_open_ends_as_an_error(
    hass: HomeAssistant, gateway: FakeGateway, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The job does not report success for it."""
    entry = await setup_bridge(hass, gateway)
    monkeypatch.setattr(store, "MAX_FILE_BYTES", 10)
    jobs = BackupManager(hass)
    jobs.async_gateway_create(entry.entry_id, PASSWORD, radio=False)
    job = await _finish(jobs)
    assert (job["state"], job["error"]) == (
        "failed",
        "The backup is too large to be stored.",
    )


@pytest.mark.parametrize(
    ("error", "english", "german"),
    [
        (
            OpusConnectionError("odd"),
            "The gateway does not answer.",
            "Das Gateway antwortet nicht.",
        ),
        (
            OpusAuthError("odd"),
            "The gateway refused the login.",
            "Das Gateway hat die Anmeldung abgelehnt.",
        ),
        (
            OpusPermissionError("odd"),
            "The gateway user is not allowed to do this.",
            "Der Gateway-Benutzer darf das nicht.",
        ),
        (
            OpusCertificateError("odd"),
            "The certificate of the gateway is not the one that was confirmed. "
            "Please check the gateway under Settings > Devices & services.",
            "Das Zertifikat des Gateways ist nicht das bestätigte.",
        ),
        (
            OpusRateLimitedError("odd", 60),
            "The gateway refuses logins for the moment. Please try again in a "
            "few minutes.",
            "Das Gateway lässt gerade keine Anmeldung zu.",
        ),
        (
            OpusNotReadyError("odd"),
            "The gateway is still starting. Please try again in a minute.",
            "Das Gateway startet noch.",
        ),
        (
            OpusTokenExpiredError("odd"),
            "The login at the gateway has expired. Please try again.",
            "Die Anmeldung am Gateway ist abgelaufen.",
        ),
        (
            OpusApiError("status 502 from A1B2C3D4"),
            "The gateway answered with an error: status 502 from **",
            "Das Gateway hat mit einem Fehler geantwortet: status 502 from **",
        ),
        (
            HomeAssistantError(
                translation_domain="opus_greennet",
                translation_key="device_not_found",
                translation_placeholders={"device_id": DEVICE},
            ),
            f"Device {DEVICE} was not discovered on the selected gateway.",
            f"{DEVICE}",
        ),
        (
            HomeAssistantError("own text", translation_key="no_such_text"),
            "own text",
            "own text",
        ),
    ],
)
async def test_errors_of_the_gateway_are_told_in_the_users_language(
    hass: HomeAssistant, error: Exception, english: str, german: str
) -> None:
    """The ID of the gateway is its password and stays out."""
    coordinator: Any = SimpleNamespace(
        mask_gateway_identifiers=lambda text: text.replace("A1B2C3D4", "**")
    )
    before = LANGUAGE.get()
    try:
        set_language("en")
        assert await async_error_text(hass, coordinator, error) == english
        set_language("de")
        assert german in (text := await async_error_text(hass, coordinator, error))
        assert "was not discovered" not in text
    finally:
        LANGUAGE.set(before)


async def test_calendars_wait_for_their_turn_on_the_radio(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    """Like all requests that may reach a device."""
    entry = await setup_bridge(hass, gateway)
    coordinator = entry.runtime_data.coordinator
    path = f"/devices/{DEVICE}/calendar"
    gateway.responses[path] = {"header": {"httpStatus": 200}, "calendar": {"x": 1}}
    kinds = []
    queued = coordinator._async_radio_request

    async def note(*args: Any, **kwargs: Any) -> Any:
        kinds.append(kwargs["kind"])
        return await queued(*args, **kwargs)

    coordinator._async_radio_request = note
    answer = await manager._GatewayReader(hass, coordinator).get(path)
    assert answer["calendar"] == {"x": 1} and kinds == ["calendar_read"]


async def test_the_number_of_settings_is_that_of_the_saved_values(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    """Internal parameters are not shown, so they are not counted either."""
    jobs, _, _ = await _gateway_backup(hass, gateway)
    rows = [("timer", 1), ("lastVerticalMovementTime", 3)]
    parameters = [{"key": key, "value": value} for key, value in rows]
    device = {"deviceId": DEVICE, "configuration": {"parameters": parameters}}
    content = {
        "format": gateway_engine.FORMAT_NAME,
        "version": gateway_engine.FORMAT_VERSION,
        "devices": [device],
    }
    data = store.encrypt(json.dumps(content).encode(), PASSWORD)
    shown = await jobs.async_gateway_show(jobs.store.write("gateway", data), PASSWORD)
    (listed,) = shown["devices"]
    assert listed["parameters"] == len(listed["values"]["settings"]) == 1


async def test_the_id_of_another_gateway_is_not_shown(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    """A device can report to two gateways; the ID is the password of each.

    The backup does not come from the gateway that is set up here.
    """
    jobs, entry_id, _ = await _gateway_backup(hass, gateway)
    entry = hass.config_entries.async_get_known_entry(entry_id)
    links = [{"deviceId": entry.data["eag_id"].lower(), "eep": "D2-05-02"}]
    device = {"deviceId": DEVICE, "linkTables": {"outbound": links}}
    content = {
        "format": gateway_engine.FORMAT_NAME,
        "version": gateway_engine.FORMAT_VERSION,
        "devices": [device],
    }
    data = store.encrypt(json.dumps(content).encode(), PASSWORD)
    shown = await jobs.async_gateway_show(jobs.store.write("gateway", data), PASSWORD)
    assert shown["devices"][0]["values"]["outbound"] == ["…0011 (D2-05-02)"]


async def test_no_text_of_a_backup_shows_the_id_of_a_gateway(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    """Somebody can have put it into a name, for one gateway or for the other."""
    entry = await setup_bridge(hass, gateway)
    here, there = entry.data["eag_id"], "A1B2C3D4"
    device = {"deviceId": DEVICE, "friendlyId": f"To {here}", "location": there}
    content = {
        "format": gateway_engine.FORMAT_NAME,
        "version": gateway_engine.FORMAT_VERSION,
        "eurid": there,
        "devices": [device],
        "errors": [{"path": f"/devices/{DEVICE}/linkTables", "error": f"{here} busy"}],
    }
    data = store.encrypt(json.dumps(content).encode(), PASSWORD)
    jobs = BackupManager(hass)
    shown = await jobs.async_gateway_show(jobs.store.write("gateway", data), PASSWORD)
    (listed,) = shown["devices"]
    assert (listed["id"], listed["name"]) == (DEVICE, "To <gateway-id>")
    assert listed["location"] == "<gateway-id>"
    text = json.dumps(shown).upper()
    assert here.upper() not in text and there not in text


async def test_a_gateway_that_lists_itself_is_no_device(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    """Its ID is hidden, and nothing could be done with it on the page."""
    entry = await setup_bridge(hass, gateway)
    there = "A1B2C3D4"
    ids = (there, entry.data["eag_id"], DEVICE)
    content = {
        "format": gateway_engine.FORMAT_NAME,
        "version": gateway_engine.FORMAT_VERSION,
        "eurid": there,
        "devices": [{"deviceId": did} for did in ids],
    }
    data = store.encrypt(json.dumps(content).encode(), PASSWORD)
    jobs = BackupManager(hass)
    shown = await jobs.async_gateway_show(jobs.store.write("gateway", data), PASSWORD)
    assert [device["id"] for device in shown["devices"]] == [DEVICE]


async def test_an_old_gateway_that_is_linked_like_a_button_is_not_shown(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    """Nobody knows it any more, but the devices still report to it."""
    await setup_bridge(hass, gateway)
    old, button = "A1B2C3E5", {"deviceId": "FEF00001", "eep": "F6-02-01"}
    links = {
        "inbound": [{"deviceId": old, "eep": "F6-02-01"}, button],
        "outbound": [{"deviceId": old, "eep": "D2-05-02"}],
    }
    content = {
        "format": gateway_engine.FORMAT_NAME,
        "version": gateway_engine.FORMAT_VERSION,
        "devices": [{"deviceId": DEVICE, "linkTables": links}],
    }
    data = store.encrypt(json.dumps(content).encode(), PASSWORD)
    jobs = BackupManager(hass)
    shown = await jobs.async_gateway_show(jobs.store.write("gateway", data), PASSWORD)
    values = shown["devices"][0]["values"]
    assert values["inbound"] == ["<gateway-id> (F6-02-01)", "FEF00001 (F6-02-01)"]
    assert values["outbound"] == ["…C3E5 (D2-05-02)"]


async def test_a_job_does_not_show_the_id_of_another_gateway(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    """Neither in its log nor in the error it ends with."""
    entry = await setup_bridge(hass, gateway)
    eurid = entry.data["eag_id"]
    jobs = BackupManager(hass)

    async def work(say: Callable[[str], None]) -> dict[str, Any]:
        say(f"Lamp {eurid.lower()}")
        raise JobError(f"{eurid} is busy")

    jobs._start("gateway_create", work)
    job = await _finish(jobs)
    assert job["lines"] == ["Lamp <gateway-id>"]
    assert job["error"] == "<gateway-id> is busy"


@pytest.mark.parametrize(
    ("error", "unanswered"),
    [
        (OpusTimeoutError("odd"), True),
        (OpusConnectionError("odd"), True),
        (OpusTokenExpiredError("odd"), False),
        (OpusRateLimitedError("odd", 60), False),
        (OpusNotReadyError("odd"), False),
        (OpusAuthError("odd"), False),
    ],
)
def test_an_answer_that_turns_a_read_down_is_not_a_silent_device(
    error: Exception, unanswered: bool
) -> None:
    """Else an expired login would have the device left alone for the backup."""
    assert errors.left_unanswered(error) is unanswered
    wrapped = RuntimeError("odd")
    wrapped.__cause__ = error
    assert errors.left_unanswered(wrapped) is unanswered


class _Everything(set[str]):
    """Every path of the gateway."""

    def __contains__(self, path: object) -> bool:
        return True


def _two_actuators(gateway: FakeGateway) -> None:
    links = {"inbound": [{"deviceId": "FEF00001"}]}
    gateway.devices = [
        device_object(did, "D2-01-01", linkTables=links)
        for did in ("0000AA01", "0000AA02")
    ]
    parts = {
        "configuration": {"parameters": [{"key": "timer", "value": 1}]},
        "linkTables": links,
        "calendar": {"entries": 1},
    }
    header = {"httpStatus": 200}
    for did in ("0000AA01", "0000AA02"):
        for part, content in parts.items():
            gateway.responses[f"/devices/{did}/{part}"] = {
                "header": header,
                part: content,
            }
    gateway.responses["/devices/states"] = {"header": header, "states": []}


@pytest.mark.parametrize("back", [False, True])
async def test_a_backup_ends_when_the_gateway_goes_offline(
    hass: HomeAssistant, gateway: FakeGateway, back: bool
) -> None:
    """What was read is kept, nothing is repeated, and the backup is marked.

    A gateway that is back already has restarted: it is left alone as well.
    """
    _two_actuators(gateway)
    entry = await setup_bridge(hass, gateway)
    coordinator = entry.runtime_data.coordinator
    lost = "/devices/0000AA01/linkTables"
    after: list[str] = []

    async def go_offline(_method: str, path: str, _body: Any) -> None:
        after.append(path)
        if path == lost:
            after.clear()
            gateway.drop_connection = {lost} if back else _Everything()
            if back:
                coordinator._set_gateway_available(False)
                coordinator._set_gateway_available(True)
            raise ConnectionResetError

    gateway.on_request = go_offline
    jobs = BackupManager(hass)
    jobs.async_gateway_create(entry.entry_id, PASSWORD, radio=True)
    job = await _finish(jobs)
    assert job["state"] == "done" and job["result"]["partial"] is True
    assert job["result"]["outcome"] == "incomplete"
    assert not any("0000AA02" in path or path == lost for path in after)
    text = "\n".join(job["lines"])
    assert "The gateway stopped answering" in text and "Asking once more" not in text
    assert "Radio readout: 0 of 2 actuators complete" in text

    gateway.on_request, gateway.drop_connection = None, set()
    (listed,) = (await jobs.async_info())["backups"]
    assert listed["partial"] is True
    shown = await jobs.async_gateway_show(listed["id"], PASSWORD)
    assert shown["partial"] is True and len(shown["devices"]) == 2
    assert "Timer: 1" in shown["devices"][0]["values"]["settings"]
    assert shown["devices"][1]["values"]["inbound"] == ["…0001"]


async def test_one_device_without_an_answer_does_not_end_the_backup(
    hass: HomeAssistant, gateway: FakeGateway, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The gateway itself still answers, so only this device is left alone."""
    monkeypatch.setattr(gateway_engine, "NO_ANSWER_REST", 0)
    _two_actuators(gateway)
    entry = await setup_bridge(hass, gateway)
    lost = "/devices/0000AA01/linkTables"
    gateway.drop_connection = {lost}
    jobs = BackupManager(hass)
    jobs.async_gateway_create(entry.entry_id, PASSWORD, radio=True)
    job = await _finish(jobs)
    assert job["result"]["partial"] is False and job["result"]["errors"] == 1
    # Its links are what the gateway had stored, and that has no time.
    assert job["result"]["outcome"] == "note"
    assert len(gateway.requests_to("GET", lost)) == 1
    assert "Radio readout: 1 of 2 actuators complete" in job["lines"]
    assert job["lines"][-1].startswith("! Result: successful, with a note.")
    # What the device lacks stands below that line, marked as well.
    assert [
        line for line in job["lines"] if line.startswith("  ! ") and "Not read" in line
    ]
    assert (await jobs.async_info())["backups"][0]["partial"] is False


async def test_without_a_device_list_an_offline_gateway_is_an_error(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    """There is nothing to keep yet."""
    entry = await setup_bridge(hass, gateway)
    gateway.drop_connection = {"/devices", "/system/info"}
    jobs = BackupManager(hass)
    jobs.async_gateway_create(entry.entry_id, PASSWORD, radio=True)
    job = await _finish(jobs)
    assert job["state"] == "failed" and "does not answer" in job["error"]
    assert (await jobs.async_info())["backups"] == []


async def test_a_wrong_password_does_not_ask_the_gateway(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    """A gateway that is off would keep the user waiting for that answer."""
    jobs, _, backup_id = await _gateway_backup(hass, gateway)
    gateway.requests.clear()
    with pytest.raises(BackupFileError, match="Wrong password"):
        await jobs.async_gateway_show(backup_id, "another password")
    assert gateway.requests == []


async def test_entries_are_looked_up_in_the_event_loop(
    hass: HomeAssistant, gateway: FakeGateway, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Worker threads only handle the file and its data."""
    jobs, entry_id, backup_id = await _gateway_backup(hass, gateway)
    threads = []
    look_up = jobs._entry_of

    def note(eurid: str | None) -> str | None:
        threads.append(threading.get_ident())
        return look_up(eurid)

    monkeypatch.setattr(jobs, "_entry_of", note)
    shown = await jobs.async_gateway_show(backup_id, PASSWORD)
    assert shown["source"] == entry_id
    assert threads == [threading.get_ident()]


async def test_plain_reads_keep_the_timeout_of_the_client(hass: HomeAssistant) -> None:
    """With a longer one the client takes them for radio reads.

    Those are not sent again when the gateway has closed an idle connection.
    """
    coordinator: Any = SimpleNamespace(
        client=SimpleNamespace(async_get=AsyncMock()), unloaded=False, outages=0
    )
    await manager._GatewayReader(hass, coordinator).get("/devices")
    coordinator.client.async_get.assert_awaited_once_with(
        "/devices", timeout=REQUEST_TIMEOUT
    )


async def test_a_gateway_backup_opens_while_the_entry_is_not_loaded(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    """A gateway that is not loaded is not asked, and nothing counts as missing."""
    jobs, entry_id, backup_id = await _gateway_backup(hass, gateway)
    await hass.config_entries.async_unload(entry_id)
    gateway.requests.clear()
    shown = await jobs.async_gateway_show(backup_id, PASSWORD)
    assert [d["present_on"] for d in shown["devices"]] == [[]]
    assert shown["unreachable"] == [entry_id] and gateway.requests == []
    assert shown["source"] == entry_id


async def test_a_gateway_that_goes_away_meanwhile_does_not_keep_a_backup_shut(
    hass: HomeAssistant, gateway: FakeGateway, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its entry was still loaded when the list of gateways was made."""
    jobs, entry_id, backup_id = await _gateway_backup(hass, gateway)
    gateways = jobs.gateways()
    await hass.config_entries.async_unload(entry_id)
    monkeypatch.setattr(jobs, "gateways", lambda: gateways)
    shown = await jobs.async_gateway_show(backup_id, PASSWORD)
    assert shown["unreachable"] == [entry_id]


async def test_an_answer_without_devices_does_not_mean_that_all_are_missing(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    """Like the backup itself, the page needs a list."""
    jobs, entry_id, backup_id = await _gateway_backup(hass, gateway)
    gateway.responses["/devices"] = {"header": {"httpStatus": 200}}
    shown = await jobs.async_gateway_show(backup_id, PASSWORD)
    assert shown["unreachable"] == [entry_id]


async def test_a_backup_names_the_gateway_it_came_from(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    """With two gateways the page compares with the right one, without its ID."""
    other = FakeGateway(eurid="AABB0022", password="AABB0022")
    await other.start()
    try:
        await setup_bridge(hass, other)
        await setup_bridge(hass, gateway)
        first, second = hass.config_entries.async_entries("opus_greennet")
        gateway.devices = [{"deviceId": DEVICE}]
        jobs, entry_id = BackupManager(hass), second.entry_id
        jobs.async_gateway_create(entry_id, PASSWORD, radio=False)
        backup_id = (await _finish(jobs))["result"]["backup_id"]
        other.requests.clear()
        shown = await jobs.async_gateway_show(backup_id, PASSWORD)
        assert shown["source"] == entry_id != first.entry_id
        # The one that has nothing to do with it is not asked.
        assert other.requests == []
        assert [d["present_on"] for d in shown["devices"]] == [[entry_id]]
        assert gateway.eurid not in json.dumps(shown)
        await hass.config_entries.async_remove(entry_id)
        shown = await jobs.async_gateway_show(backup_id, PASSWORD)
        assert shown["source"] is None
        # The other gateway can still be chosen; the page does not do it itself.
        assert shown["compared"] == shown["unreachable"] == []
        other.requests.clear()
        shown = await jobs.async_gateway_show(backup_id, PASSWORD, first.entry_id)
        assert shown["compared"] == [first.entry_id] and other.requests
        assert [d["present_on"] for d in shown["devices"]] == [[]]
    finally:
        await other.stop()


async def test_only_gateways_in_use_are_listed_with_their_real_state(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    """An ignored one is left out, and one without power is not connected."""
    entry = await setup_bridge(hass, gateway)
    await hass.config_entries.flow.async_init(
        "opus_greennet",
        context={"source": SOURCE_IGNORE},
        data={"unique_id": "AABB0099", "title": "Ignored"},
    )
    assert len(hass.config_entries.async_entries("opus_greennet")) == 2
    jobs = BackupManager(hass)
    entry.runtime_data.coordinator._set_gateway_available(False)
    (shown,) = jobs.gateways()
    assert (shown["loaded"], shown["available"]) == (True, False)


async def test_an_error_text_does_not_show_the_id_of_the_gateway(
    hass: HomeAssistant, gateway: FakeGateway, caplog: pytest.LogCaptureFixture
) -> None:
    """It is the factory password, and people copy the log into an issue."""
    caplog.set_level("DEBUG", logger=errors.__name__)
    entry = await setup_bridge(hass, gateway)
    gateway.responses["/devices/states"] = {
        "header": {"httpStatus": 500, "message": f"{gateway.eurid} is busy"}
    }
    jobs = BackupManager(hass)
    jobs.async_gateway_create(entry.entry_id, PASSWORD, radio=False)
    job = await _finish(jobs)
    assert job["result"]["errors"] == 1
    assert "<gateway-id> is busy" in "\n".join(job["lines"])
    assert gateway.eurid not in json.dumps(job)
    logged = [r.getMessage() for r in caplog.records if r.name == errors.__name__]
    assert "<gateway-id> is busy" in logged[0]
    assert all(r.exc_info is None for r in caplog.records if r.name == errors.__name__)


@pytest.mark.parametrize("radio", [False, True])
async def test_half_an_emoji_does_not_cost_the_backup(
    hass: HomeAssistant, gateway: FakeGateway, radio: bool
) -> None:
    """A name that was cut off in the middle of a character."""
    gateway.devices.append(
        device_object(
            "FEF00001",
            "D2-01-0E",
            friendly_id="Lamp \ud83d",
            linkTables={"inbound": []},
        )
    )
    entry = await setup_bridge(hass, gateway)
    jobs = BackupManager(hass)
    jobs.async_gateway_create(entry.entry_id, PASSWORD, radio=radio)
    job = await _finish(jobs)
    assert job["state"] == "done", job
    # Home Assistant could not send it otherwise, and the page would wait forever.
    assert json.dumps(job, ensure_ascii=False).encode()
    assert ("Lamp:" in "\n".join(job["lines"])) is radio
    shown = await jobs.async_gateway_show(job["result"]["backup_id"], PASSWORD)
    assert "Lamp" in [device["name"] for device in shown["devices"]]


# -- reading the gateway -------------------------------------------------------------


class _Gateway:
    """Answers with the given documents; anything else fails."""

    def __init__(self, documents: dict[str, Any]) -> None:
        self.documents = documents
        self.asked: list[str] = []

    async def get(self, path: str, *, timeout: float = 15.0, query: str = "") -> Any:
        key = path + (f"?{query}" if query else "")
        self.asked.append(key)
        if key not in self.documents:
            raise gateway_engine.GatewayError(f"{key}: down")
        return self.documents[key]


async def _read(documents: dict[str, Any]) -> tuple[dict[str, Any], _Gateway]:
    gateway = _Gateway({"/system/info": {}, **documents})
    backup = await gateway_engine.read_gateway(
        gateway, radio=True, progress=lambda _: None, pause=AsyncMock()
    )
    return backup, gateway


async def test_an_odd_device_list_is_an_error_not_an_empty_gateway() -> None:
    """An empty backup would look like a gateway without devices."""
    with pytest.raises(gateway_engine.GatewayError, match="no device list"):
        await _read({"/devices": {"devices": {}}})


async def test_a_backup_does_not_need_the_system_information() -> None:
    """Only the device list is required."""
    gateway = _Gateway({"/devices": {"devices": []}, "/devices/states": {}})
    backup = await gateway_engine.read_gateway(
        gateway, radio=False, progress=lambda _: None
    )
    assert backup["system_info"] is None
    assert [error["path"] for error in backup["errors"]] == ["/system/info"]


async def test_wrapped_devices_are_saved_and_odd_ones_counted() -> None:
    """Nothing is left out of a backup without a word."""
    entries = [{"device": {"deviceId": DEVICE}}, {"device": 1}, "x", {"deviceId": "1"}]
    backup, _ = await _read({"/devices": {"devices": entries}, "/devices/states": {}})
    assert backup["devices"] == [{"deviceId": DEVICE}]
    assert backup["errors"][0] == {
        "path": "/devices",
        "error": "3 entries without a valid device ID left out",
    }


async def test_optional_documents_may_fail() -> None:
    """States, heating zones and calendars are noted and the rest is saved."""
    actuator = {"deviceId": "0000AA01", "linkTables": {"inbound": []}}
    documents: dict[str, Any] = {
        "/devices": {"devices": [actuator]},
        "/devices/0000AA01/configuration": {"configuration": {"parameters": []}},
        "/devices/0000AA01/linkTables": {"linkTables": {}},
    }
    backup, gateway = await _read(documents)
    # The device has no repeater, so it is not asked for one.
    assert not any("repeaterState" in path for path in gateway.asked)
    assert backup["radio_reads"]["0000AA01"]["configuration"] == {
        "configuration": {"parameters": []}
    }
    assert backup["states"] is None and backup["calendars"] == {}
    failed = [error["path"] for error in backup["errors"]]
    assert failed == ["/devices/states", "/devices?category=Heating"]

    documents["/devices?category=Heating"] = {"devices": []}
    backup, _ = await _read(documents)
    assert [error["path"] for error in backup["errors"]] == ["/devices/states"]

    documents["/devices?category=Heating"] = {"devices": [{"deviceId": "0000CC03"}]}
    backup, _ = await _read(documents)
    assert backup["errors"][-1]["path"] == "/devices/0000CC03/calendar"
    assert backup["calendars"] == {}


@pytest.mark.parametrize(
    ("device", "missing"),
    [
        ({"eeps": [{"eep": "D2-05-02"}, {"eep": "f6-02-01"}]}, False),
        ({"eeps": [{"eep": "D2-05-02"}, {"eep": "D1-6C-00"}]}, False),
        ({"eeps": [{"eep": "d1-6c-00"}, {"eep": "D2-05-02"}]}, False),
        ({"eeps": [{"eep": "D1-6C-00"}]}, True),
        ({"eeps": [{"eep": "D2-01-03"}, {"eep": "D1-6C-00"}]}, True),
        ({"eeps": [{"eep": "D2-05-FF"}, {"eep": "D1-6C-00"}]}, True),
        ({"eeps": [{"eep": "D2-05-02"}, {"eep": "D1-6C-01"}]}, True),
        ({"eeps": [{"eep": "D2-05-02"}, {"eep": "D1-6C-00"}, None]}, True),
        (
            {"eeps": [{"eep": e} for e in ("D2-05-02", "D1-6C-00", "D1-4B-05")]},
            True,
        ),
        ({"eeps": [{"eep": "D2-01-03"}, {"eep": "D1-4B-05"}]}, True),
        ({"eeps": [{"eep": "F6-"}]}, True),
        ({"eeps": [{"eep": "D2-05-FF"}]}, True),
        ({"eeps": [{"eep": "D2-01-03"}, None]}, True),
        ({"eeps": [{"eep": "FF-00-01"}]}, True),
        ({"eeps": [{}]}, True),
        ({}, True),
        ({"deviceId": "1"}, True),
    ],
)
async def test_a_failed_question_for_heating_zones_counts_if_there_can_be_one(
    device: dict[str, Any], missing: bool
) -> None:
    """Firmware 1.21.31 answers it with status 500 on a gateway without a zone."""
    devices = [
        {"deviceId": "0000AA01"} | device,
        # The gateway itself, as some firmware lists it.
        {"deviceId": "A1B2C3D4", "operable": False},
    ]
    documents = {
        "/system/info": {"systemInfo": {"eurid": "A1B2C3D4"}},
        "/devices": {"devices": devices},
        "/devices/states": {"states": []},
    }
    backup, gateway = await _read(documents)
    assert gateway.asked[-1] == "/devices?category=Heating"
    failed = [error["path"] for error in backup["errors"]]
    assert ("/devices?category=Heating" in failed) is missing
    outcome, line = gateway_engine.report(backup)
    assert (outcome, "Heating" in line) == (
        ("incomplete", True) if missing else ("successful", False)
    )


@pytest.mark.parametrize("answer", [{}, {"header": {"httpStatus": 201}}, "", None])
async def test_an_answer_without_content_is_noted_as_missing(answer: Any) -> None:
    """A device that has not answered yet does not count as read."""
    actuator = {"deviceId": "0000AA01", "linkTables": {"inbound": []}}
    zones = {"devices": [{"deviceId": "0000CC03"}]}
    documents: dict[str, Any] = {
        "/devices": {"devices": [actuator]},
        "/devices/states": {},
        "/devices?category=Heating": zones,
        "/devices/0000AA01/configuration": answer,
        "/devices/0000AA01/linkTables": {"other": 1},
        "/devices/0000CC03/calendar": answer,
    }
    backup, _ = await _read(documents)
    assert backup["errors"] == [
        {"path": f"/devices/{path}", "error": "The answer holds no data."}
        for path in (
            "0000AA01/configuration",
            "0000AA01/linkTables",
            "0000CC03/calendar",
        )
    ]
    assert backup["radio_reads"].get("0000AA01", {}) == {}
    assert backup["calendars"] == {}


def test_the_summary_lists_every_error() -> None:
    """The page counts them all, so the log has to show them all."""
    errors = [{"path": f"/devices/{number}", "error": "x"} for number in range(30)]
    lines = gateway_engine.summary({"devices": [], "errors": errors})
    assert lines[-32:-1] == ["Errors: 30", *(f"  /devices/{n}: x" for n in range(30))]


def test_the_summary_tells_a_plain_backup_from_a_full_one() -> None:
    """Errors are listed, and a backup without radio reads says so."""
    errors = [{"path": "/devices/states", "error": "down"}]
    lines = gateway_engine.summary({"devices": [], "radio": False, "errors": errors})
    assert "Radio readout: not done (gateway cache only)" in lines
    assert "States: no" in lines
    assert lines[-3:-1] == ["Errors: 1", "  /devices/states: down"]
    assert lines[-1] == "Result: incomplete. Missing: /devices/states"


# -- comparing and writing one device ------------------------------------------------


def _saved(**changes: Any) -> SavedDevice:
    fields: dict[str, Any] = {
        "device_id": DEVICE,
        "name": "Lamp",
        "location": "Bath",
        "eep": "D2-01-0E",
        "actuator": True,
        "parameters": {},
        "links": {"inbound": [], "outbound": []},
        **changes,
    }
    return SavedDevice(**fields)


PRESENT = {
    "deviceId": DEVICE,
    "friendlyId": "Lamp",
    "location": "Bath",
    "eeps": [{"eep": "D2-01-0E"}],
}


def _settings(**values: Any) -> dict[str, Any]:
    rows = [{"key": key, "value": value} for key, value in values.items()]
    return {"configuration": {"parameters": rows}}


def _coordinator(**answers: Any) -> Any:
    """Return a coordinator that answers with the given documents or errors."""
    names = (
        "async_read_and_show_settings",
        "async_get_device_parameters",
        "async_get_device_link_tables",
        "async_rename_gateway_device",
        "async_set_device_configuration",
        "async_set_device_link_tables",
    )
    mocks = {}
    for name in names:
        answer = answers.get(name.removeprefix("async_"))
        failed = isinstance(answer, Exception)
        mocks[name] = (
            AsyncMock(side_effect=answer) if failed else AsyncMock(return_value=answer)
        )
    # The gateway lists the device without links of its own.
    client = SimpleNamespace(
        async_get=AsyncMock(return_value={"device": {"deviceId": DEVICE}})
    )
    return SimpleNamespace(
        hass=None, mask_gateway_identifiers=str, client=client, **mocks
    )


def test_the_summary_survives_odd_devices() -> None:
    """The file is written already; it has to open again."""
    devices = [{"eeps": ["D2-01-01"], "configuration": []}, {"eeps": {}}]
    lines = gateway_engine.summary({"devices": devices})
    assert "Profiles: 2 x ?" in lines


def test_a_radio_read_wins_only_if_it_read_something() -> None:
    """An empty answer is "not read" and does not hide what the gateway knew."""
    link = {"deviceId": "FEF00001"}
    device = {
        "deviceId": DEVICE,
        "friendlyId": 123,
        "location": " ",
        "repeaterState": "off",
        "linkTables": {"inbound": [link]},
    }
    backup: dict[str, Any] = {"devices": [device], "radio_reads": {}}
    for read, links, repeater in (
        ({"linkTables": {"linkTables": {}}}, [link], "off"),
        ({"linkTables": {"linkTables": {"outbound": []}}}, [], "off"),
        ({"repeaterState": {"repeaterState": "level_1"}}, [link], "level_1"),
    ):
        backup["radio_reads"][DEVICE] = read
        saved = saved_devices(backup)[DEVICE]
        assert (saved.links["inbound"], saved.repeater) == (links, repeater)
        assert (saved.name, saved.location) == ("123", None)


NO_ROOM = {**PRESENT, "location": "Raum<unbenannt>"}


def test_the_name_for_no_room_is_no_room_in_a_backup() -> None:
    """The file keeps what the gateway sent, only the page does not show it."""
    backup = {"devices": [NO_ROOM]}
    assert saved_devices(backup)[DEVICE].location is None
    assert gateway_engine.device_label(NO_ROOM) == "Lamp"
    for device, count in ((PRESENT, 1), (NO_ROOM, 0)):
        text = "\n".join(gateway_engine.summary({"devices": [device]}))
        assert f"with room {count}," in text


@pytest.mark.parametrize(
    ("saved", "present", "told"),
    [(None, NO_ROOM, False), ("Bath", NO_ROOM, True), ("Bath", PRESENT, False)],
)
async def test_the_name_for_no_room_is_never_to_be_set_by_hand(
    saved: str | None, present: dict[str, Any], told: bool
) -> None:
    device = _saved(location=saved, actuator=False)
    plan = await gateway_restore.async_plan(_coordinator(), device, present)
    assert ("location" in plan.manual) is told
    room = None if present is NO_ROOM else "Bath"
    assert plan.present["location"] == ("Room", room)


def test_no_channel_hides_the_settings_of_another_one() -> None:
    """Both channels of a switch have a timer."""
    rows = [("timer", 1), (5, 0), ("channel", 1), ("timer", 2)]
    rows.append(("lastVerticalMovementTime", 3))
    parameters = [{"key": key, "value": value} for key, value in rows]
    device = {"deviceId": DEVICE, "configuration": {"parameters": parameters}}
    saved = saved_devices({"devices": [device]})[DEVICE]
    assert saved_values(saved)["settings"] == ["Timer: 1", "Timer (channel 1): 2"]


def test_a_device_without_a_valid_id_is_left_out_of_the_list() -> None:
    """Its ID would end up in a path of the gateway."""
    devices = [{"deviceId": "../x"}, PRESENT]
    assert list(saved_devices({"devices": devices})) == [DEVICE]


async def test_only_a_button_nobody_knows_is_pointed_out() -> None:
    """The gateway itself can be linked like a button, and it is no stranger."""
    gateway, stranger, known = (
        {"deviceId": f"FEF0000{number}", "eep": "F6-02-01"} for number in (5, 6, 7)
    )
    empty: dict[str, Any] = {"inbound": [], "outbound": []}
    coordinator = _coordinator(get_device_link_tables={"linkTables": empty})
    coordinator.eag_id = gateway["deviceId"].lower()
    links = {**empty, "inbound": [gateway, stranger, known]}
    plan = await gateway_restore.async_plan(
        coordinator, _saved(links=links), PRESENT, known={known["deviceId"]}
    )
    assert plan.tables is not None and len(plan.tables["inbound"]) == 3
    (note,) = plan.notes
    assert "…0006" in note
    assert "…0005" not in note and "…0007" not in note


def test_a_link_without_parameters_is_written_without_them() -> None:
    """Nothing is added that the backup does not hold."""
    link = {"deviceId": "FEF00001", "eep": "D2-01-0E"}
    merged, _, manual = gateway_restore.merge_links([], [link])
    assert merged == [link] and not manual


async def test_a_sensor_is_left_to_the_user() -> None:
    """It sleeps, so its settings are not read over the radio."""
    coordinator = _coordinator()
    saved = _saved(actuator=False, parameters={"interval": 5})
    plan = await gateway_restore.async_plan(coordinator, saved, PRESENT)
    assert not plan.changes and "sensor" in plan.manual["settings"]
    plan = await gateway_restore.async_plan(
        coordinator, _saved(actuator=False), PRESENT
    )
    assert not (plan.changes or plan.manual or plan.errors)
    coordinator.async_read_and_show_settings.assert_not_called()


async def test_a_device_that_is_not_ready_yet_is_left_alone() -> None:
    """The gateway lists it already, but answers 404 when asked for it."""
    coordinator = _coordinator()
    now = {**PRESENT, "operable": False, "friendlyId": "Other"}
    plan = await gateway_restore.async_plan(coordinator, _saved(name="Saved"), now)
    assert not plan.changes and plan.name is None
    assert "still reading in" in plan.errors[0]
    coordinator.async_read_and_show_settings.assert_not_called()


async def test_a_device_without_saved_settings_is_not_asked_for_them() -> None:
    """Nothing to compare means no radio traffic."""
    coordinator = _coordinator()
    plan = await gateway_restore.async_plan(coordinator, _saved(), PRESENT)
    assert not (plan.changes or plan.manual or plan.errors)
    coordinator.async_read_and_show_settings.assert_not_called()
    coordinator.async_get_device_link_tables.assert_not_called()


async def test_equal_settings_need_no_list_of_allowed_values() -> None:
    """The second radio read is saved when nothing differs."""
    coordinator = _coordinator(read_and_show_settings=_settings(timer=5))
    saved = _saved(parameters={"timer": 5, "lastVerticalMovementTime": 9})
    plan = await gateway_restore.async_plan(coordinator, saved, PRESENT)
    assert not (plan.changes or plan.manual or plan.errors)
    coordinator.async_get_device_parameters.assert_not_called()


async def test_only_allowed_and_really_different_values_are_written() -> None:
    """Rounding by the device is no difference, an unknown value no write."""
    coordinator = _coordinator(
        read_and_show_settings=_settings(
            ledColor="red", timer=5.0, rampingTime=1.0, dimmerMode="a"
        ),
        get_device_parameters={
            "parameters": [
                {"key": "ledColor", "values": [{"value": "red"}, {"value": "green"}]},
                {
                    "key": "timer",
                    "values": [{"range": {"min": 0, "max": 9, "step": 0.5}}],
                },
                {"key": "rampingTime", "values": [{"range": {"min": 0, "max": 9}}]},
                {"key": "dimmerMode", "values": [{"value": "a"}]},
            ]
        },
    )
    parameters = {
        "ledColor": "green",
        "timer": 5.1,
        "rampingTime": 2.0,
        "dimmerMode": "b",
        "gone": 1,
    }
    plan = await gateway_restore.async_plan(
        coordinator, _saved(parameters=parameters), PRESENT
    )
    assert plan.parameters == {"ledColor": "green", "rampingTime": 2.0}
    assert list(plan.changes.values()) == [
        "LED colour: Red → Green",
        "Dimming ramp: 1.0 → 2.0",
    ]
    assert [line.split(":")[0] for line in plan.manual.values()] == [
        "Dimming mode = b",
        "gone = 1",
    ]


async def test_settings_of_single_channels_are_left_to_the_user() -> None:
    """A written value would not say which channel it is for."""
    rows = [("timer", 1), ("channel", 1), ("timer", 2)]
    parameters = [{"key": key, "value": value} for key, value in rows]
    coordinator = _coordinator(
        read_and_show_settings={"configuration": {"parameters": parameters}},
        get_device_parameters={"parameters": []},
    )
    saved = _saved(parameters={"timer": 1, "timer#1": 5})
    plan = await gateway_restore.async_plan(coordinator, saved, PRESENT)
    assert plan.parameters == {} and not plan.errors
    (line,) = plan.manual.values()
    assert line.startswith("Timer (channel 1) = 5: the device has settings for each")


async def test_a_side_the_device_did_not_name_is_not_sent_empty() -> None:
    """It is unknown, so it is only sent when a saved link is added."""
    coordinator = _coordinator(
        get_device_link_tables={"linkTables": {"outbound": [LINK]}}
    )
    present = {"device": {**PRESENT, "linkTables": {}}}
    coordinator.client = AsyncMock(async_get=AsyncMock(return_value=present))
    for inbound, sides in (([LINK], {"inbound", "outbound"}), ([], {"outbound"})):
        links = {"inbound": inbound, "outbound": [{**LINK, "deviceId": "FEF00002"}]}
        saved = _saved(links=links)
        plan = await gateway_restore.async_plan(coordinator, saved, PRESENT)
        assert plan.tables is not None and plan.tables.keys() == sides


async def test_what_a_device_does_not_answer_stays_open() -> None:
    """Settings and links on their own; the name is known without the radio."""
    down = OpusConnectionError("down")
    coordinator = _coordinator(read_and_show_settings=down, get_device_link_tables=down)
    coordinator.available, coordinator.client = True, AsyncMock()
    coordinator.client.async_get.return_value = {"device": PRESENT}
    links = {"inbound": [LINK], "outbound": []}
    saved = _saved(name="Saved", parameters={"timer": 5}, links=links)
    plan = await gateway_restore.async_plan(coordinator, saved, PRESENT)
    assert plan.writes == ("Saved", {}, None) and not plan.errors
    assert plan.open == {
        "settings": "Settings cannot be read: The gateway does not answer.",
        "links": "Links cannot be read: The gateway does not answer.",
    }
    # What is open already is not asked again.
    coordinator.async_read_and_show_settings.reset_mock()
    again = await gateway_restore.async_plan(
        coordinator, saved, PRESENT, skip=plan.open
    )
    assert again.open == plan.open
    coordinator.async_read_and_show_settings.assert_not_called()


async def test_only_what_was_planned_is_sent() -> None:
    """Each part of a plan is written on its own."""
    calls = {
        "name": "async_rename_gateway_device",
        "parameters": "async_set_device_configuration",
        "tables": "async_set_device_link_tables",
    }
    values: dict[str, Any] = {
        "name": "Lamp",
        "parameters": {"timer": 5},
        "tables": {"inbound": [LINK], "outbound": []},
    }
    for part, wanted in calls.items():
        table = {"inbound": [], "outbound": []}
        coordinator = _coordinator(get_device_link_tables={"linkTables": table})
        plan = DevicePlan(DEVICE, "Lamp", links=table, **{part: values[part]})
        assert await gateway_restore.async_apply(coordinator, plan, print) == []
        sent = {name for name in calls.values() if getattr(coordinator, name).called}
        assert sent == {wanted}


# -- third review --------------------------------------------------------------------


@pytest.mark.parametrize("path", ["/devices", "/system/info"])
async def test_a_reload_during_a_backup_ends_it(
    hass: HomeAssistant, gateway: FakeGateway, path: str
) -> None:
    """Each further read would fail, and an almost empty backup would look done."""
    entry = await setup_bridge(hass, gateway)
    jobs = BackupManager(hass)
    unloaded = False

    async def unload(method: str, requested: str, body: Any) -> None:
        nonlocal unloaded
        if requested == path and not unloaded:
            unloaded = True
            entry.runtime_data.coordinator._unloaded = True

    gateway.on_request = unload
    # Alone it would only be noted.
    gateway.status["/system/info"] = 502
    jobs.async_gateway_create(entry.entry_id, PASSWORD, radio=False)
    job = await _finish(jobs)
    assert job["state"] == "failed" and "Please start again." in job["error"]
    assert not jobs.store.folder.exists()


@pytest.mark.parametrize(
    "damage",
    [
        {"radio": True, "radio_reads": ["x"]},
        {"radio": True, "calendars": 5},
        {"radio": True, "radio_reads": {"a": None}},
    ],
)
async def test_odd_content_is_called_damaged(
    hass: HomeAssistant, damage: dict[str, Any]
) -> None:
    """Whoever wrote the file: the page says more than "unknown error"."""
    content = {
        "format": gateway_engine.FORMAT_NAME,
        "version": gateway_engine.FORMAT_VERSION,
        "devices": [],
        **damage,
    }
    jobs = BackupManager(hass)
    data = store.encrypt(json.dumps(content).encode(), PASSWORD)
    with pytest.raises(BackupFileError, match="gateway backup is damaged"):
        await jobs.async_gateway_show(jobs.store.write("gateway", data), PASSWORD)


def test_an_unfinished_file_is_removed_later(tmp_path: Path) -> None:
    """Not a new one, which another upload may be writing, and nothing foreign."""
    backups = BackupStore(tmp_path)
    old, new = (
        tmp_path / f"gateway-20260101-000000-{end}.part" for end in ("aaaa", "bbbb")
    )
    foreign = tmp_path / "notes.part"
    for file in (old, new, foreign):
        file.write_bytes(b"x")
    for file in (old, foreign):
        os.utime(file, (0, 0))
    backups.write("ha", b"data")
    assert not old.exists() and new.exists() and foreign.exists()


def test_no_backup_takes_the_place_of_another(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The random end of the name can be the same."""
    ends = iter(["aaaa", "aaaa", "bbbb"])
    monkeypatch.setattr(store.secrets, "token_hex", lambda _: next(ends))
    backups = BackupStore(tmp_path)
    made = datetime(2026, 1, 1)
    ids = [backups.write("ha", data, made) for data in (b"1", b"2")]
    assert [backups.read(backup_id) for backup_id in ids] == [b"1", b"2"]


@pytest.mark.parametrize(
    ("current", "saved", "allowed", "written"),
    [
        # Both can be written, or only the one that does no harm.
        ((50, 60), (70, 80), ("lowerLimit", "upperLimit"), (70, 80)),
        ((50, 60), (55, 80), ("lowerLimit",), (55, None)),
        # The upper limit cannot be written, and the lower one would be above it.
        ((50, 60), (70, 80), ("lowerLimit",), (None, None)),
        ((70, 80), (50, 60), ("upperLimit",), (None, None)),
        # It was like that before, and it gets better.
        ((80, 50), (60, 70), ("lowerLimit",), (60, None)),
        # Saved like this together.
        ((50, 60), (80, 70), ("lowerLimit", "upperLimit"), (80, 70)),
    ],
)
async def test_two_limits_are_not_written_against_each_other(
    current: tuple[int, int],
    saved: tuple[int, int],
    allowed: tuple[str, ...],
    written: tuple[int | None, int | None],
) -> None:
    """The user sets both if only one of them could be written."""
    keys = ("lowerLimit", "upperLimit")
    values = [{"range": {"min": 0, "max": 100, "step": 1}}]
    coordinator = _coordinator(
        read_and_show_settings=_settings(**dict(zip(keys, current, strict=True))),
        get_device_parameters={
            "parameters": [{"key": key, "values": values} for key in allowed]
        },
    )
    device = _saved(parameters=dict(zip(keys, saved, strict=True)))
    plan = await gateway_restore.async_plan(coordinator, device, PRESENT)
    assert plan.parameters == {
        key: value for key, value in zip(keys, written, strict=True) if value
    }
    texts = " ".join(plan.manual.values())
    assert len(plan.changes) + len(plan.manual) == 2
    assert ("does not go together" in texts) is (written == (None, None))


@pytest.mark.parametrize("number", ["NaN", "-Infinity", "1e999", "9" * 5000])
def test_an_impossible_number_counts_as_no_value(number: str) -> None:
    """It could not be compared with what the device has."""
    text = (
        f'{{"format": "{gateway_engine.FORMAT_NAME}", "version": 1, "devices": ['
        f'{{"deviceId": "{DEVICE}", "configuration": {{"parameters": ['
        f'{{"key": "timer", "value": {number}}}, {{"key": "a", "value": 1.5}}]}}}}]}}'
    )
    backup = gateway_engine.decode_backup(text.encode())
    assert saved_devices(backup)[DEVICE].parameters == {"a": 1.5}


@pytest.mark.parametrize("profile", [None, "invalid"])
async def test_restore_requires_a_known_profile(profile: str | None) -> None:
    """Two missing or malformed profiles do not establish a match."""
    coordinator = _coordinator()
    saved = _saved(eep=profile, name="Saved")
    present = {**PRESENT, "eeps": [{"eep": profile}]}
    plan = await gateway_restore.async_plan(coordinator, saved, present)
    assert plan.errors and not plan.changes
    coordinator.async_read_and_show_settings.assert_not_called()
