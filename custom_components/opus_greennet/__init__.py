"""The Opus GreenNet Bridge integration."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from functools import partial

import probatio as vol
from homeassistant.auth.permissions.const import CAT_ENTITIES, POLICY_CONTROL
from homeassistant.components.cover.const import DOMAIN as COVER_DOMAIN
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import (
    CONF_HOST,
    CONF_PASSWORD,
    CONF_PORT,
    CONF_USERNAME,
    EVENT_HOMEASSISTANT_STOP,
    Platform,
)
from homeassistant.core import (
    Event,
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
    callback,
)
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryError,
    ConfigEntryNotReady,
    ServiceValidationError,
    Unauthorized,
    UnknownUser,
)
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.service import async_register_admin_service
from homeassistant.helpers.typing import ConfigType

from .api import (
    GENERATION_LEGACY,
    OpusApiError,
    OpusAuthError,
    OpusConnectionError,
    OpusGatewayClient,
    OpusPermissionError,
)
from .config_backup import async_setup_backup_page
from .config_flow import entry_title, former_entry_title
from .const import (
    CONF_CERTIFICATE_FINGERPRINT,
    CONF_EAG_ID,
    CONF_GENERATION,
    DEFAULT_PORT,
    DEFAULT_USERNAME,
    DOMAIN,
    REPOSITIONING_DIRECT,
    REPOSITIONING_FIRST_DOWN,
    REPOSITIONING_FIRST_UP,
    SETTING_GUARD_STORE_KEY,
    SETTING_GUARD_STORE_VERSION,
    WEBUI_2026_PORT,
    log_eurid,
)
from .coordinator import (
    COMMANDED_BY_HAND,
    GatewayMismatchError,
    OpusGreenNetCoordinator,
    StoredSettingGuards,
    mask_gateway_identifiers,
)
from .discovery import (
    SIGNAL_HOST_RESOLVED,
    async_detect_webui_2026,
    async_get_basic_session,
    async_local_networks,
    async_resolve_host,
    connected_name,
    gateway_login_state,
    is_local_address,
    parse_host_literal,
)
from .enocean_device import EnOceanDevice
from .entity import (
    async_delete_config_entry_issues,
    async_set_legacy_port_sunset_issue,
    async_set_non_local_address_issue,
)
from .gateway_entity_ids import async_update_long_entity_ids_issue
from .protocol import firmware_major_version
from .repairs import async_offer_gateway_removal
from .stores import Store, async_take_over_file
from .travel_time import async_store_travel_times, local_travel_times
from .write_access import async_setup_write_access_notice, setting_writes_allowed

_LOGGER = logging.getLogger(__name__)

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

PLATFORMS: list[Platform] = [
    Platform.BUTTON,
    Platform.LIGHT,
    Platform.SWITCH,
    Platform.COVER,
    Platform.CLIMATE,
    Platform.SENSOR,
    Platform.BINARY_SENSOR,
    Platform.EVENT,
    Platform.LOCK,
    Platform.NUMBER,
    Platform.SELECT,
]

SERVICE_GET_DEVICE_CONFIG = "get_device_configuration"
SERVICE_SET_DEVICE_CONFIG = "set_device_configuration"
SERVICE_GET_DEVICE_PARAMS = "get_device_parameters"
SERVICE_GET_DEVICE_LINK_TABLE_CAPACITY = "get_device_link_table_capacity"
SERVICE_GET_DEVICE_LINK_TABLES = "get_device_link_tables"
SERVICE_GET_DEVICE_KEY_OVERRIDES = "get_device_measurement_corrections"
SERVICE_RELOAD_ENTRY = "reload_entry"
SERVICE_SET_COVER_POSITION = "set_cover_position"
SERVICE_QUERY_DEVICE_STATUS = "query_device_status"
ATTR_DEVICE_ID = "device_id"
ATTR_POSITION = "position"
ATTR_ANGLE = "angle"
ATTR_REPOSITIONING = "repositioning"
ATTR_CHANNEL = "channel"
# Service values (snake case for the selector translations) -> wire values.
REPOSITIONING_OPTIONS: dict[str, str] = {
    "direct": REPOSITIONING_DIRECT,
    "first_up": REPOSITIONING_FIRST_UP,
    "first_down": REPOSITIONING_FIRST_DOWN,
}
ATTR_CONFIG_ENTRY_ID = "config_entry_id"
ATTR_CONFIGURATION = "configuration"

SERVICE_DEVICE_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_DEVICE_ID): cv.string,
        vol.Optional(ATTR_CONFIG_ENTRY_ID): cv.string,
    }
)

SERVICE_QUERY_DEVICE_STATUS_SCHEMA = SERVICE_DEVICE_SCHEMA.extend(
    {vol.Optional(ATTR_CHANNEL, default=0): vol.All(vol.Coerce(int), vol.Range(min=0))}
)

SERVICE_SET_CONFIG_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_DEVICE_ID): cv.string,
        vol.Required(ATTR_CONFIGURATION): dict,
        vol.Optional(ATTR_CONFIG_ENTRY_ID): cv.string,
    }
)


SERVICE_SET_COVER_POSITION_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_DEVICE_ID): cv.string,
        vol.Required(ATTR_POSITION): vol.All(vol.Coerce(int), vol.Range(0, 100)),
        vol.Optional(ATTR_ANGLE): vol.All(vol.Coerce(int), vol.Range(0, 100)),
        vol.Optional(ATTR_REPOSITIONING, default="direct"): vol.In(
            REPOSITIONING_OPTIONS
        ),
        vol.Optional(ATTR_CHANNEL, default=0): vol.All(
            vol.Coerce(int), vol.Range(min=0)
        ),
        vol.Optional(ATTR_CONFIG_ENTRY_ID): cv.string,
    }
)


@dataclass(slots=True)
class OpusGreenNetRuntimeData:
    """Runtime objects owned by one config entry."""

    coordinator: OpusGreenNetCoordinator
    gateway_device_id: str


type OpusGreenNetConfigEntry = ConfigEntry[OpusGreenNetRuntimeData]


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Set up integration-wide service actions and the backup page."""
    _register_services(hass)
    await async_setup_backup_page(hass)
    return True


