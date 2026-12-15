"""T10 F3/F4: close races, interleaved login windows, first-window timing."""

from __future__ import annotations

import threading

import pytest
import shiboken6
from lifecycle_doubles import (
    BlockingRestore,
    FakeLifecycleBrowser,
    make_controller,
    pump_until,
)
from PySide6.QtCore import QCoreApplication, QEvent
from PySide6.QtWidgets import QApplication

from openwopan.auth.session import AuthSession
from openwopan.auth.web_login import RestoredWebLogin
from openwopan.ui.main_window import MainWindow


def test_duplicate_close_reuses_one_coordinator(qapp: QApplication) -> None:
    browser = FakeLifecycleBrowser()
    window = MainWindow(browser)
    gate = threading.Event()
    started = threading.Event()

    def block() -> None:
        started.set()
        gate.wait(5)

    assert window._tasks.run(
        "close-block",
        block,
        on_succeeded=lambda _result: None,
        on_failed=lambda _message: None,
        on_login_required=lambda _message: None,
    )
    assert pump_until(qapp, started.is_set)
    completions: list[bool] = []
    original_complete = window._complete_close

    def count_complete() -> None:
        completions.append(True)
        original_complete()

    window._complete_close = count_complete  # type: ignore[method-assign]
    try:
        window.close()
        coordinator = window._shutdown
        assert coordinator is not None
        window.close()
        assert window._shutdown is coordinator
        assert pump_until(qapp, lambda: len(browser.close_calls) == 2)
        window.close()
        assert window._shutdown is coordinator
        assert len(browser.close_calls) == 2

        gate.set()
        assert pump_until(qapp, lambda: window._shutdown_complete)
        qapp.processEvents()
        assert completions == [True]
        assert window._tasks.active_count() == 0
    finally:
        gate.set()


def test_finish_after_external_destroy_does_not_emit_runtime_error(
    qapp: QApplication, capsys: pytest.CaptureFixture[str]
) -> None:
    browser = FakeLifecycleBrowser()
    browser.active_transfers = True
    window = MainWindow(browser)
    window.close()
    coordinator = window._shutdown
    assert coordinator is not None
    qapp.processEvents()

    window.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    qapp.processEvents()
    assert shiboken6.isValid(window) is False

    coordinator._finish(False)  # type: ignore[attr-defined]
    qapp.processEvents()
    err = capsys.readouterr().err
    assert "RuntimeError" not in err
    assert "Error calling Python override" not in err
    assert coordinator.is_finished() is True


def test_login_window_finish_during_main_close_quits_once(qapp: QApplication) -> None:
    quit_calls: list[str] = []
    window = MainWindow()
    controller, login = make_controller(
        window, BlockingRestore(None), lambda: quit_calls.append("quit")
    )
    controller.prompt_login()
    assert window.isVisible() is False
    assert login.shown is True

    window.close()
    assert window._shutdown is not None
    login.finished.emit(0)
    login.finished.emit(0)

    assert pump_until(qapp, lambda: window._shutdown_complete)
    qapp.processEvents()
    assert quit_calls == ["quit"]


def test_login_close_before_main_close_quits_once(qapp: QApplication) -> None:
    quit_calls: list[str] = []
    window = MainWindow()
    controller, login = make_controller(
        window, BlockingRestore(None), lambda: quit_calls.append("quit")
    )
    controller.prompt_login()
    login.finished.emit(0)
    window.close()

    assert pump_until(qapp, lambda: window._shutdown_complete)
    qapp.processEvents()
    assert quit_calls == ["quit"]


def test_restore_success_shows_main_without_login_window(qapp: QApplication) -> None:
    restored = RestoredWebLogin(
        session=AuthSession(account_id="restored-account", display_name="Restored"),
        cookie_header="cookie-header",
    )
    coordinator = BlockingRestore(restored)
    window = MainWindow()
    controller, login = make_controller(window, coordinator)
    controller.start()
    try:
        assert pump_until(qapp, coordinator.entered.is_set, 2.0)
        assert window.isVisible() is True
        assert login.shown is False
    finally:
        coordinator.release.set()
    assert pump_until(qapp, lambda: controller._restore_thread is None)
    assert window.auth_session() == restored.session
    assert window.isVisible() is True
    assert login.shown is False
    window.close()
    assert pump_until(qapp, lambda: window._shutdown_complete)
