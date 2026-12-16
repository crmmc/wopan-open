from __future__ import annotations

import logging
import os
import platform
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import cast

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QFont
from PySide6.QtWidgets import QApplication
from qfluentwidgets import FluentTranslator, Theme, setTheme

from openwopan.app.bootstrap import AppDependencies, build_dependencies
from openwopan.app.controller import (
    ApplicationController,
    LoginWindowBoundary,
    MainWindowBoundary,
)
from openwopan.app.logging_config import configure_logging, install_crash_reporting
from openwopan.storage.settings import APP_NAME, ensure_app_settings_file, load_app_settings
from openwopan.ui.crash_dialog import show_crash_dialog, show_unclean_shutdown_notice
from openwopan.ui.login_window import LoginWindow
from openwopan.ui.main_window import MainWindow

SMOKE_TEST_ENV = "OPENWOPAN_SMOKE_TEST"
LOGGER = logging.getLogger(__name__)


def _build_login_window() -> LoginWindowBoundary:
    return cast(LoginWindowBoundary, LoginWindow())


def _application_args(argv: Sequence[str] | None) -> list[str]:
    args = list(argv) if argv is not None else list(sys.argv)
    # macOS 应用菜单（About/Hide/Quit）用 argv[0] 基名作应用名；
    # python -m openwopan 时 argv[0] 是 __main__.py，统一替换为产品名。
    return [APP_NAME, *args[1:]]


def session_marker_path(log_path: Path) -> Path:
    return log_path.parent / "openwopan.running"


def write_session_marker(path: Path) -> None:
    path.write_text("", encoding="utf-8")


def clear_session_marker(path: Path) -> None:
    path.unlink(missing_ok=True)


def detect_and_clear_stale_marker(path: Path) -> bool:
    if not path.exists():
        return False
    clear_session_marker(path)
    return True


def _show_crash_dialog_for_log(log_path: Path) -> None:
    show_crash_dialog(log_path.parent)


def main(argv: Sequence[str] | None = None) -> int:
    """Start the OpenWoPan desktop application."""
    settings = load_app_settings()
    settings_path = ensure_app_settings_file(settings)
    log_path = configure_logging(settings)
    marker_path = session_marker_path(log_path)
    unclean_previous_session = detect_and_clear_stale_marker(marker_path)
    if unclean_previous_session:
        LOGGER.warning("app.start.unclean_previous_session")
    crash_log_path = install_crash_reporting(
        log_path,
        on_crash=_show_crash_dialog_for_log,
    )
    write_session_marker(marker_path)
    LOGGER.info(
        "app.start log_level=%s settings_path=%s log_path=%s crash_log_path=%s",
        settings.log_level,
        settings_path,
        log_path,
        crash_log_path,
    )

    QApplication.setHighDpiScaleFactorRoundingPolicy(
        Qt.HighDpiScaleFactorRoundingPolicy.PassThrough
    )
    app = QApplication(_application_args(argv))
    app.setAttribute(Qt.ApplicationAttribute.AA_DontCreateNativeWidgetSiblings)
    if platform.system() == "Darwin":
        font = QFont("PingFang SC")
        font.insertSubstitution("Segoe UI", "PingFang SC")
        font.insertSubstitution("Segoe UI Semibold", "PingFang SC")
        app.setFont(font)
    app.installTranslator(FluentTranslator())
    setTheme(Theme.LIGHT)

    dependencies = build_dependencies()
    dependencies = AppDependencies(
        credential_store=dependencies.credential_store,
        web_login_coordinator=dependencies.web_login_coordinator,
        file_browser_factory=dependencies.file_browser_factory,
        settings=settings,
        transfer_record_store=dependencies.transfer_record_store,
    )
    window = MainWindow(
        settings=settings,
        settings_path=settings_path,
        log_path=log_path,
        transfer_record_store=dependencies.transfer_record_store,
    )
    controller = ApplicationController(
        dependencies, cast(MainWindowBoundary, window), _build_login_window, app.quit
    )

    is_smoke_test = os.environ.get(SMOKE_TEST_ENV) == "1"
    if is_smoke_test:
        QTimer.singleShot(0, app.quit)
    else:
        # First window paints in the login placeholder state before any
        # remote validation result is required.
        window.show()
        QTimer.singleShot(0, controller.start)
        if unclean_previous_session:
            # 注册顺序即触发顺序：主窗口先显示，提示随后非阻塞浮出——
            # 关闭提示只关闭提示本身，绝不阻断程序正常使用。
            # 关键字传参：曾因位置参数写反（window/log_dir 互换）导致
            # QMessageBox(Path) 崩溃，关键字让这类互换不可能发生。
            QTimer.singleShot(
                0,
                lambda: show_unclean_shutdown_notice(
                    log_dir=log_path.parent, parent=window
                ),
            )

    try:
        return int(app.exec())
    finally:
        clear_session_marker(marker_path)


if __name__ == "__main__":
    raise SystemExit(main())
