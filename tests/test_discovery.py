"""Finding the gateway in the local network (mDNS) for setup and migration."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from ipaddress import ip_address
from typing import Any
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

import pytest
from homeassistant import config_entries
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers.service_info.zeroconf import ZeroconfServiceInfo
from zeroconf import IPVersion, ServiceStateChange

from custom_components.opus_greennet.api import OpusConnectionError
from custom_components.opus_greennet.const import DOMAIN
from custom_components.opus_greennet.coordinator import OpusGreenNetCoordinator
from custom_components.opus_greennet.discovery import (
    MAX_ANNOUNCED,
    ZEROCONF_TYPE,
    GatewayEndpoint,
    async_browse_gateway_hosts,
    async_locate_gateway,
)
from tests.fake_gateway import FakeGateway, device_object
from tests.ha_helpers import (
    setup_bridge,
    submit_connection,
)

DISCOVERY = "custom_components.opus_greennet.discovery"
CONFIG_FLOW = "custom_components.opus_greennet.config_flow"


async def _legacy_entry(
    hass: HomeAssistant, eag_id: str, **data: str
) -> config_entries.ConfigEntry:
    """Add an entry as the former MQTT transport created it, and set it up."""
    entry = config_entries.ConfigEntry(
        version=1,
        minor_version=1,
        domain=DOMAIN,
        title=f"Opus GreenNet ({eag_id})",
        data={"eag_id": eag_id, **data},
        source=config_entries.SOURCE_USER,
        options={},
        unique_id=eag_id,
        discovery_keys={},
        subentries_data=None,
    )
    await hass.config_entries.async_add(entry)
    await hass.async_block_till_done()
    return entry


@pytest.fixture
def found_hosts() -> Iterator[list[str]]:
    """Addresses the mDNS search reports; the REST port is the fake's port."""
    hosts: list[str] = []
    with patch(
        f"{DISCOVERY}.async_browse_gateway_hosts", AsyncMock(return_value=hosts)
    ):
        yield hosts


@pytest.fixture(autouse=True)
def rest_port(gateway: FakeGateway) -> Iterator[None]:
    """Default credentials use the fake gateway's port instead of 8080."""
    with patch(f"{DISCOVERY}.DEFAULT_PORT", gateway.port):
        yield


def _announcement(host: str, **properties: str) -> ZeroconfServiceInfo:
    address = ip_address(host)
    return ZeroconfServiceInfo(
        ip_address=address,
        ip_addresses=[address],
        port=80,
        hostname="opusshgw.local.",
        type=ZEROCONF_TYPE,
        name=f"opusshgw.{ZEROCONF_TYPE}",
        properties=properties,
    )


async def _discover(hass: HomeAssistant, host: str, **properties: str) -> Any:
    return await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": config_entries.SOURCE_ZEROCONF},
        data=_announcement(host, **properties),
    )


# ── mDNS search ─────────────────────────────────────────────────────────────


async def test_search_needs_the_zeroconf_integration(hass: HomeAssistant) -> None:
    assert await async_browse_gateway_hosts(hass) == []


async def test_search_collects_ipv4_addresses_of_announced_gateways(
    hass: HomeAssistant,
) -> None:
    hass.config.components.add("zeroconf")
    aiozc = MagicMock()

    def browser(zc: Any, types: list[str], handlers: list[Any]) -> MagicMock:
        assert types == [ZEROCONF_TYPE]
        for name, change in (
            ("a._enocean._tcp.local.", ServiceStateChange.Added),
            ("b._enocean._tcp.local.", ServiceStateChange.Updated),
            ("c._enocean._tcp.local.", ServiceStateChange.Added),
            ("gone._enocean._tcp.local.", ServiceStateChange.Removed),
        ):
            handlers[0](
                zeroconf=zc, service_type=ZEROCONF_TYPE, name=name, state_change=change
            )
        return MagicMock(async_cancel=AsyncMock())

    addresses = {
        "a._enocean._tcp.local.": ["192.168.2.10"],
        "b._enocean._tcp.local.": ["192.168.2.10", "192.168.2.11"],
    }

    def service_info(service_type: str, name: str) -> MagicMock:
        info = MagicMock()
        # c does not answer the resolution request.
        info.async_request = AsyncMock(return_value=name in addresses)

        def parsed(version: IPVersion) -> list[str]:
            assert version is IPVersion.V4Only
            return addresses[name]

        info.parsed_addresses = parsed
        return info

    with (
        patch(
            f"{DISCOVERY}.ha_zeroconf.async_get_async_instance",
            AsyncMock(return_value=aiozc),
        ),
        patch(f"{DISCOVERY}.AsyncServiceBrowser", side_effect=browser),
        patch(f"{DISCOVERY}.AsyncServiceInfo", side_effect=service_info),
        patch(f"{DISCOVERY}.BROWSE_SECONDS", 0),
    ):
        assert await async_browse_gateway_hosts(hass) == [
            "192.168.2.10",
            "192.168.2.11",
        ]


