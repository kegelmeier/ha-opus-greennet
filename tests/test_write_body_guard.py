"""A request body composed by a caller is checked before any request is queued.

``set_device_configuration`` forwards a caller-supplied object to the device
over the radio. ``json.dumps`` writes ``NaN`` as if it were JSON and raises
``TypeError`` for other types, and neither is mapped by the client, so the body
is checked at the service boundary (phase 6).
"""

from __future__ import annotations

import datetime
import json
from pathlib import Path

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

from custom_components.opus_greennet.const import CONF_ALLOW_SETTING_WRITES, DOMAIN
from custom_components.opus_greennet.protocol import configuration_limit_problem
from custom_components.opus_greennet.wire import (
    MAX_BODY_DEPTH,
    MAX_BODY_SIZE,
    json_body_problem,
)
from tests.fake_gateway import FakeGateway
from tests.test_service_actions import (
    CONFIGURATION_PATH,
    DEVICE_ID,
    PARAMETERS_PATH,
    TIMER,
    _setup_entry,
    answering_gateway,  # noqa: F401  (fixture)
)

NOT_JSON = "the value contains data that is not valid JSON"


def _nested(levels: int) -> dict[str, object]:
    """Return an object with ``levels`` nested containers."""
    value: dict[str, object] = {}
    for _ in range(levels - 1):
        value = {"a": value}
    return value


def _circular() -> dict[str, object]:
    value: dict[str, object] = {}
    value["self"] = value
    return value


@pytest.mark.parametrize(
    "value",
    [
        {},
        {"configuration": {"parameters": {"verticalMovementTime": 45.5}}},
        {"list": [1, "two", 3.0, None, True, {"nested": []}]},
        {"unicode": "Büro ☀", "negative": -1, "zero": 0.0},
        _nested(MAX_BODY_DEPTH),
        {"text": "x" * (MAX_BODY_SIZE - 20)},
    ],
)
def test_encodable_bodies_are_accepted(value: object) -> None:
    assert json_body_problem(value) is None
    json.dumps(value, allow_nan=False)


@pytest.mark.parametrize(
    "value",
    [
        {"a": float("nan")},
        {"a": [float("inf")]},
        {"a": -float("inf")},
        {1: "integer key"},
        {"a": {1, 2}},
        {"a": (1, 2)},
        {"a": datetime.datetime(2026, 10, 25)},
        {"a": b"bytes"},
        {"a": {"b": object()}},
        {"a": 10**5000},
    ],
)
def test_bodies_json_cannot_encode_are_refused(value: object) -> None:
    assert json_body_problem(value) == NOT_JSON


@pytest.mark.parametrize(
    "value",
    [
        _nested(MAX_BODY_DEPTH + 1),
        _nested(500),
        [[[[[[[[[[[[[[[[[1]]]]]]]]]]]]]]]]],
        _circular(),
    ],
)
def test_too_deep_or_circular_bodies_are_refused(value: object) -> None:
    assert json_body_problem(value) == "the value is nested too deeply"


def test_oversized_bodies_are_refused() -> None:
    assert json_body_problem({"text": "x" * MAX_BODY_SIZE}) == (
        "the value is too large"
    )
    assert json_body_problem({str(index): index for index in range(20000)}) == (
        "the value is too large"
    )


def test_the_problem_text_never_repeats_the_value() -> None:
    secret = "s3cr3t-value"
    problem = json_body_problem({secret: {1, 2}, "k": secret})
    assert problem is not None
    assert secret not in problem


@pytest.mark.parametrize(
    ("configuration", "reason"),
    [
        ({"a": float("nan")}, NOT_JSON),
        ({"a": {1, 2}}, NOT_JSON),
        ({"a": datetime.datetime(2026, 10, 25)}, NOT_JSON),
        (_nested(MAX_BODY_DEPTH + 1), "the value is nested too deeply"),
        ({"text": "x" * MAX_BODY_SIZE}, "the value is too large"),
    ],
)
async def test_set_device_configuration_refuses_before_any_request(
    hass: HomeAssistant,
    answering_gateway: FakeGateway,  # noqa: F811
    configuration: dict[str, object],
    reason: str,
) -> None:
    await _setup_entry(hass, answering_gateway)

    with pytest.raises(ServiceValidationError) as error:
        await hass.services.async_call(
            DOMAIN,
            "set_device_configuration",
            {"device_id": DEVICE_ID, "configuration": configuration},
            blocking=True,
        )

    assert error.value.translation_key == "invalid_configuration"
    assert error.value.translation_placeholders == {
        "device_id": DEVICE_ID,
        "reason": reason,
    }
    assert answering_gateway.requests_to("PUT", CONFIGURATION_PATH) == []

    # The refusal leaves the queue and the service usable.
    await hass.services.async_call(
        DOMAIN,
        "set_device_configuration",
        {"device_id": DEVICE_ID, "configuration": TIMER},
        blocking=True,
    )
    assert answering_gateway.requests_to("PUT", CONFIGURATION_PATH) == [TIMER]


def _configuration(*parameters: object) -> dict[str, object]:
    return {"configuration": {"parameters": list(parameters)}}


