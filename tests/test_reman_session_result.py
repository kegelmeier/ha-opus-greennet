"""End of a remote management session as the event stream reports it.

The gateway reports the end of every remote management (ReMan) session with a
device once, as a received telegram without functions: ``telegramInfo.rorg``
is ``C5``, ``status`` is "0", "1" or "2" (succeeded, failed, aborted) and
``dbm`` the signal of the link check, where 0 means that there was none or the
device did not answer (REST API documentation 1.0, section 5.7). The result goes into
the radio journal and onto the *Remote management* sensor. It explains how a
configuration exchange ended; it is no device state and never a reason to send
anything again.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime
from unittest.mock import MagicMock, patch

import pytest

from custom_components.opus_greennet import protocol
from custom_components.opus_greennet.coordinator import OpusGreenNetCoordinator
from custom_components.opus_greennet.enocean_device import (
    EnOceanDevice,
    RemanSession,
)
from custom_components.opus_greennet.sensor import OpusGreenNetRemanStateSensor
from tests.fake_gateway import device_object

MODULE = "custom_components.opus_greennet.coordinator"
EAG_ID = "AABB0011"
DEVICE = "0507C89C"
EARLIER = datetime(2026, 12, 1, 8, 0, tzinfo=UTC)


@pytest.fixture
def coord() -> Iterator[OpusGreenNetCoordinator]:
    coordinator = OpusGreenNetCoordinator(MagicMock(), MagicMock(), EAG_ID)
    coordinator._gateway_available = True  # noqa: SLF001
    coordinator._apply_device_list(  # noqa: SLF001
        {
            "header": {"content": "devices"},
            "devices": [
                device_object(
                    DEVICE,
                    "D2-01-01",
                    states=[{"key": "switch", "value": "on"}],
                    dbm=-70,
                    lastSeen="2026-12-17T08:00:00.000+0100",
                    remanState="SuccessfullQueried",
                )
            ],
        },
        authoritative=True,
    )
    coordinator.client.reset_mock()
    with patch(f"{MODULE}.async_dispatcher_send"):
        yield coordinator


def _session_end(
    status: object, *, dbm: object = -60, device_id: str = DEVICE
) -> dict[str, object]:
    """Return the stream document of a session end (no ``functions``)."""
    return {
        "header": {"content": "telegram", "gateway": "OPUS-GW test"},
        "telegram": {
            "deviceId": device_id,
            "friendlyId": f"Device {device_id}",
            "timestamp": "2026-12-17T09:00:00.000+0100",
            "direction": "from",
            "telegramInfo": {"rorg": "C5", "status": status, "dbm": dbm},
        },
    }


def _journal(coord: OpusGreenNetCoordinator) -> list[dict[str, object]]:
    return [e for e in coord.radio_journal() if e["request"] == "reman_session"]


# ── reading the telegram ───────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("status", "result"),
    [
        ("0", "succeeded"),
        ("1", "failed"),
        ("2", "aborted"),
        (0, "succeeded"),
        (1, "failed"),
        (2, "aborted"),
    ],
)
def test_the_status_names_the_result(status, result) -> None:
    end = protocol.reman_session_end(_session_end(status)["telegram"])
    assert end == protocol.RemanSessionEnd(result=result, dbm=-60)


@pytest.mark.parametrize("dbm", [0, "0", None, "", True, "x"])
def test_a_signal_of_zero_or_none_is_no_value(dbm) -> None:
    end = protocol.reman_session_end(_session_end("0", dbm=dbm)["telegram"])
    assert end == protocol.RemanSessionEnd(result="succeeded", dbm=None)


@pytest.mark.parametrize("status", ["3", 3, "-1", "", None, True, "ok", [], {}])
def test_an_unknown_status_has_no_result(status) -> None:
    end = protocol.reman_session_end(_session_end(status)["telegram"])
    assert end == protocol.RemanSessionEnd(result=None, dbm=-60)


@pytest.mark.parametrize(
    "info",
    [None, {}, {"rorg": "D2", "status": "0", "dbm": -60}, {"rorg": "c5"}, "C5"],
)
def test_other_telegrams_are_no_session_end(info) -> None:
    telegram = {"deviceId": DEVICE, "direction": "from", "telegramInfo": info}
    assert protocol.reman_session_end(telegram) is None


def test_only_a_received_telegram_is_a_session_end() -> None:
    """The documentation gives ``direction`` "from" for every session end."""
    telegram = _session_end("0")["telegram"]
    assert protocol.reman_session_end({**telegram, "direction": "to"}) is None


# ── coordinator ────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("status", "result"), [("0", "succeeded"), ("1", "failed"), ("2", "aborted")]
)
def test_the_result_reaches_the_journal_and_the_device(coord, status, result) -> None:
    coord._handle_document(_session_end(status))  # noqa: SLF001

    session = coord.devices[DEVICE].reman_session
    assert session is not None
    assert (session.result, session.dbm) == (result, -60)
    [entry] = _journal(coord)
    assert entry["device_id"] == DEVICE
    assert entry["outcome"] == result
    assert entry["dbm"] == -60


def test_a_signal_of_zero_is_not_taken(coord) -> None:
    coord._handle_document(_session_end("0", dbm=0))  # noqa: SLF001

    device = coord.devices[DEVICE]
    assert device.reman_session is not None
    assert device.reman_session.dbm is None
    assert _journal(coord)[0]["dbm"] is None
    # Neither the signal sensor nor the last-seen time take the session end.
    assert device.dbm == -70
    assert device.last_seen == "2026-12-17T08:00:00.000+0100"


def test_the_device_state_stays_untouched_and_nothing_is_sent(coord) -> None:
    device = coord.devices[DEVICE]
    channels = {cid: (c.is_on, c.position) for cid, c in device.channels.items()}
    reman_state = device.reman_state

    coord._handle_document(_session_end("1", dbm=-55))  # noqa: SLF001

    assert {
        cid: (c.is_on, c.position) for cid, c in device.channels.items()
    } == channels
    assert device.reman_state == reman_state
    assert device.dbm == -70
    # A failed session clears up an unclear write; it never repeats one.
    assert coord.client.method_calls == []


def test_an_unknown_status_is_journalled_but_keeps_the_known_result(coord) -> None:
    known = RemanSession(result="succeeded", dbm=-50, ended_at=EARLIER)
    coord.devices[DEVICE].reman_session = known

    coord._handle_document(_session_end("7"))  # noqa: SLF001

    assert coord.devices[DEVICE].reman_session is known
    assert _journal(coord)[0]["outcome"] == "unknown"


def test_a_session_end_of_an_unknown_device_changes_nothing(coord) -> None:
    coord._handle_document(_session_end("0", device_id="01020304"))  # noqa: SLF001

    assert _journal(coord) == []
    assert coord.client.method_calls == []


async def test_an_earlier_stream_generation_overwrites_nothing(coord) -> None:
    generation = coord._stream_generation  # noqa: SLF001

    async def stream() -> AsyncIterator[dict[str, object]]:
        yield _session_end("0", dbm=-60)
        # A newer reader took over; this reader's documents are stale.
        coord._stream_generation += 1  # noqa: SLF001
        yield _session_end("2", dbm=-90)

    coord.client.async_stream = stream
    await coord._async_run_stream(generation)  # noqa: SLF001

    session = coord.devices[DEVICE].reman_session
    assert session is not None
    assert (session.result, session.dbm) == ("succeeded", -60)
    assert [entry["outcome"] for entry in _journal(coord)] == ["succeeded"]


# ── sensor ─────────────────────────────────────────────────────────────────


def _sensor(session: RemanSession | None) -> OpusGreenNetRemanStateSensor:
    device = EnOceanDevice("DEV1", "Device", [{"eep": "D2-05-02"}])
    device.reman_state = "queried"
    device.reman_session = session
    return OpusGreenNetRemanStateSensor(MagicMock(), EAG_ID, "GW", device)


def test_the_sensor_shows_the_last_session_as_attributes() -> None:
    sensor = _sensor(RemanSession(result="failed", dbm=None, ended_at=EARLIER))

    # The state stays the gateway's listed remote management state.
    assert sensor.native_value == "queried"
    assert sensor.extra_state_attributes == {
        "last_session_result": "failed",
        "last_session_dbm": None,
        "last_session_end": EARLIER,
    }


def test_the_sensor_has_no_attributes_before_a_session_ended() -> None:
    assert _sensor(None).extra_state_attributes is None


def test_the_attributes_are_translated() -> None:
    import json
    from pathlib import Path

    base = Path(__file__).parents[1] / "custom_components" / "opus_greennet"
    for name in ("strings.json", "translations/en.json", "translations/de.json"):
        data = json.loads((base / name).read_text(encoding="utf-8"))
        attributes = data["entity"]["sensor"]["reman_state"]["state_attributes"]
        assert set(attributes) == {
            "last_session_result",
            "last_session_dbm",
            "last_session_end",
        }, name
        assert set(attributes["last_session_result"]["state"]) == {
            "succeeded",
            "failed",
            "aborted",
        }, name
