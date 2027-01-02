"""Read-only backup of an OPUS greenNet gateway (EnOcean over IP REST API).

Deleting a device on the gateway removes its name, room, EEP selection, keys,
cached settings and link tables there. A Home Assistant backup does not hold
any of that. This module reads what the gateway's REST API offers:

* ``GET /system/info`` and ``GET /devices`` (one request each, no radio): every
  device with name, room, EEPs, keys, cached configuration and link tables
* ``GET /devices/states``: the last known function states
* with ``radio`` additionally per actuator, one request at a time:
  ``configuration``, ``linkTables`` and ``repeaterState`` (ReCom over the radio,
  several seconds each), and ``calendar`` of heating zones. What an actuator did
  not answer is asked again at the end, up to two times. After several failed
  reads in a row the gateway gets a rest. If it stops answering, the backup ends
  there and says so. For what is still missing then, the backup names what the
  gateway has stored itself (``stored_notes``)

Nothing is ever written to the gateway. The result holds device keys;
``store.py`` encrypts it before it reaches the disk.
"""

from __future__ import annotations

import asyncio
import json
import math
import re
from collections import Counter
from collections.abc import Awaitable, Callable, Iterator, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, Protocol
from urllib.parse import quote

from ..api import RECOM_TIMEOUT, REQUEST_TIMEOUT
from ..const import EEP_MAPPINGS, REMAN_STATES
from ..protocol import reman_state, room_text
from .texts import BAD, GOOD, WARN, tr, when_text

FORMAT_NAME = "opus-gateway-backup"
FORMAT_VERSION = 1
MAX_DIGITS = 18

DEVICE_ID_RE = re.compile(r"^[0-9A-Fa-f]{8}\Z")
# A placeholder such as "0" is also in dates and IDs.
SERIAL_RE = re.compile(r"(?=[^\d]*\d)[\w .:-]{6,40}", re.ASCII)
RADIO_PARTS = ("configuration", "linkTables", "repeaterState")
# Profiles of devices that are no heating zone: switches, dimmers, blinds, buttons,
# contacts and sensors. Any other one could be a zone, which has a calendar.
NO_ZONE_EEPS = (
    *("A5-04-", "A5-07-", "A5-08-", "A5-30-", "A5-38-", "D2-01-", "D2-03-10"),
    *("D2-05-", "D2-06-", "D2-14-", "D2-32-", "D5-", "F6-"),
)
# Becker (manufacturer ID 0x06C) blinds list this profile of their own next to their
# blind profile. Alone it proves nothing: what it carries is not documented.
BECKER_BLIND_EEP = "D1-6C-00"
FIRMWARE_RE = re.compile(r"(?<![\d.])\d{1,4}(?:\.\d{1,4}){1,3}(?![\d.])", re.ASCII)
# The gateway's own time, for example 2026-01-31T21:12:07.267+0100.
STORED_TIME_RE = re.compile(r"(\d{4}-\d{2}-\d{2})T(\d{2}:\d{2})", re.ASCII)

# The gateway reads its actuators once every night. Stored settings up to this age
# count as current; the hour is for clocks that differ.
STORED_MAX_AGE = timedelta(hours=24)
CLOCK_TOLERANCE = timedelta(hours=1)

# Seconds between two radio reads.
READ_PAUSE = 0.2
# So many failed reads in a row are more than one device out of reach, which has
# three parts. The gateway then gets a rest before the next one.
FAILED_IN_ROW = 4
FAILED_REST = 10.0
# The gateway gives up on a device by itself after about 12 s, seen up to 17 s. No
# answer within RECOM_TIMEOUT is therefore not normal: rest longer, and stop if
# it happens with a second device.
NO_ANSWER_REST = 60.0
NO_ANSWER_LIMIT = 2
# What an actuator did not answer is asked again at the end, so many times at
# most. Reception changes within minutes, hence the rest before a further round. On
# a real gateway rounds three to five never read a part that two had missed.
# A device that stays silent at its first part of a round is out of reach for now:
# its other parts wait for the next round, which begins with one of them.
AGAIN_ROUNDS = 2
AGAIN_REST = 30.0


class GatewayError(Exception):
    """Raised when the gateway cannot be read."""


class GatewayNoAnswerError(GatewayError):
    """The gateway did not answer this read at all, but others it still does."""


