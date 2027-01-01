"""Coordinator for one OPUS gateway, fed by its REST event stream.

Lifecycle:

* Setup reads the gateway identity and its uptime, then opens the event
  stream and waits for its first document, the complete device list (stream
  first). Every entity is created with current state before the platforms
  start. The streamed list carries no ``configuration`` block, so the device
  list is read once right after setup for cover movement and rotation times
  (never live state).
* The same background task keeps ``GET /devices/stream`` open. Each new
  stream begins with the complete device list (a full resynchronisation) and
  then delivers every telegram the moment the gateway handles it.
* A health probe reads the uptime every minute. It detects an unreachable
  gateway even while the stream is silent, and a gateway restart (falling
  uptime) whose old stream connection could otherwise stay half open. A
  gateway of the earlier generation that fails several probes in a row is
  also asked, at most every ten minutes and without credentials, whether a
  WebUI 2026 gateway answers at its address now (it was updated); the user is
  then asked for a login.
* Commands are HTTP PUTs. The gateway acknowledges them synchronously; one
  radio request is in flight at a time, user commands first.
"""

from __future__ import annotations

import asyncio
import itertools
import logging
import math
import random
import re
from collections import deque
from collections.abc import Awaitable, Callable, Coroutine, Iterable, Mapping, Sequence
from contextlib import aclosing
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from functools import partial
from time import monotonic, time
from typing import Final, TypedDict

from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import (
    async_call_later,
    async_track_time_interval,
)
from homeassistant.util import dt as dt_util

from . import protocol
from .api import (
    GENERATION_WEBUI_2026,
    PRIORITY_BACKGROUND,
    PRIORITY_COMMAND,
    PRIORITY_QUERY,
    RECOM_TIMEOUT,
    BlindMove,
    EventLoopPauses,
    OpusApiError,
    OpusAuthError,
    OpusConnectionError,
    OpusGatewayClient,
    OpusPermissionError,
    OpusResponseError,
    OpusStreamLimitError,
    OpusTimeoutError,
    OpusTokenExpiredError,
    PriorityLock,
    gateway_uptime_value,
    response_status,
)
from .const import (
    COVER_END_STOP_GRACE_SECONDS,
    COVER_MOVEMENT_GRACE_SECONDS,
    COVER_RECONCILIATION_DELAYS,
    DEFAULT_CHANNEL,
    DOMAIN,
    GATEWAY_ERROR_KEYS,
    GATEWAY_SETPOINT_LIMITS,
    ISSUE_DATA_CONFIG_ENTRY_ID,
    ISSUE_DATA_DEVICE_ID,
    ISSUE_NEW_DEVICE,
    KEY_ANGLE,
    KEY_CHANNEL,
    KEY_DIMMER,
    KEY_HEATER_MODE,
    KEY_LOCKING_MODE,
    KEY_POSITION,
    KEY_QUERY,
    KEY_RAMPING_MODE,
    KEY_REPEATER_STATE,
    KEY_REPOSITIONING,
    KEY_ROTATION_TIME,
    KEY_ROUTING_TIME,
    KEY_STOP,
    KEY_SWITCH,
    KEY_TEMPERATURE_SETPOINT,
    KEY_UNLOCK,
    KEY_VERTICAL_MOVEMENT_TIME,
    LOCKING_MODE_BLOCK,
    RAMPING_MODE_FADE,
    RAMPING_MODE_SWITCH,
    REPOSITIONING_FIRST_DOWN,
    REPOSITIONING_FIRST_UP,
    ROUTING_OFF,
    ROUTING_ON,
    ROUTING_ON_SECONDS,
    SETTING_CACHE_GUARD_SECONDS,
    SETTING_GUARD_SAVE_DELAY,
    UNLOCK_ALLOWED,
    UNLOCK_NOT_ALLOWED,
    VALUE_UNKNOWN,
    log_eurid,
    log_text,
    markdown_placeholders,
)
from .discovery import async_gateway_address
from .enocean_device import DeviceProfile, EnOceanDevice, RemanSession
from .protocol import MAX_SERIAL_NUMBER, system_info
from .stores import Store
from .wire import (
    JsonObject,
    WireFunction,
    WireMapping,
    as_object,
    json_body_problem,
    object_items,
)

_LOGGER = logging.getLogger(__name__)

# Dispatcher signals
SIGNAL_DEVICE_REMOVED = f"{DOMAIN}_device_removed"
SIGNAL_DEVICE_DISCOVERED = f"{DOMAIN}_device_discovered"

# Gateway answer to a state command.
SOFT_SMART_ACK_STATUS = 201
# The gateway stored the command as the device's target state; it answers the
# device's next request with it (HOPPE SecureConnect unlock permission).
TARGET_STATE_STATUS = 202


class CommandDelivery(StrEnum):
    """How the gateway handled an accepted state command."""

    SENT = "sent"  # 200: the telegram went out over the radio.
    # 201 (SoftSmartAck): queued until the sleeping device wakes up and asks
    # for it; 202: stored as the device's target state for its next request.
    # The device has not received anything yet.
    DEFERRED = "deferred"
    # Not sent: it was late, and a newer command for the same output waited.
    REPLACED = "replaced"


# The device has received nothing of it, so there is nothing to show yet.
NOT_RECEIVED: Final = frozenset({CommandDelivery.DEFERRED, CommandDelivery.REPLACED})

# What goes before the other commands that wait: a stop first, then what keeps a
# blind from moving.
URGENCY_STOP: Final = 2
URGENCY_PROTECT: Final = 1
# What a newer command of the same kind makes pointless.
_MOVES_OR_SWITCHES: Final = frozenset(
    {
        KEY_POSITION,
        KEY_ANGLE,
        KEY_STOP,
        KEY_SWITCH,
        KEY_DIMMER,
        KEY_TEMPERATURE_SETPOINT,
        KEY_HEATER_MODE,
    }
)


SIGNAL_DEVICE_STATE_UPDATE = f"{DOMAIN}_device_state_update"
SIGNAL_AVAILABILITY_UPDATE = f"{DOMAIN}_availability_update"
SIGNAL_GATEWAY_UPTIME_UPDATE = f"{DOMAIN}_gateway_uptime_update"
SIGNAL_GATEWAY_INFO_UPDATE = f"{DOMAIN}_gateway_info_update"
SIGNAL_LEARN_MODE_UPDATE = f"{DOMAIN}_learn_mode_update"

GATEWAY_HEALTH_INTERVAL = timedelta(seconds=60)
# Whether the command being sent was given by somebody at Home Assistant, not by
# an automation. The entities set it for each action.
COMMANDED_BY_HAND: ContextVar[bool] = ContextVar(
    "opus_greennet_commanded_by_hand", default=False
)
# A command given by hand that had to wait longer than this for something the
# integration read or wrote is not sent any more: nobody expects it that late.
COMMAND_MAX_QUEUE_SECONDS = 8.0
# More waiting commands given by hand than this come from something that runs wild,
# a program with a login of its own for example. Automations are not counted.
MAX_WAITING_COMMANDS = 500
# Learn mode of the gateway (REST API 4.1, firmware 1.21 or newer): it ends
# by itself after 180 seconds, and every start restarts the 180 seconds.
RECEIVE_MODE_PATH = "/system/receiveMode"
LEARN_MODE_DURATION = timedelta(seconds=180)
# A gateway of the earlier generation that fails this many health probes in a
# row is asked whether a WebUI 2026 gateway answers at its address now (it was
# updated). The question is repeated at most this often; it sends no
# credentials and no radio request.
GENERATION_CHECK_AFTER_FAILURES = 3
GENERATION_CHECK_INTERVAL = 600.0
# The stream reports live changes; the periodic device list additionally
# refreshes slowly changing metadata (battery level, signal, movement times)
# and picks up newly paired devices.
DEVICE_LIST_REFRESH_INTERVAL = timedelta(minutes=30)
# Reconnecting the event stream (phase R4, finding B-2). Every new stream
# starts with the complete device list, so each attempt is a full download
# from the gateway (no radio telegram). The pause before the next attempt
# grows exponentially from STREAM_BACKOFF_INITIAL to STREAM_BACKOFF_MAX
# seconds and is lengthened by a random share of up to STREAM_BACKOFF_JITTER,
# so it is never shorter than the nominal value. A pause is taken after every
# stream, also after one that connected: a stream that ended within
# STREAM_MIN_HEALTHY_SECONDS of its first document counts as a failure, so a
# gateway that closes every connection right after the device list cannot
# cause a tight reconnect loop. Only a stream that stayed open longer resets
# the backoff.
STREAM_BACKOFF_INITIAL = 1.0
STREAM_BACKOFF_MAX = 60.0
STREAM_BACKOFF_JITTER = 0.25
STREAM_MIN_HEALTHY_SECONDS = 10.0
# A stream refused because too many are open (409/8700) waits as long as the
# backoff allows at once: the other streams rarely close within seconds, and
# every early attempt is one more stream request.
STREAM_LIMIT_FAILURES = 6
# Setup opens the event stream and waits for its first device list instead of
# reading GET /devices first (phase R5, plan section 7.2, findings B-8/E7).
# The list is the first document the gateway writes; it is as large as the
# answer of GET /devices, which has a 10 s request timeout. 30 s leaves room
# for large installations on a slow gateway; without the list by then, setup
# fails and Home Assistant retries it with its own backoff. Every later stream
# has the same time for its first document: until then nothing tells whether the
# shown states are still true.
FIRST_DEVICE_LIST_TIMEOUT = 30.0
# A telegram from a device missing in the device list triggers one lookup of
# that device; failed lookups are retried after this many seconds.
UNKNOWN_DEVICE_RETRY_SECONDS = 3600.0
# Unknown senders remembered for that pause; the oldest is dropped beyond it.
UNKNOWN_DEVICE_LIMIT = 256
# The gateway answers commands on the same few connections: that many lookups run
# at once, and that many more wait. Others start with a later telegram.
UNKNOWN_DEVICE_LOOKUPS = 2
UNKNOWN_DEVICE_LOOKUPS_WAITING = 32
# Far above any real gateway. Every device gets entities in Home Assistant, so no
# further ones are added; those that are registered already always stay.
MAX_DEVICES = 2000
# Repair notice for a device that the gateway reported as deleted
# (``"deleted": true`` in a stream device document, REST API 5.7).
ISSUE_DEVICE_DELETED = "device_deleted_on_gateway"
# Repair notice for a registered device the first device list of a start no
# longer contains: it was deleted while Home Assistant was not listening.
ISSUE_DEVICE_MISSING = "device_missing_on_gateway"
# Repair notice for a gateway with more devices than Home Assistant takes.
ISSUE_TOO_MANY_DEVICES = "too_many_devices"
# More notices at once help nobody; the next ones come as these are settled.
MAX_OFFERED_DEVICES = 200
OUTBOUND_STATE_RECONCILIATION_DELAYS = (5.0, 20.0)
# Give the second radio status check time to return before withdrawing an
# unconfirmed on/off or dimmer estimate.
SWITCH_ESTIMATE_TIMEOUT = 30.0
DIM_ESTIMATE_TIMEOUT = 30.0
# The same for a cover position, counted from the end of the travel estimate.
COVER_ESTIMATE_TIMEOUT = 30.0
# Without a configured travel time the end of the run is unknown: a full run
# must be able to finish and report first.
COVER_ESTIMATE_TIMEOUT_UNKNOWN_TRAVEL = 120.0
# The gateway echoes every command it sends as a "to" telegram. The echo of
# this integration's own command can arrive just after the HTTP
# acknowledgement; within this time an echo with the same content is not
# mistaken for a command from another controller.
OWN_COMMAND_ECHO_SECONDS = 2.0
# Setup waits for all profiles together, which a gateway answers from its memory.
# Without them the EEP tables decide.
PROFILES_TIMEOUT = 60.0
# Internal reason for a background status check dropped before sending.
SUPERSEDED = "superseded"
# Radio requests (and the feedback that confirmed a command) kept for the
# diagnostics download, oldest dropped first. Memory only, never persisted.
RADIO_JOURNAL_SIZE = 300
# Longest gateway text and string value kept in one journal entry.
JOURNAL_TEXT_LENGTH = 200
JOURNAL_VALUE_LENGTH = 64
JOURNAL_VALUE_COUNT = 20
_PRIORITY_NAMES = {
    PRIORITY_COMMAND: "command",
    PRIORITY_QUERY: "query",
    PRIORITY_BACKGROUND: "background",
}


def _journal_values(items: object) -> dict[str, object]:
    """Return ``{key: value}`` of ``[{"key": ..., "value": ...}]`` for the journal.

    Only what the integration sends itself is of interest, so scalars are kept
    (strings shortened) and any other value is replaced by its type name. A
    value of a malformed list is skipped.
    """
    values: dict[str, object] = {}
    for item in object_items(items)[:JOURNAL_VALUE_COUNT]:
        key = item.get("key")
        if not isinstance(key, str):
            continue
        value = item.get("value")
        if isinstance(value, str):
            values[key] = value[:JOURNAL_VALUE_LENGTH]
        elif isinstance(value, bool | int | float) or value is None:
            values[key] = value
        else:
            values[key] = f"<{type(value).__name__}>"
    return values


def stream_retry_delay(failures: int, random_share: float | None = None) -> float:
    """Return the pause in seconds before the next event stream attempt.

    ``failures`` counts the stream attempts since the last healthy stream.
    The nominal pause doubles with every failure up to ``STREAM_BACKOFF_MAX``;
    a random share (0 to 1, drawn when ``random_share`` is None) adds up to
    ``STREAM_BACKOFF_JITTER`` of it, so several Home Assistant instances that
    lost the same gateway do not reconnect in lockstep.
    """
    nominal = min(
        STREAM_BACKOFF_MAX,
        STREAM_BACKOFF_INITIAL * 2.0 ** min(max(failures, 0), 32),
    )
    # Jitter against synchronised reconnects, not a security decision.
    share = random.random() if random_share is None else random_share  # noqa: S311
    share = min(max(share, 0.0), 1.0)
    return nominal * (1.0 + STREAM_BACKOFF_JITTER * share)


def _is_timed_parameter(function: WireFunction) -> bool:
    """Return whether a command sets a cover movement or rotation duration.

    The device list reports these times in seconds; the D2-05-00 "Set
    parameters" command of another controller uses milliseconds. Only a
    positive number has a unit; zero and ``noRotation`` mean no rotation in
    both and stay usable.
    """
    if function.get("key") not in (KEY_ROTATION_TIME, KEY_VERTICAL_MOVEMENT_TIME):
        return False
    number = EnOceanDevice._parse_number(function.get("value"))
    return number is not None and number > 0


GATEWAY_ID_MARK = "<gateway-id>"
EURID_RE = re.compile(r"[0-9A-F]{8}", re.IGNORECASE)
# One match for each place where an EURID can begin, also if they overlap.
EURID_STARTS_RE = re.compile(r"(?=([0-9A-F]{8}))", re.IGNORECASE)


def gateway_mask(*identifiers: object) -> Callable[[str], str]:
    """Return what replaces these EURIDs and serial numbers in a text.

    Gateway texts reach the journal, the debug log, error messages in the UI
    and the setup warning; neither identifier belongs in a log, report or
    screenshot that is shared for support (the EURID is the default password
    of gateways before WebUI 2026). Identifiers that are not text are skipped.

    A backup file can name any number of EURIDs. They are looked up, so a text
    takes as long with many of them as with one.
    """
    known = {
        each
        for each in identifiers
        if isinstance(each, str) and 0 < len(each) <= MAX_SERIAL_NUMBER
    }
    eurids = {each.upper() for each in known if EURID_RE.fullmatch(each)}
    others = sorted(known, key=lambda each: (-len(each), each))

    def pattern(names: list[str]) -> re.Pattern[str] | None:
        text = "|".join(map(re.escape, names))
        return re.compile(text, re.IGNORECASE) if names else None

    longer = pattern([each for each in others if len(each) > 8])
    shorter = pattern(
        [each for each in others if len(each) <= 8 and each.upper() not in eurids]
    )

    def without_eurids(text: str) -> list[str]:
        parts, end = [], 0
        for found in EURID_STARTS_RE.finditer(text):
            if found.start() >= end and found[1].upper() in eurids:
                parts.append(text[end : found.start()])
                end = found.end(1)
        return [*parts, text[end:]]

    def mask(text: str) -> str:
        # The longest first. What stands for one is not searched for the next one:
        # the text would grow without end.
        parts = [text]
        if longer:
            parts = [part for each in parts for part in longer.split(each)]
        if eurids:
            parts = [part for each in parts for part in without_eurids(each)]
        if shorter:
            parts = [part for each in parts for part in shorter.split(each)]
        return GATEWAY_ID_MARK.join(parts)

    return mask


def mask_gateway_identifiers(text: str, *identifiers: object) -> str:
    """Replace the gateway's EURID and serial number in a text."""
    return gateway_mask(*identifiers)(text)


# A request the gateway rejected: the general message and the messages of the
# documented error codes. Every one of them is handled as a rejection.
REQUEST_REJECTED_KEYS: Final = frozenset(
    {"request_rejected", *GATEWAY_ERROR_KEYS.values()}
)


def request_error(key: str, device_id: str, reason: str = "") -> HomeAssistantError:
    """Create a translated request error without logging sensitive payloads."""
    return HomeAssistantError(
        translation_domain=DOMAIN,
        translation_key=key,
        # The text of the error also goes into the log.
        translation_placeholders={"device_id": log_text(device_id), "reason": reason},
    )


def snap_to_step(value: float, step: float, minimum: float = 0) -> float | int:
    """Return ``value`` on the parameter's grid, as the device stores it.

    Raises ``ServiceValidationError`` for NaN or infinity, which would not be
    valid JSON. Whole values of a step of 1 or more are sent as integers.
    """
    if not math.isfinite(value):
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="invalid_parameter_value",
        )
    exponent = Decimal(str(step)).as_tuple().exponent
    decimals = max(0, -exponent) if isinstance(exponent, int) else 0
    snapped = round(minimum + round((value - minimum) / step) * step, decimals)
    if step >= 1 and float(snapped).is_integer():
        return int(snapped)
    return snapped


def _step_reason(key: str, err: HomeAssistantError) -> str:
    """Return the setting and the gateway's reason of a rejected request."""
    reason = (err.translation_placeholders or {}).get("reason")
    return f"{key}: {reason}" if reason else key


# Codes with which the gateway refuses a setting write as invalid (HTTP 400):
# the setting was not written, so the reason replaces "parameter_write_failed".
_SETTING_REFUSED_KEYS: Final = frozenset(
    {
        GATEWAY_ERROR_KEYS[3804],
        GATEWAY_ERROR_KEYS[4010],
        GATEWAY_ERROR_KEYS[4011],
        GATEWAY_ERROR_KEYS[4012],
    }
)


def _write_step_error(
    device_id: str, key: str, err: HomeAssistantError
) -> HomeAssistantError:
    """Translate a rejected setting write.

    A refused write keeps the gateway's reason. Any other rejection, radio
    failures included, leaves open whether the device got the value.
    """
    reason = _step_reason(key, err)
    if err.translation_key in _SETTING_REFUSED_KEYS:
        return request_error(err.translation_key, device_id, reason)
    return request_error("parameter_write_failed", device_id, reason)


# Older values a confirmed setting keeps for the protection, at most.
_SETTING_GUARD_STALE_VALUES = 4


@dataclass(slots=True)
class SettingGuard:
    """A confirmed setting and the older values the gateway's cache may repeat.

    The device list carries the gateway's cached copy of the configuration. It
    is not necessarily refreshed by a write, so a list that arrives after a
    confirmed write can show the value from before it.
    """

    stale: tuple[float | str, ...]
    written: float | str
    at: float


class StoredSettingGuard(TypedDict):
    """One protection as it is saved (see ``SettingGuard``)."""

    stale: list[float | str]
    written: float | str
    written_at: float


class StoredSettingGuards(TypedDict):
    """Saved protections by device ID and setting key.

    This describes what the integration writes. A loaded file can hold anything
    and is checked field by field in ``_setting_guards_from_storage``.
    """

    guards: dict[str, dict[str, StoredSettingGuard]]


def _stored_setting_value(value: object) -> float | str | None:
    """Return a saved setting value, or ``None`` if it is not one."""
    if isinstance(value, str):
        return value
    if isinstance(value, int | float) and not isinstance(value, bool):
        return float(value) if math.isfinite(value) else None
    return None


def _setting_guards_to_storage(
    guards: Mapping[str, Mapping[str, SettingGuard]],
    now_monotonic: float,
    now_wall: float,
) -> StoredSettingGuards:
    """Return the protection as saved data; times are wall-clock seconds.

    A ``monotonic`` time means nothing after a restart, so each protection is
    saved with the time of the write it belongs to. Only this bookkeeping is
    saved, never a device value Home Assistant shows.
    """
    return {
        "guards": {
            device_id: {
                key: {
                    "stale": list(guard.stale),
                    "written": guard.written,
                    "written_at": now_wall - (now_monotonic - guard.at),
                }
                for key, guard in device_guards.items()
            }
            for device_id, device_guards in guards.items()
        }
    }


