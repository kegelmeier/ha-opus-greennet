"""Estimated cover travel is separate from command echoes and confirmed state."""

import asyncio
from unittest.mock import MagicMock

import pytest
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import async_track_state_change_event

from custom_components.opus_greennet import protocol
from custom_components.opus_greennet.api import OpusTimeoutError
from custom_components.opus_greennet.coordinator import CoverMovement
from custom_components.opus_greennet.cover import OpusGreenNetCover
from tests.fake_gateway import device_object, telegram
from tests.ha_helpers import setup_bridge, wait_for_entity, wait_until
from tests.test_coordinator_commands import (
    connected_coordinator as connected_coordinator,
)
from tests.test_coordinator_commands import radio as radio
from tests.test_reconciliation_feedback import (
    assert_status_queries,
    fire_timer,
    receive_feedback,
)
from tests.test_reconciliation_feedback import (
    feedback_coordinator as feedback_coordinator,
)
from tests.test_reconciliation_feedback import timers as timers


def command_echo(coord, functions):
    """Deliver an outbound command telegram (HomeKit, gateway logic, us)."""
    coord._handle_document(telegram("DEV1", functions, direction="to"))


@pytest.fixture
def motion(feedback_coordinator, monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(
        "custom_components.opus_greennet.coordinator.monotonic", lambda: clock[0]
    )
    channel = feedback_coordinator.devices["DEV1"].get_or_create_channel()
    channel.vertical_movement_time = 25
    channel.position = 100
    return feedback_coordinator, channel, clock


def entity_for(coord):
    entity = OpusGreenNetCover(coord, "AABB0011", "gateway", coord.devices["DEV1"])
    entity.async_write_ha_state = MagicMock()
    return entity


async def test_full_travel_keeps_reported_position_until_fallback(motion, timers):
    coord, channel, _ = motion
    entity = entity_for(coord)
    await entity.async_open_cover()
    assert channel.position == 100
    assert entity.is_opening is True
    assert entity.state == "opening"
    assert [delay for delay, _, _ in timers] == [32, 42, 52, 62]
    timers[0][1](None)
    assert entity.is_opening is False
    assert entity.state == "open"
    assert channel.position == 0
    assert coord._pending_reconciliation_fields["DEV1", 0] == {"position"}
    assert not timers[1][2].called
    assert not timers[2][2].called


async def test_repeated_target_keeps_reported_position_and_original_deadline(motion):
    coord, channel, clock = motion
    entity = entity_for(coord)
    await entity.async_open_cover()
    original = coord._cover_movements["DEV1", 0]
    clock[0] += 5
    await entity.async_open_cover()
    assert channel.position == 100
    assert entity.state == "opening"
    assert coord._cover_movements["DEV1", 0] is original
    assert original.ends_at == 132


@pytest.mark.parametrize(
    "start,target,direction,delays",
    [
        (None, 0, "opening", [32, 42, 52, 62]),
        (None, 100, "closing", [32, 42, 52, 62]),
        (80, 20, "opening", [20, 30, 40, 50]),
        (20, 80, "closing", [20, 30, 40, 50]),
    ],
)
async def test_partial_and_unknown_start_travel(
    motion, timers, start, target, direction, delays
):
    coord, channel, _ = motion
    channel.position = start
    await coord.async_set_cover_position("DEV1", target)
    assert channel.movement == direction
    assert channel.position == start
    assert [delay for delay, _, _ in timers] == delays


@pytest.mark.parametrize(
    "target,grace",
    [(0, 7), (100, 7), (50, 5), (20, 5), (80, 5)],
)
async def test_end_stop_runs_wait_longer_than_partial_runs(
    motion, timers, target, grace
):
    coord, channel, _ = motion
    channel.position = 60
    await coord.async_set_cover_position("DEV1", target)
    travel = abs(60 - target) / 100 * 25
    movement = coord._cover_movements["DEV1", 0]
    assert movement.ends_at == pytest.approx(100 + travel + grace)
    assert timers[0][0] == pytest.approx(travel + grace)


async def test_retarget_uses_elapsed_estimate_and_cancels_old_timer(motion, timers):
    coord, channel, clock = motion
    await coord.async_set_cover_position("DEV1", 0)
    old = timers[:]
    clock[0] += 12.5
    await coord.async_set_cover_position("DEV1", 100)
    assert channel.movement == "closing"
    assert all(cancel.called for _, _, cancel in old)
    assert [delay for delay, _, _ in timers[4:]] == [19.5, 29.5, 39.5, 49.5]
    replacement = coord._cover_movements["DEV1", 0]
    old[0][1](None)
    assert coord._cover_movements["DEV1", 0] is replacement
    assert channel.movement == "closing"


async def test_late_outbound_echo_does_not_finish_or_extend_movement(motion, timers):
    coord, channel, clock = motion
    await coord.async_set_cover_position("DEV1", 0)
    movement = coord._cover_movements["DEV1", 0]
    clock[0] += 3
    command_echo(coord, [{"key": "position", "value": 0}])
    assert channel.position == 100
    assert coord._cover_movements["DEV1", 0] is movement
    assert movement.ends_at == 132
    assert [delay for delay, _, _ in timers[-3:]] == [39, 49, 59]


async def test_numeric_feedback_ends_estimate_and_reconciliation(motion, timers):
    coord, channel, _ = motion
    await coord.async_set_cover_position("DEV1", 0)
    pending = timers[:]
    receive_feedback(coord, [{"key": "position", "value": 40}])
    assert channel.position == 40
    assert channel.movement is None
    assert not coord._cover_movements
    assert not coord._pending_reconciliation_queries
    assert all(cancel.called for _, _, cancel in pending)


@pytest.mark.parametrize(
    "value", ["unknown", "notAvailable", None, True, -1, 101, float("nan")]
)
async def test_invalid_feedback_does_not_end_estimate(motion, timers, value):
    coord, channel, _ = motion
    await coord.async_set_cover_position("DEV1", 0)
    receive_feedback(coord, [{"key": "position", "value": value}])
    assert channel.movement == "opening"
    assert not timers[0][2].called
    assert not timers[1][2].called


async def test_feedback_before_ack_prevents_new_delayed_queries(motion, radio, timers):
    coord, channel, _ = motion
    radio.auto_respond = False
    task = asyncio.create_task(coord.async_set_cover_position("DEV1", 0))
    await radio.wait_sent(1)
    receive_feedback(coord, [{"key": "position", "value": 0}])
    radio.respond()
    await task
    assert channel.movement is None
    assert len(timers) == 1
    assert timers[0][2].called


async def test_stop_clears_motion_before_ack_and_preserves_stop_protocol(
    motion, radio, timers
):
    coord, channel, clock = motion
    await coord.async_set_cover_position("DEV1", 0)
    old = timers[:]
    clock[0] += 10
    radio.auto_respond = False
    task = asyncio.create_task(coord.async_stop_cover("DEV1"))
    await radio.wait_sent(2)
    assert channel.movement is None
    # 10 of 25 seconds from closed: estimated, not reported.
    assert channel.position == 60
    assert coord.position_origin("DEV1", 0) == "estimated"
    # The expiry of the first command stays until the stop is acknowledged.
    assert [cancel.called for _, _, cancel in old] == [True, True, True, False]
    assert radio.functions()[-1] == [{"key": "stop", "value": "true"}]
    radio.respond()
    await task
    assert old[-1][2].called
    assert [delay for delay, _, _ in timers[-3:]] == [5, 20, 120]


async def test_a_stop_without_any_report_restores_the_reported_position(motion, timers):
    coord, channel, clock = motion
    await coord.async_set_cover_position("DEV1", 0)
    clock[0] += 10
    await coord.async_stop_cover("DEV1")
    assert channel.position == 60
    await fire_timer(coord, timers[-1])
    assert channel.position == 100
    assert coord.position_origin("DEV1", 0) == "restored"


async def test_the_estimate_ends_even_if_no_command_was_acknowledged(
    motion, radio, timers
):
    coord, channel, clock = motion
    rejected = {"header": {"httpStatus": 400}}
    radio.auto_respond = False
    move = asyncio.create_task(coord.async_set_cover_position("DEV1", 0))
    await radio.wait_sent(1)
    clock[0] += 5
    stop = asyncio.create_task(coord.async_stop_cover("DEV1"))
    await asyncio.sleep(0)
    assert channel.position == 80
    radio.respond(rejected)
    await radio.wait_sent(2)
    radio.respond(rejected)
    results = await asyncio.gather(move, stop, return_exceptions=True)
    assert all(isinstance(result, HomeAssistantError) for result in results)
    assert channel.position == 80

    [cancel] = coord._cover_estimate_timeouts.values()
    [timer] = [timer for timer in timers if timer[2] is cancel]
    assert timer[0] == 120
    await fire_timer(coord, timer)
    assert channel.position == 100
    assert not coord._cover_estimate_timeouts


@pytest.mark.parametrize(
    ("travel_time", "stop_after"),
    [
        (10, 12),  # too short, still shown as moving
        (10, 18),  # too short, the estimate has already ended
        (None, 4),  # no travel time: the target is shown at once
    ],
)
async def test_no_run_time_between_a_stop_and_the_next_report(
    motion, timers, travel_time, stop_after
):
    """The shown start is not reported: half a run must not become a full one."""
    coord, channel, clock = motion
    channel.vertical_movement_time = travel_time
    entity = entity_for(coord)
    await entity.async_open_cover()
    clock[0] += stop_after
    if stop_after == 18:
        await fire_timer(coord, timers[0])
    await entity.async_stop_cover()
    assert channel.position == 0
    await coord.async_set_cover_position("DEV1", 100)
    clock[0] += 12
    receive_feedback(coord, [{"key": "position", "value": 100}])
    assert coord.last_cover_runs == {}

    await coord.async_set_cover_position("DEV1", 0)
    clock[0] += 12
    receive_feedback(coord, [{"key": "position", "value": 0}])
    assert coord.last_cover_runs["DEV1", 0].full_travel is True

    await coord.async_set_cover_position("DEV1", 100)
    await coord.async_stop_cover("DEV1")
    assert coord._unreported_stops == {("DEV1", 0)}
    coord.async_forget_device("DEV1")
    assert coord._unreported_stops == set()


async def test_a_stop_command_of_another_controller_shows_the_estimate(motion):
    coord, channel, clock = motion
    command_echo(coord, [{"key": "position", "value": 0}])
    clock[0] += 5
    command_echo(coord, [{"key": "stop", "value": "true"}])
    assert channel.movement is None
    assert channel.position == 80


async def test_stop_keeps_an_unknown_start_unknown(motion):
    coord, channel, clock = motion
    channel.position = None
    await coord.async_set_cover_position("DEV1", 0)
    clock[0] += 5
    await coord.async_stop_cover("DEV1")
    assert channel.movement is None
    assert channel.position is None


@pytest.mark.parametrize(
    ("movement", "positions"),
    [
        # seconds after the start: estimated position (0 = open)
        (CoverMovement(100, 0, 0.0, 20.0), {-1: 100, 5: 75, 20: 0, 30: 0}),
        (CoverMovement(None, 0, 0.0, 20.0), {5: None}),
        # Reference run closed -> open -> closed, then 80 -> open -> 40.
        (CoverMovement(100, 100, 0.0, 40.0, via=0), {10: 50, 20: 0, 30: 50, 40: 100}),
        (CoverMovement(80, 40, 0.0, 24.0, via=0), {8: 40, 16: 0, 20: 20, 24: 40}),
        # Already at the end it drives to first.
        (CoverMovement(0, 50, 0.0, 10.0, via=0), {5: 25}),
    ],
)
def test_estimated_position_during_a_run(movement, positions):
    for seconds, expected in positions.items():
        position = movement.position_at(seconds)
        assert position == (None if expected is None else pytest.approx(expected))


async def test_stopping_an_opening_blind_never_shows_it_closed(hass, gateway):
    gateway.devices = [device_object("BLIND1", "D2-05-02")]
    entry = await setup_bridge(hass, gateway)
    entity_id = await wait_for_entity(hass, "cover", "AABB0011_BLIND1")
    device = entry.runtime_data.coordinator.devices["BLIND1"]
    device.local_travel_times = {0: 1.0}
    await gateway.push(telegram("BLIND1", [{"key": "position", "value": 100}]))
    await wait_until(lambda: hass.states.get(entity_id).state == "closed")
    seen = []
    async_track_state_change_event(
        hass, [entity_id], lambda event: seen.append(event.data["new_state"].state)
    )
    target = {"entity_id": entity_id}
    await hass.services.async_call("cover", "open_cover", target, blocking=True)
    await asyncio.sleep(0.3)
    await hass.services.async_call("cover", "stop_cover", target, blocking=True)
    await gateway.push(telegram("BLIND1", [{"key": "position", "value": 51}]))
    await wait_until(
        lambda: hass.states.get(entity_id).attributes["current_position"] == 49
    )
    await hass.async_block_till_done()
    assert seen[0] == "opening"
    assert set(seen[1:]) == {"open"}


async def test_rejected_command_does_not_clear_another_channels_motion(
    motion, radio, timers
):
    coord, channel, _ = motion
    other = coord.devices["DEV1"].get_or_create_channel(1)
    other.position = 100
    other.vertical_movement_time = 25
    await coord.async_set_cover_position("DEV1", 0, 1)
    radio.response = {"header": {"httpStatus": 400}}
    with pytest.raises(HomeAssistantError):
        await coord.async_set_cover_position("DEV1", 0, 0)
    assert channel.movement is None
    assert other.movement == "opening"
    assert ("DEV1", 0) not in coord._cover_movements
    assert ("DEV1", 1) in coord._cover_movements
    assert ("DEV1", 1) in coord._pending_reconciliation_queries
    assert timers[-1][2].called


@pytest.mark.parametrize("operation", ["disconnect", "remove", "unload"])
async def test_cleanup_cancels_motion_and_queries(motion, timers, operation):
    coord, channel, _ = motion
    await coord.async_set_cover_position("DEV1", 0)
    if operation == "disconnect":
        coord._set_gateway_available(False)
    elif operation == "remove":
        coord.async_forget_device("DEV1")
    else:
        await coord.async_unload()
    assert not coord._cover_movements
    assert not coord._pending_reconciliation_queries
    assert channel.movement is None
    assert all(cancel.called for _, _, cancel in timers)


@pytest.mark.parametrize("configured", [None, 0])
async def test_unconfigured_covers_keep_existing_behavior(motion, timers, configured):
    coord, channel, _ = motion
    channel.vertical_movement_time = configured
    entity = entity_for(coord)
    await entity.async_open_cover()
    assert channel.position == 0
    assert entity.is_opening is None
    assert [delay for delay, _, _ in timers] == [5, 20, 120]


@pytest.mark.parametrize(
    "value", [None, True, -1, float("nan"), float("inf"), "noChange"]
)
def test_invalid_travel_time_keeps_known_configuration(make_device, value):
    device = make_device("D2-05-00")
    channel = device.get_or_create_channel()
    channel.vertical_movement_time = 25
    device.update_from_telegram(
        {"functions": [{"key": "verticalMovementTime", "value": value}]}
    )
    assert channel.vertical_movement_time == 25


async def test_real_ha_cover_shows_motion_and_accepts_configuration_updates(
    hass, gateway
):
    def cover(travel: float) -> dict:
        return device_object(
            "COVER",
            "D2-05-00",
            states=[{"key": "position", "value": 100}],
            configuration={
                "parameters": [{"key": "verticalMovementTime", "value": travel}]
            },
        )

    gateway.devices = [cover(25)]
    entry = await setup_bridge(hass, gateway)
    entity = await wait_for_entity(hass, "cover", "AABB0011_COVER")
    channel = entry.runtime_data.coordinator.devices["COVER"].channels[0]
    assert channel.vertical_movement_time == 25
    await hass.services.async_call(
        "cover", "open_cover", {"entity_id": entity}, blocking=True
    )
    await hass.async_block_till_done()
    assert hass.states.get(entity).state == "opening"
    assert hass.states.get(entity).attributes["current_position"] == 0
    assert gateway.requests_to("PUT", "/devices/COVER/state") == [
        {"state": {"functions": [{"key": "position", "value": "0"}]}}
    ]
    await gateway.push(telegram("COVER", [{"key": "position", "value": 0}]))
    await wait_until(lambda: hass.states.get(entity).state == "open")
    # A changed movement time arrives with the next device list.
    gateway.devices = [{**cover(40), "states": [{"key": "position", "value": 0}]}]
    await gateway.close_streams()
    await wait_until(lambda: channel.vertical_movement_time == 40)
    assert hass.states.get(entity).state == "open"


async def test_retarget_cancels_old_queries_before_ack(motion, radio, timers):
    coord, channel, clock = motion
    await coord.async_set_cover_position("DEV1", 0)
    old = timers[:]
    clock[0] += 10
    radio.auto_respond = False
    task = asyncio.create_task(coord.async_set_cover_position("DEV1", 100))
    await radio.wait_sent(2)
    assert channel.movement == "closing"
    # The expiry of the first command stays until the new one is acknowledged.
    assert [cancel.called for _, _, cancel in old] == [True, True, True, False]
    radio.respond()
    await task
    assert old[-1][2].called
    assert [delay for delay, _, _ in timers[-3:]] == [27, 37, 47]


async def test_queued_target_starts_only_when_sent(motion, radio, timers):
    coord, channel, clock = motion
    radio.auto_respond = False
    first = asyncio.create_task(coord.async_set_cover_position("DEV1", 0))
    await radio.wait_sent(1)
    second = asyncio.create_task(coord.async_set_cover_position("DEV1", 100))
    await asyncio.sleep(0)
    assert channel.movement == "opening"
    assert len(radio.sent) == 1
    clock[0] += 10
    radio.respond()
    await first
    await radio.wait_sent(2)
    assert channel.movement == "closing"
    assert coord._cover_movements["DEV1", 0].started_at == 110
    radio.respond()
    await second


@pytest.mark.parametrize("failure", ["cancel", "timeout"])
async def test_failed_request_clears_estimate(motion, radio, timers, failure):
    coord, channel, _ = motion
    radio.timeout = 0.01
    radio.auto_respond = False
    task = asyncio.create_task(coord.async_set_cover_position("DEV1", 0))
    await radio.wait_sent(1)
    assert channel.movement == "opening"
    if failure == "cancel":
        task.cancel()
    with pytest.raises((asyncio.CancelledError, HomeAssistantError)):
        await task
    assert channel.movement is None
    assert not coord._cover_movements
    assert not coord._pending_reconciliation_queries
    assert timers[0][2].called
    assert not coord._radio_queue.locked()
    assert not coord._command_waiters


async def test_feedback_and_native_commands_are_channel_scoped(motion, timers):
    coord, channel, _ = motion
    other = coord.devices["DEV1"].get_or_create_channel(1)
    other.position = 100
    other.vertical_movement_time = 40
    await coord.async_set_cover_position("DEV1", 0)
    command_echo(
        coord, [{"key": "channel", "value": 1}, {"key": "position", "value": 0}]
    )
    assert other.movement == "opening"
    assert other.position == 100
    assert [delay for delay, _, _ in timers[-4:]] == [47, 57, 67, 77]
    receive_feedback(
        coord,
        [
            {"key": "channel", "value": 1},
            {"key": "position", "value": 0},
        ],
    )
    assert other.movement is None
    assert channel.movement == "opening"
    assert ("DEV1", 0) in coord._pending_reconciliation_queries
    assert ("DEV1", 1) not in coord._pending_reconciliation_queries


async def test_delayed_queries_are_sent_after_fallback(motion, radio, timers):
    coord, channel, clock = motion
    await coord.async_set_cover_position("DEV1", 0)
    movement, first, second, _ = timers
    clock[0] = 130
    movement[1](None)
    assert channel.movement is None
    assert_status_queries(radio, 0)
    clock[0] = 140
    await fire_timer(coord, first)
    assert_status_queries(radio, 1)
    clock[0] = 150
    await fire_timer(coord, second)
    assert_status_queries(radio, 2)


def test_configured_travel_is_channel_scoped_and_ignores_default_values(motion):
    coord, channel, _ = motion
    device = coord.devices["DEV1"]
    functions = protocol.configuration_state_functions(
        {
            "configuration": {
                "parameters": [
                    {"key": "verticalMovementTime", "defaultValue": 90},
                    {"key": "channel", "value": 1},
                    {"key": "verticalMovementTime", "value": "40"},
                    {"key": "channel", "value": 2},
                    {"key": "verticalMovementTime", "value": "12.5"},
                ]
            }
        }
    )
    device.update_from_telegram({"functions": functions})
    assert channel.vertical_movement_time == 25
    assert device.channels[1].vertical_movement_time == 40
    assert device.channels[2].vertical_movement_time == 12.5


@pytest.mark.parametrize("status", [200, 400])
async def test_short_travel_waits_for_ack_before_assuming_target(
    motion, radio, timers, status
):
    coord, channel, clock = motion
    channel.position = 1
    radio.auto_respond = False
    task = asyncio.create_task(coord.async_set_cover_position("DEV1", 0))
    await radio.wait_sent(1)
    assert timers[0][0] == 7.25
    clock[0] += 8
    timers[0][1](None)
    assert channel.position == 1
    assert channel.movement == "opening"
    radio.respond({"header": {"httpStatus": status}})
    if status == 400:
        with pytest.raises(HomeAssistantError):
            await task
        assert channel.position == 1
        assert not coord._pending_reconciliation_queries
    else:
        await task
        assert channel.position == 0
        assert [delay for delay, _, _ in timers[-3:]] == [10, 20, 30]
    assert channel.movement is None
    assert not coord._cover_movements


# ── A newer estimate must survive the end of an older request ──────────────


def _replace_estimate(coord, target):
    """Replace the running estimate as a newer command would."""
    device = coord.devices["DEV1"]
    movement = coord._start_cover_movement(device, 0, target)  # noqa: SLF001
    assert movement is not None
    return movement


@pytest.mark.parametrize("status", [201, 400])
async def test_older_request_leaves_the_newer_estimate_alone(
    motion, radio, timers, status
):
    coord, channel, _ = motion
    radio.auto_respond = False
    task = asyncio.create_task(coord.async_set_cover_position("DEV1", 0))
    await radio.wait_sent(1)
    newer = _replace_estimate(coord, 50)

    radio.respond({"header": {"httpStatus": status}})
    if status == 400:
        with pytest.raises(HomeAssistantError):
            await task
    else:
        await task

    assert coord._cover_movements["DEV1", 0] is newer


@pytest.mark.parametrize("status", [201, 400, 500])
async def test_failed_or_deferred_repeated_command_keeps_active_movement(
    motion, radio, timers, status
):
    """Repeating an already-accepted target must not wipe out the running move."""
    coord, channel, clock = motion
    await coord.async_set_cover_position("DEV1", 0)
    running = coord._cover_movements["DEV1", 0]  # noqa: SLF001
    assert running.accepted is True
    assert channel.movement == "opening"

    clock[0] += 5
    radio.auto_respond = False
    repeat = asyncio.create_task(coord.async_set_cover_position("DEV1", 0))
    await radio.wait_sent(2)
    assert running.accepted is True

    radio.respond({"header": {"httpStatus": status}})
    if status == 201:
        await repeat
    else:
        with pytest.raises(HomeAssistantError):
            await repeat

    assert coord._cover_movements["DEV1", 0] is running  # noqa: SLF001
    assert running.accepted is True
    assert channel.movement == "opening"
    assert ("DEV1", 0) in coord._pending_reconciliation_queries
    # The first move still needs a status read after its original deadline.
    radio.auto_respond = True
    clock[0] = running.ends_at
    timers[0][1](None)
    clock[0] += 10
    await fire_timer(coord, timers[1])
    assert_status_queries(radio, 1)
    assert len(radio.sent) == 3  # Two user commands and one read.


async def test_timed_out_repeated_command_keeps_active_movement(motion, radio, timers):
    """A timeout on a duplicate request keeps the accepted movement and checks."""
    coord, channel, clock = motion
    await coord.async_set_cover_position("DEV1", 0)
    running = coord._cover_movements["DEV1", 0]  # noqa: SLF001

    clock[0] += 5
    radio.auto_respond = False
    repeat = asyncio.create_task(coord.async_set_cover_position("DEV1", 0))
    await radio.wait_sent(2)
    radio.respond(OpusTimeoutError("timed out"))
    with pytest.raises(HomeAssistantError):
        await repeat

    assert coord._cover_movements["DEV1", 0] is running  # noqa: SLF001
    assert running.accepted is True
    assert channel.movement == "opening"
    assert ("DEV1", 0) in coord._pending_reconciliation_queries


async def test_cancelled_repeated_command_keeps_active_movement(motion, radio, timers):
    """Cancelling a duplicate request keeps the accepted movement and checks."""
    coord, channel, clock = motion
    await coord.async_set_cover_position("DEV1", 0)
    running = coord._cover_movements["DEV1", 0]  # noqa: SLF001

    clock[0] += 5
    radio.auto_respond = False
    repeat = asyncio.create_task(coord.async_set_cover_position("DEV1", 0))
    await radio.wait_sent(2)
    repeat.cancel()
    with pytest.raises(asyncio.CancelledError):
        await repeat

    assert coord._cover_movements["DEV1", 0] is running  # noqa: SLF001
    assert running.accepted is True
    assert channel.movement == "opening"
    assert ("DEV1", 0) in coord._pending_reconciliation_queries


async def test_reference_run_to_same_target_replaces_direct_movement(
    motion, radio, timers
):
    """A reference run (via end stop) must not reuse a shorter direct movement."""
    coord, channel, clock = motion
    await coord.async_set_cover_position("DEV1", 0)
    direct = coord._cover_movements["DEV1", 0]  # noqa: SLF001
    assert direct.via is None

    clock[0] += 5
    await coord.async_send_command(
        "DEV1",
        [
            {"key": "position", "value": "0"},
            {"key": "repositioning", "value": "firstDown"},
        ],
    )
    reference = coord._cover_movements["DEV1", 0]  # noqa: SLF001
    assert reference is not direct
    assert reference.via == 100
    assert reference.target == 0
    assert channel.movement == "closing"


async def test_clearing_the_estimate_of_an_unknown_device_is_harmless(motion):
    coord, _, _ = motion
    cancel = MagicMock()
    coord._cover_movements["GONE", 0] = CoverMovement(None, 0, 100.0, 10.0, cancel)

    coord._clear_cover_movement("GONE", 0)

    assert ("GONE", 0) not in coord._cover_movements
    cancel.assert_called_once_with()


async def test_retarget_without_a_known_start_position(motion):
    coord, channel, clock = motion
    channel.position = None
    first = _replace_estimate(coord, 0)
    assert first.start_position is None
    clock[0] += 5

    second = _replace_estimate(coord, 100)

    assert second.target == 100
    assert coord._cover_movements["DEV1", 0] is second


async def test_a_finished_estimate_of_a_removed_device_is_dropped(motion):
    coord, _, _ = motion
    movement = _replace_estimate(coord, 0)
    del coord.devices["DEV1"]

    coord._finish_cover_movement("DEV1", 0, movement)

    assert ("DEV1", 0) not in coord._cover_movements


@pytest.mark.parametrize("initial", [100, None])
@pytest.mark.parametrize("configured", [None, 0])
async def test_missed_command_restores_the_reported_position(
    motion, radio, timers, caplog, initial, configured
):
    """A blind that never reports must not keep the commanded target."""
    coord, channel, _ = motion
    channel.vertical_movement_time = configured
    channel.position = initial
    entity = entity_for(coord)
    await entity.async_set_cover_position(position=15)
    assert channel.position == 85
    assert [delay for delay, _, _ in timers] == [5, 20, 120]

    await fire_timer(coord, timers[0])
    await fire_timer(coord, timers[1])
    assert channel.position == 85
    await fire_timer(coord, timers[2])

    assert channel.position == initial
    assert "OPUS device DEV1 channel 0 did not confirm its position" in caplog.text
    assert ("DEV1", 0) not in coord._pending_reconciliation_fields
    assert coord.position_origin("DEV1", 0) == (None if initial is None else "restored")
    # The command itself is never sent again.
    assert_status_queries(radio, 2)
    assert len(radio.sent) == 3
    # A late report still wins.
    receive_feedback(coord, [{"key": "position", "value": 85}])
    assert channel.position == 85
    assert coord.position_origin("DEV1", 0) == "reported"


async def test_missed_command_with_travel_time_restores_after_the_checks(
    motion, timers
):
    coord, channel, _ = motion
    await entity_for(coord).async_open_cover()
    assert [delay for delay, _, _ in timers] == [32, 42, 52, 62]
    await fire_timer(coord, timers[0])
    assert channel.position == 0
    assert coord.position_origin("DEV1", 0) == "assumed"
    await fire_timer(coord, timers[3])
    assert channel.position == 100
    assert coord.position_origin("DEV1", 0) == "restored"


async def test_foreign_command_without_report_is_restored(motion, timers):
    coord, channel, _ = motion
    channel.vertical_movement_time = None
    command_echo(coord, [{"key": "position", "value": 40}])
    assert channel.position == 40
    await fire_timer(coord, timers[-1])
    assert channel.position == 100


async def test_retarget_restarts_the_timeout_and_keeps_the_reported_position(
    motion, timers
):
    coord, channel, _ = motion
    channel.vertical_movement_time = None
    entity = entity_for(coord)
    await entity.async_set_cover_position(position=15)
    _, old_expiry, cancel = timers[-1]
    await entity.async_set_cover_position(position=60)
    assert cancel.called
    old_expiry(None)
    assert channel.position == 40
    await fire_timer(coord, timers[-1])
    assert channel.position == 100


async def test_rejected_retarget_still_expires_the_first_estimate(
    motion, radio, timers
):
    coord, channel, _ = motion
    channel.vertical_movement_time = None
    entity = entity_for(coord)
    await entity.async_set_cover_position(position=15)
    expiry = timers[-1]
    radio.response = {"header": {"httpStatus": 400}}
    with pytest.raises(HomeAssistantError):
        await entity.async_set_cover_position(position=60)
    assert channel.position == 85
    await fire_timer(coord, expiry)
    assert channel.position == 100


async def test_position_report_cancels_only_its_own_channels_timeout(motion, timers):
    coord, first, _ = motion
    second = coord.devices["DEV1"].get_or_create_channel(1)
    first.vertical_movement_time = None
    second.position = 100
    command_echo(coord, [{"key": "position", "value": 40, "channel": 0}])
    first_expiry = timers[-1]
    command_echo(coord, [{"key": "position", "value": 40, "channel": 1}])
    second_expiry = timers[-1]
    receive_feedback(coord, [{"key": "position", "value": 40, "channel": 1}])
    assert second_expiry[2].called
    await fire_timer(coord, first_expiry)
    assert first.position == 100
    assert second.position == 40


async def test_unknown_report_keeps_the_timeout(motion, timers):
    coord, channel, _ = motion
    channel.vertical_movement_time = None
    await entity_for(coord).async_open_cover()
    receive_feedback(coord, [{"key": "position", "value": "unknown"}])
    assert channel.position == 0
    await fire_timer(coord, timers[-1])
    assert channel.position == 100


async def test_command_to_the_reported_position_expires_silently(
    motion, timers, caplog
):
    """The gateway may not repeat an unchanged value; nothing was wrong."""
    coord, channel, _ = motion
    channel.vertical_movement_time = None
    entity = entity_for(coord)
    await entity.async_close_cover()
    await fire_timer(coord, timers[-1])
    assert channel.position == 100
    assert "did not confirm" not in caplog.text


async def test_tilt_command_starts_no_position_timeout(motion, timers):
    coord, _, _ = motion
    await coord.async_set_cover_tilt("DEV1", 30)
    assert [delay for delay, _, _ in timers] == [5, 20]


async def test_expired_position_keeps_a_pending_tilt_check(motion, timers):
    coord, channel, _ = motion
    channel.vertical_movement_time = None
    await entity_for(coord).async_open_cover()
    await coord.async_set_cover_tilt("DEV1", 30)
    expiry = next(t for t in timers if t[0] == 120)
    await fire_timer(coord, expiry)
    assert channel.position == 100
    assert coord._pending_reconciliation_fields["DEV1", 0] == {"angle"}


@pytest.mark.parametrize("operation", ["disconnect", "remove", "deleted", "unload"])
async def test_cleanup_ends_the_position_estimate(motion, timers, operation):
    coord, channel, _ = motion
    channel.vertical_movement_time = None
    await entity_for(coord).async_open_cover()
    if operation == "disconnect":
        coord._set_gateway_available(False)
        assert channel.position == 100
    elif operation == "remove":
        coord.async_forget_device("DEV1")
    elif operation == "deleted":
        coord._mark_device_deleted({"deviceId": "DEV1"})
        assert not coord._cover_runs
    else:
        await coord.async_unload()
    assert all(cancel.called for _, _, cancel in timers)
    assert not coord._cover_estimate_timeouts


def test_position_estimate_of_a_replaced_channel_is_dropped(make_device):
    device = make_device("D2-05-02")
    device.get_or_create_channel().position = 100
    snapshot = device.snapshot_channel_state(0)
    assert device.apply_cover_position_estimate(snapshot, 20)
    device.channels.pop(0)
    device.get_or_create_channel().position = 50
    assert device.expire_cover_estimate(0) is False
    assert device.channels[0].position == 50


@pytest.mark.parametrize("early_report", [None, "angle", "position"])
async def test_expiry_keeps_a_status_check_that_waits_for_the_radio(
    motion, radio, timers, early_report
):
    """The queued check can still correct the restored position."""
    coord, channel, _ = motion
    await entity_for(coord).async_open_cover()
    travel, first, second, expiry = timers
    travel[1](None)
    radio.auto_respond = False
    blocker = asyncio.create_task(coord.async_query_device_status("DEV1", 1))
    await radio.wait_sent(2)
    first[1](None)
    second[1](None)
    expiry[1](None)
    assert channel.position == 100
    if early_report:
        # A tilt report on the same channel cannot confirm the position.
        receive_feedback(coord, [{"key": early_report, "value": 45}])
    radio.auto_respond = True
    radio.respond()
    await blocker
    await asyncio.gather(*coord._tasks)
    if early_report == "position":
        assert len(radio.sent) == 2
        assert channel.position == 45
        assert ("DEV1", 0) not in coord._pending_reconciliation_fields
        return
    assert radio.functions()[-1] == [{"key": "query", "value": "status"}]
    assert len(radio.sent) == 3
    receive_feedback(coord, [{"key": "position", "value": 0}])
    assert channel.position == 0
    assert ("DEV1", 0) not in coord._pending_reconciliation_fields


async def test_a_failed_stop_shows_the_run_again(motion, radio, timers) -> None:
    """The blind may go on to its end, where its position is asked for."""
    coord, channel, clock = motion
    await coord.async_set_cover_position("DEV1", 0)
    clock[0] += 10
    radio.response = {"header": {"httpStatus": 400}}
    del timers[:]
    with pytest.raises(HomeAssistantError):
        await coord.async_stop_cover("DEV1")

    assert channel.movement == "opening"
    sent = len(radio.sent)
    # 15 of 25 seconds are left: the checks come after the end of the run.
    checks = [delay for delay, _, cancel in timers if not cancel.called]
    assert checks and min(checks) >= 15
    assert len(radio.sent) == sent

    # A later stop that the gateway takes ends it for good.
    radio.response = {"header": {"httpStatus": 200}}
    await coord.async_stop_cover("DEV1")
    assert channel.movement is None
    assert not coord._stopped_runs