def _loaded_entry(
    hass: HomeAssistant, config_entry_id: str | None
) -> OpusGreenNetConfigEntry:
    """Resolve exactly one loaded Opus GreenNet config entry."""
    if config_entry_id:
        entry = hass.config_entries.async_get_entry(config_entry_id)
        if entry is None or entry.domain != DOMAIN:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="config_entry_not_found",
                translation_placeholders={"config_entry_id": config_entry_id},
            )
        if entry.state is not ConfigEntryState.LOADED:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="config_entry_not_loaded",
                translation_placeholders={"config_entry_id": config_entry_id},
            )
        return entry

    loaded_entries = hass.config_entries.async_loaded_entries(DOMAIN)
    if not loaded_entries:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="no_loaded_config_entry",
        )
    if len(loaded_entries) > 1:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="config_entry_required",
        )
    return loaded_entries[0]


def _coordinator_for_call(
    hass: HomeAssistant, call: ServiceCall
) -> OpusGreenNetCoordinator:
    """Return the coordinator selected by a service call."""
    return _loaded_entry(
        hass, call.data.get(ATTR_CONFIG_ENTRY_ID)
    ).runtime_data.coordinator


def _validate_service_device(
    coordinator: OpusGreenNetCoordinator, device_id: str
) -> EnOceanDevice:
    """Return a device belonging to the selected gateway."""
    device = coordinator.get_device(device_id)
    if device is None:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="device_not_found",
            translation_placeholders={"device_id": device_id},
        )
    return device


