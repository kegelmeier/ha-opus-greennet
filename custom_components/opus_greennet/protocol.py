"""Pure helpers that read OPUS protocol documents.

Everything here is a side-effect free function of gateway JSON. The
coordinator owns state and timing; these helpers only extract function lists
and the fields a command or a report refers to.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from math import isfinite
from types import MappingProxyType
from typing import TYPE_CHECKING, Final, TypeGuard

from .const import (
    BUTTON_KEYS,
    D2_01_MAX_OUTPUT_CHANNEL,
    DEVICE_OPTIONS,
    DEVICE_SETTING_KEYS,
    DEVICE_SETTINGS,
    KEY_ANGLE,
    KEY_CHANNEL,
    KEY_DIMMER,
    KEY_HEATER_MODE,
    KEY_LOCKING_MODE,
    KEY_MAX_HOLDING_TIME,
    KEY_POSITION,
    KEY_REPEATER_STATE,
    KEY_REPOSITIONING,
    KEY_ROTATION_TIME,
    KEY_ROUTING_TIME,
    KEY_STOP,
    KEY_SWITCH,
    KEY_TEMPERATURE_SETPOINT,
    KEY_UNLOCK,
    KEY_VERTICAL_MOVEMENT_TIME,
    KNOWN_STATE_KEYS,
    LOCKING_MODES,
    MAX_CHANNEL_ID,
    REMAN_SESSION_RESULTS,
    REMAN_SESSION_RORG,
    REMAN_STATES,
    REPEATER_EEPS,
    RWM_EEP,
)
from .enocean_device import (
    DeviceProfile,
    EnOceanDevice,
    LinkedDevice,
    LinkTables,
    TransmitMode,
)
from .wire import (
    WireFunction,
    WireMapping,
    as_list,
    as_object,
    object_items,
    string_key,
)

if TYPE_CHECKING:
    from .wire import JsonObject, JsonValue

# Keys whose reported values can confirm an actuator command.
FEEDBACK_KEYS = frozenset(
    {KEY_DIMMER, KEY_POSITION, KEY_ANGLE, KEY_TEMPERATURE_SETPOINT}
)
# Keys of a device list entry that describe configuration, not live state.
CONFIGURATION_KEYS = frozenset(
    {
        KEY_CHANNEL,
        KEY_MAX_HOLDING_TIME,
        KEY_ROTATION_TIME,
        KEY_VERTICAL_MOVEMENT_TIME,
        "batteryLevel",
        *DEVICE_SETTING_KEYS,
    }
)
# Configuration parameters (cover times, D2-01 settings and options) that are
# read as state.
CONFIGURATION_STATE_KEYS = (
    KEY_MAX_HOLDING_TIME,
    KEY_ROTATION_TIME,
    KEY_VERTICAL_MOVEMENT_TIME,
    *DEVICE_SETTINGS,
    *DEVICE_OPTIONS,
)
# The RWM documents value-only slots in transmitModes: index 0 is the smoke
# alarm, index 1 the battery state.
RWM_TRANSMIT_MODE_KEYS = ("smokeAlarm", "batteryLow")
# The first dotted number of a firmware text: "OPUS-IQ-DOT v1.21.30_<build
# time>" (seen on hardware) or "OPUS-GW 2.1.002" (assumed). The major part is
# bounded so gateway text cannot ask for a huge integer.
_FIRMWARE_VERSION = re.compile(r"(?<![\d.])(\d{1,4})\.\d")


def firmware_major_version(value: object) -> int | None:
    """Return the major firmware version from the ``version`` text of the gateway.

    Only text with a dotted number counts. Anything else (no version, a bare
    number, a name without a version) gives None and is never read as 2.x.
    """
    if not isinstance(value, str):
        return None
    if (match := _FIRMWARE_VERSION.search(value)) is None:
        return None
    return int(match.group(1))


# The first three dot-separated numbers of a firmware text, wherever they start:
# "OPUS-IQ-DOT v1.21.30_2025-07-31T10:52:05Z" (read on hardware) or
# "GATEWAY v2.1.002" (REST API example). Kept apart from the major version above,
# which also accepts "v2.0". Bounded for the same reason.
_FIRMWARE_RELEASE = re.compile(r"(?<![\d.])(\d{1,9})\.(\d{1,9})\.(\d{1,9})(?!\d)")


def _firmware_at_least(version: object, minimum: tuple[int, int, int]) -> bool:
    """Return whether the gateway's ``version`` text names this firmware or newer.

    A text without three dot-separated numbers counts as older or unknown
    firmware, so a feature that needs ``minimum`` is not offered.
    """
    if not isinstance(version, str):
        return False
    match = _FIRMWARE_RELEASE.search(version)
    if match is None:
        return False
    return tuple(int(part) for part in match.groups()) >= minimum


# A device is named by its EURID or by a sender address of the gateway, eight
# hexadecimal digits. The text becomes part of identifiers, paths and log lines,
# so anything but a short word of letters and digits names no device.
_DEVICE_ID = re.compile(r"[0-9A-Za-z]{1,32}")


def is_device_id(value: object) -> TypeGuard[str]:
    """Return whether a value of the gateway can be the ID of a device."""
    return isinstance(value, str) and _DEVICE_ID.fullmatch(value) is not None


# Longer names are cut: every page compares and draws them. A name given
# here has at most 60 characters; the gateway documents no limit.
MAX_NAME: Final = 100
# The other texts of a device, such as its manufacturer or a revision.
MAX_DEVICE_TEXT: Final = 200
# A device announces one or two profiles, named like "D2-01-11".
# The same for the gateway itself (``/system/info``), as characters.
MAX_SERIAL_NUMBER: Final = 64
MAX_INFO_TEXT: Final = 255
MAX_INFO_SIZE: Final = 64 * 1024
MAX_EEPS: Final = 16
MAX_EEP: Final = 32


# So many devices of a list are applied at a stretch.
DEVICE_LIST_PART: Final = 20


def device_list_parts(document: WireMapping) -> Iterator[WireMapping]:
    """Cut a device list into lists of a few devices, in their order."""
    devices = as_list(document.get("devices"))
    if devices is None or len(devices) <= DEVICE_LIST_PART:
        yield document
        return
    for start in range(0, len(devices), DEVICE_LIST_PART):
        yield {**document, "devices": devices[start : start + DEVICE_LIST_PART]}


def device_name(data: WireMapping) -> str:
    """Return the name of a device object, not longer than one can be."""
    return metadata_text(data.get("friendlyId"))[:MAX_NAME].rstrip()


def system_info(document: WireMapping) -> JsonObject:
    """Return the gateway information of an answer in the size a gateway has.

    It is kept as a whole for diagnostics, and its serial
    number is searched in many texts. An endless serial number or text and lists
    beyond the limit are left out like fields the gateway does not send.
    """
    kept: JsonObject = {}
    left = MAX_INFO_SIZE
    for key, value in (as_object(document.get("systemInfo")) or {}).items():
        if key == "eurid" and isinstance(value, str):
            # Never left out: it tells whether this is the right gateway.
            kept[key] = value[:MAX_SERIAL_NUMBER]
            continue
        longest = MAX_SERIAL_NUMBER if key == "serialNumber" else MAX_INFO_TEXT
        text = value if isinstance(value, str) else json.dumps(value)
        if len(text) > longest and not isinstance(value, dict | list):
            continue
        size = len(key) + len(text)
        if size <= left:
            kept[key] = value
            left -= size
    return kept


def device_text(data: WireMapping, key: str) -> str:
    """Return another text of a device object, not longer than one can be."""
    return metadata_text(data.get(key))[:MAX_DEVICE_TEXT]


def device_eeps(data: WireMapping) -> list[JsonObject]:
    """Return the profiles of a device object, without those that cannot be one."""
    return [
        eep
        for eep in object_items(data.get("eeps"))
        if len(string_key(eep, "eep") or "") <= MAX_EEP
    ][:MAX_EEPS]


def metadata_text(value: object) -> str:
    """Return a device metadata field as text.

    Strings pass through unchanged and numbers are rendered back to text, so
    a numeric name such as ``friendlyId = 123`` survives. Other types (null,
    booleans, containers) are not names and fall back to an empty string.
    """
    if isinstance(value, str):
        return value
    if isinstance(value, int | float) and not isinstance(value, bool):
        return str(value)
    return ""


# Firmware 1.21.31 names this room for a device that is in none.
NO_ROOM: Final = "Raum<unbenannt>"


def room_text(value: object) -> str:
    """Return the room a gateway names, an empty text when it stands for none."""
    room = metadata_text(value).strip()
    return "" if room == NO_ROOM else room


def telegram_timestamp(value: object) -> float | None:
    """Return a gateway timestamp in epoch seconds.

    The gateway writes ``2026-10-19T18:06:03.990+0200``.
    """
    if not isinstance(value, str):
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%S.%f%z").timestamp()
    except ValueError:
        return None


def device_profile(document: WireMapping) -> DeviceProfile | None:
    """Read the capabilities of a ``/devices/<id>/profile`` document.

    The gateway lists the function groups of every announced EEP together.
    Each group has a ``direction`` (``to``: accepted commands, ``from``:
    reports) and ``functions`` with a ``key`` and allowed ``values`` (enums or
    a ``range``). Returns None when the document has no usable group.
    """
    profile = as_object(document.get("profile"))
    if profile is None:
        return None
    to_keys: set[str] = set()
    from_keys: set[str] = set()
    channels: int | None = None
    maxima: dict[str, float] = {}
    groups = object_items(profile.get("functionGroups"))
    for group in groups:
        direction = group.get("direction")
        if direction not in ("to", "from", "both"):
            continue
        for function in object_items(group.get("functions")):
            key = function.get("key")
            if not isinstance(key, str) or not key:
                continue
            if direction in ("to", "both"):
                to_keys.add(key)
            if direction in ("from", "both"):
                from_keys.add(key)
            for value in object_items(function.get("values")):
                limits = as_object(value.get("range"))
                if limits is None:
                    continue
                maximum = EnOceanDevice._parse_number(limits.get("max"), minimum=0)
                if maximum is None:
                    continue
                if key == KEY_CHANNEL and direction in ("to", "both"):
                    # Every channel becomes entities; a range beyond the EEP
                    # (a faulty or forged profile) must not create thousands.
                    if (
                        float(maximum).is_integer()
                        and maximum <= D2_01_MAX_OUTPUT_CHANNEL
                    ):
                        channels = max(channels or 0, int(maximum) + 1)
                elif direction in ("from", "both"):
                    maxima[key] = float(maximum)
    if not to_keys and not from_keys:
        return None
    return DeviceProfile(
        to_keys=frozenset(to_keys),
        from_keys=frozenset(from_keys),
        channels=channels,
        from_maxima=MappingProxyType(maxima),
    )


def channel_from_functions(functions: Sequence[WireFunction]) -> int | None:
    """Return the telegram channel selector, defaulting to channel zero.

    A malformed selector yields None so callers can drop the functions instead
    of applying them to channel zero.
    """
    for function in functions:
        if function.get("key") != KEY_CHANNEL:
            continue
        value = EnOceanDevice._parse_number(
            function.get("value"), minimum=0, maximum=MAX_CHANNEL_ID, integer=True
        )
        return int(value) if value is not None else None
    return 0


def function_channel(function: WireFunction, default: int | None) -> int | None:
    """Return the channel a single function refers to."""
    channel = EnOceanDevice._parse_number(
        function.get("channel", default),
        minimum=0,
        maximum=MAX_CHANNEL_ID,
        integer=True,
    )
    return int(channel) if channel is not None else None


def rwm_transmit_modes(modes: Sequence[object]) -> list[object]:
    """Resolve the RWM's documented value-only slots, scoped to F6-05-02."""
    resolved: list[object] = []
    for index, mode in enumerate(modes):
        if not isinstance(mode, dict):
            resolved.append(mode)
            continue
        entry = dict(mode)
        if index < len(RWM_TRANSMIT_MODE_KEYS) and entry.get("key") in (None, ""):
            entry["key"] = RWM_TRANSMIT_MODE_KEYS[index]
        resolved.append(entry)
    return resolved


