"""Diagnostics for the Opus GreenNet Bridge integration."""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Mapping
from dataclasses import asdict
from time import monotonic
from typing import TYPE_CHECKING, Any, Final, cast

from homeassistant.const import CONF_HOST
from homeassistant.core import HomeAssistant
from homeassistant.helpers.redact import REDACTED

from .discovery import async_gateway_address
from .enocean_device import EnOceanDevice, LinkedDevice, LinkTables
from .wire import JsonList, JsonObject, parse_json

if TYPE_CHECKING:
    from . import OpusGreenNetConfigEntry

TO_REDACT = {
    "accesstoken",
    "address",
    "apikey",
    "authorization",
    "baseid",
    "certificatefingerprint",
    "deviceid",
    "eagid",
    "eurid",
    "friendlyid",
    "homekitpin",
    # The HomeKit QR setup payload (X-HM://...) encodes the same setup code.
    "homekitqr",
    "host",
    "hostname",
    "ip",
    "ipv4",
    "ipv6",
    "ipaddress",
    "mac",
    "macaddress",
    "name",
    "password",
    "refreshtoken",
    "serial",
    "serialnumber",
    "title",
    "token",
    "username",
}
# Keys that contain one of these parts are redacted too, whatever the gateway
# puts around them (``wifiPassword``, ``mqtt_secret``, ``wpaPsk``, ``authToken``).
# The gateway documents are untrusted and may grow fields; an exact list alone
# would let a new secret through. ``key`` alone is no part: function lists use
# it for the function name.
SECRET_KEY_PARTS = (
    "apikey",
    "credential",
    "passphrase",
    "passwd",
    "password",
    "privatekey",
    "psk",
    "secret",
    "token",
)

# What is shown of the documents the gateway and the config entry pass through as
# they are; anything else in them keeps its name only. None shows the value, a
# mapping does the same for the objects of a list.
type _Fields = Mapping[str, _Fields | None]
ENTRY_FIELDS: _Fields = {"port": None, "generation": None}
INFO_FIELDS: _Fields = {
    "version": None,
    "appVersion": None,
    "apiVersion": None,
    "model": None,
    "productId": None,
    "os": None,
    "frequency": None,
    "receiveCounter": None,
    "averageDbm": None,
    "temperatureSetpointLowerLimit": None,
    "temperatureSetpointUpperLimit": None,
    "processes": {
        "featureId": None,
        "version": None,
        "state": None,
        "isActivated": None,
    },
    "supportedHardware": {"hardwareId": None, "status": None},
}
EEP_FIELDS: _Fields = {
    "eep": None,
    "version": None,
    "direction": None,
    "variation": None,
}
LINK_PARAMETERS: Final = frozenset(
    {"rocker", "channel", "centralOn", "centralOff", "centralUp", "centralDown"}
)


def _known_only(value: object, fields: _Fields) -> object:
    """Return an object with the values of ``fields`` only, or a list of such."""
    if isinstance(value, list):
        return [_known_only(item, fields) for item in value]
    if not isinstance(value, dict):
        return None if value is None else REDACTED
    shown: dict[object, object] = {}
    for key, item in value.items():
        inner = fields.get(key, {}) if isinstance(key, str) else {}
        if key not in fields:
            shown[key] = REDACTED
        elif inner is not None:
            shown[key] = _known_only(item, inner)
        else:
            shown[key] = REDACTED if isinstance(item, dict | list) else item
    return shown