def _setting_guards_from_storage(
    saved: object, now_monotonic: float, now_wall: float
) -> dict[str, dict[str, SettingGuard]]:
    """Return the protections that are still running in saved data.

    Anything malformed or older than ``SETTING_CACHE_GUARD_SECONDS`` is left
    out: without protection the gateway's list is applied as before. A saved
    time in the future (clock set back) counts as just written.
    """
    restored: dict[str, dict[str, SettingGuard]] = {}
    guards = saved.get("guards") if isinstance(saved, dict) else None
    if not isinstance(guards, dict):
        return restored
    for device_id, device_guards in guards.items():
        if not isinstance(device_id, str) or not isinstance(device_guards, dict):
            continue
        for key, entry in device_guards.items():
            if not isinstance(key, str) or not isinstance(entry, dict):
                continue
            written = _stored_setting_value(entry.get("written"))
            written_at = entry.get("written_at")
            stale_list = entry.get("stale")
            if (
                written is None
                or isinstance(written_at, bool)
                or not isinstance(written_at, int | float)
                or not math.isfinite(written_at)
                or not isinstance(stale_list, list)
            ):
                continue
            stale = tuple(
                value
                for item in stale_list[:_SETTING_GUARD_STALE_VALUES]
                if (value := _stored_setting_value(item)) is not None
            )
            age = max(0.0, now_wall - written_at)
            if not stale or age > SETTING_CACHE_GUARD_SECONDS:
                continue
            restored.setdefault(device_id, {})[key] = SettingGuard(
                stale, written, now_monotonic - age
            )
    return restored


def _setting_number(value: object) -> float | None:
    """Return a reported setting as a number; ``noRotation`` is zero."""
    if isinstance(value, str) and value.strip() == "noRotation":
        return 0.0
    number = EnOceanDevice._parse_number(value)
    return None if number is None else float(number)


def _same_setting(left: object, right: object) -> bool:
    """Return whether two reports of a setting mean the same value."""
    left_number, right_number = _setting_number(left), _setting_number(right)
    if left_number is not None and right_number is not None:
        return abs(left_number - right_number) <= 1e-6
    return (
        isinstance(left, str)
        and isinstance(right, str)
        and left.strip() == right.strip()
    )


class DeviceInventoryError(OpusApiError):
    """The gateway inventory could not be checked before creation."""


class GatewayMismatchError(OpusApiError):
    """The configured address answers with a different gateway identity."""


@dataclass
class CoverMovement:
    """One channel's replaceable travel estimate and cancellation handle."""

    start_position: float | None
    target: int
    started_at: float
    travel: float
    cancel: Callable[[], None] | None = None
    accepted: bool = True
    elapsed: bool = False
    # End position a reference run drives to first.
    via: int | None = None

    def position_at(self, now: float) -> float | None:
        """Return the estimated position, None without a known start."""
        if self.start_position is None:
            return None
        via = self.target if self.via is None else self.via
        first_leg = abs(via - self.start_position)
        distance = first_leg + abs(self.target - via)
        progress = min(1.0, max(0.0, (now - self.started_at) / self.travel))
        covered = progress * distance
        if covered < first_leg:
            return self.start_position + (via - self.start_position) * (
                covered / first_leg
            )
        if self.target == via:
            return self.target
        return via + (self.target - via) * (
            (covered - first_leg) / abs(self.target - via)
        )

    @property
    def grace(self) -> float:
        """Return the extra seconds allowed after the estimated travel."""
        if self.target in (0, 100):
            return COVER_END_STOP_GRACE_SECONDS
        return COVER_MOVEMENT_GRACE_SECONDS

    @property
    def ends_at(self) -> float:
        """Return the monotonic time at which the movement is over."""
        return self.started_at + self.travel + self.grace


# A run without a matching end report is dropped after this many seconds.
COVER_RUN_TIMEOUT_SECONDS = 300.0
# Reported end positions within this distance of the target finish a run.
COVER_RUN_TARGET_TOLERANCE = 2
# End position a reference run drives to first (OPUS 0 = top). Every other
# drive mode is an ordinary run.
REFERENCE_RUN_ENDS = {REPOSITIONING_FIRST_UP: 0, REPOSITIONING_FIRST_DOWN: 100}


@dataclass
class CoverRun:
    """Measured travel of one cover command, from sending to the end report.

    ``seconds`` stays None until the device reports a position at the target.
    A status query sent meanwhile makes the measurement unusable: its answer
    tells the position, not when the blind arrived.
    """

    start_position: int | None
    target: int
    repositioning: str | None
    started_at: float
    seconds: float | None = None
    finished_at: str | None = None
    queried: bool = False

    @property
    def direction(self) -> str:
        """Return up/down, or the reference run direction (OPUS 0 = top)."""
        if self.repositioning == REPOSITIONING_FIRST_UP:
            return "reference_up"
        if self.repositioning == REPOSITIONING_FIRST_DOWN:
            return "reference_down"
        if self.start_position is not None and self.target < self.start_position:
            return "up"
        return "down" if self.start_position is not None else "unknown"

    @property
    def full_travel(self) -> bool:
        """Return whether the run covered the whole height without detour."""
        return self.repositioning in (None, "direct") and {
            self.start_position,
            self.target,
        } == {0, 100}


@dataclass(slots=True)
class _StoppedRun:
    """What a stop ended that has not been acknowledged yet."""

    movement: CoverMovement | None = None
    # The fields whose status checks were cancelled.
    fields: frozenset[str] = frozenset()


def deleted_issue_id(config_entry_id: str | None, device_id: str) -> str:
    """Return the ID of the notice that a device was deleted or is missing."""
    return f"{ISSUE_DEVICE_DELETED}_{config_entry_id}_{device_id}"


# Gateway codes for a device that answered wrongly, not at all or too weakly.
RADIO_FAILURE_CODES: Final = frozenset({4000, 4001, 4002})


def certainly_refused(err: HomeAssistantError) -> bool:
    """Return whether the request certainly did not reach the device.

    The gateway refused it, or it never got there.
    """
    cause = err.__cause__
    if err.translation_key in ("command_expired", "gateway_busy"):
        return True
    return isinstance(
        cause, OpusAuthError | OpusTokenExpiredError | OpusPermissionError
    ) or (
        isinstance(cause, OpusResponseError)
        and cause.status is not None
        and 400 <= cause.status < 500
        # The telegram went out; only the device's answer is missing or wrong.
        and cause.gateway_code not in RADIO_FAILURE_CODES
    )


class _Replaced(Exception):
    """A newer command makes this one pointless."""


def command_urgency(functions: Sequence[WireFunction]) -> int:
    """Return how urgent a command is among those that wait."""
    sent = {(function.get("key"), str(function.get("value"))) for function in functions}
    if (KEY_STOP, "true") in sent:
        return URGENCY_STOP
    if (KEY_LOCKING_MODE, LOCKING_MODE_BLOCK) in sent:
        return URGENCY_PROTECT
    return 0


def blind_move(functions: Sequence[WireFunction]) -> BlindMove:
    """Return whether a command moves a blind, and whether it opens it fully."""
    sent = {function.get("key"): str(function.get("value")) for function in functions}
    if sent.get(KEY_POSITION) == "0":
        return BlindMove.OPENS
    return BlindMove.MOVES if {KEY_POSITION, KEY_ANGLE} & set(sent) else BlindMove.NONE


def command_replaces(
    newer: Sequence[WireFunction], older: Sequence[WireFunction]
) -> bool:
    """Return whether nothing of an older command is left after a newer one.

    Both are for the same output. What blocks, unblocks or stops is never
    replaced, and neither is a brightness by switching on. Opening a blind is not
    either: it can be for the wind or a door, and the newer one can still fail.
    """
    if blind_move(older) is BlindMove.OPENS:
        return False
    new = {function.get("key"): function.get("value") for function in newer}
    old = {function.get("key") for function in older} - {KEY_CHANNEL}
    if new.get(KEY_STOP) == "true":
        return old <= {KEY_POSITION, KEY_ANGLE, KEY_REPOSITIONING}
    if KEY_DIMMER in new or new.get(KEY_SWITCH) == "off":
        return old <= {KEY_SWITCH, KEY_DIMMER, KEY_RAMPING_MODE}
    return old <= set(new) & {
        KEY_POSITION,
        KEY_ANGLE,
        KEY_REPOSITIONING,
        KEY_SWITCH,
        KEY_TEMPERATURE_SETPOINT,
        KEY_HEATER_MODE,
    }


@dataclass(eq=False)
class _Sending:
    """One request that waits for the radio or is on its way."""

    # Counts up with every request.
    number: int
    device_id: str
    functions: Sequence[WireFunction]
    is_query: bool
    still_needed: Callable[[], bool] | None
    # How long the radio was held by anything but commands when it was queued.
    others: float
    # It is the newer one of two for an output, and the older one was late.
    send_late: bool = False
    # Called when the request goes out, not while it waits.
    on_sending: Callable[[], None] | None = None
    in_flight: bool = False


@dataclass(eq=False)
class _Shared:
    """A stop or status query that everybody who asks for it waits for."""

    sending: _Sending
    priority: int
    # Raises if the request would not be sent any more.
    still_valid: Callable[[], None]
    task: asyncio.Task[CommandDelivery]
    callers: int = 0


