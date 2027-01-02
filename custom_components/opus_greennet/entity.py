"""Shared entities for the Opus GreenNet Bridge integration."""

from __future__ import annotations

import logging
from collections.abc import Hashable, Mapping
from typing import Final

from homeassistant.core import Context, HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.entity_registry import EntityRegistry

from .const import DOMAIN, ISSUE_DATA_CONFIG_ENTRY_ID, log_text
from .coordinator import (
    COMMANDED_BY_HAND,
    SIGNAL_AVAILABILITY_UPDATE,
    SIGNAL_DEVICE_STATE_UPDATE,
    OpusGreenNetCoordinator,
)
from .diagnostics import log_entity_state_write
from .enocean_device import EnOceanDevice

_LOGGER = logging.getLogger(__name__)

# Repair issue raised once when the migration removes a duplicate beta entity.
ISSUE_DUPLICATE_BETA_ENTITY: Final = "duplicate_beta_entity"
# Repair issue shown while an entry's gateway address is outside the local
# network (the entry keeps working; the gateway has no TLS).
ISSUE_NON_LOCAL_ADDRESS: Final = "non_local_gateway_address"
# Repair issue shown while an entry still uses plain HTTP although its gateway
# reports firmware 2.x, whose old HTTP port goes away with a firmware update.
ISSUE_LEGACY_PORT_SUNSET: Final = "legacy_port_sunset"
# Issue data key linking an issue to the config entry that raised it
# (``ISSUE_DATA_CONFIG_ENTRY_ID``, defined in const and imported here).


def freeze_projection(value: object) -> Hashable:
    """Return an immutable, order-independent copy for change comparison."""
    if isinstance(value, Mapping):
        return tuple(
            sorted(
                ((str(key), freeze_projection(item)) for key, item in value.items()),
                key=lambda pair: pair[0],
            )
        )
    if isinstance(value, list | tuple):
        return tuple(freeze_projection(item) for item in value)
    if isinstance(value, set | frozenset):
        return frozenset(freeze_projection(item) for item in value)
    # An unknown unhashable value is replaced by a fresh object that never
    # compares equal, so the entity writes (fail-open).
    return value if isinstance(value, Hashable) else object()


@callback
def migrate_legacy_entity_suffix(
    hass: HomeAssistant,
    config_entry_id: str,
    entity_domain: str,
    device_prefix: str,
    legacy_suffix: str,
    current_suffix: str,
) -> None:
    """Preserve fork entity IDs and settings while adopting upstream unique IDs."""
    registry = er.async_get(hass)
    legacy_id = registry.async_get_entity_id(
        entity_domain, DOMAIN, f"{device_prefix}_{legacy_suffix}"
    )
    if legacy_id is None:
        return
    legacy = registry.async_get(legacy_id)
    device = dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, device_prefix), config_entry_id
    )
    if (
        legacy is None
        or device is None
        or legacy.config_entry_id != config_entry_id
        or legacy.device_id != device.id
    ):
        return
    current_unique_id = f"{device_prefix}_{current_suffix}"
    current_id = registry.async_get_entity_id(entity_domain, DOMAIN, current_unique_id)
    if current_id is not None:
        current = registry.async_get(current_id)
        if (
            current is None
            or current.config_entry_id != config_entry_id
            or current.device_id != device.id
        ):
            return
        registry.async_remove(current_id)
        _LOGGER.warning(
            "Removed duplicate beta entity %s; preserved %s. Update any dashboard "
            "or automation references to the removed entity ID",
            current_id,
            legacy_id,
        )
        async_create_duplicate_beta_entity_issue(
            hass, config_entry_id, current_id, legacy_id
        )
    registry.async_update_entity(legacy_id, new_unique_id=current_unique_id)


@callback
def async_create_duplicate_beta_entity_issue(
    hass: HomeAssistant,
    config_entry_id: str,
    removed_entity_id: str,
    preserved_entity_id: str,
) -> None:
    """Ask the user to update references to a removed duplicate beta entity.

    The removal happens exactly once, so the issue is persistent: it survives
    restarts until the user confirms it in Repairs or removes the config entry.
    The integration cannot detect whether references were updated, hence the
    confirmation flow. Creating it sends nothing to the gateway or a device.
    """
    ir.async_create_issue(
        hass,
        DOMAIN,
        f"{ISSUE_DUPLICATE_BETA_ENTITY}_{removed_entity_id}",
        data={ISSUE_DATA_CONFIG_ENTRY_ID: config_entry_id},
        is_fixable=True,
        is_persistent=True,
        severity=ir.IssueSeverity.WARNING,
        translation_key=ISSUE_DUPLICATE_BETA_ENTITY,
        translation_placeholders={
            "removed_entity_id": removed_entity_id,
            "preserved_entity_id": preserved_entity_id,
        },
    )


