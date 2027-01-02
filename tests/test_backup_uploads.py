"""Uploaded backup files with unusual values."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers.json import json_bytes

from custom_components.opus_greennet.config_backup.manager import BackupManager
from custom_components.opus_greennet.config_backup.store import BackupStore

MINIMAL = {
    "format": "ha-integration-backup",
    "format_version": 1,
    "integration": "opus_greennet",
    "gateways": [],
    "areas": [],
    "devices": [],
    "entities": [],
}
PLAIN = json.dumps(MINIMAL).encode()


@pytest.mark.parametrize(
    "odd",
    [
        {"ha_version": "\ud800"},
        {"skipped": ["\ud800"]},
        {"gateways": [{"title": "\ud800"}]},
        {"created_at": 10**30},
        {"created_at": json.loads("[" * 2000 + "]" * 2000)},
    ],
    ids=["version", "skipped", "title", "number", "nested"],
)
def test_an_uploaded_file_cannot_keep_the_list_from_the_page(
    tmp_path: Path, odd: dict[str, Any]
) -> None:
    """Home Assistant can send the list whatever a file holds."""
    files = BackupStore(tmp_path / "backups")
    good = files.write("ha", PLAIN)
    uploaded = files.import_file(json.dumps(MINIMAL | odd).encode())
    listed = json.loads(json_bytes(files.describe_all()))
    assert {backup["id"] for backup in listed} == {good, uploaded}


def test_a_file_with_an_extreme_date_does_not_cost_the_list(tmp_path: Path) -> None:
    """A name that nothing here gives a file is left out, the others stay."""
    files = BackupStore(tmp_path / "backups")
    good = files.write("ha", PLAIN)
    (files.folder / "ha-99991231-000000-abcd-before.json").write_bytes(PLAIN)
    assert [backup["id"] for backup in files.describe_all()] == [good]


def test_many_short_ids_do_not_blow_up_a_title(tmp_path: Path) -> None:
    """What stands for one ID is not searched for the next one."""
    files = BackupStore(tmp_path / "backups")
    title = "gateway-id"
    gateways = [{"title": title, "prefix": letter} for letter in title]
    files.import_file(json.dumps(MINIMAL | {"gateways": gateways}).encode())
    (backup,) = files.describe_all()
    assert backup["gateways"] == ["<gateway-id>" * len(title)] * len(title)


async def test_a_backup_with_half_an_emoji_can_be_opened(hass: HomeAssistant) -> None:
    """The open page gets the content as something that can be sent."""
    manager = BackupManager(hass)
    odd = json.dumps(MINIMAL | {"skipped": ["\ud83d"]}).encode()
    backup_id = await manager.async_import(odd)
    shown = await manager.async_show(backup_id)
    assert json.loads(json_bytes(shown))["skipped"] == ["?"]
