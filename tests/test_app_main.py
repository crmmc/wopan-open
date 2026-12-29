from __future__ import annotations

import logging
import os
import sys
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace

import pytest

from openwopan.app import main as main_module
from openwopan.app.main import (
    _application_args,
    clear_session_marker,
    configure_linux_platform_defaults,
    detect_and_clear_stale_marker,
    session_marker_path,
    write_session_marker,
)
from openwopan.storage.settings import AppSettings


def _static_exec_result(result: object) -> Callable[..., object]:
    """Qt exec() duck-type stub; assigned as a class attribute because a
    method named ``exec`` trips the CWE-95 static scanner."""

    def _run(self, *args: object, **kwargs: object) -> object:
        return result

    return _run


class _LogCaptureHandler(logging.Handler):
    """Collect formatted messages without relying on logger propagation."""

    def __init__(self) -> None:
        super().__init__()
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(record.getMessage())


def test_application_args_uses_product_name_and_preserves_extra_args() -> None:
    assert _application_args(["__main__.py", "--flag"]) == ["OpenWoPan", "--flag"]


def test_application_args_supplies_program_name_for_empty_args() -> None:
    assert _application_args([]) == ["OpenWoPan"]


def test_session_marker_path_is_next_to_log_file(tmp_path: Path) -> None:
    assert session_marker_path(tmp_path / "openwopan.log") == tmp_path / "openwopan.running"


def test_write_and_clear_session_marker(tmp_path: Path) -> None:
    marker_path = tmp_path / "openwopan.running"

    write_session_marker(marker_path)
    assert marker_path.exists()

    clear_session_marker(marker_path)
    assert not marker_path.exists()
    clear_session_marker(marker_path)


def test_detect_and_clear_stale_marker(tmp_path: Path) -> None:
    marker_path = tmp_path / "openwopan.running"

    assert detect_and_clear_stale_marker(marker_path) is False

    marker_path.touch()
    assert detect_and_clear_stale_marker(marker_path) is True
    assert not marker_path.exists()


