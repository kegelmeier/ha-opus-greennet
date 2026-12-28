"""Failures of the gateway as a text for the page, in the user's language."""

from __future__ import annotations

import logging

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.translation import async_get_translations

from ..api import (
    OpusApiError,
    OpusAuthError,
    OpusCertificateError,
    OpusConnectionError,
    OpusNotReadyError,
    OpusPermissionError,
    OpusRateLimitedError,
    OpusResponseError,
    OpusSetupRequiredError,
    OpusTokenExpiredError,
)
from ..const import DOMAIN
from ..coordinator import OpusGreenNetCoordinator
from .texts import LANGUAGE, tr

_LOGGER = logging.getLogger(__name__)

# The gateway user or a gateway that is busy, not the device.
REFUSED = (401, 403, 429, 503)


async def async_error_text(
    hass: HomeAssistant, coordinator: OpusGreenNetCoordinator, err: Exception
) -> str:
    """Say what went wrong.

    ``str(err)`` is English whatever the user's language is. It may also name the
    gateway, whose ID is a password, so it is masked.
    """
    _LOGGER.debug(
        "Gateway request of the backup page failed: %s: %s",
        type(err).__name__,
        coordinator.mask_gateway_identifiers(str(err)),
    )
    text = str(err)
    if isinstance(err, HomeAssistantError) and err.translation_key is not None:
        texts = await async_get_translations(
            hass, LANGUAGE.get(), "exceptions", [DOMAIN]
        )
        key = f"component.{DOMAIN}.exceptions.{err.translation_key}.message"
        if (template := texts.get(key)) is not None:
            text = template.format_map(err.translation_placeholders or {})
    # These answered, so they come before the classes they belong to.
    elif isinstance(err, OpusCertificateError):
        text = tr(
            "The certificate of the gateway is not the one that was confirmed. "
            "Please check the gateway under Settings > Devices & services."
        )
    elif isinstance(err, OpusRateLimitedError):
        text = tr(
            "The gateway refuses logins for the moment. Please try again in a "
            "few minutes."
        )
    elif isinstance(err, OpusNotReadyError):
        text = tr("The gateway is still starting. Please try again in a minute.")
    elif isinstance(err, OpusTokenExpiredError):
        text = tr("The login at the gateway has expired. Please try again.")
    elif isinstance(err, OpusConnectionError):
        text = tr("The gateway does not answer.")
    elif isinstance(err, OpusPermissionError):
        text = tr("The gateway user is not allowed to do this.")
    elif isinstance(err, OpusAuthError):
        text = tr("The gateway refused the login.")
    elif isinstance(err, OpusApiError):
        text = tr("The gateway answered with an error: {text}", text=text)
    return coordinator.mask_gateway_identifiers(text)


def no_answer(err: Exception) -> bool:
    """Tell a request without any answer from one the gateway refused."""
    cause = err if isinstance(err, OpusApiError) else err.__cause__
    return isinstance(cause, OpusConnectionError)


def left_unanswered(err: Exception) -> bool:
    """Tell a read the gateway never answered from one it turned down at once.

    An expired token, a login that has to wait and a gateway that is starting
    are answers. They say nothing about the device that was asked.
    """
    cause = err if isinstance(err, OpusApiError) else err.__cause__
    return no_answer(err) and not isinstance(
        cause, (OpusTokenExpiredError, OpusRateLimitedError, OpusNotReadyError)
    )


async def async_only_device_failed(
    coordinator: OpusGreenNetCoordinator, err: Exception
) -> bool:
    """Tell a device out of radio range from trouble with the gateway itself.

    Waiting helps with the first only.
    """
    if not coordinator.available:
        return False
    cause = err if isinstance(err, OpusApiError) else err.__cause__
    if not (left_unanswered(err) or _is_plain_failure(cause)):
        return False
    # It can still be both: ask the gateway itself.
    try:
        await coordinator.client.async_get("/system/info")
    except OpusApiError as answer:
        return _is_plain_failure(answer)
    return True


def _is_plain_failure(err: BaseException | None) -> bool:
    """Tell an error status for one request from a gateway that lets nobody in."""
    return (
        isinstance(err, OpusResponseError)
        and not isinstance(err, OpusSetupRequiredError)
        and err.status not in REFUSED
    )
