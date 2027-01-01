"""A late command and a newer one for the same output."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator
from types import ModuleType
from typing import Any

import pytest
from homeassistant.auth import auth_manager_from_config
from homeassistant.auth.const import GROUP_ID_ADMIN
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from custom_components.opus_greennet import coordinator as coordinator_module
from custom_components.opus_greennet.coordinator import (
    OpusGreenNetCoordinator,
)
from tests.fake_gateway import FakeGateway, device_object, telegram
from tests.ha_helpers import setup_bridge, wait_for_entity, wait_until

USED_IN: dict[str, ModuleType] = {
    "COMMAND_MAX_QUEUE_SECONDS": coordinator_module,
    # The clock of the travel estimates.
    "monotonic": coordinator_module,
}
SWITCH = "DEV1"
OTHER = "DEV2"
DIMMER = "DIM1"
COVER = "COV1"
TRAVEL_SECONDS = 20
ON = [{"key": "switch", "value": "on"}]
OFF = [{"key": "switch", "value": "off"}]
STOP = [{"key": "stop", "value": "true"}]


def _replace(monkeypatch: pytest.MonkeyPatch, name: str, value: object) -> None:
    """Replace one name in the module that uses it."""
    monkeypatch.setattr(USED_IN[name], name, value)


def _state(device_id: str) -> str:
    return f"/devices/{device_id}/state"


def _configuration(device_id: str) -> str:
    return f"/devices/{device_id}/configuration"


def _devices(*, switch: str = "off", dim: int = 0, position: int = 100) -> list[dict]:
    """Return the house of these tests: two switches, a dimmer and a blind."""
    return [
        device_object(SWITCH, "D2-01-01", states=[{"key": "switch", "value": switch}]),
        device_object(OTHER, "D2-01-01", states=[{"key": "switch", "value": "off"}]),
        device_object(DIMMER, "D2-01-03", states=[{"key": "dimValue", "value": dim}]),
        device_object(
            COVER,
            "D2-05-00",
            states=[{"key": "position", "value": position}],
            configuration={
                "parameters": [{"key": "verticalMovementTime", "value": TRAVEL_SECONDS}]
            },
        ),
    ]


class House:
    """The loaded entry with its gateway, entities and the requests it got."""

    def __init__(
        self, hass: HomeAssistant, gateway: FakeGateway, entry: ConfigEntry
    ) -> None:
        self.hass = hass
        self.gateway = gateway
        self.entry = entry
        self.entities: dict[str, str] = {}

    @property
    def coordinator(self) -> OpusGreenNetCoordinator:
        """Return the coordinator of the entry as it is loaded now."""
        return self.entry.runtime_data.coordinator

    def state(self, device_id: str) -> str:
        """Return what Home Assistant shows for the entity of a device."""
        state = self.hass.states.get(self.entities[device_id])
        assert state is not None
        return state.state

    def attribute(self, device_id: str, name: str) -> Any:
        """Return one attribute of the entity of a device."""
        state = self.hass.states.get(self.entities[device_id])
        assert state is not None
        return state.attributes.get(name)

    async def call(
        self,
        domain: str,
        service: str,
        device_id: str,
        *,
        context: Context | None = None,
        **data: Any,
    ) -> None:
        """Call a service of Home Assistant for the entity of a device."""
        await self.hass.services.async_call(
            domain,
            service,
            {"entity_id": self.entities[device_id], **data},
            blocking=True,
            context=context,
        )

    def sent(self, device_id: str | None = None) -> list[list[dict[str, Any]]]:
        """Return the state functions of every command the gateway got, in order."""
        return [
            body["state"]["functions"]
            for method, path, body in self.gateway.requests
            if method == "PUT"
            and path.endswith("/state")
            and (device_id is None or path == _state(device_id))
        ]

    def radio(self) -> list[tuple[str, str]]:
        """Return method and path of every request that needs the radio."""
        return [
            (method, path)
            for method, path, _ in self.gateway.requests
            if path.startswith("/devices/")
            and path.count("/") == 3
            and not path.endswith("/profile")
        ]

    async def report(self, device_id: str, functions: list[dict[str, Any]]) -> None:
        """Let a device report its state over the event stream."""
        await self.gateway.push(telegram(device_id, functions))
        await self.hass.async_block_till_done()


@pytest.fixture
async def house(hass: HomeAssistant, gateway: FakeGateway) -> House:
    gateway.devices = _devices()
    entry = await setup_bridge(hass, gateway)
    house = House(hass, gateway, entry)
    for domain, device_id in (
        ("switch", SWITCH),
        ("switch", OTHER),
        ("light", DIMMER),
        ("cover", COVER),
    ):
        house.entities[device_id] = await wait_for_entity(
            hass, domain, f"AABB0011_{device_id}"
        )
    return house


@pytest.fixture
async def by_hand(hass: HomeAssistant) -> Context:
    """Return the context of a service call by somebody at Home Assistant."""
    hass.auth = await auth_manager_from_config(hass, [], [])
    owner = await hass.auth.async_create_user("Anna", group_ids=[GROUP_ID_ADMIN])
    return Context(user_id=owner.id)


class Hold:
    """Keep chosen requests waiting inside the gateway until they are let go.

    The gateway has recorded such a request, but not answered it: to the
    integration it is on its way.
    """

    def __init__(self, gateway: FakeGateway, held: Callable[[str, str], bool]) -> None:
        self._release = asyncio.Event()
        self._held = held
        self.active = 0
        self.most = 0
        gateway.on_request = self._on_request

    async def _on_request(self, method: str, path: str, _body: object) -> None:
        if not path.startswith("/devices/") or path.count("/") != 3:
            return
        self.active += 1
        self.most = max(self.most, self.active)
        try:
            if self._held(method, path):
                await self._release.wait()
            else:
                # Long enough for a second request to show up beside it.
                await asyncio.sleep(0.02)
        finally:
            self.active -= 1

    def release(self) -> None:
        """Answer everything that waits, and whatever comes later."""
        self._release.set()


@pytest.fixture
def hold(gateway: FakeGateway) -> Iterator[Callable[..., Hold]]:
    holds: list[Hold] = []

    def _hold(held: Callable[[str, str], bool] = lambda method, path: True) -> Hold:
        holds.append(Hold(gateway, held))
        return holds[-1]

    yield _hold
    for made in holds:
        made.release()


async def _finish(*tasks: asyncio.Future[Any]) -> list[Any]:
    return await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), 5)


def _key(result: object) -> str | None:
    assert isinstance(result, HomeAssistantError), result
    return result.translation_key


async def _behind_a_read(
    house: House, monkeypatch: pytest.MonkeyPatch, seconds: float = 0.4
) -> asyncio.Future[Any]:
    """Let a read of another device hold the radio for some time."""
    _replace(monkeypatch, "COMMAND_MAX_QUEUE_SECONDS", 0.1)
    house.gateway.delays[_configuration(OTHER)] = seconds
    read = asyncio.ensure_future(
        house.coordinator.async_get_device_configuration(OTHER)
    )
    await wait_until(
        lambda: bool(house.gateway.requests_to("GET", _configuration(OTHER)))
    )
    return read


class Clock:
    """The clock of the coordinator: it stands still until a test sets it ahead."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._now = USED_IN["monotonic"].monotonic()
        self.ahead = 0.0
        _replace(monkeypatch, "monotonic", self)

    def __call__(self) -> float:
        return self._now + self.ahead


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    return Clock(monkeypatch)


