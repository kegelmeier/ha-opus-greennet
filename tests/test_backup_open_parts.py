"""Tests for parts of a device that could not be read when it was brought back."""

from __future__ import annotations

import asyncio
import threading
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.json import json_bytes
from homeassistant.helpers.storage import Store

from custom_components.opus_greennet.api import (
    OpusApiError,
    OpusAuthError,
    OpusCertificateError,
    OpusPermissionError,
    OpusRateLimitedError,
    OpusResponseError,
    OpusSetupRequiredError,
    OpusTimeoutError,
)
from custom_components.opus_greennet.config_backup import gateway_restore
from custom_components.opus_greennet.config_backup.errors import (
    async_only_device_failed,
)
from custom_components.opus_greennet.config_backup.gateway_restore import (
    DevicePlan,
    async_apply,
)
from custom_components.opus_greennet.config_backup.manager import (
    BackupManager,
    JobError,
)
from custom_components.opus_greennet.config_backup.open_parts import OpenParts
from custom_components.opus_greennet.config_backup.saved_device import (
    SavedDevice,
    restore_label,
)
from custom_components.opus_greennet.config_backup.store import BackupFileError
from custom_components.opus_greennet.config_backup.texts import when_text
from custom_components.opus_greennet.const import DOMAIN
from tests.fake_gateway import FakeGateway
from tests.test_backup_restore_races import (  # noqa: F401
    PATH,
    Checked,
    _restore,
    checked,
)
from tests.test_config_backup import (
    DEVICE,
    LINK,
    NEW_LINK,
    PASSWORD,
    _finish,
    _gateway_backup,
    _learned_again,
    _writes,
)

LINKS = f"{PATH}/linkTables"


async def _check(
    manager: BackupManager, entry_id: str, backup_id: str
) -> tuple[str, dict[str, Any]]:
    check_id = manager.async_gateway_check(entry_id, backup_id, PASSWORD, [DEVICE])
    (plan,) = (await _finish(manager))["result"]["devices"]
    return check_id, plan


async def _open(manager: BackupManager) -> dict[str, Any]:
    opened = (await manager.async_info())["open"]
    assert isinstance(opened, dict)
    return opened