@callback
def async_set_non_local_address_issue(
    hass: HomeAssistant, config_entry_id: str, *, non_local: bool
) -> None:
    """Show or clear the notice for a gateway address outside the local network.

    The issue is not persistent: every setup of the entry decides again, so a
    corrected address clears it with the next load. It is not fixable because
    only the user can choose the new address (Reconfigure). Nothing is sent to
    the gateway.
    """
    issue_id = f"{ISSUE_NON_LOCAL_ADDRESS}_{config_entry_id}"
    if non_local:
        ir.async_create_issue(
            hass,
            DOMAIN,
            issue_id,
            data={ISSUE_DATA_CONFIG_ENTRY_ID: config_entry_id},
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=ISSUE_NON_LOCAL_ADDRESS,
        )
    else:
        ir.async_delete_issue(hass, DOMAIN, issue_id)


@callback
def async_set_legacy_port_sunset_issue(
    hass: HomeAssistant, config_entry_id: str, *, active: bool
) -> None:
    """Show or clear the notice for plain HTTP on a gateway with firmware 2.x.

    Like the notice for a non-local address it is not persistent and not
    fixable: every setup decides again, and only the user can switch the entry
    to HTTPS (Reconfigure). The gateway's version text is not shown in it.
    Nothing is sent to the gateway and nothing is changed in the entry.
    """
    issue_id = f"{ISSUE_LEGACY_PORT_SUNSET}_{config_entry_id}"
    if active:
        ir.async_create_issue(
            hass,
            DOMAIN,
            issue_id,
            data={ISSUE_DATA_CONFIG_ENTRY_ID: config_entry_id},
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=ISSUE_LEGACY_PORT_SUNSET,
        )
    else:
        ir.async_delete_issue(hass, DOMAIN, issue_id)


@callback
def async_delete_config_entry_issues(hass: HomeAssistant, config_entry_id: str) -> None:
    """Delete the repair issues raised for one config entry."""
    registry = ir.async_get(hass)
    for (domain, issue_id), issue in list(registry.issues.items()):
        if (
            domain == DOMAIN
            and issue.data is not None
            and issue.data.get(ISSUE_DATA_CONFIG_ENTRY_ID) == config_entry_id
        ):
            ir.async_delete_issue(hass, DOMAIN, issue_id)


@callback
def migrate_legacy_multichannel_entity(
    entity_registry: EntityRegistry,
    entity_domain: str,
    eag_id: str,
    device: EnOceanDevice,
) -> None:
    """Migrate or remove a stale single-channel registry entry."""
    if device.channel_count <= 1:
        return

    legacy_unique_id = f"{eag_id}_{device.device_id}"
    channel_zero_unique_id = f"{legacy_unique_id}_ch0"
    legacy_entity_id = entity_registry.async_get_entity_id(
        entity_domain, DOMAIN, legacy_unique_id
    )
    if legacy_entity_id is None:
        return

    channel_zero_entity_id = entity_registry.async_get_entity_id(
        entity_domain, DOMAIN, channel_zero_unique_id
    )
    if channel_zero_entity_id is not None:
        entity_registry.async_remove(legacy_entity_id)
        _LOGGER.info(
            "Removed obsolete aggregate entity %s; channel 0 is %s",
            legacy_entity_id,
            channel_zero_entity_id,
        )
        return

    entity_registry.async_update_entity(
        legacy_entity_id,
        new_unique_id=channel_zero_unique_id,
    )
    _LOGGER.info(
        # The unique ID begins with the EURID, the gateway's first password.
        "Migrated legacy entity %s to channel 0 of a device with several",
        legacy_entity_id,
    )


# Highest channel count earlier releases assumed for a D2-01 type.
LEGACY_MAX_CHANNELS: Final = 8
OUTPUT_DOMAINS: Final = ("light", "switch")


@callback
def migrate_output_entities(
    entity_registry: EntityRegistry,
    entity_domain: str,
    eag_id: str,
    device: EnOceanDevice,
) -> None:
    """Adapt switch and light registry entries to the device's real outputs.

    Earlier releases derived type and channel count of D2-01 actuators from
    the EEP number. A single-channel actuator that was created as channel 0
    gets its plain unique ID back, keeping entity ID and settings. Entries of
    channels or of a platform the device does not have are removed only when
    the gateway profile confirmed the outputs; with the EEP fallback they stay,
    so a profile that could not be read once never deletes user settings.
    """
    migrate_legacy_multichannel_entity(entity_registry, entity_domain, eag_id, device)
    base = f"{eag_id}_{device.device_id}"
    count = device.channel_count
    if count == 1:
        channel_zero = entity_registry.async_get_entity_id(
            entity_domain, DOMAIN, f"{base}_ch0"
        )
        if (
            channel_zero is not None
            and entity_registry.async_get_entity_id(entity_domain, DOMAIN, base) is None
        ):
            entity_registry.async_update_entity(channel_zero, new_unique_id=base)
            _LOGGER.info("Migrated %s to the only channel of its device", channel_zero)
    if device.profile is None:
        return
    first_stale = 0 if count == 1 else count
    stale = [
        (entity_domain, f"{base}_ch{channel}")
        for channel in range(first_stale, LEGACY_MAX_CHANNELS)
    ]
    for other_domain in OUTPUT_DOMAINS:
        if other_domain != entity_domain:
            stale.append((other_domain, base))
            stale.extend(
                (other_domain, f"{base}_ch{channel}")
                for channel in range(LEGACY_MAX_CHANNELS)
            )
    for domain, unique_id in stale:
        if (
            entity_id := entity_registry.async_get_entity_id(domain, DOMAIN, unique_id)
        ) is not None:
            entity_registry.async_remove(entity_id)
            _LOGGER.warning(
                "Removed %s: the gateway profile of %s has no such output. "
                "Update dashboards and automations that used it",
                entity_id,
                log_text(device.device_id),
            )


