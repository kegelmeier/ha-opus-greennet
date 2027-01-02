"""Comparing a backup with what Home Assistant holds now."""

from __future__ import annotations

import argparse
from collections import Counter
from collections.abc import Callable, Iterable
from typing import TYPE_CHECKING, Any

from ..texts import WARN, tr, when_text
from .backup import build_backup, same_yaml
from .common import (
    DASHBOARD_FIELDS,
    OVERVIEW,
    OWNED_OPTION_DOMAINS,
    OWNED_OPTION_SUFFIX,
    Maps,
    _short_id,
    blueprint_values,
    custom_title,
    device_title,
    entity_domain,
    place_inputs,
    say,
)
from .read import GatewayMatch, device_owners, unique_dashboards

if TYPE_CHECKING:
    from ..client import InternalClient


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
        # What each side could not read, by whether it is the new one.
        self._not_read = tuple(frozenset(side.get("unread", [])) for side in (old, new))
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

    def _unread(self, side: dict[str, Any], domain: str, key: Any) -> bool:
        """Whether an item is not in a backup because it could not be read."""
        unread = self._not_read[side is self.new]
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
            number: Counter[str] = Counter()
            for item in items:
                # Two helpers of a kind may have the same title: count both.
                number[name := key(item)] += 1
                found[f"{name}#{number[name]}"] = item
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
