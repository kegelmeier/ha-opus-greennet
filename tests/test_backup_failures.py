"""What the backup page does when Home Assistant, a file or the gateway fails."""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from homeassistant.auth.models import User
from homeassistant.components.frontend import async_panel_exists
from homeassistant.config_entries import SIGNAL_CONFIG_ENTRY_CHANGED, ConfigEntryChange
from homeassistant.core import HomeAssistant
from homeassistant.helpers.dispatcher import async_dispatcher_send

from custom_components.opus_greennet.config_backup import (
    PANEL_URL_PATH,
    gateway_engine,
    manager,
    store,
)
from custom_components.opus_greennet.config_backup.manager import (
    BackupManager,
    JobError,
)
from custom_components.opus_greennet.config_backup.saved_device import (
    saved_devices,
)
from custom_components.opus_greennet.config_backup.store import (
    BackupFileError,
    BackupStore,
)
from tests.fake_gateway import FakeGateway
from tests.ha_helpers import setup_bridge
from tests.test_config_backup import (
    DEVICE,
    PASSWORD,
    _finish,
    _gateway_backup,
    admin,
)

__all__ = ["admin"]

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


# -- jobs --------------------------------------------------------------------------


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
    with pytest.raises(JobError, match="already running"):
        jobs._start("create", work)
    with pytest.raises(JobError, match="Nothing can be deleted"):
        await jobs.async_delete("gateway-20260101-000000-abcd")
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
    assert (await _finish(jobs))["lines"] == ["0", "1"]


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
        files.write(b"{}")
    assert list(files.folder.iterdir()) == []


def test_a_file_with_the_wrong_ending_is_not_listed(tmp_path: Path) -> None:
    """Only files that can also be opened again are offered."""
    files = BackupStore(tmp_path)
    (tmp_path / "gateway-20260101-000000-abcd.txt").write_text("x")
    assert files.describe_all() == []


def test_damaged_backups_are_refused() -> None:
    """The list of devices has to hold devices."""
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
    assert job["state"] == "failed" and job["error"].startswith("/devices: ")
    assert not jobs.store.folder.exists()


async def test_an_unexpected_read_error_is_logged_and_reported(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The backup carries on with other documents, whatever went wrong."""
    coordinator: Any = SimpleNamespace(client=SimpleNamespace())
    coordinator.client.async_get = AsyncMock(side_effect=ValueError("odd"))
    reader = manager._GatewayReader(coordinator)
    caplog.set_level("DEBUG")
    with pytest.raises(gateway_engine.GatewayError, match="/devices: odd"):
        await reader.get("/devices")
    assert "Gateway backup read failed" in caplog.text


async def test_a_gateway_backup_opens_while_the_entry_is_not_loaded(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    """A gateway that is not loaded is not asked."""
    jobs, entry_id, backup_id = await _gateway_backup(hass, gateway)
    await hass.config_entries.async_unload(entry_id)
    gateway.requests.clear()
    shown = await jobs.async_gateway_show(backup_id, PASSWORD)
    assert [d["present_on"] for d in shown["devices"]] == [[]]
    assert shown["unreachable"] == [] and gateway.requests == []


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


async def test_optional_documents_may_fail() -> None:
    """States, heating zones and calendars are noted and the rest is saved."""
    actuator = {"deviceId": "0000AA01", "linkTables": {"inbound": []}}
    documents: dict[str, Any] = {
        "/devices": {"devices": [actuator]},
        "/devices/0000AA01/configuration": "odd",
        "/devices/0000AA01/linkTables": {"linkTables": {}},
    }
    backup, gateway = await _read(documents)
    # The device has no repeater, so it is not asked for one.
    assert not any("repeaterState" in path for path in gateway.asked)
    assert backup["radio_reads"]["0000AA01"]["configuration"] == "odd"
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


def test_the_summary_tells_a_plain_backup_from_a_full_one() -> None:
    """Errors are listed, and a backup without radio reads says so."""
    errors = [{"path": "/devices/states", "error": "down"}]
    lines = gateway_engine.summary({"devices": [], "radio": False, "errors": errors})
    assert "Radio readout: not done (gateway cache only)" in lines
    assert "States: no" in lines
    assert lines[-2:] == ["Errors: 1", "  /devices/states: down"]


def test_a_device_without_a_valid_id_is_left_out_of_the_list() -> None:
    """Its ID would end up in a path of the gateway."""
    devices = [{"deviceId": "../x"}, {"deviceId": DEVICE}]
    assert list(saved_devices({"devices": devices})) == [DEVICE]
