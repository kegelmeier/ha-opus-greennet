"""Back up and restore what Home Assistant keeps around one integration.

The backup covers the integration's devices and entities (names, entity IDs,
areas, labels, aliases, categories, icons, hidden/disabled flags, entity
options), every helper that builds on them (Switch as X, groups, template
helpers and other config entry helpers, input_* and similar storage helpers),
the automations, scripts and scenes that use them, and the floors, areas,
labels and categories they live in.

The restore matches devices and entities by their unique ID with the gateway
prefix taken off, so a backup also fits after the gateway was deleted and added
again, or after it was replaced by another gateway that learned the same
EnOcean devices. A restore is a dry run unless ``args.apply`` is set.

Only the Home Assistant API is used, called in-process by ``client.py``.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import re
from collections.abc import AsyncIterator, Callable, Iterable
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import partial
from hashlib import sha256
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from homeassistant.util import slugify

from .texts import BAD, GOOD, WARN, tr, when_text

_LOGGER = logging.getLogger(__name__)

if TYPE_CHECKING:
    from .client import InternalClient


FORMAT_NAME = "ha-integration-backup"
FORMAT_VERSION = 1
DEFAULT_INTEGRATION = "opus_greennet"
GATEWAY_PLACEHOLDER = "@GW@"

STORAGE_HELPER_DOMAINS = (
    "input_boolean",
    "input_button",
    "input_datetime",
    "input_number",
    "input_select",
    "input_text",
    "counter",
    "timer",
    "schedule",
)
CONFIG_KINDS = ("script", "scene", "automation")
# "perform_action" is what a dashboard button calls.
ACTION_KEYS = ("action", "service", "service_template", "perform_action")
# Registry platform of the entities each kind creates.
CONFIG_KIND_PLATFORM = {
    "automation": "automation",
    "script": "script",
    "scene": "homeassistant",
}
# How a target names what is in an area, on a floor or has a label.
PLACE_KEYS = ("area_id", "floor_id", "label_id")
# The action that sends a robot vacuum to an area has a key of its own.
PLACE_FIELDS = {kind: kind for kind in PLACE_KEYS} | {"cleaning_area_id": "area_id"}
# The generated dashboard of all areas: which ones it hides, and their order.
PLACE_LISTS = {"areas_display": "area_id", "floors_display": "floor_id"}
CATEGORY_SCOPES = ("automation", "script", "scene", "helpers")
BLUEPRINT_DOMAINS = ("automation", "script", "template")
# What a restore cannot do without. They belong to Home Assistant itself and can
# change with a new version; they are looked for before anything is written.
NEEDED_COMMANDS = (
    "config/area_registry/create",
    "config/area_registry/update",
    "config/category_registry/create",
    "config/device_registry/update",
    "config/entity_registry/list",
    "config/entity_registry/update",
    "config/floor_registry/create",
    "config/label_registry/create",
    "config_entries/update",
)
# Entity option domains that an integration owns; they are rebuilt, not copied.
OWNED_OPTION_DOMAINS = frozenset({"switch_as_x"})
OWNED_OPTION_SUFFIX = ".private"
# Gateway options that switch on something the integration asks the user to
# confirm after a warning. A restore never switches them on by itself.
CONFIRMED_OPTIONS = frozenset({"allow_setting_writes"})
# The entry of this integration's options menu that leads to those options.
OPTIONS_MENU_STEP = "write_access"
# Seconds of a full run by device and channel, for blinds that report none. The
# integration keeps them in the options of the entry, but in no form.
TRAVEL_TIMES = "cover_travel_times"
# In an undo: only the travel times that a restore has changed, None for none.
TIMES_BEFORE = "travel_times_before"
TRAVEL_SECONDS = (0.1, 300.0)
# Marks the state before a restore: restoring it takes that restore back.
SAFETY = "safety"
# What a backup may leave out. Gateways, devices, entities, floors, areas and
# labels are always in it: nothing else could be matched without them.
OPTIONAL_PARTS = ("helpers", "configs", "dashboards")

ENTITY_ID_RE = re.compile(r"(?<![\w.])([a-z_][a-z0-9_]*\.[a-z0-9_]+)(?![\w.])")
# The other way to name an entity in a template: states.light.lamp.state
STATES_RE = re.compile(r"(?<![\w.])(states\.)([a-z_][a-z0-9_]*\.[a-z0-9_]+)(?!\w)")
HEX_ID_RE = re.compile(r"(?<![0-9A-Za-z])([0-9a-f]{32})(?![0-9A-Za-z])")
REGISTRY_WAIT_SECONDS = 15.0
# Where a group or template helper stores what kind it is.
HELPER_TYPE_KEYS = frozenset({"group_type", "template_type"})
# Home Assistant calls its first dashboard either this or nothing at all.
OVERVIEW = "lovelace"
DASHBOARD_FIELDS = ("title", "icon", "show_in_sidebar", "require_admin")


class HAError(Exception):
    """Raised when Home Assistant answers with an error."""


# Where the output goes; the page collects it per job.
OUTPUT: ContextVar[Callable[[str], None] | None] = ContextVar("OUTPUT", default=None)


def say(text: str = "") -> None:
    """Hand one piece of output to the caller, or log it."""
    if (sink := OUTPUT.get()) is None:
        _LOGGER.debug("%s", text)
    else:
        sink(text)


# --------------------------------------------------------------------------
# Shared helpers
# --------------------------------------------------------------------------


def entity_domain(entity_id: str) -> str:
    """Return the domain part of an entity ID."""
    return entity_id.split(".", 1)[0]


def config_path(kind: str, key: str) -> str:
    """Return the REST path of one automation, script or scene."""
    # The key can come from a file: it must stay one part of the path.
    return f"/api/config/{kind}/config/{quote(key, safe='')}"


def referenced_tokens(obj: Any) -> tuple[set[str], set[str]]:
    """Return entity-ID-like and 32-hex tokens found anywhere in obj."""
    entities: set[str] = set()
    ids: set[str] = set()
    # Text by text: written as JSON, a line break would stick to the next word.
    queue = [obj]
    while queue:
        item = queue.pop()
        if isinstance(item, str):
            entities.update(ENTITY_ID_RE.findall(item))
            entities.update(found[1] for found in STATES_RE.findall(item))
            ids.update(HEX_ID_RE.findall(item))
        elif isinstance(item, dict):
            queue.extend((*item, *item.values()))
        elif isinstance(item, (list, tuple, set, frozenset)):
            queue.extend(item)
    return entities, ids


def find_gateway_prefix(identifiers: Iterable[str]) -> str | None:
    """Find the gateway ID that prefixes all device identifiers of an entry.

    The gateway device carries the bare gateway ID, every other device
    ``<gateway>_<device>``. Returns None when no such prefix exists.
    """
    values = sorted(set(identifiers), key=len)
    for candidate in values:
        others = [value for value in values if value != candidate]
        if others and all(value.startswith(f"{candidate}_") for value in others):
            return candidate
    return None


def portable(value: str, prefixes: Iterable[str]) -> str:
    """Replace a known gateway prefix by a placeholder."""
    for prefix in prefixes:
        if value == prefix:
            return GATEWAY_PLACEHOLDER
        if value.startswith(f"{prefix}_"):
            return GATEWAY_PLACEHOLDER + value[len(prefix) :]
    return value


def device_entry_ids(device: dict[str, Any]) -> set[str]:
    """Return the config entries of a device in Home Assistant's device list.

    ``config_entries`` is the old list, which Home Assistant can take away with
    2027.8. ``config_entry_id`` takes its place.
    """
    entry_ids = set(device.get("config_entries") or [])
    if entry_id := device.get("config_entry_id"):
        entry_ids.add(entry_id)
    return entry_ids


def device_keys(
    device: dict[str, Any], integration: str, prefixes: list[str]
) -> list[str]:
    """Return the portable keys of a device for one integration."""
    return sorted(
        portable(str(ident), prefixes)
        for domain, ident in device.get("identifiers", [])
        if domain == integration
    )


def entity_key(entry: dict[str, Any], prefixes: list[str]) -> str:
    """Return the portable key of an integration entity."""
    uid = portable(str(entry["unique_id"]), prefixes)
    return f"{entity_domain(entry['entity_id'])}|{uid}"


def flow_values(fields: list[dict[str, Any]]) -> dict[str, Any]:
    """Read the current values a flow form shows (suggested values, defaults)."""
    values: dict[str, Any] = {}
    for item in fields:
        name = item.get("name")
        if not name:
            continue
        if item.get("type") == "expandable":
            nested = flow_values(item.get("schema") or [])
            if nested:
                values[name] = nested
            continue
        description = item.get("description") or {}
        if isinstance(description, dict) and "suggested_value" in description:
            values[name] = description["suggested_value"]
        elif "default" in item:
            values[name] = item["default"]
    return values


def flow_payload(
    fields: list[dict[str, Any]], values: dict[str, Any], title: str | None
) -> tuple[dict[str, Any], list[str]]:
    """Fill a config flow form from saved values; return payload and gaps."""
    payload: dict[str, Any] = {}
    missing: list[str] = []
    for item in fields:
        name = item.get("name")
        if not name:
            continue
        if item.get("type") == "expandable":
            nested_values = values.get(name)
            nested, gaps = flow_payload(
                item.get("schema") or [],
                nested_values if isinstance(nested_values, dict) else {},
                None,
            )
            if nested:
                payload[name] = nested
            missing.extend(f"{name}.{gap}" for gap in gaps)
            continue
        if values.get(name) is not None:
            payload[name] = values[name]
        elif name == "name" and title:
            payload[name] = title
        elif item.get("required") and "default" not in item:
            missing.append(name)
    return payload, missing


def unsaved_fields(fields: list[dict[str, Any]], values: dict[str, Any]) -> list[str]:
    """Return the fields of a form the backup holds nothing about."""
    names = [str(item["name"]) for item in fields if item.get("name")]
    return [name for name in names if name != "name" and name not in values]


def category_payload(scope: str, category: dict[str, Any]) -> dict[str, Any]:
    """Build the values that create a category."""
    payload = {"scope": scope, "name": category["name"]}
    if category.get("icon"):
        payload["icon"] = category["icon"]
    return payload


KEEP = object()


def area_names(backup: dict[str, Any]) -> dict[str, str]:
    """Return the names of the saved areas by ID."""
    return {
        area["area_id"]: area["name"]
        for area in backup.get("areas") or []
        if area.get("area_id") and area.get("name")
    }


def device_title(device: dict[str, Any], areas: dict[str, str]) -> str:
    """Name a saved device with its room."""
    name = device.get("name_by_user") or device.get("name") or device.get("id") or "?"
    area_id = device.get("area_id")
    area = areas.get(area_id) if isinstance(area_id, str) else None
    return f"{name} ({area})" if area else str(name)


def _short_id(prefix: Any) -> str:
    """Return the end of a gateway ID: the whole one is the factory password."""
    return f"…{str(prefix)[-4:]}" if prefix else "?"


# As versions before 1.2 named an entry; now only four characters are left.
GENERATED_TITLE_RE = re.compile(
    r"Opus GreenNet \(([0-9A-F]{8}|[0-9A-F]{4})\)", re.IGNORECASE
)


def gateway_ids(backup: dict[str, Any]) -> set[str]:
    """Return the IDs of the saved gateways, to keep them off the page."""
    found = set()
    for gateway in backup.get("gateways") or []:
        for part in GENERATED_TITLE_RE.findall(str(gateway.get("title"))):
            if len(part) > 4:
                found.add(part)
        if isinstance(prefix := gateway.get("prefix"), str) and prefix:
            found.add(prefix)
    return found


def custom_title(gateway: dict[str, Any]) -> str | None:
    """Return a gateway title the user chose, None for the generated one.

    The integration names a new entry after the gateway ID (the whole ID or
    its last four characters, e.g. "Opus GreenNet (C3D4)"); such a title
    belongs to the old gateway and is not carried over to a new one.
    """
    title = gateway.get("title")
    prefix = gateway.get("prefix")
    if not title:
        return None
    if prefix and (prefix in title or f"({prefix[-4:]})" in title):
        return None
    if not prefix and GENERATED_TITLE_RE.fullmatch(str(title)):
        return None
    return str(title)


def flag_change(saved: str | None, current: str | None) -> Any:
    """Decide how to set disabled_by or hidden_by; KEEP leaves it alone.

    Home Assistant accepts only None and "user". An entity that was on in the
    backup is switched on again, also when the integration switched it off
    (the default for diagnostic entities). One the user switched off is
    switched off again. Other reasons (integration, helper, config entry,
    device) are set by Home Assistant itself and left alone.
    """
    if saved is None and current in ("user", "integration"):
        return None
    if saved == "user" and current is None:
        return "user"
    return KEEP


@dataclass
class Maps:
    """Old-to-new ID maps used to rewrite references."""

    entity_ids: dict[str, str] = field(default_factory=dict)
    hex_ids: dict[str, str] = field(default_factory=dict)
    areas: dict[str, str] = field(default_factory=dict)
    floors: dict[str, str] = field(default_factory=dict)
    labels: dict[str, str] = field(default_factory=dict)
    categories: dict[str, str] = field(default_factory=dict)
    # Registry IDs that were found and replaced; of floors, areas and labels with
    # their kind in front, because two of them can have the same ID.
    used: set[str] = field(default_factory=set)
    # Saved floors, areas, labels and categories that could not be created.
    lost: set[tuple[str, str]] = field(default_factory=set)

    def area(self, value: str | None) -> str | None:
        """Map an area ID."""
        return self.areas.get(value, value) if value else value

    def floor(self, value: str | None) -> str | None:
        """Map a floor ID."""
        return self.floors.get(value, value) if value else value

    def label_list(self, values: Iterable[str]) -> list[str]:
        """Map label IDs; one that could not be created is left out."""
        return sorted(
            self.labels.get(value, value)
            for value in values
            if ("label_id", value) not in self.lost
        )

    def entity(self, entity_id: str) -> str:
        """Map an entity ID."""
        return self.entity_ids.get(entity_id, entity_id)

    def _hex_id(self, match: re.Match[str]) -> str:
        old = match.group(1)
        if old in self.hex_ids:
            self.used.add(old)
        return self.hex_ids.get(old, old)

    def _string(self, text: str) -> str:
        if self.hex_ids:
            text = HEX_ID_RE.sub(self._hex_id, text)
        if self.entity_ids:
            text = ENTITY_ID_RE.sub(
                lambda m: self.entity_ids.get(m.group(1), m.group(1)), text
            )
            text = STATES_RE.sub(lambda m: m.group(1) + self.entity(m.group(2)), text)
        return text

    def rewrite(self, obj: Any, *, dashboard: bool = False) -> Any:
        """Return a copy of obj with all known references mapped.

        The cards of a ``dashboard`` name their area under ``area``.
        """
        if isinstance(obj, str):
            return self._string(obj)
        if isinstance(obj, list):
            return [self.rewrite(item, dashboard=dashboard) for item in obj]
        if isinstance(obj, dict):
            result: dict[str, Any] = {}
            for key, value in obj.items():
                new_key = self._string(key) if isinstance(key, str) else key
                if dashboard and key == "area":
                    result[new_key] = self._map_place(value, "area_id")
                elif key in PLACE_FIELDS:
                    result[new_key] = self._map_place(value, PLACE_FIELDS[key])
                elif dashboard and key in PLACE_LISTS and isinstance(value, dict):
                    result[new_key] = {
                        name: self._map_place(places, PLACE_LISTS[key])
                        for name, places in value.items()
                    }
                elif dashboard and key == "areas_options" and isinstance(value, dict):
                    result[new_key] = {
                        self._map_place(area, "area_id"): self.rewrite(
                            settings, dashboard=True
                        )
                        for area, settings in value.items()
                    }
                else:
                    result[new_key] = self.rewrite(value, dashboard=dashboard)
            return result
        return obj

    def places(self, kind: str) -> dict[str, str]:
        """Return the IDs of floors, areas or labels."""
        return {
            "area_id": self.areas,
            "floor_id": self.floors,
            "label_id": self.labels,
        }[kind]

    def _map_place(self, value: Any, kind: str) -> Any:
        if isinstance(value, list):
            return [self._map_place(item, kind) for item in value]
        if not isinstance(value, str):
            return value
        new = self.places(kind).get(value, value)
        if new != value:
            self.used.add(f"{kind} {value}")
        return new

    def rewrite_config(self, config: Any, inputs: dict[str, str]) -> Any:
        """Rewrite an automation or script; ``inputs`` name an area or the like.

        A blueprint decides what an input is: its value alone does not tell.
        """
        fixed = self.rewrite(config)
        before, values = blueprint_values(config), blueprint_values(fixed)
        for name, kind in inputs.items():
            if name in values:
                # From the old value: twice would lead on to a third one.
                values[name] = self._map_place(before.get(name), kind)
        return fixed


def blueprint_values(config: Any) -> dict[str, Any]:
    """Return what an automation or script fills into its blueprint."""
    used = config.get("use_blueprint") if isinstance(config, dict) else None
    values = used.get("input") if isinstance(used, dict) else None
    return values if isinstance(values, dict) else {}


def place_inputs(blueprint: Any) -> dict[str, str]:
    """Return the inputs of a parsed blueprint that take areas, floors or labels."""
    found: dict[str, str] = {}
    head = blueprint.get("blueprint") if isinstance(blueprint, dict) else None
    groups = [head.get("input") if isinstance(head, dict) else None]
    for group in groups:
        for name, item in group.items() if isinstance(group, dict) else ():
            if not isinstance(item, dict):
                continue
            selector: Any = item.get("selector")
            if not isinstance(selector, dict):
                selector = {}
            for kind in PLACE_KEYS:
                if kind.removesuffix("_id") in selector:
                    found[str(name)] = kind
            if group is groups[0]:
                # A section has inputs of its own.
                groups.append(item.get("input"))
    return found


def named_places(config: Any, inputs: dict[str, str]) -> set[tuple[str, str]]:
    """Return the areas, floors and labels that an automation acts on."""
    values = blueprint_values(config)
    queue: list[tuple[str | None, Any]] = [
        (None, config),
        *((kind, values.get(name)) for name, kind in inputs.items()),
    ]
    found: set[tuple[str, str]] = set()
    while queue:
        kind, item = queue.pop()
        if isinstance(item, str):
            if kind is not None:
                found.add((kind, item))
        elif isinstance(item, list):
            queue.extend((kind, part) for part in item)
        elif isinstance(item, dict):
            queue.extend((PLACE_FIELDS.get(key), value) for key, value in item.items())
    return found


def plain_name(name: str) -> str:
    """Compare names like Home Assistant: without case and spaces."""
    return name.casefold().replace(" ", "")


class Report:
    """Collects what the run did or would do."""

    def __init__(self, dry_run: bool, keeps_existing: bool = False) -> None:
        """Start an empty report."""
        self.dry_run = dry_run
        # Without overwrite, existing items are left alone and not reported.
        self.keeps_existing = keeps_existing
        self.counts: dict[str, int] = {}
        self.manual: list[str] = []
        self.errors: list[str] = []
        # What the automations, scripts and scenes to be written will do.
        self.actions: set[str] = set()
        # Which existing automations and dashboards get pointed to what.
        self.references: list[str] = []
        self.steps: list[str] = []
        # Digests of what gets lost, so that a later edit is noticed.
        self.replaced: list[str] = []

    @property
    def plan(self) -> tuple[Any, ...]:
        """What the run would do, for comparing two dry runs."""
        return (self.steps, self.actions, self.references, self.replaced)

    def replaces(self, content: Any) -> None:
        """Note the present content that a change overwrites."""
        text = json.dumps(content, sort_keys=True, default=str)
        self.replaced.append(sha256(text.encode(errors="replace")).hexdigest())

    def step(self, title: str) -> None:
        """Print a section header."""
        say(f"\n== {title}")

    def action(self, kind: str, text: str) -> None:
        """Record a change."""
        # No mark yet: it is said before it is tried.
        say(f"  {text}")
        self.counts[kind] = self.counts.get(kind, 0) + 1
        self.steps.append(f"{kind}: {text}")

    def undo(self, kind: str) -> None:
        """Take back a change that was recorded and then failed."""
        self.counts[kind] -= 1
        if not self.counts[kind]:
            del self.counts[kind]

    def info(self, text: str) -> None:
        """Print a note."""
        say(f"  {text}")

    def todo(self, text: str) -> None:
        """Record something the user has to do by hand."""
        say(f"  {WARN}{text}")
        self.manual.append(text)

    def error(self, text: str) -> None:
        """Record a failure."""
        say(f"  {BAD}{text}")
        self.errors.append(text)

    def summary(self) -> None:
        """Print the final summary."""
        self.step(tr("Summary"))
        if not self.counts and (self.manual or self.errors):
            # A write without an answer may have arrived, so claim no more than this.
            self.info(
                tr("Nothing is changed automatically.")
                if self.dry_run
                else tr("No change confirmed.")
            )
        elif not self.counts and self.keeps_existing:
            text = tr("Nothing is missing. Existing items stay, even if they differ.")
            self.info(f"{GOOD}{text}")
        elif not self.counts:
            self.info(f"{GOOD}{tr('Nothing to do.')}")
        for kind, count in sorted(self.counts.items()):
            self.info(f"{kind}: {count}")
        if self.actions:
            self.step(tr("The content of the backup runs"))
            for line in sorted(self.actions):
                self.info(f"{WARN}{line}")
        if self.references:
            self.step(tr("Existing items will then point to other devices or entities"))
            for line in self.references:
                self.info(f"{WARN}{line}")
        if self.manual:
            self.step(tr("To be done by hand ({count})", count=len(self.manual)))
            for line in self.manual:
                self.info(f"{WARN}{line}")
        if self.errors:
            self.step(tr("Errors ({count})", count=len(self.errors)))
            for line in self.errors:
                self.info(f"{BAD}{line}")
        if self.dry_run:
            say(tr("This was a dry run. Nothing was changed."))


# --------------------------------------------------------------------------
# Reading Home Assistant
# --------------------------------------------------------------------------


@dataclass
class Snapshot:
    """Registries and states as Home Assistant has them right now."""

    entities: list[dict[str, Any]]
    devices: list[dict[str, Any]]
    areas: list[dict[str, Any]]
    floors: list[dict[str, Any]]
    labels: list[dict[str, Any]]
    categories: dict[str, list[dict[str, Any]]]
    states: dict[str, dict[str, Any]]
    entries: list[dict[str, Any]]

    _index: tuple[int, dict[str, dict[str, Any]]] | None = None

    @property
    def by_entity_id(self) -> dict[str, dict[str, Any]]:
        """Entity registry entries by entity ID (cached per list)."""
        if self._index is None or self._index[0] != id(self.entities):
            self._index = (
                id(self.entities),
                {entry["entity_id"]: entry for entry in self.entities},
            )
        return self._index[1]

    def rename(self, entity: dict[str, Any], entity_id: str) -> None:
        """Follow a new entity ID; the one before is free again."""
        state = self.states.pop(entity["entity_id"], None)
        entity["entity_id"] = entity_id
        if state is not None:
            self.states[entity_id] = state
        self._index = None

    def entities_of_entry(self, entry_id: str) -> list[dict[str, Any]]:
        """Entity registry entries of one config entry."""
        return [e for e in self.entities if e.get("config_entry_id") == entry_id]

    def find_entity(self, platform: str, unique_id: str) -> dict[str, Any] | None:
        """Find an entity registry entry by platform and unique ID."""
        for entry in self.entities:
            if entry["platform"] == platform and entry["unique_id"] == unique_id:
                return entry
        return None


async def read_snapshot(client: InternalClient) -> Snapshot:
    """Read everything the backup and restore compare against."""
    entities = await client.ws("config/entity_registry/list")
    devices = await client.ws("config/device_registry/list")
    areas = await client.ws("config/area_registry/list")
    floors = await client.ws("config/floor_registry/list")
    labels = await client.ws("config/label_registry/list")
    categories: dict[str, list[dict[str, Any]]] = {}
    for scope in CATEGORY_SCOPES:
        categories[scope] = await client.ws(
            "config/category_registry/list", scope=scope
        )
    states = {state["entity_id"]: state for state in await client.ws("get_states")}
    entries = await client.ws("config_entries/get")
    return Snapshot(
        entities, devices, areas, floors, labels, categories, states, entries
    )


async def extended_entities(
    client: InternalClient, entity_ids: Iterable[str]
) -> dict[str, dict[str, Any]]:
    """Fetch full registry entries (aliases, device class) in chunks."""
    ids = sorted(set(entity_ids))
    result: dict[str, dict[str, Any]] = {}
    for start in range(0, len(ids), 200):
        chunk = await client.ws(
            "config/entity_registry/get_entries", entity_ids=ids[start : start + 200]
        )
        result.update({key: value for key, value in chunk.items() if value})
    return result


async def open_options_flow(
    client: InternalClient, entry_id: str, **fields: Any
) -> tuple[int, Any]:
    """Start an entry's options flow and return its first form.

    The integration's own options open a menu first; that is passed. A menu of
    another integration is returned as it is.
    """
    path = "/api/config/config_entries/options/flow"
    status, result = await client.rest("POST", path, {"handler": entry_id, **fields})
    if (
        status != 200
        or not isinstance(result, dict)
        or result.get("type") != "menu"
        or OPTIONS_MENU_STEP not in (result.get("menu_options") or ())
    ):
        return status, result
    flow = f"{path}/{result['flow_id']}"
    status, result = await client.rest(
        "POST", flow, {"next_step_id": OPTIONS_MENU_STEP}
    )
    if status != 200 or not isinstance(result, dict):
        await client.rest("DELETE", flow)
    return status, result


async def read_entry_options(client: InternalClient, entry_id: str) -> dict[str, Any]:
    """Read a config entry's options by opening and aborting its options flow."""
    status, result = await open_options_flow(
        client, entry_id, show_advanced_options=True
    )
    if status != 200 or not isinstance(result, dict):
        return {"error": f"HTTP {status}"}
    flow_id = result.get("flow_id")
    try:
        if result.get("type") == "form":
            return {
                "step_id": result.get("step_id"),
                "more_steps": result.get("last_step") is False,
                "values": flow_values(result.get("data_schema") or []),
            }
        if result.get("type") == "menu":
            return {"menu": result.get("menu_options")}
        return {
            "error": tr("The options flow ended with {type}", type=result.get("type"))
        }
    finally:
        if flow_id:
            await client.rest(
                "DELETE", f"/api/config/config_entries/options/flow/{flow_id}"
            )


