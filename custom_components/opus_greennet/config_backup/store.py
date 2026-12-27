"""Backup files: names, reading and writing, and encryption with a password.

The files live in ``<config>/opus_greennet_backups``. That folder belongs to no
config entry and is not replaced by an update of the integration, so backups
survive deleting the gateway, and they are part of a full Home Assistant backup.
"""

from __future__ import annotations

import os
import re
import secrets
import time
from contextlib import suppress
from datetime import datetime
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt
from homeassistant.util import dt as dt_util

from . import gateway_engine
from .texts import tr

FOLDER = "opus_greennet_backups"
SUFFIX = ".ogwp"
# An uploaded file whose name does not tell when it was made ends in "-upload".
UPLOADED = "-upload"
# The list cannot look into the file, so its name tells that it is incomplete.
PARTIAL = "-partial"
# The same goes for the firmware the gateway had.
FIRMWARE = r"-v(\d{1,4}(?:\.\d{1,4}){1,3})"
ID_RE = re.compile(
    rf"gateway-\d{{8}}-\d{{6}}-[0-9a-f]{{4}}(?:{FIRMWARE})?"
    rf"(?:{PARTIAL})?(?:{UPLOADED})?",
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
STAMP = "%Y%m%d-%H%M%S"
MAX_FILE_BYTES = 64 * 1024 * 1024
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
    header = MAGIC + secrets.token_bytes(SALT_BYTES)
    nonce = secrets.token_bytes(NONCE_BYTES)
    key = _key(password, header[len(MAGIC) :])
    return header + nonce + AESGCM(key).encrypt(nonce, data, header)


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


def _is_list_of_objects(value: Any) -> bool:
    return isinstance(value, list) and all(isinstance(item, dict) for item in value)


def parse_gateway_backup(data: bytes, password: str) -> dict[str, Any]:
    """Decrypt and decode a gateway backup."""
    plain = decrypt(data, password)
    try:
        backup = gateway_engine.decode_backup(plain)
    except (gateway_engine.GatewayError, ValueError, RecursionError) as err:
        raise BackupFileError(tr("The content is not a gateway backup.")) from err
    if not _is_list_of_objects(backup.get("devices")) or not _is_list_of_objects(
        backup.get("errors", [])
    ):
        raise BackupFileError(tr("The gateway backup is damaged."))
    return backup


def firmware_mark(firmware: str | None) -> str:
    """Return the part of a file name that tells the firmware."""
    return f"-v{firmware}" if firmware else ""


class BackupStore:
    """Synchronous access to the backup folder; call it in the executor."""

    def __init__(self, folder: Path) -> None:
        """Use ``folder``; it is created with the first backup."""
        self.folder = folder

    def path(self, backup_id: str) -> Path:
        """Return the file of a backup ID; anything else than an ID is refused."""
        if ID_RE.fullmatch(backup_id) is None:
            raise BackupFileError(tr("Unknown backup."))
        return self.folder / f"{backup_id}{SUFFIX}"

    def read(self, backup_id: str) -> bytes:
        """Return the content of one backup."""
        path = self.path(backup_id)
        try:
            if path.is_symlink() or path.stat().st_size > MAX_FILE_BYTES:
                raise BackupFileError(tr("The backup cannot be read."))
            return path.read_bytes()
        except FileNotFoundError as err:
            raise BackupFileError(tr("The backup no longer exists.")) from err

    def write(self, data: bytes, stamp: str | None = None, mark: str = "") -> str:
        """Store a new backup completely or not at all; owner access only."""
        if len(data) > MAX_FILE_BYTES:
            # It could not be opened again.
            raise BackupFileError(tr("The backup is too large to be stored."))
        self.folder.mkdir(mode=0o700, exist_ok=True)
        self._remove_unfinished()
        stamp = stamp or dt_util.now().strftime(STAMP)
        while True:
            backup_id = f"gateway-{stamp}-{secrets.token_hex(2)}{mark}"
            target = self.path(backup_id)
            if not target.exists():
                break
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
        return backup_id

    def _remove_unfinished(self) -> None:
        """Remove what a power cut in the middle of writing has left behind."""
        for path in self.folder.glob(f"*{PART}"):
            if ID_RE.fullmatch(path.stem) and not path.is_symlink():
                with suppress(OSError):
                    if time.time() - path.stat().st_mtime > PART_SECONDS:
                        path.unlink()

    def import_file(self, data: bytes, name: str = "") -> str:
        """Store an uploaded backup after checking what it is.

        It keeps the time in its file name. Without one it is marked as uploaded,
        so that an old backup does not pass for a new one.
        """
        if not _is_encrypted(data):
            raise BackupFileError(tr("This is not an encrypted gateway backup."))
        version = FIRMWARE_NAME_RE.search(name)
        mark = firmware_mark(version[1] if version else None)
        mark += PARTIAL if PARTIAL_NAME_RE.search(name) else ""
        if (match := NAME_RE.search(name)) is not None:
            try:
                made = datetime.strptime(match[1], STAMP)
            except ValueError:
                pass
            else:
                if made <= dt_util.now().replace(tzinfo=None):
                    return self.write(data, match[1], mark=mark)
        return self.write(data, mark=mark + UPLOADED)

    def delete(self, backup_id: str) -> None:
        """Delete one backup."""
        try:
            self.path(backup_id).unlink()
        except FileNotFoundError as err:
            raise BackupFileError(tr("The backup no longer exists.")) from err

    def describe_all(self) -> list[dict[str, Any]]:
        """Describe all backups, newest first."""
        if not self.folder.is_dir():
            return []
        found = []
        for path in self.folder.iterdir():
            if (
                ID_RE.fullmatch(path.stem)
                and path.suffix == SUFFIX
                and not path.is_symlink()
            ):
                # An impossible date, or deleted just now: the others still count.
                with suppress(ValueError, OSError):
                    found.append(self._describe(path))
        return sorted(found, key=lambda backup: backup["id"], reverse=True)

    @staticmethod
    def _describe(path: Path) -> dict[str, Any]:
        created = datetime.strptime("-".join(path.stem.split("-")[1:3]), STAMP)
        version = FIRMWARE_NAME_RE.match(path.stem)
        return {
            "id": path.stem,
            "kind": "gateway",
            "size": path.stat().st_size,
            "stored_at": created.isoformat(),
            "uploaded": path.stem.endswith(UPLOADED),
            "partial": PARTIAL in path.stem,
            "firmware": version[1] if version else None,
        }