def configuration_state_functions(data: WireMapping) -> list[WireFunction]:
    """Read reported cover times and D2-01 settings, never parameter defaults."""
    configuration = data.get("configuration")
    if not isinstance(configuration, dict):
        return []
    parameters = configuration.get("parameters")
    if not isinstance(parameters, list):
        return []
    channel: JsonValue = configuration.get("channel", 0)
    functions: list[WireFunction] = []
    for parameter in parameters:
        if not isinstance(parameter, dict):
            continue
        if parameter.get("key") == KEY_CHANNEL:
            channel = parameter.get("value")
        elif parameter.get("key") == KEY_ROUTING_TIME and "value" in parameter:
            if (routing := routing_state(parameter["value"])) is not None:
                functions.append(
                    {"channel": channel, "key": KEY_ROUTING_TIME, "value": routing}
                )
        elif parameter.get("key") in CONFIGURATION_STATE_KEYS and "value" in parameter:
            functions.append({"channel": channel, **parameter})
    return functions


# Duration of the last vertical run as the gateway's device list reports it
# (configuration parameter, seconds). Diagnostic only.
KEY_LAST_VERTICAL_MOVEMENT_TIME = "lastVerticalMovementTime"


def last_vertical_movement_times(data: WireMapping) -> dict[int, float]:
    """Return the last vertical run duration per channel from a device object.

    Only a finite, non-negative number counts; the key is optional and absent
    from the event stream's device list (no ``configuration`` block there).
    """
    configuration = data.get("configuration")
    if not isinstance(configuration, dict):
        return {}
    parameters = configuration.get("parameters")
    if not isinstance(parameters, list):
        return {}
    channel: object = configuration.get("channel", 0)
    durations: dict[int, float] = {}
    for parameter in parameters:
        if not isinstance(parameter, dict):
            continue
        key = parameter.get("key")
        if key == KEY_CHANNEL:
            channel = parameter.get("value")
        elif key == KEY_LAST_VERTICAL_MOVEMENT_TIME:
            value = EnOceanDevice._parse_number(parameter.get("value"), minimum=0)
            channel_id = EnOceanDevice._parse_integer(
                channel, minimum=0, maximum=MAX_CHANNEL_ID
            )
            if value is not None and channel_id is not None:
                durations[channel_id] = float(value)
    return durations


