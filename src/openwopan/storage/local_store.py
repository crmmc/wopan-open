"""Unified local SQLite store for settings and encrypted credentials.

Single owner of the local database file (``local_store.sqlite3`` under the
platform user-data directory): schema, POSIX permissions, SQL, machine-id
resolution, key derivation, and AES-256-GCM credential encryption. The
``settings`` and ``credentials`` facades delegate here without touching SQL or
cryptography. Non-sensitive settings are stored as JSON scalars; credentials
are stored as ciphertext bound to the local machine via HKDF-SHA256.
"""

from __future__ import annotations

import contextlib
import importlib
import json
import logging
import os
import platform
import re
import sqlite3
import subprocess
import sys
import threading
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from platformdirs import user_data_path

LOGGER = logging.getLogger(__name__)

APP_NAME = "OpenWoPan"
APP_AUTHOR = "OpenWoPan"
LOCAL_STORE_DB_NAME = "local_store.sqlite3"

_SCHEMA_VERSION = 1
_LINUX_MACHINE_ID_PATHS: tuple[Path, ...] = (
    Path("/etc/machine-id"),
    Path("/var/lib/dbus/machine-id"),
)
_IO_PLATFORM_UUID_PATTERN = re.compile(r'"IOPlatformUUID"\s*=\s*"([^"]*)"')
_WINDOWS_CRYPTOGRAPHY_REGISTRY_KEY = r"SOFTWARE\Microsoft\Cryptography"
_CREDENTIAL_KEY_SALT = b"openwopan.credentials.v1"
_CREDENTIAL_KEY_INFO = b"machine-bound-aes256gcm"
_CREDENTIAL_BLOB_MAGIC = b"OWP1"
_CREDENTIAL_NONCE_SIZE = 12
_CREDENTIAL_TAG_SIZE = 16
_CREDENTIAL_BLOB_HEADER_SIZE = len(_CREDENTIAL_BLOB_MAGIC) + _CREDENTIAL_NONCE_SIZE

_SQL_PRAGMA_SECURE_DELETE = "PRAGMA secure_delete = ON"
_SQL_CREATE_SETTINGS = """
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
)
"""
_SQL_CREATE_CREDENTIALS = """
CREATE TABLE IF NOT EXISTS credentials (
    service TEXT NOT NULL,
    name TEXT NOT NULL,
    value BLOB NOT NULL,
    updated_at REAL NOT NULL,
    PRIMARY KEY (service, name)
)
"""
_SQL_SET_SCHEMA_VERSION = f"PRAGMA user_version = {_SCHEMA_VERSION}"
_SQL_HAS_SETTINGS = "SELECT 1 FROM settings LIMIT 1"
_SQL_SELECT_SETTINGS = "SELECT key, value FROM settings"
_SQL_DELETE_SETTINGS = "DELETE FROM settings"
_SQL_INSERT_SETTING = "INSERT INTO settings (key, value) VALUES (?, ?)"
_SQL_SELECT_CREDENTIAL = "SELECT value FROM credentials WHERE service = ? AND name = ?"
_SQL_UPSERT_CREDENTIAL = (
    "INSERT INTO credentials (service, name, value, updated_at) VALUES (?, ?, ?, ?) "
    "ON CONFLICT(service, name) DO UPDATE SET "
    "value = excluded.value, updated_at = excluded.updated_at"
)
_SQL_DELETE_CREDENTIAL = "DELETE FROM credentials WHERE service = ? AND name = ?"


def default_store_path() -> Path:
    """Return the default local store database path."""
    return user_data_path(APP_NAME, APP_AUTHOR) / LOCAL_STORE_DB_NAME


def parse_io_platform_uuid(output: str) -> str | None:
    """Extract IOPlatformUUID from ioreg output; None when absent or blank."""
    match = _IO_PLATFORM_UUID_PATTERN.search(output)
    if match is None:
        return None
    value = match.group(1).strip()
    return value or None


