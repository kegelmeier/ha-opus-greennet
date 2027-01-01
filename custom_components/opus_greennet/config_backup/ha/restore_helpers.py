"""Restore: helpers kept in storage and helpers with a config entry."""

from __future__ import annotations

from typing import Any

from ..texts import tr
from .backup import options_unknown, used_actions, web_addresses
from .common import (
    HAError,
    Maps,
    entity_domain,
    flow_payload,
    referenced_tokens,
    unsaved_fields,
)
from .read import read_entry_options
from .restore_integration import IntegrationRestore


class HelperRestore(IntegrationRestore):
    """Restore of the helpers."""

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
            self.note_actions(values, label)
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
        self.note_actions(values, label)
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

    def note_actions(self, values: dict[str, Any], label: str) -> None:
        """Note for the check what a helper runs and loads."""
        self.report.actions |= used_actions(values) | {
            f"{label}: {line}" for line in web_addresses(values, templates=True)
        }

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
        values |= {key: stored[key] for key in further if key in stored}
        await self.submit_options(
            entry_id,
            current | further,
            values,
            tr("Helpers updated"),
            label,
            stored,
        )
        if (len(self.report.errors), len(self.report.manual)) == failures:
            self.note_actions(values, label)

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
