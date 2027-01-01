"""Config flow for Opus GreenNet Bridge integration."""

from __future__ import annotations

import ipaddress
import logging
import re
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, Final

import probatio as vol
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigEntryState,
    ConfigFlow,
    ConfigFlowResult,
    ConfigSubentryFlow,
    OptionsFlow,
    SubentryFlowResult,
)
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_PORT, CONF_USERNAME
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import selector as selectors
from homeassistant.helpers.selector import (
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)
from homeassistant.helpers.service_info.zeroconf import ZeroconfServiceInfo

from .api import (
    GENERATION_WEBUI_2026,
    OpusApiError,
    OpusAuthError,
    OpusCertificateError,
    OpusConnectionError,
    OpusPermissionError,
    OpusResponseError,
    OpusSetupRequiredError,
    OpusTokenExpiredError,
)
from .const import (
    CONF_ALLOW_SETTING_WRITES,
    CONF_CERTIFICATE_FINGERPRINT,
    CONF_EAG_ID,
    CONF_GENERATION,
    DEFAULT_PORT,
    DEFAULT_USERNAME,
    DOMAIN,
    WEBUI_2026_PORT,
    log_eurid,
)
from .coordinator import DeviceInventoryError
from .discovery import (
    GatewayEndpoint,
    async_detect_webui_2026,
    async_local_networks,
    async_locate_gateway,
    async_read_gateway_id,
    async_resolve_host,
    default_connection,
    is_local_address,
    parse_host_literal,
)
from .write_access import async_update_write_access_issue, setting_writes_allowed

if TYPE_CHECKING:
    from .coordinator import OpusGreenNetCoordinator

_LOGGER = logging.getLogger(__name__)

# Whether an announced gateway is the one of an entry that cannot reach its own.
CONF_ANNOUNCED: Final = "announced_gateway"
ANNOUNCED_NEW: Final = "new"

# Adding a device by its IoT label (REST API 5.4).
SUBENTRY_DEVICE: Final = "device"
CONF_IOT_LABEL: Final = "iot_label"
CONF_FRIENDLY_ID: Final = "friendly_id"
# The agreement to send the password without HTTPS.
CONF_UNENCRYPTED: Final = "unencrypted"
# 1 to 60 characters from a-z, A-Z, 0-9, "_" and "-" (REST API 5.4).
_FRIENDLY_ID_PATTERN: Final = re.compile(r"[A-Za-z0-9_-]{1,60}")
# The REST API names no length; this only refuses an obviously wrong paste.
_MAX_IOT_LABEL_LENGTH: Final = 512
# Documented ``header.code`` values of POST /devices -> (form field, error key).
_ADD_DEVICE_ERRORS: Final[dict[int, tuple[str, str]]] = {
    3200: (CONF_IOT_LABEL, "iot_label_unreadable"),
    3201: (CONF_IOT_LABEL, "iot_label_no_device_id"),
    3202: (CONF_IOT_LABEL, "iot_label_no_product_id"),
    3807: (CONF_IOT_LABEL, "unknown_product"),
    3102: (CONF_FRIENDLY_ID, "friendly_id_taken"),
}

PASSWORD_SELECTOR = TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))

_HOSTNAME_LABEL = re.compile(r"^(?!-)[A-Za-z0-9-]{1,63}(?<!-)$")

# Title of a new entry (also the name of the gateway device). Home Assistant
# logs the title on setup errors and shows it in repair notices, and the
# EURID is the default password of earlier gateways, so the title keeps only
# its last characters, enough to tell several gateways apart.
ENTRY_TITLE_EURID_CHARS: Final = 4


def entry_title(eag_id: str) -> str:
    """Return the title of a new entry for the gateway ``eag_id``."""
    return f"Opus GreenNet ({eag_id[-ENTRY_TITLE_EURID_CHARS:]})"


def former_entry_title(eag_id: str) -> str:
    """Return the title entries got before it was shortened (full EURID)."""
    return f"Opus GreenNet ({eag_id})"


def _is_unchanged(
    known: Mapping[str, Any] | None, user_input: Mapping[str, Any]
) -> bool:
    """Return whether this is the connection of a gateway known without HTTPS."""
    return (
        known is not None
        and known.get(CONF_GENERATION) != GENERATION_WEBUI_2026
        and known.get(CONF_CERTIFICATE_FINGERPRINT) is None
        and known.get(CONF_HOST) == user_input[CONF_HOST].strip()
        and all(
            known.get(key) == user_input[key]
            for key in (CONF_PORT, CONF_USERNAME, CONF_PASSWORD)
        )
    )


def _gateway_answers(entry: ConfigEntry) -> bool:
    """Return whether the entry is loaded and its gateway is reachable now."""
    return (
        entry.state is ConfigEntryState.LOADED
        and entry.runtime_data.coordinator.available
    )


