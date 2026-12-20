"""Find OPUS gateways in the local network.

OPUS gateways announce the service ``_enocean._tcp`` over mDNS (instance
``opusshgw``, port 80 for the web interface). The announcement carries no
EURID, so a candidate is identified by reading ``/system/info`` of its REST
API. With the vendor default credentials (user ``admin``, password = EURID)
an entry of the former MQTT transport, which only knows the EURID, can find
its gateway without asking for the address.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import re
import socket
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Final

from homeassistant.components import network
from homeassistant.components import zeroconf as ha_zeroconf
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_PORT, CONF_USERNAME
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.util.hass_dict import HassKey
from zeroconf import IPVersion, ServiceStateChange, Zeroconf
from zeroconf.asyncio import AsyncServiceBrowser, AsyncServiceInfo

from .api import (
    GENERATION_LEGACY,
    GENERATION_WEBUI_2026,
    GatewayLoginState,
    OpusConnectionError,
    OpusGatewayClient,
    OpusResponseError,
    async_probe_webui_2026_status,
    async_read_certificate_fingerprint,
)
from .const import (
    CONF_CERTIFICATE_FINGERPRINT,
    CONF_GENERATION,
    DEFAULT_PORT,
    DEFAULT_USERNAME,
    WEBUI_2026_PORT,
    log_eurid,
)
from .wire import as_object

_LOGGER = logging.getLogger(__name__)

ZEROCONF_TYPE: Final = "_enocean._tcp.local."
# Time to collect announcements; answers from the shared cache arrive at once.
BROWSE_SECONDS: Final = 3.0
RESOLVE_TIMEOUT_MS: Final = 3000

# The EAG identifier is the gateway's EURID: eight hexadecimal characters.
EAG_ID_PATTERN = re.compile(r"[0-9A-Fa-f]{8}")

type IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address
type IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network

# The gateway speaks plain HTTP with basic authentication (no TLS), so its
# credentials must never travel beyond the local network. Allowlist, not a
# "not global" test: Python's private/reserved flags also cover ranges that
# are no local network (::/8 would reject ::1, 2001::/23 contains Teredo).
LOCAL_NETWORKS: Final[tuple[IPNetwork, ...]] = tuple(
    ipaddress.ip_network(network)
    for network in (
        "10.0.0.0/8",  # RFC 1918
        "172.16.0.0/12",
        "192.168.0.0/16",
        "169.254.0.0/16",  # link-local
        "127.0.0.0/8",  # loopback (tunnels, tests)
        "100.64.0.0/10",  # carrier-grade NAT, also VPN meshes
        "::1/128",
        "fe80::/10",  # link-local
        "fc00::/7",  # unique local
    )
)
# Upper bound for resolving a host name before the connection attempt.
RESOLVE_HOST_SECONDS: Final = 5.0


def parse_host_literal(host: str) -> IPAddress | None:
    """Return ``host`` as an IP address, or None for a host name."""
    literal = host.strip()
    if literal.startswith("[") and literal.endswith("]"):
        literal = literal[1:-1]
    try:
        return ipaddress.ip_address(literal)
    except ValueError:
        return None


def is_local_address(
    address: IPAddress, networks: tuple[IPNetwork, ...] = LOCAL_NETWORKS
) -> bool:
    """Return whether ``address`` lies in one of ``networks``.

    An IPv4-mapped IPv6 address (``::ffff:192.168.1.5``) is judged by the IPv4
    address it carries.
    """
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    return any(address in network for network in networks)


async def async_local_networks(hass: HomeAssistant) -> tuple[IPNetwork, ...]:
    """Return ``LOCAL_NETWORKS`` plus the networks Home Assistant is attached to.

    A gateway on the same link is local even with a global IPv6 address, as
    on dual-stack home networks.
    """
    networks = list(LOCAL_NETWORKS)
    if "network" in hass.config.components:
        for adapter in await network.async_get_adapters(hass):
            if not adapter["enabled"]:
                continue
            for configured in (*adapter["ipv4"], *adapter["ipv6"]):
                networks.append(
                    ipaddress.ip_network(
                        f"{configured['address']}/{configured['network_prefix']}",
                        strict=False,
                    )
                )
    return tuple(networks)


async def async_resolve_host(hass: HomeAssistant, host: str) -> list[IPAddress]:
    """Return every address ``host`` resolves to.

    The name is resolved like the connection resolves it (Home Assistant's
    shared session, including mDNS names), so the check and the connection
    agree. A host that is an IP address answers itself. The result is empty
    when the name does not resolve, the lookup takes longer than
    ``RESOLVE_HOST_SECONDS`` or it returns something that is no address, so the
    caller treats it as unreachable instead of trusting it.
    """
    literal = parse_host_literal(host)
    if literal is not None:
        return [literal]
    connector = async_get_clientsession(hass).connector
    try:
        async with asyncio.timeout(RESOLVE_HOST_SECONDS):
            resolve = getattr(connector, "async_resolve_host", None)
            if resolve is not None:
                return [
                    ipaddress.ip_address(str(found["host"]))
                    for found in await resolve(host.strip())
                ]
            entries = await asyncio.get_running_loop().getaddrinfo(
                host.strip(), None, type=socket.SOCK_STREAM
            )
        return [ipaddress.ip_address(str(entry[4][0])) for entry in entries]
    except OSError, TimeoutError, ValueError:
        return []


async def async_reverse_lookup(address: IPAddress) -> str | None:
    """Return the host name of ``address``, or None when there is none.

    A missing reverse entry, a timeout or an answer that is only the numeric
    address is no error: the caller keeps the field empty.
    """
    try:
        async with asyncio.timeout(RESOLVE_HOST_SECONDS):
            name, _service = await asyncio.get_running_loop().getnameinfo(
                (str(address), 0), socket.NI_NAMEREQD
            )
    except OSError, TimeoutError, ValueError:
        return None
    if not name or name == str(address):
        return None
    return name


async def async_gateway_address(
    hass: HomeAssistant, host: str
) -> tuple[str | None, str | None, str | None]:
    """Return ``(hostname, ipv4, ipv6)`` of the configured gateway host.

    For diagnostics only; never raises. A configured name is the host name; a
    configured address gets its host name from a reverse lookup. The host name
    is then resolved for the address families the configuration did not name.
    Whatever cannot be resolved stays None.
    """
    literal = parse_host_literal(host)
    found: list[IPAddress] = [literal] if literal is not None else []
    if literal is not None:
        name = await async_reverse_lookup(literal)
    else:
        name = host.strip() or None
    if name is not None:
        found += await async_resolve_host(hass, name)
    ipv4 = next((str(a) for a in found if a.version == 4), None)
    ipv6 = next((str(a) for a in found if a.version == 6), None)
    return name, ipv4, ipv6


_LOGIN_STATES = HassKey[dict[tuple[str, int], GatewayLoginState]](
    "opus_greennet_login_states"
)


def gateway_login_state(hass: HomeAssistant, host: str, port: int) -> GatewayLoginState:
    """Share only the lock and cooldown, never credentials or tokens."""
    states = hass.data.setdefault(_LOGIN_STATES, {})
    key = (host.strip().casefold().rstrip("."), port)
    return states.setdefault(key, GatewayLoginState())


async def async_read_gateway_id(hass: HomeAssistant, data: Mapping[str, Any]) -> str:
    """Connect to the gateway and return its EAG identifier (EURID).

    Raises ``OpusApiError`` subclasses for connection, credential and protocol
    failures.
    """
    generation = data.get(CONF_GENERATION, GENERATION_LEGACY)
    client = OpusGatewayClient(
        async_get_clientsession(hass),
        data[CONF_HOST].strip(),
        data[CONF_PORT],
        data[CONF_USERNAME],
        data[CONF_PASSWORD],
        generation=generation,
        fingerprint=data.get(CONF_CERTIFICATE_FINGERPRINT),
        login_state=(
            gateway_login_state(hass, data[CONF_HOST], data[CONF_PORT])
            if generation == GENERATION_WEBUI_2026
            else None
        ),
    )
    try:
        document = await client.async_get("/system/info")
    finally:
        await client.async_logout()
    info = as_object(document.get("systemInfo")) or {}
    eurid = info.get("eurid")
    if not isinstance(eurid, str) or not EAG_ID_PATTERN.fullmatch(eurid):
        raise OpusResponseError("The gateway did not report its EURID")
    return eurid.upper()


@dataclass(frozen=True, slots=True)
class GatewayEndpoint:
    """Where a WebUI 2026 gateway answers and the certificate it presents."""

    port: int
    fingerprint: str


async def async_detect_webui_2026(
    hass: HomeAssistant, host: str, port: int, *, strict: bool = False
) -> GatewayEndpoint | None:
    """Return the endpoint of a WebUI 2026 gateway at ``host``, if there is one.

    Called after a gateway of the earlier generation did not answer on the
    entered port. The default port of that generation (8080) stands for "not
    chosen", so the HTTPS port 443 is tried; any other port is tried as
    entered. No credentials are sent.

    With ``strict``, an answer that does not settle the question raises
    ``OpusConnectionError`` instead of returning None: a timeout or a lost
    connection, or a WebUI 2026 answer whose certificate cannot be read. A
    caller that would otherwise send credentials over plain HTTP uses it, so
    a disturbed probe never counts as "no WebUI 2026 gateway here".
    """
    tls_port = WEBUI_2026_PORT if port == DEFAULT_PORT else port
    session = async_get_clientsession(hass)
    status = await async_probe_webui_2026_status(session, host, tls_port)
    if status is None and strict:
        raise OpusConnectionError(f"No clear answer from {host} on port {tls_port}")
    if not status:
        return None
    try:
        fingerprint = await async_read_certificate_fingerprint(host, tls_port)
    except (OpusConnectionError, OpusResponseError) as err:
        if strict:
            raise OpusConnectionError(
                f"The certificate of {host} on port {tls_port} could not be read"
            ) from err
        return None
    return GatewayEndpoint(tls_port, fingerprint)


def default_connection(host: str, eag_id: str) -> dict[str, Any]:
    """Return the connection data with the vendor default credentials."""
    return {
        CONF_HOST: host,
        CONF_PORT: DEFAULT_PORT,
        CONF_USERNAME: DEFAULT_USERNAME,
        CONF_PASSWORD: eag_id,
    }


async def async_browse_gateway_hosts(hass: HomeAssistant) -> list[str]:
    """Return the IPv4 addresses of all devices announcing ``_enocean._tcp``.

    Empty when Home Assistant's zeroconf integration is not running.
    """
    if "zeroconf" not in hass.config.components:
        return []
    aiozc = await ha_zeroconf.async_get_async_instance(hass)
    names: set[str] = set()

    def _on_change(
        zeroconf: Zeroconf,
        service_type: str,
        name: str,
        state_change: ServiceStateChange,
    ) -> None:
        if state_change is not ServiceStateChange.Removed:
            names.add(name)

    browser = AsyncServiceBrowser(
        aiozc.zeroconf, [ZEROCONF_TYPE], handlers=[_on_change]
    )
    try:
        await asyncio.sleep(BROWSE_SECONDS)
    finally:
        await browser.async_cancel()

    networks = await async_local_networks(hass)
    hosts: list[str] = []
    for name in sorted(names):
        info = AsyncServiceInfo(ZEROCONF_TYPE, name)
        if not await info.async_request(aiozc.zeroconf, RESOLVE_TIMEOUT_MS):
            continue
        for address in info.parsed_addresses(IPVersion.V4Only):
            # Credentials are tried against announced addresses: a forged
            # announcement of a public address must not receive them.
            if not is_local_address(ipaddress.ip_address(address), networks):
                _LOGGER.debug("Ignoring announced gateway address outside the LAN")
                continue
            if address not in hosts:
                hosts.append(address)
    return hosts


async def async_locate_gateway(hass: HomeAssistant, eag_id: str) -> str | None:
    """Return the address of the only gateway announced in the local network.

    Nothing is sent to it: an announcement is no proof of identity, and the
    only credentials a former MQTT entry has are the vendor defaults (the
    password is the EURID). The user confirms the address and enters the
    password in the reauthentication form. With several announced gateways
    the address cannot be attributed, so none is returned.
    """
    hosts = await async_browse_gateway_hosts(hass)
    if len(hosts) != 1:
        _LOGGER.debug(
            "%s gateways announced, none attributed to %s",
            len(hosts),
            log_eurid(eag_id),
        )
        return None
    return hosts[0]
