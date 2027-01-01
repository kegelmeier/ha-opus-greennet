"""Backup files: names, reading and writing, and encryption with a password.

The files live in ``<config>/opus_greennet_backups``. That folder belongs to no
config entry and is not replaced by an update of the integration, so backups
survive deleting the gateway, and they are part of a full Home Assistant backup.
"""

from __future__ import annotations

import json
import logging
import os
import re
import secrets
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from contextlib import suppress
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Literal

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt
from homeassistant.util import dt as dt_util

from ..coordinator import gateway_mask
from ..wire import sendable
from . import gateway_engine, ha_engine, undo_home
from .gateway_engine import as_object
from .saved_device import MAX_LINKS, SIDES
from .texts import LANGUAGE, tr

_LOGGER = logging.getLogger(__name__)

type BackupKind = Literal["ha", "gateway"]
type Seal = Callable[[bytes], bytes]

FOLDER = "opus_greennet_backups"
SUFFIX: dict[BackupKind, str] = {"ha": ".json", "gateway": ".ogwp"}
# An uploaded file whose name does not tell when it was made ends in "-upload".
UPLOADED = "-upload"
# The list cannot look into the file, so its name tells that it is incomplete.
PARTIAL = "-partial"
# Made by the page itself, right before it wrote something. Tidying up has to keep
# such a backup for so many days, see ``keep_until``.
SAFETY = "-before"
SAFETY_DAYS = 30
# The same goes for the firmware the gateway had.
FIRMWARE = r"-v(\d{1,4}(?:\.\d{1,4}){1,3})"
ID_RE = re.compile(
    rf"(ha|gateway)-\d{{8}}-\d{{6}}-[0-9a-f]{{4}}(?:{FIRMWARE})?"
    rf"(?:{PARTIAL})?(?:{SAFETY})?(?:{UPLOADED})?",
    re.ASCII,
)
NAME_RE = re.compile(
    rf"gateway-(\d{{8}}-\d{{6}})-[0-9a-f]{{4}}(?![0-9a-f]|[-.\w]*{UPLOADED})",
    re.ASCII,
)
FIRMWARE_NAME_RE = re.compile(
    rf"gateway-[\d-]+-[0-9a-f]{{4}}{FIRMWARE}(?![\d.]*\d)", re.ASCII
)
PARTIAL_NAME_RE = re.compile(
    rf"gateway-[\d-]+-[0-9a-f]{{4}}(?:{FIRMWARE})?{PARTIAL}", re.ASCII
)
SAFETY_NAME_RE = re.compile(
    rf"gateway-[\d-]+-[0-9a-f]{{4}}(?:{FIRMWARE})?(?:{PARTIAL})?{SAFETY}"
    rf"(?:{UPLOADED})?(?![-\w])",
    re.ASCII,
)
STAMP = "%Y%m%d-%H%M%S"
KNOWN_YEARS = range(1970, 9999)
MAX_FILE_BYTES = 64 * 1024 * 1024
# What one file may hold, far more than any installation has. Each value takes many
# times its place in the file as memory, and the whole file is read into it.
MAX_VALUES = 3_000_000
MAX_ITEMS = 50_000
MAX_GATEWAYS = 200
MAX_DEVICES = 5_000
MAX_NAME = 10_000
# An unfinished file this old belongs to no running backup or upload any more.
PART = ".part"
PART_SECONDS = 3600

# Encrypted file: magic, salt, nonce, AES-256-GCM ciphertext with its tag. The
# key comes from the password with scrypt (64 MiB, OWASP's N=2^16, r=8, p=2).
MAGIC = b"OGWB-PASSWORD-1\n"
SALT_BYTES = 16
NONCE_BYTES = 12
TAG_BYTES = 16
MIN_PASSWORD_LENGTH = 12


