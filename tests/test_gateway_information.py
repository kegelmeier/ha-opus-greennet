"""What the gateway tells about itself is kept in the size a gateway has."""

from __future__ import annotations

import threading
from typing import Any
from unittest.mock import patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from custom_components.opus_greennet import coordinator as module
from custom_components.opus_greennet import diagnostics
from custom_components.opus_greennet.const import DOMAIN
from custom_components.opus_greennet.diagnostics import (
    async_get_config_entry_diagnostics,
)
from custom_components.opus_greennet.protocol import system_info
from tests.fake_gateway import FakeGateway, device_object
from tests.ha_helpers import setup_bridge, wait_until

USUAL: dict[str, Any] = {
    "version": "1.21.30",
    "serialNumber": "S-0123456789",
    "baseId": "FFAA0000",
    "receiveCounter": 12,
    "processes": [
        {"featureId": f"feature{number}", "version": "1", "state": "running"}
        for number in range(100)
    ],
}
ENDLESS: dict[str, Any] = {
    "serialNumber": "7" * 65,
    "appVersion": "9" * 256,
    "token": ["x" * 1000] * 100,
}


@pytest.mark.parametrize("again", [False, True])
async def test_endless_information_is_left_out(
    hass: HomeAssistant, gateway: FakeGateway, again: bool
) -> None:
    gateway.devices = [device_object("DEV1", "D2-01-01")]
    gateway.system_info = {**USUAL, **({} if again else ENDLESS)}
    entry = await setup_bridge(hass, gateway)
    coordinator = entry.runtime_data.coordinator
    if again:
        gateway.system_info = {**USUAL, **ENDLESS}
        await coordinator._async_refresh_system_info()
    info = coordinator.gateway_info
    assert not {"appVersion", "token"} & info.keys()
    assert info.get("serialNumber") == (USUAL["serialNumber"] if again else None)
    for key in ("version", "baseId", "receiveCounter", "processes"):
        assert info[key] == USUAL[key]


async def test_what_is_kept_is_limited_as_a_whole(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    gateway.devices = [device_object("DEV1", "D2-01-01")]
    gateway.system_info = {**USUAL, **{f"k{n}": "x" * 200 for n in range(2000)}}
    entry = await setup_bridge(hass, gateway)
    info = entry.runtime_data.coordinator.gateway_info
    assert info["version"] == "1.21.30"
    assert sum(len(str(value)) for value in info.values()) < 70_000


def test_an_endless_identifier_is_not_searched() -> None:
    endless = "1" * 65
    with patch.object(module.re, "compile", wraps=module.re.compile) as search:
        text = module.mask_gateway_identifiers(
            f"AABB0011 S-012345678 {endless}", "AABB0011", "S-012345678", endless
        )
    assert text == f"<gateway-id> <gateway-id> {endless}"
    assert search.call_args_list
    assert all(len(call.args[0]) < 20 for call in search.call_args_list)


async def test_identifiers_are_searched_beside_the_event_loop(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    gateway.devices = [device_object("DEV1", "D2-01-01")]
    entry = await setup_bridge(hass, gateway)
    threads: list[threading.Thread] = []
    real = diagnostics._redact_diagnostics

    def redact(*args: Any) -> dict[str, object]:
        threads.append(threading.current_thread())
        return real(*args)

    with patch.object(diagnostics, "_redact_diagnostics", redact):
        result = await async_get_config_entry_diagnostics(hass, entry)
    assert threads and threads[0] is not threading.current_thread()
    assert "DEV1" not in str(result)


@pytest.mark.parametrize("value", [float("nan"), float("inf"), 10**200 * 10**150])
async def test_a_counter_that_is_no_usable_number_is_unknown(
    hass: HomeAssistant,
    gateway: FakeGateway,
    caplog: pytest.LogCaptureFixture,
    value: float,
) -> None:
    gateway.devices = [device_object("DEV1", "D2-01-01")]
    gateway.system_info = {"receiveCounter": 5, "averageDbm": -60}
    entry = await setup_bridge(hass, gateway)
    registry = er.async_get(hass)
    found = [
        registry.async_get_entity_id("sensor", DOMAIN, f"{gateway.eurid}_gateway_{key}")
        for key in ("receive_counter", "average_dbm")
    ]
    assert all(found)
    # As a later answer with other values brings them.
    coordinator = entry.runtime_data.coordinator
    coordinator.gateway_info = {"receiveCounter": value, "averageDbm": value}
    signal = f"{module.SIGNAL_GATEWAY_INFO_UPDATE}_{gateway.eurid}"
    module.async_dispatcher_send(hass, signal)
    await wait_until(
        lambda: all(hass.states.get(one).state == "unknown" for one in found)
    )
    assert gateway.eurid not in caplog.text


@pytest.mark.parametrize("before", [0, 2000])
def test_another_gateway_is_noticed_whatever_it_sends(before: int) -> None:
    """Leaving out its identity would make it look like the right one."""
    info = {f"k{n}": "x" * 200 for n in range(before)}
    kept = system_info({"systemInfo": {**info, "eurid": "A" * 5000}})
    assert kept["eurid"] == "A" * 64
