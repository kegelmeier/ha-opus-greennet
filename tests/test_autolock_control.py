"""HOPPE SecureConnect AutoLock (D2-06-40): stored unlock answer and requests."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er

from custom_components.opus_greennet import api, protocol
from custom_components.opus_greennet.binary_sensor import BOOLEAN_CHANNEL_STATES
from custom_components.opus_greennet.coordinator import (
    CommandDelivery,
    OpusGreenNetCoordinator,
)
from custom_components.opus_greennet.enocean_device import EnOceanDevice
from custom_components.opus_greennet.lock import OpusGreenNetAutoLock
from tests.fake_gateway import EURID, FakeGateway, device_object
from tests.ha_helpers import setup_bridge, wait_for_entity, wait_until

LOCK_MODULE = "custom_components.opus_greennet.lock"


@pytest.fixture(autouse=True)
def no_settling() -> Iterator[None]:
    """Send lock requests without the settle delay unless a test sets one."""
    with patch(f"{LOCK_MODULE}.LOCK_SETTLE_SECONDS", 0):
        yield


def _handle() -> EnOceanDevice:
    return EnOceanDevice("HANDLE", "Handle", [{"eep": "D2-06-40"}])


def _lock(delivery: CommandDelivery = CommandDelivery.DEFERRED):
    coordinator = OpusGreenNetCoordinator(MagicMock(), MagicMock(), "AABB0011")
    send = AsyncMock(return_value=delivery)
    coordinator.async_send_command = send
    device = coordinator.devices["HANDLE"] = _handle()
    entity = OpusGreenNetAutoLock(coordinator, "AABB0011", "gw", device)
    entity.async_write_ha_state = MagicMock()
    return entity, send, device


def _update(device: EnOceanDevice, key: str, value: str) -> None:
    device.update_from_telegram({"functions": [{"key": key, "value": value}]})


@pytest.mark.parametrize("delivery", list(CommandDelivery))
async def test_lock_and_unlock_set_the_stored_answer(delivery) -> None:
    entity, send, device = _lock(delivery)
    assert entity.is_locked is None
    await entity.async_unlock()
    assert entity.is_locked is False
    await entity.async_lock()
    assert entity.is_locked is True
    assert [call.args for call in send.await_args_list] == [
        ("HANDLE", [{"key": "unlock", "value": "allowed"}]),
        ("HANDLE", [{"key": "unlock", "value": "notAllowed"}]),
    ]
    assert device.channels[0].unlock_allowed is False
    # Each request: once when it starts settling, once when it is sent.
    assert entity.async_write_ha_state.call_count == 4


async def test_newer_report_wins_over_the_command() -> None:
    entity, send, device = _lock()

    async def answer(*_args, on_sending, **_kwargs):
        on_sending()
        _update(device, "unlock", "allowed")
        return CommandDelivery.DEFERRED

    send.side_effect = answer
    await entity.async_lock()
    assert entity.is_locked is False


async def test_quick_changes_send_only_the_last_request() -> None:
    entity, send, _ = _lock()
    with patch(f"{LOCK_MODULE}.LOCK_SETTLE_SECONDS", 0.05):
        first = asyncio.create_task(entity.async_lock())
        await asyncio.sleep(0)
        assert (entity.is_locking, entity.is_unlocking) == (True, False)
        second = asyncio.create_task(entity.async_unlock())
        await asyncio.sleep(0)
        assert (entity.is_locking, entity.is_unlocking) == (False, True)
        await asyncio.gather(first, second)
    send.assert_awaited_once()
    assert send.await_args.args[1] == [{"key": "unlock", "value": "allowed"}]
    assert (entity.is_locked, entity.is_unlocking) == (False, False)


async def test_failed_request_ends_settling() -> None:
    entity, send, _ = _lock()
    send.side_effect = HomeAssistantError("rejected")
    with pytest.raises(HomeAssistantError):
        await entity.async_unlock()
    assert entity.is_unlocking is False
    assert entity.is_locked is None


async def test_cancelled_request_during_settle_clears_settling() -> None:
    entity, send, _ = _lock()
    with patch(f"{LOCK_MODULE}.LOCK_SETTLE_SECONDS", 10.0):
        task = asyncio.create_task(entity.async_lock())
        await asyncio.sleep(0)
        assert entity.is_locking is True
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert entity.is_locking is False
    assert entity.is_unlocking is False
    assert entity.async_write_ha_state.call_count == 2
    send.assert_not_awaited()


def test_lock_follows_the_answer_not_the_bolt() -> None:
    entity, _, device = _lock()
    assert entity.extra_state_attributes is None
    _update(device, "lock", "locked")
    assert entity.is_locked is None
    assert entity.extra_state_attributes == {"bolt_locked": True}
    _update(device, "unlock", "notAllowed")
    _update(device, "unlock", "requested")
    assert entity.is_locked is True
    assert entity.extra_state_attributes == {
        "bolt_locked": True,
        "unlock_requested": True,
    }
    # The answer does not change the handle's request state.
    _update(device, "unlock", "allowed")
    assert device.channels[0].unlock_request is True
    assert entity.is_locked is False


@pytest.mark.parametrize(
    ("bolt", "expected"), [(None, None), (True, False), (False, True)]
)
def test_lock_bolt_sensor_is_on_when_unlocked(bolt, expected) -> None:
    device = _handle()
    channel = device.get_or_create_channel(0)
    channel.is_locked = bolt
    assert BOOLEAN_CHANNEL_STATES["bolt_unlocked"](channel) is expected


def test_target_state_of_the_device_list_is_read() -> None:
    functions = protocol.device_state_functions(
        {
            "eeps": [{"eep": "D2-06-40"}],
            "states": [{"key": "lock", "value": "locked"}],
            "targetState": [
                {"key": "unlock", "value": "notAllowed"},
                {"key": "other", "value": "x"},
                {"key": "unlock"},
                "bad",
            ],
        }
    )
    assert {"key": "unlock", "value": "notAllowed"} in functions
    assert not [f for f in functions if f.get("key") == "other"]
    device = _handle()
    device.update_from_telegram({"functions": functions})
    assert device.channels[0].unlock_allowed is False
    assert protocol.device_state_functions({"targetState": "bad"}) == []


@pytest.mark.parametrize("status", [200, 201, 202])
def test_stored_target_state_is_an_accepted_answer(status: int) -> None:
    document = api.decode_response(f'{{"header": {{"httpStatus": {status}}}}}')
    assert api.response_status(document) == status


def test_other_statuses_stay_errors() -> None:
    with pytest.raises(api.OpusResponseError):
        api.decode_response('{"header": {"httpStatus": 203}}')


async def test_coordinator_sends_the_unlock_answer(coordinator) -> None:
    coordinator.devices["HANDLE"] = _handle()
    await coordinator.async_set_handle_unlock("HANDLE", allowed=True)
    await coordinator.async_set_handle_unlock("HANDLE", allowed=False)
    assert [call.args for call in coordinator.async_send_command.await_args_list] == [
        ("HANDLE", [{"key": "unlock", "value": "allowed"}]),
        ("HANDLE", [{"key": "unlock", "value": "notAllowed"}]),
    ]


async def test_a_request_lost_by_a_reload_is_reported(
    hass: HomeAssistant, gateway: FakeGateway, caplog: pytest.LogCaptureFixture
) -> None:
    """Nobody must take the door for locked, and nothing is sent later."""
    gateway.devices = [
        device_object(
            "0511A003", "D2-06-40", states=[{"key": "unlock", "value": "allowed"}]
        )
    ]
    entry = await setup_bridge(hass, gateway)
    unique_id = f"{EURID}_0511A003_autolock"
    entity_id = await wait_for_entity(hass, "lock", unique_id)
    with patch(f"{LOCK_MODULE}.LOCK_SETTLE_SECONDS", 30):
        request = asyncio.create_task(
            hass.services.async_call(
                "lock", "lock", {"entity_id": entity_id}, blocking=True
            )
        )
        await wait_until(lambda: hass.states.get(entity_id).state == "locking")
        await hass.config_entries.async_reload(entry.entry_id)
        async with asyncio.timeout(2):
            with pytest.raises(HomeAssistantError) as raised:
                await request
    assert raised.value.translation_key == "answer_not_sent"
    assert "was not sent" in caplog.text
    await wait_until(lambda: hass.states.get(entity_id).state == "unlocked")
    assert not [sent for sent in gateway.requests if sent[0] == "PUT"]


async def test_a_new_entity_id_does_not_end_a_request(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    gateway.devices = [
        device_object(
            "0511A003", "D2-06-40", states=[{"key": "unlock", "value": "allowed"}]
        )
    ]
    await setup_bridge(hass, gateway)
    unique_id = f"{EURID}_0511A003_autolock"
    entity_id = await wait_for_entity(hass, "lock", unique_id)
    with patch(f"{LOCK_MODULE}.LOCK_SETTLE_SECONDS", 0.2):
        request = asyncio.create_task(
            hass.services.async_call(
                "lock", "lock", {"entity_id": entity_id}, blocking=True
            )
        )
        await wait_until(lambda: hass.states.get(entity_id).state == "locking")
        er.async_get(hass).async_update_entity(
            entity_id, new_entity_id="lock.terrace_door"
        )
        await request
    (body,) = gateway.requests_to("PUT", "/devices/0511A003/state")
    assert body == {"state": {"functions": [{"key": "unlock", "value": "notAllowed"}]}}


HANDLE = "0511A003"


def _listed(answer: str) -> dict:
    return device_object(
        HANDLE,
        "D2-06-40",
        states=[{"key": "lock", "value": "locked"}],
        targetState=[{"key": "unlock", "value": answer}],
    )


async def _autolock(hass: HomeAssistant, gateway: FakeGateway) -> tuple:
    gateway.devices = [_listed("notAllowed")]
    entry = await setup_bridge(hass, gateway)
    entity_id = await wait_for_entity(hass, "lock", f"{EURID}_{HANDLE}_autolock")
    assert hass.states.get(entity_id).state == "locked"
    return entry.runtime_data.coordinator, entity_id


async def test_another_report_of_the_handle_does_not_hide_the_answer(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    """A moved handle says nothing about what the gateway stores."""
    coordinator, entity_id = await _autolock(hass, gateway)

    async def moved(method: str, path: str, _body: object) -> None:
        if method == "PUT":
            _update(coordinator.get_device(HANDLE), "handle", "closed")

    gateway.on_request = moved
    await hass.services.async_call(
        "lock", "unlock", {"entity_id": entity_id}, blocking=True
    )
    assert hass.states.get(entity_id).state == "unlocked"


@pytest.mark.parametrize("stored", ["allowed", None])
async def test_an_answer_without_a_clear_result_is_read_again(
    hass: HomeAssistant, gateway: FakeGateway, stored: str | None
) -> None:
    """The gateway may have taken it: the handle must not look locked."""
    _, entity_id = await _autolock(hass, gateway)
    gateway.drop_connection.add(f"PUT /devices/{HANDLE}/state")
    if stored is None:
        gateway.status[f"GET /devices/{HANDLE}"] = 500
    else:
        gateway.devices = [_listed(stored)]
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            "lock", "unlock", {"entity_id": entity_id}, blocking=True
        )
    expected = "unknown" if stored is None else "unlocked"
    await wait_until(lambda: hass.states.get(entity_id).state == expected)
    await wait_until(lambda: gateway.requests_to("GET", f"/devices/{HANDLE}"))
    assert len(gateway.requests_to("PUT", f"/devices/{HANDLE}/state")) == 1


async def test_a_refused_answer_changes_nothing(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    _, entity_id = await _autolock(hass, gateway)
    gateway.status[f"PUT /devices/{HANDLE}/state"] = 400
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            "lock", "unlock", {"entity_id": entity_id}, blocking=True
        )
    assert hass.states.get(entity_id).state == "locked"
    assert not gateway.requests_to("GET", f"/devices/{HANDLE}")


async def test_an_answer_reported_meanwhile_is_read_again(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    """Only the gateway knows whether the report is older than the request."""
    coordinator, entity_id = await _autolock(hass, gateway)

    async def reported(method: str, _path: str, _body: object) -> None:
        if method == "PUT":
            _update(coordinator.get_device(HANDLE), "unlock", "notAllowed")
            gateway.devices = [_listed("allowed")]

    gateway.on_request = reported
    await hass.services.async_call(
        "lock", "unlock", {"entity_id": entity_id}, blocking=True
    )
    await wait_until(lambda: hass.states.get(entity_id).state == "unlocked")


async def test_the_regular_device_list_corrects_the_answer(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    coordinator, entity_id = await _autolock(hass, gateway)
    gateway.devices = [_listed("allowed")]
    await coordinator._async_refresh_device_list()
    assert hass.states.get(entity_id).state == "unlocked"


async def test_an_older_device_list_does_not_change_a_newer_answer(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    coordinator, entity_id = await _autolock(hass, gateway)

    async def answered(method: str, path: str, _body: object) -> None:
        if path == "/devices":
            _update(coordinator.get_device(HANDLE), "unlock", "allowed")

    gateway.on_request = answered
    await coordinator._async_refresh_device_list()
    assert coordinator.get_device(HANDLE).channels[0].unlock_allowed is True


async def test_reading_the_answer_of_a_device_that_is_gone_does_nothing(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    coordinator, entity_id = await _autolock(hass, gateway)

    async def forgotten(_method: str, _path: str, _body: object) -> None:
        coordinator.devices.pop(HANDLE, None)

    gateway.on_request = forgotten
    coordinator.read_unlock_answer(HANDLE)
    await wait_until(lambda: gateway.requests_to("GET", f"/devices/{HANDLE}"))
    await wait_until(
        lambda: (
            not any(
                task.get_name().endswith("stored answer") for task in coordinator._tasks
            )
        )
    )
    assert hass.states.get(entity_id).state == "locked"
