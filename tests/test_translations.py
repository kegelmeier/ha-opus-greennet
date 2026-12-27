"""Translation and service-description consistency.

Hassfest validates the schema of ``strings.json``. These tests add the
project-specific consistency checks that hassfest does not perform for a
custom integration: the shipped translations match the source strings, and
every translation key raised or rendered by the code exists.
"""

from __future__ import annotations

import ast
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import yaml
from homeassistant.config_entries import ConfigEntryState

from custom_components.opus_greennet import (
    binary_sensor,
    button,
    climate,
    config_flow,
    cover,
    event,
    light,
    lock,
    number,
    select,
    sensor,
    switch,
)
from custom_components.opus_greennet.const import EEP_MAPPINGS
from custom_components.opus_greennet.enocean_device import EnOceanDevice

INTEGRATION = Path(__file__).resolve().parents[1] / "custom_components/opus_greennet"
STRINGS = json.loads((INTEGRATION / "strings.json").read_text(encoding="utf-8"))
TRANSLATIONS = {
    path.stem: json.loads(path.read_text(encoding="utf-8"))
    for path in (INTEGRATION / "translations").glob("*.json")
}
PLATFORMS = {
    "binary_sensor": binary_sensor,
    "button": button,
    "climate": climate,
    "cover": cover,
    "event": event,
    "light": light,
    "lock": lock,
    "number": number,
    "select": select,
    "sensor": sensor,
    "switch": switch,
}


def _key_paths(value: object, prefix: tuple[str, ...] = ()) -> set[tuple[str, ...]]:
    if not isinstance(value, dict):
        return {prefix}
    paths: set[tuple[str, ...]] = set()
    for key, item in value.items():
        paths |= _key_paths(item, (*prefix, key))
    return paths