async def _async_require_control(
    hass: HomeAssistant,
    call: ServiceCall,
    coordinator: OpusGreenNetCoordinator,
    cover_unique_id: str | None = None,
) -> None:
    """Refuse a user who may not control the entities an action works on.

    Actions that name a device bypass the check Home Assistant makes for
    entities. Automations have no user and may do everything. Without
    ``cover_unique_id`` any entity of the device will do.
    """
    if (user_id := call.context.user_id) is None:
        return
    if (user := await hass.auth.async_get_user(user_id)) is None:
        raise UnknownUser(
            context=call.context, permission=POLICY_CONTROL, user_id=user_id
        )
    if user.is_admin:
        return
    prefix = f"{coordinator.eag_id}_{call.data[ATTR_DEVICE_ID]}"
    registry = er.async_get(hass)
    entities = [
        entity
        for entity in registry.entities.values()
        if entity.platform == DOMAIN
        and (
            entity.unique_id == prefix or entity.unique_id.startswith(f"{prefix}_")
            if cover_unique_id is None
            else entity.domain == COVER_DOMAIN and entity.unique_id == cover_unique_id
        )
    ]
    if not any(
        user.permissions.check_entity(entity.entity_id, POLICY_CONTROL)
        for entity in entities
    ):
        raise Unauthorized(
            context=call.context,
            permission=POLICY_CONTROL,
            user_id=user_id,
            perm_category=CAT_ENTITIES,
        )


async def async_migrate_entry(
    hass: HomeAssistant, entry: OpusGreenNetConfigEntry
) -> bool:
    """Migrate an entry to the current version of the config flow."""
    if entry.version > 1:
        # Written by a newer release: leave it alone.
        return False
    if entry.minor_version < 2:
        # Home Assistant logs the title on setup errors and shows it in repair
        # notices; the EURID is the default password of earlier gateways. Only
        # the title the integration gave the entry changes, a title the user
        # chose stays.
        eag_id = entry.data[CONF_EAG_ID]
        title = entry.title
        if title == former_entry_title(eag_id):
            title = entry_title(eag_id)
        hass.config_entries.async_update_entry(entry, title=title, minor_version=2)
    return True


