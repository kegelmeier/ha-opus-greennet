"""Save Home Assistant before a restore changes it, to take that back.

The state before is a normal backup of everything, because a restore also repairs
automations that do not belong to the integration yet. Afterwards it is noted what
the restore has changed. Most of the rest is dropped; what only serves to find out
which device or area is meant takes the present values when it is undone, so that an
undo leaves alone what the user edits later. If the restore stops halfway, the whole
backup stays, and everything counts as changed.

An undo never deletes: what the restore has created is named instead.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator, Mapping
from typing import Any

from .gateway_engine import as_object
from .ha_engine import (
    OVERVIEW,
    PLACE_FIELDS,
    PLACE_LISTS,
    SAFETY,
    TIMES_BEFORE,
    blueprint_name,
    custom_title,
    device_owners,
    unread_before,
)
from .texts import tr

KEY = SAFETY

type Item = dict[str, Any]

# How to tell the items of each list apart, and what to call them.
ITEMS: dict[str, tuple[Callable[[Item], Any], Callable[[Item], Any]]] = {
    "floors": (lambda i: i["floor_id"], lambda i: i["name"]),
    "areas": (lambda i: i["area_id"], lambda i: i["name"]),
    "labels": (lambda i: i["label_id"], lambda i: i["name"]),
    "entry_helpers": (
        lambda i: i.get("entry_id") or f"{i['domain']}|{i['title']}",
        lambda i: i["title"],
    ),
    "storage_helpers": (
        lambda i: f"{i['domain']}|{i['item']['id']}",
        lambda i: i["item"].get("name") or i["entity_id"],
    ),
    "configs": (
        lambda i: f"{i['kind']}|{i['key']}",
        lambda i: i["config"].get("alias") or i["config"].get("name") or i["entity_id"],
    ),
    "blueprints": (blueprint_name, lambda i: f"Blueprint {blueprint_name(i)}"),
    "dashboards": (
        lambda i: i.get("url_path") or OVERVIEW,
        lambda i: i.get("title") or i.get("url_path") or OVERVIEW,
    ),
}
# What a restore only changes and never creates.
KEPT: dict[str, Callable[[Item], Any]] = {
    "gateways": lambda i: i.get("entry_id"),
    "devices": lambda i: i["id"],
    "entities": lambda i: i.get("id") or i["entity_id"],
}
# Lists that only hold what an undo is to write. The others also serve to find out
# which device or area is meant, so they stay complete.
NARROWED = (
    "entry_helpers",
    "storage_helpers",
    "configs",
    "blueprints",
    "dashboards",
)


def _by_key(backup: Mapping[str, Any], name: str) -> dict[str, Item]:
    key_of = KEPT[name] if name in KEPT else ITEMS[name][0]
    return {f"{name} {key_of(item)}": item for item in backup.get(name) or []}


def _categories(backup: Mapping[str, Any]) -> dict[str, dict[str, Item]]:
    """Return the categories of each scope by key."""
    return {
        scope: {f"categories {scope}|{item['category_id']}": item for item in items}
        for scope, items in as_object(backup.get("categories")).items()
    }


def _all(backup: Mapping[str, Any]) -> dict[str, Item]:
    """Return everything a restore can change, by key."""
    found: dict[str, Item] = {}
    for name in (*ITEMS, *KEPT):
        found |= _by_key(backup, name)
    for items in _categories(backup).values():
        found |= items
    return found


def _names(backup: Mapping[str, Any]) -> Iterator[tuple[str, str]]:
    """Yield key and name of everything that a restore can create."""
    for name, (_, label_of) in ITEMS.items():
        for key, item in _by_key(backup, name).items():
            yield key, str(label_of(item))
    for items in _categories(backup).values():
        for key, item in items.items():
            yield key, str(item["name"])


def _entity_ids(item: Item) -> set[str]:
    """Return the entities of a helper or an automation."""
    return {*item.get("entity_ids", ()), *filter(None, [item.get("entity_id")])}


_unread = unread_before
# The fields that name an area, a floor or a label: those the engine maps to new
# IDs, and those of the registries.
KINDS = {"area_id": "areas", "floor_id": "floors", "label_id": "labels"}
PLACES = (
    {key: (KINDS[kind],) for key, kind in (PLACE_FIELDS | PLACE_LISTS).items()}
    | {"area": ("areas",), "labels": ("labels",), "categories": ("categories",)}
    # What an input of a blueprint takes is only known from the blueprint.
    | {"use_blueprint": tuple(KINDS.values())}
)


def _texts(node: Any) -> Iterator[str]:
    """Yield all texts that a value holds."""
    if isinstance(node, str):
        yield node
    elif isinstance(node, dict | list):
        for value in node.values() if isinstance(node, dict) else node:
            yield from _texts(value)


def _references(
    node: Any, found: dict[str, set[str]] | None = None
) -> dict[str, set[str]]:
    """Return the areas, floors, labels and categories that items name."""
    found = {} if found is None else found
    if isinstance(node, list):
        for value in node:
            _references(value, found)
    elif isinstance(node, dict):
        for key, value in node.items():
            for kind in PLACES.get(key, ()):
                found.setdefault(kind, set()).update(_texts(value))
            if key == "areas_options" and isinstance(value, dict):
                found.setdefault("areas", set()).update(value)
            _references(value, found)
    return found


def _options_differ(then: Item, now: Item) -> bool | None:
    """Tell whether the options of an entry have changed, None if it is not known."""
    old, new = as_object(then.get("options")), as_object(now.get("options"))
    if "error" in new and "error" not in old:
        # The form did not open. What is stored was read without it.
        if "stored" in old and "stored" in new:
            return bool(old["stored"] != new["stored"])
        return None
    return bool(old != new)


def _differs(key: str, then: Item, now: Item | None) -> bool:
    """Tell whether an item has changed; one that is gone has."""
    if now is None or not key.startswith(("gateways ", "entry_helpers ")):
        return now != then
    # The address is only shown, and missing if the gateway did not tell it.
    skip = {"options", *(f for f in ("host", "port") if f not in now)}
    return _options_differ(then, now) is not False or any(
        then.get(field) != now.get(field) for field in (then.keys() | now.keys()) - skip
    )


def _strings(safety: Mapping[str, Any], key: str) -> set[str]:
    found = safety.get(key)
    return (
        {v for v in found if isinstance(v, str)} if isinstance(found, list) else set()
    )


def mark(
    before: dict[str, Any], source: str, failed: Iterable[str] = ()
) -> dict[str, Any]:
    """Return a fresh backup as the state before restoring ``source``.

    ``failed`` names what is there but could not be read.
    """
    present = sorted(key for key, _ in _names(before))
    safety = {"source": source, "present": present, "unread": sorted(failed)}
    return {**before, KEY: safety}


def leave_out(
    saved: dict[str, Any], failed: Iterable[str]
) -> tuple[dict[str, Any], list[str]]:
    """Take out of a restore what it could overwrite without a way back.

    That is what could not be read right before. Returns the rest and the names.
    """
    failed = set(failed)
    kept = dict(saved)
    names = []
    for name in ("storage_helpers", "configs", "dashboards", "blueprints"):
        if name not in saved:
            continue
        items = _by_key(saved, name)
        kept[name] = [item for key, item in items.items() if not _unread(key, failed)]
        label_of = ITEMS[name][1]
        names += [str(label_of(i)) for key, i in items.items() if _unread(key, failed)]
    return kept, names


def _times(gateway: Item | None) -> dict[str, Any]:
    return as_object(as_object(gateway).get("travel_times"))


def _changed_times(then: Item, now: Item | None) -> dict[str, Any]:
    """Return the travel times that the restore has changed, as they were before.

    A channel that had none gets None. All others are left to the user.
    """
    if now is None:
        return {}
    before, after = _times(then), _times(now)
    changed: dict[str, Any] = {}
    for blind in sorted(before.keys() | after.keys()):
        old, new = before.get(blind, {}), after.get(blind, {})
        for channel in sorted(old.keys() | new.keys()):
            if old.get(channel) != new.get(channel):
                changed.setdefault(blind, {})[channel] = old.get(channel)
    return changed


def unanswered(before: Mapping[str, Any], after: Mapping[str, Any]) -> list[str]:
    """Name what did not tell its options after the restore, but did before.

    Whether the restore has changed them is not known then.
    """
    now = _all(after)
    names = []
    for name in ("gateways", "entry_helpers"):
        for key, item in _by_key(before, name).items():
            if key in now and _options_differ(item, now[key]) is None:
                names.append(str(item["title"]))
    return names


def narrow(before: dict[str, Any], after: Mapping[str, Any]) -> dict[str, Any]:
    """Keep only what the restore has changed, and note what it has created."""
    then, now = _all(before), _all(after)
    changed = {key for key, item in then.items() if _differs(key, item, now.get(key))}
    kept = {**before, "everything": False}
    entities = _by_key(before, "entities")
    moved = {item["entity_id"] for key, item in entities.items() if key in changed}
    needed: set[str] = set()
    for name in NARROWED:
        # One whose entity was changed is needed to find that entity again.
        kept[name] = [
            item
            for key, item in _by_key(before, name).items()
            if key in changed or _entity_ids(item) & moved
        ]
        needed.update(*map(_entity_ids, kept[name]))
    # Which gateway a device belongs to is only known from its entities.
    owned = device_owners(before)
    kept["entities"] = []
    for key, entity in entities.items():
        device_id = entity.get("device_id")
        if owner := "key" in entity and device_id in owned:
            del owned[device_id]
        if owner or key in changed or entity["entity_id"] in needed:
            kept["entities"].append(entity)
    safety = before[KEY]
    unread = set(safety["unread"])
    created = {
        key for key, _ in _names(after) if key not in then and not _unread(key, unread)
    }
    kept["gateways"] = [
        {field: value for field, value in item.items() if field != "travel_times"}
        | {TIMES_BEFORE: _changed_times(item, now.get(key))}
        for key, item in _by_key(before, "gateways").items()
    ]
    kept[KEY] = {**safety, "changed": sorted(changed), "created": sorted(created)}
    return kept


def is_whole(backup: Mapping[str, Any]) -> bool:
    """Tell whether the restore stopped before it was known what it changed."""
    safety = as_object(backup.get(KEY))
    return not all(isinstance(safety.get(k), list) for k in ("changed", "created"))


def _unchanged(key: str, item: Item, now: Mapping[str, Item]) -> Item | None:
    """Return the present item, so that nothing is written to it."""
    if (present := now.get(key)) is None:
        return None
    # It is only there because its entity was changed: that is looked up by the
    # ID from before.
    name = key.partition(" ")[0]
    ids = ("entity_id", "entity_ids") if name in NARROWED else ()
    return present | {field: item[field] for field in ids if field in item}


def prepare(backup: dict[str, Any], now: Mapping[str, Any]) -> dict[str, Any]:
    """Return a backup that only differs from now in what the restore has changed.

    What the user has deleted since comes back only if something changed needs it.
    """
    if is_whole(backup):
        return backup
    changed = _strings(backup[KEY], "changed")
    present = _all(now)
    ready = dict(backup)
    written: list[Item] = []

    def fill(items: dict[str, Item], needed: Callable[[Item], bool]) -> list[Item]:
        found = []
        for key, item in items.items():
            if key in changed:
                written.append(item)
                found.append(item)
            elif (same := _unchanged(key, item, present)) is not None:
                found.append(same)
            elif needed(item):
                written.append(item)
                found.append(item)
        return found

    for name in NARROWED:
        ready[name] = fill(_by_key(backup, name), lambda _: False)
    wanted = {entity_id for item in written for entity_id in _entity_ids(item)}
    # After the gateway was added again they have other IDs, but the same keys.
    device_keys = {key for device in now["devices"] for key in device["keys"]}
    entity_keys = {entity["key"] for entity in now["entities"] if "key" in entity}
    ready["entities"] = fill(
        _by_key(backup, "entities"),
        lambda i: i["entity_id"] in wanted or i.get("key") in entity_keys,
    )
    ready["devices"] = fill(
        _by_key(backup, "devices"), lambda i: not device_keys.isdisjoint(i["keys"])
    )

    def named(name: str, field: str) -> Callable[[Item], bool]:
        used = _references(written).get(name, set())
        return lambda item: item[field] in used

    # Areas first: one that comes back can need a floor.
    for name, field in (
        ("areas", "area_id"),
        ("floors", "floor_id"),
        ("labels", "label_id"),
    ):
        ready[name] = fill(_by_key(backup, name), named(name, field))
    ready["categories"] = {
        scope: fill(items, named("categories", "category_id"))
        for scope, items in _categories(backup).items()
    }
    ready["gateways"] = fill(_by_key(backup, "gateways"), lambda _: True)
    return ready


def by_hand(backup: Mapping[str, Any], now: Mapping[str, Any]) -> list[str]:
    """Name what the restore has changed and an undo cannot set back."""
    safety = as_object(backup.get(KEY))
    changed = None if is_whole(backup) else _strings(safety, "changed")
    present = _all(now)
    lines = []
    for name in KEPT:
        for key, item in _by_key(backup, name).items():
            if (current := present.get(key)) is None or (
                changed is not None and key not in changed
            ):
                continue
            if name == "gateways":
                title = item.get("title")
                if title != current.get("title") and custom_title(item) is None:
                    lines.append(
                        tr(
                            "The gateway was called '{title}' before. Please rename "
                            "it by hand.",
                            title=title,
                        )
                    )
                continue
            label = str(
                item.get("entity_id") or item.get("name_by_user") or item.get("name")
            )
            # Home Assistant only lets the user switch off or hide as "user".
            if item.get("disabled_by") == "integration" and not current.get(
                "disabled_by"
            ):
                lines.append(
                    tr(
                        "{name} was switched off before. Please do it by hand.",
                        name=label,
                    )
                )
            if item.get("hidden_by") == "integration" and not current.get("hidden_by"):
                lines.append(
                    tr("{name} was hidden before. Please do it by hand.", name=label)
                )
    return lines


def options_lost(before: Mapping[str, Any], saved: Mapping[str, Any]) -> list[str]:
    """Name helpers and gateways of ``saved`` whose options could not be read.

    A gateway that was added again has another ID and often another title than in
    the backup, so every gateway counts; a helper also by its title.
    """
    helpers = saved.get("entry_helpers") or []
    ids = {helper.get("entry_id") for helper in helpers}
    titles = {(helper["domain"], helper["title"]) for helper in helpers}
    lines = []
    for name in ("gateways", "entry_helpers"):
        for item in before.get(name) or []:
            if name == "entry_helpers" and not (
                item["entry_id"] in ids or (item["domain"], item["title"]) in titles
            ):
                continue
            options = as_object(item.get("options"))
            if str(options.get("error", "")).startswith("HTTP"):
                lines.append(
                    tr(
                        "The options of '{title}' could not be read before. An undo "
                        "does not set them back.",
                        title=item["title"],
                    )
                )
    return lines


def stays(backup: Mapping[str, Any], now: Mapping[str, Any]) -> list[str]:
    """Name what was created since and is still there: an undo does not delete it."""
    safety = as_object(backup.get(KEY))
    if is_whole(backup):
        known, failed = _strings(safety, "present"), _strings(safety, "unread")
        names = [
            name
            for key, name in _names(now)
            if key not in known and not _unread(key, failed)
        ]
    else:
        created = _strings(safety, "created")
        names = [name for key, name in _names(now) if key in created]
    return sorted(names, key=str.casefold)