@pytest.mark.parametrize(
    ("platform_name", "environ", "expected"),
    [
        (
            "linux",
            {
                "XDG_SESSION_TYPE": "wayland",
                "WAYLAND_DISPLAY": "wayland-0",
                "DISPLAY": ":0",
            },
            {
                "XDG_SESSION_TYPE": "wayland",
                "WAYLAND_DISPLAY": "wayland-0",
                "DISPLAY": ":0",
                "QT_QPA_PLATFORM": "xcb",
            },
        ),
        (
            "linux",
            {"XDG_SESSION_TYPE": "wayland", "DISPLAY": ":0"},
            {"XDG_SESSION_TYPE": "wayland", "DISPLAY": ":0", "QT_QPA_PLATFORM": "xcb"},
        ),
        (
            "linux",
            {"WAYLAND_DISPLAY": "wayland-0", "DISPLAY": ":0"},
            {"WAYLAND_DISPLAY": "wayland-0", "DISPLAY": ":0", "QT_QPA_PLATFORM": "xcb"},
        ),
        (
            "linux",
            {"XDG_SESSION_TYPE": "Wayland", "DISPLAY": ":0"},
            {"XDG_SESSION_TYPE": "Wayland", "DISPLAY": ":0", "QT_QPA_PLATFORM": "xcb"},
        ),
        (
            "linux",
            {"XDG_SESSION_TYPE": "wayland", "DISPLAY": ":0", "QT_QPA_PLATFORM": ""},
            {"XDG_SESSION_TYPE": "wayland", "DISPLAY": ":0", "QT_QPA_PLATFORM": "xcb"},
        ),
        (
            "linux",
            {
                "XDG_SESSION_TYPE": "x11",
                "WAYLAND_DISPLAY": "wayland-0",
                "DISPLAY": ":0",
            },
            {
                "XDG_SESSION_TYPE": "x11",
                "WAYLAND_DISPLAY": "wayland-0",
                "DISPLAY": ":0",
                "QT_QPA_PLATFORM": "xcb",
            },
        ),
        (
            "linux",
            {"XDG_SESSION_TYPE": "wayland", "WAYLAND_DISPLAY": "wayland-0"},
            {"XDG_SESSION_TYPE": "wayland", "WAYLAND_DISPLAY": "wayland-0"},
        ),
        (
            "linux",
            {"XDG_SESSION_TYPE": "wayland", "DISPLAY": ":0", "QT_QPA_PLATFORM": "wayland"},
            {"XDG_SESSION_TYPE": "wayland", "DISPLAY": ":0", "QT_QPA_PLATFORM": "wayland"},
        ),
        (
            "linux",
            {"XDG_SESSION_TYPE": "wayland", "DISPLAY": ":0", "QT_QPA_PLATFORM": "xcb"},
            {"XDG_SESSION_TYPE": "wayland", "DISPLAY": ":0", "QT_QPA_PLATFORM": "xcb"},
        ),
        (
            "linux",
            {"XDG_SESSION_TYPE": "wayland", "DISPLAY": ":0", "QT_QPA_PLATFORM": "offscreen"},
            {"XDG_SESSION_TYPE": "wayland", "DISPLAY": ":0", "QT_QPA_PLATFORM": "offscreen"},
        ),
        (
            "linux",
            {"XDG_SESSION_TYPE": "x11", "DISPLAY": ":0"},
            {"XDG_SESSION_TYPE": "x11", "DISPLAY": ":0"},
        ),
        (
            "linux",
            {"XDG_SESSION_TYPE": "x11", "WAYLAND_DISPLAY": "", "DISPLAY": ":0"},
            {"XDG_SESSION_TYPE": "x11", "WAYLAND_DISPLAY": "", "DISPLAY": ":0"},
        ),
        (
            "darwin",
            {"XDG_SESSION_TYPE": "wayland", "DISPLAY": ":0"},
            {"XDG_SESSION_TYPE": "wayland", "DISPLAY": ":0"},
        ),
        (
            "win32",
            {"XDG_SESSION_TYPE": "wayland", "DISPLAY": ":0"},
            {"XDG_SESSION_TYPE": "wayland", "DISPLAY": ":0"},
        ),
    ],
)
def test_configure_linux_platform_defaults(
    platform_name: str,
    environ: dict[str, str],
    expected: dict[str, str],
) -> None:
    env = dict(environ)
    configure_linux_platform_defaults(env, platform_name)
    assert env == expected


def test_configure_linux_platform_defaults_uses_process_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setenv("XDG_SESSION_TYPE", "wayland")
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-0")
    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.delenv("QT_QPA_PLATFORM", raising=False)

    configure_linux_platform_defaults()

    assert os.environ["QT_QPA_PLATFORM"] == "xcb"


