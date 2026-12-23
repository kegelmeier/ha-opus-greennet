"""Tests for the read-only gateway backup (config_backup/gateway_engine.py)."""

from __future__ import annotations

from typing import Any

import pytest

from custom_components.opus_greennet.config_backup import gateway_engine as gb
from custom_components.opus_greennet.config_backup.saved_device import (
    saved_devices,
    saved_values,
)

pytestmark = pytest.mark.usefixtures("german_backup_texts")

ACTUATOR = "0000AA01"
SENSOR = "0000BB02"
HEATZONE = "0000CC03"


def _doc(**body: Any) -> dict[str, Any]:
    return {"header": {"httpStatus": 200, "gateway": "OPUS-IQ-DOT v1.21.30"}, **body}


def _devices() -> list[dict[str, Any]]:
    return [
        {
            "deviceId": ACTUATOR,
            "friendlyId": "Kueche-Licht",
            "location": "Kueche",
            "eeps": [{"eep": "D2-01-01"}],
            "remanCode": "SECRET-REMAN",
            "iotLabel": "SECRET-LABEL",
            "repeaterState": "off",
            "configuration": {"parameters": [{"key": "ledColor", "value": "green"}]},
            "linkTables": {"outbound": [{"deviceId": "GATEWAY"}]},
        },
        {
            "deviceId": SENSOR,
            "friendlyId": "Fenster",
            "eeps": [{"eep": "D2-06-40"}],
            "linkTables": {},
        },
        {"deviceId": "../../evil", "friendlyId": "invalid"},
    ]


class FakeGateway:
    """Records every read; answers like a 1.21.30 gateway."""

    def __init__(
        self, *, fail: set[str] | None = None, once: set[str] | None = None
    ) -> None:
        self.requests: list[str] = []
        self.fail = fail or set()
        self.once = once or set()

    async def get(self, path: str, *, timeout: float = 15.0, query: str = "") -> Any:
        self.requests.append(path + (f"?{query}" if query else ""))
        if path in self.fail or path in self.once:
            self.once.discard(path)
            raise gb.GatewayError(f"{path}: kaputt")
        if path == "/system/info":
            return _doc(systemInfo={"version": "1.21.30"})
        if path == "/devices":
            if query == "category=Heating":
                return _doc(devices=[{"deviceId": HEATZONE}])
            return _doc(devices=_devices())
        if path == "/devices/states":
            return _doc(states=[{"deviceId": ACTUATOR}])
        return _doc(**{path.rsplit("/", 1)[-1]: {"read": True}})


async def _no_pause(_: float) -> None:
    return None


async def _run(gw: FakeGateway, *, radio: bool) -> dict[str, Any]:
    return await gb.read_gateway(
        gw, radio=radio, progress=lambda _: None, pause=_no_pause
    )


async def test_cache_only_backup_reads_three_documents() -> None:
    gw = FakeGateway()
    backup = await _run(gw, radio=False)
    assert gw.requests == [
        "/system/info",
        "/devices",
        "/devices/states",
    ]
    assert [d["deviceId"] for d in backup["devices"]] == [ACTUATOR, SENSOR]
    assert backup["radio_reads"] == {}
    # The entry without a valid ID is not saved, and the backup says so.
    assert [error["path"] for error in backup["errors"]] == ["/devices"]
    assert backup["devices"][0]["remanCode"] == "SECRET-REMAN"


async def test_radio_backup_reads_actuators_and_heating_calendars_only() -> None:
    gw = FakeGateway()
    backup = await _run(gw, radio=True)
    paths = gw.requests
    assert f"/devices/{ACTUATOR}/configuration" in paths
    assert f"/devices/{ACTUATOR}/linkTables" in paths
    assert f"/devices/{ACTUATOR}/repeaterState" in paths
    assert not any(SENSOR in p for p in paths)
    assert not any("evil" in p for p in paths)
    assert f"/devices/{HEATZONE}/calendar" in paths
    assert set(backup["radio_reads"][ACTUATOR]) == set(gb.RADIO_PARTS)
    assert HEATZONE in backup["calendars"]
    assert len(paths) == len(set(paths))  # nothing repeated


async def test_a_missed_radio_read_is_repeated_once_at_the_end() -> None:
    """A device far away misses a request now and then."""
    path = f"/devices/{ACTUATOR}/configuration"
    gw = FakeGateway(once={path})
    lines: list[str] = []
    backup = await gb.read_gateway(
        gw, radio=True, progress=lines.append, pause=_no_pause
    )
    # After all others, so that the reception may have changed.
    radio = [p for p in gw.requests if p.startswith(f"/devices/{ACTUATOR}/")]
    assert radio == [
        *(f"/devices/{ACTUATOR}/{part}" for part in gb.RADIO_PARTS),
        path,
    ]
    assert set(backup["radio_reads"][ACTUATOR]) == set(gb.RADIO_PARTS)
    assert [error["path"] for error in backup["errors"]] == ["/devices"]
    assert "  [1/1] Kueche-Licht, configuration: gelesen" in lines


async def test_a_device_listed_twice_does_not_end_the_backup() -> None:
    """It is read once, and a missed part is asked for once more."""

    class Twice(FakeGateway):
        async def get(
            self, path: str, *, timeout: float = 15.0, query: str = ""
        ) -> Any:
            answer = await super().get(path, timeout=timeout, query=query)
            if path == "/devices" and not query:
                answer["devices"].insert(1, answer["devices"][0])
            return answer

    path = f"/devices/{ACTUATOR}/linkTables"
    gw = Twice(once={path})
    backup = await _run(gw, radio=True)
    assert gw.requests.count(path) == 2
    assert set(backup["radio_reads"][ACTUATOR]) == set(gb.RADIO_PARTS)
    assert [error["path"] for error in backup["errors"]] == ["/devices"]


