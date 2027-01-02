"""Files in the storage folder that get another name."""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.storage import STORAGE_DIR, Store

__all__ = ["STORAGE_DIR", "async_take_over_file"]

_LOGGER = logging.getLogger(__name__)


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
    except (HomeAssistantError, OSError) as err:
        # Its name stays out of the log.
        _LOGGER.warning("A file could not be renamed: %s", type(err).__name__)