class GatewayOfflineError(Exception):
    """The gateway stopped answering, so asking for anything else is no use."""


class GatewayReader(Protocol):
    """What reads the gateway; it only offers GET."""

    async def get(
        self, path: str, *, timeout: float = REQUEST_TIMEOUT, query: str = ""
    ) -> Any:
        """Read one document with one request; never writes."""


def _finite(text: str) -> float | None:
    return value if math.isfinite(value := float(text)) else None


def _integer(text: str) -> int | None:
    # No setting is that large, and a longer one cannot be compared with others.
    return int(text) if len(text) <= MAX_DIGITS else None


def decode_backup(data: bytes) -> dict[str, Any]:
    """Decode a decrypted backup and check its format."""
    backup = json.loads(
        data.decode("utf-8"),
        parse_float=_finite,
        parse_int=_integer,
        parse_constant=lambda _: None,
    )
    if not isinstance(backup, dict) or backup.get("format") != FORMAT_NAME:
        raise GatewayError(tr("Not a gateway backup."))
    if backup.get("version") != FORMAT_VERSION:
        raise GatewayError(
            tr("Unknown version {version}.", version=backup.get("version"))
        )
    return backup


# --------------------------------------------------------------------------
# Reading
# --------------------------------------------------------------------------


def as_object(value: Any) -> dict[str, Any]:
    """Return an object of the gateway, or an empty one."""
    return value if isinstance(value, dict) else {}


def as_objects(value: Any) -> list[dict[str, Any]]:
    """Return the objects in a list; anything else is left out."""
    return [v for v in value if isinstance(v, dict)] if isinstance(value, list) else []


def as_text(value: Any) -> str | None:
    """Return a text without outer spaces, or None if there is none."""
    return value.strip() or None if isinstance(value, str) else None


def first_eep(device: Mapping[str, Any]) -> str | None:
    """Return the profile a device is learned in with."""
    eeps = as_objects(device.get("eeps"))
    return as_text(eeps[0].get("eep")) if eeps else None


def device_id(device: Any) -> str | None:
    """Return a valid 8-digit hex device ID, or None."""
    value = device.get("deviceId") if isinstance(device, dict) else None
    return (
        value.upper()
        if isinstance(value, str) and DEVICE_ID_RE.fullmatch(value)
        else None
    )


def device_list(document: Any) -> tuple[list[dict[str, Any]], int]:
    """Return the devices of a /devices answer and how many had no valid ID.

    An entry may wrap its object in ``device``, like the coordinator accepts it.
    """
    devices = document.get("devices") if isinstance(document, dict) else None
    if not isinstance(devices, list):
        raise GatewayError(tr("/devices: no device list in the answer."))
    objects = [
        entry.get("device", entry) if isinstance(entry, dict) else entry
        for entry in devices
    ]
    valid = [device for device in objects if device_id(device)]
    return valid, len(objects) - len(valid)


def source_eurid(backup: Mapping[str, Any]) -> str | None:
    """Return the ID of the gateway a backup came from; it is for matching only.

    It is also hidden in all that is shown, so a file must not put any other text in
    its place.
    """
    info = as_object(as_object(backup.get("system_info")).get("systemInfo"))
    eurid = as_text(backup.get("eurid")) or as_text(info.get("eurid"))
    return eurid.upper() if eurid and DEVICE_ID_RE.fullmatch(eurid) else None


def source_serial(backup: Mapping[str, Any]) -> str | None:
    """Return the serial number of the gateway a backup came from, to hide it.

    A word such as "unknown", a short number or a sentence is none.
    """
    info = as_object(as_object(backup.get("system_info")).get("systemInfo"))
    serial = str(info.get("serialNumber") or "").strip()
    return serial if SERIAL_RE.fullmatch(serial) else None


def _without_gateway(devices: list[Any], own: str | None) -> list[Any]:
    """Leave out the gateway: some firmware lists it among its own devices."""
    return [device for device in devices if own is None or device_id(device) != own]


def has_wrong_code(device: Mapping[str, Any]) -> bool:
    """Tell a device the gateway cannot read, because it has a wrong secure code."""
    return reman_state(device) == REMAN_STATES["WrongSecureCode"]


