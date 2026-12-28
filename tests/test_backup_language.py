"""The backup page speaks German and English."""

from __future__ import annotations

import ast
import json
import re
from itertools import chain
from pathlib import Path
from string import Formatter
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
from homeassistant.core import HomeAssistant

from custom_components.opus_greennet.config_backup.api import (
    PREFIX,
    async_register_api,
)
from custom_components.opus_greennet.config_backup.german import GERMAN
from custom_components.opus_greennet.config_backup.manager import BackupManager
from custom_components.opus_greennet.config_backup.saved_device import (
    PARAMETER_NAMES,
    VALUE_NAMES,
)
from custom_components.opus_greennet.config_backup.texts import (
    LANGUAGE,
    set_language,
    tr,
)
from tests.fake_gateway import FakeGateway
from tests.test_config_backup import (
    DEVICE,
    PASSWORD,
    _finish,
    _gateway_backup,
    _learned_again,
)

FOLDER = (
    Path(__file__).resolve().parents[1]
    / "custom_components/opus_greennet/config_backup"
)
PANEL = (FOLDER / "frontend/opus-backup-panel.js").read_text(encoding="utf-8")
NOT_ENCRYPTED = "This is not an encrypted gateway backup."
GERMAN_LETTERS = re.compile("[äöüßÄÖÜ„]")


def _fields(text: str) -> set[str]:
    return {name for _, name, _, _ in Formatter().parse(text) if name}


def _python_texts() -> set[str]:
    """Return every literal passed to ``tr``."""
    found = set()
    for path in FOLDER.glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "tr"
                and isinstance(node.args[0], ast.Constant)
            ):
                text = node.args[0].value
                assert {k.arg for k in node.keywords} == _fields(text), text
                found.add(text)
    return found


def _panel_parts() -> tuple[dict[str, str], str]:
    """Return the German table of the page and the code around it."""
    start = PANEL.index("const GERMAN = {")
    end = PANEL.index("\n};\n", start)
    table = PANEL[start + len("const GERMAN = ") : end].rstrip(",") + "}"
    return json.loads(table), PANEL[:start] + PANEL[end:]


@pytest.mark.parametrize(
    ("language", "expected"),
    [
        ("de", "de"),
        ("de-CH", "de"),
        ("DE_at", "de"),
        ("en-GB", "en"),
        ("fr", "en"),
        ("den", "en"),
        ("", "en"),
        (None, "en"),
    ],
)
def test_german_or_english(
    language: str | None, expected: str, german_backup_texts: None
) -> None:
    """German for German users, English for everyone else."""
    set_language(language)
    assert LANGUAGE.get() == expected


def test_values_are_not_read_as_placeholders() -> None:
    """A name from a backup may contain braces."""
    assert tr("Repeater: {state}", state="{x.__class__}") == "Repeater: {x.__class__}"


def test_every_message_has_both_languages() -> None:
    """No text is missing, left over or has other placeholders."""
    names = {*PARAMETER_NAMES.values(), *chain(*map(dict.values, VALUE_NAMES.values()))}
    assert _python_texts() | names == set(GERMAN)
    for english, german in GERMAN.items():
        assert _fields(english) == _fields(german), english
        assert not GERMAN_LETTERS.search(english)
    for path in FOLDER.glob("*.py"):
        if path.name != "german.py":
            assert not GERMAN_LETTERS.search(path.read_text(encoding="utf-8")), path


def test_every_text_of_the_page_has_both_languages() -> None:
    """The table fits the code of the page."""
    table, code = _panel_parts()
    assert not GERMAN_LETTERS.search(code)
    used = set(re.findall(r'\bt\("([^"]+)"', code))
    literals = set(re.findall(r'"([^"\n]*)"', code))
    assert used <= set(table) <= literals
    for english, german in table.items():
        assert _fields(english) == _fields(german), english


async def test_each_command_answers_in_its_own_language(
    hass: HomeAssistant, tmp_path: Path
) -> None:
    """Two administrators can use the page in different languages."""
    hass.http = MagicMock()
    manager = BackupManager(hass)
    async_register_api(hass, manager)
    manager.store.folder.mkdir()
    backup_id = "gateway-20261222-080000-abcd"
    manager.store.path(backup_id).write_text("{")
    connection = MagicMock(user=SimpleNamespace(is_admin=True))

    async def call(name: str, **fields: Any) -> None:
        handler, schema = hass.data["websocket_api"][f"{PREFIX}/{name}"]
        handler(
            hass, connection, schema({"id": 1, "type": f"{PREFIX}/{name}", **fields})
        )
        await hass.async_block_till_done(wait_background_tasks=True)

    for language, error, damaged in (
        (
            "de",
            "Unbekannte Sicherung.",
            GERMAN[NOT_ENCRYPTED],
        ),
        ("en", "Unknown backup.", NOT_ENCRYPTED),
        (
            "de-AT",
            "Unbekannte Sicherung.",
            GERMAN[NOT_ENCRYPTED],
        ),
        (None, "Unknown backup.", NOT_ENCRYPTED),
    ):
        fields = {"language": language} if language else {}
        for name, message in (("../x", error), (backup_id, damaged)):
            await call("gateway_show", backup_id=name, password=PASSWORD, **fields)
            connection.send_error.assert_called_with(1, "backup_error", message)


async def test_gateway_check_and_restore_in_different_languages(
    hass: HomeAssistant, gateway: FakeGateway
) -> None:
    """What was refused is still recognised after a change of language."""
    set_language("en")
    manager, entry_id, backup_id = await _gateway_backup(hass, gateway)
    gateway.devices.append(_learned_again(gateway.eurid))
    check_id = manager.async_gateway_check(entry_id, backup_id, PASSWORD, [DEVICE])
    (plan,) = (await _finish(manager))["result"]["devices"]
    # The page shows these as a table, a link stays a line of its own.
    assert plan["title"] == "Rollo Süd" and plan["place"].startswith("Bad")
    assert plan["values"] == [
        {
            "text": f"{name}: {before} → {after}",
            "name": name,
            "before": before,
            "after": after,
        }
        for name, before, after in (
            ("Name", "Neues Gerät", "Rollo Süd"),
            ("Travel time", "12.0", "25.5"),
        )
    ]
    assert plan["changes"] == [
        "Name: Neues Gerät → Rollo Süd",
        "Travel time: 12.0 → 25.5",
        "Button/sensor FEF00001 (F6-02-01, rocker A0AI): add",
    ]

    async def refuse(method: str, path: str, body: Any) -> None:
        if method == "PUT" and path.endswith("/linkTables"):
            gateway.status[path] = 400
        else:
            gateway.status.pop(f"/devices/{DEVICE}/linkTables", None)

    gateway.on_request = refuse
    set_language("de")
    manager.async_gateway_restore(check_id)
    (result,) = (await _finish(manager))["result"]["devices"]
    assert f"Not accepted: {plan['changes'][2]}" in result["errors"]
    assert result["changes"] == plan["changes"][:2]
