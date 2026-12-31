"""Restore: what every part of it needs."""

from __future__ import annotations

import argparse
import asyncio
from typing import TYPE_CHECKING, Any

from ..texts import tr
from . import common
from .backup import read_blueprint
from .common import (
    KEEP,
    OWNED_OPTION_DOMAINS,
    OWNED_OPTION_SUFFIX,
    PLACE_KEYS,
    STORAGE_HELPER_DOMAINS,
    HAError,
    Maps,
    Report,
    blueprint_values,
    flag_change,
    place_inputs,
)
from .read import Snapshot, extended_entities, read_snapshot, unread_before

if TYPE_CHECKING:
    from ..client import InternalClient


class RestoreBase:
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
        deadline = asyncio.get_running_loop().time() + common.REGISTRY_WAIT_SECONDS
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

    def differs(self, label: str) -> None:
        """Say that something existing stays although it is not as saved."""
        self.report.info(
            tr(
                '{label} differs from the backup. "Overwrite" '
                "brings the saved version back.",
                label=label,
            )
        )


def valid_storage_helper(record: dict[str, Any]) -> bool:
    """Whether a saved input_* or similar helper is one the backup writes.

    Domain and fields can come from a file and end up in a WebSocket message:
    the domain names the command, and "type", which no such helper has, would
    replace it.
    """
    return record["domain"] in STORAGE_HELPER_DOMAINS and "type" not in record["item"]