def _is_no_zone(device: Mapping[str, Any]) -> bool:
    """Tell a device that is certainly no heating zone by all of its profiles."""
    profiles = device.get("eeps")
    if not isinstance(profiles, list):
        return False
    eeps = {(as_text(as_object(p).get("eep")) or "").upper() for p in profiles}
    if any(eep in EEP_MAPPINGS and eep.startswith("D2-05-") for eep in eeps):
        eeps.discard(BECKER_BLIND_EEP)
    return bool(eeps) and all(
        eep in EEP_MAPPINGS and eep.startswith(NO_ZONE_EEPS) for eep in eeps
    )


def _is_new(device: Mapping[str, Any]) -> bool:
    """Tell an actuator whose link tables the gateway has not read yet.

    After learning in it lists the settings first; ``linkTables`` and
    ``repeaterState`` are left out until it has read them by radio.
    """
    return "linkTables" not in device and bool(
        as_object(device.get("configuration")).get("parameters")
    )


def firmware_text(info: Any, header: Any = None) -> str | None:
    """Return the firmware version out of the gateway's texts, None if unknown.

    For example "OPUS-IQ-DOT v1.21.30_2025-07-31T10:52:05Z"; the header of every
    answer names it as well. ``appVersion`` counts on its own.
    """
    system = as_object(as_object(info).get("systemInfo"))
    for value in (system.get("version"), header):
        if match := FIRMWARE_RE.search(as_text(value) or ""):
            return match[0]
    return None


def firmware(backup: Mapping[str, Any]) -> str | None:
    """Return the firmware the gateway had when a backup was made."""
    return firmware_text(backup.get("system_info"), backup.get("gateway_header"))


def is_actuator(device: dict[str, Any]) -> bool:
    """Actuators carry a non-empty linkTables block; sensors list an empty one."""
    tables = device.get("linkTables")
    return (isinstance(tables, dict) and bool(tables)) or _is_new(device)


def _radio_parts(device: Mapping[str, Any]) -> list[str]:
    """Return what can be asked of an actuator; not every one can repeat."""
    return [
        part
        for part in RADIO_PARTS
        if part != "repeaterState" or part in device or _is_new(device)
    ]


def strip_envelope(document: Any) -> Any:
    """Drop the response header; it carries only status and a timestamp."""
    if isinstance(document, dict):
        return {k: v for k, v in document.items() if k != "header"}
    return document


def _with_content(document: Any, key: str | None = None) -> Any:
    """Return an answer without its header, or fail if it holds nothing.

    A sleeping device can accept a request without answering it yet.
    """
    content = strip_envelope(document)
    if not content or (key is not None and as_object(content).get(key) is None):
        raise GatewayError(tr("The answer holds no data."))
    return content


def _radio_answer(document: Any, part: str, device: Mapping[str, Any]) -> Any:
    """Return what an actuator answered, or fail if the gateway knows more already.

    An empty answer must not pass for a read: the stored values, perhaps years old,
    would then be shown as current.
    """
    content = _with_content(document, part)
    value = content[part]
    if part == "configuration":
        stored = as_object(device.get(part)).get("parameters")
        empty = bool(stored) and not as_object(value).get("parameters")
    elif part == "linkTables":
        # Without any link the gateway knows of, an empty table says the same.
        known = part not in device or any(as_object(device[part]).values())
        empty = known and not any(
            isinstance(as_object(value).get(side), list)
            for side in ("inbound", "outbound")
        )
    else:
        empty = as_text(value) is None
    if empty:
        raise GatewayError(tr("The answer holds no data."))
    return content


Progress = Callable[[str], None]
# Name and room of a device in Home Assistant, by upper-case device ID.
type Places = Mapping[str, tuple[str | None, str | None]]
type Outcome = Literal["successful", "note", "incomplete"]


