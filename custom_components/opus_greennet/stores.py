"""Files in the storage folder, saved the same way by every Home Assistant."""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, override

from homeassistant.core import HomeAssistant
from homeassistant.helpers import storage
from homeassistant.util.file import WriteError
from homeassistant.util.json import SerializationError

# The folder of these files below the configuration folder.
STORAGE_DIR = storage.STORAGE_DIR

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


def _newer_data(former: Path, path: Path) -> Any:
    """Return the data of the former file, None if it is not to be taken over."""
    try:
        if path.exists() and path.stat().st_mtime >= former.stat().st_mtime:
            return None
        document = json.loads(former.read_bytes())
    except ValueError, RecursionError:
        return None
    return document.get("data") if isinstance(document, dict) else None


def _has_data(path: Path, data: Any) -> bool:
    try:
        return bool(json.loads(path.read_bytes())["data"] == data)
    except OSError, ValueError, LookupError, TypeError, RecursionError:
        return False


async def async_take_over_file[T: Mapping[str, Any] | Sequence[Any]](
    hass: HomeAssistant, former: Store[T], store: Store[T]
) -> None:
    """Move the data of a file to its new name.

    The former file is deleted only once the new one holds its data; otherwise
    the next start tries again. It is read without the help of Home Assistant,
    which would write its name to the log if it is damaged. After a downgrade the
    former name can be the newer file.
    """
    former_path, path = Path(former.path), Path(store.path)
    try:
        if not await hass.async_add_executor_job(former_path.exists):
            return
        data = await hass.async_add_executor_job(_newer_data, former_path, path)
        if data is not None:
            await store.async_save(data)
            if not await hass.async_add_executor_job(_has_data, path, data):
                return
        await hass.async_add_executor_job(former_path.unlink, True)
    except OSError as err:
        # Its name stays out of the log.
        _LOGGER.warning("A file could not be renamed: %s", type(err).__name__)