class OpusGreenNetBaseEntity(Entity):
    """Shared identity, availability and dispatcher wiring of all entities."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(
        self,
        coordinator: OpusGreenNetCoordinator,
        eag_id: str,
        gateway_device_id: str,
        device: EnOceanDevice,
        channel_id: int = 0,
    ) -> None:
        """Initialize common entity state."""
        self._coordinator = coordinator
        self._eag_id = eag_id
        self._gateway_device_id = gateway_device_id
        self._device = device
        self._channel_id = channel_id

    @property
    def device_info(self) -> DeviceInfo:
        """Return device registry information."""
        return DeviceInfo(
            identifiers={(DOMAIN, f"{self._eag_id}_{self._device.device_id}")},
            name=self._device.friendly_id or self._device.device_id,
            manufacturer=self._device.manufacturer or "OPUS / EnOcean",
            model=self._device.primary_eep or "Unknown",
            # Shown as serial number in the device information, as before.
            serial_number=self._device.device_id,
            model_id=self._device.product_id or None,
            sw_version=self._device.software_revision or None,
            hw_version=self._device.hardware_revision or None,
            via_device_id=self._gateway_device_id,
        )

    @callback
    def async_set_context(self, context: Context) -> None:
        """Remember for the command that follows whether a person gives it."""
        super().async_set_context(context)
        COMMANDED_BY_HAND.set(context.user_id is not None)

    @property
    def available(self) -> bool:
        """Return whether the gateway is reachable and still has the device."""
        return self._coordinator.available and not (
            self._coordinator.device_deleted_on_gateway(self._device.device_id)
        )

    async def async_added_to_hass(self) -> None:
        """Subscribe to updates for this stable device identifier."""
        await super().async_added_to_hass()
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                f"{SIGNAL_DEVICE_STATE_UPDATE}_{self._eag_id}_{self._device.device_id}",
                self._handle_state_update,
            )
        )
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                f"{SIGNAL_AVAILABILITY_UPDATE}_{self._eag_id}",
                self._handle_availability_update,
            )
        )

    @callback
    def _handle_availability_update(self) -> None:
        """Refresh availability without interpreting cached data as a new event."""
        self.async_write_ha_state()

    @callback
    def _handle_state_update(self, device: EnOceanDevice) -> None:
        """Handle a coordinator state update."""
        raise NotImplementedError


class OpusGreenNetEntity(OpusGreenNetBaseEntity):
    """Entity that skips dispatches which change nothing visible.

    Not for event entities: EventEntity declares ``_async_write_ha_state``
    final, and every event is an occurrence of its own.
    """

    # Immutable projection of the state last written by a coordinator
    # dispatch. Any other write (commands, availability) clears it.
    _dispatched_projection: Hashable | None = None
    # The first write (when the entity is added) shows the device state the
    # coordinator already holds and becomes the baseline for later dispatches.
    _initial_write_pending = True

    def _visible_projection(self) -> Hashable | None:
        """Return what Home Assistant would store, or None if not comparable."""
        if self.hass is None or self.force_update:
            return None
        try:
            calculated = self._async_calculate_state()
            return freeze_projection((calculated.state, calculated.attributes))
        except Exception:  # noqa: BLE001 - fail open: always write instead
            return None

    def _async_write_ha_state(self) -> None:
        """Forget the dispatch projection whenever any path writes state.

        The initial write is the exception: it shows the coordinator's current
        device state and becomes the baseline for later dispatches.
        """
        self._dispatched_projection = None
        super()._async_write_ha_state()
        if self._initial_write_pending:
            self._initial_write_pending = False
            self._dispatched_projection = self._visible_projection()

    @callback
    def _handle_state_update(self, device: EnOceanDevice) -> None:
        """Handle a coordinator state update.

        A dispatch whose visible projection (state, availability, features and
        attributes) equals the last dispatched write is not written again,
        e.g. an RSSI-only update for a cover. Event entities override this
        handler and are not affected.
        """
        self._device = device
        projection = self._visible_projection()
        if projection is not None and projection == self._dispatched_projection:
            return
        log_entity_state_write(
            _LOGGER,
            self.entity_id or self._attr_unique_id,
            self._device,
            self._channel_id,
        )
        self.async_write_ha_state()
        self._dispatched_projection = projection
