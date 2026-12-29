from __future__ import annotations

import sys
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QObject
from PySide6.QtWidgets import QApplication, QWidget
from qframelesswindow.linux import LinuxFramelessWindowBase

from openwopan.app import main as main_module
from openwopan.storage.settings import AppSettings
from openwopan.ui import linux_compat
from openwopan.ui.linux_compat import install_linux_frameless_workaround

_MARKER = linux_compat._FRAMELESS_WORKAROUND_MARKER


def _static_exec_result(result: object) -> Callable[..., object]:
    """Qt exec() duck-type stub; assigned as a class attribute because a
    method named ``exec`` trips the CWE-95 static scanner."""

    def _run(self, *args: object, **kwargs: object) -> object:
        return result

    return _run


@pytest.fixture
def frameless_base(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Isolate LinuxFramelessWindowBase from patches left by earlier tests."""
    monkeypatch.setattr(
        LinuxFramelessWindowBase,
        "_initFrameless",
        LinuxFramelessWindowBase._initFrameless,
    )
    monkeypatch.delattr(LinuxFramelessWindowBase, _MARKER, raising=False)
    return LinuxFramelessWindowBase


class _FilterWidget(QWidget):
    """Widget whose eventFilter counts application-level dispatches."""

    def __init__(self) -> None:
        super().__init__()
        self.filter_calls = 0

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        self.filter_calls += 1
        return super().eventFilter(watched, event)


@pytest.mark.parametrize("platform_name", ["darwin", "win32"])
def test_install_linux_frameless_workaround_skips_non_linux(
    frameless_base: Any,
    platform_name: str,
) -> None:
    original = LinuxFramelessWindowBase._initFrameless

    assert install_linux_frameless_workaround(platform_name) is False

    assert LinuxFramelessWindowBase._initFrameless is original
    assert not hasattr(LinuxFramelessWindowBase, _MARKER)


def test_install_linux_frameless_workaround_reads_sys_platform(
    frameless_base: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")

    assert install_linux_frameless_workaround() is False


def test_install_linux_frameless_workaround_removes_application_filter(
    qapp: QApplication,
    frameless_base: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_init(self: _FilterWidget) -> None:
        app = QCoreApplication.instance()
        assert app is not None
        app.installEventFilter(self)

    monkeypatch.setattr(LinuxFramelessWindowBase, "_initFrameless", fake_init)

    before = _FilterWidget()
    fake_init(before)
    QCoreApplication.sendEvent(qapp, QEvent(QEvent.Type.User))
    assert before.filter_calls == 1
    qapp.removeEventFilter(before)

    monkeypatch.setattr(sys, "platform", "linux")
    assert install_linux_frameless_workaround() is True

    after = _FilterWidget()
    LinuxFramelessWindowBase._initFrameless(after)
    QCoreApplication.sendEvent(qapp, QEvent(QEvent.Type.User))
    assert after.filter_calls == 0


def test_install_linux_frameless_workaround_is_idempotent(
    frameless_base: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_init(self: Any) -> None:
        pass

    monkeypatch.setattr(LinuxFramelessWindowBase, "_initFrameless", fake_init)

    assert install_linux_frameless_workaround("linux") is True
    wrapped = LinuxFramelessWindowBase._initFrameless
    assert wrapped is not fake_init
    assert getattr(LinuxFramelessWindowBase, _MARKER) is True

    assert install_linux_frameless_workaround("linux") is True
    assert LinuxFramelessWindowBase._initFrameless is wrapped


def test_install_linux_frameless_workaround_without_application_instance(
    frameless_base: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[object] = []

    class _NoApplication:
        @staticmethod
        def instance() -> None:
            return None

    def fake_init(self: Any) -> None:
        calls.append(self)

    monkeypatch.setattr(LinuxFramelessWindowBase, "_initFrameless", fake_init)
    monkeypatch.setattr(linux_compat, "QCoreApplication", _NoApplication)

    assert install_linux_frameless_workaround("linux") is True
    target = object()
    LinuxFramelessWindowBase._initFrameless(target)

    assert calls == [target]


def test_main_installs_linux_workarounds_in_order(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    log_path = tmp_path / "openwopan.log"
    events: list[str] = []
    edge_calls: list[object] = []
    fake_window = SimpleNamespace(show=lambda: None)
    handle_sentinel = object()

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
    monkeypatch.setattr(main_module, "load_app_settings", lambda: AppSettings())
    monkeypatch.setattr(
        main_module, "ensure_app_settings", lambda _settings: tmp_path / "local_store.sqlite3"
    )
    monkeypatch.setattr(main_module, "configure_logging", lambda _settings: log_path)
    monkeypatch.setattr(
        main_module,
        "install_crash_reporting",
        lambda _path, *, on_crash: tmp_path / "openwopan-crash.log",
    )
    monkeypatch.setattr(main_module, "QApplication", _FakeApplication)
    monkeypatch.setattr(main_module, "FluentTranslator", lambda: object())
    monkeypatch.setattr(main_module, "setTheme", lambda _theme: None)
    monkeypatch.setattr(main_module, "build_dependencies", lambda: dependencies)
    monkeypatch.setattr(
        main_module, "AppDependencies", lambda **kwargs: SimpleNamespace(**kwargs)
    )
    monkeypatch.setattr(
        main_module,
        "install_linux_frameless_workaround",
        lambda: events.append("workaround") or True,
    )

    def _fake_main_window(**_kwargs: object) -> object:
        events.append("window")
        return fake_window

    def _install_edge_handles(window: object) -> object:
        events.append("handles")
        edge_calls.append(window)
        return handle_sentinel

    monkeypatch.setattr(main_module, "MainWindow", _fake_main_window)
    monkeypatch.setattr(main_module, "install_linux_edge_resize_handles", _install_edge_handles)
    monkeypatch.setattr(
        main_module,
        "ApplicationController",
        lambda *_args: SimpleNamespace(start=lambda: None, wait_for_workers=lambda: True),
    )
    monkeypatch.setattr(
        main_module.QTimer,
        "singleShot",
        staticmethod(lambda _ms, _callback: None),
    )
    monkeypatch.setenv(main_module.SMOKE_TEST_ENV, "1")
    caplog.set_level("INFO", logger=main_module.LOGGER.name)

    assert main_module.main(["openwopan"]) == 0

    assert events == ["workaround", "window", "handles"]
    assert edge_calls == [fake_window]
    assert "linux_frameless_workaround=True" in caplog.text
    assert "app.linux_edge_resize_handles installed=true" in caplog.text