def configuration_parameter(document: WireMapping, key: str) -> float | None:
    """Return one numeric parameter of a ``configuration`` document.

    ``document`` is the answer to ``GET /devices/{id}/configuration``. A missing,
    malformed or negative value yields None, so a read-back never confirms
    something the device did not report.
    """
    configuration = as_object(document.get("configuration"))
    parameters = None if configuration is None else configuration.get("parameters")
    if not isinstance(parameters, list):
        return None
    for parameter in parameters:
        if isinstance(parameter, dict) and parameter.get("key") == key:
            value = EnOceanDevice._parse_number(parameter.get("value"), minimum=0)
            return None if value is None else float(value)
    return None


def supports_repeater_state(device: EnOceanDevice) -> bool:
    """Return whether the device is known to have the repeater mode resource."""
    return any(eep in REPEATER_EEPS for eep in device.eep_names)


def routing_state(value: object) -> str | None:
    """Return a reported routing time as ``off`` or ``on``, None if unusable.

    The gateway reports "off" or a time in seconds; any positive time is "on".
    """
    return EnOceanDevice.routing_reading(value)


def configuration_routing(document: WireMapping) -> str | None:
    """Return the routing of a ``configuration`` document as off/on, or None."""
    configuration = as_object(document.get("configuration"))
    parameters = None if configuration is None else configuration.get("parameters")
    if not isinstance(parameters, list):
        return None
    for parameter in parameters:
        if isinstance(parameter, dict) and parameter.get("key") == KEY_ROUTING_TIME:
            return routing_state(parameter.get("value"))
    return None


