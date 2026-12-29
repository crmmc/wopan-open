from __future__ import annotations

import logging
import os
import platform
import sys
from collections.abc import MutableMapping, Sequence
from pathlib import Path
from typing import Any, cast

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QFont
from PySide6.QtWidgets import QApplication
from qfluentwidgets import FluentTranslator, Theme, setTheme
from qfluentwidgets.common import style_sheet as fluent_style_sheet
from qfluentwidgets.common.config import QT_VERSION
from qfluentwidgets.components.widgets import menu as fluent_menu

from openwopan.app.bootstrap import AppDependencies, build_dependencies
from openwopan.app.controller import (
    ApplicationController,
    LoginWindowBoundary,
    MainWindowBoundary,
)
from openwopan.app.logging_config import configure_logging, install_crash_reporting
from openwopan.storage.legacy_settings_migration import migrate_legacy_settings
from openwopan.storage.settings import (
    APP_NAME,
    ensure_app_settings,
    load_app_settings,
    resolve_log_level,
)
from openwopan.ui.crash_dialog import show_crash_dialog, show_unclean_shutdown_notice
from openwopan.ui.linux_compat import (
    install_linux_edge_resize_handles,
    install_linux_frameless_workaround,
)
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


# qfluentwidgets 在 Windows + Qt >= 6.8 上给控件设置样式时直接调用
# widget.setStyle(QStyleFactory.create("windowsvista"))（菜单用 "fusion"），
# 不保留返回的 QStyle 引用。PySide6 把该返回值视为 Python 所有，临时包装
# 对象回收时 C++ QStyle 随之 delete，而控件仍持有悬空指针；之后任何样式
# 查询（如 QTableView.sizeHintForColumn → initViewItemOption → styleHint）
# 都会访问已释放内存导致 0xC0000005。这里换成保留实例的工厂，样式随进程存活。
_retained_fluent_styles: list[Any] = []


class _RetainingStyleFactory:
    """Proxy around QStyleFactory that keeps every created style alive."""

    def __init__(self, factory: Any) -> None:
        self._factory = factory

    def create(self, *args: Any, **kwargs: Any) -> Any:
        style = self._factory.create(*args, **kwargs)
        _retained_fluent_styles.append(style)
        return style

    def __getattr__(self, name: str) -> Any:
        return getattr(self._factory, name)


def configure_linux_platform_defaults(
    environ: MutableMapping[str, str] | None = None,
    platform_name: str | None = None,
) -> None:
    """Default Linux Wayland sessions to XWayland unless QT_QPA_PLATFORM is set."""
    env = os.environ if environ is None else environ
    current_platform = sys.platform if platform_name is None else platform_name
    if not current_platform.startswith("linux") or env.get("QT_QPA_PLATFORM"):
        return
    wayland_session = env.get("XDG_SESSION_TYPE", "").lower() == "wayland"
    if not wayland_session and not env.get("WAYLAND_DISPLAY"):
        return
    if not env.get("DISPLAY"):
        return
    env["QT_QPA_PLATFORM"] = "xcb"


def _retain_fluent_style_instances() -> None:
    """Keep qfluentwidgets' per-widget QStyle instances alive on Windows."""
    if sys.platform != "win32" or QT_VERSION < (6, 8, 0):
        return
    fluent_style_sheet.QStyleFactory = _RetainingStyleFactory(
        fluent_style_sheet.QStyleFactory
    )
    fluent_menu.QStyleFactory = _RetainingStyleFactory(fluent_menu.QStyleFactory)


def main(argv: Sequence[str] | None = None) -> int:
    """Start the OpenWoPan desktop application."""
    migration_result = migrate_legacy_settings()
    settings = load_app_settings()
    store_path = ensure_app_settings(settings)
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
    configure_linux_platform_defaults()
    linux_frameless_workaround = install_linux_frameless_workaround()
    LOGGER.info(
        "app.start log_level=%s store_path=%s log_path=%s crash_log_path=%s "
        "legacy_settings_migration=%s qt_qpa_platform=%s linux_frameless_workaround=%s",
        resolve_log_level(settings),
        store_path,
        log_path,
        crash_log_path,
        migration_result,
        os.environ.get("QT_QPA_PLATFORM", ""),
        linux_frameless_workaround,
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
    _retain_fluent_style_instances()

    dependencies = build_dependencies()
    dependencies = AppDependencies(
        credential_store=dependencies.credential_store,
        web_login_coordinator=dependencies.web_login_coordinator,
        file_browser_factory=dependencies.file_browser_factory,
        settings=settings,
        transfer_record_store=dependencies.transfer_record_store,
        session_socket_registry=dependencies.session_socket_registry,
    )
    window = MainWindow(
        settings=settings,
        store_path=store_path,
        log_path=log_path,
        transfer_record_store=dependencies.transfer_record_store,
    )
    # Local binding keeps the resize handles alive until app.exec() returns.
    linux_resize_handles = install_linux_edge_resize_handles(window)
    if linux_resize_handles is not None:
        LOGGER.info("app.linux_edge_resize_handles installed=true")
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
        controller.wait_for_workers()
        clear_session_marker(marker_path)


if __name__ == "__main__":
    raise SystemExit(main())
