from __future__ import annotations

import contextlib
import logging
import os
import sqlite3
import stat
import subprocess
import sys
import types
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from platformdirs import user_data_path

from openwopan.storage import local_store as local_store_module
from openwopan.storage.local_store import (
    APP_AUTHOR,
    APP_NAME,
    LOCAL_STORE_DB_NAME,
    LocalStore,
    default_store_path,
    parse_io_platform_uuid,
    read_io_platform_uuid,
    read_linux_machine_id,
    read_windows_machine_guid,
    resolve_machine_id,
)

TEST_KEY_SALT = b"openwopan.credentials.v1"
TEST_KEY_INFO = b"machine-bound-aes256gcm"
PRIMARY_CREDENTIAL = ("openwopan", "wopan-session:user-1")


@pytest.fixture
def store_path(tmp_path: Path) -> Path:
    return tmp_path / "data" / "local_store.sqlite3"


def _store(store_path: Path, machine_id: str = "machine-a") -> LocalStore:
    return LocalStore(db_path=store_path, machine_id=machine_id)


def _test_key(machine_id: str) -> bytes:
    return HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=TEST_KEY_SALT,
        info=TEST_KEY_INFO,
    ).derive(machine_id.encode("utf-8"))


def _credential_aad(service: str, name: str) -> bytes:
    return f"{service}\0{name}\0v1".encode()


def _stored_blob(store_path: Path, service: str, name: str) -> bytes:
    with contextlib.closing(sqlite3.connect(store_path)) as connection:
        row = connection.execute(
            "SELECT value FROM credentials WHERE service = ? AND name = ?",
            (service, name),
        ).fetchone()
    assert row is not None
    assert isinstance(row[0], bytes)
    return row[0]


def _update_credential_blob(store_path: Path, service: str, name: str, blob: object) -> None:
    with contextlib.closing(sqlite3.connect(store_path)) as connection:
        connection.execute(
            "UPDATE credentials SET value = ? WHERE service = ? AND name = ?",
            (blob, service, name),
        )
        connection.commit()


def _swap_credential_values(
    store_path: Path,
    first: tuple[str, str],
    second: tuple[str, str],
) -> None:
    with contextlib.closing(sqlite3.connect(store_path)) as connection:
        first_value = connection.execute(
            "SELECT value FROM credentials WHERE service = ? AND name = ?", first
        ).fetchone()[0]
        second_value = connection.execute(
            "SELECT value FROM credentials WHERE service = ? AND name = ?", second
        ).fetchone()[0]
        connection.execute(
            "UPDATE credentials SET value = ? WHERE service = ? AND name = ?",
            (second_value, *first),
        )
        connection.execute(
            "UPDATE credentials SET value = ? WHERE service = ? AND name = ?",
            (first_value, *second),
        )
        connection.commit()


def test_default_store_path_uses_user_data_dir() -> None:
    assert APP_NAME == "OpenWoPan"
    assert APP_AUTHOR == "OpenWoPan"
    assert LOCAL_STORE_DB_NAME == "local_store.sqlite3"
    assert default_store_path() == user_data_path(APP_NAME, APP_AUTHOR) / LOCAL_STORE_DB_NAME