async def test_what_was_out_of_reach_is_written_later(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    """The page remembers it, also after a restart, until it has arrived."""
    manager, entry_id, backup_id = await _gateway_backup(hass, gateway)
    gateway.devices.append(_learned_again(gateway.eurid))
    gateway.status[LINKS] = 504
    check_id, plan = await _check(manager, entry_id, backup_id)
    assert len(plan["changes"]) == 2 and len(plan["open"]) == 1
    result = await _restore(manager, check_id)
    assert result["changes"] == plan["changes"] and not result["errors"]
    waiting = {backup_id: {entry_id: {DEVICE: ["links"]}}}
    assert await _open(manager) == waiting

    # Read, but not written yet.
    del gateway.status[LINKS]
    manager = BackupManager(hass)
    check_id, plan = await _check(manager, entry_id, backup_id)
    assert len(plan["changes"]) == 1 and not plan["open"]
    assert await _open(manager) == waiting
    gateway.requests.clear()
    result = await _restore(manager, check_id)
    assert result["changes"] == plan["changes"] and not result["errors"]
    assert _writes(gateway) == [("PUT", LINKS)]
    assert await _open(manager) == await _open(BackupManager(hass)) == {}


async def test_nothing_is_left_to_write_if_all_of_it_falls_silent(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    manager, entry_id, backup_id = await _gateway_backup(hass, gateway)
    device = _learned_again(gateway.eurid)
    device["friendlyId"] = "Rollo Süd"
    gateway.devices.append(device)
    check_id, plan = await _check(manager, entry_id, backup_id)
    assert len(plan["changes"]) == 2
    gateway.status |= {LINKS: 504, f"{PATH}/configuration": 504}
    result = await _restore(manager, check_id)
    assert result["changes"] == [] and result["errors"] == []
    assert len(result["open"]) == 2 and _writes(gateway) == []
    opened = await _open(manager)
    assert opened == {backup_id: {entry_id: {DEVICE: ["links", "settings"]}}}


async def test_what_cannot_be_read_back_is_not_claimed(
    gateway: FakeGateway,
    checked: Checked,  # noqa: F811
) -> None:
    """Sent, but the device fell silent: only the other parts are confirmed."""
    manager, _, check_id = checked

    async def silent(method: str, path: str, body: Any) -> None:
        if method == "GET" and ("PUT", LINKS) in _writes(gateway):
            gateway.status[LINKS] = 504

    gateway.on_request = silent
    result = await _restore(manager, check_id)
    assert len(result["changes"]) == 2 and result["open"] == []
    (error,) = result["errors"]
    assert error.startswith("Links cannot be read") and "not confirmed" in error
    (devices,) = (await _open(manager)).values()
    assert list(devices.values()) == [{DEVICE: ["links"]}]


@pytest.mark.parametrize("back", [False, True])
async def test_links_that_fall_silent_before_they_are_sent_stay_open(
    hass: HomeAssistant, gateway: FakeGateway, back: bool
) -> None:
    """Not sent, so neither refused by the device nor unconfirmed."""
    manager, entry_id, backup_id = await _gateway_backup(hass, gateway)
    gateway.devices.append(_learned_again(gateway.eurid))
    check_id, plan = await _check(manager, entry_id, backup_id)
    reads = 0

    async def silent(method: str, path: str, body: Any) -> None:
        nonlocal reads
        if path == LINKS:
            reads += 1
            gateway.status.pop(LINKS, None)
            if reads == 2 or (reads > 2 and not back):
                gateway.status[LINKS] = 504

    gateway.on_request = silent
    result = await _restore(manager, check_id)
    assert result["changes"] == plan["changes"][:2] and not result["errors"]
    assert len(result["open"]) == 1 and ("PUT", LINKS) not in _writes(gateway)
    assert await _open(manager) == {backup_id: {entry_id: {DEVICE: ["links"]}}}


@pytest.mark.parametrize("status", [403, 503])
async def test_trouble_of_the_gateway_before_sending_is_an_error(
    hass: HomeAssistant, gateway: FakeGateway, status: int
) -> None:
    """Not a silent device, and still not sent."""
    manager, entry_id, backup_id = await _gateway_backup(hass, gateway)
    gateway.devices.append(_learned_again(gateway.eurid))
    check_id, plan = await _check(manager, entry_id, backup_id)
    reads = 0

    async def refuse(method: str, path: str, body: Any) -> None:
        nonlocal reads
        if path == LINKS:
            reads += 1
            gateway.status.pop(LINKS, None)
            if reads == 2:
                gateway.status[LINKS] = status

    gateway.on_request = refuse
    result = await _restore(manager, check_id)
    # After a refused login the values cannot be read back either.
    assert result["changes"] == ([] if status == 403 else plan["changes"][:2])
    assert not result["open"]
    assert result["errors"][0].startswith("Links cannot be read")
    assert not any("Not accepted" in line for line in result["errors"])
    assert ("PUT", LINKS) not in _writes(gateway)


async def test_links_of_a_side_the_answer_leaves_out_are_not_lost(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    """The gateway replaces a list it gets, so an unnamed side stays alone."""
    manager, entry_id, backup_id = await _gateway_backup(hass, gateway)
    gateway.devices.append(_learned_again(gateway.eurid))
    entry = hass.config_entries.async_get_entry(entry_id)
    assert entry is not None
    outbound = {"linkTables": {"outbound": []}}
    with patch.object(
        entry.runtime_data.coordinator,
        "async_get_device_link_tables",
        AsyncMock(return_value=outbound),
    ):
        check_id, plan = await _check(manager, entry_id, backup_id)
        assert len(plan["changes"]) == 2 and "leaves out" in plan["open"][0]
        await _restore(manager, check_id)
    assert ("PUT", LINKS) not in _writes(gateway)


async def test_a_device_that_was_reset_gets_its_links_back(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    """The gateway may still list what it had before; that is named."""
    manager, entry_id, backup_id = await _gateway_backup(hass, gateway)
    device = _learned_again(gateway.eurid)
    gateway.devices.append(device)
    gateway.responses[f"GET {LINKS}"] = {
        "header": {"httpStatus": 200, "content": "linkTables"},
        "linkTables": {**device["linkTables"], "inbound": []},
    }
    check_id, plan = await _check(manager, entry_id, backup_id)
    assert not plan["open"] and any("add" in line for line in plan["changes"])
    (note,) = [line for line in plan["notes"] if "still lists" in line]
    assert NEW_LINK["deviceId"] in note and LINK["deviceId"] not in note
    await _restore(manager, check_id)
    (sent,) = [b for m, p, b in gateway.requests if (m, p) == ("PUT", LINKS)]
    assert sent["linkTables"]["inbound"] == [LINK]


@pytest.mark.parametrize(
    ("answer", "empty"),
    [
        ({"device": {"deviceId": DEVICE, "linkTables": {"outbound": []}}}, True),
        ({"device": {"deviceId": DEVICE, "linkTables": {"inbound": [LINK]}}}, False),
        ({"device": {"deviceId": DEVICE}}, False),
        ({}, False),
        (OpusTimeoutError("odd"), False),
    ],
)
async def test_an_unnamed_side_is_empty_only_if_the_gateway_agrees(
    answer: Any, empty: bool
) -> None:
    coordinator = MagicMock()
    coordinator.client.async_get = AsyncMock(side_effect=[answer])
    plan = DevicePlan(DEVICE, "Lampe")
    assert await gateway_restore._is_empty(coordinator, plan, "inbound") is empty


async def test_nothing_is_called_refused_that_was_not_sent(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    """Write access went off after the name was written."""
    manager, entry_id, backup_id = await _gateway_backup(hass, gateway)
    gateway.devices.append(_learned_again(gateway.eurid))
    check_id, plan = await _check(manager, entry_id, backup_id)
    entry = hass.config_entries.async_get_entry(entry_id)
    assert entry is not None
    coordinator = entry.runtime_data.coordinator

    async def switch_off(method: str, path: str, body: Any) -> None:
        if method == "POST":
            coordinator._write_access_allowed = lambda: False

    gateway.on_request = switch_off
    result = await _restore(manager, check_id)
    assert _writes(gateway) == [("POST", PATH)]
    assert result["changes"] == plan["changes"][:1] and len(result["errors"]) == 2
    assert not any("Not accepted" in line for line in result["errors"])


async def test_a_link_that_goes_missing_meanwhile_was_not_refused(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    manager, entry_id, backup_id = await _gateway_backup(hass, gateway)
    device = _learned_again(gateway.eurid)
    device["linkTables"]["inbound"] = [LINK]
    gateway.devices.append(device)
    check_id, plan = await _check(manager, entry_id, backup_id)
    assert len(plan["changes"]) == 2

    async def unlink(method: str, path: str, body: Any) -> None:
        if method == "POST":
            gateway.devices[0]["linkTables"]["inbound"] = []

    gateway.on_request = unlink
    result = await _restore(manager, check_id)
    assert result["changes"] == plan["changes"]
    (error,) = result["errors"]
    assert "different now, but not written" in error


@pytest.mark.parametrize("down", [False, True])
async def test_reminders_survive_a_restore_that_wrote_nothing(
    hass: HomeAssistant, gateway: FakeGateway, down: bool
) -> None:
    """The device moved since the check, or the gateway is out of reach."""
    manager, entry_id, backup_id = await _gateway_backup(hass, gateway)
    gateway.devices.append(_learned_again(gateway.eurid))
    gateway.status[LINKS] = 504
    await _check(manager, entry_id, backup_id)
    waiting = await _open(manager)
    del gateway.status[LINKS]
    check_id, _ = await _check(manager, entry_id, backup_id)
    assert await _open(manager) == waiting
    if down:
        gateway.status[PATH] = 500
    else:
        gateway.devices[0]["friendlyId"] = "Anders"
        gateway.status[f"{PATH}/configuration"] = 504
    result = await _restore(manager, check_id)
    assert not result["changes"] and result["errors"]
    # Nothing of what was about to be written has arrived.
    parts = ["links", "name", "settings"]
    assert await _open(manager) == {backup_id: {entry_id: {DEVICE: parts}}}


async def test_reminders_survive_a_failed_reading_back(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    manager, entry_id, backup_id = await _gateway_backup(hass, gateway)
    gateway.devices.append(_learned_again(gateway.eurid))
    gateway.status[LINKS] = 504
    await _check(manager, entry_id, backup_id)
    waiting = await _open(manager)
    del gateway.status[LINKS]
    check_id, _ = await _check(manager, entry_id, backup_id)

    async def fail(method: str, path: str, body: Any) -> None:
        if method == "GET" and ("PUT", LINKS) in _writes(gateway):
            gateway.status[PATH] = 500

    gateway.on_request = fail
    result = await _restore(manager, check_id)
    assert not result["changes"] and result["errors"]
    assert "Nothing is written" not in " ".join(result["errors"])
    assert await _open(manager) == waiting


async def test_a_check_of_a_deleted_backup_is_void(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    manager, entry_id, backup_id = await _gateway_backup(hass, gateway)
    gateway.devices.append(_learned_again(gateway.eurid))
    check_id, _ = await _check(manager, entry_id, backup_id)
    await manager.async_delete(backup_id)
    with pytest.raises(JobError):
        manager.async_gateway_restore(check_id)


async def test_failed_delete_requires_a_new_check(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    """A failed unlink releases the job slot but never revives a preview."""
    manager, entry_id, backup_id = await _gateway_backup(hass, gateway)
    gateway.devices.append(_learned_again(gateway.eurid))
    check_id, _ = await _check(manager, entry_id, backup_id)
    with (
        patch.object(manager.store, "delete", side_effect=OSError("read only")),
        pytest.raises(OSError, match="read only"),
    ):
        await manager.async_delete(backup_id)
    with pytest.raises(JobError):
        manager.async_gateway_restore(check_id)
    new_id, _ = await _check(manager, entry_id, backup_id)
    assert new_id != check_id
    assert _writes(gateway) == []


@pytest.mark.parametrize("cancel_request", [False, True])
async def test_nothing_is_written_while_the_backup_is_deleted(
    hass: HomeAssistant, gateway: FakeGateway, cancel_request: bool
) -> None:
    """Reject the previous check and any new check until deletion finishes."""
    manager, entry_id, backup_id = await _gateway_backup(hass, gateway)
    gateway.devices.append(_learned_again(gateway.eurid))
    check_id, _ = await _check(manager, entry_id, backup_id)
    started, finish = threading.Event(), threading.Event()
    delete = manager.store.delete

    def slow(key: str) -> None:
        started.set()
        assert finish.wait(10)
        delete(key)

    with patch.object(manager.store, "delete", side_effect=slow):
        deleting = hass.async_create_task(manager.async_delete(backup_id))
        try:
            assert await hass.async_add_executor_job(started.wait, 5)
            if cancel_request:
                deleting.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await deleting
            with pytest.raises(JobError):
                manager.async_gateway_restore(check_id)
            with pytest.raises(JobError):
                manager.async_gateway_check(entry_id, backup_id, PASSWORD, [DEVICE])
        finally:
            finish.set()
            await hass.async_block_till_done()
    if not cancel_request:
        await deleting
    assert not manager.running
    assert not (await manager.async_info())["backups"]
    assert _writes(gateway) == []


@pytest.mark.parametrize(
    ("state", "wrong"),
    [("WrongSecureCode", True), ("NoResponse", False), (None, False)],
)
async def test_a_wrong_secure_code_is_told_from_bad_reception(
    hass: HomeAssistant, gateway: FakeGateway, state: str | None, wrong: bool
) -> None:
    """Both end in a 502, but only bad reception passes by waiting."""
    manager, entry_id, backup_id = await _gateway_backup(hass, gateway)
    device = _learned_again(gateway.eurid)
    if state is not None:
        device["remanState"] = state
    gateway.devices.append(device)
    gateway.status |= {LINKS: 502, f"{PATH}/configuration": 502}
    check_id, plan = await _check(manager, entry_id, backup_id)
    assert len(plan["open"]) == 2 and not plan["errors"]
    assert plan["wrong_code"] is wrong
    result = await _restore(manager, check_id)
    assert len(result["open"]) == 2 and result["wrong_code"] is wrong


@pytest.mark.parametrize("answer", ["listed", "failed", "unnamed"])
async def test_a_wrong_code_that_the_check_itself_finds(
    hass: HomeAssistant, gateway: FakeGateway, answer: str
) -> None:
    """The gateway lists the outcome of its last attempt, so ask once more."""
    manager, entry_id, backup_id = await _gateway_backup(hass, gateway)
    device = _learned_again(gateway.eurid) | {"remanState": "SuccessfullQueried"}
    gateway.devices.append(device)
    gateway.status[LINKS] = 502

    async def refuse(method: str, path: str, body: Any) -> None:
        if path != LINKS:
            return
        if answer == "listed":
            device["remanState"] = "WrongSecureCode"
        elif answer == "failed":
            gateway.status[PATH] = 500
        else:
            device.pop("remanState", None)

    gateway.on_request = refuse
    _, plan = await _check(manager, entry_id, backup_id)
    assert len(plan["open"]) == 1 and not plan["errors"]
    assert plan["wrong_code"] is (answer == "listed")


@pytest.mark.parametrize("paths", [[LINKS], [LINKS, f"{PATH}/configuration"]])
async def test_a_wrong_code_since_the_check_is_named(
    hass: HomeAssistant, gateway: FakeGateway, paths: list[str]
) -> None:
    """What is written back tells the reason of now, not that of the check."""
    manager, entry_id, backup_id = await _gateway_backup(hass, gateway)
    device = _learned_again(gateway.eurid) | {"friendlyId": "Rollo Süd"}
    gateway.devices.append(device)
    check_id, plan = await _check(manager, entry_id, backup_id)
    assert not plan["open"] and plan["wrong_code"] is False
    device["remanState"] = "WrongSecureCode"
    gateway.status |= dict.fromkeys(paths, 502)
    result = await _restore(manager, check_id)
    assert len(result["open"]) == len(paths) and result["wrong_code"] is True


async def test_links_changed_meanwhile_and_silent_afterwards(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    manager, entry_id, backup_id = await _gateway_backup(hass, gateway)
    gateway.devices.append(_learned_again(gateway.eurid))
    check_id, plan = await _check(manager, entry_id, backup_id)
    reads = 0

    async def change(method: str, path: str, body: Any) -> None:
        nonlocal reads
        if path == LINKS:
            reads += 1
            if reads == 2:
                gateway.devices[0]["linkTables"] = {
                    "inbound": [{"deviceId": "0BADCAFE", "eep": "F6-02-01"}],
                    "outbound": [],
                }
            elif reads == 3:
                gateway.status[LINKS] = 504

    gateway.on_request = change
    result = await _restore(manager, check_id)
    assert result["changes"] == plan["changes"][:2] and len(result["open"]) == 1
    (error,) = result["errors"]
    assert "Changed in the meantime" in error


async def test_a_part_that_was_refused_stays_open(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    """Also if another part of the device is silent at the same time."""
    manager, entry_id, backup_id = await _gateway_backup(hass, gateway)
    gateway.devices.append(_learned_again(gateway.eurid))
    settings = f"{PATH}/configuration"
    gateway.status |= {LINKS: 504, settings: 504}
    await _check(manager, entry_id, backup_id)
    waiting = await _open(manager)
    assert waiting[backup_id][entry_id][DEVICE] == ["links", "settings"]
    del gateway.status[settings]
    check_id, _ = await _check(manager, entry_id, backup_id)

    async def refuse(method: str, path: str, body: Any) -> None:
        gateway.status.pop(settings, None)
        if method == "PUT":
            gateway.status[settings] = 500

    gateway.on_request = refuse
    result = await _restore(manager, check_id)
    assert any("Not accepted" in line for line in result["errors"])
    assert await _open(manager) == waiting


@pytest.mark.parametrize("status", [401, 403])
async def test_a_refusal_is_no_silent_device(
    hass: HomeAssistant, gateway: FakeGateway, status: int
) -> None:
    """Waiting does not help with it, so it is an error and nothing is offered."""
    manager, entry_id, backup_id = await _gateway_backup(hass, gateway)
    gateway.devices.append(_learned_again(gateway.eurid))
    gateway.status |= {LINKS: status, f"{PATH}/configuration": status}
    _, plan = await _check(manager, entry_id, backup_id)
    assert plan["changes"] == plan["open"] == []
    assert len(plan["errors"]) == 3 and await _open(manager) == {}


@pytest.mark.parametrize(
    ("error", "answer", "silent"),
    [
        (OpusResponseError("odd", 504), None, True),
        (OpusSetupRequiredError("odd", 409), None, False),
        (OpusRateLimitedError("odd", 60), None, False),
        (OpusTimeoutError("odd"), None, True),
        (OpusTimeoutError("odd"), OpusResponseError("odd", 500), True),
        (OpusTimeoutError("odd"), OpusTimeoutError("odd"), False),
        (OpusTimeoutError("odd"), OpusPermissionError("odd", None), False),
        (OpusTimeoutError("odd"), OpusCertificateError("odd"), False),
        (OpusTimeoutError("odd"), OpusResponseError("odd", 503), False),
        (OpusResponseError("odd", 504), OpusAuthError("odd"), False),
        (OpusResponseError("odd", 503), None, False),
        (OpusResponseError("odd", 429), None, False),
    ],
)
async def test_only_a_device_that_fails_alone_is_silent(
    error: OpusApiError, answer: OpusApiError | None, silent: bool
) -> None:
    coordinator = MagicMock(available=True)
    coordinator.client.async_get = AsyncMock(side_effect=answer)
    assert await async_only_device_failed(coordinator, error) is silent
    coordinator.available = False
    assert not await async_only_device_failed(coordinator, error)


async def test_open_parts_belong_to_one_gateway(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Except for an entry that is gone: it is the same gateway, added again."""
    known = [MagicMock(entry_id="one"), MagicMock(entry_id="two")]
    monkeypatch.setattr(hass.config_entries, "async_entries", lambda *_, **__: known)
    parts = OpenParts(hass)
    await parts.async_set("b", "one", DEVICE, ["links"])
    await parts.async_set("b", "two", DEVICE, ())
    assert await parts.async_all(["b"]) == {"b": {"one": {DEVICE: ["links"]}}}
    await parts.async_written("b", "two", DEVICE, ["settings"], {"links"})
    both = {"one": {DEVICE: ["links"]}, "two": {DEVICE: ["settings"]}}
    assert await parts.async_all(["b"]) == {"b": both}
    del known[0]
    await parts.async_written("b", "two", DEVICE, (), {"links"})
    assert await parts.async_all(["b"]) == {"b": {"two": {DEVICE: ["links"]}}}


async def test_the_list_names_the_devices_with_open_parts(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    """Without the password of the backup, and only those Home Assistant knows."""
    manager, entry_id, backup_id = await _gateway_backup(hass, gateway)
    registry = dr.async_get(hass)
    device = registry.async_get_or_create(
        config_entry_id=entry_id,
        identifiers={(DOMAIN, f"{gateway.eurid}_{DEVICE}")},
    )
    registry.async_update_device(device.id, name_by_user="Lamp")
    assert (await manager.async_info())["open_names"] == {}
    await manager.open_parts.async_set(backup_id, entry_id, DEVICE, ["links"])
    await manager.open_parts.async_set(backup_id, entry_id, "0A0B0C0D", ["name"])
    assert (await manager.async_info())["open_names"] == {DEVICE: "Lamp"}


async def test_two_callers_share_one_list(hass: HomeAssistant) -> None:
    async def slow(_: Any) -> None:
        await asyncio.sleep(0)

    parts = OpenParts(hass)
    with patch.object(Store, "async_load", slow):
        await asyncio.gather(
            parts.async_set("a", "one", DEVICE, ["links"]),
            parts.async_set("b", "one", DEVICE, ["links"]),
        )
    assert (await parts.async_all(["a", "b"])).keys() == {"a", "b"}


async def test_an_odd_answer_before_sending_leaves_the_links_open() -> None:
    odd = AsyncMock(return_value={"linkTables": "odd"})
    coordinator = MagicMock(async_get_device_link_tables=odd)
    changes = {"name": "Name", "inbound x": "Link"}
    plan = DevicePlan(DEVICE, "Lampe", changes=changes, tables={"inbound": []})
    assert await async_apply(coordinator, plan, lambda _: None) == []
    assert plan.open == {"links": "Links cannot be read: unexpected answer."}
    assert plan.changes == {"name": "Name"} and not plan.sent


@pytest.mark.parametrize(
    ("value", "text"),
    [
        ("2026-01-31T21:12:00+00:00", "2026-01-31 "),
        (None, "unknown"),
        ("x", "unknown"),
        ("2026-13-45T10:00:00", "unknown"),
        ("0001-01-01T00:00:00+14:00", "unknown"),
        ("9999-12-31T23:59:59-12:00", "unknown"),
    ],
)
def test_a_time_is_shown_as_the_clock_here(value: str | None, text: str) -> None:
    assert when_text(value).startswith(text) and "+" not in when_text(value)


async def test_an_unreadable_list_does_not_take_the_page_down(
    hass: HomeAssistant,
) -> None:
    with patch.object(Store, "async_load", side_effect=HomeAssistantError("odd")):
        assert await OpenParts(hass).async_all(["b"]) == {}


@pytest.mark.parametrize("end", ["delete", "missing", "equal", "refused"])
async def test_open_parts_are_forgotten_when_they_are_settled(
    hass: HomeAssistant, gateway: FakeGateway, end: str
) -> None:
    """Not by a check that stopped before it asked the device."""
    manager, entry_id, backup_id = await _gateway_backup(hass, gateway)
    gateway.devices.append(_learned_again(gateway.eurid))
    gateway.status[LINKS] = 504
    await _check(manager, entry_id, backup_id)
    assert backup_id in await _open(manager)
    del gateway.status[LINKS]
    if end == "delete":
        await manager.async_delete(backup_id)
    elif end == "missing":
        gateway.devices.clear()
        manager.async_gateway_check(entry_id, backup_id, PASSWORD, [DEVICE])
        await _finish(manager)
    elif end == "equal":
        gateway.devices[0]["linkTables"]["inbound"] = [LINK]
        await _check(manager, entry_id, backup_id)
    else:
        gateway.devices[0]["operable"] = False
        await _check(manager, entry_id, backup_id)
    assert (backup_id in await _open(manager)) is (end == "refused")


async def test_a_check_names_devices_as_in_home_assistant(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    """The saved name comes first, it is the one that is written."""
    manager, entry_id, backup_id = await _gateway_backup(hass, gateway)
    gateway.devices.append(_learned_again(gateway.eurid))
    registry = dr.async_get(hass)
    area = ar.async_get(hass).async_create("Flur")
    for device_id, name in ((DEVICE, "Rollo groß"), ("FEF00001", "Taster Tür")):
        device = registry.async_get_or_create(
            config_entry_id=entry_id,
            identifiers={(DOMAIN, f"{gateway.eurid}_{device_id}")},
        )
        registry.async_update_device(device.id, name_by_user=name, area_id=area.id)
    check_id, plan = await _check(manager, entry_id, backup_id)
    assert plan["name"] == "Rollo Süd (Bad, in Home Assistant: Rollo groß (Flur))"
    assert "Taster Tür (Flur), FEF00001 (" in plan["changes"][-1]
    # Renamed meanwhile: still the same link.
    registry.async_update_device(device.id, name_by_user="Taster")
    result = await _restore(manager, check_id)
    assert result["changes"] == plan["changes"] and not result["errors"]


def test_a_device_without_name_and_room_is_called_by_its_id() -> None:
    links: dict[str, Any] = {"inbound": [], "outbound": []}
    device = SavedDevice(DEVICE, None, None, None, True, {}, links)
    assert restore_label(device, {}) == DEVICE
    in_ha = restore_label(device, {DEVICE: (None, "Flur")})
    assert in_ha == f"{DEVICE} (in Home Assistant: Flur)"


@pytest.mark.parametrize(
    ("room", "area", "label"),
    [
        (None, "Diele", "Lampe (in Home Assistant: Diele)"),
        ("Flur", "Diele", "Lampe (Flur, in Home Assistant: Diele)"),
        ("Flur", "Flur", "Lampe (Flur)"),
    ],
)
def test_the_room_in_home_assistant_is_named_even_for_the_same_name(
    room: str | None, area: str, label: str
) -> None:
    links: dict[str, Any] = {"inbound": [], "outbound": []}
    device = SavedDevice(DEVICE, "Lampe", room, None, True, {}, links)
    assert restore_label(device, {DEVICE: ("Lampe", area)}) == label


@pytest.mark.parametrize("which", ["this", "other", "failed"])
async def test_the_job_of_a_deleted_backup_goes_with_it(
    hass: HomeAssistant, gateway: FakeGateway, which: str
) -> None:
    """The page would offer the result of a check that is gone."""
    manager, entry_id, backup_id = await _gateway_backup(hass, gateway)
    other = await manager.async_import(manager.store.read(backup_id))
    gateway.devices.append(_learned_again(gateway.eurid))
    gateway.status[LINKS] = 502
    await _check(manager, entry_id, backup_id)
    job = manager.job
    told = asyncio.Event()
    if which == "failed":
        with (
            patch.object(manager.store, "delete", side_effect=BackupFileError("odd")),
            pytest.raises(BackupFileError),
        ):
            await manager.async_delete(backup_id)
        assert manager.job is job
        return
    # Ignore any pending notification from the check itself.
    manager.async_listen(lambda: told.set() if manager.job is None else None)
    await manager.async_delete(backup_id if which == "this" else other)
    if which == "this":
        assert manager.job is None
        await asyncio.wait_for(told.wait(), 5)
    else:
        assert manager.job is job


@pytest.mark.parametrize("which", ["this", "other"])
async def test_the_job_that_made_a_deleted_backup_goes_with_it(
    hass: HomeAssistant, gateway: FakeGateway, which: str
) -> None:
    """The page would say that a gateway is backed up, but the backup is gone."""
    manager, entry_id, other = await _gateway_backup(hass, gateway)
    manager.async_gateway_create(entry_id, PASSWORD, radio=False)
    job = await _finish(manager)
    assert job["state"] == "done", job
    made = job["result"]["backup_id"]
    assert made != other
    await manager.async_delete(made if which == "this" else other)
    assert manager.job is (None if which == "this" else job)


async def test_open_devices_can_be_given_up(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    """Only the chosen ones, on every gateway, and not while something runs."""
    manager = BackupManager(hass)
    parts = manager.open_parts
    await parts.async_add("b", "one", {DEVICE: ["links"], "X": ["name"], "Y": []})
    await parts.async_add("b", "two", {DEVICE: {"settings"}})
    await parts.async_add("b", "one", {DEVICE: {"name"}})
    await parts.async_add("c", "one", {"Y": ()})
    assert await parts.async_all(["b", "c"]) == {
        "b": {
            "one": {DEVICE: ["links", "name"], "X": ["name"]},
            "two": {DEVICE: ["settings"]},
        }
    }
    manager.job = {"state": "running"}
    with pytest.raises(JobError):
        await manager.async_open_forget("b", [DEVICE])
    manager.job = None
    await manager.async_open_forget("c", [DEVICE])
    await manager.async_open_forget("b", [DEVICE])
    again = OpenParts(hass)
    assert await again.async_all(["b"]) == {"b": {"one": {"X": ["name"]}}}
    await manager.async_open_forget("b", ["X"])
    assert await OpenParts(hass).async_all(["b"]) == {}


async def test_an_undo_forgets_only_what_it_has_undone(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    manager, entry_id, backup_id = await _gateway_backup(hass, gateway)
    gateway.devices.append(_learned_again(gateway.eurid))
    other = {"0511B777": ["links"]}
    await manager.open_parts.async_add(backup_id, entry_id, other)
    check_id, _ = await _check(manager, entry_id, backup_id)
    manager.async_gateway_restore(check_id)
    undo_id = (await _finish(manager))["result"]["undo_id"]
    check_id, _ = await _check(manager, entry_id, undo_id)
    await _restore(manager, check_id)
    assert "0511B777" in str(await _open(manager))


async def test_a_name_that_ends_with_half_an_emoji_can_be_sent(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    """Else the page would get no answer at all."""
    manager, entry_id, backup_id = await _gateway_backup(hass, gateway)
    learned = _learned_again(gateway.eurid)
    learned["friendlyId"] = "Lamp \ud83d"
    gateway.devices.append(learned)
    await hass.config_entries.async_reload(entry_id)
    await hass.async_block_till_done()
    await manager.open_parts.async_add(backup_id, entry_id, {DEVICE: ["links"]})
    assert b"Lamp" in json_bytes(await manager.async_info())
