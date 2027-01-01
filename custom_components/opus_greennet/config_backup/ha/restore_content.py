"""Restore: automations, scripts, scenes, blueprints and dashboards."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from typing import Any

from ..texts import tr
from .backup import (
    UNREAD_TAG_RE,
    blueprint_file,
    embedded_pages,
    read_blueprint,
    running_parts,
    same_yaml,
    used_actions,
    valid_blueprint_path,
    web_addresses,
    yaml_actions,
)
from .common import (
    CONFIG_KIND_PLATFORM,
    CONFIG_KINDS,
    DASHBOARD_FIELDS,
    OVERVIEW,
    HAError,
    config_path,
    entity_domain,
    referenced_tokens,
)
from .read import unique_dashboards
from .restore_helpers import HelperRestore


class ContentRestore(HelperRestore):
    """Restore of automations, scripts, scenes, blueprints and dashboards."""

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
            actions = used_actions(new_cfg) | {
                f"{label}: {line}" for line in web_addresses(running_parts(new_cfg))
            }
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

    def blueprint_actions(self, text: str, label: str) -> set[str]:
        """Return what a blueprint runs, parsed where a YAML loader is at hand."""
        load = getattr(self.args, "load_yaml", None)
        if load is not None:
            config = load(text)
            return used_actions(config) | {
                f"{label}: {line}" for line in web_addresses(running_parts(config))
            }
        return yaml_actions(text) | {
            tr("blueprint only searched roughly, please have a look")
        }

    def blueprint_tags(self, text: str) -> set[str]:
        """Return the tags of a blueprint that Home Assistant would follow."""
        find: Callable[[str], set[str]] | None = getattr(self.args, "yaml_tags", None)
        if find is not None:
            return find(text)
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
            self.report.actions |= {
                label,
                *self.blueprint_actions(payload["yaml"], label),
            }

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
