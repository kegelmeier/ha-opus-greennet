"""Read-only backup of an OPUS greenNet gateway (EnOcean over IP REST API).

Deleting a device on the gateway removes its name, room, EEP selection, keys,
cached settings and link tables there. A Home Assistant backup does not hold
any of that. This module reads what the gateway's REST API offers:

* ``GET /system/info`` and ``GET /devices`` (one request each, no radio): every
  device with name, room, EEPs, keys, cached configuration and link tables
* ``GET /devices/states``: the last known function states
* with ``radio`` additionally per actuator, one request at a time and never
  repeated: ``configuration``, ``linkTables`` and ``repeaterState`` (ReCom over
  the radio, several seconds each), and ``calendar`` of heating zones

Nothing is ever written to the gateway. The result holds device keys;
``store.py`` encrypts it before it reaches the disk.
"""

from __future__ import annotations

import asyncio
import json
import re
from collections import Counter
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any, Protocol
from urllib.parse import quote

from .texts import tr

FORMAT_NAME = "opus-gateway-backup"
FORMAT_VERSION = 1

REQUEST_TIMEOUT = 15.0
RADIO_TIMEOUT = 45.0

DEVICE_ID_RE = re.compile(r"^[0-9A-Fa-f]{8}$")
RADIO_PARTS = ("configuration", "linkTables", "repeaterState")


class GatewayError(Exception):
    """Raised when the gateway cannot be read."""


class GatewayReader(Protocol):
    """What reads the gateway; it only offers GET."""

    async def get(
        self, path: str, *, timeout: float = REQUEST_TIMEOUT, query: str = ""
    ) -> Any:
        """Read one document; never writes and never repeats."""


def decode_backup(data: bytes) -> dict[str, Any]:
    """Decode a decrypted backup and check its format."""
    backup = json.loads(data.decode("utf-8"))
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


def device_id(device: Any) -> str | None:
    """Return a valid 8-digit hex device ID, or None."""
    value = device.get("deviceId") if isinstance(device, dict) else None
    return (
        value.upper()
        if isinstance(value, str) and DEVICE_ID_RE.fullmatch(value)
        else None
    )


def device_list(document: Any) -> list[dict[str, Any]]:
    """Return the device objects of a /devices answer with a valid ID."""
    devices = document.get("devices") if isinstance(document, dict) else None
    if not isinstance(devices, list):
        raise GatewayError(tr("/devices: no device list in the answer."))
    return [d for d in devices if device_id(d)]


def is_actuator(device: dict[str, Any]) -> bool:
    """Actuators carry a non-empty linkTables block; sensors list an empty one."""
    tables = device.get("linkTables")
    return isinstance(tables, dict) and bool(tables)


def strip_envelope(document: Any) -> Any:
    """Drop the response header; it carries only status and a timestamp."""
    if isinstance(document, dict):
        return {k: v for k, v in document.items() if k != "header"}
    return document


Progress = Callable[[str], None]


async def read_gateway(
    client: GatewayReader,
    *,
    radio: bool,
    progress: Progress = print,
    pause: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> dict[str, Any]:
    """Read everything the gateway offers; radio reads only with ``radio``."""
    errors: list[dict[str, str]] = []
    info = await client.get("/system/info")
    progress(tr("System information read."))
    devices_doc = await client.get("/devices")
    devices = device_list(devices_doc)
    progress(tr("Device list read: {count} devices.", count=len(devices)))
    try:
        states: Any = strip_envelope(await client.get("/devices/states"))
    except GatewayError as err:
        states = None
        errors.append({"path": "/devices/states", "error": str(err)})

    radio_data: dict[str, dict[str, Any]] = {}
    calendars: dict[str, Any] = {}
    if radio:
        actuators = [d for d in devices if is_actuator(d)]
        progress(
            tr(
                "Reading {count} actuators over the radio, one after the "
                "other. This takes a few minutes.",
                count=len(actuators),
            )
        )
        for number, device in enumerate(actuators, start=1):
            did = device_id(device)
            assert did is not None
            # Ask with the ID exactly as the gateway writes it.
            raw_id = quote(str(device["deviceId"]))
            name = str(device.get("friendlyId") or did)
            entry: dict[str, Any] = {}
            for part in RADIO_PARTS:
                if part == "repeaterState" and "repeaterState" not in device:
                    continue
                path = f"/devices/{raw_id}/{part}"
                try:
                    entry[part] = strip_envelope(
                        await client.get(path, timeout=RADIO_TIMEOUT)
                    )
                except GatewayError as err:
                    errors.append({"path": path, "error": str(err)})
                await pause(0.2)
            radio_data[did] = entry
            progress(
                tr(
                    "  [{number}/{count}] {name}: {count_2} parts read",
                    number=number,
                    count=len(actuators),
                    name=name,
                    count_2=len(entry),
                )
            )
        try:
            heating = device_list(
                await client.get("/devices", query="category=Heating")
            )
        except GatewayError as err:
            heating = []
            errors.append({"path": "/devices?category=Heating", "error": str(err)})
        for device in heating:
            did = device_id(device)
            assert did is not None
            path = f"/devices/{quote(str(device['deviceId']))}/calendar"
            try:
                calendars[did] = strip_envelope(
                    await client.get(path, timeout=RADIO_TIMEOUT)
                )
            except GatewayError as err:
                errors.append({"path": path, "error": str(err)})
        if heating:
            progress(
                tr("Calendars of {count} heating zones read.", count=len(calendars))
            )

    return {
        "format": FORMAT_NAME,
        "version": FORMAT_VERSION,
        "created": datetime.now(UTC).isoformat(timespec="seconds"),
        "radio": radio,
        "system_info": strip_envelope(info),
        "gateway_header": (devices_doc.get("header") or {}).get("gateway"),
        "devices": devices,
        "states": states,
        "radio_reads": radio_data,
        "calendars": calendars,
        "errors": errors,
    }


# --------------------------------------------------------------------------
# Summary
# --------------------------------------------------------------------------


def summary(backup: dict[str, Any]) -> list[str]:
    """Describe a backup in a few lines, without IDs or keys."""
    devices = backup.get("devices") or []
    eeps: Counter[str] = Counter()
    for device in devices:
        first = (device.get("eeps") or [{}])[0]
        eeps[str(first.get("eep") or "?")] += 1
    named = sum(1 for d in devices if d.get("friendlyId"))
    located = sum(1 for d in devices if d.get("location"))
    with_cfg = sum(
        1 for d in devices if (d.get("configuration") or {}).get("parameters")
    )
    lines = [
        tr(
            "Backup of {created} ({gateway_header})",
            created=backup.get("created"),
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
        complete = sum(
            1 for r in reads.values() if "configuration" in r and "linkTables" in r
        )
        lines.append(
            tr(
                "Radio readout: {complete} of {count} actuators complete",
                complete=complete,
                count=len(reads),
            )
        )
        lines.append(tr("Calendars: {count}", count=len(backup.get("calendars") or {})))
    else:
        lines.append(tr("Radio readout: not done (gateway cache only)"))
    errors = backup.get("errors") or []
    lines.append(tr("Errors: {count}", count=len(errors)))
    lines.extend(f"  {e.get('path')}: {e.get('error')}" for e in errors[:20])
    return lines
