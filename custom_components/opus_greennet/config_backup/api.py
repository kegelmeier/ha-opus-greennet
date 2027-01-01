"""WebSocket commands and the download/upload views of the backup page.

Every command and view is for administrators only.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from http import HTTPStatus
from typing import Any

import probatio as vol
from aiohttp import web
from homeassistant.components import websocket_api
from homeassistant.components.http import HomeAssistantView, require_admin
from homeassistant.core import HomeAssistant, callback

from ..admin_stream import async_still_admin
from ..const import DOMAIN
from .ha_engine import OPTIONAL_PARTS
from .manager import BackupManager, JobError
from .store import MAX_FILE_BYTES, BackupFileError
from .texts import set_language, tr

PREFIX = f"{DOMAIN}/config_backup"
VIEW_URL = f"/api/{DOMAIN}/config_backup"

type Handler = Callable[
    [websocket_api.ActiveConnection, dict[str, Any]], Awaitable[Any]
]


@callback
def async_register_api(hass: HomeAssistant, manager: BackupManager) -> None:
    """Register all commands and views."""

    def command(name: str, schema: dict[Any, Any], handler: Handler) -> None:
        @websocket_api.require_admin
        @websocket_api.async_response
        async def handle(
            hass: HomeAssistant,
            connection: websocket_api.ActiveConnection,
            msg: dict[str, Any],
        ) -> None:
            # Runs in a task of its own, and a job inherits the language from it.
            set_language(msg.get("language"))
            try:
                result = await handler(connection, msg)
            except (JobError, BackupFileError) as err:
                connection.send_error(msg["id"], "backup_error", str(err))
            else:
                connection.send_result(msg["id"], result)

        type_ = f"{PREFIX}/{name}"
        websocket_api.async_register_command(
            hass,
            type_,
            handle,
            websocket_api.BASE_COMMAND_MESSAGE_SCHEMA.extend(
                {
                    vol.Required("type"): type_,
                    vol.Optional("language"): vol.All(str, vol.Length(max=35)),
                    **schema,
                }
            ),
        )

    async def info(_: Any, msg: dict[str, Any]) -> Any:
        return await manager.async_info()

    async def create(
        connection: websocket_api.ActiveConnection, msg: dict[str, Any]
    ) -> Any:
        return manager.async_create(
            connection.user, everything=msg["everything"], skip=msg["skip"]
        )

    async def show(_: Any, msg: dict[str, Any]) -> Any:
        return await manager.async_show(msg["backup_id"])

    async def compare(
        connection: websocket_api.ActiveConnection, msg: dict[str, Any]
    ) -> Any:
        return manager.async_compare(connection.user, msg["backup_id"])

    async def restore(
        connection: websocket_api.ActiveConnection, msg: dict[str, Any]
    ) -> Any:
        return manager.async_restore(
            connection.user,
            msg["backup_id"],
            apply=msg["apply"],
            overwrite=msg["overwrite"],
            check_id=msg.get("check_id"),
        )

    async def delete(_: Any, msg: dict[str, Any]) -> Any:
        await manager.async_delete(msg["backup_id"])

    async def gateway_create(_: Any, msg: dict[str, Any]) -> Any:
        return manager.async_gateway_create(
            msg["entry_id"], msg["password"], radio=msg["radio"]
        )

    async def gateway_show(_: Any, msg: dict[str, Any]) -> Any:
        return await manager.async_gateway_show(
            msg["backup_id"], msg["password"], msg.get("entry_id")
        )

    async def gateway_check(_: Any, msg: dict[str, Any]) -> Any:
        return manager.async_gateway_check(
            msg["entry_id"], msg["backup_id"], msg["password"], msg["devices"]
        )

    async def gateway_restore(_: Any, msg: dict[str, Any]) -> Any:
        return manager.async_gateway_restore(msg["check_id"])

    async def open_forget(_: Any, msg: dict[str, Any]) -> Any:
        await manager.async_open_forget(msg["backup_id"], msg["devices"])

    backup_id = {vol.Required("backup_id"): str}
    # Home Assistant masks a field named "password" in its own message log.
    password = {vol.Required("password"): vol.All(str, vol.Length(max=1024))}
    command("info", {}, info)
    command(
        "create",
        {
            vol.Optional("everything", default=False): bool,
            vol.Optional("skip", default=list): [vol.In(OPTIONAL_PARTS)],
        },
        create,
    )
    command("show", backup_id, show)
    command("compare", backup_id, compare)
    command(
        "restore",
        {
            **backup_id,
            vol.Required("apply"): bool,
            vol.Optional("overwrite", default=False): bool,
            vol.Optional("check_id"): str,
        },
        restore,
    )
    command("delete", backup_id, delete)
    command(
        "gateway_create",
        {
            vol.Required("entry_id"): str,
            **password,
            vol.Optional("radio", default=False): bool,
        },
        gateway_create,
    )
    command(
        "gateway_show",
        {**backup_id, **password, vol.Optional("entry_id"): str},
        gateway_show,
    )
    command(
        "gateway_check",
        {
            vol.Required("entry_id"): str,
            **backup_id,
            **password,
            vol.Required("devices"): [str],
        },
        gateway_check,
    )
    command("gateway_restore", {vol.Required("check_id"): str}, gateway_restore)
    command("open_forget", {**backup_id, vol.Required("devices"): [str]}, open_forget)

    @websocket_api.require_admin
    @websocket_api.websocket_command({vol.Required("type"): f"{PREFIX}/subscribe"})
    @callback
    def subscribe(
        hass: HomeAssistant,
        connection: websocket_api.ActiveConnection,
        msg: dict[str, Any],
    ) -> None:
        """Send the current job, then only what is new."""
        sent_job: str | None = None
        sent_lines = 0

        @callback
        def send() -> None:
            nonlocal sent_job, sent_lines
            if not async_still_admin(connection, msg["id"]):
                return
            if (job := manager.job) is None:
                # After a restart an open page still shows the job of before.
                connection.send_event(msg["id"], None)
                return
            if job["id"] != sent_job:
                sent_job, sent_lines = job["id"], 0
            lines = job["lines"]
            event = {**job, "first_line": sent_lines, "lines": lines[sent_lines:]}
            sent_lines = len(lines)
            connection.send_event(msg["id"], event)

        connection.subscriptions[msg["id"]] = manager.async_listen(send)
        connection.send_result(msg["id"])
        send()

    websocket_api.async_register_command(hass, subscribe)
    hass.http.register_view(BackupDownloadView(manager))
    hass.http.register_view(BackupUploadView(manager))


class BackupDownloadView(HomeAssistantView):
    """Download one backup file."""

    url = VIEW_URL + "/{backup_id}"
    name = f"api:{DOMAIN}:config_backup:download"

    def __init__(self, manager: BackupManager) -> None:
        """Keep the manager."""
        self._manager = manager

    @require_admin
    async def get(self, request: web.Request, backup_id: str) -> web.Response:
        """Return the file as an attachment."""
        set_language(request.query.get("language"))
        store = self._manager.store
        try:
            data = await self._manager.async_executor(store.read, backup_id)
        except BackupFileError as err:
            return self.json_message(str(err), HTTPStatus.NOT_FOUND)
        return web.Response(
            body=data,
            content_type="application/octet-stream",
            headers={
                "Content-Disposition": (
                    f'attachment; filename="opus-{store.path(backup_id).name}"'
                ),
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
            },
        )


class BackupUploadView(HomeAssistantView):
    """Take a backup file back in."""

    url = VIEW_URL
    name = f"api:{DOMAIN}:config_backup:upload"
    max_body_size = MAX_FILE_BYTES

    def __init__(self, manager: BackupManager) -> None:
        """Keep the manager."""
        self._manager = manager

    @require_admin
    async def post(self, request: web.Request) -> web.Response:
        """Check and store the request body."""
        set_language(request.query.get("language"))
        data = bytearray()
        async for chunk in request.content.iter_chunked(1024 * 1024):
            data.extend(chunk)
            if len(data) > MAX_FILE_BYTES:
                return self.json_message(
                    tr("The file is too large."), HTTPStatus.REQUEST_ENTITY_TOO_LARGE
                )
        try:
            backup_id = await self._manager.async_import(
                bytes(data), request.query.get("name", "")
            )
        except BackupFileError as err:
            return self.json_message(str(err), HTTPStatus.BAD_REQUEST)
        return self.json({"backup_id": backup_id})
