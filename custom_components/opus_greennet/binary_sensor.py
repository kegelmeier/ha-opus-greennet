"""Binary sensor platform for Opus GreenNet Bridge integration."""

from __future__ import annotations

from collections.abc import Callable
from functools import partial
from typing import Final

from homeassistant.components.binary_sensor import BinarySensorEntity
from homeassistant.components.binary_sensor.const import BinarySensorDeviceClass
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import STATE_ON, EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import (
    ExtraStoredData,
    RestoredExtraData,
    RestoreEntity,
)

from . import OpusGreenNetConfigEntry
from .binary_sensor_descriptions import (
    BINARY_SENSOR_DESCRIPTIONS,
    OpusBinarySensorDescription,
)
from .const import CONF_EAG_ID, DEFAULT_CHANNEL
from .coordinator import (
    SIGNAL_DEVICE_DISCOVERED,
    SIGNAL_DEVICE_REMOVED,
    OpusGreenNetCoordinator,
)
from .enocean_device import EnOceanChannel, EnOceanDevice
from .entity import OpusGreenNetEntity

# Binary sensor state is pushed by the coordinator.
PARALLEL_UPDATES = 0


# Boolean channel states exposed by OpusGreenNetStateBinarySensor.
BOOLEAN_CHANNEL_STATES: Final[dict[str, Callable[[EnOceanChannel], bool | None]]] = {
    "motion": lambda channel: channel.motion,
    "mechanics_fault": lambda channel: channel.mechanics_fault,
    "smoke_alarm": lambda channel: channel.smoke_alarm,
    "battery_low": lambda channel: channel.battery_low,
    # LOCK device class: on = unlocked.
    "bolt_unlocked": lambda channel: (
        None if channel.is_locked is None else not channel.is_locked
    ),
}

# What is saved of an alarm, and the attribute while it is shown from before.
KEPT_ALARM: Final = "alarm"
ATTR_FROM_BEFORE_RESTART: Final = "from_before_restart"


