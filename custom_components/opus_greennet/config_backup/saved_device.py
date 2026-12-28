"""What a gateway backup holds about each device, without any device key."""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from typing import Any

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr

from ..const import DOMAIN, KEY_CHANNEL
from ..coordinator import OpusGreenNetCoordinator
from ..protocol import MASKED_GATEWAY_ID, metadata_text
from .gateway_engine import (
    DEVICE_ID_RE,
    Places,
    as_object,
    as_objects,
    as_text,
    device_id,
    device_list,
    first_eep,
    is_actuator,
    place_text,
)
from .texts import tr

type Link = dict[str, Any]

SIDES = ("inbound", "outbound")
# Profiles of buttons and sensors: a link with one of them leads to no gateway.
SENDER_EEPS = ("A5-04-", "A5-07-", "A5-08-", "A5-20-", "A5-30-", "D5-", "F6-")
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
# What the gateway calls the values of the settings above; any other value is
# shown as it is.
ROCKER_VALUES = {
    "channel1": "Channel 1",
    "channel2": "Channel 2",
    "channelsAll": "Channel 1 + 2",
    "inactive": "Inactive",
}
VALUE_NAMES = {
    "dimmerMode": {
        "phaseControlLower": "Trailing edge",
        "phaseControlUpper": "Leading edge",
    },
    "functionExternalInput": ROCKER_VALUES,
    "functionRockerA": ROCKER_VALUES,
    "functionRockerB": ROCKER_VALUES,
    "ledChannel": ROCKER_VALUES,
    "ledColor": {"all": "Both", "green": "Green", "off": "Off", "red": "Red"},
    "operationMode": {
        "bottomOn": "Bottom on",
        "timer": "Timer",
        "toggle": "Toggle",
        "topOn": "Top on",
    },
}
# Measured by the device itself, not a setting.
READ_ONLY_PARAMETERS = frozenset({"lastVerticalMovementTime"})


@dataclass(frozen=True)
class Undo:
    """What a restore wrote to a device, to take it back."""

    # Name and room from before, None if there was none.
    label: str | None
    place: str | None
    # What was written, and all settings from before.
    name: str | None
    parameters: dict[str, Any]
    before: dict[str, Any]
    # The links that were added, and those from before.
    remove: dict[str, list[Link]]
    links: dict[str, list[Link]]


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
    units: dict[str, str] = field(default_factory=dict)
    # Only if this is to take back a restore.
    undo: Undo | None = None


def name_text(value: Any) -> str | None:
    """Return a name or room; a number counts as well, like in the integration."""
    return metadata_text(value).strip() or None


def _parameters(document: Any) -> Iterator[tuple[str, dict[str, Any]]]:
    """Yield the entries of a ``configuration`` block with their key.

    An entry ``channel`` says which channel the following ones belong to. Their
    key then ends in ``#`` and the channel, so no channel hides another one.
    """
    block = as_object(as_object(document).get("configuration"))
    channel = block.get("channel", 0)
    for entry in as_objects(block.get("parameters")):
        if (key := entry.get("key")) == KEY_CHANNEL:
            channel = entry.get("value")
        elif isinstance(key, str):
            yield key if str(channel) == "0" else f"{key}#{channel}", entry


def parameter_values(document: Any) -> dict[str, Any]:
    """Return key and value of a ``configuration`` block."""
    return {
        key: entry["value"]
        for key, entry in _parameters(document)
        if isinstance(entry.get("value"), (str, int, float))
    }


def parameter_units(document: Any) -> dict[str, str]:
    """Return the units a ``configuration`` block names, by key."""
    return {
        key: unit
        for key, entry in _parameters(document)
        if (unit := as_text(entry.get("unit")))
    }


def parameter_name(key: str) -> str:
    """Return the name of a setting for the page."""
    base, _, channel = key.partition("#")
    name = tr(PARAMETER_NAMES.get(base, base))
    return f"{name} ({tr('channel {channel}', channel=channel)})" if channel else name


def _has_links(document: Any) -> bool:
    """Tell a table that was read, even an empty one, from one that was not."""
    block = as_object(as_object(document).get("linkTables"))
    return any(isinstance(block.get(side), list) for side in SIDES)