# What the engine reads without asking, per list of a Home Assistant backup.
REQUIRED_FIELDS: dict[str, dict[str, type]] = {
    "gateways": {"title": str},
    "floors": {"floor_id": str, "name": str},
    "areas": {"area_id": str, "name": str},
    "labels": {"label_id": str, "name": str},
    "devices": {"id": str, "keys": list},
    "entities": {"entity_id": str},
    "entry_helpers": {
        "domain": str,
        "title": str,
        "entity_ids": list,
        "options": dict,
    },
    "storage_helpers": {"entity_id": str, "domain": str, "item": dict},
    "configs": {"entity_id": str, "kind": str, "key": str, "config": dict},
    "blueprints": {"domain": str, "path": str},
    "dashboards": {"config": dict},
}
# Names that are shown again and again, beside the required texts.
NAMES = ("name", "name_by_user", "original_name", "prefix", "title")
REQUIRED_LISTS = ("gateways", "areas", "devices", "entities")


class BackupFileError(Exception):
    """A backup file cannot be used; the text is meant for the user."""


def _key(password: str, salt: bytes) -> bytes:
    return Scrypt(salt=salt, length=32, n=2**16, r=8, p=2).derive(password.encode())


def encrypt(data: bytes, password: str) -> bytes:
    """Encrypt with a password; the header is authenticated as well."""
    if len(password) < MIN_PASSWORD_LENGTH:
        raise BackupFileError(
            tr(
                "The password needs at least {min_password_length} characters.",
                min_password_length=MIN_PASSWORD_LENGTH,
            )
        )
    return sealer(password)(data)


def sealer(password: str) -> Seal:
    """Return what encrypts with a password, without keeping the password.

    For what is saved later than the password was entered. The key only opens what
    was encrypted with this very sealer, not the backup the password came with.
    """
    header = MAGIC + secrets.token_bytes(SALT_BYTES)
    cipher = AESGCM(_key(password, header[len(MAGIC) :]))

    def seal(data: bytes) -> bytes:
        nonce = secrets.token_bytes(NONCE_BYTES)
        return header + nonce + cipher.encrypt(nonce, data, header)

    return seal


def _is_encrypted(data: bytes) -> bool:
    return data.startswith(MAGIC) and len(data) >= (
        len(MAGIC) + SALT_BYTES + NONCE_BYTES + TAG_BYTES
    )


def decrypt(data: bytes, password: str) -> bytes:
    """Decrypt; a wrong password and a changed file look the same."""
    header_end = len(MAGIC) + SALT_BYTES
    body = header_end + NONCE_BYTES
    if not _is_encrypted(data):
        raise BackupFileError(tr("This is not an encrypted gateway backup."))
    header, nonce = data[:header_end], data[header_end:body]
    key = _key(password, header[len(MAGIC) :])
    try:
        return AESGCM(key).decrypt(nonce, data[body:], header)
    except InvalidTag as err:
        raise BackupFileError(tr("Wrong password, or the file is damaged.")) from err


def _check_size(data: bytes) -> None:
    """Refuse a file with more values than any backup has, before it is decoded.

    Each value in a list or an object needs one of these signs. Those in texts count
    as well, which only makes the limit a little lower.
    """
    if sum(map(data.count, (b",", b"[", b"{"))) > MAX_VALUES:
        raise BackupFileError(tr("The backup holds more values than can be read."))


def _check_list(name: str, items: list[Any], most: int = MAX_ITEMS) -> None:
    if len(items) > most:
        raise BackupFileError(
            tr(
                "The backup holds more than {count} entries of one kind ({key}).",
                count=most,
                key=name,
            )
        )


def _check_names(items: list[dict[str, Any]], names: Iterable[str]) -> None:
    names = tuple(names)
    for item in items:
        for name in names:
            if isinstance(text := item.get(name), str) and len(text) > MAX_NAME:
                raise BackupFileError(
                    tr("The backup holds a name that is too long ({key}).", key=name)
                )