def test_missing_store_reads_have_no_side_effects(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    default_path = tmp_path / "default" / "local_store.sqlite3"

    def fail_resolve() -> str:
        raise AssertionError("resolve_machine_id must not be called during construction")

    monkeypatch.setattr(local_store_module, "default_store_path", lambda: default_path)
    monkeypatch.setattr(local_store_module, "resolve_machine_id", fail_resolve)

    store = LocalStore()

    assert store.has_settings() is False
    assert store.read_settings() is None
    assert store.get_credential(*PRIMARY_CREDENTIAL) is None
    store.delete_credential(*PRIMARY_CREDENTIAL)
    assert not default_path.exists()
    assert not default_path.parent.exists()


def test_store_resolves_machine_id_lazily_when_not_injected(
    monkeypatch: pytest.MonkeyPatch, store_path: Path
) -> None:
    calls: list[str] = []

    def fake_resolve() -> str:
        calls.append("resolved")
        return "machine-a"

    monkeypatch.setattr(local_store_module, "resolve_machine_id", fake_resolve)

    store = LocalStore(db_path=store_path)
    assert calls == []

    store.set_credential("openwopan", "wopan-session:user-1", "cookie-one")
    store.set_credential("openwopan", "wopan-session:user-2", "cookie-two")

    assert calls == ["resolved"]
    reopened = _store(store_path, "machine-a")
    assert reopened.get_credential("openwopan", "wopan-session:user-1") == "cookie-one"
    assert reopened.get_credential("openwopan", "wopan-session:user-2") == "cookie-two"


def test_credential_round_trip_for_cookie_and_last_account_id(store_path: Path) -> None:
    store = _store(store_path)
    store.set_credential("openwopan", "wopan-session:user-1", "cookie-header-secret")
    store.set_credential("openwopan", "wopan-session:last-account-id", "user-1")

    assert store.get_credential("openwopan", "wopan-session:user-1") == "cookie-header-secret"
    assert store.get_credential("openwopan", "wopan-session:last-account-id") == "user-1"
    assert b"cookie-header-secret" not in store_path.read_bytes()


def test_credential_blob_layout_matches_design(store_path: Path) -> None:
    store = _store(store_path, "machine-a")
    store.set_credential(*PRIMARY_CREDENTIAL, "cookie-header")

    blob = _stored_blob(store_path, *PRIMARY_CREDENTIAL)
    assert blob[:4] == b"OWP1"
    assert len(blob) > 4 + 12 + 16
    nonce = blob[4:16]
    ciphertext = blob[16:]

    plaintext = AESGCM(_test_key("machine-a")).decrypt(
        nonce, ciphertext, _credential_aad(*PRIMARY_CREDENTIAL)
    )
    assert plaintext == b"cookie-header"


def test_set_credential_uses_a_fresh_nonce_per_write(store_path: Path) -> None:
    store = _store(store_path)
    store.set_credential(*PRIMARY_CREDENTIAL, "same-cookie")
    first_blob = _stored_blob(store_path, *PRIMARY_CREDENTIAL)
    store.set_credential(*PRIMARY_CREDENTIAL, "same-cookie")
    second_blob = _stored_blob(store_path, *PRIMARY_CREDENTIAL)

    assert first_blob != second_blob
    assert first_blob[4:16] != second_blob[4:16]
    assert store.get_credential(*PRIMARY_CREDENTIAL) == "same-cookie"


def test_rebuilt_store_reads_credentials_and_settings(store_path: Path) -> None:
    first = _store(store_path, "machine-a")
    first.set_credential(*PRIMARY_CREDENTIAL, "cookie-header")
    first.write_settings({"log_level": "WARNING"})

    reopened = _store(store_path, "machine-a")

    assert reopened.get_credential(*PRIMARY_CREDENTIAL) == "cookie-header"
    assert reopened.read_settings() == {"log_level": "WARNING"}


def test_wrong_machine_id_returns_none_and_warns_without_secrets(
    store_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    _store(store_path, "machine-a").set_credential(*PRIMARY_CREDENTIAL, "cookie-header-secret")
    reader = _store(store_path, "machine-b")

    with caplog.at_level(logging.WARNING):
        assert reader.get_credential(*PRIMARY_CREDENTIAL) is None

    assert "credentials.decrypt_failed service=openwopan" in caplog.text
    assert "cookie-header-secret" not in caplog.text
    assert "user-1" not in caplog.text
    assert _test_key("machine-a").hex() not in caplog.text


@pytest.mark.parametrize(
    "mutate",
    [
        pytest.param(lambda blob: blob[:8], id="truncated-header"),
        pytest.param(lambda blob: blob[:-1], id="truncated-tag"),
        pytest.param(lambda blob: b"XXXX" + blob[4:], id="wrong-magic"),
        pytest.param(lambda blob: b"OWP9" + blob[4:], id="unknown-version"),
        pytest.param(
            lambda blob: blob[:-1] + bytes([blob[-1] ^ 0x01]), id="tampered-ciphertext"
        ),
    ],
)
def test_get_credential_rejects_corrupted_blob(
    store_path: Path,
    caplog: pytest.LogCaptureFixture,
    mutate: Callable[[bytes], bytes],
) -> None:
    store = _store(store_path)
    store.set_credential(*PRIMARY_CREDENTIAL, "cookie-header")
    blob = _stored_blob(store_path, *PRIMARY_CREDENTIAL)
    _update_credential_blob(store_path, *PRIMARY_CREDENTIAL, mutate(blob))

    with caplog.at_level(logging.WARNING):
        assert store.get_credential(*PRIMARY_CREDENTIAL) is None

    assert "credentials.decrypt_failed service=openwopan" in caplog.text


def test_get_credential_rejects_non_blob_storage_value(
    store_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    store = _store(store_path)
    store.set_credential(*PRIMARY_CREDENTIAL, "cookie-header")
    _update_credential_blob(store_path, *PRIMARY_CREDENTIAL, "plain-text")

    with caplog.at_level(logging.WARNING):
        assert store.get_credential(*PRIMARY_CREDENTIAL) is None

    assert "credentials.decrypt_failed service=openwopan" in caplog.text


def test_get_credential_rejects_non_utf8_plaintext(
    store_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    store = _store(store_path)
    store.set_credential(*PRIMARY_CREDENTIAL, "placeholder")
    nonce = b"\x01" * 12
    ciphertext = AESGCM(_test_key("machine-a")).encrypt(
        nonce, b"\xff\xfe", _credential_aad(*PRIMARY_CREDENTIAL)
    )
    _update_credential_blob(store_path, *PRIMARY_CREDENTIAL, b"OWP1" + nonce + ciphertext)

    with caplog.at_level(logging.WARNING):
        assert store.get_credential(*PRIMARY_CREDENTIAL) is None

    assert "credentials.decrypt_failed service=openwopan" in caplog.text


def test_credentials_are_isolated_by_service_and_name(store_path: Path) -> None:
    store = _store(store_path)
    store.set_credential("openwopan", "wopan-session:user-1", "cookie-1")
    store.set_credential("openwopan", "wopan-session:user-2", "cookie-2")
    store.set_credential("other-service", "wopan-session:user-1", "cookie-other")

    assert store.get_credential("openwopan", "wopan-session:user-1") == "cookie-1"
    assert store.get_credential("openwopan", "wopan-session:user-2") == "cookie-2"
    assert store.get_credential("other-service", "wopan-session:user-1") == "cookie-other"
    assert store.get_credential("openwopan", "wopan-session:missing") is None
    assert store.get_credential("missing-service", "wopan-session:user-1") is None


@pytest.mark.parametrize(
    ("service", "name"),
    [
        pytest.param("openwopan", "wopan-session:user-2", id="different-name"),
        pytest.param("other-service", "wopan-session:user-1", id="different-service"),
    ],
)
def test_swapped_encrypted_values_fail_aad_check(
    store_path: Path,
    caplog: pytest.LogCaptureFixture,
    service: str,
    name: str,
) -> None:
    store = _store(store_path)
    secondary = (service, name)
    store.set_credential(*PRIMARY_CREDENTIAL, "cookie-primary")
    store.set_credential(*secondary, "cookie-secondary")
    _swap_credential_values(store_path, PRIMARY_CREDENTIAL, secondary)

    with caplog.at_level(logging.WARNING):
        assert store.get_credential(*PRIMARY_CREDENTIAL) is None
        assert store.get_credential(*secondary) is None

    assert caplog.text.count("credentials.decrypt_failed") == 2


def test_delete_credential_is_idempotent(store_path: Path) -> None:
    store = _store(store_path)
    store.set_credential(*PRIMARY_CREDENTIAL, "cookie-header")
    store.delete_credential(*PRIMARY_CREDENTIAL)
    assert store.get_credential(*PRIMARY_CREDENTIAL) is None

    store.delete_credential(*PRIMARY_CREDENTIAL)
    assert store.get_credential(*PRIMARY_CREDENTIAL) is None


def test_concurrent_credential_and_settings_access(store_path: Path) -> None:
    store = _store(store_path)

    def run(worker: int) -> None:
        for iteration in range(10):
            name = f"wopan-session:user-{worker}-{iteration % 3}"
            cookie = f"cookie-{worker}-{iteration}"
            store.set_credential("openwopan", name, cookie)
            assert store.get_credential("openwopan", name) == cookie
            store.write_settings({"log_level": "INFO", "worker": worker, "iteration": iteration})
            raw = store.read_settings()
            assert raw is not None
            assert set(raw) == {"log_level", "worker", "iteration"}

    with ThreadPoolExecutor(max_workers=4) as executor:
        futures = [executor.submit(run, worker) for worker in range(4)]
        for future in futures:
            future.result()


def test_write_settings_round_trips_scalar_types(store_path: Path) -> None:
    store = _store(store_path)
    raw = {
        "last_account_id": None,
        "log_level": "warning",
        "stay_logged_in": False,
        "max_download_threads": 8,
        "default_download_path": "/tmp/downloads",
        "enable_quick_transfer": True,
    }

    store.write_settings(raw)

    assert store.has_settings() is True
    assert store.read_settings() == raw
    with contextlib.closing(sqlite3.connect(store_path)) as connection:
        stored = dict(connection.execute("SELECT key, value FROM settings").fetchall())
    assert stored["last_account_id"] == "null"
    assert stored["stay_logged_in"] == "false"
    assert stored["max_download_threads"] == "8"
    assert stored["log_level"] == '"warning"'


def test_write_settings_replaces_existing_rows(store_path: Path) -> None:
    store = _store(store_path)
    store.write_settings({"log_level": "DEBUG", "obsolete_key": "stale"})
    store.write_settings({"log_level": "INFO"})

    assert store.read_settings() == {"log_level": "INFO"}
    with contextlib.closing(sqlite3.connect(store_path)) as connection:
        keys = [row[0] for row in connection.execute("SELECT key FROM settings")]
    assert keys == ["log_level"]


def test_empty_settings_table_reads_as_none(store_path: Path) -> None:
    store = _store(store_path)
    store.write_settings({})

    assert store.has_settings() is False
    assert store.read_settings() is None
    assert store_path.exists()


@pytest.mark.parametrize(
    "raw_value",
    [
        pytest.param("{not-json", id="malformed-json"),
        pytest.param(b"\xff\xfe", id="non-utf8-bytes"),
    ],
)
def test_read_settings_rejects_corrupted_stored_value(
    store_path: Path, raw_value: object
) -> None:
    store = _store(store_path)
    store.write_settings({"log_level": "INFO"})
    with contextlib.closing(sqlite3.connect(store_path)) as connection:
        connection.execute(
            "UPDATE settings SET value = ? WHERE key = ?", (raw_value, "log_level")
        )
        connection.commit()

    with pytest.raises(ValueError, match="stored setting value is not valid JSON"):
        store.read_settings()


def test_first_write_creates_schema_tables_and_version(store_path: Path) -> None:
    store = _store(store_path)
    store.set_credential(*PRIMARY_CREDENTIAL, "cookie")

    with contextlib.closing(sqlite3.connect(store_path)) as connection:
        tables = {
            row[0]
            for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        version = connection.execute("PRAGMA user_version").fetchone()[0]
    assert {"settings", "credentials"} <= tables
    assert version == 1


@pytest.fixture
def future_schema_store(store_path: Path) -> LocalStore:
    store_path.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.closing(sqlite3.connect(store_path)) as connection:
        connection.execute("PRAGMA user_version = 2")
        connection.commit()
    return _store(store_path)


@pytest.mark.parametrize(
    "operation",
    [
        pytest.param(lambda store: store.has_settings(), id="has-settings"),
        pytest.param(lambda store: store.read_settings(), id="read-settings"),
        pytest.param(lambda store: store.get_credential(*PRIMARY_CREDENTIAL), id="get-credential"),
        pytest.param(
            lambda store: store.set_credential(*PRIMARY_CREDENTIAL, "cookie"),
            id="set-credential",
        ),
        pytest.param(
            lambda store: store.delete_credential(*PRIMARY_CREDENTIAL),
            id="delete-credential",
        ),
        pytest.param(
            lambda store: store.write_settings({"log_level": "INFO"}),
            id="write-settings",
        ),
    ],
)
def test_unknown_schema_version_raises_without_destroying_store(
    future_schema_store: LocalStore,
    store_path: Path,
    operation: Callable[[LocalStore], object],
) -> None:
    with pytest.raises(sqlite3.DatabaseError, match="unsupported local store schema version: 2"):
        operation(future_schema_store)

    with contextlib.closing(sqlite3.connect(store_path)) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 2
    assert store_path.exists()


@pytest.mark.skipif(os.name != "posix", reason="POSIX permission bits are not enforced on Windows")
def test_write_enforces_posix_permissions(store_path: Path) -> None:
    store = _store(store_path)
    store.write_settings({"log_level": "INFO"})

    assert stat.S_IMODE(store_path.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(store_path.stat().st_mode) == 0o600


@pytest.mark.skipif(os.name != "posix", reason="POSIX permission bits are not enforced on Windows")
def test_credential_write_tightens_existing_wide_permissions(store_path: Path) -> None:
    store_path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(store_path.parent, 0o755)
    store_path.write_bytes(b"")
    os.chmod(store_path, 0o644)
    store = _store(store_path)

    store.set_credential(*PRIMARY_CREDENTIAL, "cookie")

    assert stat.S_IMODE(store_path.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(store_path.stat().st_mode) == 0o600


@pytest.mark.parametrize(
    ("output", "expected"),
    [
        pytest.param(
            '<class IOPlatformExpertDevice>\n  "IOPlatformUUID" = "A-B-C"\n',
            "A-B-C",
            id="valid",
        ),
        pytest.param('"IOPlatformSerialNumber" = "XYZ"', None, id="missing"),
        pytest.param('"IOPlatformUUID" = ""', None, id="empty"),
        pytest.param('"IOPlatformUUID" = "   "', None, id="blank"),
    ],
)
def test_parse_io_platform_uuid(output: str, expected: str | None) -> None:
    assert parse_io_platform_uuid(output) == expected


def test_read_io_platform_uuid_runs_ioreg_and_parses(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, object] = {}

    def fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        captured["command"] = command
        captured["kwargs"] = kwargs
        return subprocess.CompletedProcess(command, 0, stdout='"IOPlatformUUID" = "A-B-C"\n')

    monkeypatch.setattr(local_store_module.subprocess, "run", fake_run)

    assert read_io_platform_uuid() == "A-B-C"
    assert captured["command"] == ["/usr/sbin/ioreg", "-rd1", "-c", "IOPlatformExpertDevice"]
    assert captured["kwargs"] == {
        "capture_output": True,
        "text": True,
        "timeout": 5,
        "check": False,
    }


def test_read_io_platform_uuid_returns_none_for_nonzero_exit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(command, 1, stdout='"IOPlatformUUID" = "A-B-C"\n')

    monkeypatch.setattr(local_store_module.subprocess, "run", fake_run)
    assert read_io_platform_uuid() is None


def test_read_io_platform_uuid_returns_none_when_uuid_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(command, 0, stdout="no uuid here")

    monkeypatch.setattr(local_store_module.subprocess, "run", fake_run)
    assert read_io_platform_uuid() is None


def test_read_io_platform_uuid_returns_none_on_oserror(monkeypatch: pytest.MonkeyPatch) -> None:
    def failing_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        raise OSError("ioreg missing")

    monkeypatch.setattr(local_store_module.subprocess, "run", failing_run)
    assert read_io_platform_uuid() is None


def test_read_io_platform_uuid_returns_none_on_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    def timing_out(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(cmd="ioreg", timeout=5)

    monkeypatch.setattr(local_store_module.subprocess, "run", timing_out)
    assert read_io_platform_uuid() is None


def _install_fake_winreg(
    monkeypatch: pytest.MonkeyPatch,
    *,
    value: object = "guid-123",
    open_error: OSError | None = None,
    query_error: OSError | None = None,
) -> dict[str, object]:
    calls: dict[str, object] = {}
    fake = types.ModuleType("winreg")
    fake.HKEY_LOCAL_MACHINE = "HKLM"  # type: ignore[attr-defined]
    fake.KEY_READ = 1  # type: ignore[attr-defined]
    fake.KEY_WOW64_64KEY = 2  # type: ignore[attr-defined]

    class FakeKey:
        def __enter__(self) -> FakeKey:
            return self

        def __exit__(self, *args: object) -> bool:
            return False

    def open_key(root: object, sub_key: str, reserved: int, access: int) -> FakeKey:
        calls["open_key"] = (root, sub_key, reserved, access)
        if open_error is not None:
            raise open_error
        return FakeKey()

    def query_value_ex(key: object, name: str) -> tuple[object, int]:
        calls["query_value_ex"] = name
        if query_error is not None:
            raise query_error
        return value, 1

    fake.OpenKey = open_key  # type: ignore[attr-defined]
    fake.QueryValueEx = query_value_ex  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "winreg", fake)
    return calls


def test_read_windows_machine_guid_reads_64_bit_registry_view(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _install_fake_winreg(monkeypatch, value="guid-123")

    assert read_windows_machine_guid() == "guid-123"
    assert calls["open_key"] == ("HKLM", r"SOFTWARE\Microsoft\Cryptography", 0, 3)
    assert calls["query_value_ex"] == "MachineGuid"


@pytest.mark.parametrize(
    "value",
    [
        pytest.param("", id="empty"),
        pytest.param("   ", id="blank"),
        pytest.param(1234, id="non-string"),
    ],
)
def test_read_windows_machine_guid_returns_none_for_invalid_value(
    monkeypatch: pytest.MonkeyPatch, value: object
) -> None:
    _install_fake_winreg(monkeypatch, value=value)

    assert read_windows_machine_guid() is None


def test_read_windows_machine_guid_returns_none_when_registry_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_fake_winreg(monkeypatch, open_error=OSError("access denied"))

    assert read_windows_machine_guid() is None


def test_read_windows_machine_guid_returns_none_when_query_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_fake_winreg(monkeypatch, query_error=OSError("missing value"))

    assert read_windows_machine_guid() is None


def test_read_windows_machine_guid_returns_none_without_winreg(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(sys.modules, "winreg", None)

    assert read_windows_machine_guid() is None


def test_read_linux_machine_id_prefers_first_valid_file(tmp_path: Path) -> None:
    first = tmp_path / "machine-id"
    second = tmp_path / "dbus-machine-id"
    first.write_text("first-id\n", encoding="utf-8")
    second.write_text("second-id\n", encoding="utf-8")

    assert read_linux_machine_id([first, second]) == "first-id"


def test_read_linux_machine_id_falls_back_when_first_missing(tmp_path: Path) -> None:
    second = tmp_path / "dbus-machine-id"
    second.write_text("second-id\n", encoding="utf-8")

    assert read_linux_machine_id([tmp_path / "missing", second]) == "second-id"


def test_read_linux_machine_id_skips_blank_and_unreadable_files(tmp_path: Path) -> None:
    blank = tmp_path / "machine-id"
    blank.write_text("  \n", encoding="utf-8")
    unreadable = tmp_path / "unreadable"
    unreadable.mkdir()
    valid = tmp_path / "valid"
    valid.write_text("linux-id\n", encoding="utf-8")

    assert read_linux_machine_id([blank, unreadable, valid]) == "linux-id"


def test_read_linux_machine_id_returns_none_when_all_candidates_fail(tmp_path: Path) -> None:
    blank = tmp_path / "machine-id"
    blank.write_text("   \n", encoding="utf-8")
    unreadable = tmp_path / "as-directory"
    unreadable.mkdir()

    assert read_linux_machine_id([tmp_path / "missing", blank, unreadable]) is None


def test_read_linux_machine_id_defaults_to_system_paths(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    machine_id = tmp_path / "machine-id"
    machine_id.write_text("default-id", encoding="utf-8")
    monkeypatch.setattr(local_store_module, "_LINUX_MACHINE_ID_PATHS", (machine_id,))

    assert read_linux_machine_id() == "default-id"


@pytest.mark.parametrize(
    ("platform_name", "reader_name", "reader_value"),
    [
        ("darwin", "read_io_platform_uuid", "mac-id"),
        ("win32", "read_windows_machine_guid", "win-id"),
        ("linux", "read_linux_machine_id", "linux-id"),
        ("linux2", "read_linux_machine_id", "linux-id"),
    ],
)
def test_resolve_machine_id_dispatches_per_platform(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    platform_name: str,
    reader_name: str,
    reader_value: str,
) -> None:
    monkeypatch.setattr(local_store_module, reader_name, lambda: reader_value)

    with caplog.at_level(logging.WARNING):
        assert resolve_machine_id(platform_name) == reader_value

    assert "credentials.machine_id_fallback" not in caplog.text


def test_resolve_machine_id_defaults_to_running_platform(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(local_store_module.sys, "platform", "darwin")
    monkeypatch.setattr(local_store_module, "read_io_platform_uuid", lambda: "mac-id")

    with caplog.at_level(logging.WARNING):
        assert resolve_machine_id() == "mac-id"

    assert "credentials.machine_id_fallback" not in caplog.text


@pytest.mark.parametrize(
    ("platform_name", "reader_name"),
    [
        ("darwin", "read_io_platform_uuid"),
        ("win32", "read_windows_machine_guid"),
        ("linux", "read_linux_machine_id"),
    ],
)
def test_resolve_machine_id_falls_back_to_hostname(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    platform_name: str,
    reader_name: str,
) -> None:
    monkeypatch.setattr(local_store_module, reader_name, lambda: None)
    monkeypatch.setattr(local_store_module.platform, "node", lambda: "host-name")

    with caplog.at_level(logging.WARNING):
        assert resolve_machine_id(platform_name) == "host-name"

    assert "credentials.machine_id_fallback" in caplog.text


def test_resolve_machine_id_falls_back_for_unknown_platform(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(local_store_module.platform, "node", lambda: "host-name")

    with caplog.at_level(logging.WARNING):
        assert resolve_machine_id("freebsd") == "host-name"

    assert "credentials.machine_id_fallback" in caplog.text


def test_resolve_machine_id_uses_constant_when_hostname_empty(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(local_store_module.platform, "node", lambda: "")

    with caplog.at_level(logging.WARNING):
        assert resolve_machine_id("freebsd") == "openwopan"

    assert "credentials.machine_id_fallback" in caplog.text
