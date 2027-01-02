"""A coordinator double for diagnostics tests that need no gateway."""

from __future__ import annotations

from collections.abc import Callable
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock


def diagnostics_coordinator(**fields: Any) -> SimpleNamespace:
    """Return a plain coordinator double with every field the download reads.

    A plain namespace, not a MagicMock: the report must stay JSON
    serializable. ``fields`` replace the empty defaults.
    """
    defaults: dict[str, Any] = {
        "eag_id": "AABB0011",
        "available": True,
        "devices": {},
        "gateway_info": {},
        "gateway_uptime": None,
        "gateway_info_read_at": None,
        "first_device_list_seconds": None,
        "last_vertical_movement_times": {},
        "last_cover_runs": {},
        "stream_diagnostics": dict,
        "radio_journal": list,
        "position_origin": lambda device_id, channel_id: None,
    }
    return SimpleNamespace(**{**defaults, **fields})


def diagnostics_hass() -> MagicMock:
    """Return a Home Assistant double that runs executor jobs at once."""

    async def run(job: Callable[..., Any], *args: Any) -> Any:
        return job(*args)

    return MagicMock(async_add_executor_job=run)