async def _async_name_leads_to(
    hass: HomeAssistant,
    configured: object,
    address: ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> bool:
    """Return whether the configured host name resolves to ``address``.

    An IP address, a missing host or a name that does not resolve is no match.
    """
    if not isinstance(configured, str) or parse_host_literal(configured) is not None:
        return False
    return address in await async_resolve_host(hass, configured)


def _is_host(host: str) -> bool:
    """Return whether ``host`` is a bare IP address or host name.

    URLs, paths, credentials and ports are rejected: they would end up in the
    request URL instead of selecting the gateway.
    """
    literal = host[1:-1] if host.startswith("[") and host.endswith("]") else host
    try:
        ipaddress.ip_address(literal)
    except ValueError:
        pass
    else:
        return True
    labels = host.removesuffix(".").split(".")
    return len(host) <= 253 and all(_HOSTNAME_LABEL.match(label) for label in labels)


def _connection_schema(defaults: Mapping[str, Any]) -> vol.Schema:
    """Return the connection form, prefilled with ``defaults``."""
    return vol.Schema(
        {
            vol.Required(
                CONF_HOST, default=defaults.get(CONF_HOST, vol.UNDEFINED)
            ): str,
            vol.Required(CONF_PORT, default=defaults.get(CONF_PORT, DEFAULT_PORT)): (
                cv.port
            ),
            vol.Required(
                CONF_USERNAME, default=defaults.get(CONF_USERNAME, DEFAULT_USERNAME)
            ): str,
            vol.Required(
                CONF_PASSWORD,
                description={"suggested_value": defaults.get(CONF_PASSWORD)},
            ): PASSWORD_SELECTOR,
        }
    )


def _connection_data(user_input: Mapping[str, Any]) -> dict[str, Any]:
    return {
        CONF_HOST: user_input[CONF_HOST].strip(),
        CONF_PORT: user_input[CONF_PORT],
        CONF_USERNAME: user_input[CONF_USERNAME],
        CONF_PASSWORD: user_input[CONF_PASSWORD],
    }


class OpusGreenNetConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Opus GreenNet Bridge."""

    VERSION = 1
    # 2: the title keeps only the last characters of the EURID.
    MINOR_VERSION = 2

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OpusGreenNetOptionsFlow:
        """Return the options flow (write access to device settings)."""
        return OpusGreenNetOptionsFlow()

    @classmethod
    @callback
    def async_get_supported_subentry_types(
        cls, config_entry: ConfigEntry
    ) -> dict[str, type[ConfigSubentryFlow]]:
        """Offer adding a device only on a WebUI 2026 gateway.

        The REST API documentation that describes it covers firmware 2.1.002
        and newer; a gateway of the earlier generation keeps what it had.
        """
        if config_entry.data.get(CONF_GENERATION) != GENERATION_WEBUI_2026:
            return {}
        return {SUBENTRY_DEVICE: AddDeviceSubentryFlow}

    _discovered_host: str | None = None
    # The address announced for a gateway of the former MQTT setup.
    _announced_host: str | None = None
    # The serial number an announcement carried, and the configured entry of
    # the earlier generation whose new address the user is asked to confirm.
    _discovered_serial: str | None = None
    # The configured gateways that may have moved to the announced address.
    _adopt_entry_ids: tuple[str, ...] = ()
    # What a validated WebUI 2026 gateway adds to the connection data (port,
    # generation, certificate); empty for a gateway of the earlier generation.
    _extra: dict[str, Any]
    # A changed certificate waiting for the user's confirmation, and the one
    # the user already confirmed.
    _certificate_review: str | None = None
    # Whether a certificate was remembered before (shown differently from a
    # first contact), and the gateway it was remembered for.
    _certificate_changed: bool = False
    _certificate_gateway: str = ""
    _trusted_fingerprint: str | None = None
    # The gateway the user confirmed a certificate for, and that certificate.
    _trusted_for: tuple[str, str] | None = None
    # The step that asks before the password goes unencrypted, empty for none, and
    # the address the user agreed to: for a gateway known with HTTPS, and for one
    # that is connected the first time.
    _unencrypted_review: str = ""
    _unencrypted_address: tuple[str, int] | None = None
    _unencrypted_new_address: tuple[str, int] | None = None
    _connection_step: str = ""
    _pending_input: dict[str, Any] | None = None
    # The role a WebUI 2026 gateway named at the login, shown with the
    # ``insufficient_role`` error only; "-" when it named none.
    _role: str = "-"

    async def _async_validate(
        self,
        user_input: Mapping[str, Any],
        errors: dict[str, str],
        known: Mapping[str, Any] | None = None,
    ) -> str | None:
        """Return the gateway's EAG identifier, or None with ``errors`` set.

        ``known`` is the connection data of a configured gateway (reauthentication
        and reconfiguration): it keeps a WebUI 2026 gateway from being asked over
        plain HTTP and its remembered certificate from being replaced silently.
        """
        self._extra = {}
        self._certificate_review = None
        self._unencrypted_review = ""
        self._certificate_gateway = "" if known is None else known.get(CONF_EAG_ID, "")
        if not user_input[CONF_PASSWORD]:
            errors[CONF_PASSWORD] = "password_required"
            return None
        host = user_input[CONF_HOST].strip()
        if not _is_host(host):
            errors[CONF_HOST] = "invalid_host"
            return None
        # The gateway has no TLS: its credentials go only to the local network.
        # Every address of a host name counts, and a name that does not resolve
        # is as unreachable as before (cannot_connect).
        addresses = await async_resolve_host(self.hass, host)
        if not addresses:
            errors["base"] = "cannot_connect"
            return None
        networks = await async_local_networks(self.hass)
        if not all(is_local_address(address, networks) for address in addresses):
            errors[CONF_HOST] = "host_not_local"
            return None
        port = user_input[CONF_PORT]
        # The HTTPS port, and the port of a configured WebUI 2026 gateway, are
        # never asked over plain HTTP: the credentials would travel
        # unencrypted. Every other port, the default one included, is first
        # asked without credentials whether a WebUI 2026 gateway answers there
        # (the default port stands for the HTTPS port, which is asked besides any
        # other one), so that a gateway that was updated never receives a new
        # password as Basic authentication. What a configured gateway already
        # gets that way is not asked about again.
        unchanged = _is_unchanged(known, user_input)
        webui_port = port == WEBUI_2026_PORT or (
            known is not None
            and known.get(CONF_GENERATION) == GENERATION_WEBUI_2026
            and known.get(CONF_PORT) == port
        )
        endpoint: GatewayEndpoint | None = None
        if not webui_port and not unchanged:
            try:
                endpoint = await async_detect_webui_2026(
                    self.hass, host, port, strict=True
                )
            except OpusConnectionError:
                # The probe was disturbed: credentials are not sent over plain
                # HTTP on the strength of a missing answer.
                errors["base"] = "https_unclear"
                return None
            webui_port = endpoint is not None
        if not webui_port:
            if self._gives_up_https(known, user_input):
                # Nothing was sent yet; the password would go unencrypted.
                self._unencrypted_review = "unencrypted"
                return None
            if self._is_new_without_https(known, user_input):
                self._unencrypted_review = "unencrypted_new"
                return None
            try:
                return await async_read_gateway_id(self.hass, user_input)
            except OpusAuthError:
                errors["base"] = "invalid_auth"
                return None
            except OpusConnectionError:
                # It may have been updated since. Without "strict" only the port
                # that stands for the entered one is asked, as by the setup.
                if unchanged:
                    endpoint = await async_detect_webui_2026(self.hass, host, port)
                if endpoint is None:
                    # Neither a WebUI 2026 gateway nor an earlier one.
                    errors["base"] = "cannot_connect"
                    return None
            except OpusResponseError:
                errors["base"] = "unsupported_gateway"
                return None
            except Exception:
                _LOGGER.exception("Unexpected exception")
                errors["base"] = "unknown"
                return None
        return await self._async_validate_webui_2026(
            user_input,
            errors,
            None if known is None else known.get(CONF_CERTIFICATE_FINGERPRINT),
            endpoint,
        )

    def _gives_up_https(
        self, known: Mapping[str, Any] | None, user_input: Mapping[str, Any]
    ) -> bool:
        """Return whether a gateway known with HTTPS would lose it unasked."""
        address = (user_input[CONF_HOST].strip(), user_input[CONF_PORT])
        return (
            known is not None
            and (
                known.get(CONF_GENERATION) == GENERATION_WEBUI_2026
                or known.get(CONF_CERTIFICATE_FINGERPRINT) is not None
            )
            and self._unencrypted_address != address
        )

    def _is_new_without_https(
        self, known: Mapping[str, Any] | None, user_input: Mapping[str, Any]
    ) -> bool:
        """Return whether this login never went unencrypted until now.

        Anybody in the network can keep the HTTPS port from answering. Only the
        user knows whether the gateway has WebUI 2026.
        """
        address = (user_input[CONF_HOST].strip(), user_input[CONF_PORT])
        if address in (self._unencrypted_address, self._unencrypted_new_address):
            return False
        return known is None or any(
            known.get(key) != user_input[key] for key in (CONF_USERNAME, CONF_PASSWORD)
        )

    async def _async_validate_webui_2026(
        self,
        user_input: Mapping[str, Any],
        errors: dict[str, str],
        known_fingerprint: str | None,
        endpoint: GatewayEndpoint | None = None,
    ) -> str | None:
        """Read the EAG identifier of a WebUI 2026 gateway (HTTPS, user login).

        The certificate of the first contact is remembered, and so is a different
        one, but neither is used before the user confirmed it: no credentials are
        sent to it.
        """
        if endpoint is None:
            endpoint = await async_detect_webui_2026(
                self.hass, user_input[CONF_HOST].strip(), user_input[CONF_PORT]
            )
        if endpoint is None:
            errors["base"] = "cannot_connect"
            return None
        if endpoint.fingerprint not in (known_fingerprint, self._trusted_fingerprint):
            # The first contact is confirmed like a changed certificate: the
            # fingerprint is shown before anything is sent to the gateway.
            self._certificate_review = endpoint.fingerprint
            self._certificate_changed = known_fingerprint is not None
            return None
        extra = {
            CONF_PORT: endpoint.port,
            CONF_GENERATION: GENERATION_WEBUI_2026,
            CONF_CERTIFICATE_FINGERPRINT: endpoint.fingerprint,
        }
        try:
            eag_id = await async_read_gateway_id(self.hass, {**user_input, **extra})
        except OpusPermissionError as err:
            # The login worked; the role lacks the permission (REST API 2.4).
            self._role = err.role or "-"
            errors["base"] = "insufficient_role"
        except OpusCertificateError:
            errors["base"] = "cannot_connect"
        except OpusAuthError:
            errors["base"] = "invalid_auth"
        except OpusConnectionError:
            errors["base"] = "cannot_connect"
        except OpusSetupRequiredError:
            # HTTP 409 on the login: the gateway has no user yet.
            errors["base"] = "setup_required"
        except OpusResponseError:
            errors["base"] = "unsupported_gateway"
        except Exception:
            _LOGGER.exception("Unexpected exception")
            errors["base"] = "unknown"
        else:
            self._extra = extra
            return eag_id
        return None

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Add a gateway by its address."""
        errors: dict[str, str] = {}
        if user_input is not None:
            # A gateway entered again at the address of a configured one keeps
            # its remembered certificate until the user confirms another.
            known = self._known_entry_data(user_input[CONF_HOST].strip())
            eag_id = await self._async_validate(user_input, errors, known)
            if self._certificate_review is not None or self._unencrypted_review:
                return await self._async_review("user", user_input)
            if eag_id is not None:
                data = {**_connection_data(user_input), **self._extra}
                await self.async_set_unique_id(eag_id)
                # Adding a known gateway again updates its address (this also
                # completes the move of an entry from the former MQTT setup).
                # The generation and the certificate are those of the gateway
                # just validated: what a newer generation had is dropped when
                # the gateway answers as an earlier one.
                if (
                    known_entry
                    := self.hass.config_entries.async_entry_for_domain_unique_id(
                        DOMAIN, eag_id
                    )
                ) is not None:
                    if not self._extra and self._gives_up_https(
                        known_entry.data, user_input
                    ):
                        # Known under another address: only the answer told it.
                        self._certificate_gateway = eag_id
                        self._unencrypted_review = "unencrypted"
                        return await self._async_review("user", user_input)
                    if self._replaces_certificate(known_entry.data, eag_id):
                        self._connection_step = "user"
                        self._pending_input = user_input
                        self._certificate_gateway = eag_id
                        self._certificate_review = self._extra[
                            CONF_CERTIFICATE_FINGERPRINT
                        ]
                        return await self.async_step_certificate_known()
                    kept = {
                        key: value
                        for key, value in known_entry.data.items()
                        if key not in (CONF_GENERATION, CONF_CERTIFICATE_FINGERPRINT)
                    }
                    return self.async_update_reload_and_abort(
                        known_entry,
                        data={**kept, **data},
                        reason="already_configured",
                        reload_even_if_entry_is_unchanged=False,
                    )
                # A new entry starts without write access: writing device
                # settings is switched on in the options dialog, after a warning.
                return self.async_create_entry(
                    title=entry_title(eag_id),
                    data={CONF_EAG_ID: eag_id, **data},
                    options={CONF_ALLOW_SETTING_WRITES: False},
                )
        defaults: dict[str, Any] = {}
        if self._discovered_host is not None:
            defaults[CONF_HOST] = self._discovered_host
        return self.async_show_form(
            step_id="user",
            data_schema=_connection_schema({**defaults, **(user_input or {})}),
            errors=errors,
            description_placeholders={"role": self._role},
        )

    def _replaces_certificate(self, known: Mapping[str, Any], eag_id: str) -> bool:
        """Return whether a configured gateway would get another certificate unasked.

        Any device can claim to be it, and at another address than the configured
        one its certificate looked like that of a new gateway.
        """
        fingerprint = self._extra.get(CONF_CERTIFICATE_FINGERPRINT)
        return (
            fingerprint is not None
            and known.get(CONF_CERTIFICATE_FINGERPRINT) not in (None, fingerprint)
            and self._trusted_for != (eag_id, fingerprint)
        )

    def _known_entry_data(self, host: str) -> Mapping[str, Any] | None:
        """Return the data of the configured entry at ``host``, if there is one."""
        for entry in self._async_current_entries(include_ignore=False):
            if entry.data.get(CONF_HOST) == host:
                return entry.data
        return None

    async def async_step_zeroconf(
        self, discovery_info: ZeroconfServiceInfo
    ) -> ConfigFlowResult:
        """Handle a gateway announced in the local network.

        A configured gateway is recognised by its EURID: an entry without an
        address (former MQTT setup) or with an outdated address is updated and
        reloaded. Any other gateway is offered with its address filled in.
        """
        if discovery_info.ip_address.version != 4:
            return self.async_abort(reason="not_ipv4_address")
        if not is_local_address(
            discovery_info.ip_address, await async_local_networks(self.hass)
        ):
            # An announcement cannot make Home Assistant send credentials to
            # an address outside the local network.
            return self.async_abort(reason="not_local_address")
        host = discovery_info.host
        for entry in self._async_current_entries(include_ignore=False):
            if entry.data.get(CONF_HOST) == host:
                return self.async_abort(reason="already_configured")
            # A host name the user chose stays: it already leads to this
            # address. Only a name that leads elsewhere (or nowhere) is
            # replaced by the announced address below.
            if await _async_name_leads_to(
                self.hass, entry.data.get(CONF_HOST), discovery_info.ip_address
            ):
                return self.async_abort(reason="already_configured")
        self._discovered_host = host
        self._discovered_serial = discovery_info.properties.get("serial")
        # Home Assistant itself names a reauthentication by "name".
        self.context["title_placeholders"] = {"host": host, "name": host}
        for entry in self._async_current_entries(include_ignore=False):
            # Nothing has verified the announced address yet. A gateway that
            # answers at its configured address does not need a new one, so
            # only an entry that cannot reach its gateway (or has none yet) is
            # considered.
            if _gateway_answers(entry):
                continue
            if entry.data.get(CONF_CERTIFICATE_FINGERPRINT):
                # A WebUI 2026 entry is pinned to its certificate: a device
                # that cannot present it fails the TLS handshake before any
                # credential is sent, so its address is updated directly.
                if await self._async_adopt_address(entry.entry_id, host, {}):
                    return self.async_abort(reason="already_configured")
            else:
                # An entry of the earlier generation would send its password
                # unencrypted to whoever announced the service: the user
                # confirms the address first.
                self._adopt_entry_ids += (entry.entry_id,)
        if self._adopt_entry_ids:
            return await self.async_step_adopt_address()
        return await self._async_offer_discovered_gateway()

    async def _async_offer_discovered_gateway(self) -> ConfigFlowResult:
        """Offer the announced gateway as a new one."""
        # The announcement carries no EURID; its serial number keeps an
        # ignored gateway ignored. The entry itself is keyed by the EURID.
        if self._discovered_serial:
            await self.async_set_unique_id(f"serial-{self._discovered_serial}")
            self._abort_if_unique_id_configured()
        return await self.async_step_user()

    async def async_step_adopt_address(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask before a configured gateway is looked for at an announced address.

        Any device in the local network can announce the service. Only after
        the user chose a gateway are the credentials of its entry (or the
        vendor defaults of a former MQTT entry) sent there, and no others.
        """
        chosen = user_input[CONF_ANNOUNCED] if user_input is not None else None
        host = self._discovered_host
        errors: dict[str, str] = {}
        # An answer about a gateway that is out of the question meanwhile does
        # not count for another one.
        if host is not None and chosen in [
            entry.entry_id for entry in self._entries_to_adopt()
        ]:
            if await self._async_adopt_address(chosen, host, errors):
                return self.async_abort(reason="address_updated")
            if not errors:
                self._adopt_entry_ids = tuple(
                    entry_id for entry_id in self._adopt_entry_ids if entry_id != chosen
                )
                errors["base"] = "another_gateway"
        entries = self._entries_to_adopt()
        if chosen == ANNOUNCED_NEW or not entries or host is None:
            return await self._async_offer_discovered_gateway()
        return self.async_show_form(
            step_id="adopt_address",
            data_schema=vol.Schema(
                {
                    # The form selects the first choice by itself. The one that
                    # sends nothing stored is preselected instead.
                    vol.Required(
                        CONF_ANNOUNCED, default=ANNOUNCED_NEW
                    ): selectors.SelectSelector(
                        selectors.SelectSelectorConfig(
                            options=[
                                *(
                                    selectors.SelectOptionDict(
                                        value=entry.entry_id, label=entry.title
                                    )
                                    for entry in entries
                                ),
                                # Its text comes from the translations.
                                selectors.SelectOptionDict(
                                    value=ANNOUNCED_NEW, label=ANNOUNCED_NEW
                                ),
                            ],
                            mode=selectors.SelectSelectorMode.LIST,
                            translation_key=CONF_ANNOUNCED,
                        )
                    )
                }
            ),
            description_placeholders={"host": host},
            errors=errors,
        )

    def _entries_to_adopt(self) -> list[ConfigEntry]:
        """Return the entries the announced gateway can belong to."""
        return [
            entry
            for entry_id in self._adopt_entry_ids
            if (entry := self.hass.config_entries.async_get_entry(entry_id)) is not None
            # It may have answered again since the announcement.
            and not _gateway_answers(entry)
        ]

    async def _async_adopt_address(
        self, entry_id: str, host: str, errors: dict[str, str]
    ) -> bool:
        """Point a configured entry to ``host`` if its gateway answers there.

        ``errors`` tells whether it stays open which gateway is there. A rejected
        login is an answer: another gateway has another password.
        """
        entry = self.hass.config_entries.async_get_known_entry(entry_id)
        eag_id = entry.data[CONF_EAG_ID]
        # Entries of the former MQTT setup have no credentials yet: they get
        # the vendor defaults (password = EURID).
        connection = {
            **default_connection(host, eag_id),
            **{
                key: entry.data[key]
                for key in (
                    CONF_PORT,
                    CONF_USERNAME,
                    CONF_PASSWORD,
                    CONF_GENERATION,
                    CONF_CERTIFICATE_FINGERPRINT,
                )
                if key in entry.data
            },
        }
        if connection.get(CONF_GENERATION) != GENERATION_WEBUI_2026:
            try:
                endpoint = await async_detect_webui_2026(
                    self.hass, host, connection[CONF_PORT], strict=True
                )
            except OpusConnectionError:
                errors["base"] = "https_unclear"
                return False
            if endpoint is not None:
                # Updated meanwhile: it needs another login, and the stored one
                # would go there unencrypted.
                errors["base"] = "webui_2026_there"
                return False
        try:
            found = await async_read_gateway_id(self.hass, connection)
        except OpusAuthError:
            return False
        except OpusApiError:
            errors["base"] = "address_not_checked"
            return False
        if found != eag_id:
            return False
        _LOGGER.info("OPUS gateway %s found at a new address", log_eurid(eag_id))
        self.hass.config_entries.async_update_entry(
            entry, data={**entry.data, **connection}
        )
        self.hass.config_entries.async_schedule_reload(entry.entry_id)
        return True

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """Ask for the address and credentials of a configured gateway."""
        if CONF_PASSWORD not in entry_data:
            # An entry of the former MQTT transport. An address it has without a
            # password was announced as well, and stored by an earlier version.
            self._announced_host = entry_data.get(
                CONF_HOST
            ) or await async_locate_gateway(self.hass, entry_data[CONF_EAG_ID])
            if self._announced_host is not None:
                return await self.async_step_reauth_announced()
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_announced(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the password, and say that nobody checked the address.

        Any device in the network can announce itself as a gateway.
        """
        entry = self._get_reauth_entry()
        return await self._async_step_connection(
            "reauth_announced", entry.data, user_input
        )

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Verify that the entered address answers as the configured gateway."""
        entry = self._get_reauth_entry()
        return await self._async_step_connection(
            "reauth_confirm", entry.data, user_input
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Change the address or credentials of a configured gateway."""
        entry = self._get_reconfigure_entry()
        return await self._async_step_connection("reconfigure", entry.data, user_input)

    async def _async_step_connection(
        self,
        step_id: str,
        entry_data: Mapping[str, Any],
        user_input: dict[str, Any] | None,
    ) -> ConfigFlowResult:
        eag_id = entry_data[CONF_EAG_ID]
        errors: dict[str, str] = {}
        if user_input is not None:
            found = await self._async_validate(user_input, errors, entry_data)
            if self._certificate_review is not None or self._unencrypted_review:
                return await self._async_review(step_id, user_input)
            if found is not None and found != eag_id:
                errors["base"] = "wrong_gateway"
            elif found is not None:
                entry = (
                    self._get_reauth_entry()
                    if step_id != "reconfigure"
                    else self._get_reconfigure_entry()
                )
                # The entry keeps its other data; the generation and the
                # certificate are those of the gateway just validated, so a
                # gateway of the earlier generation drops what a newer one had.
                data = {
                    key: value
                    for key, value in entry.data.items()
                    if key not in (CONF_GENERATION, CONF_CERTIFICATE_FINGERPRINT)
                }
                return self.async_update_reload_and_abort(
                    entry, data={**data, **_connection_data(user_input), **self._extra}
                )
        defaults = {**entry_data, **(user_input or {})}
        # A legacy entry can switch to HTTPS even with port 8080 selected.
        # Detection happens after submission. Never suggest the old REST
        # password on this form, including after a failed migration.
        if entry_data.get(CONF_GENERATION) != GENERATION_WEBUI_2026:
            defaults.pop(CONF_PASSWORD, None)
            if step_id == "reauth_announced":
                defaults.setdefault(CONF_HOST, self._announced_host)
            elif CONF_HOST not in entry_data and user_input is None:
                # A former MQTT entry has no REST connection to migrate.
                defaults[CONF_PASSWORD] = eag_id
        return self.async_show_form(
            step_id=step_id,
            data_schema=_connection_schema(defaults),
            errors=errors,
            description_placeholders={
                "eag_id": eag_id,
                "role": self._role,
                "announced": self._announced_host or "",
            },
        )

    async def _async_review(
        self, step_id: str, user_input: dict[str, Any]
    ) -> ConfigFlowResult:
        """Show the step that fits what is waiting for the user."""
        self._connection_step = step_id
        self._pending_input = user_input
        if self._unencrypted_review == "unencrypted_new":
            return await self.async_step_unencrypted_new()
        if self._unencrypted_review:
            return await self.async_step_unencrypted()
        if self._certificate_changed:
            return await self.async_step_certificate()
        return await self.async_step_certificate_new()

    async def async_step_certificate(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask whether to trust a certificate that differs from the remembered one.

        The gateway presents another certificate than the one remembered at the
        first contact: after a factory reset or a replaced device, but also when
        something else answers at the address. Nothing was sent to it.
        """
        return await self._async_confirm_certificate("certificate", user_input)

    async def async_step_certificate_new(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask whether to remember the certificate of a gateway met the first time.

        The certificate is self-signed, so only the user can tell whether it
        belongs to the gateway. Nothing was sent to it.
        """
        return await self._async_confirm_certificate("certificate_new", user_input)

    async def async_step_certificate_known(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask before a configured gateway moves to another certificate.

        Only the answer of the gateway told which one it says it is.
        """
        return await self._async_confirm_certificate("certificate_known", user_input)

    async def async_step_unencrypted_new(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Say that the password goes unencrypted before it is sent the first time."""
        assert self._pending_input is not None
        host, port = (
            self._pending_input[CONF_HOST].strip(),
            self._pending_input[CONF_PORT],
        )
        if user_input is not None:
            self._unencrypted_new_address = (host, port)
            return await self._async_continue()
        return self.async_show_form(
            step_id="unencrypted_new",
            data_schema=vol.Schema({}),
            description_placeholders={"host": host, "port": str(port)},
        )

    async def async_step_unencrypted(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask before a gateway known with HTTPS is used without it.

        It answers without HTTPS after a return to an earlier firmware, but also
        when something else answers at the address.
        """
        assert self._pending_input is not None
        host, port = (
            self._pending_input[CONF_HOST].strip(),
            self._pending_input[CONF_PORT],
        )
        errors: dict[str, str] = {}
        if user_input is not None:
            if user_input[CONF_UNENCRYPTED]:
                self._unencrypted_address = (host, port)
                return await self._async_continue()
            errors[CONF_UNENCRYPTED] = "unencrypted_not_confirmed"
        return self.async_show_form(
            step_id="unencrypted",
            data_schema=vol.Schema(
                {vol.Required(CONF_UNENCRYPTED, default=False): bool}
            ),
            errors=errors,
            description_placeholders={
                "eag_id": self._certificate_gateway,
                "host": host,
                "port": str(port),
            },
        )

    async def _async_continue(self) -> ConfigFlowResult:
        """Go on with what was entered before the question."""
        assert self._pending_input is not None
        if self._connection_step == "user":
            return await self.async_step_user(self._pending_input)
        entry = (
            self._get_reauth_entry()
            if self._connection_step != "reconfigure"
            else self._get_reconfigure_entry()
        )
        return await self._async_step_connection(
            self._connection_step, entry.data, self._pending_input
        )

    async def _async_confirm_certificate(
        self, step_id: str, user_input: dict[str, Any] | None
    ) -> ConfigFlowResult:
        fingerprint = self._certificate_review
        # Only reachable after ``_async_validate``, which sets both.
        assert fingerprint is not None
        assert self._pending_input is not None
        if user_input is not None:
            self._trusted_fingerprint = fingerprint
            self._trusted_for = (self._certificate_gateway, fingerprint)
            return await self._async_continue()
        pairs = [fingerprint[i : i + 2].upper() for i in range(0, len(fingerprint), 2)]
        return self.async_show_form(
            step_id=step_id,
            data_schema=vol.Schema({}),
            description_placeholders={
                "fingerprint": ":".join(pairs),
                "eag_id": self._certificate_gateway,
                "host": self._pending_input[CONF_HOST].strip(),
            },
        )


class OpusGreenNetOptionsFlow(OptionsFlow):
    """Allow or forbid writing device settings to the actuators.

    The step shows a warning; the checkbox is the confirmation. Ticking it
    enables write access, clearing it disables it again. Nothing is sent to the
    gateway or a device.
    """

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the confirmation to write device settings."""
        if user_input is not None:
            allowed = user_input[CONF_ALLOW_SETTING_WRITES]
            async_update_write_access_issue(
                self.hass, self.config_entry, allowed=allowed
            )
            return self.async_create_entry(
                data={**self.config_entry.options, CONF_ALLOW_SETTING_WRITES: allowed}
            )
        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_ALLOW_SETTING_WRITES,
                        default=setting_writes_allowed(self.config_entry),
                    ): bool
                }
            ),
        )


def _label_problem(label: str) -> bool:
    """Return whether a label cannot be sent at all (empty, too long, control)."""
    return (
        not label
        or len(label) > _MAX_IOT_LABEL_LENGTH
        or not all(char.isprintable() and not char.isspace() for char in label)
    )


def _label_device_id(label: str) -> str | None:
    """Return the device ID of the label's ``30S`` part, upper case, if any."""
    ids = [part[3:] for part in label.split("+") if part[:3].upper() == "30S"]
    if len(ids) != 1:
        return None
    # REST API §5.4 shows a zero-padded 30S field for an eight-digit ID.
    match = re.fullmatch(r"(?:0000)?([0-9a-fA-F]{8})", ids[0])
    return match[1].upper() if match else None


class AddDeviceSubentryFlow(ConfigSubentryFlow):
    """Create a device on the gateway from its IoT label and a name.

    Needs a loaded entry with write access. The label is typed into the form and
    sent to the gateway once; it is not stored (the flow ends without a
    subentry), not logged and not shown again. A device the gateway already
    knows is not sent: the gateway would change it instead of adding one.
    """

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Ask for the label and the name, then create the device."""
        entry = self._get_entry()
        if entry.state is not ConfigEntryState.LOADED:
            return self.async_abort(reason="entry_not_loaded")
        if not setting_writes_allowed(entry):
            return self.async_abort(reason="write_access_disabled")
        coordinator: OpusGreenNetCoordinator = entry.runtime_data.coordinator
        errors: dict[str, str] = {}
        placeholders: dict[str, str] = {}
        friendly_id = ""
        if user_input is not None:
            label = str(user_input[CONF_IOT_LABEL]).strip()
            friendly_id = str(user_input[CONF_FRIENDLY_ID]).strip()
            invalid = _label_problem(label)
            device_id = None if invalid else _label_device_id(label)
            if invalid:
                errors[CONF_IOT_LABEL] = "invalid_iot_label"
            elif device_id is None:
                errors[CONF_IOT_LABEL] = "iot_label_no_device_id"
            if not _FRIENDLY_ID_PATTERN.fullmatch(friendly_id):
                errors[CONF_FRIENDLY_ID] = "invalid_friendly_id"
            if not errors and device_id is not None:
                try:
                    created = await coordinator.async_add_device(
                        label, friendly_id, device_id
                    )
                except ServiceValidationError:
                    return self.async_abort(reason="write_access_disabled")
                except HomeAssistantError:
                    return self.async_abort(reason="entry_not_loaded")
                except DeviceInventoryError:
                    errors["base"] = "inventory_unavailable"
                except OpusPermissionError:
                    errors["base"] = "permission_denied"
                except OpusAuthError:
                    errors["base"] = "invalid_auth"
                except OpusTokenExpiredError:
                    errors["base"] = "login_expired"
                except OpusConnectionError:
                    # Sent, but no answer: the gateway may have created it.
                    errors["base"] = "add_device_result_unknown"
                except OpusResponseError as err:
                    code = err.gateway_code
                    if err.status is None:
                        # No readable status (invalid or oversized answer): the
                        # gateway may have created the device.
                        errors["base"] = "add_device_result_unknown"
                    elif code is not None and code in _ADD_DEVICE_ERRORS:
                        field, error = _ADD_DEVICE_ERRORS[code]
                        errors[field] = error
                    else:
                        # Status and code only: the gateway text may repeat the
                        # label.
                        errors["base"] = "add_device_rejected"
                        placeholders = {
                            "status": str(err.status),
                            "code": "-" if code is None else str(code),
                        }
                else:
                    if created:
                        return self.async_abort(
                            reason="device_added",
                            description_placeholders={"friendly_id": friendly_id},
                        )
                    errors[CONF_IOT_LABEL] = "device_already_known"
        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_IOT_LABEL): TextSelector(
                        TextSelectorConfig(type=TextSelectorType.PASSWORD)
                    ),
                    vol.Required(CONF_FRIENDLY_ID, default=friendly_id): str,
                }
            ),
            errors=errors,
            description_placeholders=placeholders or None,
        )