async def read_gateway(
    client: GatewayReader,
    *,
    radio: bool,
    progress: Progress = print,
    pause: Callable[[float], Awaitable[None]] = asyncio.sleep,
    places: Places | None = None,
    gateway_id: str | None = None,
) -> dict[str, Any]:
    """Read everything the gateway offers; radio reads only with ``radio``."""
    errors: list[dict[str, str]] = []
    try:
        info: Any = strip_envelope(await client.get("/system/info"))
    except GatewayError as err:
        info = None
        errors.append({"path": "/system/info", "error": str(err)})
    else:
        progress(GOOD + tr("System information read."))
    devices_doc = await client.get("/devices")
    devices, skipped = device_list(devices_doc)
    # The configured ID is available even when /system/info fails.
    own = source_eurid({"eurid": gateway_id, "system_info": info})
    others = _without_gateway(devices, own)
    progress(GOOD + tr("Device list read: {count} devices.", count=len(others)))
    if skipped:
        text = tr("{count} entries without a valid device ID left out", count=skipped)
        errors.append({"path": "/devices", "error": text})
    states: Any = None
    actuators = {
        did: d for d in devices if radio and is_actuator(d) and (did := device_id(d))
    }
    # One that is listed twice is only asked once. Not asked yet: nothing read.
    radio_data: dict[str, dict[str, Any]] = {did: {} for did in actuators}
    calendars: dict[str, Any] = {}
    interrupted = None
    try:
        try:
            states = strip_envelope(await client.get("/devices/states"))
        except GatewayError as err:
            errors.append({"path": "/devices/states", "error": str(err)})
        if radio:
            pace = _Pace(client, progress, pause, check=info is not None)
            labels = {did: device_label(d, places) for did, d in actuators.items()}
            await _read_actuators(
                client, actuators, labels, radio_data, errors, progress, pace
            )
            zones = skipped > 0 or not all(map(_is_no_zone, others))
            await _read_calendars(client, calendars, errors, progress, zones=zones)
    except GatewayOfflineError as err:
        # Every further request would fail as well, and it may be restarting.
        interrupted = str(err)
        text = tr(
            "The gateway stopped answering: {err} The backup ends here and "
            "keeps what was read until then.",
            err=interrupted,
        )
        progress(f"{BAD}{text}")

    return {
        "format": FORMAT_NAME,
        "version": FORMAT_VERSION,
        "created": datetime.now(UTC).isoformat(timespec="seconds"),
        "radio": radio,
        "system_info": info,
        "gateway_header": (devices_doc.get("header") or {}).get("gateway"),
        "devices": devices,
        "states": states,
        "radio_reads": radio_data,
        "calendars": calendars,
        "errors": errors,
        # Why the backup ended early, None if everything was asked for.
        "interrupted": interrupted,
    }


class _Pace:
    """Waits between radio reads, and longer when the gateway seems to struggle."""

    def __init__(
        self,
        client: GatewayReader,
        progress: Progress,
        pause: Callable[[float], Awaitable[None]],
        *,
        check: bool,
    ) -> None:
        """Take ``check``: whether this gateway offers its system information."""
        self._client = client
        self._progress = progress
        self._pause = pause
        self._check = check
        self._failed = 0
        self._no_answer = 0

    async def wait(self, err: GatewayError | None = None) -> None:
        """Wait after a read that failed with ``err``, or that was answered."""
        self._failed = self._failed + 1 if err else 0
        if isinstance(err, GatewayNoAnswerError):
            self._no_answer += 1
            if self._no_answer >= NO_ANSWER_LIMIT:
                raise GatewayOfflineError(str(err)) from err
            text = tr(
                "The gateway did not answer in time. Waiting {seconds} s.",
                seconds=round(NO_ANSWER_REST),
            )
            self._progress(f"  {WARN}{text}")
            await self.rest(NO_ANSWER_REST)
        elif self._failed >= FAILED_IN_ROW:
            text = tr(
                "Several reads failed. Waiting {seconds} s.",
                seconds=round(FAILED_REST),
            )
            self._progress(f"  {WARN}{text}")
            await self.rest(FAILED_REST)
        else:
            await self._pause(READ_PAUSE)

    async def rest(self, seconds: float) -> None:
        """Leave the gateway alone, then make sure that it still answers."""
        self._failed = 0
        await self._pause(seconds)
        if self._check:
            try:
                await self._client.get("/system/info")
            except GatewayError as err:
                raise GatewayOfflineError(str(err)) from err


def _is_in(entry: dict[str, Any], entries: list[dict[str, Any]]) -> bool:
    """Tell whether this very device is listed, not one with equal values."""
    return any(entry is other for other in entries)


