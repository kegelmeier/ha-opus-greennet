"""Writing links never loses those the device or the gateway has already."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import pytest

from custom_components.opus_greennet.api import OpusConnectionError
from custom_components.opus_greennet.config_backup import gateway_restore
from custom_components.opus_greennet.config_backup.gateway_restore import DevicePlan
from tests.test_backup_failures import PRESENT, _coordinator, _saved
from tests.test_config_backup import DEVICE, LINK

OTHERS = [{**LINK, "deviceId": f"FEF0000{number}"} for number in (3, 4)]


def _tables(links: list[dict[str, Any]]) -> dict[str, Any]:
    return {"linkTables": {"inbound": links, "outbound": []}}


def _listed(links: list[dict[str, Any]]) -> dict[str, Any]:
    """Return what the gateway itself lists for the device."""
    return {"device": {**PRESENT, **_tables(links)}}


@pytest.mark.parametrize("trouble", ["once", "status"])
async def test_a_shortened_list_is_not_written_back(trouble: str) -> None:
    """The gateway replaces a list it gets, so what is left out would be lost."""
    coordinator = _coordinator()
    coordinator.available, coordinator.client = True, AsyncMock()
    read = coordinator.async_get_device_link_tables
    read.side_effect = [_tables(OTHERS[:1]), _tables(OTHERS)]
    coordinator.client.async_get.side_effect = (
        OpusConnectionError("down")
        if trouble == "status"
        else lambda _path: _listed(OTHERS)
    )
    saved = _saved(name="Saved", links={"inbound": [LINK], "outbound": []})
    plan = await gateway_restore.async_plan(coordinator, saved, PRESENT)
    # The name is written all the same.
    assert plan.writes == ("Saved", {}, None)
    assert plan.open.keys() == {"links"}
    assert plan.changes.keys() == {"name"}

    # Later the whole list arrives.
    read.side_effect = None
    read.return_value = _tables(OTHERS)
    coordinator.client.async_get.side_effect = None
    coordinator.client.async_get.return_value = _listed(OTHERS)
    plan = await gateway_restore.async_plan(coordinator, saved, PRESENT)
    assert plan.tables == {"inbound": [*OTHERS, LINK]}
    assert not plan.open and not plan.notes


async def test_what_the_gateway_lists_right_after_is_enough() -> None:
    """A link removed elsewhere may be gone from its own list a moment later."""
    stays = OTHERS[:1]
    coordinator = _coordinator(get_device_link_tables=_tables(stays))
    coordinator.client = AsyncMock()
    coordinator.client.async_get.side_effect = [_listed(OTHERS), _listed(stays)]
    saved = _saved(links={"inbound": [LINK], "outbound": []})
    plan = await gateway_restore.async_plan(coordinator, saved, PRESENT)
    assert coordinator.client.async_get.await_count == 2
    assert plan.tables == {"inbound": [*stays, LINK]}
    assert not plan.notes


async def test_links_only_the_gateway_lists_are_named_and_do_not_block() -> None:
    """A device that was reset holds less than the gateway has stored."""
    stays, gone = OTHERS
    coordinator = _coordinator(get_device_link_tables=_tables([stays]))
    coordinator.client = AsyncMock()
    coordinator.client.async_get.return_value = _listed([*OTHERS, {"odd": 1}])
    saved = _saved(links={"inbound": [LINK], "outbound": []})
    plan = await gateway_restore.async_plan(coordinator, saved, PRESENT)
    assert plan.tables == {"inbound": [stays, LINK]}
    (note,) = plan.notes
    assert gone["deviceId"] in note and stays["deviceId"] not in note
    assert await gateway_restore.async_apply(coordinator, plan, print) == []
    coordinator.async_set_device_link_tables.assert_awaited_once()


async def test_a_link_listed_after_the_check_is_not_lost() -> None:
    """Nobody was told about it, so nothing is written."""
    stays = OTHERS[:1]
    coordinator = _coordinator(get_device_link_tables=_tables(stays))
    coordinator.client = AsyncMock()
    coordinator.client.async_get.return_value = _listed(stays)
    saved = _saved(links={"inbound": [LINK], "outbound": []})
    plan = await gateway_restore.async_plan(coordinator, saved, PRESENT)
    assert plan.tables is not None
    coordinator.client.async_get.return_value = _listed(OTHERS)
    assert await gateway_restore.async_apply(coordinator, plan, print)
    coordinator.async_set_device_link_tables.assert_not_called()


@pytest.mark.parametrize(
    ("key", "stays"), [("functionRockerB", True), ("timer", False)]
)
async def test_a_link_stays_if_the_own_rocker_is_not_set_back(
    key: str, stays: bool
) -> None:
    """Without both, nothing at the wall would switch the device any more."""
    table = {"inbound": OTHERS, "outbound": []}
    coordinator = _coordinator(
        get_device_link_tables={"linkTables": table},
        set_device_configuration=OpusConnectionError("down"),
    )
    plan = DevicePlan(DEVICE, "Lamp", links=table, parameters={key: 1})
    plan.changes["inbound remove x"] = "Button/sensor x: remove"
    plan.tables = {"inbound": OTHERS[:1], "outbound": []}
    errors = await gateway_restore.async_apply(coordinator, plan, print)
    assert len(errors) == 1 + stays
    assert coordinator.async_set_device_link_tables.called is not stays