async def async_setup_entry(
    hass: HomeAssistant,
    entry: OpusGreenNetConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Opus GreenNet binary sensors from a config entry."""
    coordinator = entry.runtime_data.coordinator
    gateway_device_id = entry.runtime_data.gateway_device_id
    eag_id = entry.data[CONF_EAG_ID]
    added_unique_ids: set[str] = set()
    submitted: dict[str, dict[str, OpusGreenNetBaseBinarySensor]] = {}
    removing: set[str] = set()
    rediscovered: dict[str, EnOceanDevice] = {}

    async def async_finish_removal(entity: OpusGreenNetBaseBinarySensor) -> None:
        # HA invokes on-remove callbacks before completing state removal. Its
        # public removal coroutine joins the in-progress removal future.
        if getattr(entity, "hass", None) is not None:
            await entity.async_remove()
        async_removed(entity)

    @callback
    def async_removing(entity: OpusGreenNetBaseBinarySensor) -> None:
        if (
            entity._device.device_id in removing
            and entry.state is ConfigEntryState.LOADED
        ):
            entry.async_create_background_task(
                hass,
                async_finish_removal(entity),
                "opus binary sensor removal",
                eager_start=False,
            )

    @callback
    def async_removed(entity: OpusGreenNetBaseBinarySensor) -> None:
        """Release a reservation only after the old live entity finishes removal."""
        device_id = entity._device.device_id
        tracked = submitted.get(device_id, {})
        unique_id = entity.unique_id
        if (
            device_id not in removing
            or unique_id is None
            or tracked.get(unique_id) is not entity
        ):
            return
        tracked.pop(unique_id)
        added_unique_ids.discard(unique_id)
        if not tracked:
            submitted.pop(device_id, None)
            removing.discard(device_id)
            pending = rediscovered.pop(device_id, None)
            if pending is not None and entry.state is ConfigEntryState.LOADED:
                async_add_binary_sensors(pending)

    @callback
    def async_add_new(entities: list[OpusGreenNetBaseBinarySensor]) -> None:
        new_entities = []
        for entity in entities:
            unique_id = entity.unique_id
            if unique_id is None:
                raise ValueError("OPUS binary sensors require a unique ID")
            if unique_id in added_unique_ids:
                continue
            added_unique_ids.add(unique_id)
            submitted.setdefault(entity._device.device_id, {})[unique_id] = entity
            entity.async_on_remove(partial(async_removing, entity))
            new_entities.append(entity)
        if new_entities:
            async_add_entities(new_entities)

    @callback
    def async_forget(device_id: str) -> None:
        tracked = submitted.get(device_id)
        if not tracked:
            return
        removing.add(device_id)
        for entity in list(tracked.values()):
            # Disabled entries have no live entity to remove. Entries pending
            # submission without a hass also have no old runtime listeners/state.
            if getattr(entity, "hass", None) is None or not entity.enabled:
                async_removed(entity)

    entry.async_on_unload(
        async_dispatcher_connect(
            hass, f"{SIGNAL_DEVICE_REMOVED}_{eag_id}", async_forget
        )
    )

    @callback
    def async_add_binary_sensors(device: EnOceanDevice) -> None:
        """Add binary sensor entities for a discovered device."""
        if device.device_id in removing:
            rediscovered[device.device_id] = device
            return
        entities: list[OpusGreenNetBaseBinarySensor] = []

        if device.is_presence_detector or device.is_opus_motion_detector:
            entities.append(
                OpusGreenNetStateBinarySensor(
                    coordinator,
                    eag_id,
                    gateway_device_id,
                    device,
                    "motion",
                    "motion",
                    BinarySensorDeviceClass.MOTION,
                )
            )

        if device.is_window_handle:
            entities.extend(
                OpusGreenNetHandlePositionSensor(
                    coordinator, eag_id, gateway_device_id, device, position
                )
                for position in ("open", "tilted", "closed")
            )
            if device.has_autolock:
                # Lock-bolt the handle reports; the lock entity is the stored
                # answer to its unlock request.
                entities.append(
                    OpusGreenNetStateBinarySensor(
                        coordinator,
                        eag_id,
                        gateway_device_id,
                        device,
                        "lock_bolt",
                        "bolt_unlocked",
                        BinarySensorDeviceClass.LOCK,
                        entity_category=EntityCategory.DIAGNOSTIC,
                    )
                )
                # Mechanics fault (Mechanik-Fehler) serves troubleshooting: a
                # diagnostic entity, disabled only for NEW registry entries.
                entities.append(
                    OpusGreenNetStateBinarySensor(
                        coordinator,
                        eag_id,
                        gateway_device_id,
                        device,
                        "mechanics_fault",
                        "mechanics_fault",
                        BinarySensorDeviceClass.PROBLEM,
                        entity_category=EntityCategory.DIAGNOSTIC,
                        enabled_by_default=False,
                    )
                )

        if device.is_smoke_detector:
            for entity_class, suffix, attr, device_class in (
                (
                    OpusGreenNetSmokeSensor,
                    "smoke_alarm",
                    "smoke_alarm",
                    BinarySensorDeviceClass.SMOKE,
                ),
                (
                    OpusGreenNetStateBinarySensor,
                    "battery_low",
                    "battery_low",
                    BinarySensorDeviceClass.BATTERY,
                ),
            ):
                entities.append(
                    entity_class(
                        coordinator,
                        eag_id,
                        gateway_device_id,
                        device,
                        suffix,
                        attr,
                        device_class,
                    )
                )

        entities.extend(
            (
                OpusGreenNetWaterSensor
                if description.key == "liquid_detected"
                else OpusGreenNetDescriptiveBinarySensor
            )(coordinator, eag_id, gateway_device_id, device, description)
            for description in BINARY_SENSOR_DESCRIPTIONS
            if description.applies_to(device)
        )
        async_add_new(entities)

    # Listen for new device discoveries
    entry.async_on_unload(
        async_dispatcher_connect(
            hass,
            f"{SIGNAL_DEVICE_DISCOVERED}_{eag_id}",
            async_add_binary_sensors,
        )
    )

    # Add entities for already discovered devices
    for device in coordinator.devices.values():
        async_add_binary_sensors(device)


class OpusGreenNetBaseBinarySensor(OpusGreenNetEntity, BinarySensorEntity):
    """Base class for Opus GreenNet binary sensors."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: OpusGreenNetCoordinator,
        eag_id: str,
        gateway_device_id: str,
        device: EnOceanDevice,
        suffix: str,
        translation_key: str,
    ) -> None:
        """Initialize the binary sensor."""
        super().__init__(coordinator, eag_id, gateway_device_id, device)
        self._attr_unique_id = f"{eag_id}_{device.device_id}_{suffix}"
        self._attr_translation_key = translation_key


class OpusGreenNetDescriptiveBinarySensor(OpusGreenNetBaseBinarySensor):
    """A described sensor using the shared availability and update lifecycle."""

    def __init__(
        self,
        coordinator: OpusGreenNetCoordinator,
        eag_id: str,
        gateway_device_id: str,
        device: EnOceanDevice,
        description: OpusBinarySensorDescription,
    ) -> None:
        """Initialize the sensor from its description."""
        super().__init__(
            coordinator,
            eag_id,
            gateway_device_id,
            device,
            description.key,
            description.translation_key,
        )
        self._opus_description = description
        self._attr_device_class = description.device_class
        self._attr_entity_category = description.entity_category
        self._attr_entity_registry_enabled_default = description.enabled_by_default

    @property
    def is_on(self) -> bool | None:
        """Return the value the description reads from the device."""
        return self._opus_description.value_fn(self._device)


