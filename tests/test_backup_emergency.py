"""Rehearsal of an emergency: many devices are written back while things go wrong.

The simulated gateway keeps what it took, so each test can compare the devices
themselves with what the page claims: nothing that is missing may go unnamed.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest
from homeassistant.core import HomeAssistant

from custom_components.opus_greennet.config_backup.gateway_restore import link_key
from custom_components.opus_greennet.config_backup.manager import BackupManager
from tests.fake_gateway import FakeGateway, device_object
from tests.ha_helpers import setup_bridge, wait_until
from tests.test_config_backup import PASSWORD, _finish, _no_rests, _writes

__all__ = ["_no_rests"]

FIXTURES = Path(__file__).parent / "fixtures"
MEASURED = "lastVerticalMovementTime"
# Profile, name and what is set differently from a new device.
HOUSE: dict[str, tuple[str, str, dict[str, Any]]] = {
    "0511A001": ("D2-05-02", "Blind south", {"verticalMovementTime": 25.5}),
    "0511A002": ("D2-05-02", "Blind north", {"verticalMovementTime": 31.2}),
    "0511A003": ("D2-01-01", "Light hall", {"ledColor": "red", "timer": 600.0}),
    "0511A004": ("D2-01-01", "Light bath", {"operationMode": "timer"}),
    "0511A005": ("D2-01-03", "Dimmer", {"rampingTime": 2.5, "longPress": 0.5}),
    "0511A006": ("D2-01-11", "Light garden", {"ledColor": "red"}),
}
IDS = list(HOUSE)
PARTS = {"name", "settings", "links"}

type Hook = Callable[[str, str, Any], Awaitable[None]]


def _fixture(kind: str, eep: str) -> Any:
    name = f"{kind}_{eep.lower().replace('-', '_')}.json"
    return json.loads((FIXTURES / name).read_text())


def _button(number: int, rocker: str = "A0AI") -> dict[str, Any]:
    return {
        "deviceId": f"FEF000{number:02d}",
        "eep": "F6-02-01",
        "parameters": [{"key": "rocker", "value": rocker}],
    }


def _device(gateway: FakeGateway, key: str, *, new: bool = False) -> dict[str, Any]:
    """Return a device as it was, or as it is after learning it in again."""
    eep, name, settings = HOUSE[key]
    number = IDS.index(key)
    values = {
        entry["key"]: entry["value"]
        for entry in _fixture("configuration", eep)["configuration"]["parameters"]
    }
    # One button that every device has by now, and one that only the backup knows.
    inbound = [_button(90)] if new else [_button(number), _button(90)]
    return device_object(
        key,
        eep,
        friendly_id=f"New {number}" if new else name,
        configuration={
            "parameters": [
                {"key": k, "value": v}
                for k, v in (values if new else values | settings).items()
            ]
        },
        linkTables={
            "inbound": inbound,
            "outbound": [{"deviceId": gateway.eurid, "eep": eep}],
        },
    )


class House:
    """All devices of the simulated gateway, and what the page says about them."""

    def __init__(self, hass: HomeAssistant, gateway: FakeGateway) -> None:
        self.hass = hass
        self.gateway = gateway
        self.manager = BackupManager(hass)
        self.entry_id = ""
        self.backup_id = ""
        self.saved: dict[str, dict[str, Any]] = {}
        self.new: dict[str, dict[str, Any]] = {}

    async def set_up(self) -> None:
        """Back up the house, then lose every device and learn it in again."""
        for key, (eep, _, _) in HOUSE.items():
            catalog = _fixture("parameters", eep)
            self.gateway.responses[f"/devices/{key}/parameters"] = catalog
        self.gateway.devices = [_device(self.gateway, key) for key in HOUSE]
        self.saved = self.now()
        self.entry_id = (await setup_bridge(self.hass, self.gateway)).entry_id
        self.manager.async_gateway_create(self.entry_id, PASSWORD, radio=True)
        job = await _finish(self.manager)
        assert job["state"] == "done", job
        self.backup_id = job["result"]["backup_id"]
        self.gateway.devices = [_device(self.gateway, key, new=True) for key in HOUSE]
        self.new = self.now()

    def now(self) -> dict[str, dict[str, Any]]:
        """Return a copy of what the devices really hold."""
        return {d["deviceId"]: deepcopy(d) for d in self.gateway.devices}

    async def check(self, backup_id: str, devices: list[str]) -> dict[str, Any]:
        self.manager.async_gateway_check(self.entry_id, backup_id, PASSWORD, devices)
        job = await _finish(self.manager)
        assert job["state"] == "done", job
        return job

    async def write(self, backup_id: str = "", devices: Any = IDS) -> dict[str, Any]:
        """Check and write back; returns the job."""
        check = await self.check(backup_id or self.backup_id, list(devices))
        self.gateway.requests.clear()
        self.manager.async_gateway_restore(check["id"])
        return await _finish(self.manager)

    async def undo(self, undo_id: str) -> dict[str, Any]:
        """Take back all that a backup from before writing holds, like the page."""
        shown = await self.manager.async_gateway_show(undo_id, PASSWORD)
        assert shown["undo"] is True
        return await self.write(undo_id, [device["id"] for device in shown["devices"]])

    async def restart(self) -> None:
        """Stop the job and forget everything that is not on the disk."""
        task = self.manager._task
        assert task is not None
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        self.manager = BackupManager(self.hass)

    async def open(self, backup_id: str = "") -> dict[str, set[str]]:
        """Return what the page names as still open."""
        info = await self.manager.async_info()
        parts = info["open"].get(backup_id or self.backup_id, {})
        return {k: set(v) for k, v in parts.get(self.entry_id, {}).items()}

    def differs(self, wanted: dict[str, dict[str, Any]]) -> dict[str, set[str]]:
        """Compare the devices themselves with ``wanted``."""
        found = {}
        for key, now in self.now().items():
            want = wanted[key]
            parts = {
                "name": now["friendlyId"] != want["friendlyId"],
                "settings": _values(now) != _values(want),
                "links": _links(now) != _links(want),
            }
            if different := {part for part, differs in parts.items() if differs}:
                found[key] = different
        return found


def _values(device: dict[str, Any]) -> dict[str, Any]:
    return {
        entry["key"]: entry["value"]
        for entry in device["configuration"]["parameters"]
        if entry["key"] != MEASURED
    }


def _links(device: dict[str, Any]) -> dict[str, list[str]]:
    return {
        side: sorted(map(link_key, links))
        for side, links in device["linkTables"].items()
    }


@pytest.fixture
async def house(hass: HomeAssistant, gateway: FakeGateway) -> House:
    """Return a house whose devices were all lost and learned in again."""
    house = House(hass, gateway)
    await house.set_up()
    return house


def _undo_id(job: dict[str, Any]) -> str:
    undo_id = job["result"]["undo_id"]
    assert isinstance(undo_id, str)
    return undo_id


async def test_all_devices_come_back_and_the_undo_takes_all_of_it_back(
    house: House,
) -> None:
    """Without any trouble: exactly the saved state, then exactly the one before."""
    assert set(house.differs(house.saved)) == set(IDS)
    job = await house.write()
    assert [d["errors"] for d in job["result"]["devices"]] == [[]] * len(IDS)
    assert house.differs(house.saved) == {} == await house.open()
    # Each part of each device once.
    assert len(_writes(house.gateway)) == len(set(_writes(house.gateway)))

    undone = await house.undo(_undo_id(job))
    assert not any(d["errors"] for d in undone["result"]["devices"])
    assert house.differs(house.new) == {} == await house.open(_undo_id(job))


@pytest.mark.parametrize("place", ["name", "settings", "links", "between"])
async def test_a_restart_in_the_middle_leaves_nothing_unnamed(
    house: House, place: str
) -> None:
    """After it, the page names what is missing, writes only that and can undo it."""
    third = f"/devices/{IDS[2]}"
    stop_at = {
        "name": ("POST", third),
        "settings": ("PUT", f"{third}/configuration"),
        "links": ("PUT", f"{third}/linkTables"),
        "between": ("GET", third),
    }[place]
    reached = asyncio.Event()

    async def hold(method: str, path: str, body: Any) -> None:
        if (method, path) == stop_at:
            reached.set()
            await asyncio.sleep(0.3)

    check = await house.check(house.backup_id, IDS)
    house.gateway.on_request = hold
    house.manager.async_gateway_restore(check["id"])
    await asyncio.wait_for(reached.wait(), 20)
    await house.restart()
    house.gateway.on_request = None
    await asyncio.sleep(0.4)

    missing = house.differs(house.saved)
    assert {IDS[3], IDS[4], IDS[5]} <= set(missing) <= set(IDS[2:])
    named = await house.open()
    assert all(parts <= named.get(key, set()) for key, parts in missing.items())
    # What was confirmed before is not named any more.
    assert not named.keys() & {IDS[0], IDS[1]}

    first_undo = next(
        b["id"] for b in house.manager.store.describe_all() if b["safety"]
    )
    job = await house.write(devices=named)
    assert not any(d["errors"] for d in job["result"]["devices"])
    assert house.differs(house.saved) == {} == await house.open()
    # Nothing is written to a device that is done.
    assert not [p for _, p in _writes(house.gateway) if IDS[0] in p or IDS[1] in p]

    # Both undo backups together lead back to the start.
    await house.undo(_undo_id(job))
    await house.undo(first_undo)
    assert house.differs(house.new) == {}


async def test_a_gateway_that_goes_away_in_the_middle(house: House) -> None:
    """Every device it did not take is named, and can be done later."""

    async def off(method: str, path: str, body: Any) -> None:
        if (method, path) == ("PUT", f"/devices/{IDS[2]}/configuration"):
            everything = {p for _, p, _ in house.gateway.requests}
            house.gateway.drop_connection |= everything | {"/system/info"}

    check = await house.check(house.backup_id, IDS)
    house.gateway.on_request = off
    house.manager.async_gateway_restore(check["id"])
    job = await _finish(house.manager)
    assert job["state"] == "done"
    missing = house.differs(house.saved)
    assert set(missing) >= set(IDS[3:])
    results = {d["id"]: d for d in job["result"]["devices"]}
    assert all(results[key]["errors"] for key in missing)
    named = await house.open()
    assert all(parts <= named.get(key, set()) for key, parts in missing.items())

    house.gateway.on_request = None
    house.gateway.drop_connection.clear()
    job = await house.write(devices=named)
    assert not any(d["errors"] for d in job["result"]["devices"])
    assert house.differs(house.saved) == {} == await house.open()


async def test_silent_refusing_and_halfway_accepting_devices_together(
    house: House, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each trouble is named at its own device, the others are done."""
    silent, refusing, halfway, storing_other, dropping, fine = IDS
    gateway = house.gateway
    answer = gateway._answer

    def odd(method: str, path: str, body: Any = None) -> dict[str, Any]:
        if method == "PUT" and path == f"/devices/{halfway}/configuration":
            # Takes the first value only and says that all is well.
            body = {
                "configuration": {"parameters": body["configuration"]["parameters"][:1]}
            }
        elif method == "PUT" and path == f"/devices/{storing_other}/configuration":
            # Stores another value than the one that was sent.
            gateway.devices[3]["configuration"]["parameters"][0]["value"] = "topOn"
            return {"header": {"httpStatus": 200}}
        elif method == "PUT" and path == f"/devices/{dropping}/linkTables":
            # Keeps the new link and loses the one that was there.
            body = {"linkTables": {"inbound": body["linkTables"]["inbound"][1:]}}
        return answer(method, path, body)

    async def refuse(method: str, path: str, body: Any) -> None:
        for part in ("configuration", "linkTables"):
            target = f"/devices/{refusing}/{part}"
            gateway.status.pop(target, None)
            if method == "PUT" and path == target:
                gateway.status[target] = 502

    monkeypatch.setattr(gateway, "_answer", odd)
    gateway.on_request = refuse
    for part in ("configuration", "linkTables"):
        gateway.status[f"/devices/{silent}/{part}"] = 504
    job = await house.write()
    results = {d["id"]: d for d in job["result"]["devices"]}
    missing = house.differs(house.saved)
    assert missing == {
        silent: {"settings", "links"},
        refusing: {"settings", "links"},
        halfway: {"settings"},
        storing_other: {"settings"},
        dropping: {"links"},
    }
    assert results[fine]["errors"] == [] == results[silent]["errors"]
    assert len(results[silent]["open"]) == 2
    assert all(
        results[k]["errors"] for k in (refusing, halfway, storing_other, dropping)
    )
    named = await house.open()
    assert all(parts <= named.get(key, set()) for key, parts in missing.items())
    assert fine not in named

    gateway.on_request = None
    gateway.status.clear()
    monkeypatch.undo()
    job = await house.write(devices=IDS)
    assert not any(d["errors"] for d in job["result"]["devices"])
    assert house.differs(house.saved) == {} == await house.open()


