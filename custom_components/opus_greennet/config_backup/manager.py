"""Runs one backup job at a time and keeps its output for the page."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import threading
from argparse import Namespace
from collections.abc import Awaitable, Callable, Iterable, Mapping
from contextlib import suppress
from contextvars import copy_context
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from time import monotonic
from typing import Any, cast
from uuid import uuid4

import probatio as vol
import yaml  # type: ignore[import-untyped]
from homeassistant.auth.models import User
from homeassistant.components.blueprint.schemas import BLUEPRINT_SCHEMA
from homeassistant.components.websocket_api.connection import current_connection
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_HOST, EVENT_HOMEASSISTANT_STOP, __version__
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util.yaml import Input

from ..api import (
    REQUEST_TIMEOUT,
    OpusApiError,
    OpusConnectionError,
)
from ..const import CONF_EAG_ID, DOMAIN
from ..coordinator import OpusGreenNetCoordinator, gateway_mask
from ..write_access import setting_writes_allowed
from . import gateway_engine, gateway_restore, ha_engine, undo, undo_home
from .client import InternalClient
from .errors import async_error_text, left_unanswered, no_answer
from .gateway_engine import source_eurid
from .open_parts import OpenDevices, OpenParts
from .saved_device import (
    SavedDevice,
    async_places,
    async_present_devices,
    device_labels,
    links_of,
    restore_label,
    restore_title,
    saved_devices,
    saved_values,
    unknown_receivers,
)
from .store import (
    FOLDER,
    MIN_PASSWORD_LENGTH,
    PARTIAL,
    SAFETY,
    BackupFileError,
    BackupKind,
    BackupStore,
    Seal,
    encrypt,
    firmware_mark,
    parse_gateway_backup,
    parse_ha_backup,
    sealer,
)
from .texts import BAD, GOOD, LANGUAGE, WARN, tr

_LOGGER = logging.getLogger(__name__)

MAX_LINES = 10_000
# The longest blueprint that is read, in characters.
MAX_BLUEPRINT_TEXT = 5_000_000
# The values of a blueprint with every alias written out. Long texts count as
# several. The largest blueprints in use have a few tens of thousands.
MAX_BLUEPRINT_PARTS = 200_000
# How deep the lists and mappings of a blueprint may be nested.
MAX_BLUEPRINT_DEPTH = 200
OUTCOME_MARKS = {"successful": GOOD, "note": WARN, "incomplete": BAD}
NOTIFY_SECONDS = 0.2
# A check is only good for writing this long.
CHECK_SECONDS = 900
RADIO_PATHS: dict[str, Callable[..., Awaitable[Any]]] = {
    "calendar": OpusGreenNetCoordinator.async_get_device_calendar,
    "configuration": OpusGreenNetCoordinator.async_get_device_configuration,
    "linkTables": OpusGreenNetCoordinator.async_get_device_link_tables,
    "repeaterState": OpusGreenNetCoordinator.async_get_repeater_state,
}

type JobResult = dict[str, Any]
type Say = Callable[[str], None]


type GatewayCheck = tuple[
    str,
    str,
    float,
    list[tuple[SavedDevice, gateway_restore.DevicePlan]],
    list[str],  # chosen devices that are missing on the gateway
    str,  # language of the texts in the plans
    str,  # the backup
    str | None,  # the backup whose writing is taken back as a whole
    Callable[[str], str],  # hides the IDs of the gateways
    Seal,  # encrypts the state before writing with the password of the backup
]


@dataclass(frozen=True)
class RestoreCheck:
    """What a check covered and what it showed."""

    job_id: str
    user_id: str
    backup_id: str
    overwrite: bool
    digest: str
    time: float
    plan: tuple[Any, ...]
    language: str


class JobError(Exception):
    """A job cannot start or finish; the text is meant for the user."""


class _GatewayReader:
    """Reads the gateway through the integration's own connection.

    Radio reads use the coordinator's queue, so switching a light still comes
    first while a backup runs.
    """

    def __init__(
        self, hass: HomeAssistant, coordinator: OpusGreenNetCoordinator
    ) -> None:
        self._hass = hass
        self._coordinator = coordinator
        self._outages = coordinator.outages

    async def get(
        self, path: str, *, timeout: float = REQUEST_TIMEOUT, query: str = ""
    ) -> Any:
        """Read one document with one request; never writes."""
        parts = path.strip("/").split("/")
        self._raise_if_unloaded()
        try:
            if len(parts) == 3 and (read := RADIO_PATHS.get(parts[2])) is not None:
                return await read(self._coordinator, parts[1])
            return await self._coordinator.client.async_get(
                path + (f"?{query}" if query else ""), timeout=timeout
            )
        except Exception as err:
            self._raise_if_unloaded()
            text = await async_error_text(self._hass, self._coordinator, err)
            if await self._offline(err):
                raise gateway_engine.GatewayOfflineError(text) from err
            if left_unanswered(err):
                raise gateway_engine.GatewayNoAnswerError(text) from err
            raise gateway_engine.GatewayError(text) from err

    async def _offline(self, err: Exception) -> bool:
        """Tell a gateway that is gone from a device that did not answer."""
        coordinator = self._coordinator
        if not coordinator.available or coordinator.outages != self._outages:
            # Also if it is back already: it has restarted meanwhile.
            return True
        if not no_answer(err):
            return False
        # No answer in time can also be the device: ask the gateway itself.
        try:
            await coordinator.client.async_get("/system/info")
        except OpusApiError as answer:
            return isinstance(answer, OpusConnectionError)
        return False

    def _raise_if_unloaded(self) -> None:
        """End the job: every further read would fail and be left out."""
        if self._coordinator.unloaded:
            raise JobError(
                tr(
                    "The gateway was reloaded or removed in Home Assistant "
                    "meanwhile. Please start again."
                )
            )


# They load as sets and tuples, which JSON and the code here do not know.
REFUSED_TAGS = frozenset(
    f"tag:yaml.org,2002:{name}" for name in ("omap", "pairs", "set")
)


class _BlueprintLoader(getattr(yaml, "CSafeLoader", yaml.SafeLoader)):  # type: ignore[misc]
    """Reads a blueprint without following it.

    Home Assistant's own loader opens the files that ``!include`` or
    ``!secret`` name, and a blueprint can come from a backup file. What a blueprint
    never needs and what would grow without end is not read at all.
    """

    def __init__(self, text: str) -> None:
        """Start without any tag found."""
        super().__init__(text)
        # Found in the text itself: equal keys replace each other in the result.
        self.local_tags: set[str] = set()

    def get_single_node(self) -> Any:
        """Return the parsed text once it is known to stay small.

        This comes before merge keys ("<<") are written out.
        """
        root = super().get_single_node()
        if root is not None:
            self._check(root)
        return root

    def _check(self, root: Any) -> None:
        """Refuse what contains itself or is too large; note the local tags."""
        # Size and depth of each node; None while its parts are looked at.
        measured: dict[int, tuple[int, int] | None] = {}
        left = [(root, False)]
        while left:
            node, parts_known = left.pop()
            parts = _node_parts(node)
            if parts_known:
                sizes = [known for part in parts if (known := measured[id(part)])]
                size = 1 + sum(size for size, _ in sizes)
                depth = 1 + max((depth for _, depth in sizes), default=0)
                if size > MAX_BLUEPRINT_PARTS or depth > MAX_BLUEPRINT_DEPTH:
                    raise yaml.YAMLError("too large")
                measured[id(node)] = size, depth
                continue
            if id(node) in measured:
                if measured[id(node)] is None:
                    raise yaml.YAMLError("contains itself")
                continue
            if node.tag in REFUSED_TAGS:
                raise yaml.YAMLError(f"not supported: {node.tag}")
            if node.tag.startswith("!") and node.tag != "!input":
                self.local_tags.add(node.tag)
            if isinstance(node, yaml.ScalarNode):
                measured[id(node)] = 1 + len(node.value) // 50, 1
                continue
            measured[id(node)] = None
            left.append((node, True))
            left.extend((part, False) for part in parts)


def _node_parts(node: Any) -> list[Any]:
    """Return what a list or a mapping holds, keys included."""
    if isinstance(node, yaml.MappingNode):
        return [part for pair in node.value for part in pair]
    return node.value if isinstance(node, yaml.SequenceNode) else []


def _input(_: Any, node: Any) -> Input:
    return Input(node.value if isinstance(node.value, str) else "…")


def _unread(_: Any, suffix: str, node: Any) -> ha_engine.UnreadTag:
    # Lists and mappings may nest themselves many times over: name them only.
    value = node.value if isinstance(node.value, str) else "…"
    return ha_engine.UnreadTag(f"!{suffix}", value)


def _parse_blueprint(text: str) -> tuple[Any, set[str]]:
    """Return what a blueprint says and its tags that were left unread.

    One that cannot be read, or is refused, gives None.
    """
    if len(text) > MAX_BLUEPRINT_TEXT:
        return None, set()
    try:
        loader = _BlueprintLoader(text)
        try:
            return loader.get_single_data(), loader.local_tags
        finally:
            loader.dispose()
    except yaml.YAMLError, ValueError, RecursionError:
        return None, set()


_BlueprintLoader.add_constructor("!input", _input)
_BlueprintLoader.add_multi_constructor("!", _unread)


def _load_yaml(text: str) -> Any:
    """Parse the YAML of a blueprint, or return None."""
    return _parse_blueprint(text)[0]


def _yaml_tags(text: str) -> set[str]:
    """Return the tags of a blueprint that Home Assistant would follow."""
    return _parse_blueprint(text)[1]


def _load_blueprint(text: str) -> Any:
    """Parse a blueprint for a comparison, with all defaults filled in.

    Home Assistant before 2026.12 writes them into the file when it saves one.
    """
    data = _load_yaml(text)
    if not isinstance(data, dict):
        return data
    try:
        return BLUEPRINT_SCHEMA(data)
    except vol.Invalid, HomeAssistantError:
        return data


def _sendable[T](value: T) -> T:
    """Replace half of an emoji, which a cut-off name can end with.

    Home Assistant cannot send it, and the page would not hear of the job again.
    """
    text = json.dumps(value, ensure_ascii=False).encode(errors="replace")
    sendable: T = json.loads(text)
    return sendable


def _masked[T](value: T, mask: Callable[[str], str]) -> T:
    """Hide the gateways' IDs in every text of what the page shows."""

    def masked(part: Any) -> Any:
        if isinstance(part, str):
            return mask(part)
        if isinstance(part, dict):
            return {masked(key): masked(item) for key, item in part.items()}
        if isinstance(part, (list, tuple)):
            return [masked(item) for item in part]
        return part

    shown: T = masked(value)
    return shown


