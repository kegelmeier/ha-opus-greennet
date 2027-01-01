"""Save devices before something is written back to them, and take that back.

What is overwritten is known from the check: right before writing, each device is
compared again, and anything that differs from the check stops it. The values of
the check are therefore exactly those that get lost, and saving them takes no
further radio read.

The result is a gateway backup like any other, with the devices to be written
only. Its block ``undo`` names what was to be written. Afterwards ``narrow`` leaves
only what was sent, and an undo touches nothing else.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Collection, Iterable, Mapping
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

from ..coordinator import OpusGreenNetCoordinator
from . import gateway_engine
from .gateway_engine import as_object, as_objects, as_text, device_id
from .gateway_restore import DevicePlan, link_key
from .saved_device import SIDES, Link, SavedDevice, Undo, name_text, saved_devices
from .store import SAFETY
from .texts import tr

KEY = "undo"
# In it: the backup that was written back.
RESTORED = "restored"


def _only_in(links: Iterable[Any], others: Iterable[Any]) -> list[Any]:
    """Return the links that the other list does not hold as often."""
    left = Counter(map(link_key, others))
    found = []
    for link in links:
        if left[key := link_key(link)]:
            left[key] -= 1
        else:
            found.append(link)
    return found


def _written(plan: DevicePlan) -> dict[str, Any]:
    """Name what a plan is going to write."""
    before, after = plan.links or {}, plan.tables or {}
    return {
        "name": plan.name,
        "parameters": plan.parameters,
        "links": {
            side: {
                "added": _only_in(links, before.get(side, [])),
                "removed": _only_in(before.get(side, []), links),
            }
            for side, links in after.items()
        },
    }


def document(
    coordinator: OpusGreenNetCoordinator, plans: Iterable[DevicePlan], source: str
) -> dict[str, Any]:
    """Return a backup of the devices as they are before ``plans`` are written."""
    plans = list(plans)
    ids = [plan.device_id.upper() for plan in plans]
    return {
        "format": gateway_engine.FORMAT_NAME,
        "version": gateway_engine.FORMAT_VERSION,
        "created": datetime.now(UTC).isoformat(timespec="seconds"),
        "radio": True,
        "system_info": {"systemInfo": dict(coordinator.gateway_info)},
        "gateway_header": None,
        "devices": [plan.read["device"] for plan in plans],
        "states": None,
        "radio_reads": {
            key: {part: value for part, value in plan.read.items() if part != "device"}
            for key, plan in zip(ids, plans, strict=True)
        },
        "calendars": {},
        "errors": [],
        "interrupted": None,
        "eurid": coordinator.eag_id,
        KEY: {
            "source": source,
            "labels": dict(plans[0].labels) if plans else {},
            "devices": {
                key: _written(plan) for key, plan in zip(ids, plans, strict=True)
            },
        },
    }


def narrow(before: dict[str, Any], plans: Iterable[DevicePlan]) -> dict[str, Any]:
    """Keep only what was sent of a ``document``, now that ``plans`` are written.

    A device or a part that was left alone in the end had changed meanwhile, or was
    out of reach: an undo would set it to a state that nobody has overwritten.
    """
    sent = {plan.device_id.upper(): plan.sent for plan in plans if plan.sent}
    block = before[KEY]
    empty: dict[str, Any] = {"name": None, "parameters": {}, "links": {}}
    parts = {"name": "name", "parameters": "settings", "links": "links"}
    return {
        **before,
        "devices": [d for d in before["devices"] if device_id(d) in sent],
        "radio_reads": {
            key: read for key, read in before["radio_reads"].items() if key in sent
        },
        KEY: {
            **block,
            "devices": {
                key: {
                    field: written[field] if part in sent[key] else empty[field]
                    for field, part in parts.items()
                }
                for key, written in block["devices"].items()
                if key in sent
            },
        },
    }


def is_undo(backup: Mapping[str, Any], backup_id: str = SAFETY) -> bool:
    """Tell a backup that was made right before writing from any other.

    Its name has to say so as well. Only an undo removes links, and an uploaded file
    is marked in the list if its name says that it is one.
    """
    return SAFETY in backup_id and isinstance(backup.get(KEY), dict)


def restored(backup: Mapping[str, Any]) -> str | None:
    """Return the backup that was written back and is taken back with this one."""
    found = as_object(backup.get(KEY)).get(RESTORED)
    return found if isinstance(found, str) else None


def labels(backup: Mapping[str, Any]) -> dict[str, str]:
    """Return the names of the linked devices, as shown when it was written."""
    saved = as_object(as_object(backup.get(KEY)).get("labels"))
    return {key: name for key, name in saved.items() if isinstance(name, str)}


def known_labels(
    backup: Mapping[str, Any], names: Mapping[str, str], present: Iterable[str] = ()
) -> dict[str, str]:
    """Return the names of all known devices, also of those in ``labels`` only.

    ``present`` are the devices of the gateway. The text is empty without a name.
    """
    named = {key: name for key, name in names.items() if name}
    return dict.fromkeys((*present, *names), "") | labels(backup) | named


def marked_labels(names: Mapping[str, str], known: Collection[str]) -> dict[str, str]:
    """Say of each name that only the backup has where it comes from.

    A file can give the transmitter of somebody else the name of a wall switch.
    """
    # A backup from before writing repeats the names of the one that was written.
    mark = tr("{name} (according to the backup)", name="")
    return {
        key: name
        if not name or key in known or name.endswith(mark)
        else tr("{name} (according to the backup)", name=name)
        for key, name in names.items()
    }


def _links(written: Mapping[str, Any], what: str) -> dict[str, list[Link]]:
    sides = as_object(written.get("links"))
    return {
        side: [
            link
            for link in as_objects(as_object(sides.get(side)).get(what))
            if as_text(link.get("deviceId"))
        ]
        for side in SIDES
    }


def undo_devices(backup: Mapping[str, Any]) -> dict[str, SavedDevice]:
    """Return the devices with only what has to be written to undo it."""
    written = as_object(as_object(backup.get(KEY)).get("devices"))
    found = {}
    for key, device in saved_devices(backup).items():
        if not isinstance(did := written.get(key), dict):
            continue
        name = name_text(did.get("name"))
        parameters = as_object(did.get("parameters"))
        found[key] = replace(
            device,
            name=device.name if name else None,
            # The page never writes a room.
            location=None,
            actuator=True,
            parameters={
                key: value
                for key, value in device.parameters.items()
                if key in parameters
            },
            links=_links(did, "removed"),
            undo=Undo(
                label=device.name,
                place=device.location,
                name=name,
                parameters=parameters,
                before=device.parameters,
                remove=_links(did, "added"),
                links=device.links,
            ),
        )
    return found