async def _still_wrong_code(client: GatewayReader, raw_id: str) -> bool:
    """Ask without radio what came of the reads that have just failed."""
    try:
        document = await client.get(f"/devices/{raw_id}")
    except GatewayError:
        return False
    device = as_object(as_object(document).get("device"))
    return device_id(device) == raw_id.upper() and has_wrong_code(device)


async def _read_actuators(
    client: GatewayReader,
    actuators: Mapping[str, dict[str, Any]],
    labels: Mapping[str, str],
    radio_data: dict[str, dict[str, Any]],
    errors: list[dict[str, str]],
    progress: Progress,
    pace: _Pace,
) -> None:
    """Ask every actuator by radio; what is read goes to ``radio_data`` at once."""
    progress(
        tr(
            "Reading {count} actuators over the radio, one after the "
            "other. This takes a few minutes.",
            count=len(actuators),
        )
    )
    failed: dict[str, tuple[str, str, dict[str, Any], dict[str, Any]]] = {}
    unread: dict[str, str] = {}
    # A device the gateway did not answer for at all is left alone from then on.
    silent: list[dict[str, Any]] = []
    try:
        for number, (did, device) in enumerate(actuators.items(), start=1):
            # Ask with the ID exactly as the gateway writes it.
            raw_id = quote(str(device["deviceId"]))
            name = labels[did]
            entry = radio_data[did]
            for part in _radio_parts(device):
                path = f"/devices/{raw_id}/{part}"
                try:
                    entry[part] = _radio_answer(
                        await client.get(path, timeout=RECOM_TIMEOUT), part, device
                    )
                except GatewayNoAnswerError as err:
                    # Neither its other parts nor any of them again.
                    unread[path] = str(err)
                    silent.append(entry)
                    await pace.wait(err)
                    break
                except GatewayError as err:
                    failed[path] = name, part, entry, device
                    unread[path] = str(err)
                    await pace.wait(err)
                else:
                    await pace.wait()
            complete = len(entry) == len(_radio_parts(device))
            wrong_code = (
                not entry
                and has_wrong_code(device)
                and not _is_in(entry, silent)
                and await _still_wrong_code(client, raw_id)
            )
            if wrong_code:
                # Save the confirmed explanation with the failed reads. The
                # initial device list alone can be stale when reopening a backup.
                for part in _radio_parts(device):
                    path = f"/devices/{raw_id}/{part}"
                    del failed[path]
                    errors.append(
                        {"path": path, "error": unread.pop(path), "wrong_code_for": did}
                    )
            progress(
                f"  {GOOD if complete else WARN}"
                + tr(
                    "[{number}/{count}] {name}: {count_2} parts read",
                    number=number,
                    count=len(actuators),
                    name=name,
                    count_2=len(entry),
                )
                + (f", {signal}" if (signal := _signal_text(device)) else "")
                + (f", {tr('wrong secure code')}" if wrong_code else "")
            )
        # Without a single answer it is not the reception of one device.
        again = failed if any(radio_data.values()) else {}
        for attempt in range(1, AGAIN_ROUNDS + 1):
            again = {
                path: item
                for path, item in again.items()
                if path in unread and not _is_in(item[2], silent)
            }
            if not again:
                break
            if attempt == 1:
                progress(
                    tr("Asking once more for {count} parts.", count=len(again))
                    if len(again) > 1
                    else tr("Asking once more for 1 part.")
                )
            else:
                progress(
                    tr(
                        "{count} parts are still missing. Waiting {seconds} s, "
                        "then attempt {attempt} of {rounds}.",
                        count=len(again),
                        seconds=round(AGAIN_REST),
                        attempt=attempt,
                        rounds=AGAIN_ROUNDS,
                    )
                    if len(again) > 1
                    else tr(
                        "{count} part is still missing. Waiting {seconds} s, "
                        "then attempt {attempt} of {rounds}.",
                        count=len(again),
                        seconds=round(AGAIN_REST),
                        attempt=attempt,
                        rounds=AGAIN_ROUNDS,
                    )
                )
                await pace.rest(AGAIN_REST)
            answered: list[dict[str, Any]] = []
            missed: list[dict[str, Any]] = []
            queue = list(again.items())
            for number, (path, (name, part, entry, device)) in enumerate(queue, 1):
                if _is_in(entry, silent):
                    continue
                if _is_in(entry, missed):
                    text = f"{_part_name(part)}: {tr('skipped')}"
                    progress(f"  [{number}/{len(queue)}] {name}, {text}")
                    continue
                try:
                    entry[part] = _radio_answer(
                        await client.get(path, timeout=RECOM_TIMEOUT), part, device
                    )
                except GatewayError as err:
                    unread[path] = str(err)
                    problem: GatewayError | None = err
                    if isinstance(err, GatewayNoAnswerError):
                        silent.append(entry)
                    elif not _is_in(entry, answered):
                        missed.append(entry)
                    # The next round begins with a part that was not asked now.
                    again[path] = again.pop(path)
                    mark = WARN
                    text = tr("no answer")
                else:
                    del unread[path]
                    answered.append(entry)
                    problem = None
                    mark = GOOD
                    text = tr("read")
                text = f"{name}, {_part_name(part)}: {text}"
                progress(f"  {mark}[{number}/{len(queue)}] {text}")
                # After the last one a rest follows anyway, or nothing is left to ask.
                more = any(
                    not _is_in(item[2], silent + missed) for _, item in queue[number:]
                )
                if more or isinstance(problem, GatewayNoAnswerError):
                    await pace.wait(problem)
    finally:
        errors += [{"path": path, "error": err} for path, err in unread.items()]