async def async_setup_entry(
    hass: HomeAssistant, entry: OpusGreenNetConfigEntry
) -> bool:
    """Set up Opus GreenNet Bridge from a config entry."""
    eag_id = entry.data[CONF_EAG_ID]
    if CONF_HOST not in entry.data or CONF_PASSWORD not in entry.data:
        # Entries created for the former MQTT transport only know the EAG
        # identifier. The reauthentication looks for the gateway in the local
        # network and asks for the rest.
        raise ConfigEntryAuthFailed(
            translation_domain=DOMAIN, translation_key="gateway_address_required"
        )
    # An entry without a generation is a gateway of the earlier generation.
    generation = entry.data.get(CONF_GENERATION, GENERATION_LEGACY)
    # Only that generation sends its credentials unencrypted.
    non_local = False
    if generation == GENERATION_LEGACY:
        # A host name is judged like the config flow judges it: by every
        # address it resolves to now. A name that does not resolve (or not in
        # time, RESOLVE_HOST_SECONDS) raises no notice; the connection then
        # fails on its own. Each later connection resolves and judges it again.
        addresses = await async_resolve_host(hass, entry.data[CONF_HOST])
        if addresses:
            networks = await async_local_networks(hass)
            non_local = not all(
                is_local_address(address, networks) for address in addresses
            )
    async_set_non_local_address_issue(hass, entry.entry_id, non_local=non_local)
    if generation != GENERATION_LEGACY:
        # An entry switched to HTTPS no longer needs the old port, even while
        # its gateway cannot be reached yet.
        async_set_legacy_port_sunset_issue(hass, entry.entry_id, active=False)
    if non_local:
        # An existing entry with an IP address keeps working. The gateway speaks
        # unencrypted HTTP, so credentials sent to it can be read on the way. A
        # host name is connected only to those of its addresses that are local.
        _LOGGER.warning(
            "The configured OPUS gateway address is not in a local network; "
            "the gateway has no TLS. Use a VPN or a private address instead"
        )
    if generation == GENERATION_LEGACY:
        if parse_host_literal(entry.data[CONF_HOST]) is None:

            @callback
            def _host_resolved(host: str, non_local: bool) -> None:
                if connected_name(host) == connected_name(entry.data[CONF_HOST]):
                    async_set_non_local_address_issue(
                        hass, entry.entry_id, non_local=non_local
                    )

            entry.async_on_unload(
                async_dispatcher_connect(hass, SIGNAL_HOST_RESOLVED, _host_resolved)
            )
        client = OpusGatewayClient(
            async_get_basic_session(hass),
            entry.data[CONF_HOST],
            entry.data.get(CONF_PORT, DEFAULT_PORT),
            entry.data.get(CONF_USERNAME, DEFAULT_USERNAME),
            entry.data[CONF_PASSWORD],
        )
    else:
        client = OpusGatewayClient(
            async_get_clientsession(hass),
            entry.data[CONF_HOST],
            entry.data.get(CONF_PORT, WEBUI_2026_PORT),
            entry.data.get(CONF_USERNAME, DEFAULT_USERNAME),
            entry.data[CONF_PASSWORD],
            generation=generation,
            fingerprint=entry.data.get(CONF_CERTIFICATE_FINGERPRINT),
            login_state=gateway_login_state(
                hass, entry.data[CONF_HOST], entry.data.get(CONF_PORT, WEBUI_2026_PORT)
            ),
        )

        # Every login stays on the gateway as a session for 30 days unless it
        # is ended. The callbacks run after async_unload_entry stopped the
        # coordinator, and also when this setup fails after a login (each
        # retry logs in anew); Home Assistant does not unload entries when it
        # stops. The logout is sent at most once, so a plain listener is
        # enough (a one-time listener cannot be removed after it fired).
        async def _async_logout_on_stop(_event: Event) -> None:
            await client.async_logout()

        entry.async_on_unload(client.async_logout)
        entry.async_on_unload(
            hass.bus.async_listen(EVENT_HOMEASSISTANT_STOP, _async_logout_on_stop)
        )

    async def _newer_generation_answers() -> bool:
        return (
            await async_detect_webui_2026(
                hass, entry.data[CONF_HOST], entry.data.get(CONF_PORT, DEFAULT_PORT)
            )
            is not None
        )

    coordinator = OpusGreenNetCoordinator(
        hass,
        client,
        eag_id,
        on_auth_failed=lambda: entry.async_start_reauth(hass),
        generation_check=(
            _newer_generation_answers if generation == GENERATION_LEGACY else None
        ),
        write_access_allowed=lambda: setting_writes_allowed(entry),
        config_entry_id=entry.entry_id,
        local_travel_times=partial(local_travel_times, entry),
    )

    try:
        guard_store = _setting_guard_store(hass, entry.entry_id)
        await async_take_over_file(
            hass, _former_setting_guard_store(hass, eag_id), guard_store
        )
        await coordinator.async_restore_setting_guards(guard_store)
        await coordinator.async_setup()
    except OpusAuthError as err:
        await coordinator.async_unload()
        raise ConfigEntryAuthFailed(
            translation_domain=DOMAIN, translation_key="invalid_auth"
        ) from err
    except OpusPermissionError as err:
        # Logged in, but the user's role is not allowed (REST API 2.4): a new
        # login does not help and retrying only opens more gateway sessions.
        await coordinator.async_unload()
        raise ConfigEntryError(
            translation_domain=DOMAIN,
            translation_key="insufficient_role",
            translation_placeholders={"role": err.role or "-"},
        ) from err
    except GatewayMismatchError as err:
        await coordinator.async_unload()
        raise ConfigEntryAuthFailed(
            translation_domain=DOMAIN, translation_key="wrong_gateway"
        ) from err
    except OpusApiError as err:
        await coordinator.async_unload()
        if (
            generation == GENERATION_LEGACY
            and isinstance(err, OpusConnectionError)
            and await async_detect_webui_2026(
                hass, entry.data[CONF_HOST], entry.data.get(CONF_PORT, DEFAULT_PORT)
            )
            is not None
        ):
            # The gateway no longer answers on its old port but a WebUI 2026
            # gateway does: it was updated. It needs a user login, which the
            # reauthentication asks for. Nothing is changed before that.
            raise ConfigEntryAuthFailed(
                translation_domain=DOMAIN,
                translation_key="webui_2026_login_required",
            ) from err
        # The translated ConfigEntryNotReady text is deliberately generic;
        # the log keeps the precise cause, without the gateway's identifiers.
        cause = mask_gateway_identifiers(str(err), eag_id)
        _LOGGER.warning(
            "OPUS gateway %s is not ready, Home Assistant will retry: %s",
            log_eurid(eag_id),
            cause,
        )
        raise ConfigEntryNotReady(
            translation_domain=DOMAIN,
            translation_key="gateway_unavailable",
        ) from err
    except BaseException:
        await coordinator.async_unload()
        raise

    entities = False
    try:
        version = coordinator.gateway_info.get("version")
        if generation == GENERATION_LEGACY:
            # Firmware 2.x still answers on the old HTTP port, but a coming
            # firmware update removes it. The entry is not changed here.
            async_set_legacy_port_sunset_issue(
                hass,
                entry.entry_id,
                active=firmware_major_version(version) == 2,
            )
        serial = coordinator.gateway_info.get("serialNumber")
        device_registry = dr.async_get(hass)
        gateway_device = device_registry.async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={(DOMAIN, eag_id)},
            manufacturer="OPUS",
            model="GreenNet Bridge",
            name=entry.title,
            serial_number=serial if isinstance(serial, str) and serial else None,
            sw_version=version if isinstance(version, str) else None,
        )
        entry.runtime_data = OpusGreenNetRuntimeData(
            coordinator=coordinator,
            gateway_device_id=gateway_device.id,
        )
        _remove_daily_read_entities(hass, eag_id)
        entities = True
        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
        async_setup_write_access_notice(hass, entry)
        _flag_missing_devices(hass, entry, coordinator)
        async_update_long_entity_ids_issue(hass, entry)
    except BaseException:
        if entities:
            await _async_unload_entities(hass, entry)
        await coordinator.async_unload()
        raise

    _LOGGER.info("Opus GreenNet Bridge setup complete: %s", log_eurid(eag_id))
    return True


