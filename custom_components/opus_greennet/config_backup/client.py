"""Home Assistant's own API, called in-process on behalf of an administrator.

The backup engine speaks the WebSocket and REST API. The command and view
handlers are called directly with the user who pressed the button, so their
validation and permission checks stay in force and no token exists.
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
from collections.abc import Coroutine, Iterable
from typing import Any

from aiohttp import web
from homeassistant.auth.models import User
from homeassistant.components import websocket_api
from homeassistant.components.websocket_api.connection import ActiveConnection
from homeassistant.const import CONF_NAME, __version__
from homeassistant.core import HomeAssistant
from homeassistant.helpers.http import KEY_AUTHENTICATED, KEY_HASS
from homeassistant.loader import async_get_integration
from homeassistant.util.aiohttp import MockRequest
from yarl import URL

from ..const import DOMAIN
from .ha_engine import TRAVEL_TIMES, HAError
from .texts import tr

_LOGGER = logging.getLogger(__name__)

COMMAND_TIMEOUT = 120.0


class _InternalRequest(MockRequest):
    """A request that never left Home Assistant, made by ``user``."""

    def __init__(
        self, hass: HomeAssistant, user: User, method: str, path: str, body: bytes
    ) -> None:
        super().__init__(
            body,
            "opus_greennet",
            method=method,
            headers={"Content-Type": "application/json"},
            url=path,
        )
        self.app = {KEY_HASS: hass}
        self.rel_url = URL(path)
        self.path = self.rel_url.path
        self.match_info: Any = {}
        self._values: dict[str, Any] = {KEY_AUTHENTICATED: True, "hass_user": user}

    def __getitem__(self, key: str) -> Any:
        return self._values[key]

    def get(self, key: str, default: Any = None) -> Any:
        """Return a request value like aiohttp's mapping interface."""
        return self._values.get(key, default)


class InternalClient:
    """What the engine uses to talk to Home Assistant.

    The engine runs in a worker thread with its own event loop, because it
    walks through every entity and automation. Each call hops to Home
    Assistant's loop and back.
    """

    ha_version = __version__

    def __init__(
        self,
        hass: HomeAssistant,
        user: User,
        stopping: threading.Event | None = None,
    ) -> None:
        """Remember who asked; the engine only runs for administrators.

        Nothing more is asked or written once ``stopping`` is set.
        """
        self._hass = hass
        self._user = user
        self._stopping = stopping

    def missing(self, commands: Iterable[str]) -> list[str]:
        """Return which of these commands this Home Assistant does not know."""
        known = self._hass.data.get(websocket_api.DOMAIN, {})
        return [command for command in commands if command not in known]

    async def ws(self, msg_type: str, **payload: Any) -> Any:
        """Run one WebSocket command and return its result."""
        return await self._on_hass_loop(self._async_ws(msg_type, payload))

    async def rest(
        self, method: str, path: str, payload: Any | None = None
    ) -> tuple[int, Any]:
        """Call a REST view and return status and decoded body."""
        return await self._on_hass_loop(self._async_rest(method, path, payload))

    async def _on_hass_loop[T](self, coro: Coroutine[Any, Any, T]) -> T:
        if self._stopping is not None and self._stopping.is_set():
            # The worker thread is not cancelled with the job. No error: the
            # engine would note it and go on with the next step.
            coro.close()
            raise asyncio.CancelledError
        return await asyncio.wrap_future(
            asyncio.run_coroutine_threadsafe(coro, self._hass.loop)
        )

    @staticmethod
    def _without_ids(path: str) -> str:
        """Return the fixed part of a path; the rest may come from a file."""
        return "/".join(path.split("/")[:5])

    async def helper_options(self, entry_id: str) -> dict[str, Any] | None:
        """Return everything a helper has stored, also what no form shows again.

        Only for helpers: other integrations may keep passwords there.
        """
        return await self._on_hass_loop(self._async_helper_options(entry_id))

    async def _async_helper_options(self, entry_id: str) -> dict[str, Any] | None:
        entry = self._hass.config_entries.async_get_entry(entry_id)
        # With settings in "data" the options alone would look complete. A name is
        # none: it is the title, which the backup holds anyway.
        if entry is None or entry.data.keys() - {CONF_NAME}:
            return None
        integration = await async_get_integration(self._hass, entry.domain)
        if integration.integration_type != "helper":
            return None
        try:
            # As in a file, so that both can be compared.
            options: dict[str, Any] = json.loads(json.dumps(dict(entry.options)))
        except TypeError, ValueError:
            return None
        return options

    async def gateway_travel_times(self, entry_id: str) -> Any:
        """Return the travel times of blinds that were entered in Home Assistant."""

        async def read() -> Any:
            entry = self._hass.config_entries.async_get_entry(entry_id)
            if entry is None or entry.domain != DOMAIN:
                return None
            return entry.options.get(TRAVEL_TIMES)

        return await self._on_hass_loop(read())

    async def set_gateway_travel_times(
        self, entry_id: str, times: dict[str, dict[str, float]]
    ) -> bool:
        """Store them; no form does that for all blinds at once."""

        async def write() -> bool:
            entry = self._hass.config_entries.async_get_entry(entry_id)
            if entry is None or entry.domain != DOMAIN:
                return False
            options = {k: v for k, v in entry.options.items() if k != TRAVEL_TIMES}
            if times:
                options[TRAVEL_TIMES] = times
            self._hass.config_entries.async_update_entry(entry, options=options)
            return True

        return await self._on_hass_loop(write())

    async def _async_ws(self, msg_type: str, payload: dict[str, Any]) -> Any:
        answer: asyncio.Future[dict[str, Any]] = self._hass.loop.create_future()

        def receive(message: bytes | str | dict[str, Any]) -> None:
            data = message if isinstance(message, dict) else json.loads(message)
            if data.get("type") == "result" and not answer.done():
                answer.set_result(data)

        connection = ActiveConnection(
            _LOGGER,  # type: ignore[arg-type]
            self._hass,
            receive,
            self._user,
            None,
            None,
        )
        try:
            # Through JSON like a real message, so nothing is shared by reference.
            # id and type come last: no payload field can replace the command.
            connection.async_handle(
                json.loads(json.dumps({**payload, "id": 1, "type": msg_type}))
            )
            async with asyncio.timeout(COMMAND_TIMEOUT):
                data = await answer
        except TimeoutError as err:
            raise HAError(tr("{msg_type}: no answer", msg_type=msg_type)) from err
        finally:
            connection.async_handle_close()
        if not data.get("success"):
            error = data.get("error") or {}
            raise HAError(f"{msg_type}: {error.get('code')} {error.get('message')}")
        return data.get("result")

    async def _async_rest(
        self, method: str, path: str, payload: Any | None
    ) -> tuple[int, Any]:
        body = b"" if payload is None else json.dumps(payload).encode()
        request: Any = _InternalRequest(self._hass, self._user, method, path, body)
        request.match_info = await self._hass.http.app.router.resolve(request)
        try:
            response = await request.match_info.handler(request)
        except web.HTTPException as err:
            return err.status, err.text
        except Exception:
            # Like Home Assistant's own server: one broken flow or view is an
            # answer with an error, not the end of the whole backup.
            _LOGGER.exception("%s %s failed", method, self._without_ids(path))
            return 500, tr("see the Home Assistant log")
        text = getattr(response, "text", None)
        try:
            return response.status, json.loads(text) if text else None
        except json.JSONDecodeError:
            return response.status, text