async def _read_calendars(
    client: GatewayReader,
    calendars: dict[str, Any],
    errors: list[dict[str, str]],
    progress: Progress,
    *,
    zones: bool,
) -> None:
    """Read the calendar of every heating zone.

    Without a single zone some firmware answers the question for them with an error
    (1.21.31: status 500). Nothing is missing then, so ``zones`` tells whether the
    device list leaves room for one.
    """
    try:
        heating, _ = device_list(await client.get("/devices", query="category=Heating"))
    except GatewayError as err:
        heating = []
        if zones:
            errors.append({"path": "/devices?category=Heating", "error": str(err)})
    paths = [f"/devices/{quote(str(d['deviceId']))}/calendar" for d in heating]
    for number, (path, device) in enumerate(zip(paths, heating, strict=True), start=1):
        did = device_id(device)
        assert did is not None
        try:
            calendars[did] = _with_content(
                await client.get(path, timeout=RECOM_TIMEOUT)
            )
        except GatewayError as err:
            errors.append({"path": path, "error": str(err)})
            if isinstance(err, GatewayNoAnswerError):
                # Not normal for the gateway: the other zones are not asked.
                errors += [{"path": p, "error": tr("skipped")} for p in paths[number:]]
                break
    if heating:
        text = tr("Calendars of {count} heating zones read.", count=len(calendars))
        progress(f"{GOOD if len(calendars) == len(heating) else WARN}{text}")


# --------------------------------------------------------------------------
# Summary
# --------------------------------------------------------------------------


def place_text(name: str | None, room: str | None) -> str | None:
    """Return a name with its room, None without a name."""
    return f"{name} ({room})" if name and room else name


def device_label(device: Mapping[str, Any], places: Places | None = None) -> str:
    """Name a device and its room for the log, first as in Home Assistant.

    Another name on the gateway follows: "Light" alone would say little.
    """
    did = device_id(device) or "?"
    name, room = (places or {}).get(did, (None, None))
    own = str(device.get("friendlyId") or "").strip()
    room = room or room_text(device.get("location"))
    if name and own and own != name.strip():
        room = f"{room}, Gateway: {own}" if room else f"Gateway: {own}"
    return place_text(name or own or did, room) or did


def _error_text(error: Mapping[str, Any], labels: Mapping[str, str]) -> str:
    """Return one line for an error; a device ID alone says little."""
    path = str(error.get("path"))
    parts = path.strip("/").split("/")
    if len(parts) == 3 and (label := labels.get(parts[1].upper())):
        # A device without any name is labelled with its ID already.
        named = label.upper().startswith(parts[1].upper())
        name = label if named else f"{label}, {parts[1]}"
        path = f"{name}, {_part_name(parts[2])}"
    return f"{path}: {error.get('error')}"


def _time_text(value: Any) -> str | None:
    """Return date and time as the gateway wrote them, without the seconds."""
    time = STORED_TIME_RE.match(as_text(value) or "")
    return " ".join(time.groups()) if time else None


