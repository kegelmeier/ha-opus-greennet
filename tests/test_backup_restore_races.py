"""Writing back to the gateway while something else changes the same device."""

from __future__ import annotations

import asyncio
import json
from time import monotonic
from typing import Any
from unittest.mock import patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

from custom_components.opus_greennet.api import OpusApiError
from custom_components.opus_greennet.config_backup import store
from custom_components.opus_greennet.config_backup.gateway_restore import DevicePlan
from custom_components.opus_greennet.config_backup.manager import (
    BackupManager,
    JobError,
    _say_plan,
)
from custom_components.opus_greennet.config_backup.saved_device import describe_link
from custom_components.opus_greennet.const import CONF_ALLOW_SETTING_WRITES, DOMAIN
from custom_components.opus_greennet.coordinator import OpusGreenNetCoordinator
from tests.fake_gateway import FakeGateway, device_object
from tests.ha_helpers import setup_bridge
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

PATH = f"/devices/{DEVICE}"
AGAIN = "Nothing is written to this device. Please check again."
TRAVEL_TIME = "verticalMovementTime"

type Checked = tuple[BackupManager, OpusGreenNetCoordinator, str]


@pytest.fixture
async def checked(hass: HomeAssistant, gateway: FakeGateway) -> Checked:
    """Return a manager with a check of one device, ready to be written back."""
    manager, entry_id, backup_id = await _gateway_backup(hass, gateway)
    gateway.devices.append(_learned_again(gateway.eurid))
    check_id = manager.async_gateway_check(entry_id, backup_id, PASSWORD, [DEVICE])
    (plan,) = (await _finish(manager))["result"]["devices"]
    assert len(plan["changes"]) == 3 and not plan["errors"]
    entry = hass.config_entries.async_get_entry(entry_id)
    assert entry is not None
    return manager, entry.runtime_data.coordinator, check_id


async def _check(manager: BackupManager) -> str:
    """Check the device again as it is now."""
    assert manager.job is not None
    entry = manager.hass.config_entries.async_entries(DOMAIN)[0]
    check_id = manager.async_gateway_check(
        entry.entry_id, manager.job["backup_id"], PASSWORD, [DEVICE]
    )
    (plan,) = (await _finish(manager))["result"]["devices"]
    assert len(plan["changes"]) == 3 and not plan["errors"]
    return check_id


async def _restore(manager: BackupManager, check_id: str) -> dict[str, Any]:
    manager.async_gateway_restore(check_id)
    (result,) = (await _finish(manager))["result"]["devices"]
    assert isinstance(result, dict)
    return result


async def test_the_log_marks_what_worked(checked: Checked) -> None:
    """The page turns the marks into symbols, below the name of the device."""
    manager, _, check_id = checked
    await _restore(manager, check_id)
    assert manager.job is not None
    steps = [line for line in manager.job["lines"] if line.startswith(" ")]
    assert steps[-1] == "  ✓ Read back and confirmed"
    assert all(line.startswith("  ✓ ") for line in steps)

    entry = manager.hass.config_entries.async_entries(DOMAIN)[0]
    manager.async_gateway_check(
        entry.entry_id, manager.job["backup_id"], PASSWORD, [DEVICE]
    )
    left = (await _finish(manager))["lines"][1:]
    assert left and all(line.startswith("  ! ") for line in left)


def test_the_log_says_that_there_is_nothing_to_write() -> None:
    """Otherwise the name of the device would stand there alone."""
    lines: list[str] = []
    plan = DevicePlan(DEVICE, "Lamp")
    _say_plan(lines.append, plan)
    assert lines == ["  ✓ Nothing to write"]
    lines.clear()
    plan.errors.append("Off.")
    _say_plan(lines.append, plan)
    assert lines == ["  ✗ Off."]