def parse_ha_backup(data: bytes) -> dict[str, Any]:
    """Decode a Home Assistant backup and check what the engine relies on."""
    _check_size(data)
    try:
        backup = json.loads(data)
    except (ValueError, RecursionError) as err:
        raise BackupFileError(tr("The file is not valid JSON.")) from err
    if not isinstance(backup, dict) or backup.get("format") != ha_engine.FORMAT_NAME:
        raise BackupFileError(tr("The file is not an OPUS backup."))
    version = backup.get("format_version")
    if not isinstance(version, int) or version > ha_engine.FORMAT_VERSION:
        raise BackupFileError(tr("The backup comes from a newer version."))
    if backup.get("integration") != ha_engine.DEFAULT_INTEGRATION:
        raise BackupFileError(tr("The backup belongs to another integration."))
    for key, fields in REQUIRED_FIELDS.items():
        if key not in backup and key not in REQUIRED_LISTS:
            continue
        if not _is_list_of(backup.get(key), fields):
            raise BackupFileError(tr("The backup is incomplete ({key}).", key=key))
        most = MAX_GATEWAYS if key == "gateways" else MAX_ITEMS
        _check_list(key, backup[key], most)
        texts = (name for name, kind in fields.items() if kind is str)
        _check_names(backup[key], dict.fromkeys((*texts, *NAMES)))
    categories = backup.get("categories", {})
    if not isinstance(categories, dict) or not all(
        _is_list_of(items, {"category_id": str, "name": str})
        for items in categories.values()
    ):
        raise BackupFileError(tr("The backup is damaged (categories)."))
    for key in ("skipped", "warnings", "present_helpers", "unread"):
        value = backup.get(key, [])
        if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
            raise BackupFileError(tr("The backup is incomplete ({key}).", key=key))
        _check_list(key, value)
    if any(c["kind"] not in ha_engine.CONFIG_KINDS for c in backup.get("configs", [])):
        raise BackupFileError(tr("The backup is damaged (configs)."))
    if not all(_valid_blueprint(b) for b in backup.get("blueprints", [])):
        raise BackupFileError(tr("The backup is damaged (blueprints)."))
    if any(
        not ha_engine.valid_storage_helper(h)
        or not isinstance(h["item"].get("id"), str)
        for h in backup.get("storage_helpers", [])
    ):
        raise BackupFileError(tr("The backup is damaged (storage_helpers)."))
    return backup


def _valid_blueprint(record: dict[str, Any]) -> bool:
    return ha_engine.valid_blueprint_path(record["domain"], record["path"]) and all(
        isinstance(record.get(key), (str, type(None)))
        for key in ("content", "source_url")
    )


def _is_list_of(value: Any, fields: dict[str, type]) -> bool:
    """Whether ``value`` is a list of objects that all have ``fields``."""
    return isinstance(value, list) and all(
        isinstance(item, dict)
        and all(isinstance(item.get(name), kind) for name, kind in fields.items())
        for item in value
    )


def _link_lists(backup: dict[str, Any]) -> Iterator[Any]:
    """Yield each list of links of a gateway backup."""
    written = as_object(as_object(backup.get("undo")).get("devices"))
    for device in (
        *backup["devices"],
        *(
            as_object(as_object(read).get("linkTables"))
            for read in as_object(backup.get("radio_reads")).values()
        ),
    ):
        tables = as_object(device.get("linkTables"))
        yield from (tables.get(side) for side in SIDES)
    for device in written.values():
        for lists in as_object(as_object(device).get("links")).values():
            yield from as_object(lists).values()


def parse_gateway_backup(data: bytes, password: str) -> dict[str, Any]:
    """Decrypt and decode a gateway backup."""
    plain = decrypt(data, password)
    _check_size(plain)
    try:
        backup = gateway_engine.decode_backup(plain)
    except (gateway_engine.GatewayError, ValueError, RecursionError) as err:
        raise BackupFileError(tr("The content is not a gateway backup.")) from err
    if not _is_list_of(backup.get("devices"), {}) or not _is_list_of(
        backup.get("errors", []), {}
    ):
        raise BackupFileError(tr("The gateway backup is damaged."))
    _check_list("devices", backup["devices"], MAX_DEVICES)
    _check_list("errors", backup.get("errors", []))
    _check_names(backup["devices"], ("friendlyId", "location"))
    if any(
        isinstance(links, list) and len(links) > MAX_LINKS
        for links in _link_lists(backup)
    ):
        raise BackupFileError(
            tr(
                "The backup holds more than {count} links for one device. No device "
                "can have that many.",
                count=MAX_LINKS,
            )
        )
    return backup


