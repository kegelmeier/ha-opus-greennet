"""Remembers which parts of a device have not arrived when it was brought back.

An actuator at the edge of the radio range often answers hours later, and a restart
can cut off the writing. Until then the page names what is still to be written, also
after a restart. Only the ID of the device and the parts are kept, no value of the
backup.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.storage import Store

from ..const import DOMAIN
from .gateway_restore import DevicePlan, part_of

_LOGGER = logging.getLogger(__name__)

# The parts by config entry of the gateway and device ID.
type OpenDevices = dict[str, dict[str, list[str]]]


class OpenParts:
    """Open parts by backup, gateway and device."""

    def __init__(self, hass: HomeAssistant) -> None:
        """Prepare the file; it is read when it is needed first."""
        self._hass = hass
        self._store: Store[dict[str, OpenDevices]] = Store(
            hass, 1, f"{DOMAIN}.open_parts"
        )
        self._data: dict[str, OpenDevices] | None = None

    async def _async_load(self) -> dict[str, OpenDevices]:
        if self._data is None:
            try:
                loaded = await self._store.async_load() or {}
            except HomeAssistantError as err:
                # Only reminders: the backups must stay within reach.
                _LOGGER.warning("The list of open parts cannot be read: %s", err)
                loaded = {}
            # Two callers can have waited for the file.
            if self._data is None:
                self._data = loaded
        return self._data

    async def async_all(self, backup_ids: Iterable[str]) -> dict[str, OpenDevices]:
        """Return what is open for these backups."""
        data = await self._async_load()
        return {key: data[key] for key in backup_ids if key in data}

    def _entries(self, devices: OpenDevices, entry_id: str) -> list[str]:
        """Name the entries that stand for this gateway.

        One that is gone counts as well: a gateway that was deleted and added
        again has a new entry.
        """
        entries = self._hass.config_entries.async_entries(
            DOMAIN, include_ignore=False, include_disabled=False
        )
        # Like the list of gateways on the page.
        others = {entry.entry_id for entry in entries} - {entry_id}
        return [key for key in devices if key not in others]

    async def _async_before(
        self, backup_id: str, entry_id: str, device_id: str
    ) -> set[str]:
        devices = (await self._async_load()).get(backup_id, {})
        entries = self._entries(devices, entry_id)
        return {part for key in entries for part in devices[key].get(device_id, ())}

    async def async_set(
        self, backup_id: str, entry_id: str, device_id: str, parts: Iterable[str]
    ) -> None:
        """Remember the open parts of a device; none means that it is done."""
        data = await self._async_load()
        devices = data.get(backup_id, {})
        before = {key: dict(value) for key, value in devices.items()}
        for key in self._entries(devices, entry_id):
            devices[key].pop(device_id, None)
        if parts := sorted(parts):
            devices.setdefault(entry_id, {})[device_id] = parts
        devices = {key: value for key, value in devices.items() if value}
        if devices == before:
            return
        if devices:
            data[backup_id] = devices
        else:
            del data[backup_id]
        await self._store.async_save(data)

    async def async_add(
        self, backup_id: str, entry_id: str, waiting: Mapping[str, Iterable[str]]
    ) -> None:
        """Remember what is about to be written, by device ID.

        Before the first write: what a restart or a power cut leaves out would
        otherwise be named nowhere.
        """
        data = await self._async_load()
        if waiting := {key: parts for key, parts in waiting.items() if parts}:
            devices = data.setdefault(backup_id, {}).setdefault(entry_id, {})
            for key, parts in waiting.items():
                devices[key] = sorted({*devices.get(key, ()), *parts})
            await self._store.async_save(data)

    async def async_forget(self, backup_id: str, devices: Iterable[str]) -> None:
        """Give up on these devices of a backup, whatever gateway they are on."""
        data = await self._async_load()
        given_up = set(devices)
        if backup_id not in data:
            return
        left = {
            entry_id: {k: v for k, v in parts.items() if k not in given_up}
            for entry_id, parts in data[backup_id].items()
        }
        if left := {key: value for key, value in left.items() if value}:
            data[backup_id] = left
        else:
            del data[backup_id]
        await self._store.async_save(data)

    async def async_taken_back(self, backup_id: str, entry_id: str) -> None:
        """Forget what is open on this gateway: the user has undone the writing."""
        data = await self._async_load()
        devices = data.get(backup_id, {})
        if not (entries := self._entries(devices, entry_id)):
            return
        for key in entries:
            del devices[key]
        if not devices:
            del data[backup_id]
        await self._store.async_save(data)

    async def async_checked(
        self, backup_id: str, entry_id: str, plan: DevicePlan
    ) -> None:
        """Remember what a check could not read.

        A part that was open and can be read now stays open until it is written.
        """
        if plan.errors:
            return
        waiting = {part_of(change) for change in plan.changes}
        await self.async_written(
            backup_id, entry_id, plan.device_id.upper(), plan.open, waiting
        )

    async def async_written(
        self,
        backup_id: str,
        entry_id: str,
        device_id: str,
        left: Iterable[str],
        unsure: set[str],
    ) -> None:
        """Remember what is open; what was open before only goes when it is done."""
        before = await self._async_before(backup_id, entry_id, device_id)
        await self.async_set(
            backup_id, entry_id, device_id, {*left, *(before & unsure)}
        )

    async def async_clear(self, backup_id: str) -> None:
        """Forget a backup."""
        data = await self._async_load()
        if data.pop(backup_id, None) is not None:
            await self._store.async_save(data)
