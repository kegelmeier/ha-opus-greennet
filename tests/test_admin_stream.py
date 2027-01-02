"""Streams to the page end when their user is no administrator any more."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

from custom_components.opus_greennet.admin_stream import async_still_admin


def test_a_stream_ends_once_and_only_its_own() -> None:
    end, other = MagicMock(), MagicMock()
    user = SimpleNamespace(is_admin=True)
    connection = SimpleNamespace(user=user, subscriptions={1: end, 2: other})
    assert async_still_admin(connection, 1)
    end.assert_not_called()
    user.is_admin = False
    assert not async_still_admin(connection, 1)
    # Another event may still be on its way.
    assert not async_still_admin(connection, 1)
    end.assert_called_once_with()
    other.assert_not_called()
    assert connection.subscriptions == {2: other}