async def test_a_button_linked_meanwhile_is_not_overwritten(
    gateway: FakeGateway, checked: Checked
) -> None:
    """The gateway replaces the table, so an outdated one must not be sent."""
    manager, _, check_id = checked
    other = {**NEW_LINK, "deviceId": "FEF00009"}

    async def link(method: str, path: str, body: Any) -> None:
        if method == "PUT" and path == f"{PATH}/configuration":
            gateway.devices[0]["linkTables"]["inbound"].append(other)

    gateway.on_request = link
    result = await _restore(manager, check_id)
    assert result["errors"][0] == (
        "Links: Changed in the meantime, so they were not sent."
    )
    assert len(result["errors"]) == 1 and len(result["changes"]) == 2
    assert ("PUT", f"{PATH}/linkTables") not in _writes(gateway)
    assert gateway.devices[0]["linkTables"]["inbound"] == [NEW_LINK, other]


@pytest.mark.parametrize("part", ["name", "setting"])
async def test_a_value_changed_after_the_check_is_not_overwritten(
    gateway: FakeGateway, checked: Checked, part: str
) -> None:
    """What would be sent is the same, but it would replace something newer."""
    manager, _, check_id = checked
    if part == "name":
        gateway.devices[0]["friendlyId"] = "Newer"
    else:
        gateway.devices[0]["configuration"]["parameters"][0]["value"] = 19.0
    result = await _restore(manager, check_id)
    assert result["errors"] == ["Changed since the check.", AGAIN]
    assert result["changes"] == [] and _writes(gateway) == []


async def test_a_part_that_falls_silent_after_the_check_is_left_out(
    gateway: FakeGateway, checked: Checked
) -> None:
    """The reason is the real one: the gateway answers, only the device does not."""
    manager, _, check_id = checked
    gateway.status[f"{PATH}/configuration"] = 502
    result = await _restore(manager, check_id)
    assert result["open"][0].startswith("Settings cannot be read: The gateway ")
    assert "forced failure" in result["open"][0] and not result["errors"]
    assert [line.partition(":")[0] for line in result["changes"]] == [
        "Name",
        "Button/sensor FEF00001 (F6-02-01, rocker A0AI)",
    ]
    assert _writes(gateway) == [("POST", PATH), ("PUT", f"{PATH}/linkTables")]


async def test_a_gateway_that_goes_away_before_writing_is_named(
    gateway: FakeGateway, checked: Checked
) -> None:
    """Nothing was sent then."""
    manager, _, check_id = checked
    gateway.drop_connection.add(PATH)
    result = await _restore(manager, check_id)
    assert result["errors"] == ["The gateway does not answer.", AGAIN]
    assert _writes(gateway) == []


async def test_changes_in_home_assistant_wait_for_the_restore(
    gateway: FakeGateway, checked: Checked
) -> None:
    """Both would otherwise write the same setting and confirm the wrong value."""
    manager, coordinator, check_id = checked
    changes: list[asyncio.Task[None]] = []

    async def change(method: str, path: str, body: Any) -> None:
        if method == "PUT" and path == f"{PATH}/configuration" and not changes:
            changes.append(
                asyncio.create_task(
                    coordinator.async_set_device_parameter(
                        DEVICE, TRAVEL_TIME, 40.0, step=0.1
                    )
                )
            )

    gateway.on_request = change
    result = await _restore(manager, check_id)
    assert not result["errors"] and len(result["changes"]) == 3
    await changes[0]
    values = [
        body["configuration"]["parameters"][0]["value"]
        for body in gateway.requests_to("PUT", f"{PATH}/configuration")
    ]
    assert values == [25.5, 40.0]
    device = coordinator.get_device(DEVICE)
    assert device is not None and device.setting_reading(TRAVEL_TIME) == 40.0


