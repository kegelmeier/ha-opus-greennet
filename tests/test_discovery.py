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
from homeassistant.helpers.translation import async_get_translations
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
# An answer to "Which gateway is it?"; the others are the IDs of the entries.
NEW = {"announced_gateway": "new"}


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


def _choices(form: Any) -> list[str]:
    """Return the gateways a form offers, by their titles."""
    (selector,) = form["data_schema"].schema.values()
    return [option["label"] for option in selector.config["options"]]


async def _choose(hass: HomeAssistant, form: Any, entry: Any) -> Any:
    """Answer that the gateway of ``entry`` announced itself."""
    return await submit_connection(
        hass, form["flow_id"], {"announced_gateway": entry.entry_id}
    )


async def _card_title(hass: HomeAssistant, flow: Any) -> str:
    """Return what the card of a flow under "Discovered" is called."""
    texts = await async_get_translations(hass, "en", "config", [DOMAIN])
    title = texts[f"component.{DOMAIN}.config.flow_title"]
    return title.format(**flow["context"]["title_placeholders"])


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
    # Home Assistant starts this flow itself and knows only the entry's title.
    assert await _card_title(hass, flows[0]) == entry.title


# ── zeroconf discovery flow ─────────────────────────────────────────────────


async def test_discovery_completes_a_legacy_entry_and_ends_its_reauth(
    hass: HomeAssistant, gateway: FakeGateway, found_hosts: list[str]
) -> None:
    gateway.devices = [device_object("DEV1", "D2-01-01")]
    entry = await _legacy_entry(hass, gateway.eurid)
    assert entry.state is ConfigEntryState.SETUP_ERROR

    result = await _discover(hass, gateway.host, serial="2109201800000128")
    assert result["step_id"] == "adopt_address"
    result = await _choose(hass, result, entry)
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
        result = await _choose(hass, result, entry)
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
        result = await _choose(hass, result, entry)
        # Which gateway is there stays open, so it is asked again.
        assert result["step_id"] == "adopt_address"
        assert result["errors"] == {"base": "address_not_checked"}
        result = await submit_connection(hass, result["flow_id"], NEW)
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
        result = await _choose(hass, result, entry)
    assert result["errors"] == {"base": "webui_2026_there"}
    assert _choices(result) == [entry.title, "new"]
    assert len(gateway.requests) == before
    assert entry.data["host"] == "localhost"


async def test_the_right_one_of_several_gateways_can_be_chosen_at_once(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    """The announcement does not tell which it is; no other password is sent."""
    other = await _legacy_entry(hass, "0A0B0C0D")
    with patch.object(gateway, "host", "localhost"):
        await setup_bridge(hass, gateway)
    entry = hass.config_entries.async_entry_for_domain_unique_id(DOMAIN, gateway.eurid)
    assert entry is not None and entry is not other
    await hass.config_entries.async_unload(entry.entry_id)
    with patch(
        f"{CONFIG_FLOW}.async_resolve_host",
        AsyncMock(return_value=[ip_address("192.0.2.9")]),
    ):
        result = await _discover(hass, "127.0.0.1")
    assert _choices(result) == [other.title, entry.title, "new"]
    # Whoever only confirms the form sends no password.
    (field,) = result["data_schema"].schema
    assert field.default() == "new"
    with patch(
        f"{CONFIG_FLOW}.async_read_gateway_id", AsyncMock(return_value=gateway.eurid)
    ) as read:
        result = await _choose(hass, result, entry)
        assert result["reason"] == "address_updated"
        (call,) = read.await_args_list
        assert call.args[1]["password"] == entry.data["password"]
        await hass.async_block_till_done()
    assert entry.data["host"] == "127.0.0.1"
    assert "host" not in other.data


async def test_after_a_wrong_choice_the_others_are_left(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    first, second = [
        await _legacy_entry(hass, eag_id) for eag_id in ("0A0B0C0D", "0A0B0C0E")
    ]
    result = await _discover(hass, "127.0.0.1")
    before = len(gateway.requests)
    result = await _choose(hass, result, first)
    assert len(gateway.requests) > before
    assert result["errors"] == {"base": "another_gateway"}
    assert _choices(result) == [second.title, "new"]
    result = await _choose(hass, result, second)
    assert result["step_id"] == "user"


async def test_a_gateway_removed_meanwhile_is_not_confirmed_for_another_one(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    gone, second, third = [
        await _legacy_entry(hass, eag_id)
        for eag_id in ("0A0B0C0D", "0A0B0C0E", "0A0B0C0F")
    ]
    result = await _discover(hass, "127.0.0.1")
    await hass.config_entries.async_remove(gone.entry_id)
    before = len(gateway.requests)
    result = await _choose(hass, result, gone)
    assert len(gateway.requests) == before
    assert not result["errors"]
    assert _choices(result) == [second.title, third.title, "new"]


async def test_an_address_that_cannot_be_checked_leaves_every_choice(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    """Nobody has said that it is another gateway."""
    entries = [await _legacy_entry(hass, eag_id) for eag_id in ("0A0B0C0D", "0A0B0C0E")]
    result = await _discover(hass, "127.0.0.1")
    with patch(
        f"{CONFIG_FLOW}.async_read_gateway_id",
        AsyncMock(side_effect=OpusConnectionError("unreachable")),
    ) as read:
        for tries, entry in enumerate((*entries, entries[0]), 1):
            result = await _choose(hass, result, entry)
            assert _choices(result) == [*(entry.title for entry in entries), "new"]
            assert result["errors"] == {"base": "address_not_checked"}
            assert read.await_count == tries


async def test_another_gateway_is_set_up_without_further_questions(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    for eag_id in ("0A0B0C0D", "0A0B0C0E"):
        await _legacy_entry(hass, eag_id)
    result = await _discover(hass, "127.0.0.1")
    before = len(gateway.requests)
    result = await submit_connection(hass, result["flow_id"], NEW)
    assert result["step_id"] == "user"
    assert len(gateway.requests) == before


async def test_a_gateway_that_answers_again_is_left_out(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    """Its address is right, whatever was announced."""
    first = await _legacy_entry(hass, "0A0B0C0D")
    second = await _legacy_entry(hass, "0A0B0C0E")
    result = await _discover(hass, "127.0.0.1")
    before = len(gateway.requests)
    with patch(f"{CONFIG_FLOW}._gateway_answers", lambda entry: entry is first):
        result = await _choose(hass, result, first)
    assert _choices(result) == [second.title, "new"]
    assert len(gateway.requests) == before
    with patch(f"{CONFIG_FLOW}._gateway_answers", return_value=True):
        result = await _choose(hass, result, second)
    assert result["step_id"] == "user"
    assert len(gateway.requests) == before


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
    result = await _choose(hass, result, entry)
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
        result = await _choose(hass, result, entry)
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
    placeholders = flow["context"]["title_placeholders"]
    assert placeholders == {"host": gateway.host, "name": gateway.host}
    assert await _card_title(hass, flow) == gateway.host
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


async def test_an_unclear_https_port_at_a_new_address_is_named(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    """A firewall can drop the request: then trying again does not help."""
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
        result = await _choose(hass, result, entry)
    assert result["errors"] == {"base": "https_unclear"}
    assert len(gateway.requests) == before
    assert entry.data["host"] == "localhost"