def read_io_platform_uuid() -> str | None:
    """Read the macOS hardware UUID via ioreg; None on any failure."""
    try:
        completed = subprocess.run(
            ["/usr/sbin/ioreg", "-rd1", "-c", "IOPlatformExpertDevice"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if completed.returncode != 0:
        return None
    return parse_io_platform_uuid(completed.stdout)


def read_windows_machine_guid() -> str | None:
    """Read the Windows MachineGuid from the 64-bit registry view."""
    try:
        winreg = importlib.import_module("winreg")
    except ImportError:
        return None
    try:
        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE,
            _WINDOWS_CRYPTOGRAPHY_REGISTRY_KEY,
            0,
            winreg.KEY_READ | winreg.KEY_WOW64_64KEY,
        ) as key:
            value, _ = winreg.QueryValueEx(key, "MachineGuid")
    except OSError:
        return None
    if not isinstance(value, str):
        return None
    candidate = value.strip()
    return candidate or None


def read_linux_machine_id(paths: Sequence[Path] | None = None) -> str | None:
    """Return the first non-empty machine-id file; None when unreadable or blank."""
    candidates = _LINUX_MACHINE_ID_PATHS if paths is None else paths
    for path in candidates:
        try:
            value = path.read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if value:
            return value
    return None


def resolve_machine_id(platform_name: str | None = None) -> str:
    """Resolve a stable machine identifier; fall back to the hostname."""
    name = sys.platform if platform_name is None else platform_name
    if name == "darwin":
        machine_id = read_io_platform_uuid()
    elif name == "win32":
        machine_id = read_windows_machine_guid()
    elif name.startswith("linux"):
        machine_id = read_linux_machine_id()
    else:
        machine_id = None
    if machine_id:
        return machine_id
    LOGGER.warning("credentials.machine_id_fallback")
    return platform.node() or "openwopan"


def _derive_key(machine_id: str) -> bytes:
    return HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=_CREDENTIAL_KEY_SALT,
        info=_CREDENTIAL_KEY_INFO,
    ).derive(machine_id.encode("utf-8"))


def _credential_aad(service: str, name: str) -> bytes:
    return f"{service}\0{name}\0v1".encode()


def _encrypt_credential(key: bytes, service: str, name: str, value: str) -> bytes:
    nonce = os.urandom(_CREDENTIAL_NONCE_SIZE)
    ciphertext = AESGCM(key).encrypt(nonce, value.encode("utf-8"), _credential_aad(service, name))
    return _CREDENTIAL_BLOB_MAGIC + nonce + ciphertext


def _decrypt_credential(key: bytes, service: str, name: str, blob: bytes) -> str | None:
    if len(blob) < _CREDENTIAL_BLOB_HEADER_SIZE + _CREDENTIAL_TAG_SIZE:
        return None
    if blob[: len(_CREDENTIAL_BLOB_MAGIC)] != _CREDENTIAL_BLOB_MAGIC:
        return None
    nonce = blob[len(_CREDENTIAL_BLOB_MAGIC) : _CREDENTIAL_BLOB_HEADER_SIZE]
    ciphertext = blob[_CREDENTIAL_BLOB_HEADER_SIZE:]
    try:
        plaintext = AESGCM(key).decrypt(nonce, ciphertext, _credential_aad(service, name))
    except InvalidTag:
        return None
    try:
        return plaintext.decode("utf-8")
    except UnicodeDecodeError:
        return None