def repeater_state_function(document: WireMapping) -> WireFunction | None:
    """Read the answer of ``GET /devices/{id}/repeaterState`` as a state function."""
    value = document.get("repeaterState")
    if not isinstance(value, str) or not value:
        return None
    return {"channel": 0, "key": KEY_REPEATER_STATE, "value": value}


def configuration_option(document: WireMapping, key: str) -> str | None:
    """Return one text parameter of a ``configuration`` document.

    ``document`` is the answer to ``GET /devices/{id}/configuration``. A
    missing or malformed value yields None, so a read-back never confirms
    something the device did not report.
    """
    configuration = as_object(document.get("configuration"))
    parameters = None if configuration is None else configuration.get("parameters")
    if not isinstance(parameters, list):
        return None
    for parameter in parameters:
        if isinstance(parameter, dict) and parameter.get("key") == key:
            value = parameter.get("value")
            return value if isinstance(value, str) and value else None
    return None


def _text_value(value: object) -> str | None:
    """Return a scalar parameter value as text, None for anything else."""
    if isinstance(value, str):
        return value[:MAX_DEVICE_TEXT]
    if isinstance(value, int | float) and not isinstance(value, bool):
        return str(value)
    return None


def _linked_devices(value: object) -> tuple[LinkedDevice, ...]:
    """Read the entries of one link table list, skipping unusable ones."""
    linked: list[LinkedDevice] = []
    for entry in object_items(value):
        device_id = entry.get("deviceId")
        if not is_device_id(device_id):
            continue
        eep = entry.get("eep")
        parameters: list[tuple[str, str]] = []
        for parameter in object_items(entry.get("parameters")):
            key = parameter.get("key")
            text = _text_value(parameter.get("value"))
            if isinstance(key, str) and key and text is not None:
                parameters.append((key, text))
        linked.append(
            LinkedDevice(
                device_id=device_id,
                eep=eep if isinstance(eep, str) else "",
                parameters=tuple(parameters),
            )
        )
    return tuple(linked)


# Gateway firmware for which the REST API 1.0 documents ``linkTablesMetadata``
# (section 5.5). Whether older firmware knows the path is not documented.
LINK_TABLE_CAPACITY_MIN_FIRMWARE = (2, 1, 2)
# Far above any real table; a larger number from the gateway is not believed
# (Home Assistant cannot serialize integers beyond 64 bits).
LINK_TABLE_CAPACITY_MAX = 0xFFFF