def _signal_text(device: Mapping[str, Any]) -> str | None:
    """Return the strength of the last telegram the gateway got from a device.

    Not a measurement of now: it is from the device list, read at the beginning.
    """
    dbm = device.get("dbm")
    # 0 stands for "no value", as everywhere in this protocol.
    if isinstance(dbm, bool) or not isinstance(dbm, (int, float)) or not dbm:
        return None
    if time := _time_text(device.get("lastSeen")):
        return tr("last signal {dbm} dBm ({time})", dbm=dbm, time=time)
    return tr("last signal {dbm} dBm", dbm=dbm)


def _stored_text(device: Mapping[str, Any], part: str) -> str | None:
    """Name a part the gateway has stored for a device, None if it has not.

    A failed radio read leaves the stored values as they are. The gateway tells
    the time of the last successful one for the settings only.
    """
    if part == "repeaterState":
        known = as_text(device.get(part))
        return tr("repeater mode (time unknown)") if known else None
    block = as_object(device.get(part))
    if part == "linkTables":
        return tr("links (time unknown)") if block else None
    if not block.get("parameters"):
        return None
    if time := _time_text(block.get("lastUpdateTime")):
        return tr("settings (as of {time})", time=time)
    return tr("settings (time unknown)")


def _gaps(
    backup: Mapping[str, Any],
) -> Iterator[tuple[str, dict[str, Any], list[str], list[str]]]:
    """Yield ID, device, stored and missing parts of what the radio did not read."""
    reads = as_object(backup.get("radio_reads"))
    seen: set[str] = set()
    for device in as_objects(backup.get("devices")):
        did = device_id(device)
        if did is None or did not in reads or did in seen:
            continue
        seen.add(did)
        gaps = [p for p in _radio_parts(device) if p not in as_object(reads[did])]
        stored = [part for part in gaps if _stored_text(device, part)]
        missing = [part for part in gaps if part not in stored]
        if gaps:
            yield did, device, stored, missing


def _part_name(part: str) -> str:
    """Name a part for the log."""
    names = {
        "configuration": tr("settings"),
        "linkTables": tr("links"),
        "repeaterState": tr("repeater mode"),
        "calendar": tr("heating calendar"),
    }
    return names.get(part, part)


def stored_notes(backup: Mapping[str, Any]) -> dict[str, list[str]]:
    """Say for each actuator that was not read completely what fills the gap.

    By upper-case device ID. Those read completely, and all devices of a backup
    without radio reads, are left out.
    """
    notes: dict[str, list[str]] = {}
    wrong_codes = {
        as_text(error.get("wrong_code_for"))
        for error in as_objects(backup.get("errors"))
    }
    for did, device, stored, missing in _gaps(backup):
        lines = []
        if stored:
            texts = [_stored_text(device, part) or "" for part in stored]
            lines.append(
                tr(
                    "Not read by radio, the backup holds what the gateway had "
                    "stored: {parts}",
                    parts=", ".join(texts),
                )
            )
        if missing:
            lines.append(
                tr(
                    "Missing, the gateway had not stored it either: {parts}",
                    parts=", ".join(map(_part_name, missing)),
                )
            )
        if did in wrong_codes:
            lines.append(
                tr(
                    "The gateway lists a wrong secure code for this device, so "
                    "backing up again will probably not help."
                )
            )
        if signal := _signal_text(device):
            lines.append(tr("Reception: {signal}", signal=signal))
        notes[did] = lines
    return notes


def _is_current(device: Mapping[str, Any], part: str, created: Any) -> bool:
    """Tell whether a stored part is known to be recent; only settings have a time."""
    block = as_object(device.get(part)) if part == "configuration" else {}
    try:
        age = datetime.fromisoformat(created) - datetime.fromisoformat(
            block["lastUpdateTime"]
        )
    except LookupError, TypeError, ValueError, OverflowError:
        return False
    return -CLOCK_TOLERANCE <= age <= STORED_MAX_AGE


def _labels(backup: Mapping[str, Any], places: Places | None) -> dict[str, str]:
    """Return the label of every device of a backup by its ID."""
    return {
        did: device_label(device, places)
        for device in as_objects(backup.get("devices"))
        if (did := device_id(device))
    }