async def test_nothing_is_repeated_if_no_device_answers() -> None:
    """Then the gateway has no radio, and each request takes its time."""
    paths = {f"/devices/{ACTUATOR}/{part}" for part in gb.RADIO_PARTS}
    gw = FakeGateway(fail=paths)
    backup = await _run(gw, radio=True)
    assert all(gw.requests.count(path) == 1 for path in paths)
    assert paths <= {error["path"] for error in backup["errors"]}


async def test_a_radio_read_that_fails_twice_is_recorded_once() -> None:
    gw = FakeGateway(fail={f"/devices/{ACTUATOR}/linkTables"})
    backup = await _run(gw, radio=True)
    assert gw.requests.count(f"/devices/{ACTUATOR}/linkTables") == 2
    assert len([e for e in backup["errors"] if "linkTables" in e["path"]]) == 1
    assert backup["errors"][-1]["path"] == f"/devices/{ACTUATOR}/linkTables"
    assert "linkTables" not in backup["radio_reads"][ACTUATOR]


@pytest.mark.parametrize(
    ("lost", "again", "read"),
    [
        ("/devices/states", False, set()),
        (f"/devices/{ACTUATOR}/linkTables", False, {"configuration"}),
        (f"/devices/{ACTUATOR}/linkTables", True, {"configuration", "repeaterState"}),
        (f"/devices/{HEATZONE}/calendar", False, set(gb.RADIO_PARTS)),
    ],
)
async def test_nothing_is_asked_after_the_gateway_went_offline(
    lost: str, again: bool, read: set[str]
) -> None:
    """Whatever was read until then stays in the backup, which says so."""

    class Offline(FakeGateway):
        async def get(
            self, path: str, *, timeout: float = 15.0, query: str = ""
        ) -> Any:
            if path == lost and (not again or path in self.requests):
                self.requests.append(path)
                raise gb.GatewayOfflineError("weg")
            return await super().get(path, timeout=timeout, query=query)

    gw = Offline(once={lost} if again else None)
    lines: list[str] = []
    backup = await gb.read_gateway(
        gw, radio=True, progress=lines.append, pause=_no_pause
    )
    assert gw.requests[-1] == lost and backup["interrupted"] == "weg"
    assert set(backup["radio_reads"][ACTUATOR]) == read
    assert len(backup["devices"]) == 2
    # The part that failed before the outage is still named.
    assert [e["path"] for e in backup["errors"][1:]] == ([lost] if again else [])
    assert lines[-1].startswith("Das Gateway ist ausgefallen: weg")
    assert "Unvollständig" in gb.summary(backup)[1]


async def test_failed_device_list_aborts() -> None:
    with pytest.raises(gb.GatewayError, match="/devices"):
        await _run(FakeGateway(fail={"/devices"}), radio=False)


def test_summary_has_no_ids_or_keys() -> None:
    backup = {
        "format": gb.FORMAT_NAME,
        "version": gb.FORMAT_VERSION,
        "created": "x",
        "radio": True,
        "devices": _devices()[:2],
        "states": {"states": []},
        "radio_reads": {ACTUATOR: {"configuration": {}, "linkTables": {}}},
        "calendars": {},
        "errors": [],
    }
    text = "\n".join(gb.summary(backup))
    assert ACTUATOR not in text and "SECRET" not in text
    assert "1 von 1 Aktoren vollständig" in text


@pytest.mark.parametrize(
    "data",
    [
        b'{"format": "ha-integration-backup", "version": 1}',
        b'{"format": "opus-gateway-backup", "version": 99}',
        b"[]",
    ],
)
def test_decode_rejects_foreign_content(data: bytes) -> None:
    with pytest.raises(gb.GatewayError):
        gb.decode_backup(data)


def test_saved_values_are_shown_for_setting_them_by_hand() -> None:
    """Names instead of keys, no measured value and no link to the gateway."""
    device = {
        "deviceId": ACTUATOR,
        "repeaterState": "off",
        "remanCode": "SECRET-REMAN",
        "configuration": {
            "parameters": [
                {"key": "ledColor", "value": "green"},
                {"key": "unknownKey", "value": 3, "unit": "s"},
                {"key": "lastVerticalMovementTime", "value": 19.1},
            ]
        },
        "linkTables": {
            "inbound": [
                {
                    "deviceId": "FEF00001",
                    "eep": "F6-02-01",
                    "channel": 1,
                    "parameters": [
                        {"key": "rocker", "value": "A0AI"},
                        {"key": "centralOn", "value": False},
                    ],
                }
            ],
            "outbound": [{"deviceId": "AABB0011"}, {"deviceId": "0000DD04"}],
        },
    }
    backup = {
        "system_info": {"systemInfo": {"eurid": "AABB0011"}},
        "devices": [device],
    }
    assert saved_values(saved_devices(backup)[ACTUATOR]) == {
        "settings": ["LED-Farbe: green", "unknownKey: 3 s", "Repeater: off"],
        "inbound": ["FEF00001 (F6-02-01, Kanal 1, Wippe A0AI, centralOn = false)"],
        "outbound": ["0000DD04"],
    }