async def _async_unload_entities(
    hass: HomeAssistant, entry: OpusGreenNetConfigEntry
) -> None:
    """Unload what a failed setup already added; else no later setup can add it."""
    for platform in PLATFORMS:
        try:
            await hass.config_entries.async_forward_entry_unload(entry, platform)
        except ValueError:
            # This one had not been set up yet.
            continue


# Entities of the daily settings read of v1.2.0b1, which was removed again.
_REMOVED_DAILY_READ_ENTITIES: tuple[tuple[str, str], ...] = (
    ("switch", "daily_settings_read"),
    ("time", "daily_settings_read_time"),
    ("sensor", "daily_settings_run"),
)


def _remove_daily_read_entities(hass: HomeAssistant, eag_id: str) -> None:
    """Remove the entities of the daily settings read left by v1.2.0b1."""
    registry = er.async_get(hass)
    for platform, suffix in _REMOVED_DAILY_READ_ENTITIES:
        if entity_id := registry.async_get_entity_id(
            platform, DOMAIN, f"{eag_id}_{suffix}"
        ):
            registry.async_remove(entity_id)


def _flag_missing_devices(
    hass: HomeAssistant,
    entry: OpusGreenNetConfigEntry,
    coordinator: OpusGreenNetCoordinator,
) -> None:
    """Raise a notice for every registered child the gateway no longer lists."""
    prefix = f"{entry.data[CONF_EAG_ID]}_"
    for device_entry in dr.async_entries_for_config_entry(
        dr.async_get(hass), entry.entry_id
    ):
        for domain, identifier in device_entry.identifiers:
            if (
                domain == DOMAIN
                and identifier.startswith(prefix)
                and (device_id := identifier[len(prefix) :])
            ):
                coordinator.async_flag_missing_device(
                    device_id,
                    device_entry.name_by_user or device_entry.name or device_id,
                )


def _setting_guard_store(
    hass: HomeAssistant, entry_id: str
) -> Store[StoredSettingGuards]:
    """Return where the protection of confirmed settings of an entry is saved.

    Home Assistant names the file in its log when it cannot be written.
    """
    return Store(
        hass, SETTING_GUARD_STORE_VERSION, f"{SETTING_GUARD_STORE_KEY}.{entry_id}"
    )


def _former_setting_guard_store(
    hass: HomeAssistant, eag_id: str
) -> Store[StoredSettingGuards]:
    """Return where it was saved before: named by the EURID."""
    return _setting_guard_store(hass, eag_id)


async def async_unload_entry(
    hass: HomeAssistant, entry: OpusGreenNetConfigEntry
) -> bool:
    """Unload a config entry."""
    if not await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        return False

    await entry.runtime_data.coordinator.async_unload()
    return True