async def test_a_read_that_a_newer_write_overlaps_is_not_shown(
    gateway: FakeGateway, checked: Checked
) -> None:
    """It would keep the old value on the screen for a day."""
    _, coordinator, _ = checked
    device = coordinator.get_device(DEVICE)
    assert device is not None
    shown = device.setting_reading(TRAVEL_TIME)
    gateway.devices[0]["configuration"]["parameters"][0]["value"] = 33.0

    async def write(method: str, path: str, body: Any) -> None:
        coordinator._note_setting_write(DEVICE)

    gateway.on_request = write
    await coordinator.async_read_and_show_settings(DEVICE, [TRAVEL_TIME])
    assert device.setting_reading(TRAVEL_TIME) == shown
    assert DEVICE not in coordinator._setting_guards
    gateway.on_request = None
    await coordinator.async_read_and_show_settings(DEVICE)
    assert device.setting_reading(TRAVEL_TIME) == 33.0


async def test_write_access_turned_off_stops_waiting_requests(
    hass: HomeAssistant, gateway: FakeGateway, checked: Checked
) -> None:
    """A request can wait for its turn on the radio for a while."""
    _, coordinator, _ = checked
    (entry,) = hass.config_entries.async_entries("opus_greennet")
    row = {"key": TRAVEL_TIME, "value": 1.0}
    await coordinator._radio_queue.acquire(0)
    waiting = [
        asyncio.create_task(request)
        for request in (
            coordinator.async_rename_gateway_device(DEVICE, "x"),
            coordinator.async_set_device_configuration(
                DEVICE, {"configuration": {"parameters": [row]}}
            ),
            coordinator.async_set_device_link_tables(DEVICE, {"inbound": [LINK]}),
        )
    ]
    await asyncio.sleep(0)
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, CONF_ALLOW_SETTING_WRITES: False}
    )
    coordinator._radio_queue.release()
    results = await asyncio.gather(*waiting, return_exceptions=True)
    assert all(isinstance(result, HomeAssistantError) for result in results)
    assert _writes(gateway) == []


async def test_an_empty_list_of_links_is_never_sent(
    gateway: FakeGateway, checked: Checked
) -> None:
    """Whatever wants to write it: the request does not leave Home Assistant."""
    _, coordinator, _ = checked
    for tables in ({"inbound": []}, {"inbound": [], "outbound": [LINK]}):
        with pytest.raises(ServiceValidationError) as error:
            await coordinator.async_set_device_link_tables(DEVICE, tables)
        assert error.value.translation_key == "empty_link_table"
    assert _writes(gateway) == []


