"""Cover stop uses the EEP command and reconciles the resulting position."""

from __future__ import annotations

import asyncio
from unittest.mock import MagicMock

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from custom_components.opus_greennet import coordinator as coordinator_module
from custom_components.opus_greennet.const import KEY_STOP, KNOWN_STATE_KEYS
from custom_components.opus_greennet.enocean_device import EnOceanDevice
from tests.fake_gateway import EURID, FakeGateway, device_object
from tests.ha_helpers import setup_bridge, wait_for_entity, wait_until
from tests.test_coordinator_commands import (
    connected_coordinator as connected_coordinator,
)
from tests.test_coordinator_commands import radio as radio

DEVICE_ID = "AABB1122"
STATE_PATH = f"/devices/{DEVICE_ID}/state"


@pytest.fixture
def stop_coordinator(connected_coordinator):
    """Use the real queue with only the gateway client replaced."""
    return connected_coordinator


@pytest.fixture
def reconciliation_timers(monkeypatch):
    """Capture delayed callbacks so their resulting requests can be exercised."""
    timers = []

    def call_later(hass, delay, callback):
        timers.append((delay, callback))
        return MagicMock()

    monkeypatch.setattr(
        "custom_components.opus_greennet.coordinator.async_call_later", call_later
    )
    return timers


@pytest.mark.parametrize(
    ("eep", "channel", "status"),
    [("D2-05-00", 0, 200), ("D2-05-01", 1, 200), ("D2-05-02", 2, 200)],
)
async def test_stop_wire_command_waits_for_ack_then_queries_same_channel(
    radio, stop_coordinator, reconciliation_timers, eep, channel, status
):
    """The EEP's stop=true string gets two status checks only after acceptance."""
    device = EnOceanDevice(DEVICE_ID, "Cover", [{"eep": eep}])
    device_channel = device.get_or_create_channel(channel)
    device_channel.position = 42
    stop_coordinator.devices[DEVICE_ID] = device
    radio.auto_respond = False
    task = asyncio.create_task(stop_coordinator.async_stop_cover(DEVICE_ID, channel))
    try:
        await radio.wait_sent(1)
        selector = [{"key": "channel", "value": str(channel)}] if channel else []
        assert radio.sent == [
            (
                "PUT",
                STATE_PATH,
                {"state": {"functions": [*selector, {"key": "stop", "value": "true"}]}},
            )
        ]
        assert not task.done()
        assert not reconciliation_timers

        radio.respond({"header": {"httpStatus": status}})
        await task
        assert [delay for delay, _ in reconciliation_timers] == [5, 20, 120]
        assert device_channel.position == 42
        assert KEY_STOP not in KNOWN_STATE_KEYS

        radio.auto_respond = True
        for _, callback in tuple(reconciliation_timers):
            callback(None)
            await asyncio.gather(*stop_coordinator._tasks)
        assert len(radio.sent) == 3
        for method, path, body in radio.sent[1:]:
            assert (method, path) == ("PUT", STATE_PATH)
            assert body == {
                "state": {"functions": [*selector, {"key": "query", "value": "status"}]}
            }
        assert len(reconciliation_timers) == 3
        # Nothing was estimated, so the expiry changes nothing.
        assert device_channel.position == 42
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("status", [400, 500])
async def test_rejected_stop_has_no_position_change_or_reconciliation(
    radio, stop_coordinator, reconciliation_timers, status
):
    """A rejected stop cannot claim success or create follow-up commands."""
    device = EnOceanDevice(DEVICE_ID, "Cover", [{"eep": "D2-05-02"}])
    channel = device.get_or_create_channel(1)
    channel.position = 42
    stop_coordinator.devices[DEVICE_ID] = device
    radio.response = {"header": {"httpStatus": status}}
    with pytest.raises(HomeAssistantError) as raised:
        await stop_coordinator.async_stop_cover(DEVICE_ID, 1)
    assert raised.value.translation_key == "request_rejected"
    assert channel.position == 42
    assert len(radio.sent) == 1
    assert not reconciliation_timers
    assert device.last_command_error == f"status {status}"
    assert not stop_coordinator._radio_queue.locked()


@pytest.mark.parametrize("lost", ["rejected", "no answer"])
async def test_a_failed_stop_keeps_watching_the_running_movement(
    hass: HomeAssistant,
    gateway: FakeGateway,
    monkeypatch: pytest.MonkeyPatch,
    lost: str,
) -> None:
    """The blind may go on to its end: the checks of that run must remain."""
    monkeypatch.setattr(
        coordinator_module, "OUTBOUND_STATE_RECONCILIATION_DELAYS", (0.3,)
    )
    gateway.devices = [
        device_object(DEVICE_ID, "D2-05-00", states=[{"key": "position", "value": "0"}])
    ]
    await setup_bridge(hass, gateway)
    entity_id = await wait_for_entity(hass, "cover", f"{EURID}_{DEVICE_ID}")
    target = {"entity_id": entity_id}
    await hass.services.async_call("cover", "close_cover", target, blocking=True)
    gateway.requests.clear()

    if lost == "rejected":
        gateway.status[STATE_PATH] = 500
    else:
        gateway.drop_connection.add(STATE_PATH)
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call("cover", "stop_cover", target, blocking=True)
    gateway.status.clear()
    gateway.drop_connection.clear()

    def sent() -> list[dict[str, str]]:
        return [
            {item["key"]: item["value"] for item in body["state"]["functions"]}
            for body in gateway.requests_to("PUT", STATE_PATH)
        ]

    await wait_until(lambda: len(sent()) == 2)
    # The stop itself is not sent again.
    assert sent() == [{"stop": "true"}, {"query": "status"}]


async def test_offline_stop_is_not_sent(radio, stop_coordinator, reconciliation_timers):
    """An unavailable gateway never receives a physical stop."""
    stop_coordinator._gateway_available = False
    with pytest.raises(HomeAssistantError) as raised:
        await stop_coordinator.async_stop_cover(DEVICE_ID, 1)
    assert raised.value.translation_key == "gateway_unavailable"
    assert not radio.sent
    assert not reconciliation_timers