def firmware_mark(firmware: str | None) -> str:
    """Return the part of a file name that tells the firmware."""
    return f"-v{firmware}" if firmware else ""


def _made(backup_id: str) -> datetime:
    """Return the local time in a backup ID."""
    return datetime.strptime("-".join(backup_id.split("-")[1:3]), STAMP)


def keep_until(backup_id: str) -> datetime | None:
    """Return until when (local time) only the user may delete a backup.

    None if it was not made right before writing: then there is no such time.
    """
    if SAFETY not in backup_id:
        return None
    return _made(backup_id) + timedelta(days=SAFETY_DAYS)


class BackupStore:
    """Synchronous access to the backup folder; call it in the executor."""

    def __init__(self, folder: Path) -> None:
        """Use ``folder``; it is created with the first backup."""
        self.folder = folder
        self._described: dict[tuple[str, int, int, str], dict[str, Any]] = {}
        # Held while the files are read for the list.
        self._describing = threading.Lock()

    def path(self, backup_id: str) -> Path:
        """Return the file of a backup ID; anything else than an ID is refused."""
        if (match := ID_RE.fullmatch(backup_id)) is None:
            raise BackupFileError(tr("Unknown backup."))
        kind: BackupKind = "ha" if match[1] == "ha" else "gateway"
        return self.folder / f"{backup_id}{SUFFIX[kind]}"

    def read(self, backup_id: str) -> bytes:
        """Return the content of one backup."""
        path = self.path(backup_id)
        try:
            if path.is_symlink() or path.stat().st_size > MAX_FILE_BYTES:
                raise BackupFileError(tr("The backup cannot be read."))
            return path.read_bytes()
        except FileNotFoundError as err:
            raise BackupFileError(tr("The backup no longer exists.")) from err

    def write(
        self,
        kind: BackupKind,
        data: bytes,
        made: datetime | None = None,
        mark: str = "",
    ) -> str:
        """Store a new backup completely or not at all; owner access only."""
        if len(data) > MAX_FILE_BYTES:
            # It could not be opened again.
            raise BackupFileError(tr("The backup is too large to be stored."))
        self.folder.mkdir(mode=0o700, exist_ok=True)
        self._remove_unfinished()
        stamp = (made or dt_util.now()).strftime(STAMP)
        while True:
            backup_id = f"{kind}-{stamp}-{secrets.token_hex(2)}{mark}"
            target = self.path(backup_id)
            if not target.exists():
                break
        self._put(target, data)
        return backup_id

    def replace(self, backup_id: str, data: bytes) -> None:
        """Give an existing backup another content, completely or not at all."""
        target = self.path(backup_id)
        if not target.exists():
            raise BackupFileError(tr("The backup no longer exists."))
        # Left behind by a power cut. Nothing else writes this backup: it is there
        # already, and only one job runs at a time.
        target.with_suffix(PART).unlink(missing_ok=True)
        self._put(target, data)

    @staticmethod
    def _put(target: Path, data: bytes) -> None:
        part = target.with_suffix(PART)
        fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            part.replace(target)
        except BaseException:
            part.unlink(missing_ok=True)
            raise

    def _remove_unfinished(self) -> None:
        """Remove what a power cut in the middle of writing has left behind."""
        for path in self.folder.glob(f"*{PART}"):
            if ID_RE.fullmatch(path.stem) and not path.is_symlink():
                with suppress(OSError):
                    if time.time() - path.stat().st_mtime > PART_SECONDS:
                        path.unlink()

    def import_file(self, data: bytes, name: str = "") -> str:
        """Store an uploaded backup after checking what it is.

        It keeps the time it was made: a Home Assistant backup holds it, the
        name of a gateway backup tells it. Without one it is marked as uploaded,
        so that an old backup does not pass for a new one.
        """
        kind: BackupKind = "gateway" if _is_encrypted(data) else "ha"
        if kind == "ha" and data.startswith(MAGIC):
            raise BackupFileError(tr("This is not an encrypted gateway backup."))
        found = FIRMWARE_NAME_RE.search(name) if kind == "gateway" else None
        mark = firmware_mark(found[1] if found else None)
        mark += PARTIAL if PARTIAL_NAME_RE.search(name) else ""
        if kind == "gateway" and SAFETY_NAME_RE.search(name):
            mark += SAFETY
        made: datetime | None = None
        if kind == "ha":
            backup = parse_ha_backup(data)
            mark += SAFETY if undo_home.KEY in backup else ""
            created_at = str(backup.get("created_at"))
            with suppress(ValueError):
                made = dt_util.parse_datetime(created_at)
        elif (match := NAME_RE.search(name)) is not None:
            with suppress(ValueError):
                made = datetime.strptime(match[1], STAMP)
        # The first and the last years cannot be converted to another time zone.
        if made is not None and made.year in KNOWN_YEARS:
            made = dt_util.as_local(made)
        else:
            made = None
        # One from before writing is always marked: an undo does more than a
        # restore, so the page says that this one did not come from here.
        if made is None or made > dt_util.now() or SAFETY in mark:
            return self.write(kind, data, mark=mark + UPLOADED)
        return self.write(kind, data, made, mark=mark)

    def delete(self, backup_id: str) -> None:
        """Delete one backup."""
        try:
            self.path(backup_id).unlink()
        except FileNotFoundError as err:
            raise BackupFileError(tr("The backup no longer exists.")) from err

    def describe_all(self) -> list[dict[str, Any]]:
        """Describe all backups, newest first.

        The page and the sensors ask at the same time. One after the other, only the
        first of them has to read and decode each file.
        """
        with self._describing:
            return self._describe_all()

    def _describe_all(self) -> list[dict[str, Any]]:
        if not self.folder.is_dir():
            return []
        found: dict[tuple[str, int, int, str], dict[str, Any]] = {}
        for path in self.folder.iterdir():
            if (match := ID_RE.fullmatch(path.stem)) is None or path.is_symlink():
                continue
            if path != self.path(path.stem):
                continue
            # An impossible date, or deleted just now: the others still count.
            with suppress(ValueError, OverflowError, OSError):
                stat = path.stat()
                key = (path.stem, stat.st_mtime_ns, stat.st_size, LANGUAGE.get())
                found[key] = self._described.get(key) or self._describe(
                    path.stem, match[1], stat.st_size
                )
        self._described = found
        return sorted(found.values(), key=lambda b: b["id"].split("-", 1)[1])[::-1]

    def _describe(self, backup_id: str, kind: str, size: int) -> dict[str, Any]:
        created = _made(backup_id)
        kept = keep_until(backup_id)
        info: dict[str, Any] = {
            "id": backup_id,
            "kind": kind,
            "size": size,
            "stored_at": created.isoformat(),
            "uploaded": backup_id.endswith(UPLOADED),
            "partial": PARTIAL in backup_id,
            # Made right before writing, and until when it is kept in any case.
            "safety": kept is not None,
            "keep_until": kept.isoformat() if kept else None,
        }
        if kind != "ha":
            version = FIRMWARE_NAME_RE.match(backup_id)
            return {**info, "firmware": version[1] if version else None}
        try:
            backup = parse_ha_backup(self.read(backup_id))
        except BackupFileError as err:
            return {**info, "error": str(err)}
        mask = gateway_mask(*ha_engine.gateway_ids(backup))
        described = {
            **info,
            "created_at": gateway_engine.as_text(backup.get("created_at")),
            "ha_version": gateway_engine.as_text(backup.get("ha_version")),
            "gateways": [mask(str(g.get("title"))) for g in backup["gateways"]],
            "skipped": [str(part) for part in backup.get("skipped") or []],
            "counts": {
                "devices": len(backup["devices"]),
                "entities": len(backup["entities"]),
                "helpers": len(backup.get("entry_helpers") or [])
                + len(backup.get("storage_helpers") or []),
                "configs": len(backup.get("configs") or []),
                "dashboards": len(backup.get("dashboards") or []),
            },
        }
        # One value that cannot be sent would cost the page its whole list.
        return sendable(described)