async def _both(
    house: House,
    monkeypatch: pytest.MonkeyPatch,
    older: tuple[str, str, str, dict[str, Any]],
    newer: tuple[str, str, str, dict[str, Any]],
    by_hand: Context,
) -> list[object]:
    """Let an automation and then somebody command an output behind a read."""
    read = await _behind_a_read(house, monkeypatch)
    calls = [
        asyncio.ensure_future(house.call(*call[:3], context=context, **call[3]))
        for call, context in ((older, Context()), (newer, by_hand))
    ]
    results = await _finish(*calls)
    assert read.done()
    return results


@pytest.mark.parametrize(
    ("older", "newer", "sent"),
    [
        (("switch", "turn_on", SWITCH, {}), ("switch", "turn_off", SWITCH, {}), OFF),
        (
            ("cover", "close_cover", COVER, {}),
            ("cover", "open_cover", COVER, {}),
            [{"key": "position", "value": "0"}],
        ),
        (("cover", "close_cover", COVER, {}), ("cover", "stop_cover", COVER, {}), STOP),
    ],
)
async def test_the_newest_command_has_the_last_word(
    house: House,
    monkeypatch: pytest.MonkeyPatch,
    by_hand: Context,
    older: tuple[str, str, str, dict[str, Any]],
    newer: tuple[str, str, str, dict[str, Any]],
    sent: list[dict[str, str]],
) -> None:
    """A late automation must not undo what somebody asked for after it."""
    before = house.state(older[2])
    assert await _both(house, monkeypatch, older, newer, by_hand) == [None, None]
    assert house.sent() == [sent]
    assert not house.coordinator._pending
    if newer[1] == "stop_cover":
        # Nothing is shown of a command that was not sent.
        assert house.state(older[2]) == before


