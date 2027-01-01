"""Streams to the page that only an administrator may follow."""

from __future__ import annotations

from typing import TYPE_CHECKING

from homeassistant.core import callback

if TYPE_CHECKING:
    from homeassistant.components.websocket_api import ActiveConnection


@callback
def async_still_admin(connection: ActiveConnection, msg_id: int) -> bool:
    """Return whether a stream may go on; it ends if its user lost that role.

    Home Assistant checks the role only when a stream begins and keeps the
    connection open when the groups of a user change.
    """
    if connection.user.is_admin:
        return True
    if (end := connection.subscriptions.pop(msg_id, None)) is not None:
        end()
    return False
