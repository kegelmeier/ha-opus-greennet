"""Reports that repeat the known value (``duplicates=true`` on the stream).

Hardware evidence (firmware 1.21.31, issues #187 and #202): the default stream
leaves out the answer to a status query when the value did not change.
"""

from __future__ import annotations

import pytest
from homeassistant.core import HomeAssistant

from tests.fake_gateway import FakeGateway, device_object, telegram
from tests.ha_helpers import setup_bridge, wait_for_entity, wait_until


async def test_unchanged_position_report_corrects_a_missed_command(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    """A blind that missed a command reports its old position again."""
    closed = {"key": "position", "value": 100}
    gateway.devices = [
        device_object("BLIND1", "D2-05-02", states=[{"functions": [closed]}])
    ]
    entry = await setup_bridge(hass, gateway)
    entity_id = await wait_for_entity(hass, "cover", "AABB0011_BLIND1")
    coordinator = entry.runtime_data.coordinator
    await gateway.push(telegram("BLIND1", [closed]))
    await wait_until(lambda: hass.states.get(entity_id).state == "closed")

    await hass.services.async_call(
        "cover",
        "set_cover_position",
        {"entity_id": entity_id, "position": 15},
        blocking=True,
    )
    assert hass.states.get(entity_id).attributes["current_position"] == 15
    commands = [request for request in gateway.requests if request[0] == "PUT"]

    await gateway.push(telegram("BLIND1", [closed]), unchanged=True)
    await wait_until(lambda: hass.states.get(entity_id).state == "closed")

    assert hass.states.get(entity_id).attributes["current_position"] == 0
    assert coordinator.position_origin("BLIND1", 0) == "reported"
    # The missed command is not sent again.
    assert [r for r in gateway.requests if r[0] == "PUT"] == commands


async def test_unchanged_report_does_not_write_the_entity_again(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    """More reports on the stream must not mean more recorded states."""
    gateway.devices = [device_object("BLIND1", "D2-05-02")]
    entry = await setup_bridge(hass, gateway)
    entity_id = await wait_for_entity(hass, "cover", "AABB0011_BLIND1")
    device = entry.runtime_data.coordinator.devices["BLIND1"]
    report = telegram("BLIND1", [{"key": "position", "value": 100}])
    await gateway.push(report)
    await wait_until(lambda: hass.states.get(entity_id).state == "closed")
    before = hass.states.get(entity_id)
    received = device.last_update_received_monotonic

    await gateway.push(report, unchanged=True)
    await wait_until(lambda: device.last_update_received_monotonic != received)
    await hass.async_block_till_done()

    assert hass.states.get(entity_id).last_reported == before.last_reported


async def test_command_to_the_reported_position_records_no_run_time(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    """Closing a closed blind is no run; its unchanged report must not end one."""
    gateway.devices = [device_object("BLIND1", "D2-05-02")]
    entry = await setup_bridge(hass, gateway)
    entity_id = await wait_for_entity(hass, "cover", "AABB0011_BLIND1")
    coordinator = entry.runtime_data.coordinator
    device = coordinator.devices["BLIND1"]
    report = telegram("BLIND1", [{"key": "position", "value": 100}])
    await gateway.push(report)
    await wait_until(lambda: hass.states.get(entity_id).state == "closed")

    await hass.services.async_call(
        "cover", "close_cover", {"entity_id": entity_id}, blocking=True
    )
    received = device.last_update_received_monotonic
    await gateway.push(report, unchanged=True)
    await wait_until(lambda: device.last_update_received_monotonic != received)

    assert coordinator.last_cover_runs == {}


@pytest.mark.parametrize("foreign", [False, True])
@pytest.mark.parametrize(
    ("repositioning", "timed"),
    [
        ("direct", False),
        ("noChange", False),  # no known drive mode
        ("firstUp", True),
        ("firstDown", False),  # already at the end it would drive to
    ],
)
async def test_only_a_reference_run_to_the_shown_position_is_timed(
    hass: HomeAssistant,
    gateway: FakeGateway,
    repositioning: str,
    timed: bool,
    foreign: bool,
) -> None:
    """Only a run that leaves the position on its way takes any time."""
    gateway.devices = [device_object("BLIND1", "D2-05-02")]
    entry = await setup_bridge(hass, gateway)
    entity_id = await wait_for_entity(hass, "cover", "AABB0011_BLIND1")
    coordinator = entry.runtime_data.coordinator
    device = coordinator.devices["BLIND1"]
    report = telegram("BLIND1", [{"key": "position", "value": 100}])
    await gateway.push(report)
    await wait_until(lambda: hass.states.get(entity_id).state == "closed")

    if foreign:
        command = [
            {"key": "position", "value": 100},
            {"key": "repositioning", "value": repositioning},
        ]
        await gateway.push(telegram("BLIND1", command, direction="to"))
    else:
        await coordinator.async_set_cover_position(
            "BLIND1", 100, 0, repositioning=repositioning
        )
    received = device.last_update_received_monotonic
    await gateway.push(report, unchanged=True)
    await wait_until(lambda: device.last_update_received_monotonic != received)

    assert (("BLIND1", 0) in coordinator.last_cover_runs) is timed