class OpusGreenNetCoordinator:
    """Own the connection to one gateway and the state of its devices."""

    def __init__(
        self,
        hass: HomeAssistant,
        client: OpusGatewayClient,
        eag_id: str,
        *,
        on_auth_failed: Callable[[], None] | None = None,
        generation_check: Callable[[], Awaitable[bool]] | None = None,
        write_access_allowed: Callable[[], bool] | None = None,
        config_entry_id: str | None = None,
        local_travel_times: Callable[[str], dict[int, float]] | None = None,
    ) -> None:
        """Initialize the coordinator.

        ``local_travel_times`` returns the travel times entered in Home
        Assistant for a device, per channel; without it there are none.

        ``config_entry_id`` links the notice for a device the gateway found but
        has not taken over to its entry; without it no notice is shown.

        ``write_access_allowed`` tells whether device settings may be written
        (the option of the config entry); without it they may.

        ``generation_check`` is given for a gateway of the earlier generation
        only: it tells whether a gateway of the newer generation answers at
        the address now.
        """
        self.hass = hass
        self.client = client
        self.eag_id = eag_id
        self._config_entry_id = config_entry_id
        self._local_travel_times = local_travel_times
        self.devices: dict[str, EnOceanDevice] = {}
        self.gateway_info: JsonObject = {}
        self.gateway_uptime: str | None = None
        self._probe_system_info = False
        self._missed_probe = False
        # ``(hostname, ipv4, ipv6)`` of the configured gateway host, as far as
        # it resolves (shown by the gateway's diagnostic sensors).
        self.gateway_address: tuple[str | None, str | None, str | None] = (
            None,
            None,
            None,
        )
        self._on_auth_failed = on_auth_failed
        self._generation_check = generation_check
        self._write_access_allowed = write_access_allowed
        self._probe_failures = 0
        self._generation_checked_at: float | None = None
        self._auth_failed = False
        self._unloaded = False
        self._gateway_available = False
        self._stream_connected = False
        self._stream_task: asyncio.Task[None] | None = None
        # Incremented for every new stream reader. A replaced reader may still
        # hold documents it parsed before its cancellation takes effect; it
        # drops them instead of applying stale state (phase R4).
        self._stream_generation = 0
        # Opened stream requests and streams that delivered a document since
        # this coordinator was created (diagnostics only; a reload resets them).
        self.stream_attempts = 0
        self.stream_limit_rejections = 0
        self._stream_limited = False
        self.stream_connects = 0
        # Resolved by the stream with its first device list during setup, or
        # failed with the error of the first stream attempt (phase R5).
        self._first_device_list: asyncio.Future[None] | None = None
        # Seconds from opening the stream to its first device list at setup
        # (diagnostics; measurement asked for by REST plan R5).
        self.first_device_list_seconds: float | None = None
        # Monotonic time of the last received telegram per device; a device
        # list requested before it never replaces its signal strength and
        # last-seen time (finding B-5).
        self._telegram_metadata_at: dict[str, float] = {}
        # One settings write (with its read-back) per device at a time.
        self._setting_locks: dict[str, asyncio.Lock] = {}
        self._add_device_lock = asyncio.Lock()
        self._probe_task: asyncio.Task[None] | None = None
        # When learn mode ends, as far as the gateway confirmed its start; None
        # while it is not known to be on. Shown only, never sent anywhere.
        self.learn_mode_ends_at: datetime | None = None
        self._learn_mode_timer: Callable[[], None] | None = None
        self._learn_mode_lock = asyncio.Lock()
        self._refresh_task: asyncio.Task[None] | None = None
        # When ``gateway_info`` was last read from the gateway (ISO, UTC).
        self.gateway_info_read_at: str | None = None
        self._tasks: set[asyncio.Task[None]] = set()
        self._timers: list[Callable[[], None]] = []
        # The commands that wait for the radio or are on their way, oldest first.
        self._pending: dict[str, list[_Sending]] = {}
        # The stops and status queries that somebody waits for (``_same_waiting``).
        self._shared: dict[str, list[_Shared]] = {}
        self._request_numbers = itertools.count(1)
        # One radio request in flight at a time, dispatched by priority.
        self._radio_queue = PriorityLock()
        # How long requests other than commands have held it, and since when one
        # does. A command compares both to tell what it waited for.
        self._other_radio_seconds = 0.0
        self._other_radio_since: float | None = None
        self._waiting_commands = 0
        # What was sent over the radio and how the gateway answered, for the
        # diagnostics download only. Never read to decide anything.
        self._radio_journal: deque[dict[str, object]] = deque(maxlen=RADIO_JOURNAL_SIZE)
        self._radio_journal_seq = 0
        self._device_generations: dict[str, int] = {}
        # Incremented whenever the gateway becomes unavailable: requests queued
        # before an outage are never sent after the gateway returns.
        self._outage_generation = 0
        self._unknown_devices: dict[str, float] = {}
        self._lookups = asyncio.Semaphore(UNKNOWN_DEVICE_LOOKUPS)
        self._lookup_count = 0
        # Devices the gateway reported as deleted, with the monotonic time of
        # that report. They stay in ``devices`` and in the registries but are
        # unavailable until the gateway lists them again.
        self._deleted_devices: dict[str, float] = {}
        # The notices about found devices that are shown.
        self._offered: set[str] = set()
        self._told_too_many = False
        # Confirmed settings per device, protected against the gateway's cached
        # copy of the configuration in a device list (see ``SettingGuard``).
        self._setting_guards: dict[str, dict[str, SettingGuard]] = {}
        # Where that protection is saved so a restart keeps it; set by
        # ``async_restore_setting_guards`` (Home Assistant's own setup only).
        self._guard_store: Store[StoredSettingGuards] | None = None
        self._guard_changed = False
        # Counts the configuration writes of a device (one before and one after
        # each), so a settings read that overlapped a write is recognised and
        # dropped instead of replacing the newer value.
        self._setting_writes: dict[str, int] = {}
        # Devices whose settings are being read on request right now.
        self._settings_reading: set[str] = set()
        self._command_waiters: dict[str, int] = {}
        self._sent_commands: dict[str, list[tuple[float, frozenset[object]]]] = {}
        self._cover_movements: dict[tuple[str, int], CoverMovement] = {}
        self._stopped_runs: dict[tuple[str, int], _StoppedRun] = {}
        # Last vertical run duration per device and channel from the device
        # list (diagnostics only, REST phase 02). Never used for estimates,
        # timers or queries.
        self.last_vertical_movement_times: dict[str, dict[int, float]] = {}
        # Origin and value of each cover position at the moment the integration
        # set it (diagnostics only). A position that differs from the recorded
        # value was written by an entity estimate.
        self._position_origins: dict[tuple[str, int], tuple[str, int]] = {}
        # Blinds that have not reported their position since the last stop.
        self._unreported_stops: set[tuple[str, int]] = set()
        self._pending_reconciliation_queries: dict[
            tuple[str, int], list[Callable[[], None]]
        ] = {}
        self._pending_reconciliation_fields: dict[tuple[str, int], set[str]] = {}
        # A failed status request can stop further checks while the estimate
        # still needs to expire.
        self._switch_estimate_timeouts: dict[tuple[str, int], Callable[[], None]] = {}
        self._dim_estimate_timeouts: dict[tuple[str, int], Callable[[], None]] = {}
        self._cover_estimate_timeouts: dict[tuple[str, int], Callable[[], None]] = {}
        self._feedback_revisions: dict[tuple[str, int, str], int] = {}
        self._reconciling: set[tuple[str, int]] = set()
        # Channels whose delayed status check is still wanted. A queued
        # background check is sent only while its channel is listed here;
        # feedback or a newer command removes it before the request is sent.
        self._reconcile_needed: set[tuple[str, int]] = set()
        # Gateway profiles per announced EEP combination, read once at setup
        # (GET /devices/<id>/profile, no radio telegram). Devices with the
        # same EEPs share one profile. None marks a profile that could not be
        # read; such devices use the EEP tables.
        self.profiles: dict[tuple[str, ...], DeviceProfile | None] = {}
        # Cover runs being timed and the last completed one per channel.
        self._cover_runs: dict[tuple[str, int], CoverRun] = {}
        self.last_cover_runs: dict[tuple[str, int], CoverRun] = {}

    # ──────────────────────────────────────────────────────────────────────
    # Lifecycle
    # ──────────────────────────────────────────────────────────────────────

    @property
    def available(self) -> bool:
        """Return whether the gateway answers and its event stream is open."""
        return not self._unloaded and self._gateway_available

    @property
    def outages(self) -> int:
        """Return how often the gateway has become unavailable."""
        return self._outage_generation

    @property
    def unloaded(self) -> bool:
        """Return whether the entry was unloaded; a reload makes a new coordinator."""
        return self._unloaded

    async def async_setup(self) -> None:
        """Read identity and uptime, then take the devices from the stream.

        The event stream starts with the complete device list; that list is the
        only snapshot at setup (stream first, phase R5). The same reader keeps
        the stream open afterwards. Raises an ``OpusApiError`` when the gateway
        cannot be used yet: the error of the first stream attempt, or
        ``OpusTimeoutError`` when no device list arrives within
        ``FIRST_DEVICE_LIST_TIMEOUT``.
        """
        info = await self.client.async_get("/system/info")
        self._apply_system_info(info)
        try:
            self.gateway_uptime = gateway_uptime_value(
                await self.client.async_get("/system/uptime")
            )
        except OpusResponseError as err:
            if self.client.generation != GENERATION_WEBUI_2026 or err.status not in (
                404,
                405,
                501,
            ):
                raise
            # The WebUI 2026 app uses system information as its health check.
            # Use that endpoint if this gateway does not expose uptime.
            self._probe_system_info = True
        first = self.hass.loop.create_future()
        self._first_device_list = first
        opened_at = monotonic()
        self._start_stream()
        try:
            async with asyncio.timeout(FIRST_DEVICE_LIST_TIMEOUT):
                await asyncio.shield(first)
        except TimeoutError as err:
            raise OpusTimeoutError(
                "The event stream sent no device list within "
                f"{FIRST_DEVICE_LIST_TIMEOUT:.0f} s"
            ) from err
        finally:
            self._first_device_list = None
            if not first.done():
                first.cancel()
        self.first_device_list_seconds = round(monotonic() - opened_at, 3)
        # Entities are created after setup returns, so their type and channel
        # count can follow the gateway profiles read here.
        await self._async_load_profiles()
        # Name resolution can take seconds on a slow network: not part of setup.
        self._create_task(self._async_refresh_gateway_address(), "address lookup")
        _LOGGER.debug(
            "OPUS gateway %s sent its first device list after %.3f s",
            log_eurid(self.eag_id),
            self.first_device_list_seconds,
        )
        self._timers.append(
            async_track_time_interval(
                self.hass, self._async_health_tick, GATEWAY_HEALTH_INTERVAL
            )
        )
        self._timers.append(
            async_track_time_interval(
                self.hass, self._async_refresh_tick, DEVICE_LIST_REFRESH_INTERVAL
            )
        )
        # The stream's device list carries no ``configuration`` block on real
        # gateways (OPUS-IQ-DOT 1.21.30; phase 21 hardware diagnostics: 0 of
        # 10 covers had a movement time after a stream-first start). Cover
        # movement and rotation times come only from GET /devices, so the
        # metadata refresh runs once before setup returns, so entities start
        # with their movement times. It is not authoritative: live state stays
        # with the stream, and newer telegram metadata is kept (B-5). A failure
        # is only logged; the 30 min refresh tries again. No radio telegram.
        await self._async_refresh_device_list()

    async def async_unload(self) -> None:
        """Stop all background work and mark the gateway unavailable."""
        _LOGGER.debug(
            "Unloading Opus GreenNet coordinator for EAG %s", log_eurid(self.eag_id)
        )
        self._unloaded = True
        self._set_gateway_available(False)
        if self._told_too_many:
            self._clear_too_many()
        for device_id in list(self._deleted_devices):
            self._clear_device_deleted(device_id)
        self._cancel_learn_mode_timer()
        for cancel in self._timers:
            cancel()
        self._timers.clear()
        self._cancel_background_work()
        for task in self._tasks:
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
            self._tasks.clear()
        if self._guard_store is not None and self._guard_changed:
            # A reload within the save delay must not start from older data.
            try:
                await self._guard_store.async_save(self._setting_guards_for_storage())
            except (HomeAssistantError, OSError) as err:
                _LOGGER.warning(
                    "The protection of confirmed settings could not be saved: %s", err
                )

    def _apply_system_info(self, document: JsonObject) -> None:
        """Store the gateway information and verify its identity."""
        self.gateway_info = self._verified_system_info(document)
        self.gateway_info_read_at = dt_util.utcnow().isoformat()
        self._log_gateway_versions()

    def _verified_system_info(self, document: JsonObject) -> JsonObject:
        """Read system information and check a reported gateway identity."""
        info = system_info(document)
        eurid = info.get("eurid")
        if isinstance(eurid, str) and eurid.upper() != self.eag_id:
            # The EURID of the other gateway is its default password as well:
            # only its last characters go into the message (and the log).
            raise GatewayMismatchError(
                f"The gateway at {self.client.host} reports another EURID "
                f"(…{eurid[-4:]})"
            )
        return info

    def _gateway_versions(self) -> tuple[object, object, object]:
        """Return firmware, app and API version as the gateway reported them."""
        info = self.gateway_info
        return info.get("version"), info.get("appVersion"), info.get("apiVersion")

    def _log_gateway_versions(self) -> None:
        """Name the gateway versions in the log (support reports include it)."""
        firmware, app, api = self._gateway_versions()
        _LOGGER.info(
            "OPUS gateway versions: firmware=%s app=%s api=%s", firmware, app, api
        )

    def _create_task(
        self, coroutine: Coroutine[object, object, None], name: str
    ) -> asyncio.Task[None]:
        """Own every background operation until unload."""
        task = self.hass.async_create_background_task(
            coroutine, f"{DOMAIN} {log_eurid(self.eag_id)} {name}"
        )
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    @callback
    def _set_gateway_available(self, available: bool) -> None:
        """Notify every entity when gateway health changes."""
        if self._gateway_available == available:
            return
        self._gateway_available = available
        if not available:
            self._outage_generation += 1
            self._cancel_background_work()
        if not self._unloaded:
            _LOGGER.info(
                "OPUS gateway %s is %s",
                log_eurid(self.eag_id),
                "available" if available else "unavailable",
            )
        async_dispatcher_send(self.hass, f"{SIGNAL_AVAILABILITY_UPDATE}_{self.eag_id}")

    @callback
    def _cancel_background_work(self) -> None:
        """Drop estimates and delayed checks that assume a working gateway."""
        self._stopped_runs.clear()
        for device_id, channel_id in list(self._cover_movements):
            self._clear_cover_movement(device_id, channel_id, notify=False)
        for device_id, channel_id in list(self._pending_reconciliation_queries):
            self._cancel_reconciliation_queries(device_id, channel_id)
        for key in list(self._switch_estimate_timeouts):
            self._clear_switch_estimate(key, notify=False)
        for key in list(self._dim_estimate_timeouts):
            self._clear_dim_estimate(key, notify=False)
        for key in list(self._cover_estimate_timeouts):
            self._clear_cover_estimate(key, notify=False)
        self._reconcile_needed.clear()

    @callback
    def _handle_auth_failure(self) -> None:
        """Stop using rejected credentials and ask the user for new ones once."""
        self._set_gateway_available(False)
        if self._auth_failed:
            return
        self._auth_failed = True
        _LOGGER.warning(
            "OPUS gateway %s rejected the credentials", log_eurid(self.eag_id)
        )
        if self._on_auth_failed is not None:
            self._on_auth_failed()

    # ──────────────────────────────────────────────────────────────────────
    # Event stream
    # ──────────────────────────────────────────────────────────────────────

    @callback
    def _start_stream(self) -> None:
        if self._unloaded or self._auth_failed:
            return
        self._stream_generation += 1
        self._stream_task = self._create_task(
            self._async_run_stream(self._stream_generation), "stream"
        )

    @callback
    def _restart_stream(self) -> None:
        """Replace the stream connection, e.g. after a gateway restart."""
        if self._stream_task is not None and not self._stream_task.done():
            self._stream_task.cancel()
        self._stream_connected = False
        self._start_stream()

    def stream_diagnostics(self) -> dict[str, object]:
        """Return cached stream facts for diagnostics.

        Reads counters only: no request, no new stream and no radio telegram.
        ``reconnects`` counts streams after the first one that delivered a
        document; attempts that failed before any document are in ``attempts``.
        """
        return {
            "connected": self._stream_connected,
            "framing_requested": self.client.stream_framing,
            "attempts": self.stream_attempts,
            "connects": self.stream_connects,
            "reconnects": max(self.stream_connects - 1, 0),
            "limit_rejections": self.stream_limit_rejections,
            "radio_queue_depth": self._radio_queue.queue_depth,
        }

    def _is_current_stream(self, generation: int) -> bool:
        """Return whether ``generation`` is the reader that may apply state."""
        return not self._unloaded and generation == self._stream_generation

    async def _async_run_stream(self, generation: int) -> None:
        """Keep the event stream open until unload or replacement.

        Only the reader of the current ``generation`` applies documents and
        changes availability. A pause from ``stream_retry_delay`` follows every
        stream; ``failures`` is reset only by a stream that stayed open for at
        least ``STREAM_MIN_HEALTHY_SECONDS``. Rejected credentials end the
        reader without another attempt, and so does a role that may not read
        the stream (403 on WebUI 2026); that asks for no new login.
        """
        failures = 0
        told_mismatch = False
        while self._is_current_stream(generation):
            connected_at: float | None = None
            # Setup has just read the identity for the first stream.
            check_identity = self.stream_attempts > 0
            self.stream_attempts += 1
            try:
                if check_identity:
                    await self._async_check_identity()
                    told_mismatch = False
                    if not self._is_current_stream(generation):
                        return
                # ``aclosing`` releases the HTTP response as soon as a replaced
                # reader leaves the loop, not only when the generator is
                # garbage collected.
                async with (
                    asyncio.timeout(FIRST_DEVICE_LIST_TIMEOUT) as first_document,
                    aclosing(self.client.async_stream()) as stream,
                ):
                    async for document in stream:
                        if not self._is_current_stream(generation):
                            return
                        if connected_at is None:
                            connected_at = monotonic()
                            first_document.reschedule(None)
                            self._stream_connected = True
                            self._stream_limited = False
                            self.stream_connects += 1
                            _LOGGER.debug(
                                "OPUS event stream connected for %s",
                                log_eurid(self.eag_id),
                            )
                        if not _is_device_list(document):
                            self._handle_document(document)
                        elif not await self._async_apply_list(document, generation):
                            return
                        if not self._gateway_available:
                            self._set_gateway_available(True)
                        if _is_device_list(document):
                            self._resolve_first_device_list(None)
                _LOGGER.debug("OPUS event stream for %s ended", log_eurid(self.eag_id))
                self._resolve_first_device_list(
                    OpusConnectionError("The event stream ended before its device list")
                )
            except OpusAuthError as err:
                if self._is_current_stream(generation):
                    self._stream_connected = False
                    if not self._resolve_first_device_list(err):
                        self._handle_auth_failure()
                return
            except OpusPermissionError as err:
                if self._is_current_stream(generation):
                    self._stream_connected = False
                    if not self._resolve_first_device_list(err):
                        self._set_gateway_available(False)
                        _LOGGER.warning(
                            "OPUS gateway %s refused the event stream for the "
                            "user's role (%s); reload the entry after changing it",
                            log_eurid(self.eag_id),
                            err.role or "-",
                        )
                return
            except OpusStreamLimitError as err:
                self.stream_limit_rejections += 1
                if not self._stream_limited:
                    self._stream_limited = True
                    _LOGGER.warning(
                        "OPUS gateway %s refused the event stream because too "
                        "many streams are open (code 8700); retrying in at "
                        "least %s s. Other clients of the gateway may hold "
                        "its streams",
                        log_eurid(self.eag_id),
                        STREAM_BACKOFF_MAX,
                    )
                failures = max(failures, STREAM_LIMIT_FAILURES)
                self._resolve_first_device_list(err)
            except GatewayMismatchError as err:
                if not told_mismatch:
                    told_mismatch = True
                    _LOGGER.warning(
                        "The devices of OPUS gateway %s stay unavailable: %s",
                        log_eurid(self.eag_id),
                        err,
                    )
                self._resolve_first_device_list(err)
            except OpusApiError as err:
                _LOGGER.debug(
                    "OPUS event stream for %s failed: %s", log_eurid(self.eag_id), err
                )
                self._resolve_first_device_list(err)
            except TimeoutError:
                _LOGGER.debug(
                    "OPUS event stream for %s sent nothing within %.0f s",
                    log_eurid(self.eag_id),
                    FIRST_DEVICE_LIST_TIMEOUT,
                )
                self._resolve_first_device_list(
                    OpusTimeoutError(
                        "The event stream sent no device list within "
                        f"{FIRST_DEVICE_LIST_TIMEOUT:.0f} s"
                    )
                )
            except Exception as err:
                _LOGGER.exception("Unexpected error in the OPUS event stream")
                self._resolve_first_device_list(
                    OpusResponseError(f"Unexpected error in the event stream: {err}")
                )
            if not self._is_current_stream(generation):
                return
            self._stream_connected = False
            if connected_at is None:
                # No document arrived: the gateway cannot be used right now.
                self._set_gateway_available(False)
            elif monotonic() - connected_at >= STREAM_MIN_HEALTHY_SECONDS:
                failures = 0
            else:
                # The gateway answers but closed the stream right away. The
                # entities stay available (the device list just arrived); the
                # attempt still counts towards the backoff (finding B-2).
                _LOGGER.debug(
                    "OPUS event stream for %s closed after less than %s s",
                    log_eurid(self.eag_id),
                    STREAM_MIN_HEALTHY_SECONDS,
                )
            delay = stream_retry_delay(failures)
            failures += 1
            await asyncio.sleep(delay)

    async def _async_apply_list(self, document: JsonObject, generation: int) -> bool:
        """Hand on a device list in parts; return whether that came to its end.

        A new stream that replaced this one brings its own list.
        """
        pauses = EventLoopPauses()
        for part in protocol.device_list_parts(document):
            self._handle_document(part)
            await pauses.async_pause_if_due()
            if not self._is_current_stream(generation):
                return False
        return True

    async def _async_check_identity(self) -> None:
        """Raise an ``OpusApiError`` if another gateway has the address now.

        An address can move to another gateway while the stream is closed. Its
        devices must not appear here, and no command may reach them.
        """
        async with asyncio.timeout(FIRST_DEVICE_LIST_TIMEOUT):
            self._verified_system_info(await self.client.async_get("/system/info"))

    @callback
    def _resolve_first_device_list(self, error: OpusApiError | None) -> bool:
        """Finish a waiting setup; return whether one was waiting.

        Only the setup's first stream attempt reports here. Later attempts,
        after setup finished, keep the normal reconnect behaviour.
        """
        first = self._first_device_list
        if first is None or first.done():
            return False
        if error is None:
            first.set_result(None)
        else:
            first.set_exception(error)
        return True

    @callback
    def _handle_document(self, document: WireMapping) -> None:
        """Apply one event stream document, or a part of a device list."""
        header = as_object(document.get("header")) or {}
        content = header.get("content")
        if content == "devices":
            self._apply_device_list(document, authoritative=True)
        elif content == "device":
            if (data := as_object(document.get("device"))) is not None:
                if data.get("deleted") is True:
                    # A deletion carries no current state (REST API 5.7).
                    self._mark_device_deleted(data)
                    return
                # A single changed device is live feedback, unlike a list.
                if protocol.is_device_id(device_id := data.get("deviceId")):
                    self._record_confirmed_feedback(
                        device_id, protocol.device_state_functions(data)
                    )
                self._apply_device_object(
                    data, authoritative=True, position_origin="reported"
                )
        elif content == "telegram":
            if (telegram := as_object(document.get("telegram"))) is not None:
                self._handle_telegram(telegram)
        else:
            _LOGGER.debug("Ignoring OPUS stream document of type %r", content)

    # ──────────────────────────────────────────────────────────────────────
    # Health probe and device list refresh
    # ──────────────────────────────────────────────────────────────────────

    @callback
    def _async_health_tick(self, _now: datetime) -> None:
        if self._probe_task is None or self._probe_task.done():
            self._probe_task = self._create_task(self._async_probe(), "health probe")

    async def _async_probe(self) -> None:
        """Check that the gateway answers and detect gateway restarts.

        One lost answer is no outage while the stream is connected: the devices
        become unavailable with the second one in a row.
        """
        uptime = None
        try:
            if self._probe_system_info:
                info = await self.client.async_get("/system/info")
                if not self._verified_system_info(info):
                    raise OpusResponseError(
                        "The gateway returned no system information"
                    )
            else:
                uptime = gateway_uptime_value(
                    await self.client.async_get("/system/uptime")
                )
        except OpusAuthError:
            self._handle_auth_failure()
            return
        except OpusApiError as err:
            _LOGGER.debug(
                "OPUS gateway %s health probe failed: %s", log_eurid(self.eag_id), err
            )
            missed_before = self._missed_probe
            self._missed_probe = True
            if self._gateway_available and (
                missed_before or not self._stream_connected
            ):
                self._set_gateway_available(False)
                # The open stream may be half open towards a rebooting gateway.
                self._restart_stream()
            await self._async_check_generation()
            return
        self._probe_failures = 0
        self._missed_probe = False
        previous = self.gateway_uptime
        self.gateway_uptime = uptime
        async_dispatcher_send(
            self.hass, f"{SIGNAL_GATEWAY_UPTIME_UPDATE}_{self.eag_id}"
        )
        if (
            uptime is not None
            and previous is not None
            and float(uptime) < float(previous)
        ):
            _LOGGER.info(
                "OPUS gateway %s restarted; reopening its stream",
                log_eurid(self.eag_id),
            )
            # A firmware update may have happened: offer line framing again.
            self.client.reset_stream_framing()
            self._restart_stream()
        elif self._stream_connected and not self._gateway_available:
            self._set_gateway_available(True)

    async def _async_check_generation(self) -> None:
        """Ask whether the unreachable gateway was updated to WebUI 2026.

        Only after several failed probes in a row and not more often than
        ``GENERATION_CHECK_INTERVAL``, so a gateway that is merely restarting
        is left alone. The answer needs a user login, which the
        reauthentication asks for; nothing is changed before that.
        """
        self._probe_failures += 1
        if (
            self._generation_check is None
            or self._auth_failed
            or self._probe_failures < GENERATION_CHECK_AFTER_FAILURES
        ):
            return
        now = monotonic()
        if (
            self._generation_checked_at is not None
            and now - self._generation_checked_at < GENERATION_CHECK_INTERVAL
        ):
            return
        self._generation_checked_at = now
        if not await self._generation_check():
            return
        _LOGGER.warning(
            "OPUS gateway %s no longer answers as before, but a gateway with "
            "WebUI 2026 does; a user login is needed",
            log_eurid(self.eag_id),
        )
        self._handle_auth_failure()

    @callback
    def _async_refresh_tick(self, _now: datetime) -> None:
        if self._refresh_task is None or self._refresh_task.done():
            self._refresh_task = self._create_task(
                self._async_periodic_refresh(), "device list refresh"
            )

    async def _async_periodic_refresh(self) -> None:
        """Run the 30 min reads: gateway information, then the device list."""
        await self._async_refresh_system_info()
        await self._async_refresh_gateway_address()
        await self._async_refresh_device_list()

    async def _async_refresh_gateway_address(self) -> None:
        """Resolve host name and addresses of the gateway for display.

        A local name lookup, no gateway request. Whatever does not resolve is
        None; the sensors are told only when the result changed.
        """
        address = await async_gateway_address(self.hass, self.client.host)
        if self._unloaded or address == self.gateway_address:
            return
        self.gateway_address = address
        async_dispatcher_send(self.hass, f"{SIGNAL_GATEWAY_INFO_UPDATE}_{self.eag_id}")

    async def _async_refresh_system_info(self) -> None:
        """Read ``/system/info`` again for versions and receive statistics.

        A plain gateway read without radio traffic, once per refresh interval
        and never with the health probe. Fields the gateway leaves out keep
        their last value, except the setpoint limits (left out = none set); a
        reply for another gateway is ignored.
        """
        if not self.available:
            return
        try:
            document = await self.client.async_get("/system/info")
        except OpusAuthError:
            self._handle_auth_failure()
            return
        except OpusApiError as err:
            _LOGGER.debug("Could not refresh the OPUS gateway information: %s", err)
            return
        info = system_info(document)
        if not info:
            return
        eurid = info.get("eurid")
        if isinstance(eurid, str) and eurid.upper() != self.eag_id:
            _LOGGER.warning(
                "Ignoring the gateway information of %s: it reports another EURID",
                self.client.host,
            )
            return
        versions = self._gateway_versions()
        gateway_info = {**self.gateway_info, **info}
        # The gateway leaves a setpoint limit out when none is set (REST API
        # 4.1): a missing limit in a valid reply lifts it, unlike other fields.
        for key in GATEWAY_SETPOINT_LIMITS:
            if key not in info:
                gateway_info.pop(key, None)
        self.gateway_info = gateway_info
        self.gateway_info_read_at = dt_util.utcnow().isoformat()
        if self._gateway_versions() != versions:
            self._log_gateway_versions()
        async_dispatcher_send(self.hass, f"{SIGNAL_GATEWAY_INFO_UPDATE}_{self.eag_id}")

    async def _async_load_profiles(self) -> None:
        """Read one gateway profile per announced EEP combination.

        The profile is static gateway data (no radio telegram). A failure only
        means the EEP tables decide for these devices. Devices paired later
        take a profile read here when their EEPs match, otherwise the tables;
        a reload reads the profiles again.
        """
        samples: dict[tuple[str, ...], str] = {}
        for device in self.devices.values():
            signature = device.eep_names
            if signature and signature not in self.profiles:
                samples.setdefault(signature, device.device_id)
        try:
            async with asyncio.timeout(PROFILES_TIMEOUT):
                await self._async_read_profiles(samples)
        except TimeoutError:
            _LOGGER.warning(
                "OPUS gateway %s did not send all device profiles within %.0f s; "
                "reloading the entry reads them again",
                log_eurid(self.eag_id),
                PROFILES_TIMEOUT,
            )
        for device in self.devices.values():
            device.profile = self.profiles.get(device.eep_names)

    async def _async_read_profiles(self, samples: dict[tuple[str, ...], str]) -> None:
        """Read the profile of each of these devices, one after the other."""
        for signature, device_id in samples.items():
            profile: DeviceProfile | None = None
            try:
                profile = protocol.device_profile(
                    await self.client.async_get(
                        OpusGatewayClient.device_path(device_id, "profile")
                    )
                )
            except OpusAuthError:
                raise
            except OpusApiError as err:
                _LOGGER.debug(
                    "Could not read the OPUS profile of %s (%s): %s",
                    device_id,
                    log_text(", ".join(signature)),
                    err,
                )
            self.profiles[signature] = profile

    async def _async_refresh_device_list(self) -> None:
        """Refresh metadata and discover newly paired devices."""
        if not self.available:
            return
        requested_at = monotonic()
        try:
            document = await self.client.async_get("/devices")
        except OpusApiError as err:
            _LOGGER.debug("Could not refresh the OPUS device list: %s", err)
            return
        pauses = EventLoopPauses()
        for part in protocol.device_list_parts(document):
            if self._unloaded:
                break
            self._apply_device_list(
                part, authoritative=False, requested_at=requested_at
            )
            await pauses.async_pause_if_due()

    # ──────────────────────────────────────────────────────────────────────
    # Devices
    # ──────────────────────────────────────────────────────────────────────

    @callback
    def _apply_device_list(
        self,
        document: WireMapping,
        *,
        authoritative: bool,
        requested_at: float | None = None,
    ) -> None:
        """Apply a device list, or a part of a long one.

        ``authoritative`` lists (the start of every stream) carry the current
        state. A periodic refresh only updates metadata, because the stream
        may already have delivered newer state; ``requested_at`` is when that
        refresh was requested (finding B-5).
        """
        devices = object_items(document.get("devices"))
        for entry in devices:
            data = as_object(entry.get("device", entry))
            if data is not None:
                self._apply_device_object(
                    data, authoritative=authoritative, requested_at=requested_at
                )
        _LOGGER.debug("Applied OPUS device list with %d devices", len(devices))

    @callback
    def _apply_device_object(
        self,
        data: JsonObject,
        *,
        authoritative: bool,
        requested_at: float | None = None,
        position_origin: str = "device list",
    ) -> None:
        """Create or refresh one device from its gateway object.

        A device list requested at ``requested_at`` keeps the signal strength
        and last-seen time of a telegram received after that moment: the
        telegram is newer than the list (finding B-5).
        """
        device_id = data.get("deviceId")
        if not protocol.is_device_id(device_id):
            _LOGGER.debug("Ignoring an OPUS device without a usable ID")
            return
        if device_id.upper() == self.eag_id.upper():
            # Some firmware lists the gateway itself in /devices (often with
            # operable: false). It is already represented by the bridge device,
            # so skip it without creating a child device or an adoption notice.
            _LOGGER.debug(
                "Skipping OPUS gateway self-entry %s in device list",
                log_eurid(device_id),
            )
            self._withdraw_adoption(device_id)
            return
        deleted_at = self._deleted_devices.get(device_id)
        if (
            deleted_at is not None
            and requested_at is not None
            and requested_at < deleted_at
        ):
            # A list requested before the deletion is older than it.
            return
        existing = self.devices.get(device_id)
        if (
            existing is None
            and len(self.devices) >= MAX_DEVICES
            and not self._is_registered_device(device_id)
        ):
            self._tell_too_many()
            return
        if (
            existing is None
            and data.get("operable") is False
            and not self._is_registered_device(device_id)
        ):
            # Found by the gateway but not yet taken over in its web interface
            # (REST API 5.3, 5.4): no new device in Home Assistant. A missing
            # field keeps today's behaviour; a registered device stays.
            # It can be another gateway, whose address is its factory password.
            _LOGGER.debug(
                "Skipping OPUS device %s: not operable yet", log_eurid(device_id)
            )
            self._offer_adoption(device_id, data)
            return
        self._withdraw_adoption(device_id)
        self._unknown_devices.pop(device_id, None)
        listed = EnOceanDevice(
            device_id=device_id,
            friendly_id=protocol.device_name(data) or device_id,
            eeps=protocol.device_eeps(data),
            manufacturer=protocol.device_text(data, "manufacturer"),
            physical_device=protocol.device_text(data, "physicalDevice"),
            product_id=protocol.device_text(data, "productId"),
            software_revision=protocol.device_text(data, "softwareRevision"),
            hardware_revision=protocol.device_text(data, "hardwareRevision"),
            first_seen=protocol.device_text(data, "firstSeen"),
            last_seen=protocol.device_text(data, "lastSeen"),
            dbm=EnOceanDevice._parse_integer(data.get("dbm")),
            reman_state=protocol.reman_state(data),
            link_tables=protocol.link_tables(data),
            transmit_modes=protocol.transmit_modes(data),
            settings_read_at=protocol.configuration_read_time(data),
            reported_settings=protocol.configuration_keys(data),
        )
        was_known = existing is not None and bool(existing.eeps)
        if existing is None:
            device = listed
            device.profile = self.profiles.get(device.eep_names)
            if self._local_travel_times is not None:
                device.local_travel_times = self._local_travel_times(device_id)
        else:
            # Update in place (REST phase 02, E6/B-4): channels, the last
            # command error and update timestamps stay on the same object that
            # entities and running commands hold.
            device = existing
            telegram_at = self._telegram_metadata_at.get(device_id)
            newer_telegram = (
                requested_at is not None
                and telegram_at is not None
                and telegram_at >= requested_at
            )
            if deleted_at is not None and not newer_telegram:
                # This is the first snapshot of a re-added device, even during
                # a metadata refresh. Missing readings must start unknown.
                device.channels.clear()
                authoritative = True
            device.apply_listed_metadata(listed, keep_signal=newer_telegram)
            if device.profile is None:
                device.profile = self.profiles.get(device.eep_names)
            # A device list refreshes metadata and state, never a previous
            # rocker occurrence.
            device.clear_button_occurrence()
            if not authoritative and requested_at is not None:
                self._take_unlock_answer(device, data, requested_at)
        self._record_last_movement_times(device_id, data)
        functions = self._without_stale_settings(
            device_id,
            protocol.device_state_functions(data)
            if authoritative or existing is None
            else protocol.configuration_functions(data),
        )
        if functions:
            device.update_from_telegram({"functions": functions})
            if authoritative or existing is None:
                # The latency log measures from here, not from the device's
                # last telegram.
                device.last_update_source = "device list"
                device.last_update_received_monotonic = monotonic()
                device.last_update_dispatched_monotonic = (
                    device.last_update_received_monotonic
                )
                self._note_position_origin(device, functions, position_origin)
        self.devices[device_id] = device
        if deleted_at is not None:
            # Availability writes state immediately, including to automations.
            # Publish it only after the new readings have replaced the old ones.
            self._clear_device_deleted(device_id)
            _LOGGER.info(
                "Device %s is listed by the gateway again", log_text(device_id)
            )
        if not was_known:
            _LOGGER.info(
                "Device discovered: %s (%s) - EEPs: %s - Type: %s",
                log_text(device.friendly_id),
                log_text(device_id),
                [log_text(eep.get("eep")) for eep in device.eeps],
                device.entity_type,
            )
            async_dispatcher_send(
                self.hass, f"{SIGNAL_DEVICE_DISCOVERED}_{self.eag_id}", device
            )
        else:
            self._dispatch_state(device)

    def _tell_too_many(self) -> None:
        """Explain once why a further device does not appear."""
        if self._told_too_many:
            return
        self._told_too_many = True
        _LOGGER.warning(
            "OPUS gateway %s lists more than %d devices; the others are left out",
            log_eurid(self.eag_id),
            MAX_DEVICES,
        )
        self._show_too_many(MAX_DEVICES)

    def device_deleted_on_gateway(self, device_id: str) -> bool:
        """Return whether the gateway reported this device as deleted."""
        return device_id in self._deleted_devices

    @callback
    def _mark_device_deleted(self, data: JsonObject) -> None:
        """Make a device the gateway deleted unavailable and explain why.

        Nothing is removed: registry entries, unique IDs and entity IDs stay
        until the user deletes the device in Home Assistant. Nothing is sent
        to the gateway.
        """
        device_id = data.get("deviceId")
        if protocol.is_device_id(device_id):
            self._withdraw_adoption(device_id)
        if (
            not protocol.is_device_id(device_id)
            or (device := self.devices.get(device_id)) is None
        ):
            _LOGGER.debug("Ignoring deletion of an unknown OPUS device")
            return
        known = device_id in self._deleted_devices
        self._cancel_device_commands(device_id)
        self._deleted_devices[device_id] = monotonic()
        if known:
            # Every entity of the gateway would write its state again.
            return
        _LOGGER.warning(
            "Device %s (%s) was deleted at the gateway; its entities stay "
            "unavailable until the gateway lists it again or it is deleted "
            "in Home Assistant",
            log_text(device.friendly_id),
            log_text(device_id),
        )
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            self._deleted_issue_id(device_id),
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=ISSUE_DEVICE_DELETED,
            translation_placeholders=markdown_placeholders(
                device_name=device.friendly_id, device_id=device_id
            ),
        )
        async_dispatcher_send(self.hass, f"{SIGNAL_AVAILABILITY_UPDATE}_{self.eag_id}")

    @callback
    def async_flag_missing_device(self, device_id: str, name: str) -> None:
        """Explain a registered device the gateway did not list at this start.

        Like a reported deletion, nothing is removed and nothing is sent: a
        list without the device is no order to delete it. The notice ends when
        the gateway lists the device again or the user deletes it in Home
        Assistant.
        """
        if device_id.upper() == self.eag_id.upper():
            # Added by an earlier version: the gateway is no device of its own.
            return
        if device_id in self.devices or device_id in self._deleted_devices:
            return
        _LOGGER.warning(
            "Device %s (%s) is no longer listed by the gateway; it stays in "
            "Home Assistant until it is deleted there",
            log_text(name),
            log_text(device_id),
        )
        self._deleted_devices[device_id] = monotonic()
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            self._deleted_issue_id(device_id),
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=ISSUE_DEVICE_MISSING,
            translation_placeholders=markdown_placeholders(
                device_name=name, device_id=device_id
            ),
        )

    @callback
    def _clear_device_deleted(self, device_id: str) -> None:
        """Forget a deletion report and its notice."""
        if self._deleted_devices.pop(device_id, None) is None:
            return
        ir.async_delete_issue(self.hass, DOMAIN, self._deleted_issue_id(device_id))
        async_dispatcher_send(self.hass, f"{SIGNAL_AVAILABILITY_UPDATE}_{self.eag_id}")

    @callback
    def _show_too_many(self, most: int) -> None:
        """Tell that the gateway lists more devices than are added."""
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            self._too_many_issue_id,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=ISSUE_TOO_MANY_DEVICES,
            translation_placeholders={"most": str(most)},
        )

    @callback
    def _clear_too_many(self) -> None:
        """Remove that notice."""
        ir.async_delete_issue(self.hass, DOMAIN, self._too_many_issue_id)

    @property
    def _too_many_issue_id(self) -> str:
        return f"{ISSUE_TOO_MANY_DEVICES}_{self._config_entry_id}"

    def _deleted_issue_id(self, device_id: str) -> str:
        return deleted_issue_id(self._config_entry_id, device_id)

    def _adoption_issue_id(self, device_id: str) -> str | None:
        if self._config_entry_id is None:
            return None
        return f"{ISSUE_NEW_DEVICE}_{self._config_entry_id}_{device_id}"

    @callback
    def _offer_adoption(self, device_id: str, data: JsonObject) -> None:
        """Show a found, not yet adopted device under Repairs.

        The notice is not persistent: every device list decides again. Its fix
        flow takes the device over after a confirmation; showing it sends
        nothing to the gateway.
        """
        if (issue_id := self._adoption_issue_id(device_id)) is None or (
            issue_id not in self._offered and len(self._offered) >= MAX_OFFERED_DEVICES
        ):
            return
        self._offered.add(issue_id)
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            issue_id,
            data={
                ISSUE_DATA_CONFIG_ENTRY_ID: self._config_entry_id,
                ISSUE_DATA_DEVICE_ID: device_id,
            },
            is_fixable=True,
            severity=ir.IssueSeverity.WARNING,
            translation_key=ISSUE_NEW_DEVICE,
            translation_placeholders=markdown_placeholders(
                device_id=device_id,
                name=protocol.metadata_text(data.get("friendlyId")) or device_id,
            ),
        )

    @callback
    def _withdraw_adoption(self, device_id: str) -> None:
        """Clear the notice once the device is operable or known."""
        if (issue_id := self._adoption_issue_id(device_id)) is not None:
            self._offered.discard(issue_id)
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)

    async def async_adopt_device(self, device_id: str, friendly_id: str) -> None:
        """Take over a device the gateway found (REST API 5.4).

        One ``POST /devices/{id}`` with ``operable: true`` and the required
        ``friendlyId``, nothing else: the gateway answers an unknown field with
        code 2005. It is sent once and never repeated, whatever the outcome.
        The device object in the answer is applied like a device list; without
        one the next device list adds the device.
        """
        self._require_write_access(device_id)
        path = OpusGatewayClient.device_path(device_id)
        body = {"device": {"operable": True, "friendlyId": friendly_id}}
        answer = await self._async_radio_request(
            device_id,
            lambda: self.client.async_post(path, body),
            priority=PRIORITY_COMMAND,
            kind="device_adoption",
            before_send=lambda: self._require_write_access(device_id),
            values={"friendlyId": friendly_id},
        )
        adopted = as_object(answer.get("device"))
        if adopted is not None and adopted.get("deviceId") == device_id:
            self._apply_device_object(adopted, authoritative=False)

    def _is_registered_device(self, device_id: str) -> bool:
        """Return whether Home Assistant already has this child device."""
        return (
            self._config_entry_id is not None
            and dr.async_get(self.hass).async_get_device_by_identifier(
                (DOMAIN, f"{self.eag_id}_{device_id}"), self._config_entry_id
            )
            is not None
        )

    @callback
    def _note_position_origin(
        self, device: EnOceanDevice, functions: Sequence[WireFunction], origin: str
    ) -> None:
        """Record the origin of every position in ``functions``.

        A numeric position records its origin. ``unknown`` keeps the last
        known position (``EnOceanDevice.update_from_telegram``) and so its
        origin as well. Diagnostics only.
        """
        default = protocol.channel_from_functions(functions)
        for function in functions:
            if function.get("key") != KEY_POSITION:
                continue
            if (
                EnOceanDevice._parse_number(
                    function.get("value"), minimum=0, maximum=100
                )
                is None
            ):
                continue
            channel_id = protocol.function_channel(function, default)
            channel = (
                device.channels.get(channel_id) if channel_id is not None else None
            )
            if channel_id is None or channel is None or channel.position is None:
                continue
            self._position_origins[(device.device_id, channel_id)] = (
                origin,
                channel.position,
            )

    def position_origin(self, device_id: str, channel_id: int) -> str | None:
        """Return where a channel's current position came from (diagnostics).

        ``device list`` (a snapshot), ``reported`` (device report),
        ``assumed`` (end of a travel estimate), ``restored`` (last reported
        position after an unconfirmed command) or ``estimated``
        (acknowledged command or a foreign command telegram). None without a
        position. Never used for state, timers or queries.
        """
        device = self.devices.get(device_id)
        channel = device.channels.get(channel_id) if device is not None else None
        if channel is None or channel.position is None:
            return None
        recorded = self._position_origins.get((device_id, channel_id))
        if recorded is None or recorded[1] != channel.position:
            return "estimated"
        return recorded[0]

    @callback
    def _record_last_movement_times(self, device_id: str, data: JsonObject) -> None:
        """Keep the last run durations a device list reports (diagnostics)."""
        if durations := protocol.last_vertical_movement_times(data):
            self.last_vertical_movement_times.setdefault(device_id, {}).update(
                durations
            )

    @callback
    def async_forget_device(self, device_id: str) -> None:
        """Discard only this child's state and queued work, without gateway writes."""
        # The entities still exist until Home Assistant removes the device. Unlike
        # _clear_device_deleted, send no availability update: it would show their
        # last state again and could trigger automations.
        if self._deleted_devices.pop(device_id, None) is not None:
            ir.async_delete_issue(self.hass, DOMAIN, self._deleted_issue_id(device_id))
        self._cancel_device_commands(device_id)
        self.devices.pop(device_id, None)
        for key in list(self.last_cover_runs):
            if key[0] == device_id:
                del self.last_cover_runs[key]
        self._telegram_metadata_at.pop(device_id, None)
        self.last_vertical_movement_times.pop(device_id, None)
        if self._setting_guards.pop(device_id, None):
            self._save_setting_guards()
        self._setting_writes.pop(device_id, None)
        self._settings_reading.discard(device_id)
        for origin_key in [k for k in self._position_origins if k[0] == device_id]:
            del self._position_origins[origin_key]
        self._unreported_stops = {
            key for key in self._unreported_stops if key[0] != device_id
        }
        async_dispatcher_send(
            self.hass, f"{SIGNAL_DEVICE_REMOVED}_{self.eag_id}", device_id
        )

    def _cancel_device_commands(self, device_id: str) -> None:
        """Prevent queued commands and estimates from outliving a deletion."""
        for run_key in list(self._cover_runs):
            if run_key[0] == device_id:
                del self._cover_runs[run_key]
        for stopped_key in [key for key in self._stopped_runs if key[0] == device_id]:
            del self._stopped_runs[stopped_key]
        for did, channel_id in list(self._cover_movements):
            if did == device_id:
                self._clear_cover_movement(did, channel_id, notify=False)
        self._cancel_reconciliation_queries(device_id)
        for switch_key in list(self._switch_estimate_timeouts):
            if switch_key[0] == device_id:
                self._cancel_switch_estimate_timeout(switch_key)
        for dim_key in list(self._dim_estimate_timeouts):
            if dim_key[0] == device_id:
                self._cancel_dim_estimate_timeout(dim_key)
        for cover_key in list(self._cover_estimate_timeouts):
            if cover_key[0] == device_id:
                self._cancel_cover_estimate_timeout(cover_key)
        for key in list(self._feedback_revisions):
            if key[0] == device_id:
                self._feedback_revisions.pop(key)
        self._sent_commands.pop(device_id, None)
        # Requests already queued for this device are dropped before sending.
        self._device_generations[device_id] = (
            self._device_generations.get(device_id, 0) + 1
        )

    @callback
    def _lookup_unknown_device(self, device_id: str) -> None:
        """Fetch a device that reported before it appeared in a device list."""
        now = monotonic()
        last = self._unknown_devices.get(device_id)
        if last is not None and now - last < UNKNOWN_DEVICE_RETRY_SECONDS:
            return
        if (
            self._lookup_count
            >= UNKNOWN_DEVICE_LOOKUPS + UNKNOWN_DEVICE_LOOKUPS_WAITING
        ):
            return
        if len(self._unknown_devices) >= UNKNOWN_DEVICE_LIMIT:
            # Senders the gateway does not know (devices of neighbours) never
            # leave this table on their own: keep the most recent ones.
            del self._unknown_devices[
                min(self._unknown_devices, key=self._unknown_devices.__getitem__)
            ]
        self._unknown_devices[device_id] = now
        self._lookup_count += 1
        self._create_task(
            self._async_lookup_in_turn(device_id), "device lookup"
        ).add_done_callback(self._lookup_done)

    @callback
    def _lookup_done(self, _task: asyncio.Task[None]) -> None:
        self._lookup_count -= 1

    async def _async_lookup_in_turn(self, device_id: str) -> None:
        async with self._lookups:
            # A list may have named it while this one waited.
            if device_id not in self.devices:
                await self._async_lookup_device(device_id)

    async def _async_lookup_device(self, device_id: str) -> None:
        requested_at = monotonic()
        generation = self._device_generations.get(device_id, 0)
        try:
            document = await self.client.async_get(
                OpusGatewayClient.device_path(device_id)
            )
        except OpusApiError as err:
            _LOGGER.debug(
                "OPUS device %s is not known to the gateway: %s", device_id, err
            )
            return
        if (
            self._unloaded
            or device_id in self.devices
            or generation != self._device_generations.get(device_id, 0)
        ):
            return
        if (data := as_object(document.get("device"))) is not None:
            self._apply_device_object(
                data, authoritative=True, requested_at=requested_at
            )

    @staticmethod
    def _take_unlock_answer(
        device: EnOceanDevice, data: JsonObject, requested_at: float
    ) -> None:
        """Apply the answer stored for a handle, unless it changed since then.

        The handle asks for it at its next use, so no telegram reports a change.
        """
        if not device.has_autolock:
            return
        channel = device.get_or_create_channel(DEFAULT_CHANNEL)
        if channel.unlock_allowed_at >= requested_at:
            return
        for function in protocol.device_state_functions(data):
            if function.get("key") == KEY_UNLOCK and function.get("value") in (
                UNLOCK_ALLOWED,
                UNLOCK_NOT_ALLOWED,
            ):
                channel.set_unlock_allowed(function["value"] == UNLOCK_ALLOWED)

    @callback
    def read_unlock_answer(self, device_id: str) -> None:
        """Read which answer the gateway stores for a handle (no radio)."""
        if not self._unloaded:
            self._create_task(
                self._async_read_unlock_answer(device_id), "stored answer"
            )

    async def _async_read_unlock_answer(self, device_id: str) -> None:
        requested_at = monotonic()
        try:
            document = await self.client.async_get(
                OpusGatewayClient.device_path(device_id)
            )
        except OpusApiError as err:
            _LOGGER.debug(
                "The stored answer for OPUS device %s could not be read (%s)",
                device_id,
                type(err).__name__,
            )
            return
        device = self.devices.get(device_id)
        data = as_object(document.get("device"))
        if self._unloaded or device is None or data is None:
            return
        self._take_unlock_answer(device, data, requested_at)
        self._dispatch_state(device)

    def get_device(self, device_id: str) -> EnOceanDevice | None:
        """Get a device by ID."""
        return self.devices.get(device_id)

    def get_devices_by_type(self, entity_type: str) -> list[EnOceanDevice]:
        """Get all devices of a specific entity type."""
        return [
            device
            for device in self.devices.values()
            if device.entity_type == entity_type
        ]

    @callback
    def _dispatch_state(self, device: EnOceanDevice) -> None:
        async_dispatcher_send(
            self.hass,
            f"{SIGNAL_DEVICE_STATE_UPDATE}_{self.eag_id}_{device.device_id}",
            device,
        )

    # ──────────────────────────────────────────────────────────────────────
    # Telegrams
    # ──────────────────────────────────────────────────────────────────────

    @callback
    def _handle_telegram(self, telegram: JsonObject) -> None:
        """Apply one radio telegram.

        ``from`` telegrams are device reports. ``to`` telegrams are commands
        the gateway sent: from HomeKit, the gateway's own logic or this
        integration. Commands from elsewhere update state optimistically and
        are verified by delayed status queries; this integration's own
        commands are left to the entity, which applies its estimate after
        the acknowledgement.
        """
        received_at = monotonic()
        device_id = telegram.get("deviceId")
        direction = telegram.get("direction")
        if not protocol.is_device_id(device_id) or direction not in ("from", "to"):
            return
        if (session_end := protocol.reman_session_end(telegram)) is not None:
            self._apply_reman_session_end(device_id, session_end)
            return
        is_outbound = direction == "to"
        if is_outbound and self._command_waiters.get(device_id):
            return

        raw_functions = telegram.get("functions")
        single = as_object(raw_functions)
        known = self.devices.get(device_id)
        several = known is not None and known.channel_count > 1
        functions: list[WireFunction] = [
            function
            for function in ([single] if single else object_items(raw_functions))
            if isinstance(function.get("key"), str)
            and (
                function.get("value") is not None
                # Without a readable channel nothing tells which output is meant.
                or (function["key"] == KEY_CHANNEL and several)
            )
        ]
        if is_outbound:
            if known is not None and any(
                function.get("key") == KEY_QUERY for function in functions
            ):
                # Whoever asked: the answer is no arrival time.
                queried = protocol.channel_from_functions(functions)
                if queried is not None:
                    self._mark_cover_runs_queried(device_id, queried)
            functions = protocol.outbound_state_functions(functions)
            if not protocol.has_target_state(functions):
                return
            if self._is_own_echo(device_id, functions, received_at):
                return
        if not functions:
            return

        device = self.devices.get(device_id)
        if device is None:
            self._lookup_unknown_device(device_id)
            return

        if not is_outbound:
            self._record_confirmed_feedback(device_id, functions)
        applied = functions
        if is_outbound:
            self._start_cover_runs(device, functions, received_at)
            estimated = self._start_cover_commands(device, functions)
            default = protocol.channel_from_functions(functions)
            applied = [
                function
                for function in functions
                if not (
                    function.get("key") == KEY_POSITION
                    and protocol.function_channel(function, default) in estimated
                )
                # The drive mode only shapes the run estimates above.
                and function.get("key") != KEY_REPOSITIONING
                # A command target of "unknown" is no report of the device.
                and not (
                    function.get("key") in (KEY_POSITION, KEY_ANGLE)
                    and function.get("value") == VALUE_UNKNOWN
                )
                and not _is_timed_parameter(function)
            ]
        update: dict[str, object] = {"functions": applied}
        if not is_outbound:
            # Only a received telegram tells when the device was last heard
            # and how strong it was; sent telegrams report dbm 0.
            update["timestamp"] = telegram.get("timestamp")
            update["telegramInfo"] = telegram.get("telegramInfo")
            self._telegram_metadata_at[device_id] = received_at
        device.update_from_telegram(update, outbound=is_outbound)
        # A foreign command is applied optimistically; a device report is
        # feedback (diagnostics only).
        self._note_position_origin(
            device, applied, "estimated" if is_outbound else "reported"
        )
        if not is_outbound and protocol.has_operational_state(functions):
            device.last_command_error = None

        source = "telegram/to" if is_outbound else "telegram/from"
        self._mark_and_log_dispatch(device, source, received_at, telegram)
        self._dispatch_state(device)
        # Event entities consume button fields synchronously during the
        # dispatch above. Clear them so later dispatches cannot replay them.
        device.clear_button_occurrence()

        if is_outbound:
            for channel_id, fields in protocol.command_fields_by_channel(
                functions, device
            ).items():
                self._schedule_reconciliation_queries(
                    device_id, channel_id, fields=fields
                )

    def _apply_reman_session_end(
        self, device_id: str, session_end: protocol.RemanSessionEnd
    ) -> None:
        """Record how a remote management session with a device ended.

        The gateway reports the end once per session. It tells how a settings
        read or write over the radio ended, for example one whose HTTP answer
        was unclear; it is no state of the device, so channels, signal and
        last-seen time stay as they are and nothing is sent again. A device
        this integration does not know is not looked up for it.
        """
        device = self.devices.get(device_id)
        if device is None:
            return
        outcome = session_end.result or "unknown"
        self._journal(device_id, "reman_session", outcome=outcome, dbm=session_end.dbm)
        _LOGGER.debug(
            "OPUS remote management session for %s ended: %s (dbm %s)",
            device_id,
            outcome,
            session_end.dbm,
        )
        if session_end.result is None:
            # An unknown status says nothing; the known result stays.
            return
        device.reman_session = RemanSession(
            result=session_end.result,
            dbm=session_end.dbm,
            ended_at=dt_util.utcnow(),
        )
        self._dispatch_state(device)

    def _record_sent_command(
        self,
        device_id: str,
        functions: Sequence[WireFunction],
        now: float,
    ) -> None:
        """Remember an outbound target command briefly to ignore its echo."""
        signature = protocol.command_signature(functions)
        if not signature:
            return
        sent = [
            entry for entry in self._sent_commands.get(device_id, []) if entry[0] > now
        ]
        sent.append((now + OWN_COMMAND_ECHO_SECONDS, signature))
        self._sent_commands[device_id] = sent

    def _is_own_echo(
        self, device_id: str, functions: Sequence[WireFunction], now: float
    ) -> bool:
        """Consume a recent own command whose echo these functions are."""
        sent = [
            entry for entry in self._sent_commands.get(device_id, []) if entry[0] > now
        ]
        signature = protocol.command_signature(functions)
        match = next((entry for entry in sent if entry[1] == signature), None)
        if match is not None:
            sent.remove(match)
        if sent:
            self._sent_commands[device_id] = sent
        else:
            self._sent_commands.pop(device_id, None)
        return match is not None

    def _mark_and_log_dispatch(
        self,
        device: EnOceanDevice,
        source: str,
        received_at: float,
        telegram: WireMapping,
    ) -> None:
        """Stamp a device update and log the gateway-to-HA latency."""
        device.last_update_source = source
        device.last_update_received_monotonic = received_at
        device.last_update_dispatched_monotonic = monotonic()
        if not _LOGGER.isEnabledFor(logging.DEBUG):
            return
        sent_at = protocol.telegram_timestamp(telegram.get("timestamp"))
        _LOGGER.debug(
            "OPUS %s %s (%s): %s gateway_to_ha_ms=%s",
            source,
            device.friendly_id,
            device.device_id,
            telegram.get("functions"),
            "unknown" if sent_at is None else f"{(time() - sent_at) * 1000:.0f}",
        )

    # ──────────────────────────────────────────────────────────────────────
    # Cover travel estimates
    # ──────────────────────────────────────────────────────────────────────

    def _clear_cover_movement(
        self, device_id: str, channel_id: int, *, notify: bool = True
    ) -> None:
        movement = self._cover_movements.pop((device_id, channel_id), None)
        if movement is None:
            return
        if movement.cancel is not None:
            movement.cancel()
        if (device := self.get_device(device_id)) is not None:
            device.get_or_create_channel(channel_id).movement = None
            if notify:
                self._dispatch_state(device)

    def _stop_cover_movement(self, device_id: str, channel_id: int) -> None:
        """End a movement at its estimated position until the blind reports.

        The last reported position is where the run started. Showing it again
        would, for example, report a blind stopped on its way up as closed.
        """
        self._unreported_stops.add((device_id, channel_id))
        movement = self._cover_movements.get((device_id, channel_id))
        device = self.get_device(device_id)
        if movement is None or device is None:
            return
        position = movement.position_at(monotonic())
        self._clear_cover_movement(device_id, channel_id, notify=False)
        if position is not None:
            channel = device.get_or_create_channel(channel_id)
            device.set_cover_estimate(channel, round(position))
            channel.state_revision += 1
            # Without an acknowledged command nothing else ends the estimate.
            if (device_id, channel_id) not in self._cover_estimate_timeouts:
                self._schedule_cover_estimate_timeout((device_id, channel_id))
        self._dispatch_state(device)

    def _prepare_stop(self, device_id: str, channel_id: int) -> None:
        """Show a blind as stopped before the gateway has taken the stop.

        ``_stop_failed`` brings back what this ends, ``_stop_accepted`` does not.
        """
        key = (device_id, channel_id)
        run = self._stopped_runs.setdefault(key, _StoppedRun())
        run.movement = self._cover_movements.get(key) or run.movement
        run.fields |= self._pending_reconciliation_fields.get(key, frozenset())
        self._stop_cover_movement(device_id, channel_id)
        self._cancel_reconciliation_queries(device_id, channel_id)

    def _stop_accepted(self, device_id: str, channel_id: int) -> None:
        """Forget what a stop ended: the gateway took it."""
        self._stopped_runs.pop((device_id, channel_id), None)

    def _stop_failed(self, device_id: str, channel_id: int) -> None:
        """Watch the run again that a failed stop may not have ended.

        The blind can go on to its target. Without the checks a lost report
        would leave it where it was at the stop.
        """
        run = self._stopped_runs.pop((device_id, channel_id), None)
        device = self.get_device(device_id)
        if run is None or device is None or not self.available:
            return
        if (stopped := run.movement) is not None and stopped.accepted:
            movement = self._start_cover_movement(
                device, channel_id, stopped.target, stopped.via
            )
            if movement is not None:
                run.fields |= {KEY_POSITION}
        if run.fields:
            self._schedule_reconciliation_queries(
                device_id, channel_id, fields=set(run.fields)
            )

    def _start_cover_movement(
        self,
        device: EnOceanDevice,
        channel_id: int,
        target: int,
        via: int | None = None,
    ) -> CoverMovement | None:
        # Not created here: the entity's estimate of a blind without a travel
        # time only applies while the channel is the one it saw before.
        known = device.channels.get(channel_id)
        key = (device.device_id, channel_id)
        self._stopped_runs.pop(key, None)
        previous = self._cover_movements.get(key)
        if previous is not None and previous.target == target and previous.via == via:
            # An outbound echo must not extend the same movement's deadline.
            # A repeated local request must also suppress the entity's target
            # assignment after its acknowledgement, like the first request.
            device.get_or_create_channel(channel_id).state_revision += 1
            return previous
        current: float | None = known.position if known is not None else None
        now = monotonic()
        if previous is not None:
            current = previous.position_at(now)
        self._clear_cover_movement(device.device_id, channel_id, notify=False)
        full_time = device.travel_time(channel_id)
        if full_time is None:
            return None
        channel = device.get_or_create_channel(channel_id)
        if via is not None:
            # Reference run: first to the end position ``via``, then back.
            first_leg = (
                full_time if current is None else abs(via - current) / 100 * full_time
            )
            travel = first_leg + abs(target - via) / 100 * full_time
        else:
            travel = (
                full_time
                if current is None
                else abs(target - current) / 100 * full_time
            )
        if travel == 0:
            self._dispatch_state(device)
            return None
        # A replacement must stop old status queries before waiting for its
        # acknowledgement. Keep other unconfirmed fields (e.g. tilt).
        pending = self._pending_reconciliation_fields.get(key, set())
        self._cancel_reconciliation_queries(device.device_id, channel_id)
        if pending:
            self._pending_reconciliation_fields[key] = pending
            self._pending_reconciliation_queries[key] = []
        first_target = target if via is None else via
        channel.movement = (
            "closing"
            if (first_target > 50 if current is None else first_target > current)
            else "opening"
        )
        # Prevent an entity awaiting its acknowledgement from replacing the
        # last reported position with the target while the cover travels.
        channel.state_revision += 1
        movement = CoverMovement(current, target, now, travel, via=via)
        self._cover_movements[key] = movement

        @callback
        def finished(_now: datetime) -> None:
            self._finish_cover_movement(device.device_id, channel_id, movement)

        movement.cancel = async_call_later(self.hass, travel + movement.grace, finished)
        self._dispatch_state(device)
        return movement

    def _finish_cover_movement(
        self, device_id: str, channel_id: int, movement: CoverMovement
    ) -> None:
        if self._cover_movements.get((device_id, channel_id)) is not movement:
            return
        movement.elapsed = True
        # Very short travel can end before the acknowledgement arrives. Keep
        # the estimate cancellable and never assume an unaccepted target.
        if not movement.accepted:
            return
        device = self.get_device(device_id)
        self._clear_cover_movement(device_id, channel_id, notify=False)
        if device is not None:
            channel = device.get_or_create_channel(channel_id)
            # Assumed, not physical feedback.
            device.set_cover_estimate(channel, movement.target)
            channel.state_revision += 1
            self._position_origins[(device_id, channel_id)] = (
                "assumed",
                movement.target,
            )
            self._dispatch_state(device)

    def _start_cover_commands(
        self,
        device: EnOceanDevice | None,
        functions: Sequence[WireFunction],
        *,
        only_new: bool = False,
    ) -> dict[int, CoverMovement]:
        started: dict[int, CoverMovement] = {}
        if device is None or device.entity_type != "cover":
            return started
        default = protocol.channel_from_functions(functions)
        repositioning = next(
            (
                function.get("value")
                for function in functions
                if function.get("key") == KEY_REPOSITIONING
            ),
            None,
        )
        via = REFERENCE_RUN_ENDS.get(
            repositioning if isinstance(repositioning, str) else ""
        )
        for function in functions:
            channel_id = protocol.function_channel(function, default)
            if channel_id is None:
                continue
            if function.get("key") == KEY_STOP and function.get("value") == "true":
                if only_new:
                    self._prepare_stop(device.device_id, channel_id)
                else:
                    self._stop_cover_movement(device.device_id, channel_id)
                    self._cancel_reconciliation_queries(device.device_id, channel_id)
            elif function.get("key") == KEY_POSITION:
                target = EnOceanDevice._parse_integer(
                    function.get("value"), minimum=0, maximum=100
                )
                if target is not None:
                    existing = self._cover_movements.get((device.device_id, channel_id))
                    movement = self._start_cover_movement(
                        device, channel_id, target, via
                    )
                    if movement is not None and (
                        not only_new or movement is not existing
                    ):
                        started[channel_id] = movement
        return started

    # ──────────────────────────────────────────────────────────────────────
    # Feedback and delayed status checks
    # ──────────────────────────────────────────────────────────────────────

    def _record_confirmed_feedback(
        self, device_id: str, functions: Sequence[WireFunction]
    ) -> bool:
        """Confirm only reported fields on their own channel."""
        self._finish_cover_runs(device_id, functions)
        confirmed = protocol.confirmed_fields_by_channel(functions)
        for channel_id, fields in confirmed.items():
            if KEY_POSITION in fields:
                self._unreported_stops.discard((device_id, channel_id))
                self._stopped_runs.pop((device_id, channel_id), None)
                self._clear_cover_movement(device_id, channel_id, notify=False)
                self._cancel_cover_estimate_timeout((device_id, channel_id))
            for field in fields:
                key = (device_id, channel_id, field)
                self._feedback_revisions[key] = self._feedback_revisions.get(key, 0) + 1
            pending_key = (device_id, channel_id)
            if KEY_SWITCH in fields:
                self._cancel_switch_estimate_timeout(pending_key)
            if KEY_DIMMER in fields:
                self._cancel_dim_estimate_timeout(pending_key)
            expected = self._pending_reconciliation_fields.get(pending_key)
            if expected is not None:
                if awaited := sorted(expected & fields):
                    # The device reported what a command of ours was waiting
                    # for: the only evidence beyond the gateway's acknowledgement.
                    self._journal(
                        device_id,
                        "feedback",
                        channel=channel_id,
                        outcome="confirmed",
                        fields=awaited,
                    )
                    _LOGGER.debug(
                        "OPUS device %s channel %s reported %s",
                        device_id,
                        channel_id,
                        awaited,
                    )
                expected.difference_update(fields)
            if not expected:
                self._cancel_reconciliation_queries(device_id, channel_id)
        return bool(confirmed)

    # ──────────────────────────────────────────────────────────────────────
    # Cover run times
    # ──────────────────────────────────────────────────────────────────────

    def _start_cover_runs(
        self,
        device: EnOceanDevice | None,
        functions: Sequence[WireFunction],
        started_at: float,
    ) -> None:
        """Start timing every cover position command in ``functions``.

        A stop ends the timing without a result; a new target replaces it. A
        command to the position already shown is no run: the next report, even
        an unchanged one, would finish it at once with a wrong time. That also
        drops the timing of a blind sent back to its last position on the way:
        its start is not known, and neither is it between a stop and the next
        report. A reference run is timed if it leaves the position on its way.
        """
        if device is None or device.entity_type != "cover":
            return
        default = protocol.channel_from_functions(functions)
        repositioning = next(
            (
                value
                for function in functions
                if function.get("key") == KEY_REPOSITIONING
                and isinstance(value := function.get("value"), str)
            ),
            None,
        )
        for function in functions:
            channel_id = protocol.function_channel(function, default)
            if channel_id is None:
                continue
            key = (device.device_id, channel_id)
            if function.get("key") == KEY_STOP:
                self._cover_runs.pop(key, None)
            elif (
                function.get("key") == KEY_POSITION
                and (
                    target := EnOceanDevice._parse_integer(
                        function.get("value"), minimum=0, maximum=100
                    )
                )
                is not None
            ):
                channel = device.channels.get(channel_id)
                start = channel.position if channel is not None else None
                via = REFERENCE_RUN_ENDS.get(repositioning or "", target)
                if (
                    start is not None
                    and all(
                        abs(end - target) <= COVER_RUN_TARGET_TOLERANCE
                        for end in (start, via)
                    )
                ) or key in self._unreported_stops:
                    self._cover_runs.pop(key, None)
                    continue
                self._cover_runs[key] = CoverRun(
                    start,
                    target,
                    repositioning,
                    started_at,
                )

    def _mark_cover_runs_queried(self, device_id: str, channel_id: int) -> None:
        """Mark a timed run as queried: the answer is no arrival time."""
        if (run := self._cover_runs.get((device_id, channel_id))) is not None:
            run.queried = True

    def _finish_cover_runs(
        self, device_id: str, functions: Sequence[WireFunction]
    ) -> None:
        """Finish timed runs with a reported position at their target."""
        if not self._cover_runs:
            return
        now = monotonic()
        default = protocol.channel_from_functions(functions)
        for function in functions:
            if function.get("key") != KEY_POSITION:
                continue
            channel_id = protocol.function_channel(function, default)
            position = EnOceanDevice._parse_integer(
                function.get("value"), minimum=0, maximum=100
            )
            if channel_id is None or position is None:
                continue
            key = (device_id, channel_id)
            run = self._cover_runs.get(key)
            if run is None:
                continue
            seconds = now - run.started_at
            if seconds > COVER_RUN_TIMEOUT_SECONDS:
                del self._cover_runs[key]
                continue
            if abs(position - run.target) > COVER_RUN_TARGET_TOLERANCE:
                continue  # an intermediate report, e.g. at a reference end
            del self._cover_runs[key]
            if run.queried:
                _LOGGER.debug(
                    "OPUS cover %s channel %s reached %s %% after a status "
                    "query; no run time recorded",
                    device_id,
                    key[1],
                    position,
                )
                continue
            run.seconds = round(seconds, 2)
            run.finished_at = dt_util.utcnow().isoformat()
            self.last_cover_runs[key] = run
            _LOGGER.info(
                "OPUS cover %s channel %s: %s run from %s %% to %s %% took %.1f s",
                log_text(device_id),
                key[1],
                run.direction,
                "?" if run.start_position is None else run.start_position,
                position,
                run.seconds,
            )

    def _cancel_reconciliation_queries(
        self, device_id: str, channel_id: int | None = None
    ) -> None:
        """Cancel delayed status queries for one device or channel."""
        keys = [
            key
            for key in self._pending_reconciliation_queries
            if key[0] == device_id and (channel_id is None or key[1] == channel_id)
        ]
        for key in keys:
            self._pending_reconciliation_fields.pop(key, None)
            for cancel in self._pending_reconciliation_queries.pop(key, []):
                cancel()
        # A check already waiting in the queue is superseded as well; it is
        # dropped before sending unless a later timer wants it again.
        self._reconcile_needed.difference_update(
            {
                key
                for key in self._reconcile_needed
                if key[0] == device_id and (channel_id is None or key[1] == channel_id)
            }
        )

    def _cancel_switch_estimate_timeout(self, key: tuple[str, int]) -> None:
        if (cancel := self._switch_estimate_timeouts.pop(key, None)) is not None:
            cancel()

    def _expire_reconciliation_field(self, key: tuple[str, int], field: str) -> None:
        # A check waiting for the radio still needs this field. Otherwise
        # unrelated feedback (e.g. tilt instead of position) can cancel it.
        if key in self._reconcile_needed:
            return
        if expected := self._pending_reconciliation_fields.get(key):
            expected.discard(field)
            if not expected:
                self._cancel_reconciliation_queries(*key)

    def _clear_switch_estimate(self, key: tuple[str, int], *, notify: bool) -> None:
        self._cancel_switch_estimate_timeout(key)
        self._expire_reconciliation_field(key, KEY_SWITCH)
        device_id, channel_id = key
        device = self.get_device(device_id)
        if device is not None and device.expire_switch_estimate(channel_id) and notify:
            _LOGGER.warning(
                "OPUS device %s channel %s did not confirm its switch state",
                log_text(device_id),
                channel_id,
            )
            self._dispatch_state(device)

    def _schedule_switch_estimate_timeout(self, key: tuple[str, int]) -> None:
        self._cancel_switch_estimate_timeout(key)

        @callback
        def expire(_now: datetime) -> None:
            if self._switch_estimate_timeouts.get(key) is cancel:
                self._clear_switch_estimate(key, notify=True)

        cancel = async_call_later(self.hass, SWITCH_ESTIMATE_TIMEOUT, expire)
        self._switch_estimate_timeouts[key] = cancel

    def _cancel_dim_estimate_timeout(self, key: tuple[str, int]) -> None:
        if (cancel := self._dim_estimate_timeouts.pop(key, None)) is not None:
            cancel()

    def _clear_dim_estimate(self, key: tuple[str, int], *, notify: bool) -> None:
        self._cancel_dim_estimate_timeout(key)
        self._expire_reconciliation_field(key, KEY_DIMMER)
        device_id, channel_id = key
        device = self.get_device(device_id)
        if device is not None and device.expire_dim_estimate(channel_id) and notify:
            _LOGGER.warning(
                "OPUS device %s channel %s did not confirm its dimmer state",
                log_text(device_id),
                channel_id,
            )
            self._dispatch_state(device)

    def _schedule_dim_estimate_timeout(self, key: tuple[str, int]) -> None:
        self._cancel_dim_estimate_timeout(key)

        @callback
        def expire(_now: datetime) -> None:
            if self._dim_estimate_timeouts.get(key) is cancel:
                self._clear_dim_estimate(key, notify=True)

        cancel = async_call_later(self.hass, DIM_ESTIMATE_TIMEOUT, expire)
        self._dim_estimate_timeouts[key] = cancel

    def _cancel_cover_estimate_timeout(self, key: tuple[str, int]) -> None:
        if (cancel := self._cover_estimate_timeouts.pop(key, None)) is not None:
            cancel()

    def _clear_cover_estimate(self, key: tuple[str, int], *, notify: bool) -> None:
        """Show the last reported position again; nothing is sent."""
        self._cancel_cover_estimate_timeout(key)
        self._expire_reconciliation_field(key, KEY_POSITION)
        device_id, channel_id = key
        device = self.get_device(device_id)
        if device is None or not device.expire_cover_estimate(channel_id):
            return
        position = device.channels[channel_id].position
        if position is not None:
            self._position_origins[key] = ("restored", position)
        if notify:
            _LOGGER.warning(
                "OPUS device %s channel %s did not confirm its position",
                log_text(device_id),
                channel_id,
            )
            self._dispatch_state(device)

    def _schedule_cover_estimate_timeout(self, key: tuple[str, int]) -> None:
        self._cancel_cover_estimate_timeout(key)
        delay = COVER_ESTIMATE_TIMEOUT_UNKNOWN_TRAVEL
        if (movement := self._cover_movements.get(key)) is not None:
            remaining = max(0.0, movement.ends_at - monotonic())
            delay = remaining + COVER_ESTIMATE_TIMEOUT

        @callback
        def expire(_now: datetime) -> None:
            if self._cover_estimate_timeouts.get(key) is cancel:
                self._clear_cover_estimate(key, notify=True)

        cancel = async_call_later(self.hass, delay, expire)
        self._cover_estimate_timeouts[key] = cancel

    def _schedule_reconciliation_queries(
        self, device_id: str, channel_id: int, *, fields: set[str] | None = None
    ) -> None:
        """Schedule delayed status checks after an optimistic state update."""
        key = (device_id, channel_id)
        # Position and tilt commands can overlap. A later command must not
        # discard an earlier field whose final reading is still unknown.
        expected = self._pending_reconciliation_fields.get(key, set()).union(
            fields or ()
        )
        self._cancel_reconciliation_queries(device_id, channel_id)
        self._pending_reconciliation_queries[key] = []
        if expected:
            self._pending_reconciliation_fields[key] = expected

        delays: tuple[float, ...] = OUTBOUND_STATE_RECONCILIATION_DELAYS
        if KEY_POSITION in expected and (movement := self._cover_movements.get(key)):
            remaining = max(0.0, movement.ends_at - monotonic())
            delays = tuple(remaining + delay for delay in COVER_RECONCILIATION_DELAYS)
        for delay in delays:

            @callback
            def query_callback(
                _now: datetime,
                did: str = device_id,
                channel: int = channel_id,
                seconds: float = delay,
            ) -> None:
                _LOGGER.debug(
                    "Querying OPUS status for %s channel %s %.0fs after command",
                    did,
                    channel,
                    seconds,
                )
                if not self.available:
                    return
                self._reconcile_needed.add((did, channel))
                if (did, channel) in self._reconciling:
                    # Coalesce: one queued background query per channel.
                    return
                self._create_task(
                    self._async_reconcile_status(did, channel), "status check"
                )

            self._pending_reconciliation_queries[key].append(
                async_call_later(self.hass, delay, query_callback)
            )
        if fields is not None and KEY_SWITCH in fields:
            self._schedule_switch_estimate_timeout(key)
        if fields is not None and KEY_DIMMER in fields:
            self._schedule_dim_estimate_timeout(key)
        if fields is not None and KEY_POSITION in fields:
            self._schedule_cover_estimate_timeout(key)

    async def _async_reconcile_status(self, device_id: str, channel_id: int) -> None:
        if self.get_device(device_id) is None:
            return
        key = (device_id, channel_id)
        self._reconciling.add(key)

        def still_needed() -> bool:
            # Evaluated once, immediately before sending. Consuming the flag
            # lets a timer firing during the in-flight query start a new one.
            if key not in self._reconcile_needed:
                return False
            self._reconcile_needed.discard(key)
            return True

        try:
            await self.async_query_device_status(
                device_id, channel_id, background=True, still_needed=still_needed
            )
        except HomeAssistantError as err:
            if (err.translation_placeholders or {}).get("reason") == SUPERSEDED:
                _LOGGER.debug(
                    "Dropped superseded OPUS status check for %s channel %s",
                    device_id,
                    channel_id,
                )
            else:
                _LOGGER.debug("Could not reconcile OPUS state for %s", device_id)
                self._forget_expired_reconciliation_fields(key)
        finally:
            self._reconciling.discard(key)
            if key in self._reconcile_needed and self.available:
                # A timer fired while this check was in flight and found the
                # channel busy: its check is sent now instead of being lost.
                self._create_task(
                    self._async_reconcile_status(device_id, channel_id),
                    "status check",
                )

    def _forget_expired_reconciliation_fields(self, key: tuple[str, int]) -> None:
        """Stop waiting for feedback whose estimate expired behind a failed check.

        An expiry leaves its field pending while a check waits for the radio.
        When that check fails, no answer will follow: later, unrelated reports
        must not be recorded as the feedback of the expired command.
        """
        if key not in self._switch_estimate_timeouts:
            self._expire_reconciliation_field(key, KEY_SWITCH)
        if key not in self._dim_estimate_timeouts:
            self._expire_reconciliation_field(key, KEY_DIMMER)
        if key not in self._cover_estimate_timeouts:
            self._expire_reconciliation_field(key, KEY_POSITION)

    # ──────────────────────────────────────────────────────────────────────
    # Requests
    # ──────────────────────────────────────────────────────────────────────

    def _request_error(self, err: OpusApiError, device_id: str) -> HomeAssistantError:
        """Translate a transport failure for one request."""
        if isinstance(err, OpusAuthError):
            self._handle_auth_failure()
            return request_error(
                "request_rejected", device_id, self.mask_gateway_identifiers(str(err))
            )
        if isinstance(err, OpusTimeoutError):
            return request_error("request_timeout", device_id)
        if isinstance(err, OpusConnectionError):
            return request_error("gateway_unavailable", device_id)
        key = "request_rejected"
        if isinstance(err, OpusResponseError):
            reason = err.reason
            if err.gateway_code is not None:
                key = GATEWAY_ERROR_KEYS.get(err.gateway_code, key)
        else:
            reason = str(err)
        # The reason is shown in the UI and kept as the device's last command
        # error (diagnostics): the gateway text may name the gateway.
        return request_error(key, device_id, self.mask_gateway_identifiers(reason))

    def _check_request_valid(self, device_id: str, generation: tuple[int, int]) -> None:
        outage, device_generation = generation
        if self._unloaded or device_generation != self._device_generations.get(
            device_id, 0
        ):
            raise request_error("request_cancelled", device_id)
        if not self.available or outage != self._outage_generation:
            raise request_error("gateway_unavailable", device_id)

    def _request_generation(self, device_id: str) -> tuple[int, int]:
        """Identify the device and connection state a request was queued for."""
        return (self._outage_generation, self._device_generations.get(device_id, 0))

    def radio_journal(self) -> list[dict[str, object]]:
        """Return the recorded radio requests, oldest first (diagnostics).

        A copy of memory: reading it sends nothing.
        """
        return [dict(entry) for entry in self._radio_journal]

    def _journal(
        self, device_id: str, kind: str, **fields: object
    ) -> dict[str, object]:
        self._radio_journal_seq += 1
        entry: dict[str, object] = {
            "seq": self._radio_journal_seq,
            "at": dt_util.utcnow().isoformat(),
            "device_id": device_id,
            "request": kind,
            **fields,
        }
        self._radio_journal.append(entry)
        return entry

    def mask_gateway_identifiers(self, text: str) -> str:
        """Hide this gateway's EURID and serial number in a text."""
        return mask_gateway_identifiers(
            text, self.eag_id, self.gateway_info.get("serialNumber")
        )

    def _journal_radio_request(
        self,
        device_id: str,
        kind: str,
        priority: int,
        values: Mapping[str, object] | None,
        *,
        waited: float,
        started: float,
        result: JsonObject | None = None,
        error: BaseException | None = None,
    ) -> None:
        """Record how one request that reached the radio slot ended.

        The gateway's answer is not the device's state: ``ok`` only says that
        the gateway accepted the request, ``deferred`` that it stored it for a
        sleeping device. Gateway texts are untrusted data and kept short.
        """
        http_status: int | None = None
        gateway_status: int | None = None
        message: str | None = None
        if error is None:
            outcome = "ok"
            try:
                gateway_status = response_status(result) if result else None
            except ValueError:
                gateway_status = None
            if gateway_status in (SOFT_SMART_ACK_STATUS, TARGET_STATE_STATUS):
                outcome = "deferred"
        elif isinstance(error, asyncio.CancelledError):
            outcome = "cancelled"
        elif isinstance(error, OpusAuthError):
            outcome = "auth_rejected"
        elif isinstance(error, OpusTimeoutError):
            outcome = "timeout"
        elif isinstance(error, OpusConnectionError):
            outcome = "connection_error"
        elif isinstance(error, OpusResponseError):
            outcome = "rejected"
            http_status = error.http_status
            gateway_status = error.gateway_status
            message = self.mask_gateway_identifiers(error.reason)[:JOURNAL_TEXT_LENGTH]
        else:
            outcome = "error"
        if message is None and error is not None:
            message = (
                self.mask_gateway_identifiers(str(error))[:JOURNAL_TEXT_LENGTH] or None
            )
        duration_ms = round((monotonic() - started) * 1000, 1)
        waited_ms = round(waited * 1000, 1)
        priority_name = _PRIORITY_NAMES.get(priority, str(priority))
        entry = self._journal(
            device_id,
            kind,
            priority=priority_name,
            outcome=outcome,
            http_status=http_status,
            gateway_status=gateway_status,
            message=message,
            duration_ms=duration_ms,
            waited_ms=waited_ms,
        )
        if values:
            entry["values"] = dict(values)
        _LOGGER.debug(
            "OPUS radio request: device=%s request=%s priority=%s outcome=%s "
            "http_status=%s gateway_status=%s duration_ms=%s waited_ms=%s "
            "values=%s message=%r",
            device_id,
            kind,
            priority_name,
            outcome,
            http_status,
            gateway_status,
            duration_ms,
            waited_ms,
            dict(values) if values else None,
            message,
        )

    async def _async_radio_request(
        self,
        device_id: str,
        request: Callable[[], Coroutine[object, object, JsonObject]],
        *,
        priority: int,
        kind: str,
        values: Mapping[str, object] | None = None,
        before_send: Callable[[], None] | None = None,
        expires: bool = False,
        urgency: int = 0,
        move: BlindMove = BlindMove.NONE,
        sent_late: Callable[[], bool] = lambda: False,
    ) -> JsonObject:
        """Run one radio request while owning the single in-flight slot.

        ``kind`` and ``values`` (what is sent, key and value) are recorded in the
        diagnostics journal and the debug log; ``kind`` also tells a command from
        everything else. ``expires`` drops a command that waited too long behind
        something else than other commands. ``urgency`` lets it overtake others of
        the same priority, except earlier ones for the same device. ``move`` lets a
        blind that opens go before those that move elsewhere. ``sent_late`` tells
        before the sending whether it must go out although it waited too long.
        """
        generation = self._request_generation(device_id)
        self._check_request_valid(device_id, generation)
        if expires and self._waiting_commands >= MAX_WAITING_COMMANDS:
            raise request_error("gateway_busy", device_id)
        others = self._seconds_of_others()
        queued_at = monotonic()
        self._waiting_commands += expires
        try:
            await self._radio_queue.acquire(
                priority, urgency=urgency, device_id=device_id, move=move
            )
        finally:
            self._waiting_commands -= expires
        try:
            waited = monotonic() - queued_at
            if waited > 1.0:
                _LOGGER.debug(
                    "OPUS request for %s waited %.2fs in the queue "
                    "(priority %d, %d still queued)",
                    device_id,
                    waited,
                    priority,
                    self._radio_queue.queue_depth,
                )
            self._check_request_valid(device_id, generation)
            if (
                expires
                and self._seconds_of_others() - others > COMMAND_MAX_QUEUE_SECONDS
                and not sent_late()
            ):
                raise request_error("command_expired", device_id)
            if before_send is not None:
                before_send()
            if kind != "command":
                self._other_radio_since = monotonic()
            started = monotonic()
            try:
                result = await request()
            except OpusApiError as err:
                self._journal_radio_request(
                    device_id,
                    kind,
                    priority,
                    values,
                    waited=waited,
                    started=started,
                    error=err,
                )
                raise self._request_error(err, device_id) from err
            except asyncio.CancelledError as err:
                # The request may have reached the gateway: recorded, not undone.
                self._journal_radio_request(
                    device_id,
                    kind,
                    priority,
                    values,
                    waited=waited,
                    started=started,
                    error=err,
                )
                raise
            self._journal_radio_request(
                device_id,
                kind,
                priority,
                values,
                waited=waited,
                started=started,
                result=result,
            )
            # The gateway answered: only unload or a removed device make the
            # result meaningless. An outage declared meanwhile does not undo
            # an accepted request.
            if self._unloaded or generation[1] != self._device_generations.get(
                device_id, 0
            ):
                raise request_error("request_cancelled", device_id)
            return result
        finally:
            # Only whoever holds the slot sets it.
            self._other_radio_seconds = self._seconds_of_others()
            self._other_radio_since = None
            self._radio_queue.release()

    def _seconds_of_others(self) -> float:
        """Return how long the slot was held by anything but commands so far."""
        if self._other_radio_since is None:
            return self._other_radio_seconds
        return self._other_radio_seconds + monotonic() - self._other_radio_since

    async def async_send_command(
        self,
        device_id: str,
        functions: Sequence[WireFunction],
        *,
        background: bool = False,
        still_needed: Callable[[], bool] | None = None,
        on_sending: Callable[[], None] | None = None,
    ) -> CommandDelivery:
        """Send state functions to a device and wait for the acknowledgement.

        ``background`` marks delayed reconciliation queries, which are only
        sent when no user command or interactive query is waiting.
        ``still_needed`` is checked right before sending; a superseded request
        is dropped without being sent. ``on_sending`` is called when it goes out.
        A command given by hand that waited too long behind a long request is
        dropped. One of an automation and a stop are sent late rather than never,
        unless a newer command for the same output waits by then: that one is sent
        instead, whoever gave it.

        A stop or a status query is not queued a second time while the same one
        waits: it ends with that one.

        A deferred command (status 201) gets no estimate and no status
        queries: until the device fetches the telegram, a query would be
        deferred as well, and the stream delivers the device's report later.
        """
        keys = {function.get("key") for function in functions}
        if background:
            priority = PRIORITY_BACKGROUND
        elif KEY_QUERY in keys:
            priority = PRIORITY_QUERY
        else:
            priority = PRIORITY_COMMAND
        # One with a condition of its own stands for itself only.
        if (
            still_needed is not None
            or on_sending is not None
            or not keys & {KEY_STOP, KEY_QUERY}
        ):
            sending = self._prepare(device_id, functions, still_needed)
            sending.on_sending = on_sending
            return await self._async_run(sending, priority)
        shared = self._same_waiting(device_id, functions, priority)
        if shared is None:
            sending = self._prepare(device_id, functions, None)
            # Queued at once, like a command without a task of its own.
            task = asyncio.create_task(
                self._async_run(sending, priority), eager_start=True
            )
            shared = _Shared(
                sending,
                priority,
                partial(
                    self._check_request_valid,
                    device_id,
                    self._request_generation(device_id),
                ),
                task,
            )
            self._shared.setdefault(device_id, []).append(shared)
        return await self._async_result(shared)

    async def _async_result(self, shared: _Shared) -> CommandDelivery:
        """Wait for a request together with everybody else who asked for it.

        It keeps its place while anybody waits for it, whoever asked first.
        """
        shared.callers += 1
        try:
            await asyncio.wait({shared.task})
        finally:
            shared.callers -= 1
            if not shared.callers:
                self._forget(shared)
                if shared.task.cancel():
                    await asyncio.wait({shared.task})
        return shared.task.result()

    def _forget(self, shared: _Shared) -> None:
        device_id = shared.sending.device_id
        left = [one for one in self._shared[device_id] if one is not shared]
        if left:
            self._shared[device_id] = left
        else:
            del self._shared[device_id]

    def _same_waiting(
        self, device_id: str, functions: Sequence[WireFunction], priority: int
    ) -> _Shared | None:
        """Return the same stop or status query if that still waits for the radio.

        After a command that was given in between it would come too early, and one
        from before an outage is not sent any more.
        """
        pending = self._pending.get(device_id)
        newest = pending[-1].number if pending else 0
        for shared in self._shared.get(device_id, ()):
            sending = shared.sending
            if (
                sending.number >= newest
                and not sending.in_flight
                and not shared.task.done()
                and shared.priority == priority
                and list(sending.functions) == list(functions)
            ):
                try:
                    shared.still_valid()
                except HomeAssistantError:
                    continue
                return shared
        return None

    def _prepare(
        self,
        device_id: str,
        functions: Sequence[WireFunction],
        still_needed: Callable[[], bool] | None,
    ) -> _Sending:
        return _Sending(
            next(self._request_numbers),
            device_id,
            functions,
            any(function.get("key") == KEY_QUERY for function in functions),
            still_needed,
            self._seconds_of_others(),
        )

    def _is_replaced(self, sending: _Sending) -> bool:
        """Return whether a newer command is to be sent instead of a late one.

        The newer ones for the output must not expire then: an older command
        would have the last word.
        """
        waited = self._seconds_of_others() - sending.others
        if sending.is_query or waited <= COMMAND_MAX_QUEUE_SECONDS:
            return False
        pending = self._pending[sending.device_id]
        channel = protocol.channel_from_functions(sending.functions)
        newer = [
            other
            for other in pending[pending.index(sending) + 1 :]
            if protocol.channel_from_functions(other.functions) == channel
            # Dropped without a word if it is not wanted any more by then.
            and other.still_needed is None
        ]
        for other in newer:
            other.send_late = True
        if sending.still_needed is not None:
            return False
        for other in newer:
            if command_replaces(other.functions, sending.functions):
                return True
            # Blocked or released in between: the order matters.
            if not _MOVES_OR_SWITCHES & {item.get("key") for item in other.functions}:
                return False
        return False

    async def _async_run(self, sending: _Sending, priority: int) -> CommandDelivery:
        """Queue one request, send it and note what came of it."""
        device_id, functions = sending.device_id, sending.functions
        is_query, still_needed = sending.is_query, sending.still_needed
        device = self.get_device(device_id)
        fields_by_channel = protocol.command_fields_by_channel(functions, device)
        revisions: dict[tuple[int, str], int] = {}
        started_movements: dict[int, CoverMovement] = {}
        sent_at: list[float] = []
        body = {"state": {"functions": list(functions)}}
        _LOGGER.debug("Sending command to OPUS device %s: %s", device_id, body)

        @callback
        def snapshot_feedback() -> None:
            # Runs while owning the request slot, immediately before sending.
            # Feedback for an earlier queued command cannot confirm this one.
            if still_needed is not None and not still_needed():
                raise request_error("request_cancelled", device_id, SUPERSEDED)
            if self._is_replaced(sending):
                raise _Replaced
            sending.in_flight = True
            self._command_waiters[device_id] = 1
            sent_at.append(monotonic())
            if sending.on_sending is not None:
                sending.on_sending()
            if is_query:
                default = protocol.channel_from_functions(functions)
                if default is not None:
                    self._mark_cover_runs_queried(device_id, default)
            started_movements.update(
                self._start_cover_commands(device, functions, only_new=True)
            )
            for movement in started_movements.values():
                movement.accepted = False
            revisions.update(
                {
                    (channel_id, field): self._feedback_revisions.get(
                        (device_id, channel_id, field), 0
                    )
                    for channel_id, fields in fields_by_channel.items()
                    for field in fields
                }
            )

        if not is_query:
            self._pending.setdefault(device_id, []).append(sending)
        try:
            try:
                response = await self._async_radio_request(
                    device_id,
                    lambda: self.client.async_put(
                        OpusGatewayClient.device_path(device_id, "state"), body
                    ),
                    priority=priority,
                    kind="status_query" if is_query else "command",
                    values=_journal_values(functions),
                    before_send=snapshot_feedback,
                    urgency=command_urgency(functions),
                    move=blind_move(functions),
                    sent_late=lambda: sending.send_late,
                    expires=COMMANDED_BY_HAND.get()
                    and not any(
                        function.get("key") in (KEY_QUERY, KEY_STOP)
                        for function in functions
                    ),
                )
            except _Replaced:
                _LOGGER.debug(
                    "A late command to OPUS device %s was replaced by a newer one",
                    device_id,
                )
                return CommandDelivery.REPLACED
            except HomeAssistantError as err:
                if err.translation_key in REQUEST_REJECTED_KEYS and device is not None:
                    device.last_command_error = (
                        err.translation_placeholders or {}
                    ).get("reason") or "rejected"
                    # A rejected cover command can repeat an accepted move.
                    # The exception handler below cleans up only moves this
                    # request started. Keep checks for earlier moves intact.
                    if device.entity_type != "cover" or is_query:
                        self._cancel_reconciliation_queries(device_id)
                    self._dispatch_state(device)
                elif err.translation_key == "request_timeout":
                    # A missing acknowledgement only fails this entity action.
                    _LOGGER.warning(
                        "OPUS device %s did not acknowledge a %s within the timeout",
                        log_text(device_id),
                        "status query" if is_query else "command",
                    )
                raise
            for channel_id in protocol.stopped_channels(functions):
                self._stop_accepted(device_id, channel_id)
            delivery = (
                CommandDelivery.DEFERRED
                if response_status(response)
                in (SOFT_SMART_ACK_STATUS, TARGET_STATE_STATUS)
                else CommandDelivery.SENT
            )
            if delivery is CommandDelivery.DEFERRED:
                _LOGGER.debug(
                    "OPUS gateway queued the command for %s until the device "
                    "wakes up (SoftSmartAck)",
                    device_id,
                )
                for channel_id, movement in started_movements.items():
                    if self._cover_movements.get((device_id, channel_id)) is movement:
                        self._clear_cover_movement(device_id, channel_id)
                started_movements.clear()
                fields_by_channel = {}
            if device is not None:
                if delivery is CommandDelivery.SENT and sent_at:
                    self._start_cover_runs(device, functions, sent_at[0])
                if device.last_command_error is not None:
                    device.last_command_error = None
                    self._dispatch_state(device)
                for channel_id, fields in fields_by_channel.items():
                    unconfirmed = {
                        field
                        for field in fields
                        if self._feedback_revisions.get(
                            (device_id, channel_id, field), 0
                        )
                        == revisions[channel_id, field]
                    }
                    if unconfirmed:
                        self._schedule_reconciliation_queries(
                            device_id, channel_id, fields=unconfirmed
                        )
                for channel_id, movement in started_movements.items():
                    movement.accepted = True
                    if movement.elapsed:
                        self._finish_cover_movement(device_id, channel_id, movement)
        except BaseException:
            for channel_id, movement in started_movements.items():
                if self._cover_movements.get((device_id, channel_id)) is movement:
                    self._clear_cover_movement(device_id, channel_id)
                    self._cancel_reconciliation_queries(device_id, channel_id)
            for channel_id in protocol.stopped_channels(functions):
                self._stop_failed(device_id, channel_id)
            raise
        else:
            return delivery
        finally:
            if not is_query:
                pending = self._pending[device_id]
                pending.remove(sending)
                if not pending:
                    del self._pending[device_id]
            if sent_at:
                self._record_sent_command(device_id, functions, monotonic())
            if sending.in_flight:
                self._command_waiters.pop(device_id, None)

    def _with_channel_if_needed(
        self,
        device_id: str,
        functions: Sequence[WireFunction],
        channel: int,
    ) -> list[WireFunction]:
        """Prepend the mandatory selector for multi-channel actuator commands."""
        device = self.get_device(device_id)
        if channel > 0 or (device is not None and device.channel_count > 1):
            return [{"key": KEY_CHANNEL, "value": str(channel)}, *functions]
        return list(functions)

    def _dim_functions(
        self, device_id: str, dim_value: int, *, transition: bool
    ) -> list[WireFunction]:
        """Return a dim command, with the ramping mode where the device has one."""
        functions: list[WireFunction] = [{"key": KEY_DIMMER, "value": str(dim_value)}]
        device = self.get_device(device_id)
        if device is not None and device.supports_ramping_mode:
            functions.append(
                {
                    "key": KEY_RAMPING_MODE,
                    "value": RAMPING_MODE_FADE if transition else RAMPING_MODE_SWITCH,
                }
            )
        return functions

    async def async_turn_on(
        self,
        device_id: str,
        channel: int = 0,
        brightness: int | None = None,
        is_dimmable: bool = False,
        *,
        transition: bool = False,
    ) -> CommandDelivery:
        """Turn on a switch or light.

        Dimmers use dimValue, not switch (OPUS reference section 5.3).
        ``transition`` keeps the dimmer's own fade instead of switching at once.
        """
        functions: list[WireFunction]
        if brightness is not None or is_dimmable:
            functions = self._dim_functions(
                device_id,
                100 if brightness is None else brightness,
                transition=transition,
            )
        else:
            functions = [{"key": "switch", "value": "on"}]
        return await self.async_send_command(
            device_id, self._with_channel_if_needed(device_id, functions, channel)
        )

    async def async_turn_off(
        self,
        device_id: str,
        channel: int = 0,
        is_dimmable: bool = False,
        *,
        transition: bool = False,
    ) -> CommandDelivery:
        """Turn off a switch or light (dimmers: dimValue 0)."""
        functions: list[WireFunction]
        if is_dimmable:
            functions = self._dim_functions(device_id, 0, transition=transition)
        else:
            functions = [{"key": "switch", "value": "off"}]
        return await self.async_send_command(
            device_id, self._with_channel_if_needed(device_id, functions, channel)
        )

    async def async_set_cover_position(
        self,
        device_id: str,
        position: int,
        channel: int = 0,
        repositioning: str | None = None,
        angle: int | None = None,
        *,
        still_needed: Callable[[], bool] | None = None,
    ) -> CommandDelivery:
        """Set OPUS position (0 = open, 100 = closed).

        ``repositioning`` (D2-05 "Go to Position and Angle") makes the blind
        drive to an end position first (``firstUp``/``firstDown``) and so
        recalibrates its position tracking; ``direct`` is the default.
        ``angle`` (0-100) is sent in the same command, so the blind receives
        position and slat angle in one telegram.
        """
        functions: list[WireFunction] = [{"key": "position", "value": str(position)}]
        if angle is not None:
            functions.append({"key": KEY_ANGLE, "value": str(angle)})
        if repositioning is not None:
            functions.append({"key": KEY_REPOSITIONING, "value": repositioning})
        return await self.async_send_command(
            device_id,
            self._with_channel_if_needed(device_id, functions, channel),
            still_needed=still_needed,
        )

    async def async_set_handle_unlock(
        self,
        device_id: str,
        *,
        allowed: bool,
    ) -> CommandDelivery:
        """Unlock (``allowed``) or lock (``notAllowed``) a HOPPE AutoLock handle.

        The handle sleeps between uses; the gateway then queues the answer
        (201, SoftSmartAck) until the handle wakes up, e.g. when its button
        is pressed.

        Other reports of the handle say nothing about the stored answer. Without
        a clear result it is unknown until the gateway was asked: an unlocked
        handle must not look locked.
        """
        functions: list[WireFunction] = [
            {
                "key": KEY_UNLOCK,
                "value": UNLOCK_ALLOWED if allowed else UNLOCK_NOT_ALLOWED,
            }
        ]
        device = self.get_device(device_id)
        if device is None:
            return await self.async_send_command(device_id, functions)
        channel = device.get_or_create_channel(DEFAULT_CHANNEL)
        sent_with: float | None = None

        def sending() -> None:
            nonlocal sent_with
            sent_with = channel.unlock_allowed_at

        try:
            delivery = await self.async_send_command(
                device_id, functions, on_sending=sending
            )
        except (HomeAssistantError, asyncio.CancelledError) as err:
            if sent_with is not None and not (
                isinstance(err, HomeAssistantError) and certainly_refused(err)
            ):
                channel.set_unlock_allowed(None)
                self.read_unlock_answer(device_id)
            raise
        # The gateway stores the answer at once (200/201/202), even while the
        # handle sleeps; it takes effect at the handle's next request.
        if sent_with is None or sent_with == channel.unlock_allowed_at:
            channel.set_unlock_allowed(allowed)
        else:
            # It reported one meanwhile, and only it knows which was later.
            self.read_unlock_answer(device_id)
        return delivery

    async def async_set_cover_locking_mode(
        self, device_id: str, locking_mode: str, channel: int = 0
    ) -> CommandDelivery:
        """Set the blockage of a blind (``block`` or ``unblock``).

        Position and angle keep their profile default ``noChange``.
        """
        functions: list[WireFunction] = [
            {"key": KEY_LOCKING_MODE, "value": locking_mode}
        ]
        return await self.async_send_command(
            device_id, self._with_channel_if_needed(device_id, functions, channel)
        )

    async def async_set_cover_tilt(
        self, device_id: str, tilt: int, channel: int = 0
    ) -> CommandDelivery:
        """Set cover tilt angle."""
        functions: list[WireFunction] = [{"key": "angle", "value": str(tilt)}]
        return await self.async_send_command(
            device_id, self._with_channel_if_needed(device_id, functions, channel)
        )

    async def async_stop_cover(
        self,
        device_id: str,
        channel: int = 0,
        *,
        still_needed: Callable[[], bool] | None = None,
    ) -> CommandDelivery:
        """Stop cover movement.

        Only for a stop nobody pressed: ``still_needed`` tells right before the
        sending whether the blind is still on the run that is to be stopped.
        """
        self._prepare_stop(device_id, channel)
        functions: list[WireFunction] = [{"key": KEY_STOP, "value": "true"}]
        return await self.async_send_command(
            device_id,
            self._with_channel_if_needed(device_id, functions, channel),
            still_needed=still_needed,
        )

    async def async_query_device_status(
        self,
        device_id: str,
        channel: int = 0,
        *,
        background: bool = False,
        still_needed: Callable[[], bool] | None = None,
    ) -> CommandDelivery:
        """Query the current device status."""
        functions: list[WireFunction] = [{"key": KEY_QUERY, "value": "status"}]
        return await self.async_send_command(
            device_id,
            self._with_channel_if_needed(device_id, functions, channel),
            background=background,
            still_needed=still_needed,
        )

    async def async_set_climate_setpoint(
        self, device_id: str, temperature: float
    ) -> CommandDelivery:
        """Set the temperature setpoint for a climate device."""
        return await self.async_send_command(
            device_id, [{"key": "temperatureSetpoint", "value": str(temperature)}]
        )

    async def async_set_climate_mode(
        self, device_id: str, mode: str
    ) -> CommandDelivery:
        """Set the heater mode for a climate device."""
        return await self.async_send_command(
            device_id, [{"key": "heaterMode", "value": mode}]
        )

    # ReCom service requests

    async def async_get_device_configuration(
        self, device_id: str, *, priority: int = PRIORITY_QUERY
    ) -> JsonObject:
        """Read the configuration stored on a device."""
        path = OpusGatewayClient.device_path(device_id, "configuration")
        return await self._async_radio_request(
            device_id,
            lambda: self.client.async_get(path, timeout=RECOM_TIMEOUT),
            priority=priority,
            kind="configuration_read",
        )

    async def async_check_device_configuration(
        self, device_id: str, config: WireMapping
    ) -> None:
        """Refuse a configuration the device would not take; sends one or two reads.

        For a configuration that somebody wrote by hand. What the device takes
        is asked anew: nothing else knows its limits. What it holds is only read
        if a value is outside them, because that value may be there already.
        """
        self._require_write_access(device_id)
        problem = json_body_problem(config) or protocol.configuration_shape_problem(
            config
        )
        if problem is None:
            if (device := self.get_device(device_id)) is not None:
                for key in sorted(protocol.configuration_keys(config) or ()):
                    self._require_reported_setting(device, key)
            limits = await self.async_get_device_parameters(device_id)
            problem = protocol.configuration_limit_problem(config, limits)
            if problem is not None:
                stored = await self.async_get_device_configuration(device_id)
                problem = protocol.configuration_limit_problem(config, limits, stored)
        if problem is not None:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="invalid_configuration",
                translation_placeholders={"device_id": device_id, "reason": problem},
            )

    def _require_write_access(self, device_id: str) -> None:
        """Refuse to write a device setting while write access is off."""
        if self._write_access_allowed is not None and not self._write_access_allowed():
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="write_access_disabled",
                translation_placeholders={"device_id": device_id},
            )

    async def async_delete_gateway_device(
        self, device_id: str, *, force: bool = False
    ) -> None:
        """Delete a device on the gateway (REST API 5.4).

        One ``DELETE /devices/{id}`` without a body, sent once and never
        repeated, whatever the outcome. ``force`` adds ``forceDelete=true``,
        which the caller only sets after the user confirmed that the host device
        and its other devices are deleted as well (answer 3808).
        """
        self._require_write_access(device_id)
        path = OpusGatewayClient.device_path(device_id)
        if force:
            path = f"{path}?forceDelete=true"
        # Not while its settings are written, for example by a restore.
        async with self.setting_lock(device_id):
            await self._async_radio_request(
                device_id,
                lambda: self.client.async_delete(path),
                priority=PRIORITY_COMMAND,
                kind="device_delete",
                before_send=lambda: self._require_write_access(device_id),
                values={"forceDelete": True} if force else None,
            )

    async def _async_inventory_contains(self, device_id: str) -> bool:
        """Check the complete list, including devices awaiting adoption."""
        try:
            document = await self.client.async_get("/devices")
        except OpusAuthError, OpusTokenExpiredError, OpusPermissionError:
            raise
        except OpusApiError as err:
            raise DeviceInventoryError("Could not read the device list") from err
        devices = document.get("devices")
        if not isinstance(devices, list):
            raise DeviceInventoryError("Missing device list")
        for item in devices:
            entry = as_object(item) or {}
            device = as_object(entry.get("device", entry)) or {}
            identifier = device.get("deviceId")
            if not isinstance(identifier, str) or not identifier.strip():
                raise DeviceInventoryError("Incomplete device list")
            if identifier.strip().upper() == device_id:
                return True
        return False

    async def async_add_device(
        self, iot_label: str, friendly_id: str, device_id: str
    ) -> bool:
        """Create a device on the gateway from its IoT label (REST API 5.4).

        The request is sent once and never repeated: after a timeout the gateway
        may already have created the device. The label carries the device's
        remote management code, so it is neither logged nor kept. Nothing is
        added here; the gateway's own device documents decide what appears.
        """
        async with self._add_device_lock:
            if self._unloaded:
                raise request_error("request_cancelled", device_id)
            self._require_write_access(device_id)
            try:
                # POST updates an existing ID. Serialize read and write, and
                # recheck stream updates, lifecycle and consent after the read.
                if await self._async_inventory_contains(device_id) or any(
                    known.upper() == device_id for known in self.devices
                ):
                    return False
                if self._unloaded:
                    raise request_error("request_cancelled", device_id)
                self._require_write_access(device_id)
                body = {"device": {"iotLabel": iot_label, "friendlyId": friendly_id}}
                await self.client.async_post("/devices", body)
            except OpusAuthError:
                self._handle_auth_failure()
                raise
            return True

    async def async_set_device_configuration(
        self, device_id: str, config: WireMapping, *, check: bool = False
    ) -> None:
        """Write a configuration; ``check`` asks the device before what it takes."""
        if check:
            await self.async_check_device_configuration(device_id, config)
        self._require_write_access(device_id)
        if (problem := json_body_problem(config)) is not None:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="invalid_configuration",
                translation_placeholders={"device_id": device_id, "reason": problem},
            )
        if (device := self.get_device(device_id)) is not None:
            for key in sorted(protocol.configuration_keys(config) or ()):
                self._require_reported_setting(device, key)
        path = OpusGatewayClient.device_path(device_id, "configuration")
        configuration = as_object(config.get("configuration")) or {}
        self._note_setting_write(device_id)
        try:
            await self._async_radio_request(
                device_id,
                lambda: self.client.async_put(path, config, timeout=RECOM_TIMEOUT),
                priority=PRIORITY_QUERY,
                kind="configuration_write",
                before_send=lambda: self._require_write_access(device_id),
                values=_journal_values(configuration.get("parameters")),
            )
        finally:
            self._note_setting_write(device_id)

    def _note_setting_write(self, device_id: str) -> None:
        """Count a configuration write step of a device (see ``_setting_writes``)."""
        self._setting_writes[device_id] = self._setting_writes.get(device_id, 0) + 1

    async def async_set_learn_mode(self, active: bool) -> None:
        """Start or end the learn mode of the gateway.

        One ``POST /system/receiveMode`` (REST API 4.1), never repeated and
        without ``baseId``. Only a ``receiveMode`` the gateway reports in its
        answer changes what is shown: ``learnMode`` shows the end 180 seconds
        from now, ``normalMode`` clears it. Without such an answer the shown
        state stays and the outcome is reported as unclear; learn mode ends by
        itself anyway. An answer after unloading changes nothing shown.

        One request after the other: the gateway could otherwise take start and
        stop in another order than they were asked for.
        """
        if not protocol.learn_mode_supported(self.gateway_info.get("version")):
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="learn_mode_not_supported"
            )
        if self._write_access_allowed is not None and not self._write_access_allowed():
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="learn_mode_write_access_disabled",
            )
        async with self._learn_mode_lock:
            if not active or not self._unloaded:
                await self._async_request_learn_mode(active)

    async def _async_request_learn_mode(self, active: bool) -> None:
        """Send one request for the learn mode and show what the gateway reports."""
        wanted = "learnMode" if active else "normalMode"
        try:
            document = await self.client.async_post(
                RECEIVE_MODE_PATH, {"receiveMode": wanted}
            )
        except (OpusTimeoutError, OpusConnectionError) as err:
            # The gateway may have taken it: nothing is sent again.
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="learn_mode_unclear"
            ) from err
        except OpusApiError as err:
            if isinstance(err, OpusAuthError):
                self._handle_auth_failure()
            reason = err.reason if isinstance(err, OpusResponseError) else str(err)
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="learn_mode_rejected",
                translation_placeholders={
                    "reason": self.mask_gateway_identifiers(reason)
                },
            ) from err
        if self._unloaded:
            return
        reported = document.get("receiveMode")
        if reported == "learnMode":
            self._show_learn_mode(dt_util.utcnow() + LEARN_MODE_DURATION)
        elif reported == "normalMode":
            self._show_learn_mode(None)
        else:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="learn_mode_unclear"
            )
        if reported != wanted:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="learn_mode_rejected",
                translation_placeholders={"reason": str(reported)},
            )

    @callback
    def _show_learn_mode(self, ends_at: datetime | None) -> None:
        """Show when learn mode ends and clear it at that moment."""
        self._cancel_learn_mode_timer()
        self.learn_mode_ends_at = ends_at
        if ends_at is not None:

            @callback
            def _ended(_now: datetime) -> None:
                # A timer of an earlier start never ends a restarted learn mode.
                if self.learn_mode_ends_at is not ends_at:
                    return
                self._learn_mode_timer = None
                self.learn_mode_ends_at = None
                async_dispatcher_send(
                    self.hass, f"{SIGNAL_LEARN_MODE_UPDATE}_{self.eag_id}"
                )

            self._learn_mode_timer = async_call_later(
                self.hass, LEARN_MODE_DURATION.total_seconds(), _ended
            )
        async_dispatcher_send(self.hass, f"{SIGNAL_LEARN_MODE_UPDATE}_{self.eag_id}")

    def _cancel_learn_mode_timer(self) -> None:
        if self._learn_mode_timer is not None:
            self._learn_mode_timer()
            self._learn_mode_timer = None

    async def async_reread_device_settings(
        self, device_id: str, *, priority: int = PRIORITY_QUERY
    ) -> None:
        """Read the settings stored on a device and show them.

        One ReCom read over the radio, never repeated. It is started by a button
        press. The values
        the device reports replace what Home Assistant shows, also a value that
        a device list or an earlier write left behind, and end the protection
        of a confirmed write for these
        settings. A setting the device does not report keeps its known value.
        A press while the same device is being read is ignored. An answer that
        arrives after a write to the device started or finished meanwhile is
        dropped: the write is newer.
        """
        device = self.get_device(device_id)
        if device is None:
            raise request_error("device_not_found", device_id)
        if device_id in self._settings_reading:
            return
        self._settings_reading.add(device_id)
        started = self._setting_writes.get(device_id, 0)
        repeater: JsonObject | None = None
        try:
            document = await self.async_get_device_configuration(
                device_id, priority=priority
            )
            if protocol.supports_repeater_state(device):
                # A second, separate read; a failure only leaves the mode as known.
                try:
                    repeater = await self.async_get_repeater_state(
                        device_id, priority=priority
                    )
                except HomeAssistantError as err:
                    _LOGGER.debug(
                        "Repeater mode of device %s not read: %s", device_id, err
                    )
        finally:
            self._settings_reading.discard(device_id)
        if self._setting_writes.get(device_id, 0) != started:
            _LOGGER.debug(
                "Dropped the settings read of device %s: a write overlapped it",
                device_id,
            )
            return
        if self.devices.get(device_id) is not device:
            return
        if (keys := protocol.configuration_keys(document)) is not None:
            device.update_reported_settings(keys)
        functions = protocol.configuration_state_functions(document)
        if repeater is not None and (
            function := protocol.repeater_state_function(repeater)
        ):
            functions.append(function)
        if not functions:
            return
        device.update_from_telegram({"functions": functions})
        device.settings_read_at = dt_util.utcnow()
        if guards := self._setting_guards.get(device_id):
            released = [
                key
                for function in functions
                if isinstance(key := function.get("key"), str)
                and guards.pop(key, None) is not None
            ]
            if not guards:
                self._setting_guards.pop(device_id, None)
            if released:
                self._save_setting_guards()
        self._dispatch_state(device)

    def setting_lock(self, device_id: str) -> asyncio.Lock:
        """Return the lock that keeps two changes of a device's settings apart."""
        return self._setting_locks.setdefault(device_id, asyncio.Lock())

    async def async_read_and_show_settings(
        self, device_id: str, written: Iterable[str] = ()
    ) -> JsonObject:
        """Read the settings of a device for a gateway restore and show them.

        The keys are taken as well: a device that was just learned in may not
        have listed its settings yet, and only listed ones can be written. The
        ``written`` settings are protected from an older device list, like
        after any other confirmed write. Nothing is shown if another write to
        the device started or finished meanwhile: that one is newer.
        """
        started = self._setting_writes.get(device_id, 0)
        document = await self.async_get_device_configuration(device_id)
        if self._setting_writes.get(device_id, 0) == started:
            self._show_read_settings(device_id, document, written)
        return document

    @callback
    def _show_read_settings(
        self, device_id: str, document: JsonObject, written: Iterable[str]
    ) -> None:
        if (device := self.get_device(device_id)) is None:
            return
        if (keys := protocol.configuration_keys(document)) is not None:
            device.update_reported_settings(keys)
        written = frozenset(written)
        for function in protocol.configuration_state_functions(document):
            key = str(function.get("key"))
            previous = device.setting_reading(key)
            device.update_from_telegram({"functions": [function]})
            value = device.setting_reading(key)
            if key in written and value is not None:
                self._guard_confirmed_setting(device_id, key, previous, value)
        self._dispatch_state(device)

    async def async_restore_setting_guards(
        self, store: Store[StoredSettingGuards]
    ) -> None:
        """Take the protection saved before the last restart, and keep it saved.

        Called before the first device list: that list is the one that would
        bring back the gateway's older cached value after a restart. A saved
        protection ends like any other (see ``SettingGuard``), after
        ``SETTING_CACHE_GUARD_SECONDS`` at the latest, counted from the write.
        """
        self._guard_store = store
        try:
            saved = await store.async_load()
        except (HomeAssistantError, OSError, ValueError) as err:
            _LOGGER.warning(
                "The saved protection of confirmed settings could not be read "
                "(%s); device lists are applied without it",
                err,
            )
            return
        self._setting_guards = _setting_guards_from_storage(saved, monotonic(), time())

    def _setting_guards_for_storage(self) -> StoredSettingGuards:
        """Return the protection as it is when it is saved."""
        return _setting_guards_to_storage(self._setting_guards, monotonic(), time())

    @callback
    def _save_setting_guards(self) -> None:
        """Save the protection a few seconds from now (changes are coalesced)."""
        if self._guard_store is None:
            return
        self._guard_changed = True
        self._guard_store.async_delay_save(
            self._setting_guards_for_storage, SETTING_GUARD_SAVE_DELAY
        )

    def _guard_confirmed_setting(
        self,
        device_id: str,
        key: str,
        previous: float | str | None,
        written: float | str,
    ) -> None:
        """Remember what a device list must not bring back after a confirmed write.

        ``previous`` is the value Home Assistant showed before. Earlier values
        of a guard that still runs stay protected, so several changes in a row
        do not let the oldest cached value return.
        """
        guards = self._setting_guards.setdefault(device_id, {})
        older = guards.get(key)
        candidates: list[float | str] = [] if previous is None else [previous]
        if older is not None:
            candidates.extend(older.stale)
        stale: list[float | str] = []
        for value in candidates:
            if not _same_setting(value, written) and not any(
                _same_setting(value, known) for known in stale
            ):
                stale.append(value)
        if not stale:
            released = guards.pop(key, None) is not None
            if not guards:
                self._setting_guards.pop(device_id, None)
            if released:
                self._save_setting_guards()
            return
        guards[key] = SettingGuard(
            tuple(stale[:_SETTING_GUARD_STALE_VALUES]), written, monotonic()
        )
        self._save_setting_guards()

    def _without_stale_settings(
        self, device_id: str, functions: list[WireFunction]
    ) -> list[WireFunction]:
        """Drop settings of a device list that repeat the value from before a write.

        A value that differs from the older ones, or equals the written one, is
        the gateway's current copy or a change made elsewhere: it is applied and
        ends the protection of that setting. Everything else is kept unchanged.
        """
        guards = self._setting_guards.get(device_id)
        if not guards:
            return functions
        now = monotonic()
        kept: list[WireFunction] = []
        released = False
        for function in functions:
            key = function.get("key")
            if not isinstance(key, str):
                kept.append(function)
                continue
            guard = guards.get(key)
            if guard is None:
                kept.append(function)
                continue
            value = function.get("value")
            if now - guard.at <= SETTING_CACHE_GUARD_SECONDS and (
                not _same_setting(value, guard.written)
                and any(_same_setting(value, old) for old in guard.stale)
            ):
                _LOGGER.debug(
                    "Ignored %s of device %s in a device list: it repeats the "
                    "value from before a confirmed write",
                    key,
                    device_id,
                )
                continue
            del guards[key]
            released = True
            kept.append(function)
        if not guards:
            self._setting_guards.pop(device_id, None)
        if released:
            self._save_setting_guards()
        return kept

    async def async_set_device_parameter(
        self,
        device_id: str,
        key: str,
        value: float,
        *,
        step: float,
        minimum: float = 0,
    ) -> None:
        """Write one numeric parameter and show it only once the device confirms.

        The value is snapped to the parameter's step first, because the device
        stores it that way. The acknowledgement only means that the gateway
        accepted the request; the stored value is therefore read back. A
        matching value is adopted; a different one is adopted too, because it
        is what the device now holds, and reported. Neither the write nor the
        read-back is repeated automatically.
        """
        written = snap_to_step(value, step, minimum)
        await self._async_write_setting(
            device_id,
            key,
            written,
            read=protocol.configuration_parameter,
            same=lambda stored: abs(stored - written) <= step / 2,
        )

    async def async_set_device_option(
        self, device_id: str, key: str, option: str
    ) -> None:
        """Write one text setting and show it only once the device confirms.

        Same contract as ``async_set_device_parameter``.
        """
        if key in (KEY_REPEATER_STATE, KEY_ROUTING_TIME):
            device = self.get_device(device_id)
            if device is None:
                raise request_error("device_not_found", device_id)
            if key == KEY_ROUTING_TIME:
                self._require_reported_setting(device, key)
            async with self.setting_lock(device_id):
                if key == KEY_REPEATER_STATE:
                    await self._async_set_repeater_state(device, option)
                else:
                    await self._async_set_routing(device, option)
            return
        await self._async_write_setting(
            device_id,
            key,
            option,
            read=protocol.configuration_option,
            same=lambda stored: stored == option,
        )

    @staticmethod
    def _require_reported_setting(device: EnOceanDevice, key: str) -> None:
        """Refuse to write a setting the device does not list.

        The gateway lists the settings of a device in its configuration; a key
        missing there is one this device (or its generation) does not have, and
        writing it would only produce an error from the gateway or the radio.
        """
        if not device.reports_setting(key):
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="setting_not_reported",
                translation_placeholders={"device_id": device.device_id, "key": key},
            )

    async def _async_write_setting[SettingT: float | str](
        self,
        device_id: str,
        key: str,
        value: SettingT,
        *,
        read: Callable[[JsonObject, str], SettingT | None],
        same: Callable[[SettingT], bool],
    ) -> None:
        self._require_write_access(device_id)
        device = self.get_device(device_id)
        if device is None:
            raise request_error("device_not_found", device_id)
        self._require_reported_setting(device, key)
        async with self.setting_lock(device_id):
            if isinstance(value, (int, float)) and (
                conflicts := device.setting_conflicts(key, value=value)
            ):
                # The OPUS config tool warns about these combinations; a write
                # that creates or worsens one is refused before it is sent.
                raise ServiceValidationError(
                    translation_domain=DOMAIN,
                    translation_key=f"setting_conflict_{conflicts[0]}",
                    translation_placeholders={"device_id": device_id},
                )
            document = await self._async_write_and_read_back(device_id, key, value)
            stored = read(document, key)
            if stored is None:
                raise request_error("parameter_not_confirmed", device_id, key)
            previous = device.setting_reading(key)
            device.update_from_telegram({"functions": [{"key": key, "value": stored}]})
            self._guard_confirmed_setting(device_id, key, previous, stored)
            self._dispatch_state(device)
            if not same(stored):
                raise request_error("parameter_differs", device_id, key)

    async def _async_write_and_read_back(
        self, device_id: str, key: str, value: float | str
    ) -> JsonObject:
        """Write one setting, read the configuration back and return it.

        A rejection by the gateway says different things for the two steps: a
        rejected write means the device may or may not have the value
        (``parameter_write_failed``), unless the gateway refused it as invalid
        (its own message, see ``_write_step_error``); a rejected read-back
        means the write was accepted and the value may be stored
        (``parameter_read_back_failed``).
        A read-back that fails otherwise is ``parameter_not_confirmed``; a
        failed write keeps its own message. Neither step is repeated. The
        caller holds the device's setting lock.
        """
        try:
            try:
                await self.async_set_device_configuration(
                    device_id,
                    {"configuration": {"parameters": [{"key": key, "value": value}]}},
                )
            except HomeAssistantError as err:
                # A rejected write: refused, or unknown whether the device got it.
                if err.translation_key not in REQUEST_REJECTED_KEYS:
                    raise
                raise _write_step_error(device_id, key, err) from err
            try:
                return await self.async_get_device_configuration(device_id)
            except HomeAssistantError as err:
                # Written, but the outcome could not be read back. A rejected
                # read-back means the write was accepted and may be stored.
                if err.translation_key in REQUEST_REJECTED_KEYS:
                    raise request_error(
                        "parameter_read_back_failed",
                        device_id,
                        _step_reason(key, err),
                    ) from err
                raise request_error("parameter_not_confirmed", device_id, key) from err
        finally:
            # The read-back ends the write: a settings read that overlapped it
            # is dropped (see ``_setting_writes``).
            self._note_setting_write(device_id)

    async def _async_set_routing(self, device: EnOceanDevice, option: str) -> None:
        """Switch the routing of a device off or on (read back like any setting).

        "off" is written as the text the catalog lists, "on" as the smallest
        routing time. Nothing is written when the device already shows the
        wanted state; the read-back accepts "off" or any positive time.
        """
        device_id = device.device_id
        if device.setting_reading(KEY_ROUTING_TIME) == option:
            return
        value: float | str = ROUTING_ON_SECONDS if option == ROUTING_ON else ROUTING_OFF
        stored = protocol.configuration_routing(
            await self._async_write_and_read_back(device_id, KEY_ROUTING_TIME, value)
        )
        if stored != option:
            raise request_error("parameter_not_confirmed", device_id, KEY_ROUTING_TIME)
        previous = device.setting_reading(KEY_ROUTING_TIME)
        device.update_from_telegram(
            {"functions": [{"key": KEY_ROUTING_TIME, "value": stored}]}
        )
        self._guard_confirmed_setting(device_id, KEY_ROUTING_TIME, previous, stored)
        self._dispatch_state(device)

    async def async_get_repeater_state(
        self, device_id: str, *, priority: int = PRIORITY_QUERY
    ) -> JsonObject:
        """Read the repeater mode of a device (``GET .../repeaterState``)."""
        path = OpusGatewayClient.device_path(device_id, "repeaterState")
        return await self._async_radio_request(
            device_id,
            lambda: self.client.async_get(path, timeout=RECOM_TIMEOUT),
            priority=priority,
            kind="repeater_state_read",
        )

    async def async_get_device_calendar(self, device_id: str) -> JsonObject:
        """Read the calendar of a heating zone (``GET .../calendar``).

        Whether the gateway asks the device for it is not documented, so it
        waits for its turn like a radio request.
        """
        path = OpusGatewayClient.device_path(device_id, "calendar")
        return await self._async_radio_request(
            device_id,
            lambda: self.client.async_get(path, timeout=RECOM_TIMEOUT),
            priority=PRIORITY_QUERY,
            kind="calendar_read",
        )

    async def _async_set_repeater_state(
        self, device: EnOceanDevice, option: str
    ) -> None:
        """Write the repeater mode and adopt it only when the read-back equals it.

        Same contract as the ReCom settings: the acknowledgement means the
        gateway accepted the request, neither step is repeated, and a rejected
        step is reported with its own message.
        """
        device_id = device.device_id
        self._require_write_access(device_id)
        path = OpusGatewayClient.device_path(device_id, "repeaterState")
        body = {KEY_REPEATER_STATE: option}
        self._note_setting_write(device_id)
        try:
            try:
                await self._async_radio_request(
                    device_id,
                    lambda: self.client.async_put(path, body, timeout=RECOM_TIMEOUT),
                    priority=PRIORITY_QUERY,
                    kind="repeater_state_write",
                    before_send=lambda: self._require_write_access(device_id),
                    values={KEY_REPEATER_STATE: option},
                )
            except HomeAssistantError as err:
                if err.translation_key not in REQUEST_REJECTED_KEYS:
                    raise
                raise _write_step_error(device_id, KEY_REPEATER_STATE, err) from err
            try:
                document = await self.async_get_repeater_state(device_id)
            except HomeAssistantError as err:
                if err.translation_key not in REQUEST_REJECTED_KEYS:
                    raise
                raise request_error(
                    "parameter_read_back_failed",
                    device_id,
                    _step_reason(KEY_REPEATER_STATE, err),
                ) from err
        finally:
            self._note_setting_write(device_id)
        function = protocol.repeater_state_function(document)
        if function is None or function["value"] != option:
            raise request_error(
                "parameter_not_confirmed", device_id, KEY_REPEATER_STATE
            )
        previous = device.setting_reading(KEY_REPEATER_STATE)
        device.update_from_telegram({"functions": [function]})
        self._guard_confirmed_setting(device_id, KEY_REPEATER_STATE, previous, option)
        self._dispatch_state(device)

    async def async_get_device_parameters(self, device_id: str) -> JsonObject:
        """Read the configurable parameters a device supports."""
        path = OpusGatewayClient.device_path(device_id, "parameters")
        return await self._async_radio_request(
            device_id,
            lambda: self.client.async_get(path, timeout=RECOM_TIMEOUT),
            priority=PRIORITY_QUERY,
            kind="parameters_read",
        )

    async def async_get_device_key_overrides(self, device_id: str) -> JsonObject:
        """Read the measurement corrections of a device (read only).

        Factor, offset, decimal places and unit per measurement, as stored on
        the gateway. Read only when asked and only from gateway firmware
        2.1.002 on; older or unknown firmware is refused before any request. A
        write would replace the whole list and is not offered here.
        """
        if not protocol.key_overrides_supported(self.gateway_info.get("version")):
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="key_overrides_not_supported",
            )
        path = OpusGatewayClient.device_path(device_id, "keyOverrides")
        # Queued like a radio request: the documentation does not say whether
        # the gateway asks the device, so this read never overlaps one.
        document = await self._async_radio_request(
            device_id,
            lambda: self.client.async_get(path, timeout=RECOM_TIMEOUT),
            priority=PRIORITY_QUERY,
            kind="key_overrides_read",
        )
        return {"keyOverrides": protocol.key_overrides(document)}

    async def async_rename_gateway_device(
        self, device_id: str, friendly_id: str
    ) -> None:
        """Give a device a name on the gateway; sent once, never repeated.

        Only used by the gateway restore of the backup page. Firmware 1.21
        refuses the request without the device ID in the body ("missing device
        ID", status 400). From 2.x on it is left out, as in the documented
        request that takes over a device.
        """
        self._require_write_access(device_id)
        path = OpusGatewayClient.device_path(device_id)
        device: JsonObject = {"friendlyId": friendly_id}
        major = protocol.firmware_major_version(self.gateway_info.get("version"))
        if major is None or major < 2:
            device["deviceId"] = device_id
        body: JsonObject = {"device": device}
        await self._async_radio_request(
            device_id,
            lambda: self.client.async_post(path, body),
            priority=PRIORITY_QUERY,
            kind="device_rename",
            before_send=lambda: self._require_write_access(device_id),
            values={"friendlyId": friendly_id},
        )

    async def async_set_device_link_tables(
        self, device_id: str, tables: JsonObject
    ) -> None:
        """Write the link tables of a device; sent once, never repeated.

        Each list in ``tables`` has to be complete and unmasked: the gateway
        replaces the lists it gets and keeps one that is left out. An empty list
        is refused: some actuators may answer wrongly after it. Only used by the
        gateway restore of the backup page.
        """
        self._require_write_access(device_id)
        if not all(tables.values()):
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="empty_link_table",
            )
        path = OpusGatewayClient.device_path(device_id, "linkTables")
        body = {"linkTables": tables}
        await self._async_radio_request(
            device_id,
            lambda: self.client.async_put(path, body, timeout=RECOM_TIMEOUT),
            priority=PRIORITY_QUERY,
            kind="link_tables_write",
            before_send=lambda: self._require_write_access(device_id),
        )

    async def async_get_device_link_tables(
        self, device_id: str, *, mask: bool = True
    ) -> JsonObject:
        """Read the link tables stored on a device.

        The wall switches a device listens to and the devices it reports to.
        The gateway's own EURID is masked in the answer unless ``mask`` is off,
        which only the gateway restore needs.
        """
        path = OpusGatewayClient.device_path(device_id, "linkTables")
        document = await self._async_radio_request(
            device_id,
            lambda: self.client.async_get(path, timeout=RECOM_TIMEOUT),
            priority=PRIORITY_QUERY,
            kind="link_tables_read",
        )
        if not mask:
            return document
        masked = protocol.mask_gateway_id(document, self.eag_id)
        # mask_gateway_id keeps the type of a JSON object.
        return masked if isinstance(masked, dict) else document

    async def async_get_device_link_table_capacity(self, device_id: str) -> JsonObject:
        """Read how many entries the link tables of a device hold (read only).

        Read only when asked and only from gateway firmware 2.1.002 on; older
        or unknown firmware is refused before any request. A field missing in
        the answer keeps the value known from an earlier read.
        """
        if not protocol.link_table_capacity_supported(self.gateway_info.get("version")):
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="link_table_capacity_not_supported",
            )
        path = OpusGatewayClient.device_path(device_id, "linkTablesMetadata")
        # Queued like a radio request: the documentation does not say whether
        # the gateway asks the device, so this read never overlaps one.
        document = await self._async_radio_request(
            device_id,
            lambda: self.client.async_get(path, timeout=RECOM_TIMEOUT),
            priority=PRIORITY_QUERY,
            kind="link_table_capacity_read",
        )
        tables = protocol.link_table_capacity(document)
        device = self.get_device(device_id)
        if device is not None and tables:
            device.apply_link_table_capacity(tables, dt_util.utcnow())
            self._dispatch_state(device)
        return {"linkTablesMetadata": {side: {**t} for side, t in tables.items()}}


def _is_device_list(document: JsonObject) -> bool:
    """Return whether a stream document is the complete device list."""
    header = as_object(document.get("header")) or {}
    return header.get("content") == "devices"
