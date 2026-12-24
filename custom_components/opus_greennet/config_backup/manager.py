"""Runs one backup job at a time and keeps its output for the page."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from contextvars import copy_context
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Any
from uuid import uuid4

from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_HOST
from homeassistant.core import HomeAssistant, callback

from ..api import (
    REQUEST_TIMEOUT,
    OpusApiError,
    OpusConnectionError,
    OpusNotReadyError,
    OpusRateLimitedError,
    OpusTokenExpiredError,
)
from ..const import CONF_EAG_ID, DOMAIN
from ..coordinator import OpusGreenNetCoordinator, mask_gateway_identifiers
from . import gateway_engine
from .errors import async_error_text
from .saved_device import (
    async_places,
    async_present_devices,
    saved_devices,
    saved_values,
    source_eurid,
    unknown_receivers,
)
from .store import (
    FOLDER,
    MIN_PASSWORD_LENGTH,
    PARTIAL,
    BackupFileError,
    BackupStore,
    encrypt,
    firmware_mark,
    parse_gateway_backup,
)
from .texts import tr

_LOGGER = logging.getLogger(__name__)

MAX_LINES = 10_000
NOTIFY_SECONDS = 0.2
RADIO_PATHS: dict[str, Callable[..., Awaitable[Any]]] = {
    "calendar": OpusGreenNetCoordinator.async_get_device_calendar,
    "configuration": OpusGreenNetCoordinator.async_get_device_configuration,
    "linkTables": OpusGreenNetCoordinator.async_get_device_link_tables,
    "repeaterState": OpusGreenNetCoordinator.async_get_repeater_state,
}

type JobResult = dict[str, Any]
type Say = Callable[[str], None]


class JobError(Exception):
    """A job cannot start or finish; the text is meant for the user."""


def _no_answer(err: Exception) -> bool:
    """Tell a request without any answer from one the gateway refused."""
    cause = err if isinstance(err, OpusApiError) else err.__cause__
    return isinstance(cause, OpusConnectionError)


def _left_unanswered(err: Exception) -> bool:
    """Tell a read the gateway never answered from one it turned down at once.

    An expired token, a login that has to wait and a gateway that is starting
    are answers. They say nothing about the device that was asked.
    """
    cause = err if isinstance(err, OpusApiError) else err.__cause__
    return _no_answer(err) and not isinstance(
        cause, (OpusTokenExpiredError, OpusRateLimitedError, OpusNotReadyError)
    )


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
            if _left_unanswered(err):
                raise gateway_engine.GatewayNoAnswerError(text) from err
            raise gateway_engine.GatewayError(text) from err

    async def _offline(self, err: Exception) -> bool:
        """Tell a gateway that is gone from a device that did not answer."""
        coordinator = self._coordinator
        if not coordinator.available or coordinator.outages != self._outages:
            # Also if it is back already: it has restarted meanwhile.
            return True
        if not _no_answer(err):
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


class BackupManager:
    """Everything the page can do."""

    def __init__(self, hass: HomeAssistant) -> None:
        """Prepare the store; nothing is written before the first backup."""
        self.hass = hass
        self.store = BackupStore(Path(hass.config.path(FOLDER)))
        self.job: dict[str, Any] | None = None
        self._task: asyncio.Task[None] | None = None
        self._listeners: set[Callable[[], None]] = set()
        self._notify_handle: asyncio.TimerHandle | None = None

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
        """Whether a job is running."""
        return self.job is not None and self.job["state"] == "running"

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
            }
            for entry in self.hass.config_entries.async_entries(
                DOMAIN, include_ignore=False, include_disabled=False
            )
        ]

    async def async_info(self) -> dict[str, Any]:
        """Return everything the page shows besides the job."""
        return {
            "gateways": self.gateways(),
            "backups": await self.async_executor(self.store.describe_all),
            "folder": str(self.store.folder),
            "min_password_length": MIN_PASSWORD_LENGTH,
        }

    # -- jobs ----------------------------------------------------------------

    @callback
    def _start(
        self,
        kind: str,
        work: Callable[[Say], Awaitable[JobResult]],
    ) -> str:
        if self.running:
            raise JobError(
                tr("Something is already running. Wait until it has finished.")
            )
        job: dict[str, Any] = {
            "id": uuid4().hex,
            "kind": kind,
            "state": "running",
            "started_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "lines": [],
            "result": None,
            "error": None,
        }
        self.job = job
        # Owned by Home Assistant, not by the browser: closing the page or
        # losing the connection does not stop a backup halfway.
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
            self._notify_soon()

        try:
            job["result"] = _sendable(await work(say))
            job["state"] = "done"
        except (
            JobError,
            BackupFileError,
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
                reader, radio=radio, progress=say, places=places
            )
            # Also known when the gateway did not deliver its own information.
            backup["eurid"] = coordinator.eag_id
            partial = backup["interrupted"] is not None

            def save() -> str:
                # Half of an emoji in a name must not cost the whole backup.
                data = json.dumps(backup, ensure_ascii=False).encode(errors="replace")
                mark = firmware_mark(gateway_engine.firmware(backup))
                return self.store.write(
                    encrypt(data, password), mark=mark + (PARTIAL if partial else "")
                )

            backup_id = await self.async_executor(save)
            summary = gateway_engine.summary(backup, places)
            for line in summary:
                say(line)
            return {
                "backup_id": backup_id,
                "errors": len(backup["errors"]),
                "partial": partial,
                "outcome": gateway_engine.report(backup)[0],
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

    @callback
    def _gateway_mask(self, *others: str | None) -> Callable[[str], str]:
        """Return what hides the gateways' IDs, which are their passwords.

        That is all that are set up here, and ``others``: where a backup came from,
        and what could be a gateway.
        """
        entries = self.hass.config_entries.async_entries(DOMAIN)
        hidden = [*others, *(entry.data.get(CONF_EAG_ID) for entry in entries)]
        return lambda text: mask_gateway_identifiers(text, *hidden)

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
            # A button may only be known here, a deleted device only in the backup.
            labels = dict.fromkeys(places, "")
            labels |= {
                key: gateway_engine.place_text(device.name, device.location) or ""
                for key, device in found.items()
            }
            labels |= {
                key: label
                for key, place in places.items()
                if (label := gateway_engine.place_text(*place))
            }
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
        await self.async_executor(self.store.delete, backup_id)

    async def async_import(self, data: bytes, name: str = "") -> str:
        """Store an uploaded backup file; its name may tell when it was made."""
        return await self.async_executor(self.store.import_file, data, name)
