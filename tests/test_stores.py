"""Files in the storage folder that cannot be written."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import storage
from homeassistant.util.file import WriteError
from homeassistant.util.json import SerializationError

from custom_components.opus_greennet.const import DOMAIN
from custom_components.opus_greennet.stores import Store


@pytest.mark.parametrize("error", [WriteError("full"), SerializationError("odd")])
async def test_a_failed_save_is_logged_and_ends_nothing(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture, error: HomeAssistantError
) -> None:
    """Home Assistant 2027.1 raises it, the versions before only logged it."""
    store: Store[dict[str, Any]] = Store(hass, 1, "opus_greennet.test")
    with patch.object(storage.Store, "_async_write_data", side_effect=error):
        await store.async_save({"a": 1})
    assert f"Error writing config for opus_greennet.test: {error}" in caplog.text
    fresh: Store[dict[str, Any]] = Store(hass, 1, "opus_greennet.test")
    assert await fresh.async_load() is None

    await store.async_save({"a": 2})
    assert await fresh.async_load() == {"a": 2}


@pytest.mark.parametrize("error", [WriteError("full"), SerializationError("odd")])
async def test_an_error_home_assistant_passes_on_is_logged(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture, error: HomeAssistantError
) -> None:
    """The way of 2027.1, also where the tests run with a version before it."""
    store: Store[Mapping[str, Any]] = Store(hass, 1, "opus_greennet.test")
    with patch.object(storage.Store, "async_save", side_effect=error):
        await store.async_save({})
    assert f"Error writing config for opus_greennet.test: {error}" in caplog.text


async def test_another_error_still_reaches_the_caller(hass: HomeAssistant) -> None:
    store: Store[Mapping[str, Any]] = Store(hass, 1, "opus_greennet.test")
    broken = patch.object(storage.Store, "async_save", side_effect=OSError)
    with broken, pytest.raises(OSError):
        await store.async_save({})


def test_every_file_is_saved_this_way() -> None:
    """The store of Home Assistant itself ends the work when the disk is full."""
    own = Path(__file__).parents[1] / "custom_components" / DOMAIN
    assert [
        path.relative_to(own).as_posix()
        for path in sorted(own.rglob("*.py"))
        if "homeassistant.helpers.storage" in (text := path.read_text("utf-8"))
        or "homeassistant.helpers import storage" in text
    ] == ["stores.py"]