def _string_arguments(function_names: set[str], keyword: str) -> set[str]:
    """Collect literal keys passed positionally or as ``keyword=`` in the code."""
    keys: set[str] = set()
    for module in INTEGRATION.glob("*.py"):
        tree = ast.parse(module.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            name = getattr(node.func, "id", getattr(node.func, "attr", None))
            for kw in node.keywords:
                if kw.arg == keyword and isinstance(kw.value, ast.Constant):
                    if isinstance(kw.value.value, str):
                        keys.add(kw.value.value)
            if name in function_names and node.args:
                first = node.args[0]
                if isinstance(first, ast.Constant) and isinstance(first.value, str):
                    keys.add(first.value)
    return keys


def test_english_translation_equals_source_strings() -> None:
    assert TRANSLATIONS["en"] == STRINGS


@pytest.mark.parametrize("language", sorted(TRANSLATIONS))
def test_every_translation_has_the_source_key_structure(language: str) -> None:
    assert _key_paths(TRANSLATIONS[language]) == _key_paths(STRINGS)


@pytest.mark.parametrize("language", sorted(TRANSLATIONS))
def test_placeholders_are_kept_in_every_translation(language: str) -> None:
    def leaves(value: object, prefix: tuple[str, ...] = ()):
        if isinstance(value, dict):
            for key, item in value.items():
                yield from leaves(item, (*prefix, key))
        else:
            yield prefix, value

    source = dict(leaves(STRINGS))
    for path, text in leaves(TRANSLATIONS[language]):
        placeholders = {part.split("}")[0] for part in str(source[path]).split("{")[1:]}
        for placeholder in placeholders:
            assert f"{{{placeholder}}}" in text, (language, path, placeholder)


def test_raised_exception_keys_are_translated() -> None:
    used = _string_arguments(
        {"request_error", "async_cancel_pending"}, "translation_key"
    )
    # Entity translation keys are also passed as translation_key=; restrict to
    # keys that are not entity names.
    entity_keys = {key for platform in STRINGS["entity"].values() for key in platform}
    exception_keys = used - entity_keys
    assert exception_keys
    assert exception_keys <= set(STRINGS["exceptions"]), exception_keys - set(
        STRINGS["exceptions"]
    )


def _placeholders(message: str) -> set[str]:
    return {part.split("}")[0] for part in message.split("{")[1:]}


def test_raised_exceptions_supply_every_message_placeholder() -> None:
    """A raise site must pass each ``{placeholder}`` its translation uses.

    A missing placeholder would not fail in Python; Home Assistant would show
    the message with the literal braces instead.
    """
    messages = {
        key: _placeholders(text["message"])
        for key, text in STRINGS["exceptions"].items()
    }
    helper_supplies = {"device_id", "reason"}  # coordinator.request_error()
    checked: set[str] = set()
    for module in INTEGRATION.glob("*.py"):
        for node in ast.walk(ast.parse(module.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.Call):
                continue
            keywords = {kw.arg: kw.value for kw in node.keywords}
            name = getattr(node.func, "id", getattr(node.func, "attr", None))
            if name == "request_error" and node.args:
                first = node.args[0]
                if isinstance(first, ast.Constant) and first.value in messages:
                    assert messages[first.value] <= helper_supplies, first.value
                    checked.add(first.value)
                continue
            key = keywords.get("translation_key")
            if not (isinstance(key, ast.Constant) and key.value in messages):
                continue
            placeholders = keywords.get("translation_placeholders")
            supplied = (
                {k.value for k in placeholders.keys if isinstance(k, ast.Constant)}
                if isinstance(placeholders, ast.Dict)
                else set()
            )
            assert messages[key.value] <= supplied, (module.name, key.value)
            checked.add(key.value)
    # The test must reach the messages that actually use placeholders.
    assert {"device_not_found", "invalid_configuration"} <= checked


def _flow_keys(nodes: list[ast.AST]) -> tuple[set[str], set[str]]:
    """Collect literal form errors and abort reasons below some AST nodes."""
    errors: set[str] = set()
    aborts: set[str] = set()
    for node in (child for root in nodes for child in ast.walk(root)):
        if (
            isinstance(node, ast.Assign)
            and isinstance(node.targets[0], ast.Subscript)
            and isinstance(node.value, ast.Constant)
        ):
            errors.add(node.value.value)
        if isinstance(node, ast.Call):
            for kw in node.keywords:
                if kw.arg == "reason" and isinstance(kw.value, ast.Constant):
                    aborts.add(kw.value.value)
    return errors, aborts


def test_config_flow_errors_and_aborts_are_translated() -> None:
    tree = ast.parse((INTEGRATION / "config_flow.py").read_text(encoding="utf-8"))
    # The subentry flow (adding a device) has its own strings, checked below.
    subentry = [
        node
        for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == "AddDeviceSubentryFlow"
    ]
    errors, aborts = _flow_keys([node for node in tree.body if node not in subentry])
    # _abort_if_unique_id_configured() and async_update_reload_and_abort()
    # use the standard reasons.
    aborts |= {"already_configured", "reauth_successful", "reconfigure_successful"}
    assert errors == set(STRINGS["config"]["error"])
    assert aborts == set(STRINGS["config"]["abort"])

    def _steps(class_name: str) -> set[str]:
        (flow,) = (
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.ClassDef) and node.name == class_name
        )
        return {
            node.name.removeprefix("async_step_")
            for node in ast.walk(flow)
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name.startswith("async_step_")
            # These steps only route to a step with a form.
            and node.name not in {"async_step_reauth", "async_step_zeroconf"}
        }

    steps = _steps("OpusGreenNetConfigFlow")
    assert steps == set(STRINGS["config"]["step"])
    # The options flow has its own strings.
    assert _steps("OpusGreenNetOptionsFlow") == set(STRINGS["options"]["step"])
    for texts in STRINGS["options"]["step"].values():
        assert set(texts["data"]) == set(texts["data_description"])
    for step in steps:
        texts = STRINGS["config"]["step"][step]
        # A step without input fields (the certificate confirmation) has no
        # ``data`` block at all.
        assert set(texts.get("data", {})) == set(texts.get("data_description", {})), (
            step
        )

    sub_errors, sub_aborts = _flow_keys(subentry)
    sub_errors |= {error for _, error in config_flow._ADD_DEVICE_ERRORS.values()}
    device = STRINGS["config_subentries"]["device"]
    assert sub_errors == set(device["error"])
    assert sub_aborts == set(device["abort"])
    assert set(device["step"]) == {"user"}


def test_services_yaml_matches_service_strings() -> None:
    services = yaml.safe_load((INTEGRATION / "services.yaml").read_text())
    assert set(services) == set(STRINGS["services"])
    for service, definition in services.items():
        assert set(definition["fields"]) == set(
            STRINGS["services"][service]["fields"]
        ), service


async def test_every_created_entity_has_a_translated_name(hass) -> None:
    """Instantiate entities for every supported EEP and check their keys."""
    devices = {
        f"D{index:07d}": EnOceanDevice(
            device_id=f"D{index:07d}", friendly_id="Device", eeps=[{"eep": eep}]
        )
        for index, eep in enumerate(EEP_MAPPINGS)
    }
    coordinator = MagicMock()
    coordinator.devices = devices
    coordinator.eag_id = "AABB0011"
    coordinator.available = True
    entry = SimpleNamespace(
        entry_id="entry-id",
        data={"eag_id": "AABB0011"},
        state=ConfigEntryState.LOADED,
        runtime_data=SimpleNamespace(
            coordinator=coordinator, gateway_device_id="gateway"
        ),
        async_on_unload=MagicMock(),
    )
    seen: dict[str, set[str | None]] = {}
    for platform, module in PLATFORMS.items():
        added: list = []
        with (
            patch.object(
                module, "migrate_legacy_entity_suffix", MagicMock(), create=True
            ),
            patch.object(
                module, "migrate_legacy_multichannel_entity", MagicMock(), create=True
            ),
        ):
            await module.async_setup_entry(
                hass, entry, lambda entities, *_a, **_k: added.extend(entities)
            )
        await hass.async_block_till_done()
        assert added, platform
        seen[platform] = {entity.translation_key for entity in added}
        for entity in added:
            assert entity.has_entity_name is True, entity
            assert entity.should_poll is False, entity
            key = entity.translation_key
            if key is None:
                # Single-channel actuators use the device name as entity name.
                assert platform in {"light", "switch", "cover", "climate", "event"}
                continue
            assert key in STRINGS["entity"][platform], (platform, key)
    # The test must actually reach the translated names it guards.
    assert {"signal_strength", "battery_level"} <= seen["sensor"]
    assert "water_leak" in seen["binary_sensor"]
