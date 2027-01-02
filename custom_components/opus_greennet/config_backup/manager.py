"""Runs one backup job at a time and keeps its output for the page."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable, Iterable, Mapping
from contextvars import copy_context
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from time import monotonic
from typing import Any
from uuid import uuid4

from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_HOST
from homeassistant.core import HomeAssistant, callback

from ..api import (
    REQUEST_TIMEOUT,
    OpusApiError,
    OpusConnectionError,
)
from ..const import CONF_EAG_ID, DOMAIN
from ..coordinator import OpusGreenNetCoordinator, mask_gateway_identifiers
from ..write_access import setting_writes_allowed
from . import gateway_engine, gateway_restore
from .errors import async_error_text, left_unanswered, no_answer
from .gateway_engine import source_eurid
from .open_parts import OpenParts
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
    BackupFileError,
    BackupStore,
    encrypt,
    firmware_mark,
    parse_gateway_backup,
)
from .texts import BAD, GOOD, LANGUAGE, WARN, tr

_LOGGER = logging.getLogger(__name__)

MAX_LINES = 10_000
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
    Callable[[str], str],  # hides the IDs of the gateways
]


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


def _open_lines(plan: gateway_restore.DevicePlan) -> list[str]:
    """Name for the log what stays open because it could not be read."""
    return [tr("Still open: {reason}", reason=text) for text in plan.open.values()]


def _say_plan(say: Say, plan: gateway_restore.DevicePlan) -> None:
    """Write what a check has found about one device to the log."""
    for line in plan.changes.values():
        say(f"  {line}")
    for line in (*plan.manual.values(), *_open_lines(plan)):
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
        # The last gateway check: (job ID, entry ID, time, devices with plan).
        self._gateway_check: GatewayCheck | None = None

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

    async def async_info(self) -> dict[str, Any]:
        """Return everything the page shows besides the job."""
        return {
            "gateways": self.gateways(),
            "backups": (backups := await self.async_executor(self.store.describe_all)),
            "open": await self.open_parts.async_all(backup["id"] for backup in backups),
            "folder": str(self.store.folder),
            "min_password_length": MIN_PASSWORD_LENGTH,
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
                    encrypt(data, password), mark=mark + (PARTIAL if partial else "")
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

        def load() -> tuple[dict[str, SavedDevice], str | None, str | None]:
            backup = parse_gateway_backup(self.store.read(backup_id), password)
            firmware = gateway_engine.firmware(backup)
            return saved_devices(backup), source_eurid(backup), firmware

        async def work(say: Say) -> JobResult:
            self._gateway_check = None
            saved, source, firmware = await self.async_executor(load)
            present = await self._async_gateway_call(
                coordinator, async_present_devices(coordinator)
            )
            # Kept for the restore: writing a name can change one of them.
            places = async_places(self.hass, self._entry_of(source) or entry_id)
            labels = dict.fromkeys(present, "") | device_labels(saved, places)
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
                    coordinator, device, now, label=label, labels=labels
                )
                plan.title, plan.place = restore_title(device, places)
                await self.open_parts.async_checked(backup_id, entry_id, plan)
                planned.append((device, plan))
                _say_plan(lambda line: say(mask(line)), plan)
            assert self.job is not None
            self._gateway_check = (
                self.job["id"],
                entry_id,
                monotonic(),
                planned,
                missing,
                LANGUAGE.get(),
                backup_id,
                mask,
            )
            return {
                "entry_id": entry_id,
                "devices": [_masked(plan.as_dict(), mask) for _, plan in planned],
                "missing": missing,
                # Also for a file whose name does not tell it.
                "firmware": firmware,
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
        moved since the check, that device is left alone.
        """
        check = self._gateway_check
        if (
            check is None
            or check[0] != check_id
            or monotonic() - check[2] > CHECK_SECONDS
        ):
            raise JobError(tr("Please check first, then write back."))
        _, entry_id, _, planned, missing, language, backup_id, mask = check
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
            self._gateway_check = None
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
                    for _, plan in planned
                    if plan.changes
                },
            )
            results = []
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
            return {"devices": results, "missing": missing}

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
        if now.errors or (now.writes, now.changes) != (shown.writes, shown.changes):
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
            labels = device_labels(found, places)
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
        self._gateway_check = None
        self._deleting = True
        await asyncio.shield(self.hass.async_create_task(delete()))

    async def async_import(self, data: bytes, name: str = "") -> str:
        """Store an uploaded backup file; its name may tell when it was made."""
        return await self.async_executor(self.store.import_file, data, name)
