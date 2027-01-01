"""Files in the storage folder, saved the same way by every Home Assistant."""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from typing import Any, override

from homeassistant.helpers import storage
from homeassistant.util.file import WriteError
from homeassistant.util.json import SerializationError

_LOGGER = logging.getLogger(__name__)


class Store[T: Mapping[str, Any] | Sequence[Any]](storage.Store[T]):
    """A store whose failed save is logged and does not end what is going on.

    Home Assistant did that itself up to 2026.12; since 2027.1 the error reaches
    the caller. Most files here are notes beside the work: a full disk must not
    keep a repeater or a blind from being set back, or end bringing back a gateway
    halfway. Whoever needs to know whether a file arrived reads it again.
    """

    @override
    async def async_save(self, data: T) -> None:
        """Save the data; log it if that fails."""
        try:
            await super().async_save(data)
        except (SerializationError, WriteError) as err:
            _LOGGER.error("Error writing config for %s: %s", self.key, err)