def _not_saved(err: Exception) -> JobError:
    """Say that nothing is written, because it could not be undone."""
    text = err.strerror if isinstance(err, OSError) and err.strerror else str(err)
    return JobError(
        tr(
            "The present state could not be saved, so nothing was changed: {err}",
            err=text,
        )
    )


def _open_lines(plan: gateway_restore.DevicePlan) -> list[str]:
    """Name for the log what stays open because it could not be read."""
    return [
        tr("Not confirmed yet: {reason}", reason=text) for text in plan.open.values()
    ]


def _say_plan(say: Say, plan: gateway_restore.DevicePlan) -> None:
    """Write what a check has found about one device to the log."""
    for line in plan.changes.values():
        say(f"  {line}")
    for line in (*plan.manual.values(), *_open_lines(plan), *plan.notes):
        say(f"  {WARN}{line}")
    for line in plan.errors:
        say(f"  {BAD}{line}")
    if not (plan.changes or plan.manual or plan.open or plan.errors):
        say(f"  {GOOD}{tr('Nothing to write')}")


def _is_about(job: Mapping[str, Any], backup_id: str) -> bool:
    """Tell a job that worked on a backup or made it.

    The ID of a new backup is only known at the end, so it is in the result.
    """
    made = (job["result"] or {}).get("backup_id")
    return backup_id in (job["backup_id"], made)