async def test_many_unanswered_names_do_not_hold_up_the_search(
    hass: HomeAssistant,
) -> None:
    """Any device can announce names; the setup of an entry waits for the search."""
    hass.config.components.add("zeroconf")
    asked: list[str] = []

    def browser(zc: Any, types: list[str], handlers: list[Any]) -> MagicMock:
        for name in ("a", *(f"x{number}" for number in range(500))):
            handlers[0](
                zeroconf=zc,
                service_type=ZEROCONF_TYPE,
                name=f"{name}.{ZEROCONF_TYPE}",
                state_change=ServiceStateChange.Added,
            )
        return MagicMock(async_cancel=AsyncMock())

    def service_info(service_type: str, name: str) -> MagicMock:
        async def request(zc: Any, timeout: float) -> bool:
            asked.append(name)
            if name.startswith("a."):
                return True
            await asyncio.sleep(0.05)
            return False

        info = MagicMock(async_request=request)
        info.parsed_addresses = lambda version: ["192.168.2.10"]
        return info

    with (
        patch(
            f"{DISCOVERY}.ha_zeroconf.async_get_async_instance",
            AsyncMock(return_value=MagicMock()),
        ),
        patch(f"{DISCOVERY}.AsyncServiceBrowser", side_effect=browser),
        patch(f"{DISCOVERY}.AsyncServiceInfo", side_effect=service_info),
        patch(f"{DISCOVERY}.BROWSE_SECONDS", 0),
    ):
        async with asyncio.timeout(1):
            assert await async_browse_gateway_hosts(hass) == ["192.168.2.10"]
    assert len(asked) == MAX_ANNOUNCED


async def test_locate_sends_nothing_to_the_announced_gateway(
    hass: HomeAssistant, gateway: FakeGateway, found_hosts: list[str]
) -> None:
    """An announcement is no proof of identity: no default password goes out."""
    found_hosts[:] = [gateway.host]
    requests = len(gateway.requests)
    with patch(f"{DISCOVERY}.async_read_gateway_id") as read_gateway_id:
        assert await async_locate_gateway(hass, gateway.eurid) == gateway.host
    read_gateway_id.assert_not_called()
    assert len(gateway.requests) == requests


async def test_locate_attributes_no_address_among_several_gateways(
    hass: HomeAssistant, found_hosts: list[str]
) -> None:
    found_hosts[:] = ["192.168.2.10", "192.168.2.11"]
    assert await async_locate_gateway(hass, "AABB0011") is None
    found_hosts[:] = []
    assert await async_locate_gateway(hass, "AABB0011") is None


# ── migration of former MQTT entries at setup ───────────────────────────────


def _assert_warned(form: Any, address: str) -> None:
    """Check that the form says where the address comes from, without a password."""
    assert form["step_id"] == "reauth_announced"
    assert form["description_placeholders"]["announced"] == address
    host, password = (
        next(key for key in form["data_schema"].schema if str(key) == name)
        for name in ("host", "password")
    )
    assert host.default() == address
    assert password.description == {"suggested_value": None}


