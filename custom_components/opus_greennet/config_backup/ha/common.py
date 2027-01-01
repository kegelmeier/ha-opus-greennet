"""What saving, comparing and restoring share: constants, names and small helpers."""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable, Iterable
from contextvars import ContextVar
from dataclasses import dataclass, field
from hashlib import sha256
from typing import Any
from urllib.parse import quote

from ..texts import BAD, GOOD, WARN, tr

_LOGGER = logging.getLogger(__name__)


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


def one_line(text: str) -> str:
    """Return a text without line breaks: a name from a file can hold many."""
    return " ".join(text.splitlines())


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


GATEWAY_ID_RE = re.compile(r"[0-9A-F]{8}", re.IGNORECASE)


def gateway_ids(backup: dict[str, Any]) -> set[str]:
    """Return the IDs of the saved gateways, to keep them off the page.

    Only what has the form of one: any other text from a file would be hidden as
    well, such as the name of an action.
    """
    found = set()
    for gateway in backup.get("gateways") or []:
        for part in GENERATED_TITLE_RE.findall(str(gateway.get("title"))):
            if len(part) > 4:
                found.add(part)
        if isinstance(prefix := gateway.get("prefix"), str) and GATEWAY_ID_RE.fullmatch(
            prefix
        ):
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


def blueprint_inputs(blueprint: Any) -> list[tuple[str, dict[str, Any]]]:
    """Return the inputs of a parsed blueprint and its sections, by name."""

    def named(group: Any) -> list[tuple[str, dict[str, Any]]]:
        pairs = group.items() if isinstance(group, dict) else ()
        return [(str(name), item) for name, item in pairs if isinstance(item, dict)]

    head = blueprint.get("blueprint") if isinstance(blueprint, dict) else None
    inputs = named(head.get("input") if isinstance(head, dict) else None)
    # A section has inputs of its own, but no further sections.
    return inputs + [pair for _, item in inputs for pair in named(item.get("input"))]


def place_inputs(blueprint: Any) -> dict[str, str]:
    """Return the inputs of a parsed blueprint that take areas, floors or labels."""
    found: dict[str, str] = {}
    for name, item in blueprint_inputs(blueprint):
        selector = item.get("selector")
        if isinstance(selector, dict):
            for kind in PLACE_KEYS:
                if kind.removesuffix("_id") in selector:
                    found[name] = kind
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
        say(f"  {one_line(text)}")
        self.counts[kind] = self.counts.get(kind, 0) + 1
        self.steps.append(f"{kind}: {text}")

    def undo(self, kind: str) -> None:
        """Take back a change that was recorded and then failed."""
        self.counts[kind] -= 1
        if not self.counts[kind]:
            del self.counts[kind]

    def info(self, text: str) -> None:
        """Print a note."""
        say(f"  {one_line(text)}")

    def todo(self, text: str) -> None:
        """Record something the user has to do by hand."""
        say(f"  {WARN}{one_line(text)}")
        self.manual.append(text)

    def error(self, text: str) -> None:
        """Record a failure."""
        say(f"  {BAD}{one_line(text)}")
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