class BackupManager:
    """Everything the page can do."""

    def __init__(self, hass: HomeAssistant) -> None:
        """Prepare the store; nothing is written before the first backup."""
        self.hass = hass
        self.store = BackupStore(Path(hass.config.path(FOLDER)))
        self.open_parts = OpenParts(hass)
        self.job: dict[str, Any] | None = None
        self._task: asyncio.Task[None] | None = None
        self._deleting = False
        self._listeners: set[Callable[[], None]] = set()
        self._notify_handle: asyncio.TimerHandle | None = None
        self._checked: RestoreCheck | None = None
        # Ends a backup or restore of Home Assistant between two steps.
        self._stopping = threading.Event()
        # The last gateway check: (job ID, entry ID, time, devices with plan).
        self._gateway_check: GatewayCheck | None = None
        self._forget_check: asyncio.TimerHandle | None = None
        hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, self._async_stop)

    async def async_executor[**P, T](
        self, target: Callable[P, T], *args: P.args, **kwargs: P.kwargs
    ) -> T:
        """Run blocking code in a worker thread, in the caller's language."""
        work = partial(copy_context().run, target, *args, **kwargs)
        return await self.hass.async_add_executor_job(work)

    # -- state for the page --------------------------------------------------

    @callback
    def async_listen(self, listener: Callable[[], None]) -> Callable[[], None]:
        """Call ``listener`` when the job changes, at most every 0.2 s."""
        self._listeners.add(listener)
        return lambda: self._listeners.discard(listener)

    @callback
    def _notify(self) -> None:
        self._notify_handle = None
        for listener in list(self._listeners):
            listener()

    @callback
    def _notify_soon(self) -> None:
        if self._notify_handle is None:
            self._notify_handle = self.hass.loop.call_later(
                NOTIFY_SECONDS, self._notify
            )

    @property
    def running(self) -> bool:
        """Whether a job or deletion is in progress."""
        return self._deleting or (
            self.job is not None and self.job["state"] == "running"
        )

    @callback
    def gateways(self) -> list[dict[str, Any]]:
        """Return the gateways that are set up right now."""
        return [
            {
                "entry_id": entry.entry_id,
                "title": entry.title,
                "host": entry.data.get(CONF_HOST),
                "loaded": (loaded := entry.state is ConfigEntryState.LOADED),
                "available": loaded and entry.runtime_data.coordinator.available,
                "writes_allowed": setting_writes_allowed(entry),
                "firmware": gateway_engine.firmware_text(
                    {"systemInfo": entry.runtime_data.coordinator.gateway_info}
                )
                if loaded
                else None,
            }
            for entry in self.hass.config_entries.async_entries(
                DOMAIN, include_ignore=False, include_disabled=False
            )
        ]

    @callback
    def _open_names(self, waiting: dict[str, OpenDevices]) -> dict[str, str]:
        """Name the devices with open parts: the list only knows their IDs."""
        places = async_places(self.hass, None)
        mask = self._gateway_mask()
        ids = {
            device_id
            for entries in waiting.values()
            for devices in entries.values()
            for device_id in devices
        }
        return {
            device_id: _sendable(mask(name))
            for device_id in sorted(ids)
            if (name := places.get(device_id.upper(), (None, None))[0])
        }

    async def async_info(self) -> dict[str, Any]:
        """Return everything the page shows besides the job."""
        return {
            "gateways": self.gateways(),
            "backups": (backups := await self.async_executor(self.store.describe_all)),
            "open": (
                waiting := await self.open_parts.async_all(b["id"] for b in backups)
            ),
            "open_names": self._open_names(waiting),
            "folder": str(self.store.folder),
            "min_password_length": MIN_PASSWORD_LENGTH,
            "ha_version": __version__,
        }

    # -- jobs ----------------------------------------------------------------

    @callback
    def _start(
        self,
        kind: str,
        work: Callable[[Say], Awaitable[JobResult]],
        backup_id: str | None = None,
    ) -> str:
        if self.running:
            raise JobError(
                tr("Something is already running. Wait until it has finished.")
            )
        job: dict[str, Any] = {
            "id": uuid4().hex,
            "kind": kind,
            "backup_id": backup_id,
            "state": "running",
            "started_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "lines": [],
            "result": None,
            "error": None,
        }
        self.job = job
        # Which administrator it was stands only in the log: the page is shared.
        asked = current_connection.get()
        _LOGGER.info(
            "OPUS backup job %s %s started by %s",
            kind,
            job["id"][:8],
            f"user {asked.user.id}" if asked else "the integration itself",
        )
        # Owned by Home Assistant, not by the browser: closing the page or
        # losing the connection does not stop a restore halfway.
        self._task = self.hass.async_create_background_task(
            self._async_run(job, work), f"{DOMAIN} backup {kind}"
        )
        self._notify_soon()
        return str(job["id"])

    async def _async_run(
        self, job: dict[str, Any], work: Callable[[Say], Awaitable[JobResult]]
    ) -> None:
        # Named by a device, by the gateway or by an error: on the page it is
        # copied and shared.
        mask = self._gateway_mask()

        def say(text: str) -> None:
            lines: list[str] = job["lines"]
            if len(lines) < MAX_LINES:
                lines.extend(mask(_sendable(text)).split("\n"))
                if len(lines) >= MAX_LINES:
                    del lines[MAX_LINES:]
                    lines.append(
                        WARN
                        + tr("The log is too long. What came after this is missing.")
                    )
            self._notify_soon()

        try:
            job["result"] = _sendable(await work(say))
            job["state"] = "done"
        except (
            JobError,
            BackupFileError,
            ha_engine.HAError,
            gateway_engine.GatewayError,
            gateway_engine.GatewayOfflineError,
        ) as err:
            job["error"] = mask(_sendable(str(err)))
            job["state"] = "failed"
        except Exception:
            _LOGGER.exception("Backup job %s failed", job["kind"])
            job["error"] = tr(
                "Unexpected error, see the Home Assistant log for details."
            )
            job["state"] = "failed"
        finally:
            if job["state"] == "running":
                job["state"] = "failed"
                job["error"] = tr("The job was cancelled.")
            self._notify_soon()

    async def _async_engine[T](self, say: Say, work: Callable[[], Awaitable[T]]) -> T:
        """Run engine code in a worker thread with its own event loop.

        The engine compares every entity with every automation; on Home
        Assistant's own loop that would hold up everything else.
        """
        loop = self.hass.loop

        async def run() -> T:
            ha_engine.OUTPUT.set(lambda text: _hand_over(loop, say, text))
            return await work()

        return await self.async_executor(lambda: asyncio.run(run()))

    def _ha_mask(self, backup: dict[str, Any] | None = None) -> Callable[[str], str]:
        """Return what hides the gateways' IDs in texts about Home Assistant.

        Older versions named entities after the whole ID. It is hidden in what is
        shown only, never in what is saved, compared or written.
        """
        ids = ha_engine.gateway_ids(backup or {})
        for entry in self.hass.config_entries.async_entries(DOMAIN):
            ids.add(entry.data.get(CONF_EAG_ID) or "")
        return gateway_mask(*ids)

    async def _async_load(self, backup_id: str) -> tuple[dict[str, Any], str]:
        def load() -> tuple[dict[str, Any], str]:
            data = self.store.read(backup_id)
            return parse_ha_backup(data), hashlib.sha256(data).hexdigest()

        return await self.async_executor(load)

    @callback
    def _async_hold(self, *check: Any) -> None:
        """Keep a check of the gateway only as long as it can be written.

        It holds the key that encrypts the state before writing, which was derived
        from the password. Without a check, the last one is forgotten.
        """
        if self._forget_check is not None:
            self._forget_check.cancel()
            self._forget_check = None
        self._gateway_check = cast(GatewayCheck, check) if check else None
        if check:
            self._forget_check = self.hass.loop.call_later(
                CHECK_SECONDS, self._async_hold
            )

    @callback
    def _async_stop(self, _: Event) -> None:
        self._stopping.set()
        self._async_hold()

    async def _async_keep(
        self,
        say: Say,
        kind: BackupKind,
        document: dict[str, Any],
        *,
        mark: str = "",
        seal: Seal = bytes,
    ) -> str:
        """Save the state before something is written; without it nothing is."""

        def save() -> str:
            data = json.dumps(document, ensure_ascii=False).encode(errors="replace")
            sealed = seal(data)
            backup_id = self.store.write(kind, sealed, mark=mark + SAFETY)
            if self.store.read(backup_id) != sealed:
                raise BackupFileError(tr("The backup cannot be read."))
            return backup_id

        try:
            backup_id = await self.async_executor(save)
        except (BackupFileError, OSError) as err:
            raise _not_saved(err) from err
        text = tr("The present state is saved, so this can be undone.")
        say(f"{GOOD}{text}")
        return backup_id

    async def _async_home(
        self, client: Any, failed: set[str] | None = None
    ) -> dict[str, Any]:
        """Read all of Home Assistant that a restore can change.

        What is there but cannot be read is added to ``failed``.
        """
        failed = set() if failed is None else failed
        args = self._engine_args(everything=True, skip=[], failed=failed)
        backup = await self._async_engine(
            lambda _: None, lambda: ha_engine.build_backup(client, args, verbose=False)
        )
        if backup is None:
            raise JobError(tr("No OPUS gateway is set up."))
        return backup

    async def _async_narrow(
        self, client: Any, undo_id: str, before: dict[str, Any], say: Say
    ) -> None:
        """Leave only what the restore has changed in the state before it."""
        try:
            failed: set[str] = set()
            after = await self._async_home(client, failed)
            if failed - set(before[undo_home.KEY]["unread"]):
                # What is missing there would count as changed. What could not be
                # read before either is not part of the state from before.
                raise JobError(", ".join(sorted(failed)))
            if silent := undo_home.unanswered(before, after):
                raise JobError(", ".join(silent))

            def save() -> None:
                kept = undo_home.narrow(before, after)
                data = json.dumps(kept, ensure_ascii=False).encode(errors="replace")
                self.store.replace(undo_id, data)

            await self.async_executor(save)
        except (JobError, BackupFileError, ha_engine.HAError, OSError) as err:
            # The whole state before is still there, and just as good.
            _LOGGER.debug("The state before a restore stays whole: %s", err)
            text = tr("What the restore has changed could not be determined.")
            say(f"{WARN}{text}")

    async def _async_settle(
        self,
        undo_id: str,
        before: dict[str, Any],
        plans: list[gateway_restore.DevicePlan],
        seal: Seal,
        say: Say,
    ) -> str | None:
        """Bring the state before writing in line with what was sent."""
        if any(plan.sent for plan in plans):
            await self._async_narrow_gateway(undo_id, before, plans, seal, say)
            return undo_id
        # Nothing has left, so there is nothing to undo.
        with suppress(BackupFileError, OSError):
            await self.async_executor(self.store.delete, undo_id)
        return None

    async def _async_narrow_gateway(
        self,
        undo_id: str,
        before: dict[str, Any],
        plans: list[gateway_restore.DevicePlan],
        seal: Seal,
        say: Say,
    ) -> None:
        """Leave only what was sent to the gateway in the state before it."""

        def save() -> None:
            kept = undo.narrow(before, plans)
            data = json.dumps(kept, ensure_ascii=False).encode(errors="replace")
            self.store.replace(undo_id, seal(data))

        try:
            await self.async_executor(save)
        except (BackupFileError, OSError) as err:
            # The whole state before is still there: rather too much than nothing.
            _LOGGER.debug("The state before writing back stays whole: %s", err)
            text = tr(
                "The backup from before writing also holds what was not written "
                "in the end."
            )
            say(f"{WARN}{text}")

    def _engine_args(self, **values: Any) -> Namespace:
        return Namespace(
            integration=DOMAIN,
            config_dir=self.hass.config.config_dir,
            load_yaml=_load_yaml,
            yaml_tags=_yaml_tags,
            load_blueprint=_load_blueprint,
            **values,
        )

    @callback
    def async_create(
        self, user: User, *, everything: bool, skip: list[str] | None = None
    ) -> str:
        """Back up what Home Assistant keeps around the gateways."""
        client: Any = InternalClient(self.hass, user, self._stopping)

        async def work(say: Say) -> JobResult:
            mask = self._ha_mask()
            backup = await self._async_engine(
                lambda text: say(mask(text)),
                lambda: ha_engine.build_backup(
                    client, self._engine_args(everything=everything, skip=skip or [])
                ),
            )
            if backup is None:
                raise JobError(
                    tr("No OPUS gateway is set up, there is nothing to back up.")
                )

            def save() -> str:
                data = json.dumps(backup, ensure_ascii=False, indent=1).encode(
                    errors="replace"
                )
                return self.store.write("ha", data)

            backup_id = await self.async_executor(save)
            warnings = [mask(line) for line in backup["warnings"]]
            for line in warnings:
                say(WARN + tr("Note: {line}", line=line))
            return {"backup_id": backup_id, "warnings": warnings}

        return self._start("create", work)

    @callback
    def async_compare(self, user: User, backup_id: str) -> str:
        """Compare a backup with the current state; changes nothing."""
        client: Any = InternalClient(self.hass, user, self._stopping)

        async def work(say: Say) -> JobResult:
            saved, _ = await self._async_load(backup_id)
            mask = self._ha_mask(saved)
            result = await self._async_engine(
                lambda text: say(mask(text)),
                lambda: ha_engine.compare_backup(client, saved, self._engine_args()),
            )
            if result is None:
                raise JobError(tr("No OPUS gateway is set up."))
            sections = result.sections
            return await self.async_executor(
                lambda: _masked({"sections": sections}, mask)
            )

        return self._start("compare", work, backup_id)

    @callback
    def async_restore(
        self,
        user: User,
        backup_id: str,
        *,
        apply: bool,
        overwrite: bool,
        check_id: str | None = None,
    ) -> str:
        """Check (dry run) or run a restore.

        A restore only runs right after the check it names, by the same user
        and with the same file and options. The check is repeated first: if it
        shows anything else now, nothing is changed. The present state is saved
        before, and restoring that backup with ``overwrite`` undoes the restore.
        """
        client: Any = InternalClient(self.hass, user, self._stopping)
        checked = self._checked
        if apply and (
            checked is None
            or (checked.job_id, checked.user_id, checked.backup_id, checked.overwrite)
            != (check_id, user.id, backup_id, overwrite)
            or monotonic() - checked.time > CHECK_SECONDS
        ):
            raise JobError(tr("Please check first, then restore."))
        if apply and not any(gateway["loaded"] for gateway in self.gateways()):
            raise JobError(tr("The gateway is not connected. Add it again first."))

        async def work(say: Say) -> JobResult:
            self._checked = None
            if apply and checked is not None:
                # The plans are compared as text: keep the language of the check.
                LANGUAGE.set(checked.language)
            if missing := client.missing(ha_engine.NEEDED_COMMANDS):
                raise JobError(
                    tr(
                        "This version of Home Assistant does not fit: {commands} is "
                        "missing. Nothing was written. Update the integration.",
                        commands=", ".join(missing),
                    )
                )
            saved, digest = await self._async_load(backup_id)
            mask = self._ha_mask(saved)

            async def run(apply: bool, say: Say) -> ha_engine.Report:
                # Only what is really written can depend on what was saved before:
                # the check before it has to show the same as the first one.
                unsaved = failed if apply else ()
                restorer = ha_engine.Restorer(
                    client,
                    saved,
                    self._engine_args(apply=apply, overwrite=overwrite, failed=unsaved),
                )
                await self._async_engine(say, restorer.run)
                return restorer.report

            undo_id = None
            before: dict[str, Any] = {}
            failed: set[str] = set()
            unsaved: list[str] = []
            by_hand: list[str] = []
            undoing = undo_home.KEY in saved
            if undoing:
                original, now = saved, await self._async_home(client)
                saved = await self.async_executor(undo_home.prepare, original, now)
                by_hand = await self.async_executor(undo_home.by_hand, original, now)
            if apply:
                if checked is None or checked.digest != digest:
                    raise JobError(
                        tr(
                            "The backup was changed since the check. Please "
                            "check again."
                        )
                    )
                try:
                    state = await self._async_home(client, failed)
                except ha_engine.HAError as err:
                    raise _not_saved(err) from err
                before = undo_home.mark(state, backup_id, failed)
                by_hand += await self.async_executor(
                    undo_home.options_lost, before, saved
                )
                if (await run(False, lambda _: None)).plan != checked.plan:
                    raise JobError(
                        tr(
                            "Home Assistant has changed since the check. "
                            "Nothing was written, please check again."
                        )
                    )
                # Only now: the check had to show the same with all of it. What
                # could not be saved is then not written, and that is said.
                saved, unsaved = await self.async_executor(
                    undo_home.leave_out, saved, failed
                )
                undo_id = await self._async_keep(say, "ha", before)
            report = await run(apply, lambda text: say(mask(text)))
            if undo_id is not None:
                await self._async_narrow(client, undo_id, before, say)
            if not apply:
                assert self.job is not None
                self._checked = RestoreCheck(
                    job_id=self.job["id"],
                    user_id=user.id,
                    backup_id=backup_id,
                    overwrite=overwrite,
                    digest=digest,
                    time=monotonic(),
                    plan=report.plan,
                    language=LANGUAGE.get(),
                )
            shown = {
                "counts": report.counts,
                "manual": report.manual + by_hand,
                "errors": report.errors
                + [
                    tr("{name} cannot be read and was left alone.", name=name)
                    for name in unsaved
                ],
                "actions": sorted(report.actions),
                "references": report.references,
                "overwrite": overwrite,
                "undo_id": undo_id,
                # What is not in the log is only counted.
                "log_cut": self.job is not None and len(self.job["lines"]) > MAX_LINES,
            }
            if undoing:
                shown["stays"] = await self.async_executor(
                    undo_home.stays, original, now
                )
                shown["whole"] = undo_home.is_whole(original)
            return await self.async_executor(_masked, shown, mask)

        return self._start("restore" if apply else "check", work, backup_id)

    @callback
    def async_gateway_create(self, entry_id: str, password: str, *, radio: bool) -> str:
        """Read the gateway and store the result encrypted with ``password``."""
        if len(password) < MIN_PASSWORD_LENGTH:
            raise JobError(
                tr(
                    "The password needs at least {min_password_length} characters.",
                    min_password_length=MIN_PASSWORD_LENGTH,
                )
            )
        coordinator = self._coordinator(entry_id)
        reader: Any = _GatewayReader(self.hass, coordinator)

        async def work(say: Say) -> JobResult:
            places = async_places(self.hass, entry_id)
            backup = await gateway_engine.read_gateway(
                reader,
                radio=radio,
                progress=say,
                places=places,
                gateway_id=coordinator.eag_id,
            )
            # Also known when the gateway did not deliver its own information.
            backup["eurid"] = coordinator.eag_id
            partial = backup["interrupted"] is not None

            def save() -> str:
                # Half of an emoji in a name must not cost the whole backup.
                data = json.dumps(backup, ensure_ascii=False).encode(errors="replace")
                mark = firmware_mark(gateway_engine.firmware(backup))
                return self.store.write(
                    "gateway",
                    encrypt(data, password),
                    mark=mark + (PARTIAL if partial else ""),
                )

            backup_id = await self.async_executor(save)
            outcome = gateway_engine.report(backup)[0]
            *summary, result = gateway_engine.summary(backup, places)
            for line in summary:
                # Indented is what one device lacks.
                say(f"  {WARN}{line.strip()}" if line.startswith(" ") else line)
            say(f"{OUTCOME_MARKS[outcome]}{result}")
            return {
                "backup_id": backup_id,
                "errors": len(backup["errors"]),
                "partial": partial,
                "outcome": outcome,
            }

        return self._start("gateway_create", work)

    def _coordinator(self, entry_id: str) -> OpusGreenNetCoordinator:
        entry = self.hass.config_entries.async_get_entry(entry_id)
        if (
            entry is None
            or entry.domain != DOMAIN
            or entry.state is not ConfigEntryState.LOADED
        ):
            raise JobError(tr("The gateway is not connected."))
        coordinator: OpusGreenNetCoordinator = entry.runtime_data.coordinator
        return coordinator

    def _mask(
        self, coordinator: OpusGreenNetCoordinator, *others: str | None
    ) -> Callable[[str], str]:
        """Return what hides the gateways' IDs, which are their passwords.

        A device can still be linked to the gateway of the backup or to another
        one that is set up here.
        """
        mask = self._gateway_mask(*others)
        return lambda text: mask(coordinator.mask_gateway_identifiers(text))

    @callback
    def async_gateway_check(
        self, entry_id: str, backup_id: str, password: str, devices: list[str]
    ) -> str:
        """Compare the chosen devices with a gateway backup; writes nothing."""
        coordinator = self._coordinator(entry_id)
        if not devices:
            raise JobError(tr("Select at least one device."))

        def load() -> tuple[dict[str, Any], dict[str, SavedDevice], Seal]:
            backup = parse_gateway_backup(self.store.read(backup_id), password)
            read = (
                undo.undo_devices if undo.is_undo(backup, backup_id) else saved_devices
            )
            return backup, read(backup), sealer(password)

        async def work(say: Say) -> JobResult:
            self._async_hold()
            backup, saved, seal = await self.async_executor(load)
            source = source_eurid(backup)
            present = await self._async_gateway_call(
                coordinator, async_present_devices(coordinator)
            )
            # Kept for the restore: writing a name can change one of them.
            places = async_places(self.hass, self._entry_of(source) or entry_id)
            known = {*present, *places}
            labels = undo.marked_labels(
                undo.known_labels(backup, device_labels(saved, places), present), known
            )
            tables = [links_of(device) for device in present.values()]
            tables += [device.links for device in saved.values()]
            mask = self._mask(coordinator, source, *unknown_receivers(tables, labels))
            planned = []
            missing = []
            selected = dict.fromkeys(key.upper() for key in devices)
            for number, key in enumerate(selected, start=1):
                if (device := saved.get(key)) is None:
                    raise JobError(tr("A selected device is not in the backup."))
                label = mask(restore_label(device, places))
                say(f"[{number}/{len(selected)}] {label}")
                if (now := present.get(device.device_id)) is None:
                    missing.append(label)
                    text = tr("Missing on the gateway: learn it in first")
                    say(f"  {BAD}{text}")
                    await self.open_parts.async_set(
                        backup_id, entry_id, device.device_id, ()
                    )
                    continue
                plan = await gateway_restore.async_plan(
                    coordinator, device, now, label=label, labels=labels, known=known
                )
                plan.title, plan.place = restore_title(device, places)
                await self.open_parts.async_checked(backup_id, entry_id, plan)
                planned.append((device, plan))
                _say_plan(lambda line: say(mask(line)), plan)
            # Some of the devices only: the others are still to be brought back.
            whole = saved.keys() <= {key.upper() for key in devices}
            undone = undo.is_undo(backup, backup_id) and whole
            assert self.job is not None
            self._async_hold(
                self.job["id"],
                entry_id,
                monotonic(),
                planned,
                missing,
                LANGUAGE.get(),
                backup_id,
                undo.restored(backup) if undone else None,
                mask,
                seal,
            )
            return {
                "entry_id": entry_id,
                "devices": [_masked(plan.as_dict(), mask) for _, plan in planned],
                "missing": missing,
                # Also for a file whose name does not tell it.
                "firmware": gateway_engine.firmware(backup),
                "undo": undo.is_undo(backup, backup_id),
            }

        return self._start("gateway_check", work, backup_id)

    async def async_open_forget(self, backup_id: str, devices: list[str]) -> None:
        """Stop reminding of what is open for these devices; nothing is written."""
        if self.running:
            raise JobError(
                tr("Something is already running. Wait until it has finished.")
            )
        await self.open_parts.async_forget(backup_id, devices)

    @callback
    def async_gateway_restore(self, check_id: str) -> str:
        """Write what the check with this ID showed, and read it back.

        Each device is compared once more right before writing. If anything
        moved since the check, that device is left alone. The state from the check
        is saved first, which makes this undoable: see ``undo.py``.
        """
        check = self._gateway_check
        if (
            check is None
            or check[0] != check_id
            or monotonic() - check[2] > CHECK_SECONDS
        ):
            raise JobError(tr("Please check first, then write back."))
        _, entry_id, _, planned, missing, language, backup_id = check[:7]
        undone, mask, seal = check[7:]
        coordinator = self._coordinator(entry_id)
        entry = self.hass.config_entries.async_get_entry(entry_id)
        if entry is None or not setting_writes_allowed(entry):
            raise JobError(
                tr(
                    "Write access to devices is off. Turn it on under "
                    "Settings > Devices & services > Opus GreenNet Bridge > "
                    "Configure."
                )
            )

        async def work(say: Say) -> JobResult:
            # The result repeats texts of the check, so stay in its language.
            LANGUAGE.set(language)
            self._async_hold()
            changed = [plan for _, plan in planned if plan.changes]
            undo_id = None
            before: dict[str, Any] = {}
            if changed:
                before = undo.document(coordinator, changed, backup_id)
                before[undo.KEY][undo.RESTORED] = backup_id
                mark = firmware_mark(gateway_engine.firmware(before))
                undo_id = await self._async_keep(
                    say, "gateway", before, mark=mark, seal=seal
                )
            results = []
            try:
                # Before the first write: what a restart or a power cut leaves out
                # would otherwise be named nowhere.
                await self.open_parts.async_add(
                    backup_id,
                    entry_id,
                    {
                        plan.device_id.upper(): {
                            *map(gateway_restore.part_of, plan.changes),
                            *plan.open,
                        }
                        for plan in changed
                    },
                )
                for device, plan in planned:
                    if not plan.changes:
                        # Nothing to write, but open steps stay on the screen.
                        if plan.manual or plan.errors or plan.open:
                            results.append(_masked(plan.as_dict(), mask))
                        continue
                    say(plan.label)
                    # Settings that are changed in Home Assistant wait until this
                    # device is written and read back.
                    async with coordinator.setting_lock(plan.device_id):
                        result, left, unsure = await self._async_restore_device(
                            coordinator, device, plan, lambda line: say(mask(line))
                        )
                    await self.open_parts.async_written(
                        backup_id, entry_id, device.device_id, left, unsure
                    )
                    results.append(_masked(result, mask))
            finally:
                # Also if this is stopped halfway: the backup must not hold what
                # was never sent.
                if undo_id:
                    undo_id = await asyncio.shield(
                        self._async_settle(undo_id, before, changed, seal, say)
                    )
            if undone and not missing:
                left_over = any(d["errors"] or d["open"] for d in results)
                if not left_over:
                    await self.open_parts.async_taken_back(
                        undone,
                        entry_id,
                        [plan.device_id.upper() for _, plan in planned],
                    )
            return {"devices": results, "missing": missing, "undo_id": undo_id}

        return self._start("gateway_restore", work, backup_id)

    async def _async_restore_device(
        self,
        coordinator: OpusGreenNetCoordinator,
        device: SavedDevice,
        plan: gateway_restore.DevicePlan,
        say: Say,
    ) -> tuple[dict[str, Any], set[str], set[str]]:
        """Compare one device again, write it and read it back.

        Returns what the page shows, the parts that are still open and those
        that are not known to be done.
        """
        result = plan.as_dict()
        now = await self._async_replan(coordinator, device, plan, skip=plan.open)
        # A part that has fallen silent since the check is left out.
        shown = plan.without(now.open)
        if (
            now.errors
            or (now.writes, now.changes) != (shown.writes, shown.changes)
            or now.only_listed - plan.only_listed
        ):
            nothing = tr("Nothing is written to this device. Please check again.")
            errors = now.errors or [tr("Changed since the check.")]
            result["changes"] = []
            result["errors"] = list(dict.fromkeys((*errors, nothing)))
            for line in result["errors"]:
                say(f"  {BAD}{line}")
            return result, set(now.open), set(gateway_restore.PARTS)
        if not shown.changes:
            result["changes"], result["open"] = [], list(now.open.values())
            result["wrong_code"] = now.wrong_code
            for line in _open_lines(now):
                say(f"  {WARN}{line}")
            return result, set(now.open), set()
        # Shared, so that it is also known if this ends in an error.
        now.sent = plan.sent
        # Links that turn out to be unreadable are taken out of the plan.
        unsure = {gateway_restore.part_of(key) for key in now.changes}
        errors = await gateway_restore.async_apply(coordinator, now, say)
        after = await self._async_replan(
            coordinator, device, plan, now.parameters, skip=now.open
        )
        # Written, but it could not be read back.
        unread = after.open.keys() - now.open.keys()
        unread &= {gateway_restore.part_of(key) for key in now.changes}
        for part in sorted(unread - now.sent):
            unread.remove(part)
            now.open[part] = after.open[part]
            now.changes = now.without([part]).changes
        # The links can have fallen silent right before they were sent.
        result["open"] = list(now.open.values())
        result["wrong_code"] = now.wrong_code or after.wrong_code
        left = now.open.keys() | unread
        if after.errors:
            # Sent is not the same as arrived: claim nothing.
            result["changes"] = []
            nothing = tr("Nothing is written to this device. Please check again.")
            errors.extend(line for line in after.errors if line != nothing)
            errors.append(
                tr(
                    "The device could not be read afterwards. Possibly only a "
                    "part has arrived. Please check again."
                )
            )
        else:
            # By key, not by text: the text names the value before. What is now
            # up to the user was stored differently.
            wrong = after.changes | {
                key: line for key, line in after.manual.items() if key in now.changes
            }
            unsure = {gateway_restore.part_of(key) for key in wrong}
            for key, line in wrong.items():
                # What was not sent is not refused either: see side_effects.
                if key not in now.changes and key in now.present:
                    continue
                if gateway_restore.part_of(key) in now.sent:
                    errors.append(tr("Not accepted: {c}", c=line))
                elif key not in now.changes:
                    errors.append(
                        tr("{name}: different now, but not written.", name=line)
                    )
            errors.extend(gateway_restore.unexpected_links(now, after))
            errors.extend(gateway_restore.side_effects(now, after))
            result["changes"] = [
                line
                for key, line in now.changes.items()
                if key not in wrong and gateway_restore.part_of(key) not in unread
            ]
            errors.extend(
                tr("{reason} Sent, but not confirmed.", reason=after.open[part])
                for part in sorted(unread)
            )
        result["errors"] = errors
        if not result["changes"]:
            result["notes"] = []
        for line in errors:
            say(f"  {BAD}{line}")
        for line in _open_lines(now):
            say(f"  {WARN}{line}")
        if result["changes"] and not errors:
            say(f"  {GOOD}{tr('Read back and confirmed')}")
        return result, left, unsure

    async def _async_gateway_call[T](
        self, coordinator: OpusGreenNetCoordinator, call: Awaitable[T]
    ) -> T:
        try:
            return await call
        except OpusApiError as err:
            text = await async_error_text(self.hass, coordinator, err)
            raise JobError(text) from err

    async def _async_replan(
        self,
        coordinator: OpusGreenNetCoordinator,
        device: SavedDevice,
        plan: gateway_restore.DevicePlan,
        written: Iterable[str] = (),
        *,
        skip: Mapping[str, str],
    ) -> gateway_restore.DevicePlan:
        """Read a device again and compare it; a failure is an error of the plan."""
        raw_id = plan.device_id
        try:
            now = await gateway_restore.async_present_device(coordinator, raw_id)
        except OpusApiError as err:
            error = await async_error_text(self.hass, coordinator, err)
        else:
            if now is not None:
                return await gateway_restore.async_plan(
                    coordinator,
                    device,
                    now,
                    written,
                    label=plan.label,
                    labels=plan.labels,
                    skip=skip,
                )
            error = tr("The gateway did not return the requested device.")
        return gateway_restore.DevicePlan(raw_id, plan.label, errors=[error])

    @callback
    def _gateway_mask(self, *others: str | None) -> Callable[[str], str]:
        """Return what hides the gateways' IDs, which are their passwords.

        That is all that are set up here, and ``others``: where a backup came from,
        and what could be a gateway.
        """
        entries = self.hass.config_entries.async_entries(DOMAIN)
        hidden = [*others, *(entry.data.get(CONF_EAG_ID) for entry in entries)]
        return gateway_mask(*hidden)

    def _entry_of(self, eurid: str | None) -> str | None:
        """Return the entry of the gateway a backup came from; never its ID."""
        for entry in self.hass.config_entries.async_entries(
            DOMAIN, include_ignore=False, include_disabled=False
        ):
            if eurid and str(entry.data.get(CONF_EAG_ID)).upper() == eurid:
                return entry.entry_id
        return None

    async def _async_present(self, entry_id: str) -> set[str] | None:
        """Return the devices a gateway has now, None if it does not say.

        The gateway's own list, not Home Assistant's: a device deleted there may
        still be known here for a while.
        """
        try:
            return set(await async_present_devices(self._coordinator(entry_id)))
        except JobError, OpusApiError, gateway_engine.GatewayError:
            return None

    # -- direct answers --------------------------------------------------------

    async def async_show(self, backup_id: str) -> dict[str, Any]:
        """Return the names of what a Home Assistant backup holds."""
        saved, _ = await self._async_load(backup_id)
        mask = self._ha_mask(saved)

        def show() -> dict[str, Any]:
            skipped = saved.get("skipped") or []
            shown = {"contents": _contents(saved), "skipped": skipped}
            return _sendable(_masked(shown, mask))

        return await self.async_executor(show)

    async def async_gateway_show(
        self, backup_id: str, password: str, entry_id: str | None = None
    ) -> dict[str, Any]:
        """Open a gateway backup and list its devices.

        It is compared with the gateway ``entry_id``, or with the one it came from.
        No other gateway is asked: one that is off would only take time.
        Device keys stay out: only a fixed set of fields leaves this method.
        """

        def read() -> tuple[dict[str, Any], str | None]:
            backup = parse_gateway_backup(self.store.read(backup_id), password)
            return backup, source_eurid(backup)

        # First the password: a gateway that is off takes a while to find out.
        backup, eurid = await self.async_executor(read)
        source = self._entry_of(eurid)
        asked = entry_id or source
        present = {asked: await self._async_present(asked)} if asked else {}
        places = async_places(self.hass, source)

        def show() -> dict[str, Any]:
            # A gateway that lists itself: its ID is not shown, so it could not be
            # chosen either.
            own = self._gateway_mask(eurid)
            found = {k: d for k, d in saved_devices(backup).items() if own(k) == k}
            labels = undo.known_labels(backup, device_labels(found, places))
            strangers = unknown_receivers((d.links for d in found.values()), labels)
            mask = self._gateway_mask(eurid, *strangers)
            saved = {key: (d, saved_values(d, labels)) for key, d in found.items()}
            notes = gateway_engine.stored_notes(backup)
            devices = [
                {
                    "id": device.device_id,
                    "name": device.name,
                    "location": device.location,
                    "ha_name": places.get(key, (None, None))[0],
                    "ha_area": places.get(key, (None, None))[1],
                    "eep": device.eep,
                    "parameters": len(values["settings"]),
                    "links": len(device.links["inbound"]),
                    "present_on": [
                        entry_id
                        for entry_id, ids in present.items()
                        if ids and key in ids
                    ],
                    "values": values,
                    "notes": notes.get(key, []),
                }
                for key, (device, values) in saved.items()
            ]
            result = {
                "summary": gateway_engine.summary(backup, places),
                "devices": devices,
                "compared": [e for e, ids in present.items() if ids is not None],
                "unreachable": [e for e, ids in present.items() if ids is None],
                "source": source,
                "firmware": gateway_engine.firmware(backup),
                "partial": bool(backup.get("interrupted")),
                "undo": undo.is_undo(backup, backup_id),
            }
            return _masked(result, mask)

        try:
            return await self.async_executor(show)
        except (AttributeError, LookupError, TypeError, ValueError) as err:
            # Encrypted properly, but not written by this page.
            raise BackupFileError(tr("The gateway backup is damaged.")) from err

    async def async_delete(self, backup_id: str) -> None:
        """Delete one backup file."""
        if self.running:
            raise JobError(tr("Nothing can be deleted while a job is running."))

        async def delete() -> None:
            try:
                await self.async_executor(self.store.delete, backup_id)
                await self.open_parts.async_clear(backup_id)
                if self.job is not None and _is_about(self.job, backup_id):
                    # What it made or found cannot be looked at or written any more.
                    self.job = None
                    self._notify_soon()
            finally:
                self._deleting = False

        # Invalidate the preview and block new jobs before yielding. Cancelling
        # the caller cannot stop file deletion in the executor.
        self._async_hold()
        self._deleting = True
        await asyncio.shield(self.hass.async_create_task(delete()))

    async def async_import(self, data: bytes, name: str = "") -> str:
        """Store an uploaded backup file; its name may tell when it was made."""
        return await self.async_executor(self.store.import_file, data, name)