async def test_an_address_an_earlier_version_stored_is_not_trusted_either(
    hass: HomeAssistant, gateway: FakeGateway, found_hosts: list[str]
) -> None:
    """It was announced too; an entry with a checked one has a password."""
    entry = await _legacy_entry(hass, gateway.eurid, host=gateway.host)
    flow_id = hass.config_entries.flow.async_progress_by_handler(DOMAIN)[0]["flow_id"]
    form = await hass.config_entries.flow.async_configure(flow_id)
    _assert_warned(form, gateway.host)
    # A form with a mistake keeps what was entered, and the warning.
    form = await submit_connection(
        hass, flow_id, {**gateway.config, "password": "wrong"}
    )
    assert form["step_id"] == "reauth_announced"
    assert form["errors"] == {"base": "invalid_auth"}
    result = await submit_connection(hass, flow_id, gateway.config)
    assert result["reason"] == "reauth_successful"
    await hass.async_block_till_done()
    assert entry.data == {"eag_id": gateway.eurid, **gateway.config}


async def test_legacy_entry_asks_for_the_password_at_the_found_address(
    hass: HomeAssistant, gateway: FakeGateway, found_hosts: list[str]
) -> None:
    gateway.devices = [device_object("DEV1", "D2-01-01")]
    found_hosts[:] = [gateway.host]
    requests = len(gateway.requests)
    entry = await _legacy_entry(hass, gateway.eurid)
    # Nobody has checked the address: it is not stored, and nothing was sent.
    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert entry.data == {"eag_id": gateway.eurid}
    assert len(gateway.requests) == requests
    flow_id = hass.config_entries.flow.async_progress_by_handler(DOMAIN)[0]["flow_id"]
    form = await hass.config_entries.flow.async_configure(flow_id)
    _assert_warned(form, gateway.host)
    result = await submit_connection(hass, flow_id, gateway.config)
    assert result["reason"] == "reauth_successful"
    await hass.async_block_till_done()
    await gateway.wait_for_stream()
    assert entry.state is ConfigEntryState.LOADED
    assert entry.data == {"eag_id": gateway.eurid, **gateway.config}
    assert entry.runtime_data.coordinator.get_device("DEV1") is not None


async def test_legacy_entry_asks_only_for_the_password_when_it_was_changed(
    hass: HomeAssistant, gateway: FakeGateway, found_hosts: list[str]
) -> None:
    gateway.password = "changed"
    found_hosts[:] = [gateway.host]
    entry = await _legacy_entry(hass, gateway.eurid)
    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert "host" not in entry.data
    flow_id = hass.config_entries.flow.async_progress_by_handler(DOMAIN)[0]["flow_id"]
    form = await hass.config_entries.flow.async_configure(flow_id)
    _assert_warned(form, gateway.host)
    result = await submit_connection(hass, flow_id, gateway.config)
    assert result["reason"] == "reauth_successful"
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED


async def test_legacy_entry_asks_for_the_address_when_nothing_is_found(
    hass: HomeAssistant, gateway: FakeGateway, found_hosts: list[str]
) -> None:
    entry = await _legacy_entry(hass, gateway.eurid)
    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert "host" not in entry.data
    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert [flow["context"]["source"] for flow in flows] == ["reauth"]


# ── zeroconf discovery flow ─────────────────────────────────────────────────


async def test_discovery_completes_a_legacy_entry_and_ends_its_reauth(
    hass: HomeAssistant, gateway: FakeGateway, found_hosts: list[str]
) -> None:
    gateway.devices = [device_object("DEV1", "D2-01-01")]
    entry = await _legacy_entry(hass, gateway.eurid)
    assert entry.state is ConfigEntryState.SETUP_ERROR

    result = await _discover(hass, gateway.host, serial="2109201800000128")
    assert result["step_id"] == "adopt_address"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "address_updated"
    await hass.async_block_till_done()
    await gateway.wait_for_stream()
    assert entry.state is ConfigEntryState.LOADED
    assert entry.data == {"eag_id": gateway.eurid, **gateway.config}
    # The reload ended the reauthentication that asked for the address.
    assert not hass.config_entries.flow.async_progress_by_handler(DOMAIN)