def _redact_diagnostics(
    data: Mapping[str, object], identifiers: set[str]
) -> dict[str, object]:
    """Redact both structured fields and identifiers embedded in gateway errors."""

    def sensitive_key(key: object) -> bool:
        normalized = re.sub(r"[^a-z0-9]", "", str(key).casefold())
        return normalized in TO_REDACT or any(
            part in normalized for part in SECRET_KEY_PARTS
        )

    def json_container(value: object) -> JsonObject | JsonList | None:
        if isinstance(value, str) and value.lstrip().startswith(("{", "[")):
            try:
                decoded = parse_json(value)
            except ValueError:
                return None
            # Text that starts with a brace or bracket decodes to a container.
            return cast("JsonObject | JsonList", decoded)
        return None

    def collect(value: object) -> None:
        if isinstance(value, dict):
            for key, item in value.items():
                if sensitive_key(key) and isinstance(item, str) and item:
                    identifiers.add(item)
                collect(item)
        elif isinstance(value, list):
            for item in value:
                collect(item)
        elif (decoded := json_container(value)) is not None:
            collect(decoded)

    def identifier_pattern(values: set[str]) -> re.Pattern[str]:
        return re.compile(
            "|".join(
                re.escape(value)
                for value in sorted(values, key=len, reverse=True)
                if value
            ),
            re.IGNORECASE,
        )

    # Dictionary keys can contain device identifiers, but friendly names must not
    # rename schema fields such as "power" or "channels".
    key_pattern = identifier_pattern(identifiers)
    collect(data)
    pattern = identifier_pattern(identifiers)

    def redact_text_key(key: str) -> str:
        if key_pattern.pattern:
            return key_pattern.sub(lambda _: REDACTED, key)
        return key

    def redact_key(key: object) -> object:
        return redact_text_key(key) if isinstance(key, str) else key

    def redact(value: object) -> object:
        if isinstance(value, dict):
            return {
                redact_key(key): REDACTED if sensitive_key(key) else redact(item)
                for key, item in value.items()
            }
        if isinstance(value, list):
            return [redact(item) for item in value]
        if (decoded := json_container(value)) is not None:
            return json.dumps(redact(decoded))
        if isinstance(value, str) and pattern.pattern:
            return pattern.sub(lambda _: REDACTED, value)
        return value

    return {
        redact_text_key(key): REDACTED if sensitive_key(key) else redact(item)
        for key, item in data.items()
    }


def _linked_devices(linked: tuple[LinkedDevice, ...]) -> list[dict[str, object]]:
    return [
        {
            # Redacted with the other identifiers by ``_redact_diagnostics``.
            "device_id": entry.device_id,
            "eep": entry.eep,
            "parameters": {
                key: value if key in LINK_PARAMETERS else REDACTED
                for key, value in entry.parameters
            },
        }
        for entry in linked
    ]


def _link_tables(tables: LinkTables | None) -> dict[str, object] | None:
    """Return the link tables of a device; None while none was read."""
    if tables is None:
        return None
    return {
        "inbound": _linked_devices(tables.inbound),
        "outbound": _linked_devices(tables.outbound),
    }


def _duration_ms(start: float | None, end: float) -> str:
    """Return a displayable millisecond duration."""
    if start is None:
        return "unknown"
    return f"{(end - start) * 1000:.1f}"


def log_entity_state_write(
    logger: logging.Logger,
    entity_name: str | None,
    device: EnOceanDevice,
    channel_id: int | None = None,
) -> None:
    """Log latency from telegram receipt to the entity state write."""
    if not logger.isEnabledFor(logging.DEBUG):
        return

    now = monotonic()
    logger.debug(
        "OPUS update latency entity_write: entity=%s device_id=%s "
        "friendly_id=%s channel=%s source=%s dispatch_to_write_ms=%s "
        "receive_to_write_ms=%s",
        entity_name,
        device.device_id,
        device.friendly_id,
        channel_id,
        device.last_update_source or "unknown",
        _duration_ms(device.last_update_dispatched_monotonic, now),
        _duration_ms(device.last_update_received_monotonic, now),
    )


