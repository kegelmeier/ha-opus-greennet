"""What keeps people and blinds safe does not wait behind other commands."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er

from custom_components.opus_greennet.api import BlindMove
from custom_components.opus_greennet.const import DOMAIN
from custom_components.opus_greennet.coordinator import (
    blind_move,
    command_replaces,
    command_urgency,
)
from tests.fake_gateway import EURID, FakeGateway, device_object
from tests.ha_helpers import setup_bridge, wait_for_entity, wait_until

BLINDS = [f"0511B0{number:02X}" for number in range(12)]


def _sent(gateway: FakeGateway) -> list[tuple[str, dict[str, str]]]:
    """Return the commands in the order the gateway got them."""
    return [
        (
            path.split("/")[2],
            {item["key"]: item["value"] for item in body["state"]["functions"]},
        )
        for method, path, body in gateway.requests
        if method == "PUT"
    ]


@pytest.fixture
async def blinds(hass: HomeAssistant, gateway: FakeGateway) -> list[str]:
    """Return the blinds of a gateway that takes its time for every command."""
    gateway.devices = [
        device_object(
            blind,
            "D2-05-00",
            states=[
                {"key": "position", "value": "0"},
                {"key": "lockingMode", "value": "unblock"},
            ],
        )
        for blind in BLINDS
    ]
    for blind in BLINDS:
        gateway.delays[f"/devices/{blind}/state"] = 0.03
    await setup_bridge(hass, gateway)
    return [await wait_for_entity(hass, "cover", f"{EURID}_{one}") for one in BLINDS]


def _call(hass: HomeAssistant, service: str, target: Any) -> asyncio.Task[Any]:
    return asyncio.ensure_future(
        hass.services.async_call("cover", service, {"entity_id": target}, blocking=True)
    )


async def test_a_stop_goes_before_commands_for_other_blinds(
    hass: HomeAssistant, gateway: FakeGateway, blinds: list[str]
) -> None:
    gateway.requests.clear()
    everything = _call(hass, "close_cover", blinds)
    await wait_until(lambda: len(_sent(gateway)) >= 2)
    sent = len(_sent(gateway))
    await _call(hass, "stop_cover", blinds[0])
    await everything

    commands = _sent(gateway)
    # At most the one in flight and the next one went first.
    assert commands.index((BLINDS[0], {"stop": "true"})) <= sent + 1
    assert len(commands) == len(BLINDS) + 1


async def test_opening_goes_before_closing_others_but_after_a_stop(
    hass: HomeAssistant, gateway: FakeGateway, blinds: list[str]
) -> None:
    gateway.requests.clear()
    closing = _call(hass, "close_cover", blinds[:8])
    await wait_until(lambda: len(_sent(gateway)) >= 1)
    opening = _call(hass, "open_cover", blinds[8:])
    await asyncio.sleep(0)
    stop = _call(hass, "stop_cover", blinds[0])
    await asyncio.gather(closing, opening, stop)

    commands = _sent(gateway)
    opened = [commands.index((blind, {"position": "0"})) for blind in BLINDS[8:]]
    assert commands.index((BLINDS[0], {"stop": "true"})) < min(opened)
    # Nothing was left to open when the other blinds closed.
    assert max(opened) < len(commands) - 1
    assert max(opened) - min(opened) == len(opened) - 1


@pytest.mark.parametrize(
    ("functions", "urgency"),
    [
        ([{"key": "stop", "value": "true"}], 2),
        ([{"key": "channel", "value": "1"}, {"key": "stop", "value": "true"}], 2),
        ([{"key": "position", "value": "0"}], 0),
        ([{"key": "lockingMode", "value": "block"}], 1),
        ([{"key": "lockingMode", "value": "unblock"}], 0),
        ([{"key": "position", "value": "100"}], 0),
        ([{"key": "channel", "value": "0"}, {"key": "switch", "value": "on"}], 0),
    ],
)
def test_what_is_urgent(functions: list[dict[str, str]], urgency: int) -> None:
    assert command_urgency(functions) == urgency


@pytest.mark.parametrize(
    ("functions", "move"),
    [
        ([{"key": "position", "value": "0"}], BlindMove.OPENS),
        (
            [{"key": "channel", "value": "1"}, {"key": "position", "value": "0"}],
            BlindMove.OPENS,
        ),
        ([{"key": "position", "value": "100"}], BlindMove.MOVES),
        ([{"key": "angle", "value": "0"}], BlindMove.MOVES),
        ([{"key": "stop", "value": "true"}], BlindMove.NONE),
        ([{"key": "lockingMode", "value": "unblock"}], BlindMove.NONE),
        ([{"key": "switch", "value": "on"}], BlindMove.NONE),
        ([{"key": "dimValue", "value": "0"}], BlindMove.NONE),
        ([{"key": "temperatureSetpoint", "value": "20"}], BlindMove.NONE),
        ([{"key": "unlock", "value": "allowed"}], BlindMove.NONE),
    ],
)
def test_what_moves_a_blind(functions: list[dict[str, str]], move: BlindMove) -> None:
    assert blind_move(functions) is move


async def test_a_light_keeps_its_turn_when_all_blinds_open(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    light = "0511C001"
    gateway.devices = [
        device_object(one, "D2-05-00", states=[{"key": "position", "value": "100"}])
        for one in BLINDS
    ] + [device_object(light, "D2-01-01", states=[{"key": "switch", "value": "off"}])]
    for device in (*BLINDS, light):
        gateway.delays[f"/devices/{device}/state"] = 0.03
    await setup_bridge(hass, gateway)
    blinds = [
        await wait_for_entity(hass, "cover", f"{EURID}_{blind}") for blind in BLINDS
    ]
    lamp = await wait_for_entity(hass, "switch", f"{EURID}_{light}")
    gateway.requests.clear()

    first = _call(hass, "close_cover", blinds[0])
    await wait_until(lambda: len(_sent(gateway)) == 1)
    switched = asyncio.ensure_future(
        hass.services.async_call(
            "switch", "turn_on", {"entity_id": lamp}, blocking=True
        )
    )
    await asyncio.sleep(0)
    opening = _call(hass, "open_cover", blinds[1:])
    await asyncio.gather(first, switched, opening)

    assert _sent(gateway)[1] == (light, {"switch": "on"})
    assert len(_sent(gateway)) == len(BLINDS) + 1


# ── the same stop or question while the first one waits ─────────────────────


def _query(hass: HomeAssistant, device_id: str) -> asyncio.Task[Any]:
    return asyncio.ensure_future(
        hass.services.async_call(
            DOMAIN, "query_device_status", {"device_id": device_id}, blocking=True
        )
    )


async def _occupied(hass: HomeAssistant, gateway: FakeGateway) -> asyncio.Task[Any]:
    """Send a command for another blind and return while it is on its way."""
    gateway.requests.clear()
    gateway.delays[f"/devices/{BLINDS[11]}/state"] = 0.1
    entity_id = er.async_get(hass).async_get_entity_id(
        "cover", DOMAIN, f"{EURID}_{BLINDS[11]}"
    )
    first = _call(hass, "open_cover", entity_id)
    await wait_until(lambda: len(_sent(gateway)) == 1)
    return first


STOP = {"stop": "true"}
QUERY = {"query": "status"}


async def test_the_same_stop_and_question_wait_only_once(
    hass: HomeAssistant, gateway: FakeGateway, blinds: list[str]
) -> None:
    first = await _occupied(hass, gateway)
    many = [_call(hass, "stop_cover", blinds[0]) for _ in range(40)]
    many += [_query(hass, BLINDS[1]) for _ in range(40)]
    many += [_call(hass, "stop_cover", blinds[1])]
    await asyncio.gather(first, *many)

    assert sorted(_sent(gateway)[1:], key=str) == [
        (BLINDS[0], STOP),
        (BLINDS[1], QUERY),
        (BLINDS[1], STOP),
    ]
    # Afterwards it counts anew.
    await _call(hass, "stop_cover", blinds[0])
    await _query(hass, BLINDS[1])
    assert _sent(gateway)[4:] == [(BLINDS[0], STOP), (BLINDS[1], QUERY)]


async def test_a_stop_after_another_command_is_sent_after_it(
    hass: HomeAssistant, gateway: FakeGateway, blinds: list[str]
) -> None:
    first = await _occupied(hass, gateway)
    calls = []
    for service in ("stop_cover", "close_cover", "stop_cover", "stop_cover"):
        calls.append(_call(hass, service, blinds[0]))
        await asyncio.sleep(0.005)
    await asyncio.gather(first, *calls)
    assert _sent(gateway)[1:] == [
        (BLINDS[0], STOP),
        (BLINDS[0], {"position": "100"}),
        (BLINDS[0], STOP),
    ]


async def test_a_stop_is_sent_although_the_one_it_waited_with_is_gone(
    hass: HomeAssistant, gateway: FakeGateway, blinds: list[str]
) -> None:
    coordinator = hass.config_entries.async_entries(DOMAIN)[0].runtime_data.coordinator
    first = await _occupied(hass, gateway)
    gone = asyncio.ensure_future(coordinator.async_stop_cover(BLINDS[0]))
    await asyncio.sleep(0)
    others = [
        asyncio.ensure_future(coordinator.async_stop_cover(BLINDS[0])) for _ in range(3)
    ]
    await asyncio.sleep(0)
    gone.cancel()
    await asyncio.gather(first, *others)
    assert gone.cancelled()
    assert _sent(gateway)[1:] == [(BLINDS[0], STOP)]


async def test_a_stop_keeps_its_place_when_who_gave_it_first_is_gone(
    hass: HomeAssistant, gateway: FakeGateway, blinds: list[str]
) -> None:
    """Sent after the newer command, it would stop what that one started."""
    coordinator = hass.config_entries.async_entries(DOMAIN)[0].runtime_data.coordinator
    first = await _occupied(hass, gateway)
    gone, other = [
        asyncio.ensure_future(coordinator.async_stop_cover(BLINDS[0])) for _ in range(2)
    ]
    await asyncio.sleep(0)
    closing = _call(hass, "close_cover", blinds[0])
    await asyncio.sleep(0.005)
    gone.cancel()
    await asyncio.gather(first, other, closing)
    assert _sent(gateway)[1:] == [(BLINDS[0], STOP), (BLINDS[0], {"position": "100"})]


async def test_a_question_nobody_waits_for_any_more_is_not_sent(
    hass: HomeAssistant, gateway: FakeGateway, blinds: list[str]
) -> None:
    coordinator = hass.config_entries.async_entries(DOMAIN)[0].runtime_data.coordinator
    first = await _occupied(hass, gateway)
    asked = [
        asyncio.ensure_future(coordinator.async_query_device_status(BLINDS[0]))
        for _ in range(2)
    ]
    await asyncio.sleep(0)
    for one in asked:
        one.cancel()
    await asyncio.gather(*asked, return_exceptions=True)
    await first
    assert len(_sent(gateway)) == 1
    assert not coordinator._shared


async def test_a_refusal_counts_for_everyone_who_waited(
    hass: HomeAssistant, gateway: FakeGateway, blinds: list[str]
) -> None:
    """The gateway has answered: nobody sends it again."""
    coordinator = hass.config_entries.async_entries(DOMAIN)[0].runtime_data.coordinator
    first = await _occupied(hass, gateway)
    gateway.status[f"/devices/{BLINDS[0]}/state"] = 400
    stops = [
        asyncio.ensure_future(coordinator.async_stop_cover(BLINDS[0])) for _ in range(3)
    ]
    ended = await asyncio.gather(*stops, return_exceptions=True)
    await first
    assert all(isinstance(error, HomeAssistantError) for error in ended)
    assert _sent(gateway)[1:] == [(BLINDS[0], STOP)]


async def test_a_stop_given_after_an_outage_does_not_end_with_the_one_before(
    hass: HomeAssistant, gateway: FakeGateway, blinds: list[str]
) -> None:
    coordinator = hass.config_entries.async_entries(DOMAIN)[0].runtime_data.coordinator
    first = await _occupied(hass, gateway)
    before = asyncio.ensure_future(coordinator.async_stop_cover(BLINDS[0]))
    await asyncio.sleep(0)
    coordinator._set_gateway_available(False)
    coordinator._set_gateway_available(True)
    after = asyncio.ensure_future(coordinator.async_stop_cover(BLINDS[0]))
    ended = await asyncio.gather(first, before, after, return_exceptions=True)
    assert isinstance(ended[1], HomeAssistantError)
    assert not isinstance(ended[2], BaseException)
    assert _sent(gateway)[1:] == [(BLINDS[0], STOP)]
    assert not coordinator._shared


def _functions(**values: str) -> list[dict[str, str]]:
    return [{"key": key, "value": value} for key, value in values.items()]


@pytest.mark.parametrize(
    ("newer", "older", "replaces"),
    [
        ({"switch": "off"}, {"switch": "on"}, True),
        ({"switch": "on"}, {"switch": "off"}, True),
        ({"switch": "on"}, {"dimValue": "40"}, False),
        ({"switch": "off"}, {"dimValue": "40", "rampingMode": "1"}, True),
        ({"dimValue": "40"}, {"switch": "on"}, True),
        # Only by one that sets the same; the slats would stay as they are.
        ({"position": "0"}, {"position": "100", "angle": "50"}, False),
        ({"position": "0"}, {"position": "100"}, True),
        ({"position": "30", "angle": "0"}, {"position": "100", "angle": "50"}, True),
        # Opening a blind is never dropped.
        ({"position": "100"}, {"position": "0"}, False),
        ({"position": "0"}, {"angle": "50"}, False),
        ({"angle": "0"}, {"angle": "50"}, True),
        ({"angle": "0"}, {"position": "50"}, False),
        ({"stop": "true"}, {"position": "50", "angle": "0"}, True),
        ({"stop": "true"}, {"lockingMode": "block"}, False),
        ({"position": "0"}, {"stop": "true"}, False),
        ({"position": "0"}, {"lockingMode": "unblock"}, False),
        ({"lockingMode": "block"}, {"lockingMode": "unblock"}, False),
        ({"unlock": "allowed"}, {"unlock": "notAllowed"}, False),
        ({"temperatureSetpoint": "21"}, {"temperatureSetpoint": "17"}, True),
        ({"temperatureSetpoint": "21"}, {"heaterMode": "off"}, False),
        ({"heaterMode": "off"}, {"heaterMode": "heating"}, True),
    ],
)
def test_what_a_newer_command_replaces(
    newer: dict[str, str], older: dict[str, str], replaces: bool
) -> None:
    channel = {"channel": "1"}
    assert (
        command_replaces(_functions(**channel, **newer), _functions(**channel, **older))
        is replaces
    )
