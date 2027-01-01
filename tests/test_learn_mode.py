"""Learn mode of the gateway (``/system/receiveMode``, REST API 4.1).

Gateway firmware 1.21 or newer (documented for 2.1.002, checked on 1.21.30)
switches its receive mode with
``POST /api/core/system/receiveMode`` and ``{"receiveMode": "learnMode"}`` or
``"normalMode"``; learn mode ends by itself after 180 seconds. Home Assistant
offers it only from firmware 1.21 on and only with write access to device
settings. Every request is sent once, never repeated, and without ``baseId``.
All tests run against the fake gateway; nothing reaches hardware.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import timedelta
from typing import Any
from unittest.mock import MagicMock

import pytest
from homeassistant.auth import auth_manager_from_config
from homeassistant.auth.const import GROUP_ID_ADMIN, GROUP_ID_USER
from homeassistant.const import STATE_UNKNOWN
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import (
    HomeAssistantError,
    ServiceValidationError,
    Unauthorized,
)
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.util import dt as dt_util

from custom_components.opus_greennet.const import CONF_ALLOW_SETTING_WRITES, DOMAIN
from custom_components.opus_greennet.coordinator import (
    LEARN_MODE_DURATION,
    SIGNAL_LEARN_MODE_UPDATE,
)
from custom_components.opus_greennet.protocol import (
    firmware_major_version,
    learn_mode_supported,
)
from tests.fake_gateway import EURID, FakeGateway
from tests.ha_helpers import setup_bridge, wait_for_entity, wait_until

PATH = "/system/receiveMode"
START = f"{EURID}_learn_mode_start"
STOP = f"{EURID}_learn_mode_stop"
ENDS = f"{EURID}_learn_mode_end"


async def _press(
    hass: HomeAssistant, entity_id: str, user_id: str | None = None
) -> None:
    await hass.services.async_call(
        "button",
        "press",
        {"entity_id": entity_id},
        blocking=True,
        context=Context(user_id=user_id),
    )


async def _setup(hass: HomeAssistant, gateway: FakeGateway) -> dict[str, str]:
    # The version text a gateway with firmware 1.21.30 reports.
    gateway.system_info["version"] = "OPUS-IQ-DOT v1.21.30_2025-07-31T10:52:05Z"
    await setup_bridge(hass, gateway)
    return {
        "start": await wait_for_entity(hass, "button", START),
        "stop": await wait_for_entity(hass, "button", STOP),
        "ends": await wait_for_entity(hass, "sensor", ENDS),
    }


@pytest.fixture
def timers(monkeypatch: pytest.MonkeyPatch) -> list[tuple[float, Callable[..., Any]]]:
    """Record the end-of-learn-mode timers instead of waiting for them."""
    scheduled: list[tuple[float, Callable[..., Any]]] = []
    monkeypatch.setattr(
        "custom_components.opus_greennet.coordinator.async_call_later",
        lambda hass, delay, action: (
            scheduled.append((float(delay), action)) or MagicMock()
        ),
    )
    return scheduled


# ── firmware ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("version", "supported"),
    [
        ("2.1.002", True),
        ("OPUS-IQ-DOT v2.1.002_2026-12-01T10:00:00Z", True),
        ("OPUS-IQ-DOT v1.21.30_2025-07-31T10:52:05Z", True),
        ("OPUS-IQ-DOT v1.20.31_2024-01-01T00:00:00Z", False),
        ("2.1.10", True),
        ("2.2.0", True),
        ("3.0.0", True),
        ("2.1.001", True),
        ("1.21.0", True),
        ("1.21.30", True),
        ("1.21.34", True),
        ("1.20.99", False),
        ("1.18.6", False),
        ("1.21.20250731", True),
        (f"OPUS-GW v{'9' * 5000}.1.2", False),
        ("OPUS-GW test", False),
        ("", False),
        (None, False),
        (2.1, False),
    ],
)
def test_learn_mode_needs_firmware_1_21(version: object, supported: bool) -> None:
    assert learn_mode_supported(version) is supported


def test_learn_mode_check_keeps_the_major_version_rule() -> None:
    """Both version checks keep their own pattern.

    The learn mode needs three numbers, the major version only two: a
    two-part version such as "v2.0" still counts as firmware 2.
    """
    assert learn_mode_supported("OPUS-GW v2.0") is False
    assert firmware_major_version("OPUS-GW v2.0") == 2
    assert firmware_major_version("OPUS-IQ-DOT v1.21.30_2025-07-31T10:52:05Z") == 1


async def test_older_firmware_gets_no_learn_mode_entities(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    gateway.system_info["version"] = "OPUS-IQ-DOT v1.20.31_2024-01-01T00:00:00Z"
    await setup_bridge(hass, gateway)
    await hass.async_block_till_done()

    registry = er.async_get(hass)
    for platform, unique_id in (("button", START), ("button", STOP), ("sensor", ENDS)):
        assert registry.async_get_entity_id(platform, DOMAIN, unique_id) is None
    assert not [r for r in gateway.requests if r[1] == PATH]


# ── start and stop ─────────────────────────────────────────────────────────


async def test_start_sends_learn_mode_once_and_shows_the_end(
    hass: HomeAssistant, gateway: FakeGateway, timers: list
) -> None:
    entities = await _setup(hass, gateway)
    assert hass.states.get(entities["ends"]).state == STATE_UNKNOWN

    before = dt_util.utcnow()
    await _press(hass, entities["start"])

    assert gateway.requests_to("POST", PATH) == [{"receiveMode": "learnMode"}]
    # No baseId: the gateway keeps the sender addresses of new devices.
    assert gateway.receive_mode_queries == [""]
    ends = dt_util.parse_datetime(hass.states.get(entities["ends"]).state)
    assert ends is not None
    assert before + LEARN_MODE_DURATION - timedelta(seconds=1) <= ends
    assert ends <= dt_util.utcnow() + LEARN_MODE_DURATION
    assert [delay for delay, _ in timers] == [LEARN_MODE_DURATION.total_seconds()]


async def test_only_an_administrator_or_an_automation_starts_learn_mode(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    hass.auth = await auth_manager_from_config(hass, [], [])
    await hass.auth.async_create_user("Owner", group_ids=[GROUP_ID_ADMIN])
    user = await hass.auth.async_create_user("Family", group_ids=[GROUP_ID_USER])
    admin = await hass.auth.async_create_user("Admin", group_ids=[GROUP_ID_ADMIN])
    entities = await _setup(hass, gateway)

    with pytest.raises(Unauthorized):
        await _press(hass, entities["start"], user.id)
    assert gateway.requests_to("POST", PATH) == []

    await _press(hass, entities["start"], admin.id)
    await _press(hass, entities["start"])
    # Ending it is never refused.
    await _press(hass, entities["stop"], user.id)
    assert gateway.requests_to("POST", PATH) == [
        {"receiveMode": "learnMode"},
        {"receiveMode": "learnMode"},
        {"receiveMode": "normalMode"},
    ]


async def test_stop_sends_normal_mode_and_clears_the_end(
    hass: HomeAssistant, gateway: FakeGateway, timers: list
) -> None:
    entities = await _setup(hass, gateway)
    await _press(hass, entities["start"])

    await _press(hass, entities["stop"])

    assert gateway.requests_to("POST", PATH) == [
        {"receiveMode": "learnMode"},
        {"receiveMode": "normalMode"},
    ]
    assert hass.states.get(entities["ends"]).state == STATE_UNKNOWN


async def test_learn_mode_ends_by_itself_after_180_seconds(
    hass: HomeAssistant, gateway: FakeGateway, timers: list
) -> None:
    entities = await _setup(hass, gateway)
    await _press(hass, entities["start"])

    _, expire = timers[-1]
    expire(dt_util.utcnow())
    await hass.async_block_till_done()

    assert hass.states.get(entities["ends"]).state == STATE_UNKNOWN
    # The end is only shown; nothing is sent for it.
    assert len(gateway.requests_to("POST", PATH)) == 1


async def test_a_second_start_restarts_the_180_seconds(
    hass: HomeAssistant, gateway: FakeGateway, timers: list
) -> None:
    entities = await _setup(hass, gateway)
    await _press(hass, entities["start"])
    first_expire = timers[-1][1]
    await _press(hass, entities["start"])

    assert len(gateway.requests_to("POST", PATH)) == 2
    assert len(timers) == 2
    # The earlier timer no longer ends the restarted learn mode.
    first_expire(dt_util.utcnow())
    await hass.async_block_till_done()
    assert hass.states.get(entities["ends"]).state != STATE_UNKNOWN


# ── refusals and failures ──────────────────────────────────────────────────


async def test_without_write_access_nothing_is_sent(
    hass: HomeAssistant, gateway: FakeGateway, timers: list
) -> None:
    entities = await _setup(hass, gateway)
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    hass.config_entries.async_update_entry(
        entry, options={CONF_ALLOW_SETTING_WRITES: False}
    )

    for key in ("start", "stop"):
        with pytest.raises(ServiceValidationError) as raised:
            await _press(hass, entities[key])
        assert raised.value.translation_key == "learn_mode_write_access_disabled"
    assert gateway.requests_to("POST", PATH) == []


async def test_a_lost_answer_is_not_repeated_and_changes_nothing_shown(
    hass: HomeAssistant, gateway: FakeGateway, timers: list
) -> None:
    entities = await _setup(hass, gateway)
    gateway.drop_connection.add(PATH)

    with pytest.raises(HomeAssistantError) as raised:
        await _press(hass, entities["start"])

    assert raised.value.translation_key == "learn_mode_unclear"
    assert len(gateway.requests_to("POST", PATH)) == 1
    assert hass.states.get(entities["ends"]).state == STATE_UNKNOWN
    assert timers == []


async def test_a_rejected_request_is_reported_and_changes_nothing_shown(
    hass: HomeAssistant, gateway: FakeGateway, timers: list
) -> None:
    entities = await _setup(hass, gateway)
    gateway.status[PATH] = 400

    with pytest.raises(HomeAssistantError) as raised:
        await _press(hass, entities["start"])

    assert raised.value.translation_key == "learn_mode_rejected"
    assert len(gateway.requests_to("POST", PATH)) == 1
    assert hass.states.get(entities["ends"]).state == STATE_UNKNOWN


@pytest.mark.parametrize(
    ("answer", "key"),
    [
        (
            {"header": {"httpStatus": 200, "content": "receiveMode"}},
            "learn_mode_unclear",
        ),
        (
            {
                "header": {"httpStatus": 200, "content": "receiveMode"},
                "receiveMode": "normalMode",
            },
            "learn_mode_rejected",
        ),
    ],
)
async def test_an_answer_without_learn_mode_does_not_show_it(
    hass: HomeAssistant, gateway: FakeGateway, timers: list, answer: dict, key: str
) -> None:
    """Acceptance is not the mode: only a reported ``learnMode`` shows an end."""
    entities = await _setup(hass, gateway)
    gateway.responses[PATH] = answer

    with pytest.raises(HomeAssistantError) as raised:
        await _press(hass, entities["start"])

    assert raised.value.translation_key == key
    assert len(gateway.requests_to("POST", PATH)) == 1
    assert hass.states.get(entities["ends"]).state == STATE_UNKNOWN
    assert timers == []


async def test_a_firmware_reported_older_later_refuses_without_sending(
    hass: HomeAssistant, gateway: FakeGateway, timers: list
) -> None:
    entities = await _setup(hass, gateway)
    coordinator = hass.config_entries.async_entries(DOMAIN)[0].runtime_data.coordinator
    coordinator.gateway_info = {**coordinator.gateway_info, "version": "1.20.31"}

    with pytest.raises(ServiceValidationError) as raised:
        await _press(hass, entities["start"])

    assert raised.value.translation_key == "learn_mode_not_supported"
    assert gateway.requests_to("POST", PATH) == []


async def test_a_rejected_login_is_reported_and_not_repeated(
    hass: HomeAssistant, gateway: FakeGateway, timers: list
) -> None:
    entities = await _setup(hass, gateway)
    gateway.status[PATH] = 401

    with pytest.raises(HomeAssistantError) as raised:
        await _press(hass, entities["start"])

    assert raised.value.translation_key == "learn_mode_rejected"
    assert len(gateway.requests_to("POST", PATH)) == 1
    # The rejected login asks for new credentials; no end is shown.
    coordinator = hass.config_entries.async_entries(DOMAIN)[0].runtime_data.coordinator
    assert coordinator.learn_mode_ends_at is None


# ── late answers ───────────────────────────────────────────────────────────


def _hold_start(gateway: FakeGateway) -> asyncio.Event:
    """Keep the gateway's answer to a learnMode request until the event is set."""
    release = asyncio.Event()

    async def hold(method: str, path: str, body: Any) -> None:
        if path == PATH and body == {"receiveMode": "learnMode"}:
            await release.wait()

    gateway.on_request = hold
    return release


