from __future__ import annotations

import contextlib
import sqlite3
from pathlib import Path

import pytest

from openwopan.storage import local_store as local_store_module
from openwopan.storage import settings as settings_module
from openwopan.storage.local_store import LocalStore, default_store_path
from openwopan.storage.settings import (
    LOG_LEVEL_ENV,
    AppSettings,
    ensure_app_settings,
    load_app_settings,
    resolve_log_level,
    save_app_settings,
)


def test_default_store_path_points_at_local_store_database() -> None:
    assert default_store_path().name == "local_store.sqlite3"


def test_load_app_settings_defaults_when_store_missing(tmp_path: Path) -> None:
    store_path = tmp_path / "nested" / "local_store.sqlite3"

    loaded = load_app_settings(store_path)

    assert loaded == AppSettings()
    assert not store_path.exists()
    assert not store_path.parent.exists()


def test_load_app_settings_roundtrip(tmp_path: Path) -> None:
    store_path = tmp_path / "local_store.sqlite3"
    original = AppSettings(
        last_account_id="user-1",
        log_level="debug",
        stay_logged_in=False,
        default_download_path=tmp_path / "downloads",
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

    saved = save_app_settings(original, store_path)
    loaded = load_app_settings(store_path)

    assert saved == store_path
    assert store_path.exists()
    assert loaded == original
    assert AppSettings().enable_quick_transfer is True  # 秒传默认开启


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
def test_load_app_settings_rejects_invalid_types(
    tmp_path: Path, key: str, value: object, match: str
) -> None:
    store_path = tmp_path / "local_store.sqlite3"
    LocalStore(store_path, machine_id="test-machine").write_settings({key: value})

    with pytest.raises(ValueError, match=match):
        load_app_settings(store_path)


def test_load_app_settings_rejects_corrupted_stored_value(tmp_path: Path) -> None:
    store_path = tmp_path / "local_store.sqlite3"
    save_app_settings(AppSettings(), store_path)
    with contextlib.closing(sqlite3.connect(store_path)) as connection:
        connection.execute(
            "UPDATE settings SET value = ? WHERE key = ?", ("{not-json", "log_level")
        )
        connection.commit()

    with pytest.raises(ValueError, match="stored setting value is not valid JSON"):
        load_app_settings(store_path)


def test_settings_to_dict_covers_all_settings_keys(tmp_path: Path) -> None:
    raw = settings_module._settings_to_dict(AppSettings(default_download_path=tmp_path))

    assert raw == {
        "last_account_id": None,
        "log_level": "INFO",
        "stay_logged_in": True,
        "default_download_path": str(tmp_path),
        "ask_download_location": True,
        "max_download_threads": 8,
        "max_upload_threads": 4,
        "max_concurrent_downloads": 4,
        "max_concurrent_uploads": 3,
        "retry_max_attempts": 3,
        "upload_part_size_mb": 5,
        "download_part_size_mb": 5,
        "download_part_mode": "auto",
        "enable_quick_transfer": True,
    }


def test_settings_facade_falls_back_to_default_store_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    default_path = tmp_path / "default" / "local_store.sqlite3"

    def fake_default_store_path() -> Path:
        return default_path

    monkeypatch.setattr(local_store_module, "default_store_path", fake_default_store_path)
    monkeypatch.setattr(settings_module, "default_store_path", fake_default_store_path)

    assert load_app_settings() == AppSettings()
    assert not default_path.exists()

    assert save_app_settings(AppSettings(log_level="WARNING")) == default_path
    assert load_app_settings().log_level == "WARNING"

    assert ensure_app_settings(AppSettings(log_level="DEBUG")) == default_path
    assert load_app_settings().log_level == "WARNING"


def test_resolve_log_level_defaults_to_saved_level() -> None:
    assert resolve_log_level(AppSettings(log_level="WARNING"), {}) == "WARNING"


def test_resolve_log_level_reads_process_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(LOG_LEVEL_ENV, "error")

    assert resolve_log_level(AppSettings(log_level="INFO")) == "ERROR"


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("debug", "DEBUG"),
        ("  Debug  ", "DEBUG"),
        ("", "INFO"),
        ("   ", "INFO"),
        ("VERBOSE", "INFO"),
    ],
)
def test_resolve_log_level_normalizes_and_ignores_unknown_values(
    value: str, expected: str
) -> None:
    settings = AppSettings(log_level="INFO")

    assert resolve_log_level(settings, {LOG_LEVEL_ENV: value}) == expected


def test_resolve_log_level_does_not_mutate_settings() -> None:
    settings = AppSettings(log_level="INFO")

    assert resolve_log_level(settings, {LOG_LEVEL_ENV: "DEBUG"}) == "DEBUG"
    assert settings.log_level == "INFO"


def test_ensure_app_settings_keeps_existing_settings(tmp_path: Path) -> None:
    path = tmp_path / "local_store.sqlite3"
    saved = save_app_settings(AppSettings(log_level="WARNING"), path)

    ensured = ensure_app_settings(AppSettings(), path)

    assert ensured == path == saved
    assert path.exists()
    assert load_app_settings(path).log_level == "WARNING"


def test_ensure_app_settings_creates_missing_settings(tmp_path: Path) -> None:
    path = tmp_path / "nested" / "local_store.sqlite3"

    ensured = ensure_app_settings(AppSettings(), path)

    assert ensured == path
    assert path.exists()
    assert load_app_settings(path) == AppSettings()


@pytest.mark.parametrize(
    ("value", "default", "expected"),
    [
        (None, 5, 5),
        (1.5, 5, 5),
        ("abc", 5, 5),
        ("3", 5, 3),
        (2, 5, 2),
    ],
)
def test_bounded_int_normalizes_values(value: object, default: int, expected: int) -> None:
    assert settings_module._bounded_int(value, default, 1, 5) == expected


def test_app_settings_validates_field_types() -> None:
    with pytest.raises(ValueError, match="ask_download_location"):
        AppSettings(ask_download_location="yes")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="enable_quick_transfer"):
        AppSettings(enable_quick_transfer="yes")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="default_download_path"):
        AppSettings(default_download_path="/not/a/path")  # type: ignore[arg-type]