@pytest.mark.parametrize(
    "configuration",
    [
        {},
        {"b": 2},
        {"configuration": []},
        {"configuration": {}},
        {"configuration": {"parameters": {}}},
        _configuration(),
        _configuration("timer"),
        _configuration({"key": "timer"}),
        _configuration({"key": "timer", "value": None}),
        _configuration({"key": "timer", "value": [1]}),
        _configuration({"key": "", "value": 1}),
        _configuration({"key": 1, "value": 1}),
        _configuration({"key": "timer", "value": 1}, {"key": "timer", "value": 2}),
    ],
)
async def test_a_configuration_of_another_form_sends_nothing(
    hass: HomeAssistant,
    answering_gateway: FakeGateway,  # noqa: F811
    configuration: dict[str, object],
) -> None:
    await _setup_entry(hass, answering_gateway)
    answering_gateway.requests.clear()

    with pytest.raises(ServiceValidationError) as error:
        await _write(hass, configuration)

    assert error.value.translation_key == "invalid_configuration"
    assert not [call for call in answering_gateway.requests if DEVICE_ID in call[1]]


@pytest.mark.parametrize(
    ("value", "accepted"),
    [
        (0, True),
        (6553.5, True),
        (-1, False),
        (6554, False),
        ("5", False),
        (True, False),
        ("off", True),
        (9000.0, True),
        ("on", False),
    ],
)
async def test_a_value_outside_the_limits_of_the_device_is_not_written(
    hass: HomeAssistant,
    answering_gateway: FakeGateway,  # noqa: F811
    value: object,
    accepted: bool,
) -> None:
    await _setup_entry(hass, answering_gateway)
    answering_gateway.responses[PARAMETERS_PATH]["parameters"] = [
        {
            "key": "timer",
            "values": [
                {"range": {"min": 0, "max": 6553.5, "step": 0.1}},
                {"value": "off"},
                {"value": 9000},
            ],
        }
    ]
    configuration = _configuration({"key": "timer", "value": value})
    if accepted:
        await _write(hass, configuration)
    else:
        with pytest.raises(ServiceValidationError) as error:
            await _write(hass, configuration)
        assert error.value.translation_placeholders["reason"] == (
            "the device does not take this value for timer"
        )
    sent = answering_gateway.requests_to("PUT", CONFIGURATION_PATH)
    assert sent == ([configuration] if accepted else [])


async def test_what_was_read_can_be_written_back_with_one_change(
    hass: HomeAssistant,
    answering_gateway: FakeGateway,  # noqa: F811
) -> None:
    """A switch can report a number its own list of values does not name."""
    fixtures = Path(__file__).parent / "fixtures"
    stored, limits = (
        json.loads((fixtures / f"{kind}_d2_01_01.json").read_text(encoding="utf-8"))
        for kind in ("configuration", "parameters")
    )
    answering_gateway.responses[CONFIGURATION_PATH] = stored
    answering_gateway.responses[PARAMETERS_PATH] = limits
    await _setup_entry(hass, answering_gateway)
    values = {
        item["key"]: item["value"] for item in stored["configuration"]["parameters"]
    }

    def changed(**change: object) -> dict[str, object]:
        return _configuration(
            *(
                {"key": key, "value": value}
                for key, value in {**values, **change}.items()
            )
        )

    # 3 is the default the device names, 0 is what it holds.
    for change in ({"timer": 120}, {"functionRockerA": 3}):
        await _write(hass, changed(**change))
    assert answering_gateway.requests_to("PUT", CONFIGURATION_PATH) == [
        changed(timer=120),
        changed(functionRockerA=3),
    ]
    for change in ({"functionRockerA": 1}, {"functionRockerA": False}, {"timer": 1}):
        with pytest.raises(ServiceValidationError):
            await _write(hass, changed(**change))
    assert len(answering_gateway.requests_to("PUT", CONFIGURATION_PATH)) == 2


async def test_a_value_of_another_channel_is_not_the_one_stored() -> None:
    limits = {"parameters": [{"key": "mode", "values": [{"value": "a"}]}]}
    stored = _configuration({"key": "mode", "channel": 1, "value": 7})
    for channel, known in ((1, True), (0, False)):
        written = _configuration({"key": "mode", "channel": channel, "value": 7})
        problem = configuration_limit_problem(written, limits, stored)
        assert (problem is None) == known


async def test_nothing_is_written_when_the_limits_cannot_be_read(
    hass: HomeAssistant,
    answering_gateway: FakeGateway,  # noqa: F811
) -> None:
    await _setup_entry(hass, answering_gateway)
    answering_gateway.status[PARAMETERS_PATH] = 500
    with pytest.raises(HomeAssistantError):
        await _write(hass, TIMER)
    assert answering_gateway.requests_to("PUT", CONFIGURATION_PATH) == []


async def test_without_write_access_the_limits_are_not_read_either(
    hass: HomeAssistant,
    answering_gateway: FakeGateway,  # noqa: F811
) -> None:
    entry = await _setup_entry(hass, answering_gateway)
    hass.config_entries.async_update_entry(
        entry, options={CONF_ALLOW_SETTING_WRITES: False}
    )
    with pytest.raises(HomeAssistantError):
        await _write(hass, TIMER)
    assert answering_gateway.requests_to("GET", PARAMETERS_PATH) == []


async def _write(hass: HomeAssistant, configuration: dict[str, object]) -> None:
    await hass.services.async_call(
        DOMAIN,
        "set_device_configuration",
        {"device_id": DEVICE_ID, "configuration": configuration},
        blocking=True,
    )