class LocalStore:
    """SQLite store for non-sensitive settings and encrypted credentials."""

    def __init__(self, db_path: Path | None = None, machine_id: str | None = None) -> None:
        self._db_path = db_path or default_store_path()
        self._machine_id = machine_id
        self._key: bytes | None = None
        self._lock = threading.RLock()

    def has_settings(self) -> bool:
        """Return whether the settings table has at least one row."""
        with self._lock:
            connection = self._open_existing_connection()
            if connection is None:
                return False
            with contextlib.closing(connection):
                row = connection.execute(_SQL_HAS_SETTINGS).fetchone()
        return row is not None

    def read_settings(self) -> dict[str, Any] | None:
        """Return all settings rows decoded from JSON; None when store/rows absent."""
        with self._lock:
            connection = self._open_existing_connection()
            if connection is None:
                return None
            with contextlib.closing(connection):
                rows = connection.execute(_SQL_SELECT_SETTINGS).fetchall()
        if not rows:
            return None
        raw: dict[str, Any] = {}
        for key, value in rows:
            try:
                raw[key] = json.loads(value)
            except (TypeError, ValueError) as exc:
                raise ValueError("stored setting value is not valid JSON") from exc
        return raw

    def write_settings(self, raw: Mapping[str, Any]) -> None:
        """Replace all settings rows with the given mapping in one transaction."""
        rows = [(key, json.dumps(value)) for key, value in raw.items()]
        with self._lock:
            connection = self._write_connection()
            with contextlib.closing(connection), connection:
                connection.execute(_SQL_DELETE_SETTINGS)
                connection.executemany(_SQL_INSERT_SETTING, rows)

    def get_credential(self, service: str, name: str) -> str | None:
        """Decrypt and return one credential; None when absent or undecryptable."""
        with self._lock:
            connection = self._open_existing_connection()
            if connection is None:
                return None
            with contextlib.closing(connection):
                row = connection.execute(_SQL_SELECT_CREDENTIAL, (service, name)).fetchone()
            if row is None:
                return None
            blob = row[0]
            value: str | None = None
            if isinstance(blob, bytes):
                value = _decrypt_credential(self._encryption_key(), service, name, blob)
        if value is None:
            # nosemgrep: python-logger-credential-disclosure
            LOGGER.warning("credentials.decrypt_failed service=%s", service)
        return value

    def set_credential(self, service: str, name: str, value: str) -> None:
        """Encrypt and upsert one credential for the given service and name."""
        with self._lock:
            blob = _encrypt_credential(self._encryption_key(), service, name, value)
            updated_at = time.time()
            connection = self._write_connection()
            with contextlib.closing(connection), connection:
                connection.execute(_SQL_UPSERT_CREDENTIAL, (service, name, blob, updated_at))

    def delete_credential(self, service: str, name: str) -> None:
        """Delete one credential; a missing store or row is a no-op."""
        with self._lock:
            if not self._db_path.exists():
                return
            connection = self._write_connection()
            with contextlib.closing(connection), connection:
                connection.execute(_SQL_DELETE_CREDENTIAL, (service, name))

    def _open_existing_connection(self) -> sqlite3.Connection | None:
        if not self._db_path.exists():
            return None
        return self._connect()

    def _write_connection(self) -> sqlite3.Connection:
        self._ensure_storage()
        return self._connect()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self._db_path, timeout=5.0)
        try:
            connection.execute(_SQL_PRAGMA_SECURE_DELETE)
            self._ensure_schema(connection)
        except BaseException:
            connection.close()
            raise
        return connection

    def _ensure_schema(self, connection: sqlite3.Connection) -> None:
        version = int(connection.execute("PRAGMA user_version").fetchone()[0])
        if version == _SCHEMA_VERSION:
            return
        if version != 0:
            raise sqlite3.DatabaseError(f"unsupported local store schema version: {version}")
        with connection:
            connection.execute(_SQL_CREATE_SETTINGS)
            connection.execute(_SQL_CREATE_CREDENTIALS)
            # nosemgrep: formatted-sql-query, sqlalchemy-execute-raw-query
            connection.execute(_SQL_SET_SCHEMA_VERSION)

    def _ensure_storage(self) -> None:
        parent = self._db_path.parent
        parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        # nosemgrep: insecure-file-permissions
        os.chmod(parent, 0o700)
        if not self._db_path.exists():
            descriptor = os.open(self._db_path, os.O_CREAT | os.O_RDWR, 0o600)
            os.close(descriptor)
        os.chmod(self._db_path, 0o600)

    def _encryption_key(self) -> bytes:
        if self._key is None:
            if self._machine_id is None:
                self._machine_id = resolve_machine_id()
            self._key = _derive_key(self._machine_id)
        return self._key