def link_table_capacity_supported(version: object) -> bool:
    """Return whether the reported firmware documents ``linkTablesMetadata``.

    A text without three dot-separated numbers counts as unknown firmware.
    """
    return _firmware_at_least(version, LINK_TABLE_CAPACITY_MIN_FIRMWARE)


def link_table_capacity(data: WireMapping) -> dict[str, dict[str, int]]:
    """Read ``maxSize`` and ``currentLength`` of a ``linkTablesMetadata`` document.

    Only whole numbers from 0 to 65535 are kept, per table. A missing or invalid
    field is left out, never replaced by a default.
    """
    metadata = as_object(data.get("linkTablesMetadata")) or {}
    capacity: dict[str, dict[str, int]] = {}
    for side in ("inbound", "outbound"):
        table = as_object(metadata.get(side)) or {}
        values: dict[str, int] = {}
        for key in ("maxSize", "currentLength"):
            value = table.get(key)
            if (
                isinstance(value, int)
                and not isinstance(value, bool)
                and 0 <= value <= LINK_TABLE_CAPACITY_MAX
            ):
                values[key] = value
        if values:
            capacity[side] = values
    return capacity


def link_tables(data: WireMapping) -> LinkTables | None:
    """Read the ``linkTables`` block of a device object.

    The gateway lists a table for every actuator, always with an ``outbound``
    side and without an ``inbound`` list when no wall switch is linked. A
    device without a table (a sensor) lists an empty object. None therefore
    means that no table was read (unknown), while a table with no inbound
    entries is a read table with no wall switch. The gateway's names for the
    entries are not kept.
    """
    table = as_object(data.get("linkTables"))
    if table is None:
        return None
    inbound = table.get("inbound")
    outbound = table.get("outbound")
    if not isinstance(inbound, list) and not isinstance(outbound, list):
        return None
    return LinkTables(
        inbound=_linked_devices(inbound), outbound=_linked_devices(outbound)
    )


def transmit_modes(data: WireMapping) -> tuple[TransmitMode, ...] | None:
    """Read the switches per function of a device object's ``transmitModes``.

    Entries without a function key or without any switch are skipped, such as
    the value-only slots of the OPUS RWM. None means that no modes were listed
    (unknown). A single missing switch stays unknown as well.
    """

    def switch(entry: WireMapping, key: str) -> bool | None:
        value = entry.get(key)
        return value if isinstance(value, bool) else None

    modes: list[TransmitMode] = []
    for entry in object_items(data.get("transmitModes")):
        key = entry.get("key")
        if not isinstance(key, str) or not key:
            continue
        on_connect = switch(entry, "transmitOnConnect")
        on_event = switch(entry, "transmitOnEvent")
        on_duplicate = switch(entry, "transmitOnDuplicate")
        if on_connect is None and on_event is None and on_duplicate is None:
            continue
        modes.append(TransmitMode(key, on_connect, on_event, on_duplicate))
    return tuple(modes) or None


# Stands in for the gateway's own EURID in link tables. The outbound list names
# the gateway, and its EURID is also the factory password, so it is never passed
# on.
MASKED_GATEWAY_ID = "gateway"


def mask_gateway_id(value: JsonValue, gateway_id: str) -> JsonValue:
    """Return a copy of a gateway document without the gateway's own EURID.

    Only a string that equals the identifier (ignoring case) is replaced; keys,
    other identifiers and every other value are passed on unchanged.
    """
    if isinstance(value, dict):
        return {key: mask_gateway_id(item, gateway_id) for key, item in value.items()}
    if isinstance(value, list):
        return [mask_gateway_id(item, gateway_id) for item in value]
    if (
        gateway_id
        and isinstance(value, str)
        and value.casefold() == gateway_id.casefold()
    ):
        return MASKED_GATEWAY_ID
    return value


# Gateway firmware from which measurement corrections (``keyOverrides``, REST
# API 1.0, section 5.5) are read. The REST API documents them for firmware
# 2.1.002 and newer; firmware 1.21.30 answers HTTP 400 with code 2000 (unknown
# path, read on 2026-12-17).
KEY_OVERRIDES_MIN_FIRMWARE = (2, 1, 2)


def key_overrides_supported(version: object) -> bool:
    """Return whether the reported firmware documents measurement corrections.

    A version text without three dot-separated numbers counts as older or
    unknown firmware, so nothing is read from it.
    """
    return _firmware_at_least(version, KEY_OVERRIDES_MIN_FIRMWARE)


# Fields of one measurement correction (REST API 1.0, section 5.5).
KEY_OVERRIDE_NUMBERS = ("factor", "offset")


