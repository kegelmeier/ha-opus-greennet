"""HOPPE SecureConnect AutoLock (D2-06-40) as a lock entity.

The handle sleeps between uses. When its button is pressed it asks the
gateway whether it may be unlocked (``unlock = requested``). The gateway
answers with the target state stored for the handle: ``allowed`` (the button
lights green and the handle can be turned) or ``notAllowed`` (red, the handle
stays locked). Locking and unlocking in Home Assistant set that stored answer
(the gateway acknowledges with status 202). The lock-bolt the handle reports
is a separate binary sensor.
"""

import asyncio
import logging
from typing import Any

from homeassistant.components.lock import LockEntity
from homeassistant.components.lock.const import LockEntityFeature
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import OpusGreenNetConfigEntry
from .const import CONF_EAG_ID, DEFAULT_CHANNEL, log_text
from .coordinator import (
    SIGNAL_DEVICE_DISCOVERED,
    SIGNAL_DEVICE_REMOVED,
    OpusGreenNetCoordinator,
    request_error,
)
from .enocean_device import EnOceanDevice
from .entity import OpusGreenNetEntity, migrate_legacy_entity_suffix

_LOGGER = logging.getLogger(__name__)

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: OpusGreenNetConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Add lock entities for AutoLock handles only."""
    coordinator = entry.runtime_data.coordinator
    eag_id = entry.data[CONF_EAG_ID]
    added_devices: set[str] = set()

    @callback
    def async_add_lock(device: EnOceanDevice) -> None:
        if device.has_autolock and device.device_id not in added_devices:
            migrate_legacy_entity_suffix(
                hass,
                entry.entry_id,
                "lock",
                f"{eag_id}_{device.device_id}",
                "window_handle_lock",
                "autolock",
            )
            added_devices.add(device.device_id)
            async_add_entities(
                [
                    OpusGreenNetAutoLock(
                        coordinator,
                        eag_id,
                        entry.runtime_data.gateway_device_id,
                        device,
                    )
                ]
            )

    entry.async_on_unload(
        async_dispatcher_connect(
            hass, f"{SIGNAL_DEVICE_REMOVED}_{eag_id}", added_devices.discard
        )
    )
    entry.async_on_unload(
        async_dispatcher_connect(
            hass, f"{SIGNAL_DEVICE_DISCOVERED}_{eag_id}", async_add_lock
        )
    )
    for device in coordinator.devices.values():
        async_add_lock(device)


# Quickly repeated lock/unlock requests settle this long; only the last one
# is sent to the gateway.
LOCK_SETTLE_SECONDS = 10.0


class OpusGreenNetAutoLock(OpusGreenNetEntity, LockEntity):
    """Locked = the gateway denies the handle's next unlock request."""

    _attr_translation_key = "autolock"
    _attr_supported_features = LockEntityFeature(0)

    def __init__(
        self,
        coordinator: OpusGreenNetCoordinator,
        eag_id: str,
        gateway_device_id: str,
        device: EnOceanDevice,
    ) -> None:
        """Initialize the lock."""
        super().__init__(coordinator, eag_id, gateway_device_id, device)
        self._attr_unique_id = f"{eag_id}_{device.device_id}_autolock"
        # Answer requested in Home Assistant but not sent yet (settling).
        self._desired: bool | None = None
        self._requests = 0
        # Set when the integration is unloaded: nothing can be sent any more.
        self._unloading = asyncio.Event()

    @property
    def is_locking(self) -> bool:
        """Return whether a lock request is settling."""
        return self._desired is False

    @property
    def is_unlocking(self) -> bool:
        """Return whether an unlock request is settling."""
        return self._desired is True

    @property
    def is_locked(self) -> bool | None:
        """Return whether the stored answer denies unlocking."""
        channel = self._device.channels.get(DEFAULT_CHANNEL)
        if channel is None or channel.unlock_allowed is None:
            return None
        return not channel.unlock_allowed

    @property
    def extra_state_attributes(self) -> dict[str, bool] | None:
        """Show the reported lock-bolt and a pending unlock request."""
        channel = self._device.channels.get(DEFAULT_CHANNEL)
        if channel is None:
            return None
        attributes = {
            name: value
            for name, value in (
                ("bolt_locked", channel.is_locked),
                ("unlock_requested", channel.unlock_request),
            )
            if value is not None
        }
        return attributes or None

    async def _async_answer(self, allowed: bool) -> None:
        """Send the last of quickly repeated requests only.

        The gateway queues every answer for the sleeping handle; after quick
        changes (lock, unlock, lock, ...) the handle may receive an earlier
        one first and stay locked although the stored answer is "allowed".
        Requests therefore settle for ``LOCK_SETTLE_SECONDS``: a newer
        request replaces an older one before anything is sent. The last one
        is always sent, also when it equals the stored answer, so repeating
        it can correct a handle that received an outdated answer.

        A request that is still settling when the integration is unloaded is not
        sent later: whoever asked is told, because the door stays as it was.
        """
        self._requests += 1
        request = self._requests
        self._desired = allowed
        self.async_write_ha_state()
        try:
            await self._async_settle()
            if request != self._requests:
                return  # replaced by a newer request
            await self._coordinator.async_set_handle_unlock(
                self._device.device_id, allowed=allowed
            )
        finally:
            if request == self._requests:
                self._desired = None
                self.async_write_ha_state()

    async def _async_settle(self) -> None:
        """Wait for a newer request; raise if this one cannot be sent any more."""
        try:
            async with asyncio.timeout(LOCK_SETTLE_SECONDS):
                await self._unloading.wait()
        except TimeoutError:
            return
        _LOGGER.warning(
            "A request for the handle %s was not sent: the integration was "
            "unloaded before",
            log_text(self._device.friendly_id),
        )
        raise request_error("answer_not_sent", self._device.device_id)

    @callback
    def async_entity_id_changed(self, old_entity_id: str) -> None:
        """Keep running under the new entity ID, with a request that settles."""
        super().async_entity_id_changed(old_entity_id)

    async def async_will_remove_from_hass(self) -> None:
        """Tell a settling request that it cannot be sent any more."""
        await super().async_will_remove_from_hass()
        entry = self.platform.config_entry
        if entry is None or entry.state is not ConfigEntryState.LOADED:
            self._unloading.set()

    async def async_lock(self, **kwargs: Any) -> None:
        """Deny unlocking (answer ``notAllowed``)."""
        await self._async_answer(False)

    async def async_unlock(self, **kwargs: Any) -> None:
        """Allow unlocking (answer ``allowed``)."""
        await self._async_answer(True)