async def async_remove_entry(
    hass: HomeAssistant, entry: OpusGreenNetConfigEntry
) -> None:
    """Remove repair issues and the saved bookkeeping of the removed entry."""
    async_delete_config_entry_issues(hass, entry.entry_id)
    await _setting_guard_store(hass, entry.entry_id).async_remove()
    if eag_id := entry.data.get(CONF_EAG_ID):
        await _former_setting_guard_store(hass, eag_id).async_remove()


async def async_remove_config_entry_device(
    hass: HomeAssistant,
    entry: OpusGreenNetConfigEntry,
    device_entry: dr.DeviceEntry,
) -> bool:
    """Forget one child locally; never unpair it or remove the gateway."""
    eag_id = entry.data[CONF_EAG_ID]
    if device_entry.config_entry_id != entry.entry_id:
        return False
    if (DOMAIN, eag_id) in device_entry.identifiers:
        return False
    prefix = f"{eag_id}_"
    child_ids = [
        identifier[len(prefix) :]
        for domain, identifier in device_entry.identifiers
        if domain == DOMAIN
        and identifier.startswith(prefix)
        and identifier[len(prefix) :]
    ]
    if len(child_ids) != 1:
        return False
    if child_ids[0].upper() == eag_id.upper():
        # Added by an earlier version; never offer to delete the gateway itself.
        return True
    if local_travel_times(entry, child_ids[0]):
        async_store_travel_times(hass, entry, child_ids[0], {})
    # Registry-only stale devices can also be removed when this entry is unloaded.
    if entry.state is ConfigEntryState.LOADED:
        coordinator = entry.runtime_data.coordinator
        # Read before forgetting: forgetting clears the gateway's deletion mark.
        deleted_on_gateway = coordinator.device_deleted_on_gateway(child_ids[0])
        coordinator.async_forget_device(child_ids[0])
        if deleted_on_gateway:
            # The gateway already deleted it; there is nothing left to offer.
            return True
        # Deleting it on the gateway is only offered; it needs a confirmation.
        async_offer_gateway_removal(
            hass,
            entry,
            child_ids[0],
            device_entry.name_by_user or device_entry.name or child_ids[0],
        )
    return True