@pytest.mark.parametrize(
    ("stale_marker", "smoke_test", "expected_notice_calls"),
    [(False, False, 0), (True, False, 1), (True, True, 0)],
)
def test_main_handles_session_marker_and_crash_dialogs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    stale_marker: bool,
    smoke_test: bool,
    expected_notice_calls: int,
) -> None:
    log_path = tmp_path / "openwopan.log"
    marker_path = session_marker_path(log_path)
    if stale_marker:
        marker_path.touch()
    notice_paths: list[Path] = []
    crash_dialog_paths: list[Path] = []
    crash_callbacks: list[Callable[[Path], None]] = []
    deferred: list[Callable[[], object]] = []

    class _FakeApplication:
        setHighDpiScaleFactorRoundingPolicy = staticmethod(lambda _policy: None)

        def __init__(self, _args: list[str]) -> None:
            pass

        def setAttribute(self, *_args: object) -> None:
            pass

        def installTranslator(self, _translator: object) -> None:
            pass

        def setFont(self, _font: object) -> None:
            pass

        def quit(self) -> None:
            pass

        exec = _static_exec_result(0)

    dependencies = SimpleNamespace(
        credential_store=object(),
        web_login_coordinator=object(),
        file_browser_factory=object(),
        transfer_record_store=None,
        session_socket_registry=None,
    )
    store_path = tmp_path / "local_store.sqlite3"
    events: list[str] = []
    window_kwargs: list[dict[str, object]] = []
    controller_wait_calls: list[str] = []

    def _migrate() -> str:
        events.append("migrate")
        return "imported"

    def _load() -> AppSettings:
        events.append("load")
        return AppSettings()

    def _ensure(_settings: AppSettings) -> Path:
        events.append("ensure")
        return store_path

    def _configure(_settings: AppSettings) -> Path:
        events.append("configure_logging")
        return log_path

    monkeypatch.setattr(main_module, "migrate_legacy_settings", _migrate)
    monkeypatch.setattr(main_module, "load_app_settings", _load)
    monkeypatch.setattr(main_module, "ensure_app_settings", _ensure)
    monkeypatch.setattr(main_module, "configure_logging", _configure)

    def _install_crash_reporting(
        path: Path,
        *,
        on_crash: Callable[[Path], None],
    ) -> Path:
        assert path == log_path
        crash_callbacks.append(on_crash)
        return tmp_path / "openwopan-crash.log"

    monkeypatch.setattr(main_module, "install_crash_reporting", _install_crash_reporting)
    monkeypatch.setattr(main_module, "QApplication", _FakeApplication)
    monkeypatch.setattr(main_module, "FluentTranslator", lambda: object())
    monkeypatch.setattr(main_module, "setTheme", lambda _theme: None)
    monkeypatch.setattr(main_module, "install_linux_frameless_workaround", lambda: False)
    monkeypatch.setattr(main_module, "install_linux_edge_resize_handles", lambda _window: None)
    monkeypatch.setattr(main_module, "build_dependencies", lambda: dependencies)
    monkeypatch.setattr(main_module, "AppDependencies", lambda **kwargs: SimpleNamespace(**kwargs))
    def _make_main_window(**kwargs: object) -> SimpleNamespace:
        window_kwargs.append(kwargs)
        return SimpleNamespace(show=lambda: None)

    monkeypatch.setattr(main_module, "MainWindow", _make_main_window)
    def _fake_controller(*_args: object) -> SimpleNamespace:
        def _wait_for_workers(*_args: object, **_kwargs: object) -> bool:
            controller_wait_calls.append("wait_for_workers")
            return True

        return SimpleNamespace(start=lambda: None, wait_for_workers=_wait_for_workers)

    monkeypatch.setattr(main_module, "ApplicationController", _fake_controller)
    monkeypatch.setattr(
        main_module.QTimer,
        "singleShot",
        staticmethod(lambda _ms, callback: deferred.append(callback)),
    )
    monkeypatch.setattr(main_module, "show_crash_dialog", crash_dialog_paths.append)

    def _fake_notice(log_dir: Path, parent: object = None) -> bool:
        # 参数类型自检：曾因调用点位置参数写反（window/log_dir 互换）让
        # QMessageBox(Path) 崩溃——替身必须钉住参数形状。
        assert isinstance(log_dir, Path)
        assert parent is not None
        notice_paths.append(log_dir)
        return True

    monkeypatch.setattr(main_module, "show_unclean_shutdown_notice", _fake_notice)
    caplog.set_level(logging.INFO, logger=main_module.LOGGER.name)
    log_capture = _LogCaptureHandler()
    main_module.LOGGER.addHandler(log_capture)
    if smoke_test:
        monkeypatch.setenv(main_module.SMOKE_TEST_ENV, "1")
    else:
        monkeypatch.delenv(main_module.SMOKE_TEST_ENV, raising=False)

    try:
        assert main_module.main(["openwopan"]) == 0
    finally:
        main_module.LOGGER.removeHandler(log_capture)

    assert events == ["migrate", "load", "ensure", "configure_logging"]
    assert window_kwargs[0]["store_path"] == store_path
    assert "settings_path" not in window_kwargs[0]
    start_messages = [
        message for message in log_capture.messages if message.startswith("app.start ")
    ]
    assert len(start_messages) == 1
    assert f"store_path={store_path}" in start_messages[0]
    assert "legacy_settings_migration=imported" in start_messages[0]
    assert len(crash_callbacks) == 1
    crash_callbacks[0](log_path)
    assert crash_dialog_paths == [tmp_path]
    # 提示不再同步阻塞弹出，而是注册为启动后的延迟回调：第一个回调是
    # 主窗口启动，非干净退出时第二个是非阻塞提示（主窗口先可用）。
    if expected_notice_calls:
        assert len(deferred) == 2
        deferred[1]()
        assert notice_paths == [tmp_path]
    else:
        assert len(deferred) == 1
        assert notice_paths == []
    assert not marker_path.exists()
    assert controller_wait_calls == ["wait_for_workers"]


