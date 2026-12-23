"""Backup page in the Home Assistant sidebar (administrators only).

``gateway_engine.py`` reads the gateway and ``store.py`` encrypts and keeps the
files. Nothing on this page writes to the gateway.
"""

from __future__ import annotations

import hashlib
import logging
from pathlib import Path

from homeassistant.config_entries import (
    SIGNAL_CONFIG_ENTRY_CHANGED,
    ConfigEntry,
    ConfigEntryChange,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.util.hass_dict import HassKey

from ..const import DOMAIN
from ..write_access import setting_writes_allowed
from .manager import BackupManager

_LOGGER = logging.getLogger(__name__)

DATA_MANAGER: HassKey[BackupManager] = HassKey(f"{DOMAIN}_config_backup")
PANEL_URL_PATH = "opus-backup"
PANEL_ELEMENT = "opus-backup-panel"
PANEL_FILE = Path(__file__).parent / "frontend" / f"{PANEL_ELEMENT}.js"
STATIC_URL = f"/{DOMAIN}_static/{PANEL_ELEMENT}.js"


@callback
def _async_page_wanted(hass: HomeAssistant) -> bool:
    """Return whether a gateway has write access to device settings enabled."""
    return any(
        setting_writes_allowed(entry)
        for entry in hass.config_entries.async_entries(
            DOMAIN, include_ignore=False, include_disabled=False
        )
    )


async def async_setup_backup_page(hass: HomeAssistant) -> None:
    """Register the commands and the download view once and show the page.

    The sidebar entry follows the write access of the gateways: it appears when
    the first one enables it in the options dialog and goes when none has it
    any more, without a restart. Without the frontend there is no page.
    """
    if DATA_MANAGER in hass.data or not {"frontend", "http"}.issubset(
        hass.config.components
    ):
        return

    # Only importable where the frontend is installed.
    from homeassistant.components.frontend import (
        async_panel_exists,
        async_register_built_in_panel,
        async_remove_panel,
    )
    from homeassistant.components.http import StaticPathConfig

    from .api import async_register_api

    hass.data[DATA_MANAGER] = manager = BackupManager(hass)
    async_register_api(hass, manager)
    content = await hass.async_add_executor_job(PANEL_FILE.read_bytes)
    await hass.http.async_register_static_paths(
        [StaticPathConfig(STATIC_URL, str(PANEL_FILE), cache_headers=False)]
    )
    version = hashlib.sha256(content).hexdigest()[:12]

    @callback
    def _update_panel() -> None:
        wanted = _async_page_wanted(hass)
        if wanted == async_panel_exists(hass, PANEL_URL_PATH):
            return
        if not wanted:
            async_remove_panel(hass, PANEL_URL_PATH)
            return
        async_register_built_in_panel(
            hass,
            component_name="custom",
            sidebar_title="Opus GreenNet Bridge",
            sidebar_icon="mdi:shield-home",
            frontend_url_path=PANEL_URL_PATH,
            config={
                "_panel_custom": {
                    "name": PANEL_ELEMENT,
                    "embed_iframe": False,
                    "trust_external": False,
                    "module_url": f"{STATIC_URL}?v={version}",
                }
            },
            require_admin=True,
        )

    @callback
    def _entry_changed(change: ConfigEntryChange, entry: ConfigEntry) -> None:
        if entry.domain == DOMAIN:
            _update_panel()

    # Lives as long as Home Assistant, like the commands and the static path.
    async_dispatcher_connect(hass, SIGNAL_CONFIG_ENTRY_CHANGED, _entry_changed)
    _update_panel()
    _LOGGER.debug("Backup page set up")
