"""One-shot import of the legacy ``settings.json`` into the local store.

Self-contained on purpose: once every installation is migrated this module can
be deleted as a unit together with its single call site in ``app/main.py``.
No other module may import it.
"""

from __future__ import annotations

import json
from pathlib import Path

from platformdirs import user_config_path

from openwopan.storage import settings as settings_module
from openwopan.storage.local_store import APP_AUTHOR, APP_NAME, LocalStore

LEGACY_SETTINGS_FILE_NAME = "settings.json"
RESULT_NO_LEGACY_FILE = "no_legacy_file"
RESULT_IMPORTED = "imported"
RESULT_IMPORTED_CLEANUP_FAILED = "imported_cleanup_failed"
RESULT_SKIPPED_DB_HAS_SETTINGS = "skipped_db_has_settings"


def legacy_settings_path() -> Path:
    """Return the legacy JSON settings file path."""
    return user_config_path(APP_NAME, APP_AUTHOR) / LEGACY_SETTINGS_FILE_NAME


def migrate_legacy_settings(
    store_path: Path | None = None,
    legacy_path: Path | None = None,
) -> str:
    """Import the legacy settings file into the local store, then delete it.

    Returns one of the four module result strings. An invalid legacy file
    raises ``ValueError`` and leaves both the file and the store untouched.
    """
    source_path = legacy_path or legacy_settings_path()
    if not source_path.exists():
        return RESULT_NO_LEGACY_FILE
    store = LocalStore(store_path)
    if store.has_settings():
        return RESULT_SKIPPED_DB_HAS_SETTINGS
    with source_path.open("r", encoding="utf-8") as file:
        raw = json.load(file)
    if not isinstance(raw, dict):
        raise ValueError("settings file must contain a JSON object")
    validated = settings_module._read_app_settings(raw)
    store.write_settings(settings_module._settings_to_dict(validated))
    try:
        source_path.unlink(missing_ok=True)
    except OSError:
        return RESULT_IMPORTED_CLEANUP_FAILED
    return RESULT_IMPORTED