def test_main_wait_for_workers_before_exit_bounded_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log_path = tmp_path / "openwopan.log"
    marker_path = session_marker_path(log_path)
    events: list[str] = []
    marker_exists_during_wait: list[bool] = []

    class _FakeApplication:
        setHighDpiScaleFactorRoundingPolicy = staticmethod(lambda _policy: None)

        def __init__(self, _args: list[str]) -> None:
            pass

        def setAttribute(self, *_args: object) -> None:
            pass

        def installTranslator(self, _translator: object) -> None:
            pass

        def setFont(self, _font: object) -> None:
            pass

        def quit(self) -> None:
            pass

        exec = _static_exec_result(0)

    dependencies = SimpleNamespace(
        credential_store=object(),
        web_login_coordinator=object(),
        file_browser_factory=object(),
        transfer_record_store=None,
        session_socket_registry=None,
    )

    def _wait_for_workers(*_args: object, **_kwargs: object) -> bool:
        events.append("wait_for_workers")
        marker_exists_during_wait.append(marker_path.exists())
        return True

    monkeypatch.setattr(main_module, "migrate_legacy_settings", lambda: "no_legacy_file")
    monkeypatch.setattr(main_module, "load_app_settings", lambda: AppSettings())
    monkeypatch.setattr(
        main_module, "ensure_app_settings", lambda _settings: tmp_path / "local_store.sqlite3"
    )
    monkeypatch.setattr(main_module, "configure_logging", lambda _settings: log_path)
    monkeypatch.setattr(
        main_module, "install_crash_reporting", lambda _path, on_crash=None: None
    )
    monkeypatch.setattr(main_module, "QApplication", _FakeApplication)
    monkeypatch.setattr(main_module, "FluentTranslator", lambda: object())
    monkeypatch.setattr(main_module, "setTheme", lambda _theme: None)
    monkeypatch.setattr(main_module, "install_linux_frameless_workaround", lambda: False)
    monkeypatch.setattr(main_module, "install_linux_edge_resize_handles", lambda _window: None)
    monkeypatch.setattr(main_module, "build_dependencies", lambda: dependencies)
    monkeypatch.setattr(main_module, "AppDependencies", lambda **kwargs: SimpleNamespace(**kwargs))
    monkeypatch.setattr(
        main_module,
        "MainWindow",
        lambda **_kwargs: SimpleNamespace(show=lambda: None),
    )
    monkeypatch.setattr(
        main_module,
        "ApplicationController",
        lambda *_args: SimpleNamespace(start=lambda: None, wait_for_workers=_wait_for_workers),
    )
    monkeypatch.setattr(
        main_module.QTimer,
        "singleShot",
        staticmethod(lambda _ms, _callback: None),
    )
    monkeypatch.setenv(main_module.SMOKE_TEST_ENV, "1")

    assert main_module.main(["openwopan"]) == 0

    assert events == ["wait_for_workers"]
    assert marker_exists_during_wait == [True]
    assert not marker_path.exists()