async def test_an_answer_that_gets_lost_is_not_taken_for_a_failure(
    house: House, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The device has it, only the answer is gone: read back, so confirmed."""
    gateway = house.gateway
    answer = gateway._answer
    lost = f"/devices/{IDS[1]}/configuration"

    def apply_only(method: str, path: str, body: Any = None) -> dict[str, Any]:
        result = answer(method, path, body)
        if (method, path) == ("PUT", lost):
            gateway.http_status[f"PUT {lost}"] = 504
            result = {"header": {"httpStatus": 504, "message": "no answer"}}
        return result

    monkeypatch.setattr(gateway, "_answer", apply_only)
    job = await house.write()
    assert house.differs(house.saved) == {}
    result = job["result"]["devices"][1]
    assert len(result["changes"]) == 3
    assert await house.open() == {}


async def test_names_that_were_swapped_come_back(house: House) -> None:
    """The gateway takes each name once, so one of them has to wait."""
    first, second = house.gateway.devices[:2]
    first["friendlyId"], second["friendlyId"] = "Blind north", "Blind south"
    job = await house.write()
    missing = house.differs(house.saved)
    results = {d["id"]: d for d in job["result"]["devices"]}
    assert all(results[key]["errors"] for key in missing)
    named = await house.open()
    assert all(parts <= named.get(key, set()) for key, parts in missing.items())


async def test_a_restart_during_the_undo(house: House) -> None:
    """The undo itself is named as open and can be finished."""
    undo_id = _undo_id(await house.write())
    check = await house.check(undo_id, IDS)
    reached = asyncio.Event()

    async def hold(method: str, path: str, body: Any) -> None:
        if (method, path) == ("PUT", f"/devices/{IDS[3]}/configuration"):
            reached.set()
            await asyncio.sleep(0.3)

    house.gateway.on_request = hold
    house.manager.async_gateway_restore(check["id"])
    await wait_until(reached.is_set, 20)
    await house.restart()
    house.gateway.on_request = None
    await asyncio.sleep(0.4)
    missing = house.differs(house.new)
    named = await house.open(undo_id)
    assert missing and all(p <= named.get(k, set()) for k, p in missing.items())
    job = await house.write(undo_id, named)
    assert not any(d["errors"] for d in job["result"]["devices"])
    assert house.differs(house.new) == {} == await house.open(undo_id)


@pytest.mark.parametrize("whole", [True, False])
async def test_the_backup_is_not_open_any_more_after_the_undo(
    house: House, whole: bool
) -> None:
    """Only if all of it was taken back, and not while the undo is unfinished."""
    silent = f"/devices/{IDS[0]}/configuration"
    house.gateway.status[silent] = 504
    undo_id = _undo_id(await house.write())
    assert await house.open() == {IDS[0]: {"settings"}}
    house.gateway.status.clear()
    if not whole:
        await house.write(undo_id, IDS[1:])
        assert await house.open() == {IDS[0]: {"settings"}}
        return
    refused = f"/devices/{IDS[1]}/configuration"

    async def refuse(method: str, path: str, body: Any) -> None:
        house.gateway.status.pop(refused, None)
        if (method, path) == ("PUT", refused):
            house.gateway.status[refused] = 502

    house.gateway.on_request = refuse
    await house.undo(undo_id)
    assert await house.open() == {IDS[0]: {"settings"}}
    house.gateway.on_request = None
    house.gateway.status.clear()
    await house.undo(undo_id)
    assert house.differs(house.new) == {} == await house.open()
