"""Stream documents for devices that were deleted at the gateway.

The gateway reports a deleted device as a ``device`` document with
``"deleted": true`` (Gateway REST API, section 5.7). Such a document carries
no current state: the device becomes unavailable and a repair notice explains
why, while registry entries, unique IDs and entity IDs stay. Only the existing
"Delete device" removes them.
"""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from time import monotonic
from typing import Any
from unittest.mock import patch

import pytest
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir

from custom_components.opus_greennet import async_remove_config_entry_device
from custom_components.opus_greennet.const import DOMAIN, markdown_placeholders
from custom_components.opus_greennet.coordinator import (
    ISSUE_DEVICE_DELETED,
    ISSUE_DEVICE_MISSING,
    OpusGreenNetCoordinator,
)
from tests.fake_gateway import FakeGateway, device_object
from tests.ha_helpers import setup_bridge, wait_for_entity, wait_until

SWITCH = "050BF714"
OTHER = "050BF715"


def _issue_id(entry: ConfigEntry[Any], device_id: str = SWITCH) -> str:
    return f"{ISSUE_DEVICE_DELETED}_{entry.entry_id}_{device_id}"


@pytest.fixture(autouse=True)
def fast_retries():
    with patch(
        "custom_components.opus_greennet.coordinator.STREAM_BACKOFF_MAX",
        0.02,
    ):
        yield


def _switch(value: str, device_id: str = SWITCH, **fields: Any) -> dict[str, Any]:
    return device_object(
        device_id, "D2-01-01", states=[{"key": "switch", "value": value}], **fields
    )


def _document(device: dict[str, Any]) -> dict[str, Any]:
    return {"header": {"content": "device"}, "device": device}


def _coordinator(entry: ConfigEntry) -> OpusGreenNetCoordinator:
    return entry.runtime_data.coordinator


async def _setup(
    hass: HomeAssistant, gateway: FakeGateway
) -> tuple[ConfigEntry, str, str]:
    gateway.devices = [_switch("off"), _switch("off", OTHER)]
    entry = await setup_bridge(hass, gateway)
    entity_id = await wait_for_entity(hass, "switch", f"AABB0011_{SWITCH}")
    other_id = await wait_for_entity(hass, "switch", f"AABB0011_{OTHER}")
    assert hass.states.get(entity_id).state == "off"
    return entry, entity_id, other_id


