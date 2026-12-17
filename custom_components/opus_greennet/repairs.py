"""Repair flows of the Opus GreenNet integration.

A device the gateway has found but not taken over yet (``operable: false``,
REST API 5.3) is shown under Repairs, one notice per device. Its fix flow asks
for the gateway name and takes the device over after the user submits it: one
``POST /devices/{id}`` with ``operable: true`` and ``friendlyId`` (REST API
5.4), never repeated. Every other fixable issue keeps the plain confirmation.
"""

from __future__ import annotations

import re

import probatio as vol
from homeassistant.components.repairs import (
    ConfirmRepairFlow,
    RepairsFlow,
    RepairsFlowResult,
)
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import issue_registry as ir

from .api import OpusAuthError, OpusResponseError
from .const import (
    DOMAIN,
    ISSUE_DATA_CONFIG_ENTRY_ID,
    ISSUE_DATA_DEVICE_ID,
    ISSUE_NEW_DEVICE,
)
from .write_access import setting_writes_allowed

CONF_FRIENDLY_ID = "friendly_id"
# REST API 5.4: 1 to 60 characters from a-z, A-Z, 0-9, ``_`` and ``-``. The
# gateway checks the name again (3107 invalid, 3102 already used).
_FRIENDLY_ID = re.compile(r"[A-Za-z0-9_-]{1,60}")


class AdoptDeviceRepairFlow(RepairsFlow):
    """Take over one device the gateway has found."""

    def __init__(self, config_entry_id: str, device_id: str) -> None:
        """Remember the entry and the device of the notice."""
        self._config_entry_id = config_entry_id
        self._device_id = device_id

    async def async_step_init(
        self, user_input: dict[str, str] | None = None
    ) -> RepairsFlowResult:
        """Show the confirmation form."""
        return await self.async_step_adopt()

    async def async_step_adopt(
        self, user_input: dict[str, str] | None = None
    ) -> RepairsFlowResult:
        """Ask for the name, then send the takeover once."""
        entry = self.hass.config_entries.async_get_entry(self._config_entry_id)
        if entry is None or entry.state is not ConfigEntryState.LOADED:
            return self.async_abort(reason="not_loaded")
        if not setting_writes_allowed(entry):
            return self.async_abort(reason="write_access_disabled")
        name = self._suggested_name()
        errors: dict[str, str] = {}
        if user_input is not None:
            name = user_input.get(CONF_FRIENDLY_ID, "")
            if _FRIENDLY_ID.fullmatch(name) is None:
                errors[CONF_FRIENDLY_ID] = "invalid_friendly_id"
            elif ir.async_get(self.hass).async_get_issue(DOMAIN, self.issue_id) is None:
                return self.async_abort(reason="no_longer_pending")
            else:
                try:
                    await entry.runtime_data.coordinator.async_adopt_device(
                        self._device_id, name
                    )
                except ServiceValidationError:
                    return self.async_abort(reason="write_access_disabled")
                except HomeAssistantError as err:
                    # Only a refusal by the gateway proves that nothing was
                    # taken over (see ``_refused``). Everything else may have
                    # reached the gateway: the outcome is unknown and must be
                    # checked before submitting again.
                    return self.async_abort(
                        reason=(
                            "adoption_failed"
                            if _refused(err)
                            else "adoption_outcome_unknown"
                        ),
                        description_placeholders={"error": str(err)},
                    )
                return self.async_create_entry(data={})
        return self.async_show_form(
            step_id="adopt",
            data_schema=vol.Schema({vol.Required(CONF_FRIENDLY_ID, default=name): str}),
            errors=errors,
            description_placeholders=self._placeholders(),
        )

    def _placeholders(self) -> dict[str, str]:
        found = ir.async_get(self.hass).async_get_issue(DOMAIN, self.issue_id)
        if found is not None and found.translation_placeholders:
            return dict(found.translation_placeholders)
        return {"device_id": self._device_id, "name": self._device_id}

    def _suggested_name(self) -> str:
        name = self._placeholders().get("name", "")
        return name if _FRIENDLY_ID.fullmatch(name) else self._device_id


def _refused(err: HomeAssistantError) -> bool:
    """Return whether the gateway refused the takeover.

    A refusal is a rejected login or a 4xx status, on the status line or in
    the gateway document of a 2xx answer (for example 3102 or 2005, REST API
    5.4). A timeout, a broken connection, a cancelled request, a 5xx status
    and an unreadable or oversized answer leave the outcome unknown.
    """
    cause = err.__cause__
    if isinstance(cause, OpusAuthError):
        return True
    if not isinstance(cause, OpusResponseError):
        return False
    http_status = cause.http_status
    if http_status is not None and 400 <= http_status < 500:
        return True
    gateway_status = cause.gateway_status
    return (
        (http_status is None or 200 <= http_status < 300)
        and gateway_status is not None
        and 400 <= gateway_status < 500
    )


async def async_create_fix_flow(
    hass: HomeAssistant,
    issue_id: str,
    data: dict[str, str | int | float | None] | None,
) -> RepairsFlow:
    """Create the fix flow of a repair issue."""
    del hass
    if (
        issue_id.startswith(f"{ISSUE_NEW_DEVICE}_")
        and data is not None
        and isinstance(entry_id := data.get(ISSUE_DATA_CONFIG_ENTRY_ID), str)
        and isinstance(device_id := data.get(ISSUE_DATA_DEVICE_ID), str)
    ):
        return AdoptDeviceRepairFlow(entry_id, device_id)
    return ConfirmRepairFlow()
