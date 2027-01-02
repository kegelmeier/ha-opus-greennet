"""Button platform: reference runs, reading device settings, gateway learn mode."""

from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import Unauthorized
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import OpusGreenNetConfigEntry
from .const import (
    CONF_EAG_ID,
    DEFAULT_CHANNEL,
    DOMAIN,
    REPOSITIONING_FIRST_DOWN,
    REPOSITIONING_FIRST_UP,
)
from .coordinator import (
    SIGNAL_AVAILABILITY_UPDATE,
    SIGNAL_DEVICE_DISCOVERED,
    OpusGreenNetCoordinator,
)
from .enocean_device import EnOceanDevice
from .entity import OpusGreenNetEntity
from .number import DEVICE_TIMES, PRESENCE_SETTINGS
from .protocol import learn_mode_supported
from .select import DEVICE_SELECTS

# Commands are serialized by the coordinator.
PARALLEL_UPDATES = 0

# Translation key, repositioning value and OPUS end position of each run.
# OPUS positions: 0 = up (open), 100 = down (closed).
REFERENCE_RUNS: tuple[tuple[str, str, int], ...] = (
    ("reference_run_up", REPOSITIONING_FIRST_UP, 0),
    ("reference_run_down", REPOSITIONING_FIRST_DOWN, 100),
)


def has_settings(device: EnOceanDevice) -> bool:
    """Return whether the device has settings offered as number or select."""
    return any(
        time.applies_to(device) for time in (*DEVICE_TIMES, *PRESENCE_SETTINGS)
    ) or any(select.values_for(device) is not None for select in DEVICE_SELECTS)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: OpusGreenNetConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up reference run, read settings and learn mode buttons."""
    coordinator = entry.runtime_data.coordinator
    gateway_device_id = entry.runtime_data.gateway_device_id
    eag_id = entry.data[CONF_EAG_ID]
    if learn_mode_supported(coordinator.gateway_info.get("version")):
        async_add_entities(
            OpusGreenNetLearnModeButton(coordinator, eag_id, active)
            for active in (True, False)
        )

    @callback
    def async_add_buttons(device: EnOceanDevice) -> None:
        if has_settings(device):
            async_add_entities(
                [
                    OpusGreenNetReadSettingsButton(
                        coordinator, eag_id, gateway_device_id, device
                    )
                ]
            )
        if not device.supports_repositioning:
            return
        async_add_entities(
            [
                OpusGreenNetReferenceRunButton(
                    coordinator,
                    eag_id,
                    gateway_device_id,
                    device,
                    run,
                    channel_id,
                )
                for run in REFERENCE_RUNS
                for channel_id in range(device.channel_count)
            ]
        )

    entry.async_on_unload(
        async_dispatcher_connect(
            hass, f"{SIGNAL_DEVICE_DISCOVERED}_{eag_id}", async_add_buttons
        )
    )
    for device in coordinator.devices.values():
        async_add_buttons(device)


class OpusGreenNetReferenceRunButton(OpusGreenNetEntity, ButtonEntity):
    """Drive a blind to an end position, then back to its current position.

    The blind recalibrates its position tracking on the way (``repositioning``
    ``firstUp``/``firstDown`` of the "Go to Position and Angle" command). An
    unknown position returns to the end position itself.
    """

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(
        self,
        coordinator: OpusGreenNetCoordinator,
        eag_id: str,
        gateway_device_id: str,
        device: EnOceanDevice,
        run: tuple[str, str, int],
        channel_id: int = DEFAULT_CHANNEL,
    ) -> None:
        """Initialize the reference run button."""
        super().__init__(coordinator, eag_id, gateway_device_id, device, channel_id)
        key, self._repositioning, self._end_position = run
        channel_suffix = f"_ch{channel_id}" if device.channel_count > 1 else ""
        self._attr_translation_key = key
        self._attr_unique_id = f"{eag_id}_{device.device_id}_{key}{channel_suffix}"

    async def async_press(self) -> None:
        """Start the reference run and return to the last known position."""
        channel = self._device.channels.get(self._channel_id)
        position = channel.position if channel is not None else None
        await self._coordinator.async_set_cover_position(
            self._device.device_id,
            self._end_position if position is None else position,
            self._channel_id,
            repositioning=self._repositioning,
        )


class OpusGreenNetReadSettingsButton(OpusGreenNetEntity, ButtonEntity):
    """Read the settings stored on the device and show them.

    One radio read per press, never repeated and never started by itself. Use
    it to see what the device holds after a write whose outcome was unclear, or
    after a setting was changed with another controller.
    """

    _attr_has_entity_name = True
    # Enabled by default: it only reads, and it sits next to the other
    # diagnostic values of the device. A battery presence detector answers a
    # ReCom read only while it is ready, so a press there may end in "no
    # response" (see docs/devices.md).
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_translation_key = "read_settings"

    def __init__(
        self,
        coordinator: OpusGreenNetCoordinator,
        eag_id: str,
        gateway_device_id: str,
        device: EnOceanDevice,
    ) -> None:
        """Initialize the read settings button."""
        super().__init__(
            coordinator, eag_id, gateway_device_id, device, DEFAULT_CHANNEL
        )
        self._attr_unique_id = f"{eag_id}_{device.device_id}_read_settings"

    async def async_press(self) -> None:
        """Read the settings of the device."""
        await self._coordinator.async_reread_device_settings(self._device.device_id)


class OpusGreenNetLearnModeButton(ButtonEntity):
    """Start or end the learn mode of the gateway (on the gateway's device).

    Only offered from gateway firmware 1.21 on (REST API 4.1). A press sends
    one request, never repeated, and is refused while write access to device
    settings is off. Learn mode ends by itself after 180 seconds.
    """

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(
        self, coordinator: OpusGreenNetCoordinator, eag_id: str, active: bool
    ) -> None:
        """Initialize the start (``active``) or stop button."""
        self._coordinator = coordinator
        self._eag_id = eag_id
        self._active = active
        key = "learn_mode_start" if active else "learn_mode_stop"
        self._attr_translation_key = key
        self._attr_unique_id = f"{eag_id}_{key}"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, eag_id)})

    @property
    def available(self) -> bool:
        """Return whether the gateway is reachable."""
        return self._coordinator.available

    async def async_added_to_hass(self) -> None:
        """Follow the availability of the gateway."""
        await super().async_added_to_hass()
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                f"{SIGNAL_AVAILABILITY_UPDATE}_{self._eag_id}",
                self.async_write_ha_state,
            )
        )

    async def async_press(self) -> None:
        """Start or end the learn mode.

        New devices get access to the gateway meanwhile, so only an administrator
        starts it. Anybody may end it, and automations have no user.
        """
        if self._active and self._context and self._context.user_id:
            user = await self.hass.auth.async_get_user(self._context.user_id)
            if user is None or not user.is_admin:
                raise Unauthorized(context=self._context, entity_id=self.entity_id)
        await self._coordinator.async_set_learn_mode(self._active)