async def test_deleted_device_becomes_unavailable_and_keeps_registry(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    entry, entity_id, other_id = await _setup(hass, gateway)
    entity_registry = er.async_get(hass)
    device_registry = dr.async_get(hass)
    before = entity_registry.async_get(entity_id)
    child = device_registry.async_get_device_by_identifier(
        (DOMAIN, f"AABB0011_{SWITCH}"), entry.entry_id
    )
    assert child is not None

    await gateway.push(_document(_switch("on", deleted=True)))
    await wait_until(lambda: hass.states.get(entity_id).state == "unavailable")

    # The deleted document's state ("on") was not applied.
    coordinator = _coordinator(entry)
    assert coordinator.devices[SWITCH].channels[0].is_on is False
    assert coordinator.device_deleted_on_gateway(SWITCH)
    # Registry entries, unique ID and entity ID stay.
    after = entity_registry.async_get(entity_id)
    assert after is not None
    assert after.unique_id == before.unique_id
    assert after.entity_id == before.entity_id
    assert device_registry.async_get(child.id) is not None
    # Other devices and the gateway are not affected.
    assert coordinator.available
    assert hass.states.get(other_id).state == "off"
    # A notice explains the deletion.
    issue = ir.async_get(hass).async_get_issue(DOMAIN, _issue_id(entry))
    assert issue is not None
    assert issue.translation_key == ISSUE_DEVICE_DELETED
    assert issue.translation_placeholders == markdown_placeholders(
        device_name=f"Device {SWITCH}", device_id=SWITCH
    )
    assert not issue.is_persistent
    # Every user may list the notices.
    assert "AABB0011" not in issue.issue_id


@pytest.mark.parametrize("fields", [{}, {"deleted": False}])
async def test_device_document_without_deleted_flag_applies_state(
    hass: HomeAssistant, gateway: FakeGateway, fields: dict[str, Any]
) -> None:
    entry, entity_id, _ = await _setup(hass, gateway)

    await gateway.push(_document(_switch("on", **fields)))
    await wait_until(lambda: hass.states.get(entity_id).state == "on")

    assert not _coordinator(entry).device_deleted_on_gateway(SWITCH)
    assert ir.async_get(hass).async_get_issue(DOMAIN, _issue_id(entry)) is None


async def test_recreated_device_becomes_available_again(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    entry, entity_id, _ = await _setup(hass, gateway)
    unique_id = er.async_get(hass).async_get(entity_id).unique_id
    await gateway.push(_document(_switch("off", deleted=True)))
    await wait_until(lambda: hass.states.get(entity_id).state == "unavailable")

    # The gateway creates the same device ID again.
    await gateway.push(_document(_switch("on")))
    await wait_until(lambda: hass.states.get(entity_id).state == "on")

    assert not _coordinator(entry).device_deleted_on_gateway(SWITCH)
    assert ir.async_get(hass).async_get_issue(DOMAIN, _issue_id(entry)) is None
    entry_after = er.async_get(hass).async_get(entity_id)
    assert entry_after is not None
    assert entry_after.unique_id == unique_id


async def test_older_device_list_does_not_revive_a_deleted_device(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    entry, entity_id, _ = await _setup(hass, gateway)
    coordinator = _coordinator(entry)
    requested_before = monotonic()
    await gateway.push(_document(_switch("off", deleted=True)))
    await wait_until(lambda: hass.states.get(entity_id).state == "unavailable")

    # A periodic refresh requested before the deletion arrives afterwards.
    coordinator._apply_device_list(  # noqa: SLF001
        {"devices": [_switch("on")]},
        authoritative=False,
        requested_at=requested_before,
    )
    await hass.async_block_till_done()
    assert hass.states.get(entity_id).state == "unavailable"
    assert coordinator.device_deleted_on_gateway(SWITCH)

    # A list requested after the deletion is current again.
    coordinator._apply_device_list(  # noqa: SLF001
        {"devices": [_switch("off")]},
        authoritative=False,
        requested_at=monotonic(),
    )
    await hass.async_block_till_done()
    assert hass.states.get(entity_id).state == "off"
    assert not coordinator.device_deleted_on_gateway(SWITCH)


async def test_deleted_document_for_an_unknown_device_is_ignored(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    entry, _, _ = await _setup(hass, gateway)

    await gateway.push(_document(_switch("on", "0A0A0A0A", deleted=True)))
    await hass.async_block_till_done()

    coordinator = _coordinator(entry)
    assert "0A0A0A0A" not in coordinator.devices
    assert not coordinator.device_deleted_on_gateway("0A0A0A0A")
    assert not [
        issue_id
        for domain, issue_id in ir.async_get(hass).issues
        if domain == DOMAIN and issue_id.startswith(ISSUE_DEVICE_DELETED)
    ]


async def test_delayed_unknown_lookup_does_not_revive_deleted_or_forgotten_device(
    hass: HomeAssistant, gateway: FakeGateway, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A held GET /devices/{id} must not revive a deleted or forgotten device."""
    entry, _, _ = await _setup(hass, gateway)
    coordinator = _coordinator(entry)
    new_id = "0B0B0B0B"
    original_get = coordinator.client.async_get

    for action in ("deleted", "forgotten"):
        lookup_started = asyncio.Event()
        release_lookup = asyncio.Event()

        async def held_get(path: str):
            if path == f"/devices/{new_id}":
                lookup_started.set()
                await release_lookup.wait()
                return {"device": _switch("on", new_id)}
            return await original_get(path)

        monkeypatch.setattr(coordinator.client, "async_get", held_get)
        lookup_task = asyncio.create_task(coordinator._async_lookup_device(new_id))  # noqa: SLF001
        await lookup_started.wait()

        # Stream discovers the device while the lookup is still in flight.
        await gateway.push(_document(_switch("off", new_id)))
        await wait_until(lambda: new_id in coordinator.devices)

        if action == "deleted":
            await gateway.push(_document(_switch("off", new_id, deleted=True)))
            await wait_until(lambda: coordinator.device_deleted_on_gateway(new_id))
        else:
            coordinator.async_forget_device(new_id)
            assert new_id not in coordinator.devices

        release_lookup.set()
        await lookup_task
        await hass.async_block_till_done()

        if action == "deleted":
            assert coordinator.device_deleted_on_gateway(new_id)
            coordinator.async_forget_device(new_id)
        else:
            assert new_id not in coordinator.devices


async def test_delayed_unknown_lookup_does_not_overwrite_newer_stream_state(
    hass: HomeAssistant, gateway: FakeGateway, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If the stream already discovered the device, an older lookup is discarded."""
    entry, _, _ = await _setup(hass, gateway)
    coordinator = _coordinator(entry)
    new_id = "0C0C0C0C"
    lookup_started = asyncio.Event()
    release_lookup = asyncio.Event()
    original_get = coordinator.client.async_get

    async def held_get(path: str):
        if path == f"/devices/{new_id}":
            lookup_started.set()
            await release_lookup.wait()
            return {"device": _switch("off", new_id)}
        return await original_get(path)

    monkeypatch.setattr(coordinator.client, "async_get", held_get)
    lookup_task = asyncio.create_task(coordinator._async_lookup_device(new_id))  # noqa: SLF001
    await lookup_started.wait()

    await gateway.push(_document(_switch("on", new_id)))
    await wait_until(lambda: new_id in coordinator.devices)
    assert coordinator.devices[new_id].channels[0].is_on is True

    release_lookup.set()
    await lookup_task
    await hass.async_block_till_done()
    assert coordinator.devices[new_id].channels[0].is_on is True


async def test_forget_and_unload_clear_the_notice(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    entry, entity_id, other_id = await _setup(hass, gateway)
    other_issue = _issue_id(entry, OTHER)
    await gateway.push(_document(_switch("off", deleted=True)))
    await gateway.push(_document(_switch("off", OTHER, deleted=True)))
    await wait_until(lambda: hass.states.get(other_id).state == "unavailable")
    issues = ir.async_get(hass)
    assert issues.async_get_issue(DOMAIN, _issue_id(entry)) is not None

    # "Delete device" forgets the child and its notice.
    _coordinator(entry).async_forget_device(SWITCH)
    assert issues.async_get_issue(DOMAIN, _issue_id(entry)) is None
    assert issues.async_get_issue(DOMAIN, other_issue) is not None

    assert await hass.config_entries.async_unload(entry.entry_id)
    assert issues.async_get_issue(DOMAIN, other_issue) is None


async def test_registered_device_missing_at_start_gets_a_notice(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    """A device deleted while Home Assistant was off is explained, not removed."""
    entry, _, other_id = await _setup(hass, gateway)
    device_registry = dr.async_get(hass)
    child = device_registry.async_get_device_by_identifier(
        (DOMAIN, f"AABB0011_{SWITCH}"), entry.entry_id
    )
    assert child is not None

    gateway.devices = [_switch("off", OTHER)]
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()

    issues = ir.async_get(hass)
    issue = issues.async_get_issue(DOMAIN, _issue_id(entry))
    assert issue is not None
    assert issue.translation_key == ISSUE_DEVICE_MISSING
    assert issue.translation_placeholders == markdown_placeholders(
        device_name=f"Device {SWITCH}", device_id=SWITCH
    )
    assert not issue.is_fixable
    assert not issue.is_persistent
    # Nothing is removed, and listed devices get no notice.
    assert device_registry.async_get(child.id) is not None
    assert issues.async_get_issue(DOMAIN, _issue_id(entry, OTHER)) is None
    assert hass.states.get(other_id).state == "off"

    # The gateway lists the device again: the notice disappears.
    await gateway.push(_document(_switch("on")))
    await wait_until(lambda: issues.async_get_issue(DOMAIN, _issue_id(entry)) is None)
    assert not _coordinator(entry).device_deleted_on_gateway(SWITCH)


async def test_missing_device_can_be_deleted_in_home_assistant(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    """Deleting the missing device clears its notice and offers nothing else."""
    entry, _, _ = await _setup(hass, gateway)
    device_registry = dr.async_get(hass)
    child = device_registry.async_get_device_by_identifier(
        (DOMAIN, f"AABB0011_{SWITCH}"), entry.entry_id
    )
    assert child is not None
    gateway.devices = [_switch("off", OTHER)]
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    issues = ir.async_get(hass)
    assert issues.async_get_issue(DOMAIN, _issue_id(entry)) is not None

    assert await async_remove_config_entry_device(hass, entry, child)

    assert issues.async_get_issue(DOMAIN, _issue_id(entry)) is None
    assert not [issue_id for (domain, issue_id) in issues.issues if domain == DOMAIN]


async def test_a_name_is_no_markdown_in_the_notice(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    """A name from the gateway adds no link or picture to a description."""
    entry = await setup_bridge(hass, gateway)
    name = "[Open](https://example.org) ![x](https://example.org/x.png)"
    entry.runtime_data.coordinator.async_flag_missing_device("0011EEEE", name)
    [issue] = ir.async_get(hass).issues.values()
    placeholders = issue.translation_placeholders
    assert placeholders is not None
    # Titles are plain text and keep the name.
    assert placeholders["device_name"] == name
    assert placeholders["device_name_markdown"].startswith(r"\[Open\]\(https\:")


def test_descriptions_take_only_escaped_names() -> None:
    folder = Path(__file__).resolve().parents[1] / "custom_components/opus_greennet"
    for file in ("strings.json", "translations/en.json", "translations/de.json"):
        issues = json.loads((folder / file).read_text(encoding="utf-8"))["issues"]
        for key in (
            "device_deleted_on_gateway",
            "device_missing_on_gateway",
            "new_device",
            "remove_device",
        ):
            steps = issues[key].get("fix_flow", {}).get("step", {}).values()
            for text in (
                issues[key].get("description", ""),
                *(step["description"] for step in steps),
            ):
                assert not re.search(r"\{(device_name|name|device_id)\}", text), file
