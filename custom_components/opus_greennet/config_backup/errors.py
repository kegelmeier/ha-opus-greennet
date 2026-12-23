"""Failures of the gateway as a text for the page, in the user's language."""

from __future__ import annotations

import logging

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.translation import async_get_translations

from ..api import (
    OpusApiError,
    OpusAuthError,
    OpusConnectionError,
    OpusPermissionError,
)
from ..const import DOMAIN
from ..coordinator import OpusGreenNetCoordinator
from .texts import LANGUAGE, tr

_LOGGER = logging.getLogger(__name__)


async def async_error_text(
    hass: HomeAssistant, coordinator: OpusGreenNetCoordinator, err: Exception
) -> str:
    """Say what went wrong.

    ``str(err)`` is English whatever the user's language is. It may also name the
    gateway, whose ID is a password, so it is masked.
    """
    _LOGGER.debug("Gateway request of the backup page failed", exc_info=err)
    text = str(err)
    if isinstance(err, HomeAssistantError) and err.translation_key is not None:
        texts = await async_get_translations(
            hass, LANGUAGE.get(), "exceptions", [DOMAIN]
        )
        key = f"component.{DOMAIN}.exceptions.{err.translation_key}.message"
        if (template := texts.get(key)) is not None:
            text = template.format_map(err.translation_placeholders or {})
    elif isinstance(err, OpusConnectionError):
        text = tr("The gateway does not answer.")
    elif isinstance(err, (OpusAuthError, OpusPermissionError)):
        text = tr("The gateway refused the login.")
    elif isinstance(err, OpusApiError):
        text = tr("The gateway answered with an error: {text}", text=text)
    return coordinator.mask_gateway_identifiers(text)
