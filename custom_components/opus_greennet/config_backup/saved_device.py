"""What a gateway backup holds about each device, without any device key."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from ..coordinator import OpusGreenNetCoordinator
from ..protocol import MASKED_GATEWAY_ID
from .gateway_engine import device_id, is_actuator
from .texts import tr

type Link = dict[str, Any]

SIDES = ("inbound", "outbound")
# Names for the page; any other setting is shown with its own key.
PARAMETER_NAMES = {
    "dimmerMode": "Dimming mode",
    "functionExternalInput": "External input function",
    "functionRockerA": "Rocker A function",
    "functionRockerB": "Rocker B function",
    "illuminationThreshold": "Brightness threshold",
    "ledChannel": "LED channel",
    "ledColor": "LED colour",
    "longPress": "Long press time",
    "lowerLimit": "Lower dimming limit",
    "maxHoldingTime": "Maximum holding time",
    "operationMode": "Operating mode",
    "rampingTime": "Dimming ramp",
    "rotationTime": "Slat rotation time",
    "routingTime": "Routing",
    "shortPress": "Short press time",
    "switchOffWarning": "Switch-off warning",
    "switchOffWarningSignal": "Warning signal duration",
    "timer": "Timer",
    "timerLong": "Timer after a long press",
    "upperLimit": "Upper dimming limit",
    "verticalMovementTime": "Travel time",
}
# Measured by the device itself, not a setting.
READ_ONLY_PARAMETERS = frozenset({"lastVerticalMovementTime"})


@dataclass(frozen=True)
class SavedDevice:
    """What a backup holds about one device; never any device key."""

    device_id: str
    name: str | None
    location: str | None
    eep: str | None
    actuator: bool
    parameters: dict[str, Any]
    links: dict[str, list[Link]]
    repeater: str | None = None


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


def parameter_values(document: Any) -> dict[str, Any]:
    """Return key and value of a ``configuration`` block."""
    block = as_object(as_object(document).get("configuration"))
    return {
        entry["key"]: entry["value"]
        for entry in as_objects(block.get("parameters"))
        if isinstance(entry.get("key"), str)
        and isinstance(entry.get("value"), (str, int, float))
    }


def _links(document: Any) -> dict[str, list[Link]]:
    """Return both sides of a ``linkTables`` block."""
    block = as_object(as_object(document).get("linkTables"))
    return {
        side: [e for e in as_objects(block.get(side)) if as_text(e.get("deviceId"))]
        for side in SIDES
    }


def saved_devices(backup: Mapping[str, Any]) -> dict[str, SavedDevice]:
    """Read the devices of a backup; radio reads win over the gateway's cache."""
    info = as_object(backup.get("system_info"))
    own = as_text(as_object(info.get("systemInfo")).get("eurid"))
    gateway_ids = {MASKED_GATEWAY_ID, (own or MASKED_GATEWAY_ID).casefold()}
    radio = as_object(backup.get("radio_reads"))
    found: dict[str, SavedDevice] = {}
    for device in as_objects(backup.get("devices")):
        if (key := device_id(device)) is None:
            continue
        read = as_object(radio.get(key))
        links = _links(read.get("linkTables") if "linkTables" in read else device)
        found[key] = SavedDevice(
            device_id=key,
            name=as_text(device.get("friendlyId")),
            location=as_text(device.get("location")),
            eep=first_eep(device),
            actuator=is_actuator(device),
            parameters=parameter_values(read.get("configuration"))
            or parameter_values(device),
            # The link to the gateway of that time: learning in created the one
            # to the present gateway.
            links={
                side: [
                    e for e in entries if e["deviceId"].casefold() not in gateway_ids
                ]
                for side, entries in links.items()
            },
            repeater=as_text(device.get("repeaterState")),
        )
    return found


def link_parameters(link: Link) -> dict[str, Any]:
    """Return key and value of a link's parameters."""
    return {
        str(p.get("key")): p.get("value") for p in as_objects(link.get("parameters"))
    }


def describe_link(link: Link) -> str:
    """Name everything that a link consists of."""
    parts = [str(link["eep"])] if "eep" in link else []
    if "channel" in link:
        parts.append(tr("channel {channel}", channel=link["channel"]))
    parts.extend(
        tr("rocker {value}", value=value) if key == "rocker" else f"{key} = {value}"
        for key, value in link_parameters(link).items()
    )
    return f"{link['deviceId']} ({', '.join(parts)})" if parts else link["deviceId"]


def saved_values(device: SavedDevice) -> dict[str, list[str]]:
    """Return settings and links as text, for setting them by hand."""
    settings = [
        f"{tr(PARAMETER_NAMES.get(key, key))}: {value}"
        for key, value in device.parameters.items()
        if key not in READ_ONLY_PARAMETERS
    ]
    if device.repeater:
        settings.append(tr("Repeater: {state}", state=device.repeater))
    return {
        "settings": settings,
        "inbound": [describe_link(link) for link in device.links["inbound"]],
        "outbound": [describe_link(link) for link in device.links["outbound"]],
    }


async def async_present_devices(
    coordinator: OpusGreenNetCoordinator,
) -> dict[str, dict[str, Any]]:
    """Return the devices the gateway knows now (no radio), by upper-case ID."""
    document: dict[str, Any] = dict(await coordinator.client.async_get("/devices"))
    return {
        key: device
        for device in as_objects(document.get("devices"))
        if (key := device_id(device)) is not None
    }
