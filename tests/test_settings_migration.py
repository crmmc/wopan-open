from __future__ import annotations

import json
from pathlib import Path

import pytest
from platformdirs import user_config_path

from openwopan.storage import legacy_settings_migration as migration_module
from openwopan.storage import local_store as local_store_module
from openwopan.storage.legacy_settings_migration import (
    LEGACY_SETTINGS_FILE_NAME,
    legacy_settings_path,
    migrate_legacy_settings,
)
from openwopan.storage.local_store import APP_AUTHOR, APP_NAME, LocalStore
from openwopan.storage.settings import AppSettings, load_app_settings

LEGACY_SETTINGS = {
    "last_account_id": "user-7",
    "log_level": "debug",
    "stay_logged_in": False,
    "ask_download_location": False,
    "max_download_threads": 12,
    "max_upload_threads": 6,
    "max_concurrent_downloads": 5,
    "max_concurrent_uploads": 2,
    "retry_max_attempts": 4,
    "upload_part_size_mb": 8,
    "download_part_size_mb": 16,
    "download_part_mode": "fixed",
    "enable_quick_transfer": False,
}


@pytest.fixture
def store_path(tmp_path: Path) -> Path:
    return tmp_path / "data" / "local_store.sqlite3"


@pytest.fixture
def legacy_path(tmp_path: Path) -> Path:
    return tmp_path / "config" / "settings.json"


def _write_legacy(legacy_path: Path, payload: object) -> None:
    legacy_path.parent.mkdir(parents=True, exist_ok=True)
    legacy_path.write_text(json.dumps(payload), encoding="utf-8")


def test_migrate_imports_full_legacy_settings_and_removes_file(
    store_path: Path, legacy_path: Path, tmp_path: Path
) -> None:
    download_dir = tmp_path / "legacy-downloads"
    _write_legacy(legacy_path, {**LEGACY_SETTINGS, "default_download_path": str(download_dir)})

    result = migrate_legacy_settings(store_path=store_path, legacy_path=legacy_path)

    assert result == "imported"
    assert not legacy_path.exists()
    expected = AppSettings(
        last_account_id="user-7",
        log_level="debug",
        stay_logged_in=False,
        default_download_path=download_dir,
        ask_download_location=False,
        max_download_threads=12,
        max_upload_threads=6,
        max_concurrent_downloads=5,
        max_concurrent_uploads=2,
        retry_max_attempts=4,
        upload_part_size_mb=8,
        download_part_size_mb=16,
        download_part_mode="fixed",
        enable_quick_transfer=False,
    )
    assert load_app_settings(store_path) == expected
    stored = LocalStore(store_path, machine_id="test-machine").read_settings()
    assert stored is not None
    assert set(stored) == {
        "last_account_id",
        "log_level",
        "stay_logged_in",
        "default_download_path",
        "ask_download_location",
        "max_download_threads",
        "max_upload_threads",
        "max_concurrent_downloads",
        "max_concurrent_uploads",
        "retry_max_attempts",
        "upload_part_size_mb",
        "download_part_size_mb",
        "download_part_mode",
        "enable_quick_transfer",
    }
    again = migrate_legacy_settings(store_path=store_path, legacy_path=legacy_path)
    assert again == "no_legacy_file"


def test_migrate_applies_defaults_and_numeric_clamps(
    store_path: Path, legacy_path: Path
) -> None:
    _write_legacy(
        legacy_path,
        {
            "log_level": "warning",
            "max_download_threads": "oops",
            "upload_part_size_mb": 100,
            "download_part_mode": "bad",
        },
    )

    result = migrate_legacy_settings(store_path=store_path, legacy_path=legacy_path)

    assert result == "imported"
    migrated = load_app_settings(store_path)
    assert migrated == AppSettings(
        log_level="WARNING",
        max_download_threads=8,
        upload_part_size_mb=16,
        download_part_mode="auto",
    )


@pytest.mark.parametrize(
    "legacy_content",
    [
        pytest.param(json.dumps({"log_level": "DEBUG"}), id="valid-legacy"),
        pytest.param("{not-json", id="malformed-legacy"),
    ],
)
def test_migrate_skips_when_store_already_has_settings(
    store_path: Path, legacy_path: Path, legacy_content: str
) -> None:
    LocalStore(store_path, machine_id="test-machine").write_settings({"log_level": "ERROR"})
    legacy_path.parent.mkdir(parents=True, exist_ok=True)
    legacy_path.write_text(legacy_content, encoding="utf-8")
    before = legacy_path.read_bytes()

    result = migrate_legacy_settings(store_path=store_path, legacy_path=legacy_path)

    assert result == "skipped_db_has_settings"
    assert legacy_path.exists()
    assert legacy_path.read_bytes() == before
    assert load_app_settings(store_path).log_level == "ERROR"


