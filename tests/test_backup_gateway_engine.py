"""Tests for the read-only gateway backup (config_backup/gateway_engine.py)."""

from __future__ import annotations

from typing import Any

import pytest

from custom_components.opus_greennet.config_backup import gateway_engine as gb
from custom_components.opus_greennet.config_backup.saved_device import (
    link_name,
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


ANSWERS: dict[str, Any] = {
    "configuration": {"parameters": [{"key": "ledColor", "value": "red"}]},
    "linkTables": {"inbound": [], "outbound": []},
    "repeaterState": "off",
}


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
        part = path.rsplit("/", 1)[-1]
        return _doc(**{part: ANSWERS.get(part, {"read": True})})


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
    assert "  ✓ [1/1] Kueche-Licht (Kueche), Einstellungen: gelesen" in lines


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


async def test_a_radio_read_that_fails_every_time_is_recorded_once() -> None:
    gw = FakeGateway(fail={f"/devices/{ACTUATOR}/linkTables"})
    backup = await _run(gw, radio=True)
    assert gw.requests.count(f"/devices/{ACTUATOR}/linkTables") == 1 + gb.AGAIN_ROUNDS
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
    assert lines[-1].startswith("✗ Das Gateway antwortet nicht mehr: weg")
    assert "Unvollständig" in gb.summary(backup)[1]


class ManyActuators(FakeGateway):
    """Six actuators; ``silent`` paths get no answer at all."""

    def __init__(self, *, silent: set[str] | None = None, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.silent = silent or set()

    async def get(self, path: str, *, timeout: float = 15.0, query: str = "") -> Any:
        if path in self.silent:
            self.requests.append(path)
            raise gb.GatewayNoAnswerError("stumm")
        answer = await super().get(path, timeout=timeout, query=query)
        if path == "/devices":
            first = answer["devices"][0]
            answer["devices"] = (
                [] if query else [{**first, "deviceId": did} for did in MANY]
            )
        return answer


MANY = [f"0000AA0{number}" for number in range(1, 7)]


async def _paced(gw: FakeGateway) -> tuple[dict[str, Any], list[float], list[str]]:
    waits: list[float] = []
    lines: list[str] = []

    async def pause(seconds: float) -> None:
        waits.append(seconds)

    backup = await gb.read_gateway(gw, radio=True, progress=lines.append, pause=pause)
    return backup, waits, lines


async def test_one_device_out_of_reach_does_not_slow_the_backup_down() -> None:
    gw = ManyActuators(fail={f"/devices/{MANY[1]}/{part}" for part in gb.RADIO_PARTS})
    backup, waits, _ = await _paced(gw)
    first_pass = len(MANY) * len(gb.RADIO_PARTS)
    assert set(waits[:first_pass]) == {gb.READ_PAUSE}
    assert backup["interrupted"] is None and len(backup["errors"]) == 3


async def test_missing_parts_are_asked_again_until_they_are_read() -> None:
    """Up to two times, with a rest before the second round."""
    paths = [f"/devices/{MANY[1]}/{part}" for part in gb.RADIO_PARTS]

    class Late(ManyActuators):
        async def get(
            self, path: str, *, timeout: float = 15.0, query: str = ""
        ) -> Any:
            # The first comes back in round 1, the second in round 2, the third never.
            wanted = {paths[0]: 1, paths[1]: 2}.get(path, 9)
            if path in paths and self.requests.count(path) < wanted:
                self.requests.append(path)
                raise gb.GatewayError("zu schwach")
            return await super().get(path, timeout=timeout, query=query)

    gw = Late()
    backup, waits, lines = await _paced(gw)
    assert [gw.requests.count(path) for path in paths] == [2, 3, 1 + gb.AGAIN_ROUNDS]
    assert waits.count(gb.AGAIN_REST) == gb.AGAIN_ROUNDS - 1
    assert "Noch einmal werden 3 Teile abgefragt." in lines
    assert (
        f"2 Teile fehlen noch. 30 s Pause, dann Versuch 2 von {gb.AGAIN_ROUNDS}."
        in lines
    )
    assert [error["path"] for error in backup["errors"]] == [paths[2]]
    assert set(backup["radio_reads"][MANY[1]]) == {"configuration", "linkTables"}


async def test_no_further_round_once_everything_is_read() -> None:
    gw = ManyActuators(once={f"/devices/{MANY[1]}/linkTables"})
    backup, waits, lines = await _paced(gw)
    assert gb.AGAIN_REST not in waits and backup["errors"] == []
    assert "Noch einmal wird 1 Teil abgefragt." in lines


async def test_a_round_does_not_end_with_a_rest_of_its_own() -> None:
    """The rest before the next round follows anyway, and after the last nothing."""
    lost = [f"/devices/{did}/configuration" for did in MANY[:4]]
    gw = ManyActuators(fail=set(lost))
    backup, waits, _ = await _paced(gw)
    assert all(gw.requests.count(path) == 1 + gb.AGAIN_ROUNDS for path in lost)
    # Every round ends with the fourth failure in a row.
    assert gb.FAILED_REST not in waits
    assert waits.count(gb.AGAIN_REST) == gb.AGAIN_ROUNDS - 1
    assert waits[-1] == gb.READ_PAUSE and len(backup["errors"]) == 4


def _asked_by_round(gw: FakeGateway, did: str) -> list[str]:
    """Return the parts of a device in the order asked, without the first pass."""
    parts = [path.rsplit("/", 1)[1] for path in gw.requests if f"/{did}/" in path]
    return parts[len(gb.RADIO_PARTS) :]


async def test_a_silent_device_is_asked_for_one_part_in_each_round() -> None:
    """Each round begins with another part than the one before."""
    gw = ManyActuators(fail={f"/devices/{MANY[1]}/{part}" for part in gb.RADIO_PARTS})
    backup, waits, lines = await _paced(gw)
    first, second, _ = gb.RADIO_PARTS
    assert _asked_by_round(gw, MANY[1]) == [first, second]
    skipped = [line for line in lines if line.endswith(": ausgelassen")]
    assert len(skipped) == 2 * gb.AGAIN_ROUNDS
    # Nothing is left to ask in such a round, so only the rest between rounds follows.
    assert gb.FAILED_REST not in waits and waits[-1] == gb.AGAIN_REST
    assert waits.count(gb.AGAIN_REST) == gb.AGAIN_ROUNDS - 1
    assert len(backup["errors"]) == 3


async def test_a_device_that_answers_is_asked_for_all_its_parts() -> None:
    """Also after a part of it failed; another silent device does not matter."""
    first, second, third = (f"/devices/{MANY[1]}/{part}" for part in gb.RADIO_PARTS)

    class Back(ManyActuators):
        async def get(
            self, path: str, *, timeout: float = 15.0, query: str = ""
        ) -> Any:
            if path == second and self.requests.count(path) == 2:
                self.fail.discard(path)
            return await super().get(path, timeout=timeout, query=query)

    other = {f"/devices/{MANY[2]}/{part}" for part in gb.RADIO_PARTS}
    gw = Back(once={first, third}, fail={second, *other})
    backup, _, lines = await _paced(gw)
    # The second part failed in the first round, the third was asked all the same:
    # what is skipped there are two parts of the other device.
    second_round = next(n for n, line in enumerate(lines) if "dann Versuch 2" in line)
    skipped = [line for line in lines[:second_round] if line.endswith("ausgelassen")]
    assert len(skipped) == 2
    assert _asked_by_round(gw, MANY[1]) == [*gb.RADIO_PARTS, gb.RADIO_PARTS[1]]
    assert set(backup["radio_reads"][MANY[1]]) == set(gb.RADIO_PARTS)
    assert {error["path"] for error in backup["errors"]} == other


async def test_the_backup_ends_if_the_gateway_is_gone_before_a_further_round() -> None:
    path = f"/devices/{MANY[1]}/linkTables"

    class Gone(ManyActuators):
        async def get(
            self, path: str, *, timeout: float = 15.0, query: str = ""
        ) -> Any:
            if path == "/system/info" and path in self.requests:
                self.fail.add(path)
            return await super().get(path, timeout=timeout, query=query)

    gw = Gone(fail={path})
    backup, _, lines = await _paced(gw)
    assert gw.requests.count(path) == 2 and gw.requests[-1] == "/system/info"
    assert (
        f"1 Teil fehlt noch. 30 s Pause, dann Versuch 2 von {gb.AGAIN_ROUNDS}." in lines
    )
    assert backup["interrupted"] == "/system/info: kaputt"


async def test_several_failed_reads_in_a_row_give_the_gateway_a_rest() -> None:
    """It is asked whether it still answers before the backup goes on."""
    missed = {f"/devices/{did}/{part}" for did in MANY[:2] for part in gb.RADIO_PARTS}
    gw = ManyActuators(once=set(missed))
    backup, waits, lines = await _paced(gw)
    assert waits[:5] == [gb.READ_PAUSE] * 3 + [gb.FAILED_REST, gb.READ_PAUSE]
    assert waits.count(gb.FAILED_REST) == 1
    after_rest = gw.requests.index(f"/devices/{MANY[1]}/configuration") + 1
    assert gw.requests[after_rest] == "/system/info"
    assert "  ! Mehrere Abfragen sind fehlgeschlagen. 10 s Pause." in lines
    # All of it was read in the second attempt.
    assert backup["interrupted"] is None and backup["errors"] == []


async def test_the_backup_ends_if_the_gateway_is_gone_after_the_rest() -> None:
    missed = {f"/devices/{did}/{part}" for did in MANY[:2] for part in gb.RADIO_PARTS}

    class Gone(ManyActuators):
        async def get(
            self, path: str, *, timeout: float = 15.0, query: str = ""
        ) -> Any:
            if path == "/system/info" and path in self.requests:
                self.fail.add(path)
            return await super().get(path, timeout=timeout, query=query)

    gw = Gone(fail=missed)
    backup, _, _ = await _paced(gw)
    assert gw.requests[-1] == "/system/info"
    assert backup["interrupted"] == "/system/info: kaputt"
    assert len(backup["errors"]) == 4


async def test_a_gateway_without_system_information_is_not_asked_for_it() -> None:
    missed = {f"/devices/{did}/{part}" for did in MANY[:2] for part in gb.RADIO_PARTS}
    gw = ManyActuators(fail={*missed, "/system/info"})
    backup, waits, _ = await _paced(gw)
    assert gb.FAILED_REST in waits and backup["interrupted"] is None
    assert gw.requests.count("/system/info") == 1


async def test_a_device_the_gateway_does_not_answer_for_is_left_alone() -> None:
    silent = f"/devices/{MANY[1]}/configuration"
    gw = ManyActuators(silent={silent})
    backup, waits, lines = await _paced(gw)
    assert [path for path in gw.requests if MANY[1] in path] == [silent]
    assert waits.count(gb.NO_ANSWER_REST) == 1
    assert "  ! Das Gateway hat nicht rechtzeitig geantwortet. 60 s Pause." in lines
    assert backup["interrupted"] is None
    assert backup["errors"] == [{"path": silent, "error": "stumm"}]
    assert set(backup["radio_reads"][MANY[2]]) == set(gb.RADIO_PARTS)


async def test_a_silent_device_is_not_asked_again_for_a_part_that_failed() -> None:
    """Its first part failed in the usual way, the second got no answer."""
    failed = f"/devices/{MANY[1]}/configuration"
    silent = f"/devices/{MANY[1]}/linkTables"
    gw = ManyActuators(fail={failed}, silent={silent})
    backup, _, _ = await _paced(gw)
    assert [path for path in gw.requests if MANY[1] in path] == [failed, silent]
    assert [error["path"] for error in backup["errors"]] == [failed, silent]


async def test_the_other_calendars_are_not_asked_after_one_without_an_answer() -> None:
    class Zones(FakeGateway):
        async def get(
            self, path: str, *, timeout: float = 15.0, query: str = ""
        ) -> Any:
            if path.endswith("/calendar"):
                self.requests.append(path)
                raise gb.GatewayNoAnswerError("stumm")
            answer = await super().get(path, timeout=timeout, query=query)
            if query:
                answer["devices"].append({"deviceId": "0000BB02"})
            return answer

    gw = Zones()
    backup = await _run(gw, radio=True)
    assert [path for path in gw.requests if "calendar" in path] == [
        f"/devices/{HEATZONE}/calendar"
    ]
    assert backup["calendars"] == {} and backup["interrupted"] is None
    # Both are missing, so the result names both.
    assert gb.report(backup)[1].count("(Heizkalender)") == 1
    assert gb.report(backup)[1].endswith("Fenster (Heizkalender)")


@pytest.mark.parametrize(
    ("part", "answer"),
    [
        ("configuration", {"parameters": []}),
        ("linkTables", {}),
        ("linkTables", {"inbound": None}),
        ("repeaterState", " "),
    ],
)
async def test_an_empty_answer_does_not_pass_for_a_read(
    part: str, answer: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The stored values would be shown as if they were current."""
    monkeypatch.setitem(ANSWERS, part, answer)
    backup = await _run(FakeGateway(), radio=True)
    assert part not in backup["radio_reads"][ACTUATOR]
    assert gb.report(backup)[0] == "note"
    assert "0 von 1 Aktoren vollständig" in "\n".join(gb.summary(backup))


@pytest.mark.parametrize("again", [False, True])
async def test_the_backup_ends_at_the_second_read_without_an_answer(
    again: bool,
) -> None:
    """Also if that happens in the second attempt."""
    first = f"/devices/{MANY[1]}/configuration"
    second = f"/devices/{MANY[3]}/linkTables"

    class Silent(ManyActuators):
        async def get(
            self, path: str, *, timeout: float = 15.0, query: str = ""
        ) -> Any:
            if again and path == second and path in self.requests:
                self.silent.add(path)
            return await super().get(path, timeout=timeout, query=query)

    gw = Silent(
        silent={first} if again else {first, second}, once={second} if again else None
    )
    backup, _, _ = await _paced(gw)
    assert gw.requests[-1] == second and backup["interrupted"] == "stumm"
    assert [error["path"] for error in backup["errors"]] == [first, second]


async def test_in_the_second_attempt_a_silent_device_is_left_alone_too() -> None:
    """Two of its parts without an answer are one device, not two."""
    paths = [f"/devices/{MANY[1]}/{part}" for part in gb.RADIO_PARTS]

    class Silent(ManyActuators):
        async def get(
            self, path: str, *, timeout: float = 15.0, query: str = ""
        ) -> Any:
            if path in paths and path in self.requests:
                self.silent.add(path)
            return await super().get(path, timeout=timeout, query=query)

    gw = Silent(once=set(paths))
    backup, waits, _ = await _paced(gw)
    assert [gw.requests.count(path) for path in paths] == [2, 1, 1]
    assert waits.count(gb.NO_ANSWER_REST) == 1 and backup["interrupted"] is None
    assert [error["path"] for error in backup["errors"]] == paths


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
        "radio_reads": {ACTUATOR: dict.fromkeys(gb.RADIO_PARTS, {})},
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
        "settings": ["LED-Farbe: Grün", "unknownKey: 3 s", "Repeater: off"],
        "inbound": ["FEF00001 (F6-02-01, Kanal 1, Wippe A0AI, centralOn = false)"],
        "outbound": ["…DD04"],
    }


def test_a_linked_device_nobody_knows_is_not_named_in_full() -> None:
    """It can be a gateway that is no longer in use; its ID is its password."""
    button = {"deviceId": "0000EE05", "eep": "F6-02-01"}
    odd = {"deviceId": "Group 7"}
    labels = {"0000DD04": "Lamp", "0000DD06": ""}
    named = [link_name({"deviceId": key}, labels) for key in ("0000DD04", "0000dd06")]
    assert named == ["Lamp, 0000DD04", "0000dd06"]
    assert link_name(button) == "0000EE05" and link_name(odd) == "Group 7"
    # The device reports to it, so it is no button.
    assert link_name(button, side="outbound") == "…EE05"


STORED = {
    "deviceId": ACTUATOR,
    "friendlyId": "Kueche-Licht",
    "repeaterState": "off",
    "configuration": {
        "lastUpdateTime": "2026-01-31T21:12:07.267+0100",
        "parameters": [{"key": "ledColor", "value": "green"}],
    },
    "linkTables": {"outbound": [{"deviceId": "GATEWAY"}]},
}
NOT_BY_RADIO = (
    "Per Funk nicht gelesen, gesichert ist der Stand aus dem Speicher des Gateways: "
)
NOT_AT_ALL = "Fehlt, auch das Gateway hatte dazu nichts gespeichert: "


@pytest.mark.parametrize(
    ("changes", "read", "notes"),
    [
        (
            {},
            (),
            [
                f"{NOT_BY_RADIO}Einstellungen (Stand 2026-01-31 21:12), "
                "Verknüpfungen (Stand unbekannt), Repeater (Stand unbekannt)"
            ],
        ),
        (
            {},
            ("configuration", "repeaterState"),
            [f"{NOT_BY_RADIO}Verknüpfungen (Stand unbekannt)"],
        ),
        ({}, gb.RADIO_PARTS, None),
        # Not every actuator can repeat; that one is not missing.
        ({"repeaterState": None}, ("configuration", "linkTables"), None),
        # The gateway may write anything; the note never repeats it.
        (
            {"configuration": {"lastUpdateTime": "bald", "parameters": [{}]}},
            ("linkTables", "repeaterState"),
            [f"{NOT_BY_RADIO}Einstellungen (Stand unbekannt)"],
        ),
        (
            {"configuration": {"lastUpdateTime": 5, "parameters": []}},
            ("linkTables",),
            [f"{NOT_BY_RADIO}Repeater (Stand unbekannt)", f"{NOT_AT_ALL}Einstellungen"],
        ),
        # Learned in just now.
        (
            {"linkTables": None, "repeaterState": None},
            ("configuration",),
            [f"{NOT_AT_ALL}Verknüpfungen, Repeater"],
        ),
    ],
)
def test_a_gap_names_what_the_gateway_had_stored(
    changes: dict[str, Any], read: tuple[str, ...], notes: list[str] | None
) -> None:
    device = {k: v for k, v in {**STORED, **changes}.items() if v is not None}
    backup = {
        "radio": True,
        "devices": [device],
        "radio_reads": {ACTUATOR: {part: {"read": True} for part in read}},
    }
    assert gb.stored_notes(backup).get(ACTUATOR) == notes
    lines = gb.summary(backup)
    assert [line for line in lines if line.startswith("  Kueche-Licht: ")] == [
        f"  Kueche-Licht: {note}" for note in notes or []
    ]


def test_without_radio_nothing_counts_as_a_gap() -> None:
    assert gb.stored_notes({"devices": [STORED], "radio_reads": {}}) == {}


async def test_an_actuator_learned_in_just_now_is_asked_for_everything(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The gateway lists its settings before its links and its repeater mode."""
    new = {k: STORED[k] for k in ("deviceId", "friendlyId", "configuration")}
    unknown = {"deviceId": SENSOR, "friendlyId": "Fenster"}
    monkeypatch.setitem(globals(), "_devices", lambda: [new, unknown])
    gw = FakeGateway()
    backup = await _run(gw, radio=True)
    assert set(backup["radio_reads"]) == {ACTUATOR}
    assert set(backup["radio_reads"][ACTUATOR]) == set(gb.RADIO_PARTS)
    assert gb.stored_notes(backup) == {}


@pytest.mark.parametrize(
    ("fields", "text"),
    [
        (
            {"dbm": -86, "lastSeen": "2026-01-31T22:41:44.843+0100"},
            "letztes Signal -86 dBm (2026-01-31 22:41)",
        ),
        ({"dbm": -70.5, "lastSeen": "gestern"}, "letztes Signal -70.5 dBm"),
        ({"dbm": "laut"}, None),
        ({"dbm": True}, None),
        ({"dbm": 0, "lastSeen": "2026-01-31T22:41:00+0100"}, None),
        ({}, None),
    ],
)
async def test_the_log_shows_the_last_signal_of_an_actuator(
    fields: dict[str, Any], text: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In the line of each actuator, and again where it was not read completely."""
    monkeypatch.setitem(globals(), "_devices", lambda: [{**STORED, **fields}])
    lines: list[str] = []
    gw = FakeGateway(fail={f"/devices/{ACTUATOR}/linkTables"})
    backup = await gb.read_gateway(
        gw, radio=True, progress=lines.append, pause=_no_pause
    )
    first = "  ! [1/1] Kueche-Licht: 2 Teile gelesen"
    assert (f"{first}, {text}" if text else first) in lines
    notes = [f"{NOT_BY_RADIO}Verknüpfungen (Stand unbekannt)"]
    assert gb.stored_notes(backup)[ACTUATOR] == [
        *notes,
        *([f"Empfang: {text}"] if text else []),
    ]


ALL_BUT_SETTINGS = ("linkTables", "repeaterState")


def _aged(created: str | None) -> dict[str, Any]:
    """Return a backup made then, with settings stored at 20:12:07 UTC."""
    reads = {ACTUATOR: {part: {"read": True} for part in ALL_BUT_SETTINGS}}
    return {"created": created, "devices": [STORED], "radio_reads": reads}


@pytest.mark.parametrize(
    ("created", "outcome"),
    [
        ("2026-02-01T20:12:00+00:00", "successful"),
        ("2026-02-01T20:13:00+00:00", "note"),
        # The clock of the gateway may be ahead a little, not by a day.
        ("2026-01-31T19:30:00+00:00", "successful"),
        ("2026-01-30T19:30:00+00:00", "note"),
        # Without an offset or a time at all its age is unknown.
        ("2026-02-01T20:12:00", "note"),
        ("x", "note"),
        (None, "note"),
    ],
)
def test_the_result_depends_on_the_age_of_stored_settings(
    created: str | None, outcome: str
) -> None:
    found, text = gb.report(_aged(created))
    assert found == outcome
    assert text == (
        "Ergebnis: Erfolgreich. Alles ist da, bei 1 Aktoren teilweise aus dem Speicher "
        "des Gateways, höchstens 24 Stunden alt."
        if outcome == "successful"
        else "Ergebnis: Erfolgreich mit Hinweis. Alles ist da, aber bei diesen Aktoren "
        "sind gespeicherte Werte älter als 24 Stunden oder ihr Alter ist unbekannt: "
        "Kueche-Licht"
    )


@pytest.mark.parametrize(
    ("changes", "outcome", "text"),
    [
        ({}, "successful", "Ergebnis: Erfolgreich. Alles ist da."),
        # Known for the settings only, however recent these are.
        (
            {"radio_reads": {ACTUATOR: {"configuration": {}, "repeaterState": {}}}},
            "note",
            "Kueche-Licht",
        ),
        (
            {"radio_reads": {ACTUATOR: {}}, "devices": [{**STORED, "linkTables": 0}]},
            "incomplete",
            "Ergebnis: Unvollständig. Es fehlt: Kueche-Licht (Verknüpfungen)",
        ),
        (
            {"errors": [{"path": f"/devices/{ACTUATOR}/calendar", "error": "x"}]},
            "incomplete",
            "Ergebnis: Unvollständig. Es fehlt: Kueche-Licht (Heizkalender)",
        ),
        (
            {"errors": [{"path": "/system/info", "error": "x"}]},
            "incomplete",
            "Ergebnis: Unvollständig. Es fehlt: /system/info",
        ),
        ({"errors": [{"path": "/devices", "error": "x"}]}, "note", "ohne gültige"),
        ({"interrupted": "weg"}, "incomplete", "nicht mehr geantwortet"),
    ],
)
def test_the_result_says_whether_everything_is_there(
    changes: dict[str, Any], outcome: str, text: str
) -> None:
    backup = {**_aged("2026-01-31T21:00:00+00:00"), "radio_reads": {}, **changes}
    found, line = gb.report(backup)
    assert found == outcome and text in line
    assert gb.summary(backup)[-1] == line


async def test_the_log_names_devices_as_in_home_assistant() -> None:
    """With their room; the ID stays next to it where an error is listed."""
    lines: list[str] = []
    path = f"/devices/{ACTUATOR}/linkTables"
    places = {ACTUATOR: ("Deckenlampe", "Küche unten")}
    backup = await gb.read_gateway(
        FakeGateway(fail={path}),
        radio=True,
        progress=lines.append,
        pause=_no_pause,
        places=places,
    )
    label = "Deckenlampe (Küche unten, Gateway: Kueche-Licht)"
    assert f"  ! [1/1] {label}: 2 Teile gelesen" in lines
    assert f"  ! [1/1] {label}, Verknüpfungen: keine Antwort" in lines
    text = gb.summary(backup, places)
    assert f"  {label}, {ACTUATOR}, Verknüpfungen: {path}: kaputt" in text
    assert text[-1].endswith(label)


@pytest.mark.parametrize(
    ("place", "label"),
    [
        (None, "Kueche-Licht (Kueche)"),
        (("Lampe", None), "Lampe (Kueche, Gateway: Kueche-Licht)"),
        ((None, "Diele"), "Kueche-Licht (Diele)"),
        (("Lampe", "Diele"), "Lampe (Diele, Gateway: Kueche-Licht)"),
        (("Kueche-Licht", "Diele"), "Kueche-Licht (Diele)"),
    ],
)
def test_the_gateway_fills_in_what_home_assistant_does_not_know(
    place: tuple[str | None, str | None] | None, label: str
) -> None:
    places = {ACTUATOR: place} if place else None
    assert gb.device_label(_devices()[0], places) == label
    assert gb.device_label({"deviceId": ACTUATOR}) == ACTUATOR
    nowhere = {"deviceId": ACTUATOR, "friendlyId": "A"}
    assert gb.device_label(nowhere, {ACTUATOR: ("B", None)}) == "B (Gateway: A)"


class _WrongCode(FakeGateway):
    """Lists a wrong secure code for its actuator, as 1.21.31 did for a blind."""

    now = "WrongSecureCode"
    returned_id = ACTUATOR

    async def get(self, path: str, *, timeout: float = 15.0, query: str = "") -> Any:
        answer = await super().get(path, timeout=timeout, query=query)
        if path == f"/devices/{ACTUATOR}":
            return _doc(device={"deviceId": self.returned_id, "remanState": self.now})
        if path == "/devices" and not query:
            other = {**answer["devices"][0], "deviceId": "0000AA99"}
            answer["devices"][0]["remanState"] = "WrongSecureCode"
            answer["devices"].insert(1, other)
        return answer


async def test_a_device_with_a_wrong_secure_code_is_asked_once() -> None:
    """Asking again only takes time; the log says why and what fills the gap."""
    gw = _WrongCode(fail={f"/devices/{ACTUATOR}/{part}" for part in gb.RADIO_PARTS})
    lines: list[str] = []
    pauses: list[float] = []

    async def pause(seconds: float) -> None:
        pauses.append(seconds)

    backup = await gb.read_gateway(gw, radio=True, progress=lines.append, pause=pause)
    asked = [path for path in gw.requests if path.startswith(f"/devices/{ACTUATOR}/")]
    assert asked == [f"/devices/{ACTUATOR}/{part}" for part in gb.RADIO_PARTS]
    assert set(pauses) == {gb.READ_PAUSE}
    assert set(backup["radio_reads"]["0000AA99"]) == set(gb.RADIO_PARTS)
    log = "\n".join(lines)
    assert "0 Teile gelesen, falscher Sicherheitscode" in log
    assert log.count("falscher Sicherheitscode") == 1
    assert "keine Antwort" not in log and "Noch einmal" not in log
    notes = gb.stored_notes(backup)
    assert list(notes) == [ACTUATOR]
    assert any("falschen Sicherheitscode" in note for note in notes[ACTUATOR])


async def test_a_device_that_answers_is_asked_again_whatever_is_listed() -> None:
    """What the gateway lists can be out of date."""
    path = f"/devices/{ACTUATOR}/linkTables"
    gw = _WrongCode(once={path})
    backup = await _run(gw, radio=True)
    assert gw.requests.count(path) == 2
    assert set(backup["radio_reads"][ACTUATOR]) == set(gb.RADIO_PARTS)
    assert gb.stored_notes(backup) == {}

    gw = _WrongCode(fail={path})
    backup = await _run(gw, radio=True)
    assert "falschen Sicherheitscode" not in str(gb.stored_notes(backup))


@pytest.mark.parametrize("unknown", [False, True])
async def test_a_wrong_secure_code_has_to_be_confirmed(unknown: bool) -> None:
    """All reads failed, but the gateway does not list the reason any more."""
    paths = {f"/devices/{ACTUATOR}/{part}" for part in gb.RADIO_PARTS}
    gw = _WrongCode(once=set(paths))
    gw.now = "NoResponse"
    if unknown:
        gw.fail = {f"/devices/{ACTUATOR}"}
    backup = await _run(gw, radio=True)
    assert all(gw.requests.count(path) == 2 for path in paths)
    assert set(backup["radio_reads"][ACTUATOR]) == set(gb.RADIO_PARTS)


@pytest.mark.parametrize("reason", ["changed", "unavailable", "other_device"])
async def test_stale_code_is_not_saved_as_the_reason_for_persistent_failures(
    reason: str,
) -> None:
    """Only a matching, fresh status can explain failed reads in a saved backup."""
    paths = {f"/devices/{ACTUATOR}/{part}" for part in gb.RADIO_PARTS}
    gw = _WrongCode(fail=set(paths))
    if reason == "changed":
        gw.now = "NoResponse"
    elif reason == "unavailable":
        gw.fail.add(f"/devices/{ACTUATOR}")
    else:
        gw.returned_id = SENSOR
    backup = await _run(gw, radio=True)
    assert gw.requests.count(f"/devices/{ACTUATOR}") == 1
    assert any(gw.requests.count(path) > 1 for path in paths)
    assert "falschen Sicherheitscode" not in str(gb.stored_notes(backup))