async def test_stop_waits_until_the_start_was_answered(
    hass: HomeAssistant, gateway: FakeGateway, timers: list
) -> None:
    """Both at once could reach the gateway in the wrong order and leave it on."""
    entities = await _setup(hass, gateway)
    coordinator = hass.config_entries.async_entries(DOMAIN)[0].runtime_data.coordinator
    release = _hold_start(gateway)

    start = asyncio.ensure_future(_press(hass, entities["start"]))
    await wait_until(lambda: len(gateway.requests_to("POST", PATH)) == 1)
    stop = asyncio.ensure_future(_press(hass, entities["stop"]))
    await asyncio.sleep(0.05)
    assert gateway.requests_to("POST", PATH) == [{"receiveMode": "learnMode"}]
    release.set()
    await start
    await stop
    await hass.async_block_till_done()

    assert gateway.requests_to("POST", PATH) == [
        {"receiveMode": "learnMode"},
        {"receiveMode": "normalMode"},
    ]
    assert coordinator.learn_mode_ends_at is None
    assert hass.states.get(entities["ends"]).state == STATE_UNKNOWN


async def test_a_waiting_start_is_not_sent_after_unloading(
    hass: HomeAssistant, gateway: FakeGateway, timers: list
) -> None:
    """Nobody would end the learn mode of a gateway that is gone from here."""
    entities = await _setup(hass, gateway)
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    coordinator = entry.runtime_data.coordinator
    release = _hold_start(gateway)
    first = asyncio.ensure_future(_press(hass, entities["start"]))
    await wait_until(lambda: len(gateway.requests_to("POST", PATH)) == 1)
    second = asyncio.ensure_future(coordinator.async_set_learn_mode(True))
    await asyncio.sleep(0)
    assert await hass.config_entries.async_unload(entry.entry_id)
    release.set()
    await asyncio.gather(first, second, return_exceptions=True)
    assert len(gateway.requests_to("POST", PATH)) == 1


async def test_an_answer_after_unloading_sets_no_timer_and_sends_no_signal(
    hass: HomeAssistant, gateway: FakeGateway, timers: list
) -> None:
    entities = await _setup(hass, gateway)
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    coordinator = entry.runtime_data.coordinator
    release = _hold_start(gateway)
    signals: list[None] = []
    unsubscribe = async_dispatcher_connect(
        hass, f"{SIGNAL_LEARN_MODE_UPDATE}_{EURID}", lambda: signals.append(None)
    )

    start = asyncio.ensure_future(_press(hass, entities["start"]))
    await wait_until(lambda: len(gateway.requests_to("POST", PATH)) == 1)
    assert await hass.config_entries.async_unload(entry.entry_id)
    release.set()
    await start
    await hass.async_block_till_done()
    unsubscribe()

    assert len(gateway.requests_to("POST", PATH)) == 1
    assert coordinator.learn_mode_ends_at is None
    assert timers == []
    assert signals == []
