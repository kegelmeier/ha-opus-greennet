"""Service actions through Home Assistant's real service registry.

Covers the quality-scale rules action-setup and action-exceptions: actions are
registered in ``async_setup``, validate their target config entry and device,
and raise translated exceptions instead of failing silently.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant import config_entries
from homeassistant.auth import auth_manager_from_config
from homeassistant.auth.const import (
    GROUP_ID_ADMIN,
    GROUP_ID_READ_ONLY,
    GROUP_ID_USER,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import Context, HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import (
    HomeAssistantError,
    ServiceValidationError,
    Unauthorized,
    UnknownUser,
)
from homeassistant.helpers import entity_registry as er

from custom_components.opus_greennet import _register_services
from custom_components.opus_greennet.api import OpusTimeoutError
from custom_components.opus_greennet.const import DOMAIN
from tests.fake_gateway import FakeGateway, device_object, telegram
from tests.ha_helpers import configure_bridge, setup_bridge, wait_for_entity, wait_until

DEVICE_ID = "AABB1122"
CONFIGURATION_PATH = f"/devices/{DEVICE_ID}/configuration"
PARAMETERS_PATH = f"/devices/{DEVICE_ID}/parameters"
TIMER = {"configuration": {"parameters": [{"key": "timer", "value": 2}]}}


@pytest.fixture
def answering_gateway(gateway: FakeGateway) -> FakeGateway:
    """Let the gateway answer configuration and parameter reads."""
    gateway.devices = [
        device_object(
            DEVICE_ID,
            "D2-01-00",
            friendly_id="Desk switch",
            states=[{"key": "switch", "value": "off"}],
        )
    ]
    gateway.responses[CONFIGURATION_PATH] = {
        "header": {"httpStatus": 200, "content": "configuration"},
        "configuration": {"a": 1},
    }
    gateway.responses[PARAMETERS_PATH] = {
        "header": {"httpStatus": 200, "content": "parameters"},
        "parameters": [{"k": "v"}],
    }
    return gateway


@pytest.fixture
async def second_gateway(gateway: FakeGateway) -> AsyncIterator[FakeGateway]:
    """Run another gateway with its own EURID and the same device."""
    fake = FakeGateway(eurid="CCDD0022", password="CCDD0022")
    fake.devices = gateway.devices
    await fake.start()
    try:
        yield fake
    finally:
        await fake.stop()


async def _setup_entry(hass: HomeAssistant, gateway: FakeGateway):
    result = await configure_bridge(hass, gateway)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    await gateway.wait_for_stream()
    await wait_for_entity(hass, "switch", f"{gateway.eurid}_{DEVICE_ID}")
    return result["result"]


async def _get_configuration(hass: HomeAssistant, **data):
    return await hass.services.async_call(
        DOMAIN,
        "get_device_configuration",
        {"device_id": DEVICE_ID, **data},
        blocking=True,
        return_response=True,
    )


async def test_actions_are_registered_before_any_entry_loads(hass: HomeAssistant):
    """action-setup: actions exist after async_setup, without a loaded entry."""
    from homeassistant.setup import async_setup_component

    assert await async_setup_component(hass, DOMAIN, {})
    for service in (
        "get_device_configuration",
        "set_device_configuration",
        "get_device_parameters",
        "get_device_measurement_corrections",
        "query_device_status",
        "reload_entry",
    ):
        assert hass.services.has_service(DOMAIN, service)
    with pytest.raises(ServiceValidationError) as error:
        await _get_configuration(hass)
    assert error.value.translation_key == "no_loaded_config_entry"


async def test_get_and_set_configuration_and_parameters(
    hass: HomeAssistant, answering_gateway: FakeGateway
):
    entry = await _setup_entry(hass, answering_gateway)

    configuration = await _get_configuration(hass, config_entry_id=entry.entry_id)
    assert configuration["configuration"] == {"a": 1}

    parameters = await hass.services.async_call(
        DOMAIN,
        "get_device_parameters",
        {"device_id": DEVICE_ID},
        blocking=True,
        return_response=True,
    )
    assert parameters["parameters"] == [{"k": "v"}]

    await hass.services.async_call(
        DOMAIN,
        "set_device_configuration",
        {"device_id": DEVICE_ID, "configuration": TIMER},
        blocking=True,
    )
    assert answering_gateway.requests_to("GET", CONFIGURATION_PATH) == [None]
    # Once for the action above and once for the limits of the write.
    assert answering_gateway.requests_to("GET", PARAMETERS_PATH) == [None, None]
    assert answering_gateway.requests_to("PUT", CONFIGURATION_PATH) == [TIMER]


async def test_status_query_uses_the_selected_channel_and_waits_for_feedback(
    hass: HomeAssistant, gateway: FakeGateway
):
    gateway.devices = [
        device_object(
            DEVICE_ID,
            "D2-01-11",
            states=[
                {"key": "switch", "value": "off", "channel": 0},
                {"key": "switch", "value": "off", "channel": 1},
            ],
        )
    ]
    await setup_bridge(hass, gateway)
    channel_zero = await wait_for_entity(
        hass, "switch", f"{gateway.eurid}_{DEVICE_ID}_ch0"
    )
    channel_one = await wait_for_entity(
        hass, "switch", f"{gateway.eurid}_{DEVICE_ID}_ch1"
    )

    await hass.services.async_call(
        DOMAIN,
        "query_device_status",
        {"device_id": DEVICE_ID, "channel": 1},
        blocking=True,
    )
    assert gateway.requests_to("PUT", f"/devices/{DEVICE_ID}/state") == [
        {
            "state": {
                "functions": [
                    {"key": "channel", "value": "1"},
                    {"key": "query", "value": "status"},
                ]
            }
        }
    ]
    assert hass.states.get(channel_one).state == "off"
    await gateway.push(
        telegram(DEVICE_ID, [{"key": "switch", "value": "on", "channel": 1}])
    )
    await wait_until(lambda: hass.states.get(channel_one).state == "on")
    assert hass.states.get(channel_zero).state == "off"


async def test_status_query_rejects_an_invalid_channel(
    hass: HomeAssistant, answering_gateway: FakeGateway
):
    await _setup_entry(hass, answering_gateway)
    with pytest.raises(ServiceValidationError) as error:
        await hass.services.async_call(
            DOMAIN,
            "query_device_status",
            {"device_id": DEVICE_ID, "channel": 1},
            blocking=True,
        )
    assert error.value.translation_key == "invalid_device_channel"
    assert answering_gateway.requests_to("PUT", f"/devices/{DEVICE_ID}/state") == []


async def test_status_query_uses_the_selected_gateway(
    hass: HomeAssistant, answering_gateway: FakeGateway, second_gateway: FakeGateway
):
    await _setup_entry(hass, answering_gateway)
    entry = await _setup_entry(hass, second_gateway)
    await hass.services.async_call(
        DOMAIN,
        "query_device_status",
        {"device_id": DEVICE_ID, "config_entry_id": entry.entry_id},
        blocking=True,
    )
    path = f"/devices/{DEVICE_ID}/state"
    assert answering_gateway.requests_to("PUT", path) == []
    assert second_gateway.requests_to("PUT", path) == [
        {"state": {"functions": [{"key": "query", "value": "status"}]}}
    ]


async def test_unknown_device_is_a_validation_error_without_request(
    hass: HomeAssistant, answering_gateway: FakeGateway
):
    await _setup_entry(hass, answering_gateway)
    for service, data in (
        ("get_device_configuration", {"device_id": "DEADBEEF"}),
        ("get_device_parameters", {"device_id": "DEADBEEF"}),
        ("query_device_status", {"device_id": "DEADBEEF"}),
        ("set_device_configuration", {"device_id": "DEADBEEF", "configuration": {}}),
    ):
        with pytest.raises(ServiceValidationError) as error:
            await hass.services.async_call(
                DOMAIN,
                service,
                data,
                blocking=True,
                return_response=service
                in {"get_device_configuration", "get_device_parameters"},
            )
        assert error.value.translation_key == "device_not_found"
        assert error.value.translation_placeholders == {"device_id": "DEADBEEF"}
    assert not [path for _, path, _ in answering_gateway.requests if "DEADBEEF" in path]


async def test_rejected_read_surfaces_translated_error(
    hass: HomeAssistant, answering_gateway: FakeGateway
):
    await _setup_entry(hass, answering_gateway)
    answering_gateway.responses[CONFIGURATION_PATH] = {
        "header": {"httpStatus": 404, "message": "no ReCom answer"}
    }
    with pytest.raises(HomeAssistantError) as error:
        await _get_configuration(hass)
    assert error.value.translation_key == "request_rejected"
    assert error.value.translation_placeholders == {
        "device_id": DEVICE_ID,
        "reason": "status 404: no ReCom answer",
    }


async def test_rejected_write_surfaces_translated_error(
    hass: HomeAssistant, answering_gateway: FakeGateway
):
    await _setup_entry(hass, answering_gateway)
    answering_gateway.status[CONFIGURATION_PATH] = 500
    with pytest.raises(HomeAssistantError) as error:
        await hass.services.async_call(
            DOMAIN,
            "set_device_configuration",
            {"device_id": DEVICE_ID, "configuration": TIMER},
            blocking=True,
        )
    assert error.value.translation_key == "request_rejected"
    assert error.value.translation_placeholders["reason"] == (
        "status 500: forced failure"
    )


async def test_read_without_answer_raises_timeout_error(
    hass: HomeAssistant, answering_gateway: FakeGateway
):
    """A ReCom read that is never answered fails with a translated timeout."""
    entry = await _setup_entry(hass, answering_gateway)
    client = entry.runtime_data.coordinator.client
    with (
        patch.object(
            client,
            "async_get",
            AsyncMock(side_effect=OpusTimeoutError("GET timed out")),
        ),
        pytest.raises(HomeAssistantError) as error,
    ):
        await _get_configuration(hass)
    assert error.value.translation_key == "request_timeout"


async def test_actions_fail_while_the_gateway_is_unavailable(
    hass: HomeAssistant, answering_gateway: FakeGateway
):
    entry = await _setup_entry(hass, answering_gateway)
    coordinator = entry.runtime_data.coordinator
    with patch(
        "custom_components.opus_greennet.coordinator.STREAM_BACKOFF_MAX",
        0.02,
    ):
        await answering_gateway.stop()
        await wait_until(lambda: not coordinator.available)
        requests = len(answering_gateway.requests)
        with pytest.raises(HomeAssistantError) as error:
            await _get_configuration(hass)
        assert error.value.translation_key == "gateway_unavailable"
        assert len(answering_gateway.requests) == requests

        await answering_gateway.start()
        await wait_until(lambda: coordinator.available)
    configuration = await _get_configuration(hass)
    assert configuration["configuration"] == {"a": 1}


async def test_unknown_and_unloaded_entries_are_validation_errors(
    hass: HomeAssistant, answering_gateway: FakeGateway
):
    entry = await _setup_entry(hass, answering_gateway)
    with pytest.raises(ServiceValidationError) as error:
        await hass.services.async_call(
            DOMAIN,
            "get_device_parameters",
            {"device_id": DEVICE_ID, "config_entry_id": "missing"},
            blocking=True,
            return_response=True,
        )
    assert error.value.translation_key == "config_entry_not_found"
    assert error.value.translation_placeholders == {"config_entry_id": "missing"}

    assert await hass.config_entries.async_unload(entry.entry_id)
    with pytest.raises(ServiceValidationError) as error:
        await hass.services.async_call(
            DOMAIN,
            "reload_entry",
            {"config_entry_id": entry.entry_id},
            blocking=True,
        )
    assert error.value.translation_key == "config_entry_not_loaded"
    assert entry.state is config_entries.ConfigEntryState.NOT_LOADED


async def test_entry_of_another_domain_is_not_accepted(
    hass: HomeAssistant, answering_gateway: FakeGateway
):
    await _setup_entry(hass, answering_gateway)
    other = config_entries.ConfigEntry(
        data={},
        discovery_keys={},
        domain="other_domain",
        minor_version=1,
        options={},
        source="user",
        subentries_data=None,
        title="Other",
        unique_id=None,
        version=1,
    )
    await hass.config_entries.async_add(other)
    with pytest.raises(ServiceValidationError) as error:
        await _get_configuration(hass, config_entry_id=other.entry_id)
    assert error.value.translation_key == "config_entry_not_found"


async def test_reload_one_or_all_entries(
    hass: HomeAssistant, answering_gateway: FakeGateway, second_gateway: FakeGateway
):
    first = await _setup_entry(hass, answering_gateway)
    second = await _setup_entry(hass, second_gateway)
    first_coordinator = first.runtime_data.coordinator
    second_coordinator = second.runtime_data.coordinator

    await hass.services.async_call(
        DOMAIN, "reload_entry", {"config_entry_id": first.entry_id}, blocking=True
    )
    await hass.async_block_till_done()
    assert first.runtime_data.coordinator is not first_coordinator
    assert not first_coordinator.available
    assert second.runtime_data.coordinator is second_coordinator

    # With two loaded gateways a device action needs an explicit selection.
    with pytest.raises(ServiceValidationError) as error:
        await _get_configuration(hass)
    assert error.value.translation_key == "config_entry_required"
    # The selection decides which gateway is asked.
    await _get_configuration(hass, config_entry_id=second.entry_id)
    assert second_gateway.requests_to("GET", CONFIGURATION_PATH) == [None]
    assert answering_gateway.requests_to("GET", CONFIGURATION_PATH) == []

    first_coordinator = first.runtime_data.coordinator
    await hass.services.async_call(DOMAIN, "reload_entry", {}, blocking=True)
    await hass.async_block_till_done()
    assert first.runtime_data.coordinator is not first_coordinator
    assert second.runtime_data.coordinator is not second_coordinator
    assert first.state is config_entries.ConfigEntryState.LOADED
    assert second.state is config_entries.ConfigEntryState.LOADED


def test_services_are_registered_only_once() -> None:
    hass = MagicMock()
    hass.services.has_service.return_value = True
    with patch(
        "custom_components.opus_greennet.async_register_admin_service"
    ) as register:
        _register_services(hass)
    register.assert_not_called()


def test_device_configuration_actions_are_for_administrators_only() -> None:
    hass = MagicMock()
    hass.services.has_service.return_value = False
    with patch(
        "custom_components.opus_greennet.async_register_admin_service"
    ) as register:
        _register_services(hass)
    admin_only = {call.args[2] for call in register.call_args_list}
    assert {
        "get_device_configuration",
        "set_device_configuration",
        "get_device_parameters",
        "get_device_link_table_capacity",
        "get_device_link_tables",
    } <= admin_only
    # Moving a blind is an everyday action, not an administrator one.
    assert "set_cover_position" not in admin_only


# -- who may use the actions that switch or move -------------------------------


@pytest.fixture
async def cover_entry(hass: HomeAssistant, gateway: FakeGateway) -> ConfigEntry:
    """Set up a blind, with an owner who already exists."""
    hass.auth = await auth_manager_from_config(hass, [], [])
    await hass.auth.async_create_user("Owner", group_ids=[GROUP_ID_ADMIN])
    gateway.devices = [
        device_object(
            DEVICE_ID,
            "D2-05-02",
            friendly_id="Blind",
            states=[{"key": "position", "value": "0"}],
        )
    ]
    return await setup_bridge(hass, gateway)


async def _act(hass: HomeAssistant, action: str, context: Context) -> None:
    data: dict[str, object] = {"device_id": DEVICE_ID}
    if action == "set_cover_position":
        data["position"] = 40
    await hass.services.async_call(DOMAIN, action, data, blocking=True, context=context)


@pytest.mark.parametrize("action", ["set_cover_position", "query_device_status"])
async def test_a_user_who_may_only_look_moves_nothing(
    hass: HomeAssistant, gateway: FakeGateway, cover_entry: ConfigEntry, action: str
) -> None:
    """The same rights count as for the entity of the blind."""
    path = f"/devices/{DEVICE_ID}/state"
    gateway.requests.clear()
    for groups in ([GROUP_ID_READ_ONLY], []):
        user = await hass.auth.async_create_user("Guest", group_ids=groups)
        with pytest.raises(Unauthorized):
            await _act(hass, action, Context(user_id=user.id))
    with pytest.raises(UnknownUser):
        await _act(hass, action, Context(user_id="gone"))
    assert gateway.requests_to("PUT", path) == []

    user = await hass.auth.async_create_user("Family", group_ids=[GROUP_ID_USER])
    admin = await hass.auth.async_create_user("Admin", group_ids=[GROUP_ID_ADMIN])
    # An automation acts without a user.
    for user_id in (user.id, admin.id, None):
        await _act(hass, action, Context(user_id=user_id))
    assert len(gateway.requests_to("PUT", path)) == 3


async def test_a_blind_without_a_cover_entity_counts_its_other_entities(
    hass: HomeAssistant, gateway: FakeGateway, cover_entry: ConfigEntry
) -> None:
    """Not every blind profile gets a cover; its users may still move it."""
    device = cover_entry.runtime_data.coordinator.devices[DEVICE_ID]
    path = f"/devices/{DEVICE_ID}/state"
    gateway.requests.clear()
    guest = await hass.auth.async_create_user("Guest", group_ids=[GROUP_ID_READ_ONLY])
    user = await hass.auth.async_create_user("Family", group_ids=[GROUP_ID_USER])
    er.async_get(hass).async_remove("cover.blind")
    with (
        patch.object(type(device), "entity_type", "sensor"),
        patch.object(type(device), "is_cover", True),
    ):
        with pytest.raises(Unauthorized):
            await _act(hass, "set_cover_position", Context(user_id=guest.id))
        await _act(hass, "set_cover_position", Context(user_id=user.id))
    assert len(gateway.requests_to("PUT", path)) == 1