def links_of(document: Any) -> dict[str, list[Link]]:
    """Return both sides of a ``linkTables`` block."""
    block = as_object(as_object(document).get("linkTables"))
    return {
        side: [e for e in as_objects(block.get(side)) if as_text(e.get("deviceId"))]
        for side in SIDES
    }


def source_eurid(backup: Mapping[str, Any]) -> str | None:
    """Return the ID of the gateway a backup came from; it is for matching only."""
    info = as_object(as_object(backup.get("system_info")).get("systemInfo"))
    eurid = as_text(backup.get("eurid")) or as_text(info.get("eurid"))
    return eurid.upper() if eurid else None


def saved_devices(backup: Mapping[str, Any]) -> dict[str, SavedDevice]:
    """Read the devices of a backup; radio reads win over the gateway's cache."""
    own = source_eurid(backup) or MASKED_GATEWAY_ID
    gateway_ids = {MASKED_GATEWAY_ID, own.casefold()}
    radio = as_object(backup.get("radio_reads"))
    found: dict[str, SavedDevice] = {}
    for device in as_objects(backup.get("devices")):
        if (key := device_id(device)) is None:
            continue
        read = as_object(radio.get(key))
        tables = read.get("linkTables")
        links = links_of(tables if _has_links(tables) else device)
        repeater = as_object(read.get("repeaterState")).get("repeaterState")
        found[key] = SavedDevice(
            device_id=key,
            name=name_text(device.get("friendlyId")),
            location=name_text(device.get("location")),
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
            repeater=as_text(repeater) or as_text(device.get("repeaterState")),
            units=parameter_units(device) | parameter_units(read.get("configuration")),
        )
    return found


def link_parameters(link: Link) -> dict[str, Any]:
    """Return key and value of a link's parameters."""
    return {
        str(p.get("key")): p.get("value") for p in as_objects(link.get("parameters"))
    }


def is_unused(value: Any) -> bool:
    """Tell a function of a link that is off: the gateway lists those as well."""
    return value is False or (isinstance(value, str) and value.casefold() == "false")


def value_text(value: Any) -> str:
    """Return a value as the gateway writes it: true, not True."""
    return str(value).lower() if isinstance(value, bool) else str(value)


def setting_text(key: str, value: Any, units: Mapping[str, str] | None = None) -> str:
    """Return the value of a setting as words, or as a number with its unit."""
    names = VALUE_NAMES.get(key.partition("#")[0], {})
    if isinstance(value, str) and value in names:
        return tr(names[value])
    text = value_text(value)
    return f"{text} {units[key]}" if units and key in units else text


def link_name(
    link: Link, labels: Mapping[str, str] | None = None, side: str = "inbound"
) -> str:
    """Name the linked device, with its ID.

    A device that nobody knows can be another gateway, also one that is no longer
    in use. Its ID is its password, so only the end of it is shown. ``labels`` has
    an empty text for a known device without a name.
    """
    linked = str(link["deviceId"])
    if label := (labels or {}).get(linked.upper()):
        return f"{label}, {linked}"
    if side == "inbound" and str(link.get("eep")).upper().startswith(SENDER_EEPS):
        return linked
    # Also inside a longer text: whatever it is, it is not a device ID then.
    known = linked.upper() in (labels or {}) or not DEVICE_ID_RE.fullmatch(linked)
    return linked if known else f"…{linked[-4:]}"


def unknown_receivers(
    tables: Iterable[Mapping[str, Iterable[Link]]], labels: Mapping[str, str]
) -> set[str]:
    """Return the IDs of devices nobody knows that others report to.

    One of them can be a gateway that is no longer in use. It can also be linked
    like a button, and ``link_name`` shows a button in full.
    """
    linked = {str(link["deviceId"]) for t in tables for link in t["outbound"]}
    return {
        key
        for key in linked
        if DEVICE_ID_RE.fullmatch(key) and key.upper() not in labels
    }