def test_migrate_without_legacy_file_creates_nothing(
    store_path: Path, legacy_path: Path
) -> None:
    result = migrate_legacy_settings(store_path=store_path, legacy_path=legacy_path)

    assert result == "no_legacy_file"
    assert not store_path.exists()
    assert not store_path.parent.exists()
    assert not legacy_path.parent.exists()


def test_migrate_without_legacy_file_leaves_existing_store_untouched(
    store_path: Path, legacy_path: Path
) -> None:
    LocalStore(store_path, machine_id="test-machine").write_settings({"log_level": "ERROR"})
    before = store_path.read_bytes()

    result = migrate_legacy_settings(store_path=store_path, legacy_path=legacy_path)

    assert result == "no_legacy_file"
    assert store_path.read_bytes() == before


def test_migrate_rejects_non_object_legacy_json(
    store_path: Path, legacy_path: Path
) -> None:
    _write_legacy(legacy_path, [1, 2])
    before = legacy_path.read_bytes()

    with pytest.raises(ValueError, match="settings file must contain a JSON object"):
        migrate_legacy_settings(store_path=store_path, legacy_path=legacy_path)

    assert legacy_path.read_bytes() == before
    assert not store_path.exists()


@pytest.mark.parametrize(
    "legacy_content",
    [
        pytest.param(b"{not-json", id="malformed-json"),
        pytest.param(b"\xff\xfe", id="non-utf8-bytes"),
    ],
)
def test_migrate_rejects_malformed_legacy_json(
    store_path: Path, legacy_path: Path, legacy_content: bytes
) -> None:
    legacy_path.parent.mkdir(parents=True, exist_ok=True)
    legacy_path.write_bytes(legacy_content)
    before = legacy_path.read_bytes()

    with pytest.raises(ValueError):
        migrate_legacy_settings(store_path=store_path, legacy_path=legacy_path)

    assert legacy_path.read_bytes() == before
    assert not store_path.exists()


@pytest.mark.parametrize(
    ("key", "value", "match"),
    [
        ("last_account_id", 7, "last_account_id must be a string"),
        ("log_level", 3, "log_level must be a string"),
        ("stay_logged_in", "yes", "stay_logged_in must be a bool"),
        ("default_download_path", 42, "default_download_path must be a string"),
        ("ask_download_location", "no", "ask_download_location must be a bool"),
        ("enable_quick_transfer", "off", "enable_quick_transfer must be a bool"),
    ],
)
def test_migrate_rejects_invalid_field_types(
    store_path: Path, legacy_path: Path, key: str, value: object, match: str
) -> None:
    _write_legacy(legacy_path, {key: value})
    before = legacy_path.read_bytes()

    with pytest.raises(ValueError, match=match):
        migrate_legacy_settings(store_path=store_path, legacy_path=legacy_path)

    assert legacy_path.read_bytes() == before
    assert not store_path.exists()


def test_migrate_reports_cleanup_failure_after_importing(
    monkeypatch: pytest.MonkeyPatch, store_path: Path, legacy_path: Path
) -> None:
    _write_legacy(legacy_path, {"log_level": "ERROR"})

    def fail_unlink(self: Path, *, missing_ok: bool = False) -> None:
        raise OSError("legacy settings file is locked")

    monkeypatch.setattr(Path, "unlink", fail_unlink)

    result = migrate_legacy_settings(store_path=store_path, legacy_path=legacy_path)

    assert result == "imported_cleanup_failed"
    assert legacy_path.exists()
    assert load_app_settings(store_path).log_level == "ERROR"
    retry = migrate_legacy_settings(store_path=store_path, legacy_path=legacy_path)
    assert retry == "skipped_db_has_settings"


def test_migrate_uses_default_store_and_legacy_paths(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    legacy_path = tmp_path / "config" / "settings.json"
    _write_legacy(legacy_path, {"log_level": "DEBUG"})
    default_store = tmp_path / "data" / "local_store.sqlite3"
    monkeypatch.setattr(local_store_module, "default_store_path", lambda: default_store)
    monkeypatch.setattr(migration_module, "legacy_settings_path", lambda: legacy_path)

    result = migrate_legacy_settings()

    assert result == "imported"
    assert not legacy_path.exists()
    assert load_app_settings(default_store).log_level == "DEBUG"


def test_migration_result_codes_are_distinct_strings() -> None:
    assert {
        migration_module.RESULT_NO_LEGACY_FILE,
        migration_module.RESULT_IMPORTED,
        migration_module.RESULT_IMPORTED_CLEANUP_FAILED,
        migration_module.RESULT_SKIPPED_DB_HAS_SETTINGS,
    } == {
        "no_legacy_file",
        "imported",
        "imported_cleanup_failed",
        "skipped_db_has_settings",
    }


def test_legacy_settings_path_matches_platformdirs_config_dir() -> None:
    assert LEGACY_SETTINGS_FILE_NAME == "settings.json"
    assert APP_NAME == "OpenWoPan"
    assert APP_AUTHOR == "OpenWoPan"
    assert legacy_settings_path() == user_config_path("OpenWoPan", "OpenWoPan") / "settings.json"