def report(
    backup: Mapping[str, Any], places: Places | None = None
) -> tuple[Outcome, str]:
    """Say in one line whether the backup holds everything.

    A plain backup only holds what the gateway had stored, so its age says nothing
    about whether it worked.
    """
    if backup.get("interrupted"):
        return "incomplete", tr(
            "Result: incomplete. The gateway stopped answering during the backup."
        )
    lost: list[str] = []
    old: list[str] = []
    recent = 0
    for _, device, stored, missing in _gaps(backup):
        name = device_label(device, places)
        if missing:
            lost.append(f"{name} ({', '.join(map(_part_name, missing))})")
        elif all(_is_current(device, part, backup.get("created")) for part in stored):
            recent += 1
        else:
            old.append(name)
    labels = _labels(backup, places)
    left_out = False
    for error in as_objects(backup.get("errors")):
        path = str(error.get("path"))
        part = path.rpartition("/")[2]
        did = path.strip("/").partition("/")[2].partition("/")[0].upper()
        if path == "/devices":
            # Entries without a valid ID; the list itself was read.
            left_out = True
        elif part not in RADIO_PARTS:
            lost.append(
                path
                if (label := labels.get(did)) is None
                else f"{label} ({_part_name(part)})"
            )
    if lost:
        return "incomplete", tr(
            "Result: incomplete. Missing: {parts}", parts=", ".join(lost)
        )
    if old:
        return "note", tr(
            "Result: successful, with a note. Everything is there, but for these "
            "actuators stored values are older than 24 hours or of unknown age: "
            "{names}",
            names=", ".join(old),
        )
    if left_out:
        return "note", tr(
            "Result: successful, with a note. Entries of the gateway without a valid "
            "device ID were left out."
        )
    if recent:
        return "successful", tr(
            "Result: successful. Everything is there, for {count} actuators partly "
            "from what the gateway had stored within the last 24 hours.",
            count=recent,
        )
    return "successful", tr("Result: successful. Everything is there.")


def summary(backup: dict[str, Any], places: Places | None = None) -> list[str]:
    """Describe a backup in a few lines, without keys."""
    labels = _labels(backup, places)
    devices = _without_gateway(backup.get("devices") or [], source_eurid(backup))
    eeps: Counter[str] = Counter()
    for device in devices:
        eeps[first_eep(device) or "?"] += 1
    named = sum(1 for d in devices if d.get("friendlyId"))
    located = sum(1 for d in devices if room_text(d.get("location")))
    with_cfg = sum(
        1 for d in devices if as_object(d.get("configuration")).get("parameters")
    )
    lines = [
        tr(
            "Backup of {created} ({gateway_header})",
            created=when_text(backup.get("created")),
            gateway_header=backup.get("gateway_header") or "Gateway",
        ),
        tr(
            "Devices: {count} (with name {named}, with room {located}, with "
            "stored parameters {with_cfg})",
            count=len(devices),
            named=named,
            located=located,
            with_cfg=with_cfg,
        ),
        tr("Profiles: ") + ", ".join(f"{n} x {eep}" for eep, n in eeps.most_common()),
        tr("States: yes") if backup.get("states") else tr("States: no"),
    ]
    if backup.get("radio"):
        reads = backup.get("radio_reads") or {}
        gaps = {did for did, *_ in _gaps(backup)}
        complete = sum(
            1 for did, r in reads.items() if "configuration" in r and did not in gaps
        )
        lines.append(
            tr(
                "Radio readout: {complete} of {count} actuators complete",
                complete=complete,
                count=len(reads),
            )
        )
        lines.extend(
            f"  {labels[did]}: {note}"
            for did, notes in stored_notes(backup).items()
            for note in notes
        )
        lines.append(tr("Calendars: {count}", count=len(backup.get("calendars") or {})))
    else:
        lines.append(tr("Radio readout: not done (gateway cache only)"))
    if reason := backup.get("interrupted"):
        lines.insert(
            1,
            tr(
                "Incomplete: the gateway stopped answering while it was read ({err})",
                err=reason,
            ),
        )
    errors = backup.get("errors") or []
    lines.append(tr("Errors: {count}", count=len(errors)))
    lines.extend(f"  {_error_text(error, labels)}" for error in errors)
    lines.append(report(backup, places)[1])
    return lines
