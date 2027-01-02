"""Restore: floors, labels, categories and areas."""

from __future__ import annotations

from collections.abc import Callable
from functools import partial
from typing import Any

from homeassistant.util import slugify

from ..texts import tr
from .backup import picture_lines
from .common import category_payload, plain_name
from .restore_base import RestoreBase


class StructureRestore(RestoreBase):
    """Restore of floors, labels, categories and areas."""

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
            if self.dry_run or isinstance(result, dict):
                self._note_picture(payload, item["name"])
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
        if len(self.report.errors) != failures:
            return False
        self._note_picture(changes, str(wanted["name"]))
        return True

    def _note_picture(self, values: dict[str, Any], name: str) -> None:
        """Note for the check where the picture of an area is loaded from."""
        self.report.actions |= {
            f"'{name}': {line}" for line in picture_lines(values.get("picture"))
        }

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