def _register_services(hass: HomeAssistant) -> None:
    """Register integration service actions once."""
    if hass.services.has_service(DOMAIN, SERVICE_GET_DEVICE_CONFIG):
        return

    async def handle_get_device_configuration(
        call: ServiceCall,
    ) -> ServiceResponse:
        coordinator = _coordinator_for_call(hass, call)
        device_id = call.data[ATTR_DEVICE_ID]
        _validate_service_device(coordinator, device_id)
        return await coordinator.async_get_device_configuration(device_id)

    async def handle_set_device_configuration(call: ServiceCall) -> None:
        coordinator = _coordinator_for_call(hass, call)
        device_id = call.data[ATTR_DEVICE_ID]
        _validate_service_device(coordinator, device_id)
        configuration = call.data[ATTR_CONFIGURATION]
        # One after the other with entities and a restore of the backup page.
        async with coordinator.setting_lock(device_id):
            # Refused before it is queued or sent.
            await coordinator.async_set_device_configuration(
                device_id, configuration, check=True
            )

    async def handle_get_device_parameters(call: ServiceCall) -> ServiceResponse:
        coordinator = _coordinator_for_call(hass, call)
        device_id = call.data[ATTR_DEVICE_ID]
        _validate_service_device(coordinator, device_id)
        return await coordinator.async_get_device_parameters(device_id)

    async def handle_get_device_link_table_capacity(
        call: ServiceCall,
    ) -> ServiceResponse:
        coordinator = _coordinator_for_call(hass, call)
        device_id = call.data[ATTR_DEVICE_ID]
        _validate_service_device(coordinator, device_id)
        return await coordinator.async_get_device_link_table_capacity(device_id)

    async def handle_get_device_link_tables(call: ServiceCall) -> ServiceResponse:
        coordinator = _coordinator_for_call(hass, call)
        device_id = call.data[ATTR_DEVICE_ID]
        _validate_service_device(coordinator, device_id)
        return await coordinator.async_get_device_link_tables(device_id)

    async def handle_get_device_key_overrides(call: ServiceCall) -> ServiceResponse:
        coordinator = _coordinator_for_call(hass, call)
        device_id = call.data[ATTR_DEVICE_ID]
        _validate_service_device(coordinator, device_id)
        return await coordinator.async_get_device_key_overrides(device_id)

    async def handle_query_device_status(call: ServiceCall) -> None:
        coordinator = _coordinator_for_call(hass, call)
        device_id = call.data[ATTR_DEVICE_ID]
        device = _validate_service_device(coordinator, device_id)
        channel = call.data[ATTR_CHANNEL]
        if channel >= device.channel_count:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="invalid_device_channel",
                translation_placeholders={
                    "device_id": device_id,
                    "channel": str(channel),
                },
            )
        await _async_require_control(hass, call, coordinator)
        await coordinator.async_query_device_status(device_id, channel)

    async def handle_set_cover_position(call: ServiceCall) -> None:
        coordinator = _coordinator_for_call(hass, call)
        device_id = call.data[ATTR_DEVICE_ID]
        device = _validate_service_device(coordinator, device_id)
        repositioning = REPOSITIONING_OPTIONS[call.data[ATTR_REPOSITIONING]]
        channel = call.data[ATTR_CHANNEL]
        angle = call.data.get(ATTR_ANGLE)
        if (
            not device.is_cover
            or channel >= device.channel_count
            or (
                repositioning != REPOSITIONING_DIRECT
                and not device.supports_repositioning
            )
        ):
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="repositioning_not_supported",
                translation_placeholders={"device_id": device_id},
            )
        if angle is not None and not device.supports_tilt_for_channel(channel):
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="cover_angle_not_supported",
                translation_placeholders={"device_id": device_id},
            )
        unique_id = None
        # A blind with a profile the cover platform does not know has only
        # other entities, for example buttons.
        if device.entity_type == COVER_DOMAIN:
            unique_id = f"{coordinator.eag_id}_{device_id}"
            if device.channel_count > 1:
                unique_id = f"{unique_id}_ch{channel}"
        await _async_require_control(hass, call, coordinator, unique_id)
        COMMANDED_BY_HAND.set(call.context.user_id is not None)
        # Home Assistant position (100 = open) -> OPUS position (0 = open).
        await coordinator.async_set_cover_position(
            device_id,
            100 - call.data[ATTR_POSITION],
            channel,
            repositioning=(
                None if repositioning == REPOSITIONING_DIRECT else repositioning
            ),
            angle=angle,
        )

    async def handle_reload_entry(call: ServiceCall) -> None:
        config_entry_id = call.data.get(ATTR_CONFIG_ENTRY_ID)
        if config_entry_id:
            entry = _loaded_entry(hass, config_entry_id)
            await hass.config_entries.async_reload(entry.entry_id)
            return

        for loaded_entry in hass.config_entries.async_loaded_entries(DOMAIN):
            await hass.config_entries.async_reload(loaded_entry.entry_id)

    async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_GET_DEVICE_CONFIG,
        handle_get_device_configuration,
        schema=SERVICE_DEVICE_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
    async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_SET_DEVICE_CONFIG,
        handle_set_device_configuration,
        schema=SERVICE_SET_CONFIG_SCHEMA,
    )
    async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_GET_DEVICE_PARAMS,
        handle_get_device_parameters,
        schema=SERVICE_DEVICE_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
    async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_GET_DEVICE_LINK_TABLE_CAPACITY,
        handle_get_device_link_table_capacity,
        schema=SERVICE_DEVICE_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
    async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_GET_DEVICE_LINK_TABLES,
        handle_get_device_link_tables,
        schema=SERVICE_DEVICE_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
    async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_GET_DEVICE_KEY_OVERRIDES,
        handle_get_device_key_overrides,
        schema=SERVICE_DEVICE_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_QUERY_DEVICE_STATUS,
        handle_query_device_status,
        schema=SERVICE_QUERY_DEVICE_STATUS_SCHEMA,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_SET_COVER_POSITION,
        handle_set_cover_position,
        schema=SERVICE_SET_COVER_POSITION_SCHEMA,
    )
    async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_RELOAD_ENTRY,
        handle_reload_entry,
        schema=vol.Schema({vol.Optional(ATTR_CONFIG_ENTRY_ID): cv.string}),
    )