async def test_an_error_of_the_gateway_does_not_show_its_id(
    hass: HomeAssistant, gateway: FakeGateway, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The ID is the password the gateway came with."""
    manager, entry_id, backup_id = await _gateway_backup(hass, gateway)
    entry = hass.config_entries.async_get_entry(entry_id)
    assert entry is not None

    async def fail(*args: Any, **kwargs: Any) -> Any:
        raise OpusApiError(f"refused by {gateway.eurid}")

    monkeypatch.setattr(entry.runtime_data.coordinator.client, "async_get", fail)
    manager.async_gateway_check(entry_id, backup_id, PASSWORD, [DEVICE])
    error = (await _finish(manager))["error"]
    assert error.startswith("The gateway answered with an error: refused by ")
    assert gateway.eurid.casefold() not in error.casefold()


async def test_a_replacement_gateway_can_be_written_to(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    """It is chosen on the page; the link to the old gateway is not copied."""
    manager, entry_id, backup_id = await _gateway_backup(hass, gateway)
    await hass.config_entries.async_remove(entry_id)
    new = FakeGateway(eurid="AABB0022", password="AABB0022")
    new.devices = [_learned_again(new.eurid)]
    new.responses = dict(gateway.responses)
    await new.start()
    try:
        await setup_bridge(hass, new)
        (entry,) = hass.config_entries.async_entries("opus_greennet")
        shown = await manager.async_gateway_show(backup_id, PASSWORD, entry.entry_id)
        assert shown["source"] is None and shown["compared"] == [entry.entry_id]
        with pytest.raises(JobError, match="not connected"):
            manager.async_gateway_check(entry_id, backup_id, PASSWORD, [DEVICE])
        check_id = manager.async_gateway_check(
            entry.entry_id, backup_id, PASSWORD, [DEVICE]
        )
        await _finish(manager)
        result = await _restore(manager, check_id)
        assert not result["errors"] and len(result["changes"]) == 3
        assert new.devices[0]["linkTables"] == {
            "inbound": [NEW_LINK, LINK],
            "outbound": [{"deviceId": new.eurid, "eep": "D2-05-02"}],
        }
        assert _writes(gateway) == []
    finally:
        await new.stop()


async def test_the_action_for_settings_waits_for_the_restore(
    hass: HomeAssistant, gateway: FakeGateway, checked: Checked
) -> None:
    """A value that an automation sets meanwhile is the newer one."""
    manager, _, check_id = checked
    (entry,) = hass.config_entries.async_entries("opus_greennet")
    row = {"key": TRAVEL_TIME, "value": 40.0}
    calls: list[asyncio.Task[Any]] = []

    async def call(method: str, path: str, body: Any) -> None:
        if method == "POST" and path == PATH and not calls:
            calls.append(
                hass.async_create_task(
                    hass.services.async_call(
                        "opus_greennet",
                        "set_device_configuration",
                        {
                            "config_entry_id": entry.entry_id,
                            "device_id": DEVICE,
                            "configuration": {"configuration": {"parameters": [row]}},
                        },
                        blocking=True,
                    )
                )
            )
            await asyncio.sleep(0.05)

    gateway.on_request = call
    result = await _restore(manager, check_id)
    await calls[0]
    assert not result["errors"] and len(result["changes"]) == 3
    values = [
        body["configuration"]["parameters"][0]["value"]
        for body in gateway.requests_to("PUT", f"{PATH}/configuration")
    ]
    assert values == [25.5, 40.0]


async def test_a_renamed_linked_device_does_not_stop_the_restore(
    gateway: FakeGateway, checked: Checked
) -> None:
    """The gateway can note its name at the link; the link is still the same."""
    manager, _, check_id = checked
    tables = gateway.devices[0]["linkTables"]
    tables["inbound"][0] = {**tables["inbound"][0], "friendlyId": "New name"}
    result = await _restore(manager, check_id)
    assert not result["errors"] and len(result["changes"]) == 3
    (body,) = gateway.requests_to("PUT", f"{PATH}/linkTables")
    assert "New name" in str(body)


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ("lost", "The link {old} was there before and is now missing."),
        # The ID of the gateway is also its password.
        (
            "own",
            "The link …0011 (D2-05-02) was there before and is now missing.",
        ),
        ("doubled", "The link {old} is now there more than once."),
        ("foreign", "The link FEF00009 ({rest} is now there, but was not sent."),
        ("odd", "The link odd is now there, but was not sent."),
    ],
)
async def test_every_link_is_compared_after_writing(
    gateway: FakeGateway, checked: Checked, change: str, message: str
) -> None:
    """The saved link has arrived, but the table is not the one that was sent."""
    manager, _, check_id = checked
    written = False

    async def store(method: str, path: str, body: Any) -> None:
        nonlocal written
        if method == "PUT" and path == f"{PATH}/linkTables":
            written = True
        elif written and method == "GET" and path == f"{PATH}/linkTables":
            written = False
            inbound = gateway.devices[0]["linkTables"]["inbound"]
            if change == "lost":
                inbound.remove(NEW_LINK)
            elif change == "own":
                gateway.devices[0]["linkTables"]["outbound"].clear()
            else:
                more = {
                    "doubled": NEW_LINK,
                    "foreign": {**NEW_LINK, "deviceId": "FEF00009"},
                    "odd": "odd",
                }
                inbound.append(more[change])

    gateway.on_request = store
    result = await _restore(manager, check_id)
    old = describe_link(NEW_LINK)
    assert result["errors"] == [message.format(old=old, rest=old.partition("(")[2])]
    assert len(result["changes"]) == 3


@pytest.mark.parametrize(
    "extra", [{"channel": [1]}, {"eep": ["x"]}, {"parameters": [{"key": "rocker"}]}]
)
async def test_an_unusual_link_does_not_hide_what_was_written(
    gateway: FakeGateway, checked: Checked, extra: dict[str, Any]
) -> None:
    """It was there before, and it stays."""
    manager, _, _ = checked
    unusual = {**NEW_LINK, "deviceId": "FEF00009", **extra}
    gateway.devices[0]["linkTables"]["inbound"].append(unusual)
    check_id = await _check(manager)
    result = await _restore(manager, check_id)
    assert result["errors"] == [] and len(result["changes"]) == 3
    assert unusual in gateway.devices[0]["linkTables"]["inbound"]


@pytest.mark.parametrize("known", ["source", "other"])
async def test_the_ids_of_other_gateways_are_hidden(
    hass: HomeAssistant, gateway: FakeGateway, checked: Checked, known: str
) -> None:
    """Their IDs are passwords as well, and a device can still be linked there."""
    manager, _, _ = checked
    eurid = "AABB0033"
    source: str | None = eurid
    if known == "other":
        source = None
        other = FakeGateway(eurid=eurid, password=eurid)
        await other.start()
        try:
            await setup_bridge(hass, other)
        finally:
            await other.stop()
    link = {**NEW_LINK, "deviceId": eurid}
    gateway.devices[0]["linkTables"]["inbound"].append(link)
    module = "custom_components.opus_greennet.config_backup.manager"
    with patch(f"{module}.source_eurid", return_value=source):
        check_id = await _check(manager)

    async def lose(method: str, path: str, body: Any) -> None:
        if method == "GET" and _writes(gateway)[-1:] == [("PUT", f"{PATH}/linkTables")]:
            inbound = gateway.devices[0]["linkTables"]["inbound"]
            inbound[:] = [one for one in inbound if one != link]

    gateway.on_request = lose
    result = await _restore(manager, check_id)
    (error,) = result["errors"]
    assert error.startswith("The link <gateway-id> (") and "is now missing" in error
    assert manager.job is not None and eurid not in str(manager.job)


async def test_links_are_also_compared_without_an_answer(
    gateway: FakeGateway, checked: Checked
) -> None:
    """The gateway may have stored the table and lost a link all the same."""
    manager, coordinator, check_id = checked
    send = coordinator.async_set_device_link_tables

    async def cut_off(*args: Any) -> None:
        await send(*args)
        gateway.devices[0]["linkTables"]["inbound"].remove(NEW_LINK)
        raise HomeAssistantError("no answer")

    with patch.object(coordinator, "async_set_device_link_tables", cut_off):
        result = await _restore(manager, check_id)
    assert result["errors"] == [
        "Links: no answer",
        f"The link {describe_link(NEW_LINK)} was there before and is now missing.",
    ]


async def test_what_changes_besides_is_named(
    gateway: FakeGateway, checked: Checked
) -> None:
    """The gateway drops the room when it takes the name, say."""
    manager, _, check_id = checked
    device = gateway.devices[0]
    device["location"] = "Attic"

    async def change(method: str, path: str, body: Any) -> None:
        if method == "PUT" and path == f"{PATH}/linkTables":
            del device["location"]
            device["configuration"]["parameters"][1]["value"] = "on"
            # Measured by the device, so it changes all the time.
            device["configuration"]["parameters"][3]["value"] = 5.0

    gateway.on_request = change
    result = await _restore(manager, check_id)
    assert result["errors"] == [
        "Room is now -, before it was Attic.",
        "Routing is now on, before it was off.",
    ]
    assert len(result["changes"]) == 3


async def test_a_device_is_not_deleted_while_it_is_written(
    gateway: FakeGateway, checked: Checked
) -> None:
    """The repair waits until the restore has read it back."""
    manager, coordinator, check_id = checked
    deleting: list[asyncio.Task[None]] = []

    async def delete(method: str, path: str, body: Any) -> None:
        if method == "PUT" and path == f"{PATH}/configuration" and not deleting:
            deleting.append(
                asyncio.create_task(coordinator.async_delete_gateway_device(DEVICE))
            )

    gateway.on_request = delete
    result = await _restore(manager, check_id)
    assert not result["errors"] and len(result["changes"]) == 3
    await asyncio.gather(*deleting, return_exceptions=True)
    methods = [method for method, _ in _writes(gateway)]
    assert methods[-1] == "DELETE" and methods.count("DELETE") == 1


async def test_a_restore_names_its_backup(checked: Checked) -> None:
    """After loading the page again its outcome is shown at that backup."""
    manager, _, check_id = checked
    assert manager.job is not None
    backup_id = manager.job["backup_id"]
    await _restore(manager, check_id)
    assert manager.job["backup_id"] == backup_id is not None


@pytest.mark.parametrize("eurid", [None, ", FEF7ABCD", "FEF7ABC", "FEF7ABCD (F6-02"])
@pytest.mark.parametrize("known", [False, True])
async def test_a_transmitter_that_only_a_backup_knows_is_pointed_out(
    gateway: FakeGateway, checked: Checked, eurid: str | None, known: bool
) -> None:
    """It can belong to somebody else, whatever name and ID the file gives it."""
    manager, _, _ = checked
    (made,) = manager.store.describe_all()
    backup = store.parse_gateway_backup(manager.store.read(made["id"]), PASSWORD)
    stranger = "FEF7ABCD"
    sender = device_object(stranger, "F6-02-01", friendly_id="Wall switch")
    backup["devices"].append(sender)
    backup["eurid"] = eurid or backup["eurid"]
    link = {"deviceId": stranger, "eep": "F6-02-01"}
    for part in (backup["devices"][0], backup["radio_reads"][DEVICE]["linkTables"]):
        part["linkTables"]["inbound"] = [link]
    if known:
        gateway.devices.append(sender)
    data = store.encrypt(json.dumps(backup).encode(), PASSWORD)
    other = manager.store.write("gateway", data)
    (listed,) = manager.gateways()
    manager.async_gateway_check(listed["entry_id"], other, PASSWORD, [DEVICE])
    job = await _finish(manager)
    assert job["state"] == "done", job
    (device,) = job["result"]["devices"]
    (added,) = (line for line in device["changes"] if line.endswith(": add"))
    if known:
        assert added == f"Button/sensor Wall switch, {stranger} (F6-02-01): add"
        assert device["notes"] == []
    else:
        name = f"Wall switch (according to the backup), {stranger}"
        assert added == f"Button/sensor {name} (F6-02-01): add"
        assert "…ABCD" in str(device["notes"]) and "Only go on" in str(job["lines"])


async def test_a_check_and_a_restore_never_show_the_id_of_another_gateway(
    hass: HomeAssistant, gateway: FakeGateway, checked: Checked
) -> None:
    """Neither the one the backup came from nor one that nobody set up here."""
    manager, _, _ = checked
    (made,) = manager.store.describe_all()
    source, stranger = "A1B2C3D4", "A1B2C3E5"
    backup = store.parse_gateway_backup(manager.store.read(made["id"]), PASSWORD)
    (saved,) = backup["devices"]
    saved["friendlyId"] = f"To {source}"
    backup["eurid"] = source
    for part in (saved, backup["radio_reads"][DEVICE]):
        part["linkTables"] = {
            "outbound": [{"deviceId": stranger, "eep": "D2-05-02"}],
            "inbound": [],
        }
    text = json.dumps(backup).encode()
    other = manager.store.write("gateway", store.encrypt(text, PASSWORD))
    (listed,) = manager.gateways()
    manager.async_gateway_check(listed["entry_id"], other, PASSWORD, [DEVICE])
    job = await _finish(manager)
    assert job["state"] == "done" and manager.job is not None
    assert "To <gateway-id>" in job["lines"][0]
    assert "…C3E5 (D2-05-02)" in json.dumps(job, ensure_ascii=False)
    manager.async_gateway_restore(job["id"])
    written = await _finish(manager)
    assert written["state"] == "done"
    shown = json.dumps([job, written])
    assert source not in shown and stranger not in shown

    gateway.devices.clear()
    manager.async_gateway_check(listed["entry_id"], other, PASSWORD, [DEVICE])
    missing = (await _finish(manager))["result"]["missing"]
    assert missing[0].startswith("To <gateway-id>")


async def test_restore_refuses_substituted_device_on_recheck(
    gateway: FakeGateway, checked: Checked
) -> None:
    """Matching profiles and values cannot authorize a different device."""
    manager, _, check_id = checked
    other = "CCDD0033"
    gateway.devices.append({**_learned_again(gateway.eurid), "deviceId": other})
    gateway.responses[PATH] = {
        "header": {"httpStatus": 200, "content": "device"},
        "device": gateway.devices[-1],
    }
    gateway.responses[f"/devices/{other}/parameters"] = gateway.responses[
        f"{PATH}/parameters"
    ]
    gateway.requests.clear()
    result = await _restore(manager, check_id)
    assert _writes(gateway) == []
    assert not any(other in path for _, path, _ in gateway.requests)
    assert result["errors"] and not result["changes"]


async def test_restore_checks_each_device_once_regardless_of_id_case(
    gateway: FakeGateway, checked: Checked
) -> None:
    """A repeated selection must not schedule duplicate writes."""
    manager, _, _ = checked
    assert manager.job is not None
    (entry,) = manager.hass.config_entries.async_entries(DOMAIN)
    check_id = manager.async_gateway_check(
        entry.entry_id, manager.job["backup_id"], PASSWORD, [DEVICE, DEVICE.lower()]
    )
    devices = (await _finish(manager))["result"]["devices"]
    assert len(devices) == 1
    assert not (await _restore(manager, check_id))["errors"]
    assert len(_writes(gateway)) == 3


async def test_restore_cannot_target_the_gateway_itself(
    gateway: FakeGateway, checked: Checked
) -> None:
    """A gateway self-entry is never an actuator, even after a replacement."""
    manager, coordinator, _ = checked
    assert manager.job is not None
    (entry,) = manager.hass.config_entries.async_entries(DOMAIN)
    with patch.object(coordinator, "eag_id", DEVICE.lower()):
        manager.async_gateway_check(
            entry.entry_id, manager.job["backup_id"], PASSWORD, [DEVICE]
        )
        result = (await _finish(manager))["result"]
    assert result["devices"] == []
    assert _writes(gateway) == []


async def test_old_restore_preview_is_rejected_without_writing(
    gateway: FakeGateway, checked: Checked
) -> None:
    """The preview expires even if the user leaves the page open."""
    manager, _, check_id = checked
    with (
        patch(
            "custom_components.opus_greennet.config_backup.manager.monotonic",
            return_value=monotonic() + 901,
        ),
        pytest.raises(JobError, match="Please check first"),
    ):
        manager.async_gateway_restore(check_id)
    assert _writes(gateway) == []


async def test_readback_from_another_device_cannot_confirm_writes(
    gateway: FakeGateway, checked: Checked
) -> None:
    """A mismatched reply after sending must leave the restore unconfirmed."""
    manager, _, check_id = checked

    async def substitute(method: str, path: str, body: Any) -> None:
        if method == "GET" and path == PATH and _writes(gateway):
            gateway.responses[PATH] = {
                "header": {"httpStatus": 200, "content": "device"},
                "device": {**gateway.devices[0], "deviceId": "CCDD0033"},
            }

    gateway.on_request = substitute
    result = await _restore(manager, check_id)
    assert result["errors"] and not result["changes"]
    assert _writes(gateway) == [
        ("POST", PATH),
        ("PUT", f"{PATH}/configuration"),
        ("PUT", f"{PATH}/linkTables"),
    ]