@pytest.mark.parametrize("refused", [False, True])
@pytest.mark.parametrize(
    ("newer", "last"),
    [
        (
            ("cover", "set_cover_position", COVER, {"position": 50}),
            [{"key": "position", "value": "50"}],
        ),
        (("cover", "stop_cover", COVER, {}), STOP),
    ],
)
async def test_opening_a_blind_is_never_left_out(
    house: House,
    monkeypatch: pytest.MonkeyPatch,
    by_hand: Context,
    newer: tuple[str, str, str, dict[str, Any]],
    last: list[dict[str, str]],
    refused: bool,
) -> None:
    """It can be for the wind or a door, and the newer command can fail."""
    answer = house.gateway.status
    if refused:
        answer[_state(COVER)] = 500
    results = await _both(
        house, monkeypatch, ("cover", "open_cover", COVER, {}), newer, by_hand
    )
    if refused:
        assert [_key(result) for result in results] == ["request_rejected"] * 2
    else:
        assert results == [None, None]
    assert house.sent(COVER) == [[{"key": "position", "value": "0"}], last]


@pytest.mark.parametrize(
    ("older", "newer", "replaced"),
    [
        ({"angle": 30}, {}, False),
        ({"angle": 30}, {"angle": 40}, True),
        ({}, {"angle": 40}, True),
        ({"repositioning": "firstUp"}, {}, False),
    ],
)
async def test_a_late_position_goes_only_if_the_newer_one_says_as_much(
    house: House,
    monkeypatch: pytest.MonkeyPatch,
    older: dict[str, Any],
    newer: dict[str, Any],
    replaced: bool,
) -> None:
    await _behind_a_read(house, monkeypatch)
    send = house.coordinator.async_set_cover_position
    await _finish(
        asyncio.ensure_future(send(COVER, 50, **older)),
        asyncio.ensure_future(send(COVER, 60, **newer)),
    )
    sent = house.sent(COVER)
    assert sent[-1][0] == {"key": "position", "value": "60"}
    assert len(sent) == (1 if replaced else 2)


async def test_a_dimmer_switched_off_last_stays_off(
    house: House, monkeypatch: pytest.MonkeyPatch, by_hand: Context
) -> None:
    older = ("light", "turn_on", DIMMER, {"brightness_pct": 40})
    newer = ("light", "turn_off", DIMMER, {})
    assert await _both(house, monkeypatch, older, newer, by_hand) == [None, None]
    (command,) = house.sent(DIMMER)
    assert {"key": "dimValue", "value": "0"} in command


async def test_commands_for_other_outputs_are_all_sent(
    house: House, monkeypatch: pytest.MonkeyPatch, by_hand: Context
) -> None:
    older = ("switch", "turn_on", SWITCH, {})
    newer = ("cover", "stop_cover", COVER, {})
    assert await _both(house, monkeypatch, older, newer, by_hand) == [None, None]
    assert sorted(map(str, house.sent())) == sorted(map(str, [ON, STOP]))


async def test_quick_commands_for_one_output_are_all_sent(house: House) -> None:
    """Only a late command is replaced: on and off can be a pulse."""
    house.gateway.delays[_state(OTHER)] = 0.1
    await _finish(
        *(
            asyncio.ensure_future(house.call("switch", service, device))
            for service, device in (
                ("turn_on", OTHER),
                ("turn_on", SWITCH),
                ("turn_off", SWITCH),
            )
        )
    )
    assert house.sent(SWITCH) == [ON, OFF]