async def read_gateway_address(
    client: InternalClient, integration: str, entry_id: str
) -> dict[str, Any]:
    """Read a gateway's host and port from its reconfigure form.

    Home Assistant exposes a config entry's data nowhere else. The form also
    carries the stored password as a suggested value: only host and port are
    taken, the rest of the answer is dropped right here.
    """
    status, result = await client.rest(
        "POST",
        "/api/config/config_entries/flow",
        {"handler": integration, "entry_id": entry_id},
    )
    if status != 200 or not isinstance(result, dict):
        return {}
    flow_id = result.get("flow_id")
    try:
        if result.get("type") != "form":
            return {}
        fields = [
            item
            for item in result.get("data_schema") or []
            if item.get("name") in ("host", "port")
        ]
        values = flow_values(fields)
        return {key: values[key] for key in ("host", "port") if key in values}
    finally:
        if flow_id:
            await client.rest("DELETE", f"/api/config/config_entries/flow/{flow_id}")


async def discovered_gateways(client: InternalClient, integration: str) -> list[str]:
    """Return the addresses of gateways Home Assistant found but has not added."""
    try:
        flows = await client.ws("config_entries/flow/progress")
    except HAError:
        return []
    hosts: list[str] = []
    for flow in flows:
        context = flow.get("context") or {}
        host = (context.get("title_placeholders") or {}).get("host")
        if flow.get("handler") == integration and host and host not in hosts:
            hosts.append(str(host))
    return hosts


def travel_times(value: Any) -> dict[str, dict[str, float]]:
    """Return the valid travel times by device and channel; a file can hold any."""
    low, high = TRAVEL_SECONDS
    found: dict[str, dict[str, float]] = {}
    for device_id, channels in (value if isinstance(value, dict) else {}).items():
        times = {
            channel: seconds
            for channel, seconds in (
                channels if isinstance(channels, dict) else {}
            ).items()
            if re.fullmatch("[0-9]{1,3}", channel)
            and isinstance(seconds, int | float)
            and not isinstance(seconds, bool)
            and low <= seconds <= high
        }
        if times and re.fullmatch("[0-9A-Fa-f]{8}", device_id):
            found[device_id] = times
    return found


async def gateway_record(
    client: InternalClient, integration: str, entry: dict[str, Any], prefix: str | None
) -> dict[str, Any]:
    """Collect what the backup keeps about one gateway entry."""
    record: dict[str, Any] = {
        "entry_id": entry["entry_id"],
        "title": entry["title"],
        "prefix": prefix,
        "disabled_by": entry.get("disabled_by"),
        "pref_disable_new_entities": entry.get("pref_disable_new_entities"),
        "pref_disable_polling": entry.get("pref_disable_polling"),
        "options": {},
    }
    record.update(await read_gateway_address(client, integration, entry["entry_id"]))
    if entry.get("supports_options"):
        record["options"] = await read_entry_options(client, entry["entry_id"])
    record["travel_times"] = travel_times(
        await client.gateway_travel_times(entry["entry_id"])
    )
    return record


