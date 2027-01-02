"""Restore: the devices and entities of the integration."""

from __future__ import annotations

from typing import Any

from ..texts import tr
from .common import (
    CONFIRMED_OPTIONS,
    KEEP,
    SAFETY,
    TIMES_BEFORE,
    area_names,
    custom_title,
    device_entry_ids,
    device_keys,
    device_title,
    entity_key,
    flag_change,
    flow_payload,
)
from .read import (
    GatewayMatch,
    discovered_gateways,
    extended_entities,
    gateway_prefixes,
    open_options_flow,
    read_entry_options,
    read_gateway_address,
    select_gateways,
    travel_times,
)
from .restore_structure import StructureRestore


class IntegrationRestore(StructureRestore):
    """Restore of the devices and entities of the integration."""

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