def finite_number(value: object) -> int | float | None:
    """Return a finite JSON number, None for anything else (bool included)."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    try:
        return value if isfinite(value) else None
    except OverflowError:
        # A number with hundreds of digits.
        return None


def key_overrides(data: WireMapping) -> JsonObject:
    """Read the measurement corrections of a ``keyOverrides`` document.

    The gateway names every measurement that can be corrected and gives its
    ``factor``, ``offset``, ``decimalPlaces`` and ``unit``. Only these fields
    are kept, each only with a value of the documented type; an invalid or
    missing field is left out, never replaced by a default. A missing block
    reads as no corrections.
    """
    block = as_object(data.get("keyOverrides"))
    if block is None:
        return {}
    corrections: JsonObject = {}
    for key, value in block.items():
        fields = as_object(value)
        if not key or fields is None:
            continue
        correction: JsonObject = {}
        for name in KEY_OVERRIDE_NUMBERS:
            if (number := finite_number(fields.get(name))) is not None:
                correction[name] = number
        places = fields.get("decimalPlaces")
        if isinstance(places, int) and not isinstance(places, bool) and places >= 0:
            correction["decimalPlaces"] = places
        if isinstance(unit := fields.get("unit"), str):
            correction["unit"] = unit
        corrections[key] = correction
    return corrections


def device_state_functions(data: WireMapping) -> list[WireFunction]:
    """Read the state functions of one device object.

    Device objects carry their state as ``states`` (device list) or as
    ``state.functions`` (state endpoint). Button keys are never state: they
    describe a past occurrence, which only a live telegram may report.
    """
    state = data.get("state", {})
    sources: list[object] = (
        [state.get("functions", [])] if isinstance(state, dict) else []
    )
    sources.append(data.get("states", []))
    state_functions: list[WireFunction] = []
    for functions in sources:
        if not isinstance(functions, list):
            continue
        complete: list[WireFunction] = [
            function
            for function in functions
            if isinstance(function, dict)
            and isinstance(function.get("key"), str)
            and function["key"] not in BUTTON_KEYS
            and "value" in function
        ]
        if complete:
            state_functions = complete
            break
    modes = data.get("transmitModes", [])
    eeps = data.get("eeps", [])
    if (
        isinstance(eeps, list)
        and any(isinstance(eep, dict) and eep.get("eep") == RWM_EEP for eep in eeps)
        and isinstance(modes, list)
    ):
        modes = rwm_transmit_modes(modes)
    if isinstance(modes, list):
        state_functions.extend(
            function
            for function in modes
            if isinstance(function, dict)
            and function.get("key") in ("alarm", "smokeAlarm", "batteryLow")
            and "value" in function
        )
    # The repeater mode is a device field of the device list (cache, no radio).
    if (repeater := repeater_state_function(data)) is not None:
        state_functions.append(repeater)
    if "batteryLevel" in data:
        state_functions.append({"key": "batteryLevel", "value": data["batteryLevel"]})
    # The answer the gateway stores for a sleeping device's next request
    # (HOPPE unlock permission) is listed as ``targetState``.
    targets = data.get("targetState")
    if isinstance(targets, list):
        state_functions.extend(
            target
            for target in targets
            if isinstance(target, dict)
            and target.get("key") == KEY_UNLOCK
            and "value" in target
        )
    return state_functions + configuration_state_functions(data)


def configuration_functions(data: WireMapping) -> list[WireFunction]:
    """Return only the configuration and battery functions of a device object."""
    return [
        function
        for function in device_state_functions(data)
        if function.get("key") in CONFIGURATION_KEYS
    ]


def configuration_keys(data: WireMapping) -> frozenset[str] | None:
    """Return the setting keys a device object or configuration document lists.

    Only the keys count, whatever their values: a device reports exactly the
    settings it has. ``None`` means the object carries no parameter list, which
    says nothing about the device and never restricts it.
    """
    configuration = data.get("configuration")
    if not isinstance(configuration, dict):
        return None
    parameters = configuration.get("parameters")
    if not isinstance(parameters, list):
        return None
    return frozenset(
        key
        for parameter in parameters
        if isinstance(parameter, dict) and isinstance(key := parameter.get("key"), str)
    )


def _setting_place(parameter: JsonObject) -> tuple[str, str]:
    """Return which setting of which channel this is."""
    return str(parameter.get("key")), str(parameter.get("channel"))


def _written_settings(
    config: WireMapping,
) -> dict[tuple[str, str], JsonValue] | None:
    """Return the settings a configuration to be written holds; None if malformed."""
    configuration = as_object(config.get("configuration"))
    parameters = configuration.get("parameters") if configuration else None
    if not isinstance(parameters, list) or not parameters:
        return None
    settings: dict[tuple[str, str], JsonValue] = {}
    for parameter in map(as_object, parameters):
        if parameter is None:
            return None
        key, value = parameter.get("key"), parameter.get("value")
        if not (isinstance(key, str) and key and isinstance(value, str | int | float)):
            return None
        settings[_setting_place(parameter)] = value
    return settings if len(settings) == len(parameters) else None


def configuration_shape_problem(config: WireMapping) -> str | None:
    """Return why this is no configuration a device could take, or None.

    The list of the device is replaced setting by setting, so each one needs a
    key and one value. The text never contains what was given.
    """
    if _written_settings(config) is not None:
        return None
    return (
        'it has to hold "configuration" with a list "parameters", each with one '
        '"key" and "value"'
    )


def configuration_limit_problem(
    config: WireMapping, catalog: WireMapping, stored: WireMapping | None = None
) -> str | None:
    """Return which setting has a value the device does not take, or None.

    ``catalog`` is what the device reports about its settings
    (``GET /devices/{id}/parameters``). A setting without values there is not
    judged. Neither is a value that stays as it is in ``stored``, the
    configuration read from the device: some hold one their catalog does not name.
    """
    choices: dict[str, list[JsonObject]] = {}
    for entry in object_items(catalog.get("parameters")):
        if isinstance(key := entry.get("key"), str) and (
            values := object_items(entry.get("values"))
        ):
            default: JsonObject = {"value": entry.get("defaultValue")}
            choices.setdefault(key, []).extend([*values, default])
    held = as_object((stored or {}).get("configuration")) or {}
    present: dict[tuple[str, str], JsonObject] = {
        _setting_place(parameter): {"value": parameter.get("value")}
        for parameter in object_items(held.get("parameters"))
    }
    for place, value in (_written_settings(config) or {}).items():
        listed = choices.get(place[0])
        if listed and not any(
            _takes(choice, value) for choice in [*listed, present.get(place, {})]
        ):
            return f"the device does not take this value for {place[0]}"
    return None


def _takes(choice: JsonObject, value: JsonValue) -> bool:
    """Return whether an entry of the catalog, one value or a range, covers it."""
    listed = choice.get("value")
    if isinstance(value, bool | str) or isinstance(listed, bool | str):
        return type(listed) is type(value) and listed == value
    limits = as_object(choice.get("range")) or {}
    low, high = limits.get("min"), limits.get("max")
    if (
        isinstance(value, int | float)
        and isinstance(low, int | float)
        and isinstance(high, int | float)
    ):
        return low <= value <= high
    return listed is not None and listed == value


def reman_state(data: WireMapping) -> str | None:
    """Return the option key of a device's ``remanState``, or None.

    A missing field or a value this integration does not know is unknown: the
    gateway text is data, never a name the integration shows unchecked.
    """
    value = data.get("remanState")
    return REMAN_STATES.get(value) if isinstance(value, str) else None


@dataclass(frozen=True, slots=True)
class RemanSessionEnd:
    """The end of a remote management session as one telegram reports it.

    ``result`` is None for a status this integration does not know; ``dbm`` is
    None when the gateway reported 0 (no value) or no number.
    """

    result: str | None
    dbm: int | None


def reman_session_end(telegram: WireMapping) -> RemanSessionEnd | None:
    """Return the session end a telegram reports, or None for other telegrams.

    Only a received (``from``) telegram with ``telegramInfo.rorg`` C5 marks it
    (REST API documentation 1.0, section 5.7). The status and the signal are
    gateway data: a value that is not one of the documented numbers is
    unknown, never guessed.
    """
    info = as_object(telegram.get("telegramInfo"))
    if (
        telegram.get("direction") != "from"
        or info is None
        or info.get("rorg") != REMAN_SESSION_RORG
    ):
        return None
    status = info.get("status")
    number = (
        None
        if isinstance(status, bool) or not isinstance(status, int | str)
        else EnOceanDevice._parse_integer(status)
    )
    dbm = info.get("dbm")
    signal = None if isinstance(dbm, bool) else EnOceanDevice._parse_integer(dbm)
    return RemanSessionEnd(
        result=None if number is None else REMAN_SESSION_RESULTS.get(number),
        dbm=signal or None,
    )


def configuration_read_time(data: WireMapping) -> datetime | None:
    """Return when the gateway last read the configuration of a device object.

    ``configuration.lastUpdateTime`` is an ISO 8601 time with a UTC offset. A
    missing, malformed or offset-less value is unknown: the time zone is never
    guessed.
    """
    configuration = data.get("configuration")
    if not isinstance(configuration, dict):
        return None
    value = configuration.get("lastUpdateTime")
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    # The first and the last year cannot be converted to another time zone, and a day
    # is left for a clock that is not quite right.
    if (
        parsed.tzinfo is None
        or not 1 < parsed.year < 9999
        or parsed - datetime.now(UTC) > timedelta(days=1)
    ):
        return None
    return parsed


def confirmed_fields_by_channel(
    functions: Sequence[WireFunction],
) -> dict[int, set[str]]:
    """Validate the fields that can confirm an actuator command."""
    default = channel_from_functions(functions)
    confirmed: dict[int, set[str]] = {}
    for function in functions:
        key, value = function.get("key"), function.get("value")
        if key in FEEDBACK_KEYS:
            maximum = 40 if key == KEY_TEMPERATURE_SETPOINT else 100
            valid = (
                EnOceanDevice._parse_number(
                    value,
                    minimum=0,
                    maximum=maximum,
                    integer=key != KEY_TEMPERATURE_SETPOINT,
                )
                is not None
            )
        elif key == KEY_SWITCH:
            valid = value in ("on", "off")
        elif key == KEY_HEATER_MODE:
            valid = value in ("heating", "on", "off", "autoOff")
        elif key == KEY_LOCKING_MODE:
            # "noChange" in a position command expects no locking feedback.
            valid = value in LOCKING_MODES
        else:
            continue
        channel = function_channel(function, default)
        if valid and channel is not None and isinstance(key, str):
            confirmed.setdefault(channel, set()).add(key)
    return confirmed


def has_operational_state(functions: Sequence[WireFunction]) -> bool:
    """Require usable actuator feedback, not interim values or metadata."""
    return bool(confirmed_fields_by_channel(functions))


def command_fields_by_channel(
    functions: Sequence[WireFunction],
    device: EnOceanDevice | None = None,
) -> dict[int, set[str]]:
    """Return the fields a command expects feedback for, per channel.

    Stop needs final position/tilt feedback, never an estimated position.
    """
    expected = confirmed_fields_by_channel(functions)
    default = channel_from_functions(functions)
    for function in functions:
        if function.get("key") != KEY_STOP or function.get("value") != "true":
            continue
        channel = function_channel(function, default)
        if channel is None:
            continue
        fields = expected.setdefault(channel, set())
        fields.add(KEY_POSITION)
        if device is not None and device.supports_tilt_for_channel(channel):
            fields.add(KEY_ANGLE)
    return expected


def stopped_channels(functions: Sequence[WireFunction]) -> set[int]:
    """Return the channels of the blinds a command stops."""
    default = channel_from_functions(functions)
    channels = {
        function_channel(function, default)
        for function in functions
        if function.get("key") == KEY_STOP and function.get("value") == "true"
    }
    return {channel for channel in channels if channel is not None}


def outbound_state_functions(
    functions: Sequence[WireFunction],
) -> list[WireFunction]:
    """Keep the parts of an outbound command that describe target state.

    The drive mode of a blind (``repositioning``) is no state, but it tells a
    reference run from an ordinary run to the same position.
    """
    return [
        function
        for function in functions
        if function.get("key") in KNOWN_STATE_KEYS
        or function.get("key") in (KEY_CHANNEL, KEY_REPOSITIONING, KEY_STOP)
    ]


def has_target_state(functions: Sequence[WireFunction]) -> bool:
    """Return whether an outbound command sets state or stops a cover."""
    return any(
        function.get("key") in KNOWN_STATE_KEYS or function.get("key") == KEY_STOP
        for function in functions
    )


def command_signature(functions: Sequence[WireFunction]) -> frozenset[object]:
    """Identify the target state of a command independent of value format.

    The gateway echoes ``"0"`` as ``0.0``; numbers are compared by value.
    """
    default = channel_from_functions(functions)
    signature: set[object] = set()
    for function in outbound_state_functions(functions):
        key = function.get("key")
        if key in (KEY_CHANNEL, KEY_REPOSITIONING):
            continue
        value = function.get("value")
        number = EnOceanDevice._parse_number(value)
        signature.add(
            (
                function_channel(function, default),
                key,
                number if number is not None else str(value),
            )
        )
    return frozenset(signature)


# Gateway firmware from which the learn mode (``/system/receiveMode``, REST API
# 4.1) is offered. The REST API documents it for firmware 2.1.002 and newer;
# on 1.21.30 learnMode and normalMode were switched and read back with the
# same body (2026-12-17). Other 1.21.x versions are assumed to behave alike.
LEARN_MODE_MIN_FIRMWARE = (1, 21, 0)


def learn_mode_supported(version: object) -> bool:
    """Return whether the reported firmware version documents the learn mode.

    The first three dot-separated numbers of the text are the firmware
    (``OPUS-IQ-DOT v1.21.30_…`` or ``2.1.002``); a text without them is
    treated as an older or unknown firmware.
    """
    return _firmware_at_least(version, LEARN_MODE_MIN_FIRMWARE)