async def test_discovery_updates_a_changed_address_of_an_unreachable_gateway(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    with patch.object(gateway, "host", "localhost"):
        entry = await setup_bridge(hass, gateway)
    assert entry.data["host"] == "localhost"
    # The entry is not running (for example after a failed setup).
    await hass.config_entries.async_unload(entry.entry_id)
    assert entry.state is ConfigEntryState.NOT_LOADED
    # The configured name no longer leads to the announced address.
    with patch(
        f"{CONFIG_FLOW}.async_resolve_host",
        AsyncMock(return_value=[ip_address("192.0.2.9")]),
    ):
        result = await _discover(hass, "127.0.0.1")
        assert result["step_id"] == "adopt_address"
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["reason"] == "address_updated"
    await hass.async_block_till_done()
    await gateway.wait_for_stream()
    assert entry.data["host"] == "127.0.0.1"
    assert entry.state is ConfigEntryState.LOADED


async def test_an_unreachable_announced_address_is_offered_as_a_new_gateway(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    with patch.object(gateway, "host", "localhost"):
        entry = await setup_bridge(hass, gateway)
    await hass.config_entries.async_unload(entry.entry_id)
    with (
        patch(
            f"{CONFIG_FLOW}.async_resolve_host",
            AsyncMock(return_value=[ip_address("192.0.2.9")]),
        ),
        patch(
            f"{CONFIG_FLOW}.async_read_gateway_id",
            AsyncMock(side_effect=OpusConnectionError("unreachable")),
        ),
    ):
        result = await _discover(hass, "127.0.0.1")
        assert result["step_id"] == "adopt_address"
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"
    assert entry.data["host"] == "localhost"


async def test_a_stored_password_is_not_sent_to_an_updated_gateway(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    """It answers on port 443 as well, and needs the login of its web interface."""
    with patch.object(gateway, "host", "localhost"):
        entry = await setup_bridge(hass, gateway)
    await hass.config_entries.async_unload(entry.entry_id)
    before = len(gateway.requests)
    with (
        patch(
            f"{CONFIG_FLOW}.async_resolve_host",
            AsyncMock(return_value=[ip_address("192.0.2.9")]),
        ),
        patch(
            f"{CONFIG_FLOW}.async_detect_webui_2026",
            AsyncMock(return_value=GatewayEndpoint(443, "ab" * 32)),
        ),
    ):
        result = await _discover(hass, "127.0.0.1")
        assert result["step_id"] == "adopt_address"
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["step_id"] == "user"
    assert len(gateway.requests) == before
    assert entry.data["host"] == "localhost"


async def test_a_removed_entry_leaves_the_announced_gateway_as_a_new_one(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    with patch.object(gateway, "host", "localhost"):
        entry = await setup_bridge(hass, gateway)
    await hass.config_entries.async_unload(entry.entry_id)
    with patch(
        f"{CONFIG_FLOW}.async_resolve_host",
        AsyncMock(return_value=[ip_address("192.0.2.9")]),
    ):
        result = await _discover(hass, "127.0.0.1")
    assert result["step_id"] == "adopt_address"
    await hass.config_entries.async_remove(entry.entry_id)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"


async def test_discovery_updates_the_address_of_a_loaded_gateway_that_is_down(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    with patch.object(gateway, "host", "localhost"):
        entry = await setup_bridge(hass, gateway)
    with (
        patch.object(
            OpusGreenNetCoordinator,
            "available",
            new_callable=PropertyMock,
            return_value=False,
        ),
        patch(
            f"{CONFIG_FLOW}.async_resolve_host",
            AsyncMock(return_value=[ip_address("192.0.2.9")]),
        ),
    ):
        result = await _discover(hass, "127.0.0.1")
        assert result["step_id"] == "adopt_address"
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["reason"] == "address_updated"
    await hass.async_block_till_done()
    await gateway.wait_for_stream()
    assert entry.data["host"] == "127.0.0.1"
    assert entry.state is ConfigEntryState.LOADED


async def test_discovery_sends_no_credentials_while_the_gateway_answers(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    """Any device in the LAN can announce the service; the password stays."""
    with patch.object(gateway, "host", "localhost"):
        entry = await setup_bridge(hass, gateway)
    assert entry.runtime_data.coordinator.available
    requests = len(gateway.requests)
    data = dict(entry.data)
    # The configured name leads elsewhere, so the announcement looks like a
    # new address of the gateway.
    with (
        patch(
            f"{CONFIG_FLOW}.async_resolve_host",
            AsyncMock(return_value=[ip_address("192.0.2.9")]),
        ),
        patch(f"{CONFIG_FLOW}.async_read_gateway_id") as read_gateway_id,
    ):
        result = await _discover(hass, "127.0.0.1")
    read_gateway_id.assert_not_called()
    assert len(gateway.requests) == requests
    # Offered as a gateway of its own, which the person has to confirm.
    assert result["type"] is FlowResultType.FORM
    await hass.async_block_till_done()
    assert dict(entry.data) == data
    assert entry.state is ConfigEntryState.LOADED


async def test_discovery_keeps_a_host_name_that_leads_to_the_announced_address(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    with patch.object(gateway, "host", "localhost"):
        entry = await setup_bridge(hass, gateway)
    requests = len(gateway.requests)
    with patch(
        f"{CONFIG_FLOW}.async_resolve_host",
        AsyncMock(return_value=[ip_address("127.0.0.1")]),
    ):
        result = await _discover(hass, "127.0.0.1")
    assert result["reason"] == "already_configured"
    await hass.async_block_till_done()
    # The chosen name stays, nothing is asked of the announced address and the
    # entry is not reloaded.
    assert entry.data["host"] == "localhost"
    assert entry.state is ConfigEntryState.LOADED
    assert len(gateway.requests) == requests


async def test_discovery_of_the_known_address_changes_nothing(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    entry = await setup_bridge(hass, gateway)
    requests = len(gateway.requests)
    result = await _discover(hass, gateway.host)
    assert result["reason"] == "already_configured"
    assert entry.state is ConfigEntryState.LOADED
    # No request: the address alone identifies the entry.
    assert len(gateway.requests) == requests


async def test_discovery_offers_a_new_gateway_with_its_address(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    result = await _discover(hass, gateway.host, serial="2109201800000128")
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"
    host = next(key for key in result["data_schema"].schema if str(key) == "host")
    assert host.default() == gateway.host
    flow = hass.config_entries.flow.async_get(result["flow_id"])
    assert flow["context"]["title_placeholders"] == {"host": gateway.host}
    assert flow["context"]["unique_id"] == "serial-2109201800000128"

    result = await submit_connection(hass, result["flow_id"], gateway.config)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["result"].unique_id == gateway.eurid
    await hass.async_block_till_done()


async def test_discovery_of_another_gateway_leaves_entries_alone(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    """A gateway that is not the configured one is offered as a new one."""
    unreachable = await _legacy_entry(hass, "55667788")
    # The default credentials of entry 11223344 work, but the EURID differs.
    gateway.password = "11223344"
    entry = await _legacy_entry(hass, "11223344")
    result = await _discover(hass, gateway.host)
    assert result["type"] is FlowResultType.FORM
    assert "host" not in entry.data
    assert "host" not in unreachable.data


async def test_ignored_gateway_stays_ignored(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    result = await _discover(hass, gateway.host, serial="2109201800000128")
    await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": config_entries.SOURCE_IGNORE},
        data={"unique_id": "serial-2109201800000128", "title": "OPUS"},
    )
    result = await _discover(hass, gateway.host, serial="2109201800000128")
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


async def test_discovery_ignores_ipv6_announcements(hass: HomeAssistant) -> None:
    result = await _discover(hass, "fe80::1")
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "not_ipv4_address"


async def test_an_unclear_https_port_at_a_new_address_sends_no_password(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    """It stays open whether the gateway there needs another login."""
    with patch.object(gateway, "host", "localhost"):
        entry = await setup_bridge(hass, gateway)
    await hass.config_entries.async_unload(entry.entry_id)
    before = len(gateway.requests)
    with (
        patch(
            f"{CONFIG_FLOW}.async_resolve_host",
            AsyncMock(return_value=[ip_address("192.0.2.9")]),
        ),
        patch(
            f"{CONFIG_FLOW}.async_detect_webui_2026",
            AsyncMock(side_effect=OpusConnectionError("no answer")),
        ),
    ):
        result = await _discover(hass, "127.0.0.1")
        assert result["step_id"] == "adopt_address"
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["step_id"] == "user"
    assert len(gateway.requests) == before
    assert entry.data["host"] == "localhost"