def _info_int(info: object, key: str) -> int | None:
    value = info.get(key) if isinstance(info, dict) else None
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _gateway_versions(info: object) -> dict[str, str | None]:
    """Return firmware, application and API version from the gateway reply."""
    source = info if isinstance(info, dict) else {}

    def text(key: str) -> str | None:
        value = source.get(key)
        if isinstance(value, bool):
            return None
        if isinstance(value, int | float):
            return str(value)
        return value if isinstance(value, str) and value else None

    return {
        "firmware": text("version"),
        "app": text("appVersion"),
        "api": text("apiVersion"),
    }


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: OpusGreenNetConfigEntry
) -> dict[str, Any]:
    """Return redacted diagnostics for one gateway."""
    runtime_data = entry.runtime_data
    coordinator = runtime_data.coordinator

    devices: list[dict[str, Any]] = []
    # REST phase 02: last vertical run duration and position origin per
    # channel, for diagnostics only.
    movement_times = coordinator.last_vertical_movement_times
    stream = coordinator.stream_diagnostics()
    configured_host = entry.data.get(CONF_HOST)
    # Resolved when the download is made (bounded, never raises): no polling.
    hostname, ipv4, ipv6 = (
        await async_gateway_address(hass, configured_host)
        if isinstance(configured_host, str) and configured_host.strip()
        else (None, None, None)
    )
    # What was sent over the radio and how the gateway answered, per device.
    journal = coordinator.radio_journal()
    for device in coordinator.devices.values():
        devices.append(
            {
                "device_id": device.device_id,
                "friendly_id": device.friendly_id,
                "eeps": _known_only(device.eeps, EEP_FIELDS),
                "manufacturer": device.manufacturer,
                "product_id": device.product_id,
                "software_revision": device.software_revision,
                "hardware_revision": device.hardware_revision,
                "last_seen": device.last_seen,
                "last_update_source": device.last_update_source,
                "dbm": device.dbm,
                "last_command_error": device.last_command_error,
                # None until it was read on request.
                "link_table_capacity": (
                    None
                    if device.link_table_capacity is None
                    else asdict(device.link_table_capacity)
                ),
                "link_tables": _link_tables(device.link_tables),
                # None while the gateway listed none.
                "transmit_modes": (
                    None
                    if device.transmit_modes is None
                    else [asdict(mode) for mode in device.transmit_modes]
                ),
                "channels": {
                    channel_id: asdict(channel)
                    for channel_id, channel in device.channels.items()
                },
                # Where type and channels come from: the gateway profile read
                # at setup, or the EEP tables when it could not be read.
                "capabilities": {
                    "source": "gateway profile" if device.profile else "EEP table",
                    "entity_type": device.entity_type,
                    "channel_count": device.channel_count,
                    "dimmable": device.is_dimmable,
                },
            }
        )
        # Oldest first; "seq" orders the entries across devices. The device is
        # the block they sit in, its identifier is redacted anyway.
        devices[-1]["radio_journal"] = [
            {key: value for key, value in entry.items() if key != "device_id"}
            for entry in journal
            if entry.get("device_id") == device.device_id
        ]
        devices[-1]["last_cover_run"] = {
            channel_id: asdict(run)
            for (device_id, channel_id), run in coordinator.last_cover_runs.items()
            if device_id == device.device_id
        }
        devices[-1]["last_vertical_movement_time"] = dict(
            movement_times.get(device.device_id, {})
        )
        # Entered in Home Assistant, per channel; empty without one.
        devices[-1]["local_travel_times"] = dict(device.local_travel_times)
        devices[-1]["position_origin"] = {
            channel_id: coordinator.position_origin(device.device_id, channel_id)
            for channel_id, channel in device.channels.items()
            if channel.position is not None
        }

    resolved = {"hostname": hostname, "ipv4": ipv4, "ipv6": ipv6}
    # Every text is searched for every device, which takes a while with many.
    result = await hass.async_add_executor_job(
        _redact_diagnostics,
        {
            "entry": {
                "entry_id": entry.entry_id,
                "title": entry.title,
                "data": dict(entry.data),
            },
            "gateway": {
                "eag_id": coordinator.eag_id,
                "available": coordinator.available,
                "info": coordinator.gateway_info,
                # Read from /system/info every 30 minutes (and at setup).
                "versions": _gateway_versions(coordinator.gateway_info),
                "receive_counter": _info_int(
                    coordinator.gateway_info, "receiveCounter"
                ),
                "average_dbm": _info_int(coordinator.gateway_info, "averageDbm"),
                "info_read_at": coordinator.gateway_info_read_at,
                "uptime": coordinator.gateway_uptime,
                # Seconds from opening the event stream to its first device
                # list at setup.
                "first_device_list_seconds": coordinator.first_device_list_seconds,
                # Cached stream facts: connection state, requested framing,
                # attempt and reconnect counters, waiting radio requests.
                "stream": stream,
            },
            "devices": devices,
        },
        {
            coordinator.eag_id,
            *(device.device_id for device in coordinator.devices.values()),
            # Wherever else the name or address appears, it is masked as well.
            *(value for value in resolved.values() if value),
        },
    )
    # Only now: what is left out here was masked wherever else it appears.
    shown_entry = cast("dict[str, object]", result["entry"])
    shown_entry["data"] = _known_only(shown_entry["data"], ENTRY_FIELDS)
    gateway = cast("dict[str, object]", result["gateway"])
    gateway["info"] = _known_only(gateway["info"], INFO_FIELDS)
    # Added after the redaction: a value is masked, an unresolved one stays
    # empty (None), so the download shows that it could not be resolved.
    gateway["connection"] = {
        key: REDACTED if value else None for key, value in resolved.items()
    }
    return result