def _contents(backup: dict[str, Any]) -> dict[str, list[str]]:
    """Name everything in a Home Assistant backup, by kind."""

    def names(key: str, *fields: str) -> list[str]:
        found = []
        for item in backup.get(key) or []:
            values = (item.get(name) for name in fields)
            found.append(str(next((v for v in values if v), "?")))
        return sorted(found, key=str.casefold)

    configs = [
        {**c, "name": c["config"].get("alias") or c["config"].get("name")}
        for c in backup.get("configs") or []
    ]
    kinds = {
        "automation": tr("Automations"),
        "script": tr("Scripts"),
        "scene": tr("Scenes"),
    }
    areas = ha_engine.area_names(backup)
    result = {
        "Gateways": names("gateways", "title"),
        tr("Devices"): sorted(
            (
                ha_engine.device_title(device, areas)
                for device in backup.get("devices") or []
            ),
            key=str.casefold,
        ),
        tr("Entities"): names("entities", "entity_id"),
        tr("Floors"): names("floors", "name"),
        tr("Areas"): names("areas", "name"),
        "Labels": names("labels", "name"),
        tr("Helpers"): names("entry_helpers", "title")
        + names("storage_helpers", "entity_id"),
        **{
            title: sorted(
                str(c["name"] or c["entity_id"]) for c in configs if c["kind"] == kind
            )
            for kind, title in kinds.items()
        },
        "Blueprints": names("blueprints", "path"),
        "Dashboards": [
            d.get("title") or d.get("url_path") or tr("Overview")
            for d in backup.get("dashboards") or []
        ],
    }
    return {title: items for title, items in result.items() if items}


def _hand_over(loop: asyncio.AbstractEventLoop, say: Say, text: str) -> None:
    """Pass one piece of output from the worker thread to Home Assistant."""
    loop.call_soon_threadsafe(say, text)
