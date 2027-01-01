"""Reading Home Assistant: its registries, the gateways and what belongs to them."""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from ..texts import tr
from .common import (
    CATEGORY_SCOPES,
    GATEWAY_PLACEHOLDER,
    OPTIONS_MENU_STEP,
    OVERVIEW,
    TRAVEL_SECONDS,
    HAError,
    device_entry_ids,
    find_gateway_prefix,
    flow_values,
    referenced_tokens,
)

if TYPE_CHECKING:
    from ..client import InternalClient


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
    # The whole key, or what is in front of a separator. Looked up, as both the keys
    # and what failed can be many.
    what = failed if isinstance(failed, (set, frozenset)) else set(failed)
    return bool(what) and (
        key in what
        or any(key[:end] in what for end, sign in enumerate(key) if sign in "| /")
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
