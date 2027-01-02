"""Logout at a WebUI 2026 gateway when the entry unloads or Home Assistant stops.

Every login opens a session on the gateway that otherwise stays for 30 days
(Gateway REST API 1.0, section 2.3). The client ends its session with exactly
one ``POST /auth/logout`` and a short timeout; a failure is only logged and
never holds up unloading or stopping. Gateways before WebUI 2026 have no
sessions, and a client that never logged in has nothing to end.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest
from homeassistant import config_entries
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import HomeAssistant

from custom_components.opus_greennet.api import (
    LOGOUT_TIMEOUT,
    OpusConnectionError,
    OpusGatewayClient,
    OpusRateLimitedError,
    OpusResponseError,
)
from custom_components.opus_greennet.const import DOMAIN
from custom_components.opus_greennet.coordinator import GatewayMismatchError
from custom_components.opus_greennet.discovery import async_read_gateway_id
from tests.test_gateway_generation_client import (
    INFO,
    LOGIN_OK,
    PASSWORD,
    PIN,
    TOKEN,
    FakeResponse,
    FakeSession,
    _legacy,
    _new,
)

EAG_ID = "AABB0011"
LOGOUT_URL = "https://192.168.1.5:443/auth/logout"
WEBUI_DATA = {
    "eag_id": EAG_ID,
    "host": "192.168.1.5",
    "port": 443,
    "username": "installer",
    "password": PASSWORD,
    "generation": "webui2026",
    "certificate_fingerprint": PIN,
}
LEGACY_DATA = {
    "eag_id": EAG_ID,
    "host": "192.168.1.5",
    "port": 8080,
    "username": "admin",
    "password": EAG_ID,
}


def _logouts(session: FakeSession) -> list[Any]:
    return [call for call in session.calls if call.url.endswith("/auth/logout")]


async def _logged_in(session: FakeSession) -> OpusGatewayClient:
    client = _new(session)
    await client.async_get("/system/info")
    return client


# ── client ─────────────────────────────────────────────────────────────────


async def test_logout_ends_the_session_of_the_token_once():
    session = FakeSession(
        FakeResponse(200, LOGIN_OK), FakeResponse(200, INFO), FakeResponse(200, "")
    )
    client = await _logged_in(session)

    await client.async_logout()
    await client.async_logout()

    (call,) = _logouts(session)
    assert call.method == "POST"
    assert call.url == LOGOUT_URL
    assert call.headers == {"Authorization": f"Bearer {TOKEN}"}
    assert call.allow_redirects is False
    assert call.timeout.total == LOGOUT_TIMEOUT
    assert isinstance(call.ssl, aiohttp.Fingerprint)
    assert "json" not in vars(call)
    assert len(session.calls) == 3


async def test_logout_without_a_token_sends_nothing():
    session = FakeSession()

    await _new(session).async_logout()

    assert session.calls == []


async def test_an_earlier_generation_gateway_is_never_logged_out():
    session = FakeSession(FakeResponse(200, INFO))
    client = _legacy(session)
    await client.async_get("/system/info")

    await client.async_logout()

    assert _logouts(session) == []
    assert len(session.calls) == 1


@pytest.mark.parametrize(
    "outcome",
    [
        TimeoutError(),
        aiohttp.ClientConnectionError("refused"),
        aiohttp.ServerFingerprintMismatch(b"x" * 32, b"y" * 32, "192.168.1.5", 443),
        FakeResponse(500, ""),
    ],
    ids=["timeout", "connection_error", "certificate_changed", "error_status"],
)
async def test_a_failed_logout_is_only_logged(
    outcome: BaseException | FakeResponse, caplog: pytest.LogCaptureFixture
):
    session = FakeSession(FakeResponse(200, LOGIN_OK), FakeResponse(200, INFO), outcome)
    client = await _logged_in(session)

    with caplog.at_level(logging.DEBUG, logger="custom_components.opus_greennet"):
        await client.async_logout()

    assert len(_logouts(session)) == 1
    assert "logout" in caplog.text
    assert TOKEN not in caplog.text
    assert PASSWORD not in caplog.text


async def test_no_new_login_after_the_logout():
    """A request after the logout must not open a new session."""
    session = FakeSession(
        FakeResponse(200, LOGIN_OK), FakeResponse(200, INFO), FakeResponse(200, "")
    )
    client = await _logged_in(session)
    await client.async_logout()

    with pytest.raises(OpusConnectionError):
        await client.async_get("/system/info")

    assert len(session.calls) == 3


class _GatedLoginSession(FakeSession):
    """Holds every login until ``gate`` is set, like a slow gateway."""

    def __init__(self, *outcomes: BaseException | FakeResponse) -> None:
        super().__init__(*outcomes)
        self.gate = asyncio.Event()

    def post(self, url: str, **kwargs: Any) -> Any:
        context = super().post(url, **kwargs)
        if not url.endswith("/auth/login"):
            return context
        gate = self.gate

        class _Gated:
            async def __aenter__(self) -> FakeResponse:
                await gate.wait()
                return await context.__aenter__()

            async def __aexit__(self, *exc_info: object) -> None:
                await context.__aexit__(*exc_info)

        return _Gated()


async def test_a_login_on_its_way_during_the_logout_is_ended_too():
    """A token that arrives after the logout is logged out, not kept."""
    session = _GatedLoginSession(FakeResponse(200, LOGIN_OK), FakeResponse(200, ""))
    client = _new(session)
    first = asyncio.create_task(client.async_get("/system/info"))
    waiting = asyncio.create_task(client.async_get("/system/info"))
    while not session.calls:
        await asyncio.sleep(0)

    await client.async_logout()
    assert _logouts(session) == []
    session.gate.set()

    for request in (first, waiting):
        with pytest.raises(OpusConnectionError):
            await request
    assert [call.url.rsplit("/", 1)[-1] for call in session.calls] == [
        "login",
        "logout",
    ]
    (call,) = _logouts(session)
    assert call.headers == {"Authorization": f"Bearer {TOKEN}"}
    assert call.timeout.total == LOGOUT_TIMEOUT


# ── Home Assistant: unload and stop ────────────────────────────────────────


def _entry(data: dict[str, Any]) -> ConfigEntry:
    return config_entries.ConfigEntry(
        version=1,
        minor_version=1,
        domain=DOMAIN,
        title=f"Opus GreenNet ({EAG_ID})",
        data=data,
        source=config_entries.SOURCE_USER,
        options={},
        unique_id=EAG_ID,
        discovery_keys={},
        subentries_data=None,
    )


async def _set_up(
    hass: HomeAssistant,
    data: dict[str, Any],
    session: FakeSession,
    *,
    failure: Exception | None = None,
    state: ConfigEntryState = ConfigEntryState.LOADED,
) -> tuple[ConfigEntry, OpusGatewayClient]:
    """Set up an entry with a stand-in coordinator; return it and its client.

    With ``failure`` the coordinator logs in (it reads the system information)
    and then fails its setup with that error.
    """
    clients: list[OpusGatewayClient] = []

    def coordinator(
        _hass: HomeAssistant, client: OpusGatewayClient, *_: Any, **__: Any
    ):
        clients.append(client)
        mock = MagicMock()
        mock.gateway_info = {}
        mock.async_restore_setting_guards = AsyncMock()
        mock.async_unload = AsyncMock()

        async def setup() -> None:
            if failure is not None:
                await client.async_get("/system/info")
                raise failure

        mock.async_setup = AsyncMock(side_effect=setup)
        return mock

    entry = _entry(data)
    with (
        patch("custom_components.opus_greennet.OpusGreenNetCoordinator", coordinator),
        patch(
            "custom_components.opus_greennet.async_get_clientsession",
            return_value=session,
        ),
        patch(
            "custom_components.opus_greennet.async_get_basic_session",
            return_value=session,
        ),
        patch(
            "custom_components.opus_greennet.async_resolve_host",
            AsyncMock(return_value=[]),
        ),
        patch.object(hass.config_entries, "async_forward_entry_setups", AsyncMock()),
    ):
        await hass.config_entries.async_add(entry)
        await hass.async_block_till_done()
    assert entry.state is state
    (client,) = clients
    return entry, client


async def _unload(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    with patch.object(
        hass.config_entries, "async_unload_platforms", AsyncMock(return_value=True)
    ):
        result = await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
    return result


async def test_unloading_the_entry_logs_out_exactly_once(hass: HomeAssistant):
    session = FakeSession(
        FakeResponse(200, LOGIN_OK), FakeResponse(200, INFO), FakeResponse(200, "")
    )
    entry, client = await _set_up(hass, WEBUI_DATA, session)
    await client.async_get("/system/info")

    assert await _unload(hass, entry)

    assert entry.state is ConfigEntryState.NOT_LOADED
    (call,) = _logouts(session)
    assert call.headers == {"Authorization": f"Bearer {TOKEN}"}


@pytest.mark.parametrize(
    "outcome",
    [TimeoutError(), aiohttp.ClientConnectionError("refused"), FakeResponse(503, "")],
    ids=["timeout", "connection_error", "error_status"],
)
async def test_a_failed_logout_does_not_block_unloading(
    hass: HomeAssistant, outcome: BaseException | FakeResponse
):
    session = FakeSession(FakeResponse(200, LOGIN_OK), FakeResponse(200, INFO), outcome)
    entry, client = await _set_up(hass, WEBUI_DATA, session)
    await client.async_get("/system/info")

    assert await _unload(hass, entry)

    assert entry.state is ConfigEntryState.NOT_LOADED
    assert len(_logouts(session)) == 1


async def test_stopping_home_assistant_logs_out_exactly_once(hass: HomeAssistant):
    session = FakeSession(
        FakeResponse(200, LOGIN_OK), FakeResponse(200, INFO), FakeResponse(200, "")
    )
    entry, client = await _set_up(hass, WEBUI_DATA, session)
    await client.async_get("/system/info")

    hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
    await hass.async_block_till_done()
    assert len(_logouts(session)) == 1

    # A later unload has no session left to end.
    assert await _unload(hass, entry)
    assert len(_logouts(session)) == 1


async def test_an_entry_without_a_token_sends_no_logout(hass: HomeAssistant):
    session = FakeSession()
    entry, _client = await _set_up(hass, WEBUI_DATA, session)

    hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
    await hass.async_block_till_done()
    assert await _unload(hass, entry)

    assert session.calls == []


async def test_an_earlier_generation_entry_sends_no_logout(hass: HomeAssistant):
    session = FakeSession(FakeResponse(200, INFO))
    entry, client = await _set_up(hass, LEGACY_DATA, session)
    await client.async_get("/system/info")

    hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
    await hass.async_block_till_done()
    assert await _unload(hass, entry)

    assert _logouts(session) == []
    assert len(session.calls) == 1


@pytest.mark.parametrize(
    ("failure", "state"),
    [
        (OpusConnectionError("offline"), ConfigEntryState.SETUP_RETRY),
        (GatewayMismatchError("other gateway"), ConfigEntryState.SETUP_ERROR),
    ],
    ids=["not_ready", "wrong_gateway"],
)
async def test_a_failed_setup_after_the_login_logs_out_once(
    hass: HomeAssistant, failure: Exception, state: ConfigEntryState
):
    """Each retry of a failed setup logs in anew; its session must not stay."""
    session = FakeSession(
        FakeResponse(200, LOGIN_OK), FakeResponse(200, INFO), FakeResponse(200, "")
    )
    entry, _client = await _set_up(
        hass, WEBUI_DATA, session, failure=failure, state=state
    )

    (call,) = _logouts(session)
    assert call.headers == {"Authorization": f"Bearer {TOKEN}"}

    # Stopping Home Assistant afterwards sends nothing more.
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
    await hass.async_block_till_done()
    assert len(_logouts(session)) == 1
    await hass.config_entries.async_unload(entry.entry_id)


async def test_a_rejected_login_at_setup_sends_no_logout(hass: HomeAssistant):
    session = FakeSession(FakeResponse(401, ""))
    await _set_up(
        hass,
        WEBUI_DATA,
        session,
        failure=OpusConnectionError("not reached"),
        state=ConfigEntryState.SETUP_ERROR,
    )

    assert _logouts(session) == []
    assert len(session.calls) == 1


@pytest.mark.parametrize("valid", [True, False])
async def test_validation_closes_its_temporary_session(hass, valid):
    session = FakeSession(
        FakeResponse(200, LOGIN_OK),
        FakeResponse(200, INFO if valid else "{}"),
        FakeResponse(200, ""),
    )
    with patch(
        "custom_components.opus_greennet.discovery.async_get_clientsession",
        return_value=session,
    ):
        if valid:
            assert await async_read_gateway_id(hass, WEBUI_DATA) == EAG_ID
        else:
            with pytest.raises(OpusResponseError):
                await async_read_gateway_id(hass, WEBUI_DATA)
    assert len(_logouts(session)) == 1


async def test_login_cooldown_survives_new_clients_for_the_same_gateway(hass):
    refused = FakeResponse(
        429, '{"error":"RATE_LIMITED","retryAfter":30}', {"Retry-After": "30"}
    )
    session = FakeSession(refused, refused, refused)
    with (
        patch(
            "custom_components.opus_greennet.discovery.async_get_clientsession",
            return_value=session,
        ),
        patch(
            "custom_components.opus_greennet.api.monotonic", return_value=100
        ) as clock,
    ):
        for host in ("Gateway.local.", "gateway.local", "other.local"):
            with pytest.raises(OpusRateLimitedError):
                await async_read_gateway_id(hass, {**WEBUI_DATA, "host": host})
        assert len(session.calls) == 2
        clock.return_value = 130
        with pytest.raises(OpusRateLimitedError):
            await async_read_gateway_id(hass, {**WEBUI_DATA, "host": "gateway.local"})
        assert len(session.calls) == 3