async def backup_dashboards(
    client: InternalClient,
    entity_ids: set[str],
    everything: bool,
    warnings: list[str],
    always: set[str] | None = None,
    failed: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Save the dashboards that show at least one of the given entities.

    Dashboards named in always are kept whatever they show (the compare uses
    it for the dashboards of the saved backup). What cannot be read is added to
    failed.
    """
    failed = set() if failed is None else failed
    try:
        listed = await client.ws("lovelace/dashboards/list")
    except HAError as err:
        warnings.append(tr("Dashboards cannot be read: {err}", err=err))
        failed.add("dashboards")
        return []
    candidates: list[dict[str, Any]] = list(listed)
    if all(dash["url_path"] != OVERVIEW for dash in listed):
        candidates.insert(
            0, {"url_path": None, "title": tr("Overview"), "mode": "storage"}
        )
    saved: list[dict[str, Any]] = []
    for dash in candidates:
        try:
            config = await client.ws("lovelace/config", url_path=dash["url_path"])
        except HAError as err:
            if "config_not_found" not in str(err):
                label = f"Dashboard '{dash.get('title') or dash['url_path']}'"
                failed.add(f"dashboards {dash['url_path'] or OVERVIEW}")
                warnings.append(
                    tr("{label}: cannot be read ({err})", label=label, err=err)
                )
            # Otherwise not saved yet: the generated default view.
            continue
        refs, _ = referenced_tokens(config)
        if (
            not everything
            and not refs & entity_ids
            and (dash["url_path"] or OVERVIEW) not in (always or set())
        ):
            continue
        title = dash.get("title") or dash["url_path"] or tr("Overview")
        if dash.get("mode") == "yaml":
            warnings.append(
                tr(
                    "Dashboard '{title}' is defined in YAML. It is backed up "
                    "but not written by a restore.",
                    title=title,
                )
            )
        saved.append(
            {
                "url_path": dash["url_path"],
                "title": dash.get("title"),
                "icon": dash.get("icon"),
                "show_in_sidebar": dash.get("show_in_sidebar", True),
                "require_admin": dash.get("require_admin", False),
                "mode": dash.get("mode", "storage"),
                "config": config,
            }
        )
    return saved


def unique_dashboards(saved: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return the dashboards; older backups hold the overview under both names."""
    if any(dash.get("url_path") == OVERVIEW for dash in saved):
        return [dash for dash in saved if dash.get("url_path") is not None]
    return saved


def select_gateways(
    entries: list[dict[str, Any]], integration: str
) -> list[dict[str, Any]]:
    """Pick the integration's config entries.

    An ignored discovery is an entry as well, but there is no gateway behind it.
    """
    return [
        e for e in entries if e["domain"] == integration and e.get("source") != "ignore"
    ]


def gateway_prefixes(
    snap: Snapshot, integration: str, entry_ids: set[str]
) -> dict[str, str | None]:
    """Find the gateway ID prefix of each selected config entry."""
    prefixes: dict[str, str | None] = {}
    for entry_id in entry_ids:
        idents = [
            str(ident)
            for device in snap.devices
            if entry_id in device_entry_ids(device)
            for domain, ident in device.get("identifiers", [])
            if domain == integration
        ]
        prefixes[entry_id] = find_gateway_prefix(idents)
    return prefixes


class GatewayMatch:
    """Which saved gateway corresponds to which present one.

    Portable keys leave the gateway ID out, so with several gateways they are
    only unique together with the gateway they belong to: every gateway has the
    same diagnostic entities, and one sensor can be learned in on two of them.
    """

    def __init__(
        self,
        backup: dict[str, Any],
        present: list[dict[str, Any]],
        present_keys: dict[str, set[str]],
    ) -> None:
        """Pair equal gateway IDs, then the one left over on each side.

        ``present_keys`` holds the device keys of each present gateway. Among
        several gateways, one that has none of the saved devices is another
        gateway and not the replacement.
        """
        self.pairs: dict[str, str] = {}
        free = list(present)
        left: list[str] = []
        for saved in backup.get("gateways", []):
            entry_id = saved.get("entry_id") or ""
            prefix = saved.get("prefix")
            same = next((g for g in free if prefix and g.get("prefix") == prefix), None)
            if same is None:
                left.append(entry_id)
                continue
            free.remove(same)
            self.pairs[entry_id] = same.get("entry_id") or ""
        self.owners = device_owners(backup)
        # The gateways themselves, as devices.
        self._own = {
            device["id"]
            for device in backup.get("devices", [])
            if GATEWAY_PLACEHOLDER in device["keys"]
        }
        if len(left) == 1 and len(free) == 1:
            entry_id = free.pop().get("entry_id") or ""
            saved_keys = {
                key
                for device in backup.get("devices", [])
                if self.owners.get(device["id"]) == left[0]
                for key in device["keys"]
                if not own_gateway_key(key)
            }
            only = len(present) == len(backup["gateways"]) == 1
            if only or saved_keys & present_keys.get(entry_id, set()):
                self.pairs[left.pop()] = entry_id
        self._all = [g.get("entry_id") or "" for g in present]
        self._free = [g.get("entry_id") or "" for g in free]
        self._left = set(left)

    def candidates(
        self, entry_id: str | None, keys: Iterable[str], device_id: str | None = None
    ) -> list[str]:
        """Return the present entries that may hold an item of a saved one.

        ``device_id`` is the saved device that an entity belongs to.
        """
        if entry_id in self.pairs:
            return [self.pairs[entry_id]]
        if entry_id not in self._left:
            return self._all
        # Several gateways were replaced at once. A device can be found by its
        # own ID; what belongs to the gateway itself cannot be told apart.
        own = device_id in self._own or any(own_gateway_key(key) for key in keys)
        return [] if own else self._free

    def absent(self, entry_id: str | None) -> bool:
        """Whether a saved gateway has no present counterpart at all."""
        return entry_id in self._left and not self._free


def unread_before(key: str, failed: Iterable[str]) -> bool:
    """Whether an item belongs to what ``build_backup`` could not read."""
    return any(
        key == what or key.startswith((f"{what}|", f"{what} ", f"{what}/"))
        for what in failed
    )


def own_gateway_key(key: str) -> bool:
    """Whether a device or entity key belongs to the gateway device itself."""
    uid = key.rsplit("|", 1)[-1]
    return uid == GATEWAY_PLACEHOLDER or uid.startswith(
        f"{GATEWAY_PLACEHOLDER}_gateway_"
    )


def device_owners(backup: dict[str, Any]) -> dict[str, str]:
    """Return the config entry of each saved device, taken from its entities."""
    return {
        entity["device_id"]: entity["config_entry_id"]
        for entity in backup.get("entities", [])
        if "key" in entity and entity.get("device_id") and entity.get("config_entry_id")
    }


# --------------------------------------------------------------------------
# Backup
# --------------------------------------------------------------------------


def registry_record(entry: dict[str, Any]) -> dict[str, Any]:
    """Keep the user-facing fields of an entity registry entry."""
    keep = (
        "entity_id",
        "id",
        "unique_id",
        "platform",
        "device_id",
        "config_entry_id",
        "name",
        "original_name",
        "icon",
        "area_id",
        "labels",
        "aliases",
        "categories",
        "device_class",
        "original_device_class",
        "hidden_by",
        "disabled_by",
        "entity_category",
        "options",
    )
    return {key: entry.get(key) for key in keep if key in entry}


def valid_blueprint_path(domain: str, path: str) -> bool:
    """Whether domain and path, taken as text, name a file in the folder."""
    return (
        domain in BLUEPRINT_DOMAINS
        and bool(path)
        and "\0" not in path
        and not any(
            parts.anchor or ".." in parts.parts
            for parts in (PurePosixPath(path), PureWindowsPath(path))
        )
    )


def blueprint_file(config_dir: str, domain: str, path: str) -> Path | None:
    """Return the file of one blueprint, or None for a path that leaves its folder.

    Domain and path come from Home Assistant or a file. They are checked as text
    first: resolving a network path on Windows would already contact that host.
    """
    if not valid_blueprint_path(domain, path):
        return None
    base = (Path(config_dir) / "blueprints" / domain).resolve()
    file = (base / path).resolve()
    # A link below the folder could still point out of it.
    return file if file.is_relative_to(base) else None


def read_blueprint(config_dir: str, domain: str, path: str) -> str | None:
    """Read one blueprint from the configuration folder, if it can be read."""
    file = blueprint_file(config_dir, domain, path)
    if file is None or not file.is_file():
        return None
    try:
        return file.read_text(encoding="utf-8")
    except OSError, UnicodeDecodeError:
        # Locked, not readable or not UTF-8.
        return None


@dataclass(frozen=True)
class UnreadTag:
    """A YAML tag that would read a file, a secret or the environment."""

    tag: str
    value: str


def unread_tags(config: Any, seen: set[int] | None = None) -> set[str]:
    """Return the tags in parsed YAML that were left unread."""
    if isinstance(config, UnreadTag):
        return {config.tag}
    seen = set() if seen is None else seen
    if not isinstance(config, (dict, list)) or id(config) in seen:
        return set()
    seen.add(id(config))
    items = [*config, *config.values()] if isinstance(config, dict) else config
    return {tag for item in items for tag in unread_tags(item, seen)}


def embedded_pages(config: Any) -> set[str]:
    """Return the web pages a dashboard shows or opens, and its add-ons.

    An add-on ("custom:", a card for example) is code that was installed on its own.
    Some of them run JavaScript written in the dashboard, so each one is named.
    """
    if isinstance(config, list):
        return {page for item in config for page in embedded_pages(item)}
    if not isinstance(config, dict):
        return set()
    found = {page for item in config.values() for page in embedded_pages(item)}
    kind = config.get("type")
    if kind == "iframe":
        found.add(tr("shows the web page {url}", url=config.get("url")))
    elif kind == "weblink":
        found.add(tr("opens the web page {url}", url=config.get("url")))
    elif isinstance(kind, str) and kind.startswith("custom:"):
        found.add(tr("uses the add-on {name}, which may run code", name=kind))
    if config.get("action") == "url" and config.get("url_path"):
        found.add(tr("opens the web page {url}", url=config.get("url_path")))
    return found


def used_actions(config: Any, seen: set[int] | None = None) -> set[str]:
    """Return what an automation or script does when it runs."""
    found: set[str] = set()
    # YAML aliases repeat one object over and over: visit each only once.
    seen = set() if seen is None else seen
    if isinstance(config, (dict, list)):
        if id(config) in seen:
            return found
        seen.add(id(config))
    if isinstance(config, list):
        for item in config:
            found |= used_actions(item, seen)
    if not isinstance(config, dict):
        return found
    for key, value in config.items():
        if key in ACTION_KEYS and isinstance(value, str):
            # Buttons of a notification also have an "action"; services have a dot.
            if "." in value or "{" in value:
                found.add(value)
        elif key in ("action", "service") and not isinstance(
            value, (str, list, dict, type(None))
        ):
            found.add(tr("an action from an input (!input)"))
        elif key == "scene" and isinstance(value, str):
            found.add("scene.turn_on")
        elif key == "use_blueprint" and isinstance(value, dict):
            found.add(f"Blueprint {value.get('path')}")
        found |= used_actions(value, seen)
    # A device action names no service; triggers and conditions look alike.
    if {"device_id", "domain", "type"} <= config.keys() and not (
        config.keys() & {"trigger", "platform", "condition"}
    ):
        found.add(
            tr(
                "{domain}: {type} (device action)",
                domain=config["domain"],
                type=config["type"],
            )
        )
    return found


def same_data(old: Any, new: Any, seen: set[tuple[int, int]] | None = None) -> bool:
    """Compare parsed YAML; unlike ``==`` it stays fast with nested aliases."""
    seen = set() if seen is None else seen
    if isinstance(old, dict) and isinstance(new, dict):
        if (id(old), id(new)) in seen:
            return True
        seen.add((id(old), id(new)))
        return old.keys() == new.keys() and all(
            same_data(value, new[key], seen) for key, value in old.items()
        )
    if isinstance(old, list) and isinstance(new, list):
        if (id(old), id(new)) in seen:
            return True
        seen.add((id(old), id(new)))
        return len(old) == len(new) and all(
            same_data(a, b, seen) for a, b in zip(old, new, strict=True)
        )
    return type(old) is type(new) and bool(old == new)


def same_yaml(old: str, new: str, load: Callable[[str], Any] | None) -> bool:
    """Home Assistant rewrites a saved blueprint: compare what it says."""
    if load is not None:
        before, after = load(old), load(new)
        if before is not None and after is not None:
            return same_data(before, after)
    return old.strip() == new.strip()


# Fallback for YAML that cannot be parsed here.
UNREAD_TAG_RE = re.compile(r"!<?(?:include\w*|secret|env_var)\b")


def yaml_actions(text: str) -> set[str]:
    """Return the service names written in a blueprint, without parsing it."""
    name = r"""(?<![\w-])(?:action|service|service_template)['"]?[ \t]*:[ \t]*['"]?"""
    found = set(re.findall(name + r"([a-z0-9_]+\.[a-z0-9_]+)", text))
    if re.search(name + r"\{[{%]", text):
        found.add(tr("an action whose name is only known when it runs"))
    return found


def backup_blueprint(
    domain: str,
    path: str,
    entry: dict[str, Any],
    config_dir: str | None,
) -> dict[str, Any]:
    """Save one blueprint: metadata plus its YAML where it can be read.

    Never from the address it came from: a backup downloads nothing, and what is
    there now need not be what is in use here.
    """
    meta = entry.get("metadata") or {}
    record: dict[str, Any] = {
        "domain": domain,
        "path": path,
        "name": meta.get("name"),
        "source_url": meta.get("source_url"),
        "content": None,
        "origin": None,
    }
    if config_dir:
        record["content"] = read_blueprint(config_dir, domain, path)
        if record["content"] is not None:
            record["origin"] = "config_dir"
    return record


def from_yaml(snap: Snapshot, entity_id: str, unread: set[str]) -> bool:
    """Whether a helper is defined in YAML; ``unread`` ones cannot be told."""
    domain = entity_domain(entity_id)
    if (entity := snap.by_entity_id.get(entity_id)) is None:
        # Without an ID of their own they are only a state.
        platform = domain if entity_id in snap.states else ""
    elif entity.get("config_entry_id"):
        return False
    else:
        platform = entity["platform"]
    return platform in ("template", "group") or (
        platform in STORAGE_HELPER_DOMAINS and platform not in unread
    )


def places_of(
    snap: Snapshot, entity_ids: set[str], device_ids: set[str]
) -> set[tuple[str, str]]:
    """Return the areas, floors and labels through which these are addressed."""
    areas = {area["area_id"]: area for area in snap.areas}
    devices = {device["id"]: device for device in snap.devices}
    found: set[tuple[str, str]] = set()
    for item in (
        *(entity for entity in snap.entities if entity["entity_id"] in entity_ids),
        *(devices[device_id] for device_id in device_ids),
    ):
        device = devices.get(item.get("device_id") or "", {})
        area = areas.get(item.get("area_id") or device.get("area_id") or "", {})
        found |= {
            (key, str(area[key])) for key in ("area_id", "floor_id") if area.get(key)
        }
        for owner in (item, device, area):
            found |= {("label_id", str(label)) for label in owner.get("labels") or []}
    return found


def options_unknown(helper: dict[str, Any]) -> bool:
    """Whether a backup holds nothing about the options of a helper."""
    options = helper["options"]
    return "stored" not in options and not options.get("values")


async def build_backup(
    client: InternalClient, args: argparse.Namespace, *, verbose: bool = True
) -> dict[str, Any] | None:
    """Read everything that belongs to the integration into a backup dict."""
    integration: str = args.integration
    snap = await read_snapshot(client)
    gateways = select_gateways(snap.entries, integration)
    if not gateways:
        say(
            tr(
                "No entries of the integration '{integration}' found.",
                integration=integration,
            )
        )
        return None
    prefixes = gateway_prefixes(snap, integration, {g["entry_id"] for g in gateways})
    wanted_prefixes = getattr(args, "match_prefixes", None)
    if wanted_prefixes:
        # Compare: only the gateways of the saved backup. After a swap one of
        # them does not match; then all entries are compared.
        matching = [g for g in gateways if prefixes[g["entry_id"]] in wanted_prefixes]
        if len(matching) == len(wanted_prefixes):
            gateways = matching
    entry_ids = {g["entry_id"] for g in gateways}
    prefix_list = [p for p in prefixes.values() if p]
    warnings: list[str] = []
    # What is there and could not be read, for a caller that has to know.
    failed: set[str] = getattr(args, "failed", set())
    gateway_records = [
        await gateway_record(client, integration, gw, prefixes[gw["entry_id"]])
        for gw in gateways
    ]
    if verbose:
        say(f"Home Assistant {client.ha_version}, Integration {integration}")
    for gw, record in zip(gateways, gateway_records, strict=True):
        if verbose:
            address = record.get("host") or tr("address unknown")
            say(
                tr(
                    "  Entry '{title}' ({state}), gateway {address}",
                    title=gw["title"],
                    state=gw["state"],
                    address=address,
                )
            )
        if not prefixes[gw["entry_id"]]:
            warnings.append(
                tr(
                    "No gateway ID was found for '{title}'. Matching then "
                    "uses the full unique_id (same gateway only).",
                    title=gw["title"],
                )
            )

    # Integration devices and entities.
    devices = [d for d in snap.devices if entry_ids.intersection(device_entry_ids(d))]
    device_ids = {d["id"] for d in devices}
    core_entities = {
        e["entity_id"] for e in snap.entities if e.get("config_entry_id") in entry_ids
    }
    core_hex = set(device_ids) | {
        e["id"] for e in snap.entities if e["entity_id"] in core_entities
    }

    # Config entry helpers.
    helper_entries = await client.ws("config_entries/get", type_filter=["helper"])
    helpers: list[dict[str, Any]] = []
    for helper in helper_entries:
        ents = snap.entities_of_entry(helper["entry_id"])
        options: dict[str, Any] = {}
        if helper.get("supports_options"):
            options = await read_entry_options(client, helper["entry_id"])
        # The form only shows what can still be changed. What was chosen when
        # the helper was created, or in a second step, is only stored.
        stored = await client.helper_options(helper["entry_id"])
        if stored is not None:
            options["stored"] = stored
        record = {
            "domain": helper["domain"],
            "entry_id": helper["entry_id"],
            "title": helper["title"],
            "helper_type": entity_domain(ents[0]["entity_id"])
            if ents
            else next(
                (v for k, v in (stored or {}).items() if k in HELPER_TYPE_KEYS), None
            ),
            "options": options,
            "entity_ids": [e["entity_id"] for e in ents],
        }
        if helper["domain"] == "switch_as_x" and ents:
            wrapped = (ents[0].get("options") or {}).get("switch_as_x") or {}
            record["source_entity_id"] = wrapped.get("entity_id")
            record["invert"] = wrapped.get("invert")
        helpers.append(record)

    # What a comparison needs, also if nothing leads to it any more.
    keep: dict[str, set[Any]] = getattr(args, "keep", None) or {}

    # Storage helpers (input_* and friends).
    storage_items: dict[str, dict[str, Any]] = {}
    unread_domains: set[str] = set()
    # What is there but cannot be read, for a comparison: it is not missing.
    unread: set[str] = set()
    for domain in STORAGE_HELPER_DOMAINS:
        try:
            items = await client.ws(f"{domain}/list")
        except HAError as err:
            unread_domains.add(domain)
            if "unknown_command" not in str(err):
                # Not just switched off: say that these are missing.
                unread.add(domain)
                failed.add(f"storage_helpers {domain}")
                warnings.append(
                    tr("{domain} not available: {err}", domain=domain, err=err)
                )
            continue
        for item in items:
            reg = snap.find_entity(domain, item["id"])
            entity_id = reg["entity_id"] if reg else f"{domain}.{item['id']}"
            storage_items[entity_id] = {"domain": domain, "item": item}

    # Automations, scripts, scenes saved through the UI.
    configs: dict[str, dict[str, Any]] = {}
    unread_configs: dict[int, list[str]] = {}
    for kind in CONFIG_KINDS:
        platform = CONFIG_KIND_PLATFORM[kind]
        for reg in snap.entities:
            if reg["platform"] != platform or entity_domain(reg["entity_id"]) != kind:
                continue
            status, body = await client.rest("GET", config_path(kind, reg["unique_id"]))
            entity_id = reg["entity_id"]
            state = snap.states.get(entity_id) or {}
            if status != 200 or not isinstance(body, dict):
                # What was deleted can still be registered; it has no state of
                # its own any more.
                if status != 404 or (
                    state and not (state.get("attributes") or {}).get("restored")
                ):
                    unread_configs.setdefault(status, []).append(entity_id)
                    unread.add(f"{kind}|{reg['unique_id']}")
                    if status != 404:
                        failed.add(f"configs {kind}|{reg['unique_id']}")
                continue
            configs[entity_id] = {
                "kind": kind,
                "key": reg["unique_id"],
                "config": body,
            }
            if kind == "automation" and state.get("state") in ("on", "off"):
                configs[entity_id]["enabled"] = state["state"] == "on"
    for status, names in sorted(unread_configs.items()):
        warnings.append(
            tr(
                "Not backed up, because they are in YAML files that Home Assistant "
                "does not edit: {names}",
                names=", ".join(sorted(names)),
            )
            if status == 404
            else tr(
                "Not backed up, because Home Assistant could not read them (HTTP "
                "{status}): {names}. A !secret in the same file is a common reason.",
                status=status,
                names=", ".join(sorted(names)),
            )
        )
    # A script is called by its key, whatever its entity is named.
    called: dict[str, str] = {
        name: entity_id
        for entity_id, cfg in configs.items()
        if cfg["kind"] == "script" and (name := f"script.{cfg['key']}") not in configs
    }

    # Which helpers and configs belong to the integration (forward closure).
    helper_by_entity = {eid: h for h in helpers for eid in h["entity_ids"]}
    included_helpers: dict[str, dict[str, Any]] = {}
    included_storage: dict[str, dict[str, Any]] = {}
    included_configs: dict[str, dict[str, Any]] = {}

    def refs_of_helper(helper: dict[str, Any]) -> tuple[set[str], set[str]]:
        return referenced_tokens([helper["options"], helper.get("source_entity_id")])

    load = getattr(args, "load_yaml", None)
    parsed: dict[tuple[str, str], dict[str, str]] = {}

    def places_in(cfg: dict[str, Any]) -> set[tuple[str, str]]:
        inputs: dict[str, str] = {}
        if load is not None and args.config_dir and blueprint_values(cfg["config"]):
            path = str(cfg["config"]["use_blueprint"].get("path"))
            if (cfg["kind"], path) not in parsed:
                text = read_blueprint(args.config_dir, cfg["kind"], path)
                parsed[cfg["kind"], path] = place_inputs(load(text) if text else None)
            inputs = parsed[cfg["kind"], path]
        return named_places(cfg["config"], inputs)

    # Automations can also act on all that is in an area or has a label.
    located = set(core_entities)
    changed = True
    while changed:
        changed = False
        places = places_of(snap, located, device_ids)
        for helper in helpers:
            if helper["entry_id"] in included_helpers:
                continue
            ent_refs, hex_refs = refs_of_helper(helper)
            if args.everything or ent_refs & core_entities or hex_refs & core_hex:
                included_helpers[helper["entry_id"]] = helper
                core_entities.update(helper["entity_ids"])
                located.update(helper["entity_ids"])
                core_hex.update(
                    e["id"]
                    for e in snap.entities
                    if e.get("config_entry_id") == helper["entry_id"]
                )
                changed = True
        for entity_id, cfg in configs.items():
            if entity_id in included_configs:
                continue
            ent_refs, hex_refs = referenced_tokens(cfg["config"])
            if (
                args.everything
                or ent_refs & core_entities
                or hex_refs & core_hex
                or places_in(cfg) & places
            ):
                included_configs[entity_id] = cfg
                core_entities.add(entity_id)
                core_entities.update(n for n, e in called.items() if e == entity_id)
                changed = True
    # For a comparison also what was saved. Only now: what else uses a script that
    # is shared with others does not belong to the integration.
    included_helpers.update(
        (helper["entry_id"], helper)
        for helper in helpers
        if helper["entry_id"] in keep.get("entry_helpers", ())
    )
    included_configs.update(
        (entity_id, cfg)
        for entity_id, cfg in configs.items()
        if (cfg["kind"], cfg["key"]) in keep.get("configs", ())
    )
    included_storage.update(
        (entity_id, value)
        for entity_id, value in storage_items.items()
        if args.everything
        or (value["domain"], value["item"]["id"]) in keep.get("storage_helpers", ())
    )

    skipped = set(getattr(args, "skip", None) or ())

    # Dashboards that show any of the entities kept so far. Read in any case: the
    # helpers on them are part of the backup.
    dashboards = await backup_dashboards(
        client,
        core_entities,
        args.everything,
        [] if "dashboards" in skipped else warnings,
        getattr(args, "keep_dashboards", None),
        failed,
    )

    # Pull in what the included items need (backward closure).
    queue: list[Any] = [h["options"] for h in included_helpers.values()]
    queue += [c["config"] for c in included_configs.values()]
    shown = [dash["config"] for dash in dashboards]
    while queue or shown:
        # Of what a dashboard shows only the helpers: the rest has its own reasons.
        only_helpers = not queue
        ent_refs, _ = referenced_tokens((queue or shown).pop())
        for name in sorted(ent_refs):
            ref = called.get(name, name)
            if ref in storage_items and ref not in included_storage:
                included_storage[ref] = storage_items[ref]
            elif ref in configs:
                if only_helpers or ref in included_configs:
                    continue
                included_configs[ref] = configs[ref]
                queue.append(configs[ref]["config"])
            elif ref in helper_by_entity:
                helper = helper_by_entity[ref]
                if helper["entry_id"] not in included_helpers:
                    included_helpers[helper["entry_id"]] = helper
                    queue.append([helper["options"], helper.get("source_entity_id")])
            elif (
                ref not in storage_items
                and not only_helpers
                and from_yaml(snap, ref, unread_domains)
            ):
                warnings.append(
                    tr(
                        "{ref} is defined in YAML and is not backed up (it "
                        "is in configuration.yaml or in packages).",
                        ref=ref,
                    )
                )

    # Left out on request. This comes after the search for what belongs
    # together, so the other parts hold the same as in a full backup.
    if "configs" in skipped:
        included_configs.clear()
    # A comparison only looks at the present and saves nothing.
    if not keep and (
        unknown := sorted(
            entity_id
            for entity_id, cfg in included_configs.items()
            if cfg["kind"] == "automation"
            and (snap.states.get(entity_id) or {}).get("state") == "unavailable"
        )
    ):
        warnings.append(
            tr(
                "The backup does not know whether these automations are on, "
                "because they are not working right now: {names}",
                names=", ".join(unknown),
            )
        )
    if "helpers" in skipped:
        if (included_helpers or included_storage) and included_configs:
            warnings.append(
                tr(
                    "Helpers are not backed up. Automations that use some "
                    "only work after a restore if the helpers still exist."
                )
            )
        included_helpers.clear()
        included_storage.clear()
    if "dashboards" in skipped:
        dashboards.clear()

    # Blueprints: the ones used by included automations and scripts, or all
    # of them with ``everything``. Their YAML comes from the config folder
    # (exact copy) or, failing that, from the source URL they were imported from.
    blueprints: list[dict[str, Any]] = []
    for kind in BLUEPRINT_DOMAINS:
        used = {
            path
            for cfg in included_configs.values()
            if cfg["kind"] == kind
            and isinstance(use := cfg["config"].get("use_blueprint"), dict)
            # One that is written wrong must not keep all others from the backup.
            and isinstance(path := use.get("path"), str)
            and path.strip()
        }
        kept = {p for domain, p in keep.get("blueprints", ()) if domain == kind}
        try:
            available = await client.ws("blueprint/list", domain=kind)
        except HAError as err:
            available = {}
            if "unknown_command" not in str(err):
                # Not just switched off.
                failed.add(f"blueprints {kind}")
        take_all = args.everything and "configs" not in skipped
        wanted = sorted(set(available) if take_all else used | (kept & set(available)))
        for path in wanted:
            record = backup_blueprint(
                kind, path, available.get(path) or {}, args.config_dir
            )
            if record.get("content") is None:
                warnings.append(
                    tr(
                        "Blueprint {kind}/{path}: the file cannot be read or "
                        "lies outside the blueprint folder. Only the "
                        "reference is backed up.",
                        kind=kind,
                        path=path,
                    )
                )
            if valid_blueprint_path(kind, path):
                # Another one would keep the whole backup from being opened.
                blueprints.append(record)

    # Full registry entries for everything we keep.
    all_entity_ids = (
        {e["entity_id"] for e in snap.entities if e.get("config_entry_id") in entry_ids}
        | {eid for h in included_helpers.values() for eid in h["entity_ids"]}
        | set(included_storage)
        | set(included_configs)
    )
    extended = await extended_entities(client, all_entity_ids)
    entity_records: list[dict[str, Any]] = []
    for entity_id in sorted(all_entity_ids):
        reg = extended.get(entity_id)
        if reg is None:
            continue
        record = registry_record(reg)
        if reg.get("config_entry_id") in entry_ids:
            record["key"] = entity_key(reg, prefix_list)
        entity_records.append(record)

    backup = {
        "format": FORMAT_NAME,
        "format_version": FORMAT_VERSION,
        "created_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "ha_version": client.ha_version,
        "integration": integration,
        "everything": bool(args.everything),
        "skipped": sorted(skipped),
        # Also those that are not in the backup: a restore must not take one of
        # them for a saved helper that is gone.
        "present_helpers": sorted(
            [helper["entry_id"] for helper in helpers]
            + [f"{v['domain']}|{v['item']['id']}" for v in storage_items.values()]
        ),
        "unread": sorted(unread),
        "gateways": gateway_records,
        "floors": snap.floors,
        "areas": snap.areas,
        "labels": snap.labels,
        "categories": snap.categories,
        "devices": [
            {
                "id": d["id"],
                "keys": device_keys(d, integration, prefix_list),
                "name": d.get("name"),
                "name_by_user": d.get("name_by_user"),
                "area_id": d.get("area_id"),
                "labels": d.get("labels", []),
                "disabled_by": d.get("disabled_by"),
                "model": d.get("model"),
            }
            for d in devices
        ],
        "entities": entity_records,
        "entry_helpers": list(included_helpers.values()),
        "storage_helpers": [
            {"entity_id": eid, **value}
            for eid, value in sorted(included_storage.items())
        ],
        "configs": [
            {"entity_id": eid, **value}
            for eid, value in sorted(included_configs.items())
        ],
        "blueprints": blueprints,
        "dashboards": dashboards,
        "warnings": [],
    }
    warnings.extend(
        tr(
            "The options of helper '{title}' ({domain}) could not be read.",
            title=helper["title"],
            domain=helper["domain"],
        )
        for helper in included_helpers.values()
        if options_unknown(helper)
    )
    backup["warnings"] = sorted(set(warnings))
    return backup


# --------------------------------------------------------------------------
# Restore
# --------------------------------------------------------------------------


class Restorer:
    """Plans and applies a restore."""

    def __init__(
        self, client: InternalClient, backup: dict[str, Any], args: argparse.Namespace
    ) -> None:
        """Prepare a restore run."""
        self.client = client
        self.backup = backup
        self.args = args
        self.dry_run = not args.apply
        self.overwrite = args.overwrite
        # What could not be saved right before: it is not written, as that could
        # not be undone.
        self.failed: set[str] = set(getattr(args, "failed", ()))
        self.report = Report(self.dry_run, keeps_existing=not args.overwrite)
        self.maps = Maps()
        self.snap: Snapshot
        self.integration: str = backup["integration"]
        self.backup_entities = {e["entity_id"]: e for e in backup["entities"]}
        # Entity IDs that the dry run pretends exist after earlier steps.
        self.planned: set[str] = set()
        # Full registry entries fetched ahead, by registry ID.
        self.extended: dict[str, dict[str, Any]] = {}
        # Name in the backup and in the target of every ID that gets replaced.
        self.replaced: dict[str, str] = {}
        self.kept_ids = 0
        # Dry run only: ID before and after for every entity to be renamed, by
        # registry ID.
        self.renamed: dict[str, tuple[str, str]] = {}
        self.refused_names: set[tuple[str, str]] = set()
        # Which saved helper an entry belongs to, found or created in this run,
        # and the entries that are a saved helper themselves.
        self.claimed: dict[str, dict[str, Any]] = {}
        # Automations whose entity this run has enabled, but that only work once
        # their references are repaired.
        self.enabled_again: set[str] = set()
        self.saved_entries = {
            helper["entry_id"]
            for helper in backup.get("entry_helpers", [])
            if helper.get("entry_id")
        }
        # Every helper that was there when the backup was made.
        self.present_then = set(backup.get("present_helpers", []))
        # Inputs that take an area or the like, by blueprint.
        self.inputs: dict[tuple[str, str], dict[str, str]] = {}
        # What the present helpers have stored, by entry.
        self.present_options: dict[str, dict[str, Any] | None] = {}
        # Gateways to load again at the end, with their label.
        self.to_load: dict[str, str] = {}
        # Entity ID before and after, by registry ID, of what was renamed.
        self.moved: dict[str, tuple[str, str]] = {}
        # Automations and the like that are as in the backup, by kind and key, and
        # dashboards by address.
        self.settled: set[tuple[str, str | None]] = set()

    # -- generic -----------------------------------------------------------

    async def refresh(self) -> None:
        """Reload the registries."""
        self.snap = await read_snapshot(self.client)
        # A dry run goes on with the entity IDs that it would have set by now.
        states = dict(self.snap.states)
        moved: dict[str, Any] = {}
        for entity in self.snap.entities:
            if (names := self.renamed.get(str(entity.get("id")))) is not None:
                self.snap.rename(entity, names[1])
                if names[0] in states:
                    moved[names[1]] = states[names[0]]
        self.snap.states |= moved

    def left_alone(self, key: str, label: str) -> bool:
        """Say that an item stays as it is, if it could not be saved before."""
        if not unread_before(key, self.failed):
            return False
        self.report.error(tr("{name} cannot be read and was left alone.", name=label))
        return True

    def taken(self, entity_id: str) -> bool:
        """Whether an entity ID is in use in the target."""
        return entity_id in self.snap.by_entity_id or entity_id in self.snap.states

    def replace_id(
        self, saved: dict[str, Any], current: dict[str, Any], names: tuple[Any, Any]
    ) -> None:
        """Point references to a saved registry ID to its counterpart.

        The backup decides which ID stands for which device. An ID that still
        exists is never replaced: a crafted file could otherwise turn working
        automations to another device.
        """
        old, new = saved.get("id"), current.get("id")
        if not old or not new or old == new:
            return
        if any(
            item.get("id") == old for item in (*self.snap.devices, *self.snap.entities)
        ):
            self.kept_ids += 1
            return
        self.maps.hex_ids[old] = new
        self.replaced[old] = tr(
            "{names} (according to the backup) → {names_2}",
            names=names[0],
            names_2=names[1],
        )

    def dead_ids(self) -> Maps:
        """Return the registry IDs that are gone and what stands for them now.

        Entity IDs are left alone here: one that needs replacing is in use, so
        existing content may well mean the entity that has it now.
        """
        moved = [
            {old: new for old, new in self.maps.places(kind).items() if old != new}
            for kind in PLACE_KEYS
        ]
        areas, floors, labels = moved
        return Maps(
            hex_ids=self.maps.hex_ids, areas=areas, floors=floors, labels=labels
        )

    @property
    def needs_repair(self) -> bool:
        """Whether existing content can point to something that is gone."""
        dead = self.dead_ids()
        return any((dead.hex_ids, dead.areas, dead.floors, dead.labels))

    def repair(self, kind: str, label: str, current: Any) -> Any:
        """Return existing content with dead registry IDs replaced; list them."""
        maps = self.dead_ids()
        if kind == "dashboard":
            fixed = maps.rewrite(current, dashboard=True)
        else:
            fixed = maps.rewrite_config(current, self.place_inputs(kind, current))
        self.report.references.extend(
            f"{label}: {self.replaced[old]}" for old in sorted(maps.used)
        )
        return fixed

    def place_inputs(self, kind: str, config: Any) -> dict[str, str]:
        """Return which inputs of its blueprint take an area or the like.

        The blueprint is the one that is in use after the restore.
        """
        load = getattr(self.args, "load_yaml", None)
        if load is None or not blueprint_values(config):
            return {}
        path = str(config["use_blueprint"].get("path"))
        if (kind, path) not in self.inputs:
            saved = next(
                (
                    blueprint.get("content")
                    for blueprint in self.backup.get("blueprints", [])
                    if (blueprint["domain"], blueprint["path"]) == (kind, path)
                ),
                None,
            )
            config_dir = getattr(self.args, "config_dir", None)
            present = read_blueprint(config_dir, kind, path) if config_dir else None
            text = (saved or present) if self.overwrite else (present or saved)
            self.inputs[kind, path] = place_inputs(load(text) if text else None)
        return self.inputs[kind, path]

    def refuse(self, text: str) -> None:
        """Report something from the backup that is left out.

        An error in the dry run would keep the rest from being restored.
        """
        (self.report.todo if self.dry_run else self.report.error)(text)

    async def ws_change(
        self,
        kind: str,
        text: str,
        msg_type: str,
        *,
        replaces: Any = None,
        **payload: Any,
    ) -> Any:
        """Run a changing WebSocket command, or only report it in a dry run.

        ``replaces`` is the present content that gets lost.
        """
        self.report.action(kind, text)
        self.report.replaces(replaces)
        if self.dry_run:
            return None
        try:
            return await self.client.ws(msg_type, **payload)
        except HAError as err:
            self.report.undo(kind)
            self.report.error(f"{text}: {err}")
            return None

    async def wait_for_entity(
        self, platform: str, unique_id: str | None = None, entry_id: str | None = None
    ) -> list[dict[str, Any]]:
        """Wait until a freshly created entity shows up in the registry."""
        deadline = asyncio.get_running_loop().time() + REGISTRY_WAIT_SECONDS
        while True:
            entities = await self.client.ws("config/entity_registry/list")
            found = [
                e
                for e in entities
                if (entry_id is not None and e.get("config_entry_id") == entry_id)
                or (
                    unique_id is not None
                    and e["platform"] == platform
                    and e["unique_id"] == unique_id
                )
            ]
            if found or asyncio.get_running_loop().time() > deadline:
                self.snap.entities = entities
                return found
            await asyncio.sleep(0.5)

    async def adopt_entity(
        self,
        current: dict[str, Any] | None,
        saved: dict[str, Any] | None,
        label: str,
        *,
        created: bool = False,
    ) -> bool:
        """Give a target entity the entity ID and settings it had in the backup.

        ``created`` tells that this run has just created it. Return whether it was
        disabled and is enabled again.
        """
        if saved is None:
            return False
        if current is None:
            if self.dry_run:
                self.planned.add(saved["entity_id"])
                # It will get a new registry ID: show what then points to it.
                name = saved["entity_id"]
                self.replace_id(saved, {"id": f"new {name}"}, (name, name))
            return False
        wanted = saved["entity_id"]
        full = await self.full_entry(current)
        entity_id = current["entity_id"]
        if entity_id != wanted:
            if self.taken(wanted) and wanted not in self.planned:
                self.report.todo(
                    tr(
                        "{label}: {entity_id} cannot be renamed to {wanted}, "
                        "that ID is already taken. What is created from the "
                        "backup uses {entity_id}. Existing automations and "
                        "dashboards stay with {wanted}, please check.",
                        label=label,
                        entity_id=entity_id,
                        wanted=wanted,
                    )
                )
                self.maps.entity_ids[wanted] = entity_id
            else:
                await self.rename(current, wanted)
                entity_id = current["entity_id"]
        self.replace_id(saved, current, (wanted, entity_id))
        # Added again since the backup, so nobody has chosen its settings yet.
        created = created or any(
            saved.get(key) not in (None, current.get(key))
            for key in ("id", "config_entry_id")
        )
        return await self.apply_entity_settings(
            entity_id, full, saved, everything=created
        )

    async def announce_entity(self, saved: dict[str, Any], label: str) -> None:
        """Say in a dry run what will happen to an entity that is created."""
        wanted = saved["entity_id"]
        if self.taken(wanted) and wanted not in self.planned:
            self.report.todo(
                tr(
                    "{label}: the ID {wanted} is already taken, it will get "
                    "another one. Existing automations and dashboards stay with "
                    "{wanted}, please check.",
                    label=label,
                    wanted=wanted,
                )
            )
        await self.adopt_entity(None, saved, label)

    async def full_entry(self, current: dict[str, Any]) -> dict[str, Any]:
        """Return the full registry entry, fetched ahead or now."""
        registry_id = str(current.get("id"))
        if (full := self.extended.get(registry_id)) is not None:
            return full
        # In a dry run Home Assistant still knows it under the ID from before.
        entity_id = self.renamed.get(registry_id, (current["entity_id"], ""))[0]
        fetched = await extended_entities(self.client, [entity_id])
        return fetched.get(entity_id, current)

    async def rename(self, entity: dict[str, Any], wanted: str) -> bool:
        """Give an entity another ID and note it, also in a dry run."""
        entity_id = entity["entity_id"]
        if (entity_id, wanted) in self.refused_names:
            return False
        result = await self.ws_change(
            tr("Entities renamed"),
            tr("rename {entity_id} to {wanted}", entity_id=entity_id, wanted=wanted),
            "config/entity_registry/update",
            entity_id=entity_id,
            new_entity_id=wanted,
        )
        if result is None and not self.dry_run:
            self.refused_names.add((entity_id, wanted))
            return False
        self.snap.rename(entity, wanted)
        registry_id = str(entity.get("id"))
        first = self.moved.get(registry_id, (entity_id, ""))[0]
        self.moved[registry_id] = (first, wanted)
        if self.dry_run:
            before = self.renamed.get(registry_id, (entity_id, ""))[0]
            self.renamed[registry_id] = (before, wanted)
        return True

    async def rename_in_order(
        self, matched: list[tuple[dict[str, Any], dict[str, Any]]]
    ) -> None:
        """Rename entities that hold each other's IDs.

        One after the other as the IDs become free. Where they go round in a
        circle, one of them steps aside first, and back if the rest is refused.
        """
        moved: list[tuple[dict[str, Any], str, str]] = []
        pending = {
            target["entity_id"]: (target, saved["entity_id"])
            for target, saved in matched
            if target["entity_id"] != saved["entity_id"]
        }
        while pending:
            free = [held for held, (_, to) in pending.items() if not self.taken(to)]
            for held in free:
                target, wanted = pending.pop(held)
                # Two may want the same one: the second is reported later.
                if not self.taken(wanted):
                    await self.rename(target, wanted)
            if free:
                continue
            if (held := self._circle(pending)) is None:
                break
            target, wanted = pending.pop(held)
            aside = f"{held}_moving"
            while self.taken(aside):
                aside += "_"
            if await self.rename(target, aside):
                pending[aside] = target, wanted
                moved.append((target, aside, held))
        for target, aside, held in moved:
            if target["entity_id"] == aside and not self.taken(held):
                await self.rename(target, held)

    @staticmethod
    def _circle(pending: dict[str, tuple[dict[str, Any], str]]) -> str | None:
        """Return one ID of a circle of entities that want each other's IDs."""
        for start in pending:
            seen: set[str] = set()
            held = start
            while held in pending and held not in seen:
                seen.add(held)
                held = pending[held][1]
            if held in seen:
                return held
        return None

    async def set_entity_area(self, entity_id: str, area: str | None) -> None:
        """Set the area on its own: Home Assistant may refuse it.

        Since 2026.12 an entity without a name of its own cannot have an area
        that differs from its device.
        """
        kind = tr("Entities adjusted")
        self.report.action(
            kind,
            tr("adjust {entity_id}: {names}", entity_id=entity_id, names="area_id"),
        )
        if self.dry_run:
            return
        try:
            await self.client.ws(
                "config/entity_registry/update", entity_id=entity_id, area_id=area
            )
        except HAError as err:
            self.report.undo(kind)
            self.report.todo(
                tr(
                    "{entity_id}: its own area was not accepted, set the area on "
                    "the device ({err})",
                    entity_id=entity_id,
                    err=err,
                )
            )

    async def apply_entity_settings(
        self,
        entity_id: str,
        full: dict[str, Any],
        saved: dict[str, Any],
        *,
        everything: bool,
    ) -> bool:
        """Copy name, area, labels and aliases; the other settings if allowed.

        Those are set with "Overwrite", or with ``everything`` for a new entity.
        Return whether the entity was disabled and is enabled again.
        """
        maps = self.maps
        changes: dict[str, Any] = {}
        for key in ("name", "icon"):
            if saved.get(key) != full.get(key):
                changes[key] = saved.get(key)
        area = self.wanted_area(saved, full)
        labels = maps.label_list(saved.get("labels") or [])
        if labels != sorted(full.get("labels") or []):
            changes["labels"] = labels
        if "aliases" in saved and (saved.get("aliases") or []) != (
            full.get("aliases") or []
        ):
            changes["aliases"] = saved.get("aliases") or []
        if saved.get("device_class") != full.get("device_class"):
            changes["device_class"] = saved.get("device_class")
        categories = {
            scope: maps.categories.get(cat, cat)
            for scope, cat in (saved.get("categories") or {}).items()
            if ("category_id", cat) not in maps.lost
        }
        for scope in full.get("categories") or {}:
            categories.setdefault(scope, None)
        if categories and categories != (full.get("categories") or {}):
            changes["categories"] = categories
        for flag in ("hidden_by", "disabled_by"):
            wanted_flag = flag_change(saved.get(flag), full.get(flag))
            if wanted_flag is not KEEP:
                changes[flag] = wanted_flag
        current_options = full.get("options") or {}
        wanted_options = dict(saved.get("options") or {})
        if self.overwrite and "options" in saved:
            # Set since the backup: None removes them.
            wanted_options |= dict.fromkeys(
                current_options.keys() - wanted_options.keys()
            )
        options = {
            domain: values
            for domain, values in sorted(wanted_options.items())
            if domain not in OWNED_OPTION_DOMAINS
            and not domain.endswith(OWNED_OPTION_SUFFIX)
            and current_options.get(domain) != values
        }
        if not (self.overwrite or everything):
            kept = changes.keys() - {"name", "labels", "aliases"}
            if kept or options:
                self.differs(entity_id)
            changes = {k: v for k, v in changes.items() if k not in kept}
            options = {}

        async def move() -> None:
            if area != full.get("area_id"):
                self.report.replaces(full.get("area_id"))
                await self.set_entity_area(entity_id, area)

        # The name can only go once the area is gone, see set_entity_area.
        area_first = area is None and changes.get("name", KEEP) is None
        if area_first:
            await move()
        if changes:
            await self.ws_change(
                tr("Entities adjusted"),
                tr(
                    "adjust {entity_id}: {names}",
                    entity_id=entity_id,
                    names=", ".join(sorted(changes)),
                ),
                "config/entity_registry/update",
                replaces={key: full.get(key) for key in changes},
                entity_id=entity_id,
                **changes,
            )
        if not area_first:
            await move()
        for domain, values in options.items():
            await self.ws_change(
                tr("Entity options set"),
                tr(
                    "{entity_id}: set options '{domain}'",
                    entity_id=entity_id,
                    domain=domain,
                ),
                "config/entity_registry/update",
                replaces=current_options.get(domain),
                entity_id=entity_id,
                options_domain=domain,
                options=values,
            )
        return changes.get("disabled_by", KEEP) is None

    def wanted_area(self, saved: dict[str, Any], current: dict[str, Any]) -> Any:
        """Return the area an item gets; the present one if its own is lost."""
        area = saved.get("area_id")
        if ("area_id", area) in self.maps.lost:
            return current.get("area_id")
        return self.maps.area(area)

    # -- floors, labels, categories, areas ---------------------------------

    async def restore_structure(self) -> None:
        """Create missing floors, labels, categories and areas."""
        self.report.step(tr("Floors, labels, categories, areas"))
        snap = self.snap
        await self._restore_named(
            self.backup.get("floors", []),
            snap.floors,
            id_key="floor_id",
            mapping=self.maps.floors,
            kind=tr("Floors created"),
            msg_type="config/floor_registry/create",
            build=lambda f: {
                "name": f["name"],
                "level": f.get("level"),
                "icon": f.get("icon"),
                "aliases": f.get("aliases") or [],
            },
        )
        await self._restore_named(
            self.backup.get("labels", []),
            snap.labels,
            id_key="label_id",
            mapping=self.maps.labels,
            kind=tr("Labels created"),
            msg_type="config/label_registry/create",
            build=lambda lb: {
                key: lb.get(key) for key in ("name", "icon", "color", "description")
            },
        )
        for scope, saved in (self.backup.get("categories") or {}).items():
            await self._restore_named(
                saved,
                snap.categories.get(scope, []),
                id_key="category_id",
                mapping=self.maps.categories,
                kind=tr("Categories created"),
                msg_type="config/category_registry/create",
                build=partial(self._category, scope),
                plain=str.casefold,
            )
        await self._restore_named(
            self.backup.get("areas", []),
            snap.areas,
            id_key="area_id",
            mapping=self.maps.areas,
            kind=tr("Areas created"),
            msg_type="config/area_registry/create",
            build=lambda a: {
                "name": a["name"],
                "floor_id": None
                if ("floor_id", a.get("floor_id")) in self.maps.lost
                else self.maps.floor(a.get("floor_id")),
                "icon": a.get("icon"),
                "picture": a.get("picture"),
                "aliases": a.get("aliases") or [],
                "labels": self.maps.label_list(a.get("labels") or []),
            },
        )
        changed_areas = self._new_ids(self.maps.areas)
        if changed_areas:
            self.report.info(
                tr("Areas with a new ID (references are rewritten): ")
                + ", ".join(f"{k} -> {v}" for k, v in changed_areas.items())
            )
            self.report.todo(
                tr(
                    "Check templates with area_entities('...') or similar "
                    "for the new area IDs: "
                )
                + ", ".join(changed_areas)
            )
        if changed := self._new_ids(self.maps.floors):
            self.report.todo(
                tr(
                    "Check templates with floor_areas('...') or similar "
                    "for the new floor IDs: "
                )
                + ", ".join(changed)
            )
        if changed := self._new_ids(self.maps.labels):
            self.report.todo(
                tr(
                    "Check templates with label_entities('...') or similar "
                    "for the new label IDs: "
                )
                + ", ".join(changed)
            )

    @staticmethod
    def _new_ids(mapping: dict[str, str]) -> dict[str, str]:
        """Return the saved IDs that are another one now."""
        return {old: new for old, new in mapping.items() if old != new}

    @staticmethod
    def _category(scope: str, category: dict[str, Any]) -> dict[str, Any]:
        return {"icon": None, **category_payload(scope, category)}

    async def _restore_named(
        self,
        saved: list[dict[str, Any]],
        current: list[dict[str, Any]],
        *,
        id_key: str,
        mapping: dict[str, str],
        kind: str,
        msg_type: str,
        build: Callable[[dict[str, Any]], dict[str, Any]],
        plain: Callable[[str], str] = plain_name,
    ) -> None:
        """Create what is missing by ID and by name."""
        by_id = {item[id_key]: item for item in current}
        # Who has which name now. The name of another saved item tells nothing:
        # that one was renamed after the backup.
        holders = {plain(str(item.get("name", ""))): item[id_key] for item in current}
        saved_ids = {item[id_key] for item in saved}
        present: list[tuple[dict[str, Any], dict[str, Any]]] = []
        missing: list[dict[str, Any]] = []
        for item in saved:
            match = by_id.get(item[id_key])
            if match is None:
                holder = holders.get(plain(item["name"]))
                match = None if holder in saved_ids else by_id.get(str(holder))
            if match is None:
                missing.append(item)
                continue
            mapping[item[id_key]] = match[id_key]
            self.replaced[f"{id_key} {item[id_key]}"] = (
                f"{item[id_key]} → {match[id_key]}"
            )
            present.append((item, match))
        if self.overwrite:
            # Before anything is created: a name may still be in use.
            await self._update_all_named(
                present, holders, id_key, msg_type, build, plain
            )
        for item in missing:
            old_id = item[id_key]
            if plain(item["name"]) in holders:
                self.maps.lost.add((id_key, old_id))
                self.report.todo(
                    tr(
                        "'{name}' is not created: another one was given this name "
                        "after the backup, please check.",
                        name=item["name"],
                    )
                )
                continue
            payload = {k: v for k, v in build(item).items() if v is not None}
            result = await self.ws_change(
                kind, tr("create '{name}'", name=item["name"]), msg_type, **payload
            )
            if isinstance(result, dict):
                mapping[old_id] = result[id_key]
            elif self.dry_run:
                # Home Assistant makes the ID of a new one from its name.
                mapping[old_id] = (
                    old_id
                    if id_key == "category_id"
                    else self._id_from_name(item["name"], {*by_id, *mapping.values()})
                )
            else:
                # Not created: nothing may be set to an ID that does not exist.
                self.maps.lost.add((id_key, old_id))
                continue
            holders[plain(item["name"])] = mapping[old_id]
            self.replaced[f"{id_key} {old_id}"] = f"{old_id} → {mapping[old_id]}"
        if not self.overwrite:
            for item, match in present:
                if self._changes_named(item, match, id_key, build(item)):
                    self.differs(f"'{item['name']}'")

    @staticmethod
    def _id_from_name(name: str, taken: set[str]) -> str:
        """Return the ID that a new floor, area or label gets."""
        wanted = base = slugify(name)
        number = 1
        while wanted in taken:
            number += 1
            wanted = f"{base}_{number}"
        return wanted

    async def _update_all_named(
        self,
        present: list[tuple[dict[str, Any], dict[str, Any]]],
        holders: dict[str, str],
        id_key: str,
        msg_type: str,
        build: Callable[[dict[str, Any]], dict[str, Any]],
        plain: Callable[[str], str],
    ) -> None:
        """Set existing items back, each one when its name is free.

        Where they hold each other's names in a circle, one gets another name
        first.
        """

        def note(current: dict[str, Any], name: str) -> None:
            holders.pop(plain(str(current.get("name", ""))), None)
            holders[plain(name)] = current[id_key]
            current["name"] = name

        def holder(saved: dict[str, Any], current: dict[str, Any]) -> str | None:
            """Return who else has the wanted name."""
            held = holders.get(plain(saved["name"]))
            return None if held == current[id_key] else held

        pending = [(saved, dict(current)) for saved, current in present]
        # Those with another name for the time being, and the name they had.
        moved: dict[str, tuple[dict[str, Any], str, str]] = {}
        while pending:
            free = [pair for pair in pending if holder(*pair) is None]
            waiting = {current[id_key] for _, current in pending}
            stuck = [pair for pair in pending if holder(*pair) not in waiting]
            if not free and not stuck:
                saved, current = pending[0]
                name = f"{saved['name']} (…)"
                while plain(name) in holders:
                    name += "…"
                wanted = {**build(saved), **current, "name": name}
                # Once each: a damaged backup can want one name for two items.
                if current[id_key] not in moved and await self._update_named(
                    {"name": name}, current, id_key, msg_type, wanted
                ):
                    moved[current[id_key]] = current, name, str(current["name"])
                    note(current, name)
                    continue
                stuck = [pending[0]]
            saved, current = (free or stuck)[0]
            pending = [pair for pair in pending if pair[1] is not current]
            wanted = build(saved)
            if not free:
                self.report.todo(
                    tr(
                        "'{current}' cannot get its name '{name}' back: another "
                        "one has it now, please check.",
                        current=moved[current[id_key]][2]
                        if current[id_key] in moved
                        else current.get("name"),
                        name=saved["name"],
                    )
                )
                wanted["name"] = current.get("name")
            if await self._update_named(saved, current, id_key, msg_type, wanted):
                note(current, wanted["name"])
        for current, aside, name in moved.values():
            # The other one was refused: back to the name from before.
            if current["name"] == aside and plain(name) not in holders:
                wanted = {**build(current), "name": name}
                await self._update_named(
                    {"name": name}, current, id_key, msg_type, wanted
                )

    async def _update_named(
        self,
        saved: dict[str, Any],
        current: dict[str, Any],
        id_key: str,
        msg_type: str,
        wanted: dict[str, Any],
    ) -> bool:
        """Set a floor, area, label or category back; return whether it worked."""
        changes = self._changes_named(saved, current, id_key, wanted)
        if not changes:
            return True
        names = ", ".join(sorted(changes))
        if "scope" in wanted:
            changes["scope"] = wanted["scope"]
        failures = len(self.report.errors)
        await self.ws_change(
            tr("Floors, labels, categories, areas updated"),
            tr(
                "set '{name}' back to the backup: {names}",
                name=saved["name"],
                names=names,
            ),
            msg_type.replace("/create", "/update"),
            replaces={key: current.get(key) for key in changes},
            **{id_key: current[id_key]},
            **changes,
        )
        return len(self.report.errors) == failures

    def _changes_named(
        self,
        saved: dict[str, Any],
        current: dict[str, Any],
        id_key: str,
        wanted: dict[str, Any],
    ) -> dict[str, Any]:
        """Return the values in which a floor, area, label or category differs."""

        def same(value: Any) -> Any:
            return (sorted(value, key=str) if isinstance(value, list) else value) or (
                0 if value == 0 else None
            )

        return {
            key: value
            for key, value in wanted.items()
            if key in saved
            and same(value) != same(current.get(key))
            # A floor that could not be created: the present one stays.
            and not (key == "floor_id" and (key, saved[key]) in self.maps.lost)
        }

    async def restore_area_sensors(self) -> None:
        """Set the sensors of the areas, now that the entities are back.

        Of existing areas only where there is none, or all with overwrite.
        """
        areas = {area["area_id"]: area for area in self.snap.areas}
        for area in self.backup.get("areas", []):
            if ("area_id", area["area_id"]) in self.maps.lost:
                continue
            current = areas.get(self.maps.area(area["area_id"]) or "", {})
            wanted = {
                key: self.maps.entity(area[key]) if area[key] else None
                for key in ("temperature_entity_id", "humidity_entity_id")
                if key in area and (self.overwrite or not current.get(key))
            }
            present = {
                key: entity_id
                for key, entity_id in wanted.items()
                if entity_id != current.get(key)
                and (
                    entity_id is None
                    or self.taken(entity_id)
                    or entity_id in self.planned
                )
            }
            lost = {
                entity_id
                for key, entity_id in wanted.items()
                if entity_id and entity_id != current.get(key) and key not in present
            }
            for entity_id in sorted(lost):
                self.report.todo(
                    tr(
                        "Area '{name}': its sensor {entity_id} does not exist.",
                        name=area.get("name"),
                        entity_id=entity_id,
                    )
                )
            if present:
                await self.ws_change(
                    tr("Area sensors set"),
                    tr(
                        "Area '{name}': set {names}",
                        name=area.get("name"),
                        names=", ".join(sorted(v or "-" for v in present.values())),
                    ),
                    "config/area_registry/update",
                    replaces={key: current.get(key) for key in present},
                    area_id=self.maps.area(area["area_id"]),
                    **present,
                )

    # -- integration devices and entities ----------------------------------

    async def restore_integration(self) -> None:
        """Match devices and entities of the integration and apply settings."""
        self.report.step(
            tr("Devices and entities of {integration}", integration=self.integration)
        )
        gateways = select_gateways(self.snap.entries, self.integration)
        if not gateways:
            found = await discovered_gateways(self.client, self.integration)
            saved_hosts = [
                g["host"] for g in self.backup.get("gateways", []) if g.get("host")
            ]
            hint = ""
            if found:
                hint = tr(
                    " Home Assistant found a gateway at {names}: "
                    "Settings > Devices & services > Discovered.",
                    names=", ".join(found),
                )
            elif saved_hosts:
                hint = tr(
                    " Address according to the backup: {names}.",
                    names=", ".join(saved_hosts),
                )
            self.report.todo(
                tr(
                    "There is no entry of {integration}. Add the gateway "
                    "first, then repeat the restore.{hint}",
                    integration=self.integration,
                    hint=hint,
                )
            )
            return
        entry_ids = {g["entry_id"] for g in gateways}
        prefix_of = gateway_prefixes(self.snap, self.integration, entry_ids)
        prefixes = [p for p in prefix_of.values() if p]
        devices_by_key: dict[tuple[str, str], dict[str, Any]] = {}
        present_keys: dict[str, set[str]] = {}
        for device in self.snap.devices:
            for entry_id in entry_ids.intersection(device_entry_ids(device)):
                for key in device_keys(device, self.integration, prefixes):
                    devices_by_key.setdefault((entry_id, key), device)
                    present_keys.setdefault(entry_id, set()).add(key)
        match = GatewayMatch(
            self.backup,
            [{"entry_id": entry, "prefix": prefix_of[entry]} for entry in prefix_of],
            present_keys,
        )
        for gw in gateways:
            self.report.info(
                tr("Target: '{title}' ({state})", title=gw["title"], state=gw["state"])
            )
        for saved_gateway in self.backup.get("gateways", []):
            if match.absent(saved_gateway.get("entry_id")):
                self.report.todo(
                    tr(
                        "Gateway '{title}' is not set up. Its devices are "
                        "left out. Add the gateway and restore again.",
                        title=saved_gateway.get("title"),
                    )
                )
        await self.restore_gateway_settings(gateways, match)

        areas = area_names(self.backup)
        areas_now = area_names({"areas": self.snap.areas})
        missing_devices = 0
        for saved in self.backup["devices"]:
            owner = match.owners.get(saved["id"])
            target = next(
                (
                    devices_by_key[entry_id, key]
                    for entry_id in match.candidates(owner, saved["keys"])
                    for key in saved["keys"]
                    if (entry_id, key) in devices_by_key
                ),
                None,
            )
            if target is None and match.absent(owner):
                missing_devices += 1
                continue
            if target is None:
                missing_devices += 1
                self.report.todo(
                    tr(
                        "Device '{name_by_user}' is missing on the gateway "
                        "(not learned in?).",
                        name_by_user=device_title(saved, areas),
                    )
                )
                continue
            self.replace_id(
                saved,
                target,
                (device_title(saved, areas), device_title(target, areas_now)),
            )
            changes: dict[str, Any] = {}
            area = self.wanted_area(saved, target)
            if area != target.get("area_id"):
                changes["area_id"] = area
            if saved.get("name_by_user") != target.get("name_by_user"):
                changes["name_by_user"] = saved.get("name_by_user")
            labels = self.maps.label_list(saved.get("labels") or [])
            if labels != sorted(target.get("labels") or []):
                changes["labels"] = labels
            wanted_flag = flag_change(
                saved.get("disabled_by"), target.get("disabled_by")
            )
            if wanted_flag is not KEEP:
                if self.overwrite or saved["id"] != target["id"]:
                    changes["disabled_by"] = wanted_flag
                else:
                    self.differs(
                        tr(
                            "Device '{name}'",
                            name=device_title(saved, areas),
                        )
                    )
            if changes:
                await self.ws_change(
                    tr("Devices adjusted"),
                    tr(
                        "adjust device '{name_by_user}': {names}",
                        name_by_user=device_title(saved, areas),
                        names=", ".join(sorted(changes)),
                    ),
                    "config/device_registry/update",
                    replaces={key: target.get(key) for key in changes},
                    device_id=target["id"],
                    **changes,
                )

        entities_by_key: dict[tuple[str, str], dict[str, Any]] = {}
        for entity in self.snap.entities:
            entry_id = entity.get("config_entry_id")
            if entry_id is not None and entry_id in entry_ids:
                entities_by_key.setdefault(
                    (entry_id, entity_key(entity, prefixes)), entity
                )
        saved_entities = [e for e in self.backup["entities"] if "key" in e]
        matched: list[tuple[dict[str, Any], dict[str, Any]]] = []
        missing_entities = 0
        for saved in saved_entities:
            key, owner = saved["key"], saved.get("config_entry_id")
            target = next(
                (
                    entities_by_key[entry_id, key]
                    for entry_id in match.candidates(
                        owner, [key], saved.get("device_id")
                    )
                    if (entry_id, key) in entities_by_key
                ),
                None,
            )
            if target is None:
                missing_entities += not match.absent(owner)
                continue
            matched.append((target, saved))
        fetched = await extended_entities(
            self.client, [target["entity_id"] for target, _ in matched]
        )
        self.extended = {
            str(target.get("id")): fetched[target["entity_id"]]
            for target, _ in matched
            if target["entity_id"] in fetched
        }
        await self.rename_in_order(matched)
        for target, saved in matched:
            await self.adopt_entity(target, saved, tr("Entity"))
        self.extended = {}
        self.report.info(
            tr(
                "{count} of {count_2} entities matched, {value} of {count_3} devices.",
                count=len(matched),
                count_2=len(saved_entities),
                value=len(self.backup["devices"]) - missing_devices,
                count_3=len(self.backup["devices"]),
            )
        )
        if missing_entities:
            self.report.todo(
                tr(
                    "{missing_entities} saved entities do not exist in the "
                    "target (devices are missing or have other functions).",
                    missing_entities=missing_entities,
                )
            )

    async def restore_gateway_settings(
        self, gateways: list[dict[str, Any]], match: GatewayMatch
    ) -> None:
        """Copy title, entry preferences and options to the matching gateway."""
        by_id = {g["entry_id"]: g for g in gateways}
        for saved in self.backup.get("gateways", []):
            target = by_id.get(match.pairs.get(saved.get("entry_id") or "", ""))
            if target is None:
                continue
            label = f"Gateway '{target['title']}'"
            if saved.get("host"):
                current = await read_gateway_address(
                    self.client, self.integration, target["entry_id"]
                )
                if current.get("host") and current["host"] != saved["host"]:
                    self.report.info(
                        tr(
                            "{label} now runs at {host}, the backup has {host_2}.",
                            label=label,
                            host=current["host"],
                            host_2=saved["host"],
                        )
                    )
            changes: dict[str, Any] = {}
            title = custom_title(saved)
            if title and title != target["title"]:
                changes["title"] = title
            for pref in ("pref_disable_new_entities", "pref_disable_polling"):
                if saved.get(pref) is not None and saved[pref] != target.get(pref):
                    changes[pref] = saved[pref]
            # Added again since the backup, so nobody has chosen its settings yet.
            allowed = self.overwrite or target["entry_id"] != saved.get("entry_id")
            if changes and allowed:
                await self.ws_change(
                    tr("Gateway settings applied"),
                    f"{label}: {', '.join(sorted(changes))}",
                    "config_entries/update",
                    replaces={key: target.get(key) for key in changes},
                    entry_id=target["entry_id"],
                    **changes,
                )
            options = await self.gateway_options(target, saved, label)
            if options and allowed:
                await self.submit_options(
                    target["entry_id"],
                    *options,
                    tr("Gateway settings applied"),
                    label,
                )
            times = await self.travel_times_to_set(target["entry_id"], saved)
            if times is not None and allowed:
                await self.set_travel_times(target, *times, label)
            if (changes or options or times) and not allowed:
                self.differs(label)

    async def travel_times_to_set(
        self, entry_id: str, saved: dict[str, Any]
    ) -> tuple[dict[str, Any], dict[str, Any]] | None:
        """Return the present travel times and those to be set, None if equal."""
        before = saved.get(TIMES_BEFORE)
        if "travel_times" not in saved and not isinstance(before, dict):
            return None
        current = travel_times(await self.client.gateway_travel_times(entry_id))
        wanted = travel_times(before or saved.get("travel_times"))
        safety = self.backup.get(SAFETY)
        if not isinstance(safety, dict) or "changed" in safety:
            # A blind or channel that is not in the backup keeps its time.
            wanted = {
                blind: current.get(blind, {}) | wanted.get(blind, {})
                for blind in current.keys() | wanted.keys()
            }
        for blind, channels in (before or {}).items():
            for channel, seconds in (
                channels.items() if isinstance(channels, dict) else ()
            ):
                if seconds is None:
                    wanted.get(blind, {}).pop(channel, None)
        wanted = {blind: channels for blind, channels in wanted.items() if channels}
        return None if wanted == current else (current, wanted)

    async def set_travel_times(
        self,
        target: dict[str, Any],
        current: dict[str, Any],
        wanted: dict[str, Any],
        label: str,
    ) -> None:
        """Store the travel times; they count once the entry is loaded again."""
        changed = [
            key
            for key in sorted(current.keys() | wanted.keys())
            if current.get(key) != wanted.get(key)
        ]
        kind = tr("Gateway settings applied")
        self.report.action(
            kind,
            tr("{label}: travel times of blinds: {n}", label=label, n=len(changed)),
        )
        self.report.replaces({key: current.get(key) for key in changed})
        if self.dry_run:
            return
        entry_id = target["entry_id"]
        if not await self.client.set_gateway_travel_times(entry_id, wanted):
            self.report.undo(kind)
            self.report.error(
                tr("{label}: the travel times cannot be stored.", label=label)
            )
        elif target.get("state") == "loaded":
            self.to_load[entry_id] = label

    async def load_gateways(self) -> None:
        """Load the gateways again whose travel times were set, after all else."""
        for entry_id, label in self.to_load.items():
            status, _ = await self.client.rest(
                "POST", f"/api/config/config_entries/entry/{entry_id}/reload"
            )
            if status != 200:
                self.report.todo(
                    tr(
                        "{label}: please reload the entry, the travel times of the "
                        "blinds only count then.",
                        label=label,
                    )
                )

    async def gateway_options(
        self, target: dict[str, Any], saved: dict[str, Any], label: str
    ) -> tuple[dict[str, Any], dict[str, Any]] | None:
        """Return the present options and those to be set, None if they are equal."""
        wanted = (saved.get("options") or {}).get("values")
        if not wanted or not target.get("supports_options"):
            return None
        current = (await read_entry_options(self.client, target["entry_id"])).get(
            "values"
        )
        if current is None or current == wanted:
            return None
        values = dict(wanted)
        for key in CONFIRMED_OPTIONS:
            if bool(values.get(key)) is bool(current.get(key)):
                continue
            on = values.get(key)
            # Switching it off is up to the user as well: it was allowed on purpose.
            values[key] = current.get(key, False)
            if on:
                self.report.todo(
                    tr(
                        "{label}: '{key}' was on in the backup. Please "
                        "confirm that yourself in the options of the entry.",
                        label=label,
                        key=key,
                    )
                )
        return None if values == current else (current, values)

    async def submit_options(
        self,
        entry_id: str,
        current: dict[str, Any],
        values: dict[str, Any],
        kind: str,
        label: str,
        later: dict[str, Any] | None = None,
    ) -> None:
        """Walk an entry's options flow with ``values``, or only report it.

        ``later`` fills the steps after the first one, if the backup has them.
        """
        keys = {*values, *current}
        changed = sorted(k for k in keys if values.get(k) != current.get(k))
        self.report.action(
            kind, tr("{label}: options {names}", label=label, names=", ".join(changed))
        )
        self.report.replaces({key: current.get(key) for key in changed})
        if self.dry_run:
            return
        status, result = await open_options_flow(self.client, entry_id)
        if status != 200 or not isinstance(result, dict) or "flow_id" not in result:
            self.report.undo(kind)
            self.report.error(
                tr(
                    "{label}: options cannot be changed (HTTP {status})",
                    label=label,
                    status=status,
                )
            )
            return
        flow_id = result["flow_id"]
        payload, _ = flow_payload(result.get("data_schema") or [], values, None)
        for _ in range(8):
            status, result = await self.client.rest(
                "POST", f"/api/config/config_entries/options/flow/{flow_id}", payload
            )
            if (
                not later
                or status != 200
                or not isinstance(result, dict)
                or result.get("type") != "form"
                or result.get("errors")
            ):
                break
            payload, missing = flow_payload(
                result.get("data_schema") or [], later, None
            )
            if missing:
                break
        if status != 200 or not isinstance(result, dict):
            self.report.undo(kind)
            self.report.error(
                tr(
                    "{label}: options: HTTP {status}: {result}",
                    label=label,
                    status=status,
                    result=result,
                )
            )
        elif result.get("type") == "form" and not result.get("errors"):
            # Without the values, or without an end, it is left to the user.
            self.report.undo(kind)
            await self.client.rest(
                "DELETE", f"/api/config/config_entries/options/flow/{flow_id}"
            )
            self.report.todo(
                tr(
                    "{label}: the options have several steps, please set "
                    "them yourself.",
                    label=label,
                )
            )
        elif result.get("type") != "create_entry":
            self.report.undo(kind)
            await self.client.rest(
                "DELETE", f"/api/config/config_entries/options/flow/{flow_id}"
            )
            self.report.error(
                tr(
                    "{label}: options not accepted ({type})",
                    label=label,
                    type=result.get("type"),
                )
            )

    # -- storage helpers ---------------------------------------------------

    async def restore_storage_helpers(self) -> None:
        """Create input_* and similar helpers that are missing."""
        self.report.step(tr("Helpers (input_*, counters, timers, schedules)"))
        lists: dict[str, list[dict[str, Any]]] = {}
        for domain in dict.fromkeys(
            record["domain"] for record in self.backup.get("storage_helpers", [])
        ):
            try:
                lists[domain] = list(await self.client.ws(f"{domain}/list"))
            except HAError as err:
                # Unreadable is not the same as empty: they could be there already.
                self.report.error(
                    tr("{domain} not available: {err}", domain=domain, err=err)
                )
        records = [
            record
            for record in self.backup.get("storage_helpers", [])
            if record["domain"] in lists
        ]
        found = self.match_storage_helpers(records, lists)
        present = [
            (record, item, self.snap.find_entity(record["domain"], item["id"]))
            for record, item in zip(records, found, strict=True)
            if item is not None
        ]
        # First those that are there: they may hold the ID of a missing one.
        await self.rename_in_order(
            [
                (entity, self.backup_entities[record["entity_id"]])
                for record, _, entity in present
                if entity is not None and record["entity_id"] in self.backup_entities
            ]
        )
        for record, item, entity in present:
            await self.update_storage_helper(record, item)
            saved = self.backup_entities.get(record["entity_id"])
            await self.adopt_entity(entity, saved, tr("Helper"))
        others = {
            domain: [
                item
                for item in items
                if not any(item is match for match in found)
                and f"{domain}|{item['id']}" not in self.present_then
            ]
            for domain, items in lists.items()
        }
        for record, match in zip(records, found, strict=True):
            if match is None:
                domain = record["domain"]
                await self.create_storage_helper(record, lists[domain], others[domain])

    def match_storage_helpers(
        self, records: list[dict[str, Any]], lists: dict[str, list[dict[str, Any]]]
    ) -> list[dict[str, Any] | None]:
        """Find the present item of each saved helper.

        Home Assistant names a new helper after its present title, so after a
        restore the ID can differ. Then the entity ID tells, or the content if the
        entity was renamed. What was there next to it is never the saved one.
        """
        others = {(record["domain"], record["item"]["id"]) for record in records}
        others |= {
            (domain, item["id"])
            for domain, items in lists.items()
            for item in items
            if f"{domain}|{item['id']}" in self.present_then
        }
        found: list[dict[str, Any] | None] = [None] * len(records)
        used: set[tuple[str, str]] = set()

        def same_id(record: dict[str, Any], item: dict[str, Any]) -> bool:
            return bool(item["id"] == record["item"]["id"])

        def same_entity(record: dict[str, Any], item: dict[str, Any]) -> bool:
            entity = self.snap.by_entity_id.get(record["entity_id"])
            return (
                entity is not None
                and entity["platform"] == record["domain"]
                and entity["unique_id"] == item["id"]
            )

        def same_content(record: dict[str, Any], item: dict[str, Any]) -> bool:
            return bool({**item, "id": record["item"]["id"]} == record["item"])

        for same in (same_id, same_entity, same_content):
            for number, record in enumerate(records):
                if found[number] is not None:
                    continue
                for item in lists[record["domain"]]:
                    name = record["domain"], item["id"]
                    if name in used or (name in others and same is not same_id):
                        continue
                    if same(record, item):
                        found[number] = item
                        used.add(name)
                        break
        return found

    async def update_storage_helper(
        self, record: dict[str, Any], current: dict[str, Any]
    ) -> None:
        """Set an existing helper back to the saved values with overwrite."""
        domain, item = record["domain"], record["item"]
        if {**current, "id": item["id"]} == item:
            return
        if not self.overwrite:
            self.differs(record["entity_id"])
            return
        await self.ws_change(
            tr("Helpers updated"),
            tr("set {entity_id} back to the backup", entity_id=record["entity_id"]),
            f"{domain}/update",
            replaces=current,
            **{f"{domain}_id": current["id"]},
            **{k: v for k, v in item.items() if k != "id"},
        )

    async def create_storage_helper(
        self,
        record: dict[str, Any],
        present: list[dict[str, Any]],
        others: list[dict[str, Any]],
    ) -> None:
        """Create one missing helper; ``others`` belong to no saved one."""
        domain, item, entity_id = record["domain"], record["item"], record["entity_id"]
        entity = self.snap.by_entity_id.get(entity_id)
        if self.taken(entity_id) and not (
            entity is not None
            and entity["platform"] == domain
            and any(entity["unique_id"] == other["id"] for other in present)
        ):
            self.report.todo(
                tr(
                    "{entity_id} already exists (YAML?), not created.",
                    entity_id=entity_id,
                )
            )
            return
        if any(item.get("name") == other.get("name") for other in others):
            # Most likely this one, renamed and changed. A second one would
            # appear with every restore.
            self.report.todo(
                tr(
                    "{entity_id} is not created: there is another helper named "
                    "'{name}' with other values, please check.",
                    entity_id=entity_id,
                    name=item.get("name"),
                )
            )
            return
        result = await self.ws_change(
            tr("Helpers created"),
            tr(
                "create {entity_id} ('{name}')",
                entity_id=entity_id,
                name=item.get("name"),
            ),
            f"{domain}/create",
            **{k: v for k, v in item.items() if k != "id"},
        )
        saved = self.backup_entities.get(entity_id)
        if self.dry_run:
            self.planned.add(entity_id) if saved is None else (
                await self.announce_entity(saved, tr("Helper"))
            )
        elif isinstance(result, dict):
            present.append(result)
            found = await self.wait_for_entity(domain, unique_id=result["id"])
            await self.adopt_entity(
                found[0] if found else None, saved, tr("Helper"), created=True
            )

    # -- config entry helpers ----------------------------------------------

    def is_leftover(self, entity: dict[str, Any]) -> bool:
        """Whether an entity outlived its config entry.

        Home Assistant saves entries and entities at different times. After a
        power cut the entity of a deleted helper can still be registered.
        """
        entry_id = entity.get("config_entry_id")
        return entry_id is not None and all(
            entry["entry_id"] != entry_id for entry in self.snap.entries
        )

    async def remove_leftovers(self, helper: dict[str, Any]) -> None:
        """Free the entity IDs that leftovers of this helper still hold."""
        for saved_id in helper["entity_ids"]:
            entity = self.snap.by_entity_id.get(self.maps.entity(saved_id))
            if (
                entity is None
                or entity["platform"] != helper["domain"]
                or not self.is_leftover(entity)
            ):
                continue
            entity_id = entity["entity_id"]
            failures = len(self.report.errors)
            await self.ws_change(
                tr("Leftovers of deleted helpers removed"),
                tr("remove {entity_id} (its helper is gone)", entity_id=entity_id),
                "config/entity_registry/remove",
                entity_id=entity_id,
            )
            if len(self.report.errors) > failures:
                continue  # Still registered: its ID stays taken.
            self.snap.entities = [e for e in self.snap.entities if e is not entity]
            self.snap.states.pop(entity_id, None)

    def helper_entry(self, helper: dict[str, Any]) -> str | None:
        """Find the config entry of a saved helper, None if it is gone.

        The answer is empty if there is such an entity without a config entry.
        """
        for entry_id, owner in self.claimed.items():
            if owner is helper:
                return entry_id
        for find in (self.same_entry, self.same_entity, self.same_title):
            if (found := find(helper)) is not None:
                return found
        return None

    def same_entry(self, helper: dict[str, Any]) -> str | None:
        """Find the entry itself: its entities may have other IDs by now."""
        return next(
            (
                str(entry["entry_id"])
                for entry in self.snap.entries
                if entry["entry_id"] == helper.get("entry_id")
                and entry["domain"] == helper["domain"]
            ),
            None,
        )

    def same_entity(self, helper: dict[str, Any]) -> str | None:
        """Find the entry an earlier restore created, by its entity."""
        entity = self.helper_exists(helper)
        return None if entity is None else str(entity.get("config_entry_id") or "")

    def same_title(self, helper: dict[str, Any]) -> str | None:
        """Find it by title and content, if its entity was renamed since."""
        return next(
            (e for e in self.namesakes(helper) if self.same_content(e, helper)), None
        )

    def namesakes(self, helper: dict[str, Any]) -> list[str]:
        """Return entries of the same kind and title that belong to no other."""
        if helper["domain"] == "switch_as_x":
            # These are found by the switch they wrap.
            return []
        elsewhere = {
            entity_id
            for other in self.backup.get("entry_helpers", [])
            if other is not helper
            for entity_id in other["entity_ids"]
        } - set(helper["entity_ids"])
        found: list[str] = []
        for entry in self.snap.entries:
            if (entry["domain"], entry.get("title")) != (
                helper["domain"],
                helper["title"],
            ) or not self.may_be(entry["entry_id"], helper):
                continue
            names = {
                e["entity_id"] for e in self.snap.entities_of_entry(entry["entry_id"])
            }
            kinds = {entity_domain(name) for name in names}
            if not names & elsewhere and (
                not kinds or not helper["entity_ids"] or helper["helper_type"] in kinds
            ):
                found.append(str(entry["entry_id"]))
        return found

    def same_content(self, entry_id: str, helper: dict[str, Any]) -> bool:
        """Whether an entry has the saved options, as far as it has any.

        After an interrupted restore the ones that are set last can be missing.
        """
        if (present := self.present_options.get(entry_id)) is None:
            # Nothing tells that it is this one: the user has to look.
            return False
        stored = helper["options"].get("stored")
        saved = self.helper_values(helper)
        return all(
            saved.get(key) == value
            for key, value in present.items()
            # The name is what the title was at first.
            if key != "name" and (stored is not None or key in saved)
        )

    def may_be(self, entry_id: str | None, helper: dict[str, Any]) -> bool:
        """Whether an entry can be this saved helper and is not another one."""
        if entry_id is None:
            return True
        if (owner := self.claimed.get(entry_id)) is not None:
            return owner is helper
        return entry_id == helper.get("entry_id") or (
            entry_id not in self.saved_entries and entry_id not in self.present_then
        )

    def helper_exists(self, helper: dict[str, Any]) -> dict[str, Any] | None:
        """Find an existing helper entity of the same kind."""
        for saved_id in helper["entity_ids"]:
            current = self.snap.by_entity_id.get(self.maps.entity(saved_id))
            if (
                current
                and current["platform"] == helper["domain"]
                and not self.is_leftover(current)
                and self.may_be(current.get("config_entry_id"), helper)
            ):
                return current
        if helper["domain"] == "switch_as_x" and helper.get("source_entity_id"):
            source = self.maps.entity(helper["source_entity_id"])
            for entity in self.snap.entities:
                wrapped = (entity.get("options") or {}).get("switch_as_x") or {}
                if (
                    entity["platform"] == "switch_as_x"
                    and wrapped.get("entity_id") == source
                    and entity_domain(entity["entity_id"]) == helper["helper_type"]
                    and not self.is_leftover(entity)
                    and self.may_be(entity.get("config_entry_id"), helper)
                ):
                    return entity
        return None

    def helper_values(self, helper: dict[str, Any]) -> dict[str, Any]:
        """Values to fill into the helper's config flow."""
        values = {
            **(helper["options"].get("stored") or {}),
            **(helper["options"].get("values") or {}),
        }
        if helper["domain"] == "switch_as_x":
            values["entity_id"] = helper.get("source_entity_id")
            values["target_domain"] = helper.get("helper_type")
            if helper.get("invert") is not None:
                values.setdefault("invert", helper["invert"])
        rewritten: dict[str, Any] = self.maps.rewrite(values)
        return rewritten

    def helper_ready(self, helper: dict[str, Any]) -> bool:
        """Whether every entity a helper refers to exists (or will)."""
        refs, _ = referenced_tokens(self.helper_values(helper))
        known = set(self.backup_entities) | set(self.snap.by_entity_id)
        needed = {ref for ref in refs if ref in known}
        return all(self.taken(ref) or ref in self.planned for ref in needed)

    async def known_helpers(self) -> list[dict[str, Any]]:
        """Return the saved helpers that Home Assistant lists as helpers.

        The domain can come from a file and decides which config flow is
        started with the saved values. A backup holds nothing but helpers, so
        any other integration is refused before anything is done with it.
        """
        saved: list[dict[str, Any]] = list(self.backup.get("entry_helpers", []))
        if not saved:
            return []
        try:
            listed = await self.client.ws("integration/descriptions")
        except HAError as err:
            self.report.error(
                tr("Helpers skipped, integrations cannot be read: {err}", err=err)
            )
            return []
        domains = {*listed["core"]["helper"], *listed["custom"]["helper"]}
        known: list[dict[str, Any]] = []
        for helper in saved:
            if helper["domain"] in domains:
                known.append(helper)
                continue
            self.refuse(
                tr(
                    "Helper '{title}' skipped: the integration '{domain}' is "
                    "not a helper in this Home Assistant or is not installed.",
                    title=helper["title"],
                    domain=helper["domain"],
                )
            )
        return known

    async def restore_entry_helpers(self) -> None:
        """Create Switch as X, group, template and other helpers."""
        self.report.step(tr("Helpers (switch as X, groups, templates, ...)"))
        pending = await self.known_helpers()
        domains = {helper["domain"] for helper in pending}
        for entry in self.snap.entries:
            if entry["domain"] in domains:
                self.present_options[
                    entry["entry_id"]
                ] = await self.client.helper_options(entry["entry_id"])
        # First those that are there: they may hold the ID of a missing one.
        present: list[dict[str, Any]] = []
        pairs: list[tuple[dict[str, Any], dict[str, Any]]] = []
        # The surest sign first for all of them, so that none takes the entry of
        # another one with the same title.
        for find in (self.same_entry, self.same_entity, self.same_title):
            for helper in pending:
                if any(helper is done for done in present):
                    continue
                if (entry_id := find(helper)) is None:
                    continue
                if entry_id:
                    self.claimed[entry_id] = helper
                present.append(helper)
                pairs += [
                    (current, saved)
                    for current, saved in self.helper_pairs(helper, entry_id)
                    if current is not None
                ]
        await self.rename_in_order(pairs)
        for helper in present:
            await self.restore_entry_helper(helper)
        pending = [h for h in pending if not any(h is done for done in present)]
        while pending:
            waiting: list[dict[str, Any]] = []
            for helper in pending:
                if not self.helper_ready(helper):
                    waiting.append(helper)
                    continue
                await self.restore_entry_helper(helper)
            if len(waiting) == len(pending):
                for helper in waiting:
                    await self.restore_entry_helper(helper)
                break
            pending = waiting

    def saved_entities_of(self, helper: dict[str, Any]) -> list[dict[str, Any]]:
        """Return the saved entities of a helper."""
        return [
            self.backup_entities[entity_id]
            for entity_id in helper["entity_ids"]
            if entity_id in self.backup_entities
        ]

    def helper_pairs(
        self, helper: dict[str, Any], entry_id: str
    ) -> list[tuple[dict[str, Any] | None, dict[str, Any]]]:
        """Pair the entities of an existing helper with the saved ones."""
        saved_entities = self.saved_entities_of(helper)
        if entry_id == helper.get("entry_id"):
            return [
                (self.snap.find_entity(helper["domain"], str(s.get("unique_id"))), s)
                for s in saved_entities
            ]
        return self.pair_entities(
            self.snap.entities_of_entry(entry_id)
            if entry_id
            else [e for e in (self.helper_exists(helper),) if e],
            saved_entities,
        )

    async def restore_entry_helper(self, helper: dict[str, Any]) -> None:
        """Create or adjust one config entry helper."""
        label = tr(
            "Helper '{title}' ({domain})",
            title=helper["title"],
            domain=helper["domain"],
        )
        saved_entities = self.saved_entities_of(helper)
        if (entry_id := self.helper_entry(helper)) is not None:
            for current, saved in self.helper_pairs(helper, entry_id):
                if current is not None:
                    await self.adopt_entity(current, saved, label)
            if helper["domain"] == "switch_as_x":
                await self.hide_wrapped(helper, entry_id)
            if self.overwrite and entry_id:
                title = next(
                    e.get("title")
                    for e in self.snap.entries
                    if e["entry_id"] == entry_id
                )
                if title != helper["title"]:
                    await self.ws_change(
                        tr("Helpers updated"),
                        tr("{label}: title, now '{title}'", label=label, title=title),
                        "config_entries/update",
                        entry_id=entry_id,
                        title=helper["title"],
                    )
                await self.update_helper_options(helper, entry_id, label)
            elif entry_id and not self.keeps_content(entry_id, helper):
                self.differs(label)
            return
        if self.namesakes(helper):
            self.report.todo(
                tr(
                    "{label} is not created: there is another one with this title "
                    "and other options, please check.",
                    label=label,
                )
            )
            return
        values = self.helper_values(helper)
        if helper["domain"] != "switch_as_x" and options_unknown(helper):
            self.report.todo(
                tr(
                    "{label}: the options are missing in the backup, create "
                    "it by hand.",
                    label=label,
                )
            )
            return
        source = values.get("entity_id")
        if (
            helper["domain"] == "switch_as_x"
            and not self.taken(str(source))
            and source not in self.planned
        ):
            self.report.todo(
                tr(
                    "{label}: {source} is still missing, helper not created.",
                    label=label,
                    source=source,
                )
            )
            return
        await self.remove_leftovers(helper)
        self.report.action(
            tr("Helpers created"),
            tr("create {label}", label=label)
            + (
                tr(" for {entity_id}", entity_id=values.get("entity_id"))
                if helper["domain"] == "switch_as_x"
                else ""
            ),
        )
        if self.dry_run:
            for saved in saved_entities:
                await self.announce_entity(saved, label)
            self.report.actions |= used_actions(values)
            return
        entry_id = await self.run_config_flow(helper, values, label)
        if entry_id is None:
            self.report.undo(tr("Helpers created"))
            return
        self.claimed[entry_id] = helper
        self.snap.entries.append(
            {
                "entry_id": entry_id,
                "domain": helper["domain"],
                "title": helper["title"],
            }
        )
        self.report.actions |= used_actions(values)
        try:
            # The flow names the entry itself, e.g. after the wrapped switch.
            await self.client.ws(
                "config_entries/update", entry_id=entry_id, title=helper["title"]
            )
        except HAError as err:
            self.report.error(
                tr("{label}: title not set ({err})", label=label, err=err)
            )
        if saved_entities:
            created = await self.wait_for_entity(helper["domain"], entry_id=entry_id)
            for current, saved in self.pair_entities(created, saved_entities):
                await self.adopt_entity(current, saved, label)
        await self.complete_options(helper, entry_id, label)

    async def hide_wrapped(self, helper: dict[str, Any], entry_id: str) -> None:
        """Hide the switch behind an existing helper again.

        Home Assistant hides it when the helper is created, but saves that later
        than the helper. After a power cut the switch is visible again.
        """
        saved = self.backup_entities.get(str(helper.get("source_entity_id")))
        source = str(self.helper_values(helper).get("entity_id"))
        current = self.snap.by_entity_id.get(source)
        if (
            saved is None
            or saved.get("hidden_by") != "integration"
            or current is None
            or current.get("hidden_by")
            or not self.wraps(entry_id, current)
        ):
            return
        if not self.overwrite and saved.get("id") in (None, current.get("id")):
            self.differs(source)
            return
        await self.ws_change(
            tr("Entities adjusted"),
            tr("adjust {entity_id}: {names}", entity_id=source, names="hidden_by"),
            "config/entity_registry/update",
            replaces=None,
            entity_id=source,
            # The only reason Home Assistant accepts here.
            hidden_by="user",
        )

    def wraps(self, entry_id: str, switch: dict[str, Any]) -> bool:
        """Tell whether a "switch as x" helper stands in for this switch now."""
        entity_id = switch["entity_id"]
        # The helper names a switch renamed in this run by its ID from before.
        before = self.renamed.get(str(switch.get("id")), (entity_id, ""))[0]
        return any(
            entity.get("config_entry_id") == entry_id
            and ((entity.get("options") or {}).get("switch_as_x") or {}).get(
                "entity_id"
            )
            in (entity_id, before)
            for entity in self.snap.entities
        )

    def differs(self, label: str) -> None:
        """Say that something existing stays although it is not as saved."""
        self.report.info(
            tr(
                '{label} differs from the backup. "Overwrite" '
                "brings the saved version back.",
                label=label,
            )
        )

    def keeps_content(self, entry_id: str, helper: dict[str, Any]) -> bool:
        """Whether an existing helper still has all that was saved of it."""
        stored = helper["options"].get("stored")
        present = self.present_options.get(entry_id)
        if stored is None or present is None:
            return True
        return bool(
            {**self.maps.rewrite(stored), "name": None}
            == {**self.as_planned(helper, present), "name": None}
        )

    def as_planned(
        self, helper: dict[str, Any], present: dict[str, Any]
    ) -> dict[str, Any]:
        """Show stored options as they will be after the renames of a dry run.

        Home Assistant changes the switch in a Switch as X along with its ID.
        """
        if helper["domain"] != "switch_as_x":
            return present
        renames = dict(self.renamed.values())
        rewritten: dict[str, Any] = Maps(entity_ids=renames).rewrite(present)
        return rewritten

    async def complete_options(
        self, helper: dict[str, Any], entry_id: str, label: str
    ) -> None:
        """Set what a new helper only offers after it was created."""
        options = helper["options"]
        if helper["domain"] == "switch_as_x" or not options.get("values"):
            return
        current = (await read_entry_options(self.client, entry_id)).get("values")
        if current is None:
            return
        values = self.maps.rewrite(options["values"])
        if any(current.get(key) != value for key, value in values.items()):
            await self.submit_options(
                entry_id,
                current,
                values,
                tr("Helpers updated"),
                label,
                self.maps.rewrite(options.get("stored")),
            )
        read = await self.fixed_options(helper, entry_id, current)
        self.name_fixed_options(read, label)

    @staticmethod
    def pair_entities(
        present: list[dict[str, Any]], saved: list[dict[str, Any]]
    ) -> list[tuple[dict[str, Any] | None, dict[str, Any]]]:
        """Pair the entities of a helper with the saved ones.

        By the name they were created with where it tells, else by their kind.
        """
        left = list(present)
        pairs: list[tuple[dict[str, Any] | None, dict[str, Any]]] = []
        for record in saved:
            alike = [
                entity
                for entity in left
                if entity_domain(entity["entity_id"])
                == entity_domain(record["entity_id"])
            ]
            named = [
                entity
                for entity in alike
                if entity.get("original_name") == record.get("original_name")
            ]
            current = next(iter(named or alike), None)
            if current is not None:
                left.remove(current)
            pairs.append((current, record))
        return pairs

    async def update_helper_options(
        self, helper: dict[str, Any], entry_id: str, label: str
    ) -> None:
        """Set the options of an existing helper back to the saved ones."""
        options = helper.get("options") or {}
        wanted = options.get("values")
        unreadable = "error" in options or "menu" in options
        current = None
        read: dict[str, Any] = {}
        if wanted is not None:
            read = await read_entry_options(self.client, entry_id)
            current = read.get("values")
            unreadable = current is None
        if unreadable:
            self.report.todo(
                tr(
                    "{label}: the options could not be compared, please "
                    "check yourself.",
                    label=label,
                )
            )
        if current is None or wanted is None:
            return
        stored = self.maps.rewrite(options.get("stored"))
        further = await self.fixed_options(helper, entry_id, current)
        if further and not read.get("more_steps"):
            self.name_fixed_options(further, label)
            further = {}
        # The saved fields as a whole: what is not among them was empty then,
        # and Home Assistant clears an optional field that is left out.
        values = self.maps.rewrite(wanted)
        if values == current and not further:
            return
        failures = len(self.report.errors), len(self.report.manual)
        await self.submit_options(
            entry_id,
            current | further,
            values | {key: stored[key] for key in further if key in stored},
            tr("Helpers updated"),
            label,
            stored,
        )
        if (len(self.report.errors), len(self.report.manual)) == failures:
            self.report.actions |= used_actions(values)

    async def fixed_options(
        self, helper: dict[str, Any], entry_id: str, shown: dict[str, Any]
    ) -> dict[str, Any]:
        """Return what differs from the backup and the first form does not show."""
        options = helper["options"]
        present = await self.client.helper_options(entry_id)
        if not present or not options.get("stored"):
            return {}
        present = self.as_planned(helper, present)
        stored = self.maps.rewrite(options["stored"])
        return {
            key: present.get(key)
            for key in sorted(stored.keys() | present.keys())
            if key not in options["values"]
            and key not in shown
            # A name of its own is what the title was at first.
            and key != "name"
            and stored.get(key) != present.get(key)
        }

    def name_fixed_options(self, fixed: dict[str, Any], label: str) -> None:
        """Name the settings that differ and that cannot be set."""
        if fixed:
            self.report.todo(
                tr(
                    "{label}: {names} differ from the backup and cannot be set "
                    "here, please check.",
                    label=label,
                    names=", ".join(fixed),
                )
            )

    async def run_config_flow(
        self, helper: dict[str, Any], values: dict[str, Any], label: str
    ) -> str | None:
        """Walk a helper's config flow with the saved values."""
        status, result = await self.client.rest(
            "POST",
            "/api/config/config_entries/flow",
            {"handler": helper["domain"], "show_advanced_options": True},
        )
        if status != 200 or not isinstance(result, dict):
            self.report.error(
                tr(
                    "{label}: the flow does not start (HTTP {status}: {result})",
                    label=label,
                    status=status,
                    result=result,
                )
            )
            return None
        flow_id = result.get("flow_id")
        submitted_steps: set[str] = set()
        unknown: list[str] = []
        try:
            for _ in range(8):
                kind = result.get("type")
                if kind == "create_entry":
                    flow_id = None
                    if unknown and "stored" not in helper["options"]:
                        self.report.todo(
                            tr(
                                "{label}: the backup does not say what {names} "
                                "were set to, please check.",
                                label=label,
                                names=", ".join(unknown),
                            )
                        )
                    return str(result["result"]["entry_id"])
                if kind == "abort":
                    flow_id = None
                    self.report.error(
                        tr(
                            "{label}: aborted ({reason})",
                            label=label,
                            reason=result.get("reason"),
                        )
                    )
                    return None
                if kind == "menu":
                    options = result.get("menu_options") or []
                    choices = list(options)
                    if helper.get("helper_type") not in choices:
                        self.report.error(
                            tr(
                                "{label}: type '{helper_type}' is not in the "
                                "menu {choices}",
                                label=label,
                                helper_type=helper.get("helper_type"),
                                choices=choices,
                            )
                        )
                        return None
                    payload: dict[str, Any] = {"next_step_id": helper["helper_type"]}
                elif kind == "form":
                    step = str(result.get("step_id"))
                    if result.get("errors") and step in submitted_steps:
                        self.report.error(
                            tr(
                                "{label}: refused {errors}",
                                label=label,
                                errors=result["errors"],
                            )
                        )
                        return None
                    payload, missing = flow_payload(
                        result.get("data_schema") or [], values, helper["title"]
                    )
                    if missing:
                        self.report.error(
                            tr(
                                "{label}: values are missing for {missing}",
                                label=label,
                                missing=missing,
                            )
                        )
                        return None
                    submitted_steps.add(step)
                    unknown += unsaved_fields(result.get("data_schema") or [], values)
                else:
                    self.report.error(
                        tr("{label}: unexpected answer {kind}", label=label, kind=kind)
                    )
                    return None
                status, result = await self.client.rest(
                    "POST", f"/api/config/config_entries/flow/{flow_id}", payload
                )
                if status != 200 or not isinstance(result, dict):
                    self.report.error(f"{label}: HTTP {status}: {result}")
                    return None
            self.report.error(tr("{label}: the flow does not end", label=label))
            return None
        finally:
            if flow_id:
                await self.client.rest(
                    "DELETE", f"/api/config/config_entries/flow/{flow_id}"
                )

    # -- automations, scripts, scenes --------------------------------------

    async def restore_configs(self) -> None:
        """Create missing scripts, scenes and automations."""
        await self.restore_blueprints()
        self.report.step(tr("Scripts, scenes, automations"))
        configs = sorted(
            self.backup.get("configs", []), key=lambda c: CONFIG_KINDS.index(c["kind"])
        )
        handled: set[tuple[str, str]] = set()
        for record in configs:
            kind, key = record["kind"], record["key"]
            config = record["config"]
            label = f"{kind} '{config.get('alias') or config.get('name') or key}'"
            saved = self.backup_entities.get(record["entity_id"])
            path = config_path(kind, key)
            status, current_cfg = await self.client.rest("GET", path)
            if status not in (200, 404):
                # Unreadable is not the same as missing: never write over it.
                err = f"HTTP {status}: {current_cfg}"
                self.report.error(
                    tr("{label}: cannot be read ({err})", label=label, err=err)
                )
                continue
            exists = status == 200
            new_cfg = self.maps.rewrite_config(
                record["config"], self.place_inputs(kind, record["config"])
            )
            # An automation that was off is first created with this setting. If
            # the restore was interrupted there, the rest is done now.
            waits = {**new_cfg, "initial_state": False}
            disabled = (
                kind == "automation"
                and record.get("enabled") is None
                and (saved or {}).get("disabled_by") is not None
            )
            was_off = record.get("enabled") is False or disabled
            unfinished = was_off and current_cfg == waits != new_cfg
            current = self.snap.find_entity(CONFIG_KIND_PLATFORM[kind], key)
            state = self.snap.states.get((current or {}).get("entity_id", ""), {})
            if exists and (
                current_cfg == new_cfg or not (self.overwrite or unfinished)
            ):
                # Home Assistant loads one that was disabled as if it was new.
                enabled_again = await self.adopt_entity(current, saved, label)
                # What only names an old ID is repaired below.
                repaired = self.dead_ids().rewrite_config(
                    current_cfg, self.place_inputs(kind, current_cfg)
                )
                if enabled_again and kind == "automation" and repaired != current_cfg:
                    # Turning it on or off only lasts once it works.
                    self.enabled_again.add(key)
                else:
                    if (
                        enabled_again
                        and kind == "automation"
                        and record.get("enabled") is None
                    ):
                        self.state_unknown(label)
                    await self.set_state_back(
                        record, current, state, label, written=enabled_again
                    )
                if repaired != new_cfg:
                    self.differs(label)
                else:
                    self.settled.add((kind, key))
                if (
                    kind == "automation"
                    and repaired == current_cfg
                    and state.get("state") == "unavailable"
                ):
                    self.report.todo(
                        tr(
                            "{label} is not working right now. Please reload the "
                            "automations and check whether it is on or off.",
                            label=label,
                        )
                    )
                continue
            handled.add((kind, key))
            text = (
                tr("create {label}", label=label)
                if not exists
                else tr("overwrite {label}", label=label)
                if self.overwrite
                # The user may have set it too: that looks the same.
                else tr(
                    "finish {label}: take out 'initial_state: false', which an "
                    "interrupted restore leaves behind",
                    label=label,
                )
            )
            actions = used_actions(new_cfg)
            if kind == "scene":
                actions |= {
                    tr("{entity_domain} (scene)", entity_domain=entity_domain(entity))
                    for entity in new_cfg.get("entities") or {}
                }
            written = tr("Automations/scripts/scenes written")
            self.report.action(written, text)
            if exists:
                self.report.replaces(current_cfg)
            if (
                kind == "automation"
                and record.get("enabled") is None
                and state.get("state") not in ("on", "off")
                and not (saved or current or {}).get("disabled_by")
            ):
                self.state_unknown(label)
            # One that this restore began to create is finished, unless the user
            # has turned it on since.
            begun = disabled and unfinished and state.get("state") != "on"
            if self.dry_run:
                if exists:
                    await self.adopt_entity(current, saved, label, created=begun)
                    await self.set_state_back(
                        record, current, state, label, written=True
                    )
                self.planned.add(record["entity_id"])
                self.report.actions |= actions
                if not exists:
                    await self.adopt_entity(None, saved, label)
                    if was_off and not disabled:
                        await self.turn(record["entity_id"], label, on=False)
                continue
            first = waits if was_off and not exists else new_cfg
            status, body = await self.client.rest("POST", path, first)
            if status != 200:
                self.report.undo(written)
                self.report.error(f"{label}: HTTP {status}: {body}")
                continue
            self.report.actions |= actions
            found = await self.wait_for_entity(
                CONFIG_KIND_PLATFORM[kind], unique_id=key
            )
            entity = found[0] if found else None
            if entity is None:
                self.report.undo(written)
                self.report.error(
                    tr(
                        "{label} was written, but Home Assistant does not load it. "
                        "Does configuration.yaml include {kind}s.yaml?",
                        label=label,
                        kind=kind,
                    )
                )
            await self.adopt_entity(entity, saved, label, created=not exists or begun)
            enabled = record.get("enabled")
            if exists:
                await self.set_state_back(record, entity, state, label, written=True)
            if entity and not exists and was_off and not disabled:
                await self.turn(entity["entity_id"], label, on=False)
            elif entity and not exists and enabled:
                await self.keep_state(entity["entity_id"], label, on=True)
            if first is not new_cfg:
                status, body = await self.client.rest("POST", path, new_cfg)
                if status != 200:
                    self.report.error(f"{label}: HTTP {status}: {body}")
                    continue
            if entity and "initial_state" in new_cfg:
                # Without "Overwrite" the choice made since an interruption counts.
                keep = enabled is None or (exists and not self.overwrite)
                if keep and state.get("state") in ("on", "off"):
                    enabled = state["state"] == "on"
                await self.outlast_reload(entity["entity_id"], key, label, enabled)

        self.settled |= handled
        await self.repair_references(handled)
        await self.restore_dashboards()
        await self.name_moved_ids()

    async def set_state_back(
        self,
        record: dict[str, Any],
        current: dict[str, Any] | None,
        state: dict[str, Any],
        label: str,
        *,
        written: bool = False,
    ) -> None:
        """Turn an existing automation on or off as in the backup.

        ``written`` tells that this run has replaced its content or enabled its
        entity again. If it did not work before, Home Assistant would go back to the
        last state it knows.
        """
        enabled, present = record.get("enabled"), state.get("state")
        if (
            current is None
            or enabled is None
            or (present not in ("on", "off") and not written)
            or enabled is {"on": True, "off": False}.get(str(present))
        ):
            return
        if self.overwrite or (written and present not in ("on", "off")):
            if (
                self.dry_run
                or not written
                or await self.reload(str(record["key"]), label)
            ):
                await self.turn(current["entity_id"], label, on=enabled)
        elif enabled:
            self.report.info(
                tr("{label} is off, in the backup it was on.", label=label)
            )
        else:
            self.report.info(
                tr("{label} is on, in the backup it was off.", label=label)
            )

    async def turn(self, entity_id: str, label: str, *, on: bool) -> None:
        """Turn an automation on or off."""
        await self.ws_change(
            tr("Automations turned on") if on else tr("Automations turned off"),
            tr("turn on {label}, as in the backup", label=label)
            if on
            else tr("turn off {label}, as in the backup", label=label),
            "call_service",
            domain="automation",
            service="turn_on" if on else "turn_off",
            target={"entity_id": entity_id},
        )

    async def outlast_reload(
        self, entity_id: str, key: str, label: str, enabled: bool | None
    ) -> None:
        """Set the state of an automation that has an ``initial_state``.

        With each change Home Assistant loads it again in the background and then
        turns it on or off as written there, whatever it was before.
        """
        if enabled is not None and await self.reload(key, label):
            await self.keep_state(entity_id, label, on=enabled)

    async def reload(self, key: str, label: str) -> bool:
        """Load an automation again; return whether that worked."""
        try:
            # Returns when the reload that the change started is over as well.
            await self.client.ws(
                "call_service",
                domain="automation",
                service="reload",
                service_data={"id": key},
            )
        except HAError as err:
            self.report.error(
                tr("{label}: could not be loaded again ({err})", label=label, err=err)
            )
            return False
        return True

    async def keep_state(self, entity_id: str, label: str, *, on: bool) -> None:
        """Make sure that an automation just written is on or off.

        Home Assistant remembers for a while that one of this name was off.
        """
        try:
            await self.client.ws(
                "call_service",
                domain="automation",
                service="turn_on" if on else "turn_off",
                target={"entity_id": entity_id},
            )
        except HAError as err:
            self.report.error(
                tr("{label}: could not be turned on ({err})", label=label, err=err)
                if on
                else tr(
                    "{label}: could not be turned off ({err})", label=label, err=err
                )
            )

    async def restore_dashboards(self) -> None:
        """Create missing dashboards and point existing ones to the new IDs."""
        saved = unique_dashboards(self.backup.get("dashboards", []))
        if not saved and not self.needs_repair:
            return
        self.report.step("Dashboards")
        try:
            listed = await self.client.ws("lovelace/dashboards/list")
        except HAError as err:
            if saved or "unknown_command" not in str(err):
                self.report.error(tr("Dashboards cannot be read: {err}", err=err))
            return
        existing = {d["url_path"]: d for d in listed}
        done: set[str | None] = set()
        for dash in saved:
            url = dash.get("url_path")
            if url is None and OVERVIEW in existing:
                url = OVERVIEW
            elif url == OVERVIEW and OVERVIEW not in existing:
                # Home Assistant shows a generated one until this one is saved.
                url = None
            done.add(url)
            title = dash.get("title") or url or tr("Overview")
            label = f"Dashboard '{title}'"
            if dash.get("mode") == "yaml":
                self.report.todo(
                    tr("{label} is YAML, please copy it by hand.", label=label)
                )
                continue
            if existing.get(url, {}).get("mode") == "yaml":
                self.report.todo(
                    tr(
                        "{label} is in YAML now and is not changed. The backup has "
                        "a version of it that was made in Home Assistant.",
                        label=label,
                    )
                )
                continue
            wanted = self.maps.rewrite(dash["config"], dashboard=True)
            current: Any = None
            if url is not None and url not in existing:
                create: dict[str, Any] = {
                    "url_path": url,
                    "title": title,
                    "show_in_sidebar": dash.get("show_in_sidebar", True),
                    "require_admin": dash.get("require_admin", False),
                    "mode": "storage",
                }
                if dash.get("icon"):
                    create["icon"] = dash["icon"]
                if "-" not in url:
                    # Older ones, or from YAML, have an address of one word.
                    create["allow_single_word"] = True
                result = await self.ws_change(
                    tr("Dashboards created"),
                    tr("create {label}", label=label),
                    "lovelace/dashboards/create",
                    **create,
                )
                if result is None and not self.dry_run:
                    continue
            else:
                try:
                    current = await self.client.ws("lovelace/config", url_path=url)
                except HAError as err:
                    if "config_not_found" not in str(err):
                        # Unreadable is not the same as empty: never write over it.
                        self.report.error(
                            tr("{label}: cannot be read ({err})", label=label, err=err)
                        )
                        continue
                    current = None
                if self.overwrite and dash.get("url_path") in existing:
                    await self.update_dashboard(dash, existing[url], label)
            if current == wanted:
                self.settled.add(("dashboard", url))
                continue
            target = wanted
            text = tr("write {label}", label=label)
            if current is not None and not self.overwrite:
                target = self.repair("dashboard", label, current)
                if target != wanted:
                    self.differs(label)
                else:
                    self.settled.add(("dashboard", url))
                if target == current:
                    continue
                text = tr("repair references in {label}", label=label)
            elif current is not None:
                text = tr("overwrite {label}", label=label)
            if target is wanted:
                self.settled.add(("dashboard", url))
                self.report.actions |= {
                    f"{label}: {line}"
                    for line in used_actions(wanted) | embedded_pages(wanted)
                }
            await self.ws_change(
                tr("Dashboards written"),
                text,
                "lovelace/config/save",
                replaces=current,
                url_path=url,
                config=target,
            )
        await self.repair_dashboards(existing, done)

    async def update_dashboard(
        self, saved: dict[str, Any], current: dict[str, Any], label: str
    ) -> None:
        """Set title, icon and who sees a dashboard back to the backup."""
        changes = {
            key: saved[key]
            for key in DASHBOARD_FIELDS
            if key in saved
            and saved[key] != current.get(key, key == "show_in_sidebar" or None)
            # Not set at all is the same as "no" for the restriction.
            and (saved[key] or current.get(key))
        }
        if changes:
            await self.ws_change(
                tr("Dashboards written"),
                tr("{label}: set {names}", label=label, names=", ".join(changes)),
                "lovelace/dashboards/update",
                replaces={key: current.get(key) for key in changes},
                dashboard_id=current["id"],
                **changes,
            )

    async def repair_dashboards(
        self, existing: dict[str | None, dict[str, Any]], done: set[str | None]
    ) -> None:
        """Point the dashboards that are not in the backup to the new IDs."""
        if not self.needs_repair:
            return
        others = dict(existing)
        if OVERVIEW not in existing:
            others[None] = {}
        for url, dash in others.items():
            if url in done or dash.get("mode") == "yaml":
                continue
            label = f"Dashboard '{dash.get('title') or url or tr('Overview')}'"
            if self.left_alone(f"dashboards {url or OVERVIEW}", label):
                continue
            try:
                current = await self.client.ws("lovelace/config", url_path=url)
            except HAError as err:
                if "config_not_found" not in str(err):
                    self.report.todo(
                        tr("{label}: cannot be read ({err})", label=label, err=err)
                    )
                continue
            fixed = self.repair("dashboard", label, current)
            if fixed != current:
                await self.ws_change(
                    tr("Dashboards written"),
                    tr("repair references in {label}", label=label),
                    "lovelace/config/save",
                    replaces=current,
                    url_path=url,
                    config=fixed,
                )

    async def repair_references(self, skip: set[tuple[str, str]]) -> None:
        """Point existing automations, scripts and scenes to the new IDs.

        After a gateway was added again its devices and entities get new
        registry IDs; device triggers, conditions and actions still hold the
        old ones. The same goes for areas, floors and labels that are created
        again. Only IDs that no longer exist are replaced.
        """
        if self.kept_ids:
            self.report.todo(
                tr(
                    "{kept_ids} devices or entities of the backup still "
                    "exist under their old internal ID. Automations and "
                    "dashboards keep pointing there.",
                    kept_ids=self.kept_ids,
                )
            )
        if not self.needs_repair:
            return
        for kind in CONFIG_KINDS:
            platform = CONFIG_KIND_PLATFORM[kind]
            for reg in self.snap.entities:
                key = reg["unique_id"]
                if (
                    reg["platform"] != platform
                    or entity_domain(reg["entity_id"]) != kind
                    or (kind, key) in skip
                ):
                    continue
                if self.left_alone(f"configs {kind}|{key}", reg["entity_id"]):
                    continue
                path = config_path(kind, key)
                status, current = await self.client.rest("GET", path)
                if status != 200 or not isinstance(current, dict):
                    await self.name_dead_ids(kind, reg["entity_id"])
                    continue
                name = current.get("alias") or current.get("name") or key
                fixed = self.repair(kind, f"{kind} '{name}'", current)
                if fixed == current:
                    continue
                self.report.action(
                    tr("References repaired"),
                    tr(
                        "{kind} '{name}': replace old device and entity IDs",
                        kind=kind,
                        name=name,
                    ),
                )
                self.report.replaces(current)
                entity_id, label = reg["entity_id"], f"{kind} '{name}'"
                enabled = {"on": True, "off": False}.get(
                    str(self.snap.states.get(entity_id, {}).get("state"))
                )
                # It did not work with the old ID. Once it does, Home Assistant
                # may turn it on: it forgets the last state after a week.
                unknown = (
                    kind == "automation"
                    and enabled is None
                    and (not reg.get("disabled_by") or key in self.enabled_again)
                )
                if self.dry_run:
                    if unknown:
                        await self.set_unknown_state(key, entity_id, label)
                    continue
                status, body = await self.client.rest("POST", path, fixed)
                if status != 200:
                    self.report.undo(tr("References repaired"))
                    self.report.error(f"{label}: HTTP {status}: {body}")
                elif unknown:
                    await self.set_unknown_state(key, entity_id, label)
                elif "initial_state" in fixed:
                    await self.outlast_reload(entity_id, key, label, enabled)

    async def set_unknown_state(self, key: str, entity_id: str, label: str) -> None:
        """Turn a repaired automation on or off as in the backup, or say it."""
        enabled = next(
            (
                record.get("enabled")
                for record in self.backup.get("configs", [])
                if (record["kind"], record["key"]) == ("automation", key)
            ),
            None,
        )
        if enabled is None:
            self.state_unknown(label)
        elif self.dry_run or await self.reload(key, label):
            await self.turn(entity_id, label, on=enabled)

    def state_unknown(self, label: str) -> None:
        """Say that nobody knows whether an automation was on."""
        self.report.todo(
            tr(
                "{label}: it is not known whether it was on. Please check after "
                "the restore whether it is on or off.",
                label=label,
            )
        )

    async def name_moved_ids(self) -> None:
        """Name what still uses an entity ID that now stands for something else.

        Entities get back the ID from the backup. What was changed or made since
        then and is not overwritten can mean the ID from right before.
        """
        moved = {old: new for old, new in self.moved.values() if old != new}
        if not moved:
            return
        async for label, content in self._not_settled():
            names = [
                tr("{old} → {new}, {old} is another entity then", old=old, new=new)
                if old in self.snap.by_entity_id
                else f"{old} → {new}"
                for old, new in sorted(moved.items())
                if old in referenced_tokens(content)[0]
            ]
            if names:
                self.report.todo(
                    tr(
                        "{label} names entities whose ID changes with the restore. "
                        "Please check it: {names}",
                        label=label,
                        names="; ".join(names),
                    )
                )

    async def _not_settled(self) -> AsyncIterator[tuple[str, Any]]:
        """Yield everything that is not as in the backup, with its label.

        What cannot be read is left out: that was reported before, or it is a scene
        from YAML, of which nothing tells what is in it.
        """
        for kind in CONFIG_KINDS:
            for reg in list(self.snap.entities):
                entity_id, key = reg["entity_id"], reg["unique_id"]
                if (
                    reg["platform"] != CONFIG_KIND_PLATFORM[kind]
                    or entity_domain(entity_id) != kind
                    or (kind, key) in self.settled
                ):
                    continue
                status, config = await self.client.rest("GET", config_path(kind, key))
                if status != 200 or not isinstance(config, dict):
                    # In a dry run Home Assistant still knows it as before.
                    names = self.renamed.get(str(reg.get("id")), (entity_id, ""))
                    try:
                        answer = await self.client.ws(
                            f"{kind}/config", entity_id=names[0]
                        )
                    except HAError:
                        continue
                    config = answer["config"]
                inputs = self.place_inputs(kind, config)
                yield entity_id, self.dead_ids().rewrite_config(config, inputs)
        try:
            listed = await self.client.ws("lovelace/dashboards/list")
        except HAError:
            return
        titles = {dash["url_path"]: dash.get("title") for dash in listed}
        if OVERVIEW not in titles:
            titles[None] = None
        for url, title in titles.items():
            if ("dashboard", url) in self.settled:
                continue
            try:
                config = await self.client.ws("lovelace/config", url_path=url)
            except HAError:
                continue
            label = f"Dashboard '{title or url or tr('Overview')}'"
            yield label, self.dead_ids().rewrite(config, dashboard=True)

    async def name_dead_ids(self, kind: str, entity_id: str) -> None:
        """Name the old IDs in what Home Assistant only reads from YAML."""
        try:
            answer = await self.client.ws(f"{kind}/config", entity_id=entity_id)
        except HAError:
            # Not loaded, or a scene: nothing tells what is in it.
            return
        config = answer["config"]
        maps = self.dead_ids()
        maps.rewrite_config(config, self.place_inputs(kind, config))
        if maps.used:
            self.report.todo(
                tr(
                    "{entity_id} is in a YAML file and still names what is gone. "
                    "Please replace it there: {names}",
                    entity_id=entity_id,
                    names=", ".join(
                        self.replaced[old]
                        if old not in maps.hex_ids
                        else f"{old} → {maps.hex_ids[old]}"
                        for old in sorted(maps.used)
                    ),
                )
            )

    async def restore_blueprints(self) -> None:
        """Put back blueprints that are missing in the target."""
        saved = self.backup.get("blueprints", [])
        if not saved:
            return
        self.report.step("Blueprints")
        available: dict[str, dict[str, Any]] = {}
        for blueprint in saved:
            domain, path = blueprint["domain"], blueprint["path"]
            label = f"Blueprint {domain}/{path}"
            config_dir = getattr(self.args, "config_dir", None)
            if (
                not valid_blueprint_path(domain, path)
                if config_dir is None
                else blueprint_file(config_dir, domain, path) is None
            ):
                self.refuse(
                    tr("{label} skipped: the path leaves the folder.", label=label)
                )
                continue
            if domain not in available:
                try:
                    available[domain] = await self.client.ws(
                        "blueprint/list", domain=domain
                    )
                except HAError:
                    # Home Assistant itself refuses to write over one that is there.
                    available[domain] = {}
            entry = available[domain].get(path)
            if entry and "error" not in entry:
                if self.overwrite:
                    await self.update_blueprint(blueprint)
                continue
            if entry and not self.overwrite:
                self.report.todo(
                    tr(
                        "{label} exists, but Home Assistant cannot read it. "
                        '"Overwrite" brings the saved version back.',
                        label=label,
                    )
                )
                continue
            content = blueprint.get("content")
            if not content:
                # Never fetched from here: the address comes from the file, and
                # what it delivers would not have been part of the check.
                source = blueprint.get("source_url")
                self.report.todo(
                    tr(
                        "{label} is missing and its content is not in the "
                        "backup. Import it by hand, otherwise automations "
                        "that use it stay empty.",
                        label=label,
                    )
                    + (
                        tr(" Source according to the backup: {source}", source=source)
                        if source
                        else ""
                    )
                )
                continue
            payload: dict[str, Any] = {"domain": domain, "path": path, "yaml": content}
            if entry:
                payload["allow_override"] = True
                if config_dir is not None:
                    self.report.replaces(read_blueprint(config_dir, domain, path))
            if blueprint.get("source_url"):
                payload["source_url"] = blueprint["source_url"]
            await self.save_blueprint(
                tr("Blueprints created"),
                tr("create {label}", label=label),
                label,
                payload,
            )

    def blueprint_actions(self, text: str) -> set[str]:
        """Return what a blueprint runs, parsed where a YAML loader is at hand."""
        load = getattr(self.args, "load_yaml", None)
        if load is not None:
            return used_actions(load(text))
        return yaml_actions(text) | {
            tr("blueprint only searched roughly, please have a look")
        }

    def blueprint_tags(self, text: str) -> set[str]:
        """Return the tags of a blueprint that Home Assistant would follow."""
        load = getattr(self.args, "load_yaml", None)
        if load is not None:
            return unread_tags(load(text))
        return set(UNREAD_TAG_RE.findall(text))

    async def save_blueprint(
        self, kind: str, text: str, label: str, payload: dict[str, Any]
    ) -> None:
        """Write one blueprint and note what it will run."""
        load = getattr(self.args, "load_yaml", None)
        if load is not None and load(payload["yaml"]) is None:
            # Home Assistant might still read it, and follow what is in there.
            self.refuse(
                tr(
                    "{label} skipped: its content could not be checked. Please "
                    "have a look and create it by hand.",
                    label=label,
                )
            )
            return
        if tags := self.blueprint_tags(payload["yaml"]):
            self.refuse(
                tr(
                    "{label} skipped: it reads more files, secrets or "
                    "environment variables with {names}. Please have a look "
                    "and create it by hand.",
                    label=label,
                    names=", ".join(sorted(tags)),
                )
            )
            return
        failures = len(self.report.errors)
        await self.ws_change(kind, text, "blueprint/save", **payload)
        if len(self.report.errors) == failures:
            self.report.actions |= {label, *self.blueprint_actions(payload["yaml"])}

    async def update_blueprint(self, blueprint: dict[str, Any]) -> None:
        """Set an existing blueprint back to the saved content if it differs."""
        domain, path = blueprint["domain"], blueprint["path"]
        label = f"Blueprint {domain}/{path}"
        config_dir = getattr(self.args, "config_dir", None)
        current = read_blueprint(config_dir, domain, path) if config_dir else None
        content = blueprint.get("content")
        load = getattr(self.args, "load_blueprint", None)
        if current is not None and content and same_yaml(current, content, load):
            return
        # A copy from the source address is not what was in the folder.
        if current is None or not content or blueprint.get("origin") != "config_dir":
            self.report.todo(
                tr(
                    "{label} exists but could not be compared with the "
                    "backup. Please check yourself.",
                    label=label,
                )
            )
            return
        payload: dict[str, Any] = {
            "domain": domain,
            "path": path,
            "yaml": content,
            "allow_override": True,
        }
        if blueprint.get("source_url"):
            payload["source_url"] = blueprint["source_url"]
        self.report.replaces(current)
        await self.save_blueprint(
            tr("Blueprints overwritten"),
            tr("overwrite {label} (comments in the YAML get lost)", label=label),
            label,
            payload,
        )

    # -- run ---------------------------------------------------------------

    async def run(self) -> int:
        """Run all restore steps."""
        if self.report.dry_run:
            say(tr("Dry run: nothing is changed."))
        say(
            tr(
                "Backup of {created_at} (HA {ha_version}), target HA {ha_version_2}",
                created_at=when_text(self.backup.get("created_at")),
                ha_version=self.backup.get("ha_version") or tr("unknown"),
                ha_version_2=self.client.ha_version,
            )
        )
        for line in self.backup.get("warnings", []):
            self.report.info(tr("Note from the backup: {line}", line=line))
        await self.refresh()
        await self.restore_structure()
        try:
            await self.restore_integration()
            await self.refresh()
            await self.restore_storage_helpers()
            await self.restore_entry_helpers()
            await self.refresh()
            await self.restore_area_sensors()
            await self.restore_configs()
        finally:
            # Also if it stops halfway: the next run finds nothing left to set.
            await self.load_gateways()
        self.report.summary()
        return 1 if self.report.errors else 0


def valid_storage_helper(record: dict[str, Any]) -> bool:
    """Whether a saved input_* or similar helper is one the backup writes.

    Domain and fields can come from a file and end up in a WebSocket message:
    the domain names the command, and "type", which no such helper has, would
    replace it.
    """
    return record["domain"] in STORAGE_HELPER_DOMAINS and "type" not in record["item"]


# --------------------------------------------------------------------------
# Compare
# --------------------------------------------------------------------------

ENTITY_COMPARE_FIELDS = (
    "entity_id",
    "name",
    "icon",
    "area",
    "labels",
    "aliases",
    "device_class",
    "hidden_by",
    "disabled_by",
    "options",
    "categories",
)
DEVICE_COMPARE_FIELDS = ("name_by_user", "area", "labels", "disabled_by")
GATEWAY_COMPARE_FIELDS = (
    "title",
    "host",
    "port",
    "options",
    "travel_times",
    "pref_disable_new_entities",
    "pref_disable_polling",
)


def blueprint_name(blueprint: dict[str, Any]) -> str:
    """Name a blueprint by the folder and file it is in."""
    return f"{blueprint['domain']}/{blueprint['path']}"


class Comparison:
    """Differences between a backup and the current state, by section."""

    def __init__(
        self,
        old: dict[str, Any],
        new: dict[str, Any],
        load_blueprint: Callable[[str], Any] | None = None,
    ) -> None:
        """Compare two backups; old is the file, new the live state."""
        self.old, self.new = (
            {**side, "dashboards": unique_dashboards(side["dashboards"])}
            if "dashboards" in side
            else side
            for side in (old, new)
        )
        self._load_blueprint = load_blueprint
        self.sections: dict[str, list[str]] = {}
        self.maps = Maps()
        owners = device_owners(new)
        present_keys: dict[str, set[str]] = {}
        for device in new.get("devices", []):
            if (owner := owners.get(device["id"])) is not None:
                present_keys.setdefault(owner, set()).update(device["keys"])
        self._match = GatewayMatch(old, new.get("gateways", []), present_keys)
        self._old_area = {a["area_id"]: a["name"] for a in old.get("areas", [])}
        self._new_area = {a["area_id"]: a["name"] for a in new.get("areas", [])}
        self._old_label = {lb["label_id"]: lb["name"] for lb in old.get("labels", [])}
        self._new_label = {lb["label_id"]: lb["name"] for lb in new.get("labels", [])}
        self._old_category, self._new_category = (
            {
                item["category_id"]: item["name"]
                for items in (side.get("categories") or {}).values()
                for item in items
            }
            for side in (old, new)
        )

    def add(self, section: str, line: str) -> None:
        """Record one difference."""
        self.sections.setdefault(section, []).append(line)

    def _view(
        self, record: dict[str, Any], fields: Iterable[str], *, old: bool
    ) -> dict[str, Any]:
        """Turn a record into comparable values (names instead of IDs)."""
        areas = self._old_area if old else self._new_area
        labels = self._old_label if old else self._new_label
        view: dict[str, Any] = {}
        for name in fields:
            if name == "area":
                view[name] = areas.get(record.get("area_id") or "", None)
            elif name == "labels":
                view[name] = sorted(
                    labels.get(x, x) for x in record.get("labels") or []
                )
            elif name == "categories":
                names = self._old_category if old else self._new_category
                view[name] = {
                    scope: names.get(category, category)
                    for scope, category in (record.get(name) or {}).items()
                }
            elif name == "floor_id":
                view[name] = next(
                    (
                        floor["name"]
                        for floor in (self.old if old else self.new).get("floors", [])
                        if floor["floor_id"] == record.get("floor_id")
                    ),
                    None,
                )
            elif name == "aliases":
                view[name] = sorted(record.get("aliases") or [], key=str)
            elif name == "options":
                view[name] = {
                    key: value
                    for key, value in (record.get("options") or {}).items()
                    if key not in OWNED_OPTION_DOMAINS
                    and not key.endswith(OWNED_OPTION_SUFFIX)
                }
            else:
                view[name] = record.get(name)
        return view

    def _diff_records(
        self,
        section: str,
        label: str,
        old: dict[str, Any],
        new: dict[str, Any],
        fields: Iterable[str],
    ) -> None:
        """Record which fields of one item changed."""
        before = self._view(old, fields, old=True)
        after = self._view(new, fields, old=False)
        changed = [name for name in before if before[name] != after[name]]
        if not changed:
            return
        parts = []
        for name in changed:
            if name in ("options", "travel_times"):
                parts.append(name)
            else:
                parts.append(f"{name} {before[name]!r} -> {after[name]!r}")
        self.add(section, f"~ {label}: {'; '.join(parts)}")

    def _diff_named(
        self,
        section: str,
        key: str,
        id_key: str,
        mapping: dict[str, str],
        fields: Iterable[str],
        scope: str | None = None,
    ) -> None:
        """Compare floors, areas, labels or the categories of a scope by name."""
        before, after = (
            {
                item["name"]: item
                for item in (
                    side.get(key, [])
                    if scope is None
                    else (side.get(key) or {}).get(scope, [])
                )
            }
            for side in (self.old, self.new)
        )
        for name in sorted(after.keys() - before.keys()):
            self.add(section, f"+ {name}")
        for name in sorted(before.keys() - after.keys()):
            self.add(section, f"- {name}")
        for name in sorted(before.keys() & after.keys()):
            old, new = before[name], after[name]
            if id_key in old and id_key in new and old[id_key] != new[id_key]:
                mapping[old[id_key]] = new[id_key]
            known = [field for field in fields if field in old]
            self._diff_records(section, name, old, new, known)

    def run(self) -> Comparison:
        """Compare all sections."""
        self._diff_named(
            tr("Floors"),
            "floors",
            "floor_id",
            self.maps.floors,
            ("level", "icon", "aliases"),
        )
        self._diff_named(
            tr("Areas"),
            "areas",
            "area_id",
            self.maps.areas,
            ("floor_id", "icon", "picture", "aliases", "labels"),
        )
        self._diff_named(
            "Labels",
            "labels",
            "label_id",
            self.maps.labels,
            ("icon", "color", "description"),
        )
        for scope in self.old.get("categories") or {}:
            self._diff_named(
                tr("Categories"),
                "categories",
                "category_id",
                self.maps.categories,
                ("icon",),
                scope,
            )
        self._diff_gateways()
        self._diff_devices()
        self._diff_entities()
        kept = {h.get("entry_id") for h in self.old.get("entry_helpers", [])} & {
            h["entry_id"] for h in self.new.get("entry_helpers", [])
        }
        entities = [
            {
                (h["domain"], entity_id)
                for h in side.get("entry_helpers", [])
                if h.get("entry_id") not in kept
                for entity_id in h["entity_ids"]
            }
            for side in (self.old, self.new)
        ]

        def helper_name(helper: dict[str, Any]) -> str:
            """Name a restored one by its entity: titles can be the same."""
            if helper.get("entry_id") in kept:
                return str(helper["entry_id"])
            domain = helper["domain"]
            known = [
                entity_id
                for entity_id in sorted(helper["entity_ids"])
                if (domain, entity_id) in entities[0] & entities[1]
            ]
            return f"{domain}|{known[0] if known else helper['title']}"

        self._diff_keyed(
            tr("Helpers"),
            "entry_helpers",
            helper_name,
            lambda h: h.get("options", {}).get("values"),
            lambda h: f"{h['title']} ({h['domain']})",
            self._same_helper,
        )
        items = [
            {
                (h["domain"], h["item"].get("id"))
                for h in side.get("storage_helpers", [])
            }
            for side in (self.old, self.new)
        ]
        self._diff_keyed(
            tr("Helpers (input_*)"),
            "storage_helpers",
            lambda h: (
                f"{h['domain']}|{h['item']['id']}"
                if (h["domain"], h["item"].get("id")) in items[0] & items[1]
                else h["entity_id"]
            ),
            # The ID can change with a restore, see restore_storage_helpers.
            lambda h: {k: v for k, v in h["item"].items() if k != "id"},
            lambda h: h["entity_id"],
            own_key=lambda h: (h["domain"], str(h["item"].get("id"))),
        )
        self._diff_keyed(
            tr("Automations, scripts, scenes"),
            "configs",
            lambda c: f"{c['kind']}|{c['key']}",
            lambda c: c["config"],
            lambda c: c["entity_id"],
            self._same_config,
            lambda c: (c["kind"], c["key"]),
        )
        self._diff_keyed(
            "Blueprints",
            "blueprints",
            blueprint_name,
            blueprint_name,
            blueprint_name,
            self._same_blueprint,
        )
        self._diff_keyed(
            "Dashboards",
            "dashboards",
            lambda d: d.get("url_path") or OVERVIEW,
            lambda d: d["config"],
            lambda d: d.get("title") or d.get("url_path") or tr("Overview"),
            self._same_dashboard,
        )
        return self

    def _diff_gateways(self) -> None:
        new = {g.get("entry_id") or "": g for g in self.new.get("gateways", [])}
        for saved in self.old.get("gateways", []):
            match = new.get(self._match.pairs.get(saved.get("entry_id") or "", "-"))
            if match is not None and saved.get("prefix") != match.get("prefix"):
                self.add(
                    "Gateways",
                    tr(
                        "~ Gateway replaced: {prefix} -> {prefix_2}",
                        prefix=_short_id(saved.get("prefix")),
                        prefix_2=_short_id(match.get("prefix")),
                    ),
                )
            if match is None:
                self.add("Gateways", f"- {saved['title']}")
                continue
            # Options come as the form values; compare only those. A title
            # made from the gateway ID only counts when the user chose one.
            before = {
                **saved,
                "title": custom_title(saved),
                "options": (saved.get("options") or {}).get("values"),
            }
            after = {
                **match,
                "title": custom_title(match),
                "options": (match.get("options") or {}).get("values"),
            }
            fields = [
                name
                for name in GATEWAY_COMPARE_FIELDS
                # A backup from before it was saved says nothing about it.
                if name in saved
            ]
            self._diff_records("Gateways", saved["title"], before, after, fields)

    def _diff_devices(self) -> None:
        owners = device_owners(self.new)
        entries = [g.get("entry_id") or "" for g in self.new.get("gateways", [])]
        new_by_key = {
            (entry_id, key): device
            for device in self.new.get("devices", [])
            for entry_id in (
                [owners[device["id"]]] if device["id"] in owners else entries
            )
            for key in device["keys"]
        }
        seen: set[str] = set()
        for saved in self.old.get("devices", []):
            label = device_title(saved, self._old_area)
            owner = self._match.owners.get(saved["id"])
            match = next(
                (
                    new_by_key[entry_id, key]
                    for entry_id in self._match.candidates(owner, saved["keys"])
                    for key in saved["keys"]
                    if (entry_id, key) in new_by_key
                ),
                None,
            )
            if match is None:
                self.add(tr("Devices"), f"- {label}")
                continue
            seen.add(match["id"])
            if match["id"] != saved["id"]:
                self.maps.hex_ids[saved["id"]] = match["id"]
            self._diff_records(
                tr("Devices"), label, saved, match, DEVICE_COMPARE_FIELDS
            )
        for device in self.new.get("devices", []):
            if device["id"] not in seen:
                self.add(
                    tr("Devices"),
                    f"+ {device_title(device, self._new_area)}",
                )

    def _diff_entities(self) -> None:
        def own_id(entity: dict[str, Any]) -> str:
            domain = entity_domain(entity["entity_id"])
            return f"{domain}|{entity.get('platform')}|{entity.get('unique_id')}"

        # Helpers and automations: by their own ID as long as they are the same
        # ones, so that another entity ID is a change and not a loss.
        known = [
            {own_id(e) for e in side.get("entities", []) if e.get("unique_id")}
            for side in (self.old, self.new)
        ]

        def name_of(entity: dict[str, Any]) -> str:
            unique = own_id(entity)
            return unique if unique in known[0] & known[1] else entity["entity_id"]

        new: dict[tuple[str, str], dict[str, Any]] = {}
        for entity in self.new.get("entities", []):
            entry_id = entity.get("config_entry_id") if "key" in entity else None
            new[entity.get("key") or name_of(entity), entry_id or ""] = entity
        old: dict[tuple[str, str], dict[str, Any]] = {}
        for entity in self.old.get("entities", []):
            key = entity.get("key")
            if key is None:
                old[name_of(entity), ""] = entity
                continue
            owner = entity.get("config_entry_id")
            targets = self._match.candidates(owner, [key], entity.get("device_id"))
            found = next((e for e in targets if (key, e) in new), owner or "")
            old[key, found] = entity

        def unread(entity: dict[str, Any], side: dict[str, Any]) -> bool:
            domain = entity_domain(entity["entity_id"])
            return self._unread(side, domain, entity.get("unique_id"))

        for name in sorted(old.keys() - new.keys()):
            if not unread(old[name], self.new):
                self.add(tr("Entities"), f"- {old[name]['entity_id']}")
        for name in sorted(new.keys() - old.keys()):
            if not unread(new[name], self.old):
                self.add(tr("Entities"), f"+ {new[name]['entity_id']}")
        for name in sorted(old.keys() & new.keys()):
            before, after = old[name], new[name]
            if before.get("id") and after.get("id") and before["id"] != after["id"]:
                self.maps.hex_ids[before["id"]] = after["id"]
            if before["entity_id"] != after["entity_id"]:
                self.maps.entity_ids[before["entity_id"]] = after["entity_id"]
            self._diff_records(
                tr("Entities"),
                before["entity_id"],
                before,
                after,
                # Older backups say nothing about categories. Who has hidden an
                # entity makes no difference.
                [
                    name
                    for name in ENTITY_COMPARE_FIELDS
                    if (name != "categories" or name in before)
                    and not (
                        name == "hidden_by" and before.get(name) and after.get(name)
                    )
                ],
            )

    @staticmethod
    def _unread(side: dict[str, Any], domain: str, key: Any) -> bool:
        """Whether an item is not in a backup because it could not be read."""
        unread = side.get("unread", [])
        return domain in unread or f"{domain}|{key}" in unread

    def _diff_keyed(
        self,
        section: str,
        list_key: str,
        key: Callable[[dict[str, Any]], str],
        value: Callable[[dict[str, Any]], Any],
        label: Callable[[dict[str, Any]], str],
        same: Callable[[dict[str, Any], dict[str, Any]], bool] | None = None,
        own_key: Callable[[dict[str, Any]], tuple[str, str]] | None = None,
    ) -> None:
        """Compare a list of items by key; old values see the new IDs.

        ``same`` compares two items in another way than by their values.
        ``own_key`` tells under which domain and key one can be unread.
        """
        if list_key not in self.old:
            # Older backups did not hold this section yet.
            return

        def by_key(items: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
            found: dict[str, dict[str, Any]] = {}
            for item in items:
                # Two helpers of a kind may have the same title: count both.
                name, number = key(item), 1
                while (numbered := f"{name}#{number}") in found:
                    number += 1
                found[numbered] = item
            return found

        old = by_key(self.old.get(list_key, []))
        new = by_key(self.new.get(list_key, []))
        for name in sorted(old.keys() - new.keys()):
            if own_key is None or not self._unread(self.new, *own_key(old[name])):
                self.add(section, f"- {label(old[name])}")
        for name in sorted(new.keys() - old.keys()):
            if own_key is None or not self._unread(self.old, *own_key(new[name])):
                self.add(section, f"+ {label(new[name])}")
        for name in sorted(old.keys() & new.keys()):
            if same is not None:
                equal = same(old[name], new[name])
            else:
                equal = self._same_value(value(old[name]), value(new[name]))
            if not equal:
                self.add(section, f"~ {label(new[name])}")

    def _same_value(self, old: Any, new: Any, *, dashboard: bool = False) -> bool:
        """Whether nothing changed, or only the IDs that others have now."""
        return bool(old == new or self.maps.rewrite(old, dashboard=dashboard) == new)

    def _same_dashboard(self, old: dict[str, Any], new: dict[str, Any]) -> bool:
        if not self._same_value(old["config"], new["config"], dashboard=True):
            return False
        if old.get("url_path") is None or new.get("url_path") is None:
            # The overview without a name has nothing but its content.
            return True
        return all(old[key] == new.get(key) for key in DASHBOARD_FIELDS if key in old)

    def _same_helper(self, old: dict[str, Any], new: dict[str, Any]) -> bool:
        before, after = old.get("options", {}), new.get("options", {})
        if old["title"] != new["title"] or not self._same_value(
            before.get("values"), after.get("values")
        ):
            return False
        stored = before.get("stored") or {}
        present = after.get("stored") or {}
        if not stored or not present:
            return True
        return all(
            self._same_value(stored.get(key), present.get(key))
            for key in (stored.keys() | present.keys()) - {"name"}
        )

    def _same_config(self, old: dict[str, Any], new: dict[str, Any]) -> bool:
        states = {old.get("enabled"), new.get("enabled")}
        # Unknown in older backups, and for what is not an automation.
        if None not in states and len(states) > 1:
            return False
        before, after = old["config"], new["config"]
        return bool(
            before == after
            or self.maps.rewrite_config(before, self._place_inputs(old)) == after
        )

    def _place_inputs(self, record: dict[str, Any]) -> dict[str, str]:
        """Return which inputs of its blueprint take an area or the like."""
        if self._load_blueprint is None or not blueprint_values(record["config"]):
            return {}
        name = f"{record['kind']}/{record['config']['use_blueprint'].get('path')}"
        inputs: dict[str, str] = {}
        texts = [
            blueprint["content"]
            for side in (self.old, self.new)
            for blueprint in side.get("blueprints", [])
            if blueprint_name(blueprint) == name and blueprint.get("content")
        ]
        for text in texts:
            inputs |= place_inputs(self._load_blueprint(text))
        return inputs

    def _same_blueprint(self, old: dict[str, Any], new: dict[str, Any]) -> bool:
        before, after = old.get("content"), new.get("content")
        if before is None or after is None or old.get("origin") != new.get("origin"):
            # Not comparable: a file copy against a download, or no content.
            return True
        return same_yaml(before, after, self._load_blueprint)


async def compare_backup(
    client: InternalClient, saved: dict[str, Any], args: argparse.Namespace
) -> Comparison | None:
    """Compare a loaded backup with the current state of Home Assistant."""
    say(
        tr(
            "Backup of {created_at} (HA {ha_version}) against now (HA {ha_version_2})",
            created_at=when_text(saved.get("created_at")),
            ha_version=saved.get("ha_version") or tr("unknown"),
            ha_version_2=client.ha_version,
        )
    )
    args.integration = saved["integration"]
    args.everything = bool(saved.get("everything"))
    args.skip = saved.get("skipped") or []
    args.keep_dashboards = {
        d.get("url_path") or OVERVIEW for d in saved.get("dashboards", [])
    }
    args.keep = {
        "entry_helpers": {h.get("entry_id") for h in saved.get("entry_helpers", [])},
        "storage_helpers": {
            (h["domain"], h["item"].get("id")) for h in saved.get("storage_helpers", [])
        },
        "configs": {(c["kind"], c["key"]) for c in saved.get("configs", [])},
        "blueprints": {(b["domain"], b["path"]) for b in saved.get("blueprints", [])},
    }
    args.match_prefixes = {
        g["prefix"] for g in saved.get("gateways", []) if g.get("prefix")
    }
    current = await build_backup(client, args, verbose=False)
    if current is None:
        return None
    if "unread" not in saved:
        text = tr(
            "Note: this backup was made by an older version, which saved less. "
            "What is shown as new can have been there before."
        )
        say(f"{WARN}{text}")
    for line in current["warnings"]:
        if line not in saved.get("warnings", []):
            say(WARN + tr("Note: {line}", line=line))
    return Comparison(saved, current, getattr(args, "load_blueprint", None)).run()
