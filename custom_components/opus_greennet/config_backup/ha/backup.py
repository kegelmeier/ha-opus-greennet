"""Building the backup of what Home Assistant keeps around the integration."""

from __future__ import annotations

import argparse
import html
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import TYPE_CHECKING, Any

from ..texts import tr
from .common import (
    ACTION_KEYS,
    BLUEPRINT_DOMAINS,
    CONFIG_KIND_PLATFORM,
    CONFIG_KINDS,
    FORMAT_NAME,
    FORMAT_VERSION,
    HELPER_TYPE_KEYS,
    STORAGE_HELPER_DOMAINS,
    HAError,
    blueprint_inputs,
    blueprint_values,
    config_path,
    device_entry_ids,
    device_keys,
    entity_domain,
    entity_key,
    named_places,
    place_inputs,
    referenced_tokens,
    say,
)
from .read import (
    Snapshot,
    backup_dashboards,
    extended_entities,
    gateway_prefixes,
    gateway_record,
    read_entry_options,
    read_snapshot,
    select_gateways,
)

if TYPE_CHECKING:
    from ..client import InternalClient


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


# An address in the text of a card: written out, without "http:" or without both.
# A browser takes a backslash for a slash and leaves out tabs and line breaks. "www."
# is a link also right after a sign that makes the text bold or a table. What a
# template fills in belongs to the address.
BREAKS = r"[\t\r\n]*"
TEXT_ADDRESS_RE = re.compile(
    rf"""(?:(?<![a-z0-9]){BREAKS.join("http")}{BREAKS}(?:s{BREAKS})?:{BREAKS}"""
    rf"""|(?<![^\x00-\x20\s"'(<>=*_~|\[])(?:[/\\]{BREAKS}[/\\]|www\.))"""
    r"""(?:\{\{[^{}]{0,300}\}\}|\{%[^{}]{0,300}%\}|[^\s<>"'`()\[\]|])+""",
    re.IGNORECASE,
)


# A text that Home Assistant only puts together when it is used.
TEMPLATE_RE = re.compile(r"\{[{%#]")


def text_addresses(text: str) -> set[str]:
    """Return the web addresses in the text of a card: links and pictures.

    What a template puts together only when the card is shown is not found.
    """
    return {
        re.sub(r"[\t\r\n]", "", address).rstrip(".,;:!?*_~\\")
        for address in TEXT_ADDRESS_RE.findall(html.unescape(text))
    }


# What a picture or a style sheet is fetched from, once a dashboard is opened.
PICTURE_KEY_RE = re.compile(r"image|picture|background", re.IGNORECASE)
STYLE_URL_RE = re.compile(
    r"(?:url|image(?:-set)?)\([^)]*\)|@import[^;]*", re.IGNORECASE
)


def picture_addresses(value: Any, picture: bool = False) -> set[str]:
    """Return the web addresses a setting loads a picture or a style from.

    With ``picture`` the setting is for pictures, also for one per state.
    """
    if isinstance(value, dict):
        value = [*value.values()] if picture else []
    if isinstance(value, list):
        return {page for item in value for page in picture_addresses(item, picture)}
    if not isinstance(value, str):
        return set()
    texts = [value] if picture else STYLE_URL_RE.findall(value)
    return {address for text in texts for address in text_addresses(text)}


def picture_lines(value: Any) -> set[str]:
    """Return the lines of the check for what a picture is loaded from."""
    return {
        tr("loads a picture or style from {url}", url=url)
        for url in picture_addresses(value, True)
    }


URL_KEY_RE = re.compile(r"url|image|picture", re.IGNORECASE)


def web_addresses(config: Any, *, templates: bool = False) -> set[str]:
    """Return the lines for the web addresses in what is not a dashboard.

    With ``templates`` also for an address that is only known later.
    """
    found: set[str] = set()
    seen: set[int] = set()
    left: list[tuple[str, Any]] = [("", config)]
    while left:
        key, item = left.pop()
        if isinstance(item, str):
            addresses = {
                address
                for address in text_addresses(item)
                # Within a text two slashes are mostly a division.
                if address[0] not in "/\\" or item.lstrip()[:1] == address[0]
            }
            found |= {tr("uses the web address {url}", url=url) for url in addresses}
            if (
                templates
                and URL_KEY_RE.search(key)
                and TEMPLATE_RE.search(item)
                and not re.match(r"\s*https?://", item, re.IGNORECASE)
            ):
                found.add(tr("uses an address that is only known when it runs"))
        elif isinstance(item, (dict, list)) and id(item) not in seen:
            seen.add(id(item))
            left.extend(
                ((str(name), part) for name, part in item.items())
                if isinstance(item, dict)
                else ((key, part) for part in item)
            )
    return found


def running_parts(config: Any) -> Any:
    """Return an automation, a script or a blueprint without what only describes it."""
    if not isinstance(config, dict):
        return config
    parts = {key: value for key, value in config.items() if key != "description"}
    if "blueprint" in parts:
        parts["blueprint"] = [
            item.get("default") for _, item in blueprint_inputs(config)
        ]
    return parts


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
    found |= {
        tr("loads a picture or style from {url}", url=url)
        for key, value in config.items()
        for url in picture_addresses(value, bool(PICTURE_KEY_RE.search(str(key))))
    }
    kind = config.get("type")
    if kind == "iframe":
        found.add(tr("shows the web page {url}", url=config.get("url")))
    elif kind == "weblink":
        found.add(tr("opens the web page {url}", url=config.get("url")))
    elif kind == "markdown" and isinstance(config.get("content"), str):
        found |= {
            tr("has the web address {url} in a text", url=url)
            for url in text_addresses(config["content"])
        }
        if TEMPLATE_RE.search(config["content"]):
            found.add(
                tr(
                    "has a text that is only put together when it is shown and can "
                    "load pictures from addresses not listed here"
                )
            )
    elif isinstance(kind, str) and kind.startswith("custom:"):
        found.add(tr("uses the add-on {name}, which may run code", name=kind))
    if config.get("action") == "url" and config.get("url_path"):
        found.add(tr("opens the web page {url}", url=config.get("url_path")))
    return found


# All that a step which fires an event can hold.
EVENT_STEP_KEYS = frozenset(
    {
        "event",
        "event_data",
        "event_data_template",
        "alias",
        "note",
        "metadata",
        "enabled",
        "continue_on_error",
    }
)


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
        elif key in (*ACTION_KEYS, "scene") and not isinstance(
            value, (str, list, dict, type(None))
        ):
            found.add(tr("an action from an input (!input)"))
        elif key == "scene" and isinstance(value, str):
            found.add("scene.turn_on")
        elif key == "use_blueprint" and isinstance(value, dict):
            found.add(f"Blueprint {value.get('path')}")
        found |= used_actions(value, seen)
    event = config.get("event")
    # Triggers have an "event" too, but never without further fields of their own.
    if event is not None and config.keys() <= EVENT_STEP_KEYS:
        found.add(
            tr("fires the event {name}", name=event)
            if isinstance(event, str)
            else tr("fires an event from an input (!input)")
        )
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
