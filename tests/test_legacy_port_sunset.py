"""Repair notice for an entry that still uses plain HTTP on a gateway with 2.x.

Gateways with firmware 2.x still answer on the old HTTP port, but that port
goes away with a coming firmware update. An entry of the earlier generation
then loses its connection. The notice points to Reconfigure; nothing is
changed automatically and nothing is sent to the gateway for it.
"""

from __future__ import annotations

from typing import Any

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir

from custom_components.opus_greennet.api import OpusGatewayClient
from custom_components.opus_greennet.const import DOMAIN
from custom_components.opus_greennet.entity import ISSUE_LEGACY_PORT_SUNSET
from custom_components.opus_greennet.protocol import firmware_major_version
from tests.fake_gateway import FakeGateway
from tests.ha_helpers import setup_bridge

HTTPS_PORT = 443


def _issue(hass: HomeAssistant, entry_id: str) -> ir.IssueEntry | None:
    return ir.async_get(hass).async_get_issue(
        DOMAIN, f"{ISSUE_LEGACY_PORT_SUNSET}_{entry_id}"
    )


def _client_on_fake_gateway(gateway: FakeGateway):
    """Return a client factory that reaches the fake gateway for any entry.

    The fake gateway speaks plain HTTP only. An entry switched to HTTPS keeps
    its own data (generation, port 443); only the connection goes to the fake.
    """
    created: list[dict[str, Any]] = []

    def factory(session, host, port, username, password, **kwargs):
        created.append({"port": port, **kwargs})
        return OpusGatewayClient(session, host, gateway.port, username, password)

    return factory, created


@pytest.mark.parametrize(
    "version", ["OPUS-GW v1.21.31", "1.21.30", "OPUS-IQ-DOT 1.21.34"]
)
async def test_firmware_1_21_on_http_raises_no_notice(
    hass: HomeAssistant, gateway: FakeGateway, version: str
) -> None:
    gateway.system_info = {"version": version}
    entry = await setup_bridge(hass, gateway)
    assert entry.state is ConfigEntryState.LOADED
    assert _issue(hass, entry.entry_id) is None


async def test_firmware_1_21_with_2_x_app_and_api_versions_raises_no_notice(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    """Version fields of an OPUS-IQ-DOT with firmware 1.21.30 (seen on hardware).

    Its app and API versions are 2.x numbers; only the firmware version counts.
    """
    gateway.system_info = {
        "version": "OPUS-IQ-DOT v1.21.30_2025-07-31T10:52:05Z",
        "appVersion": "2.15.1.0",
        "apiVersion": "2.6.12.0",
    }
    entry = await setup_bridge(hass, gateway)
    assert entry.state is ConfigEntryState.LOADED
    assert _issue(hass, entry.entry_id) is None


@pytest.mark.parametrize("version", ["OPUS-GW 2.1.002", "2.4.1", "OPUS-GW v2.0"])
async def test_firmware_2_on_http_raises_a_notice(
    hass: HomeAssistant, gateway: FakeGateway, version: str
) -> None:
    gateway.system_info = {"version": version}
    entry = await setup_bridge(hass, gateway)
    # The entry keeps working on its HTTP port; nothing was changed.
    assert entry.state is ConfigEntryState.LOADED
    assert "generation" not in entry.data
    issue = _issue(hass, entry.entry_id)
    assert issue is not None
    assert issue.is_fixable is False
    assert issue.is_persistent is False
    assert issue.severity is ir.IssueSeverity.WARNING
    assert issue.translation_key == ISSUE_LEGACY_PORT_SUNSET
    # Gateway text is not shown in the notice.
    assert issue.translation_placeholders is None


async def test_firmware_2_on_https_raises_no_notice(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    gateway.system_info = {"version": "OPUS-GW 2.1.002"}
    factory, created = _client_on_fake_gateway(gateway)
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("custom_components.opus_greennet.OpusGatewayClient", factory)
        entry = await setup_bridge(hass, gateway)
        # The same switch Reconfigure performs for a WebUI 2026 gateway.
        hass.config_entries.async_update_entry(
            entry,
            data={
                **entry.data,
                "port": HTTPS_PORT,
                "generation": "webui2026",
                "certificate_fingerprint": "00" * 32,
            },
        )
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert created[-1]["port"] == HTTPS_PORT
    assert created[-1]["generation"] == "webui2026"
    assert _issue(hass, entry.entry_id) is None


async def test_notice_goes_away_after_switching_to_https(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    gateway.system_info = {"version": "OPUS-GW 2.1.002"}
    factory, _ = _client_on_fake_gateway(gateway)
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("custom_components.opus_greennet.OpusGatewayClient", factory)
        entry = await setup_bridge(hass, gateway)
        assert _issue(hass, entry.entry_id) is not None
        hass.config_entries.async_update_entry(
            entry,
            data={
                **entry.data,
                "port": HTTPS_PORT,
                "generation": "webui2026",
                "certificate_fingerprint": "00" * 32,
            },
        )
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert _issue(hass, entry.entry_id) is None


async def test_switched_entry_clears_the_notice_even_if_the_gateway_is_down(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    """A stale notice must not outlive the switch while the gateway restarts."""
    gateway.system_info = {"version": "OPUS-GW 2.1.002"}
    entry = await setup_bridge(hass, gateway)
    assert _issue(hass, entry.entry_id) is not None
    await gateway.stop()
    hass.config_entries.async_update_entry(
        entry,
        data={
            **entry.data,
            "port": HTTPS_PORT,
            "generation": "webui2026",
            "certificate_fingerprint": "00" * 32,
        },
    )
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert _issue(hass, entry.entry_id) is None


async def test_notice_goes_away_with_the_entry(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    gateway.system_info = {"version": "OPUS-GW 2.1.002"}
    entry = await setup_bridge(hass, gateway)
    assert _issue(hass, entry.entry_id) is not None
    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert _issue(hass, entry.entry_id) is None


@pytest.mark.parametrize(
    ("version", "major"),
    [
        ("OPUS-GW 2.1.002", 2),
        ("OPUS-GW v1.21.31", 1),
        ("OPUS-IQ-DOT v1.21.30_2025-07-31T10:52:05Z", 1),
        ("2.4.1", 2),
        ("FW 3", None),
        ("OPUS-GW test", None),
        ("", None),
        (None, None),
        (241, None),
        (2.4, None),
        (["2.4.1"], None),
    ],
)
def test_firmware_major_version(version: object, major: int | None) -> None:
    assert firmware_major_version(version) == major