class OpusGreenNetStateBinarySensor(OpusGreenNetBaseBinarySensor):
    """A parsed optional boolean reported by an EnOcean sensor."""

    def __init__(
        self,
        coordinator: OpusGreenNetCoordinator,
        eag_id: str,
        gateway_device_id: str,
        device: EnOceanDevice,
        suffix: str,
        attr_name: str,
        device_class: BinarySensorDeviceClass | None,
        *,
        entity_category: EntityCategory | None = None,
        enabled_by_default: bool = True,
    ) -> None:
        """Initialize the sensor for one reported boolean."""
        super().__init__(coordinator, eag_id, gateway_device_id, device, suffix, suffix)
        # Typed accessor instead of getattr(); an unknown name fails at setup.
        self._read_state = BOOLEAN_CHANNEL_STATES[attr_name]
        self._attr_device_class = device_class
        # Registry metadata only. HA applies enabled_by_default solely when it
        # creates a registry entry; existing user enablement is never changed.
        self._attr_entity_category = entity_category
        self._attr_entity_registry_enabled_default = enabled_by_default

    @property
    def is_on(self) -> bool | None:
        """Return unknown until a valid state has been received."""
        channel = self._device.channels.get(DEFAULT_CHANNEL)
        return self._read_state(channel) if channel is not None else None


class _KeptAlarm(OpusGreenNetBaseBinarySensor, RestoreEntity):
    """Keep a reported alarm over a restart until the sensor reports again.

    The sensors send when something changes, so after a restart or a reload
    nothing tells that the alarm is still there. Only an alarm is kept: that
    there was none before says nothing about now.
    """

    _kept = False
    _read_alarm: Callable[[EnOceanChannel], bool | None]

    async def async_added_to_hass(self) -> None:
        """Take the alarm from before the restart."""
        await super().async_added_to_hass()
        if (extra := await self.async_get_last_extra_data()) is not None:
            self._kept = extra.as_dict().get(KEPT_ALARM) is True
        elif (last := await self.async_get_last_state()) is not None:
            self._kept = last.state == STATE_ON
        self._async_drop_if_reported()

    @callback
    def async_entity_id_changed(self, old_entity_id: str) -> None:
        """Keep running under the new entity ID; nothing here depends on it."""
        super().async_entity_id_changed(old_entity_id)

    @property
    def extra_restore_state_data(self) -> ExtraStoredData:
        """Save the alarm itself: the state says nothing during an outage."""
        return RestoredExtraData({KEPT_ALARM: self.is_on is True})

    @callback
    def _async_drop_if_reported(self) -> None:
        channel = self._device.channels.get(DEFAULT_CHANNEL)
        if channel is not None and self._read_alarm(channel) is not None:
            self._kept = False

    @callback
    def _handle_state_update(self, device: EnOceanDevice) -> None:
        """Believe the sensor as soon as it reports."""
        self._device = device
        self._async_drop_if_reported()
        super()._handle_state_update(device)

    @property
    def is_on(self) -> bool | None:
        """Return what the sensor reported, or the kept alarm."""
        return True if self._kept else super().is_on

    @property
    def extra_state_attributes(self) -> dict[str, bool] | None:
        """Tell that the sensor has not reported since the restart."""
        return {ATTR_FROM_BEFORE_RESTART: True} if self._kept else None


class OpusGreenNetSmokeSensor(_KeptAlarm, OpusGreenNetStateBinarySensor):
    """The smoke alarm of a smoke detector."""

    _read_alarm = staticmethod(BOOLEAN_CHANNEL_STATES["smoke_alarm"])


class OpusGreenNetWaterSensor(_KeptAlarm, OpusGreenNetDescriptiveBinarySensor):
    """The water alarm of a leak sensor."""

    _read_alarm = staticmethod(lambda channel: channel.liquid_detected)


class OpusGreenNetHandlePositionSensor(OpusGreenNetBaseBinarySensor):
    """Expose one handle position without implying a window-sash measurement."""

    def __init__(
        self,
        coordinator: OpusGreenNetCoordinator,
        eag_id: str,
        gateway_device_id: str,
        device: EnOceanDevice,
        position: str,
    ) -> None:
        """Initialize the sensor for one handle position."""
        suffix = "handle_tilt" if position == "tilted" else f"handle_{position}"
        super().__init__(coordinator, eag_id, gateway_device_id, device, suffix, suffix)
        self._position = position
        # The handle sensor shows the position; these binary sensors serve
        # automations (e.g. window contacts): diagnostic, enabled and visible.
        self._attr_entity_category = EntityCategory.DIAGNOSTIC
        # WINDOW displays ON as open, so it must not be used for ON-means-closed.
        self._attr_device_class = (
            BinarySensorDeviceClass.WINDOW if position != "closed" else None
        )

    @property
    def is_on(self) -> bool | None:
        """Derive every indication from the same normalized position."""
        channel = self._device.channels.get(DEFAULT_CHANNEL)
        if channel is None or channel.handle_state is None:
            return None
        return channel.handle_state == self._position