def describe_link(
    link: Link, labels: Mapping[str, str] | None = None, side: str = "inbound"
) -> str:
    """Name everything that a link consists of, the linked device first."""
    name = link_name(link, labels, side)
    parts = [str(link["eep"])] if "eep" in link else []
    if "channel" in link:
        parts.append(tr("channel {channel}", channel=link["channel"]))
    parts.extend(
        tr("rocker {value}", value=value)
        if key == "rocker"
        else f"{key} = {value_text(value)}"
        for key, value in link_parameters(link).items()
    )
    return f"{name} ({', '.join(parts)})" if parts else name


def saved_values(
    device: SavedDevice, labels: Mapping[str, str] | None = None
) -> dict[str, list[str]]:
    """Return settings and links as text, for setting them by hand."""
    settings = [
        f"{parameter_name(key)}: {setting_text(key, value, device.units)}"
        for key, value in device.parameters.items()
        if key.partition("#")[0] not in READ_ONLY_PARAMETERS
    ]
    if device.repeater:
        settings.append(tr("Repeater: {state}", state=device.repeater))
    return {"settings": settings} | {
        side: [describe_link(link, labels, side) for link in device.links[side]]
        for side in SIDES
    }


def device_labels(found: Mapping[str, SavedDevice], places: Places) -> dict[str, str]:
    """Return name and room by ID, first as in Home Assistant.

    A button may only be known there, a deleted device only in the backup. Without
    a name the text is empty: ``link_name`` has to know the device all the same.
    """
    saved = {key: place_text(d.name, d.location) or "" for key, d in found.items()}
    here = {key: place_text(*place) for key, place in places.items()}
    named = {key: label for key, label in here.items() if label}
    return dict.fromkeys(here, "") | saved | named


def restore_title(device: SavedDevice, places: Places) -> tuple[str, str]:
    """Return the saved name, and where the device is and its name here."""
    before = device.undo.label if device.undo else None
    name = device.name or before or device.device_id
    # The room is not written, so ``location`` does not have it.
    room = device.undo.place if device.undo else device.location
    here, area = places.get(device.device_id, (None, None))
    notes = [room] if room else []
    if here and here.strip() == name:
        here = None
    if area == room:
        area = None
    if other := place_text(here, area) if here else area:
        notes.append(tr("in Home Assistant: {name}", name=other))
    return name, ", ".join(notes)


def restore_label(device: SavedDevice, places: Places) -> str:
    """Name a device for writing it back: as saved, then as in Home Assistant."""
    name, place = restore_title(device, places)
    return f"{name} ({place})" if place else name


@callback
def async_places(
    hass: HomeAssistant, entry_id: str | None
) -> dict[str, tuple[str | None, str | None]]:
    """Return name and area of every device in Home Assistant, by upper-case ID.

    A device can be known to several gateways; the one of ``entry_id`` counts first.
    """
    areas, registry = ar.async_get(hass), dr.async_get(hass)
    entries = hass.config_entries.async_entries(DOMAIN)
    devices = [
        device
        for entry in sorted(entries, key=lambda entry: entry.entry_id == entry_id)
        for device in dr.async_entries_for_config_entry(registry, entry.entry_id)
    ]
    places: dict[str, tuple[str | None, str | None]] = {}
    for device in devices:
        area = areas.async_get_area(device.area_id) if device.area_id else None
        for identifier in device.identifiers:
            # The gateway itself has no underscore; its ID must not be shown.
            if identifier[0] == DOMAIN and "_" in identifier[1]:
                key = identifier[1].rpartition("_")[2].upper()
                name = device.name_by_user or device.name
                # Without a name on the gateway the ID stands in for it.
                named = name if name and name.upper() != key else None
                places[key] = (named, area.name if area else None)
    return places


async def async_present_devices(
    coordinator: OpusGreenNetCoordinator,
) -> dict[str, dict[str, Any]]:
    """Return the devices the gateway knows now (no radio), by upper-case ID.

    An answer without a device list raises; it does not mean "no devices".
    """
    devices, _ = device_list(await coordinator.client.async_get("/devices"))
    # Some firmware lists the gateway itself. It is never a restore target.
    own = coordinator.eag_id.upper()
    return {
        key: device for device in devices if (key := device_id(device)) and key != own
    }
