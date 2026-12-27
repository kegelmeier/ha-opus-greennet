"""Travel times entered in Home Assistant for blinds that report none.

Some blind motors have no ``verticalMovementTime``. For these the user can enter
the time of a full run. It is kept in the options of the config entry and used
for the estimated movement only. Nothing here is sent to the gateway or a blind.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback

from .const import CONF_COVER_TRAVEL_TIMES, MAX_CHANNEL_ID

MIN_LOCAL_TRAVEL_SECONDS = 0.1
MAX_LOCAL_TRAVEL_SECONDS = 300.0
_CHANNEL_IDS = {str(i): i for i in range(MAX_CHANNEL_ID + 1)}


def _stored(entry: ConfigEntry) -> Mapping[str, Any]:
    stored = entry.options.get(CONF_COVER_TRAVEL_TIMES)
    return stored if isinstance(stored, Mapping) else {}


def local_travel_times(entry: ConfigEntry, device_id: str) -> dict[int, float]:
    """Return the entered seconds of a full run per channel of a device."""
    channels = _stored(entry).get(device_id)
    if not isinstance(channels, Mapping):
        return {}
    return {
        _CHANNEL_IDS[channel]: float(seconds)
        for channel, seconds in channels.items()
        if channel in _CHANNEL_IDS
        and isinstance(seconds, int | float)
        and not isinstance(seconds, bool)
        and MIN_LOCAL_TRAVEL_SECONDS <= seconds <= MAX_LOCAL_TRAVEL_SECONDS
    }


@callback
def async_store_travel_times(
    hass: HomeAssistant, entry: ConfigEntry, device_id: str, times: Mapping[int, float]
) -> None:
    """Replace the entered times of a device; an empty mapping removes them."""
    stored = {key: value for key, value in _stored(entry).items() if key != device_id}
    if times:
        stored[device_id] = {str(channel): value for channel, value in times.items()}
    options = {
        key: value
        for key, value in entry.options.items()
        if key != CONF_COVER_TRAVEL_TIMES
    }
    if stored:
        options[CONF_COVER_TRAVEL_TIMES] = stored
    hass.config_entries.async_update_entry(entry, options=options)
