"""T10 controller lifecycle edges: close token, duplicate start, stale failure."""

from __future__ import annotations

import logging

import pytest
from lifecycle_doubles import BlockingRestore, make_controller, pump_until
from PySide6.QtCore import QThread
from PySide6.QtWidgets import QApplication

from openwopan.app.controller import ControllerOperationWorker
from openwopan.auth.session import AuthSession
from openwopan.auth.web_login import RestoredWebLogin
from openwopan.ui.main_window import MainWindow


class _CountingBlockingRestore(BlockingRestore):
    def __init__(self, result: object) -> None:
        super().__init__(result)
        self.calls = 0

    def restore_last_session(self) -> object:
        self.calls += 1
        return super().restore_last_session()


def test_stop_accepting_is_idempotent_and_logout_is_rejected_once_closing(
    qapp: QApplication, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger="openwopan.app.controller")
    window = MainWindow()
    controller, login = make_controller(window, BlockingRestore(None))

    controller.stop_accepting()
    generation = controller._session_generation
    controller.stop_accepting()
    assert controller._session_generation == generation
    assert caplog.text.count("controller.stop_accepting") == 1

    controller.logout()
    assert "controller.logout.rejected_closing" in caplog.text
    assert controller._session_generation == generation
    assert login.shown is False
    assert window.auth_session() is None


def test_start_while_restore_running_is_ignored(
    qapp: QApplication, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger="openwopan.app.controller")
    restored = RestoredWebLogin(
        session=AuthSession(account_id="restored-account"),
        cookie_header="cookie-header",
    )
    coordinator = _CountingBlockingRestore(restored)
    window = MainWindow()
    controller, login = make_controller(window, coordinator)
    controller.start()
    try:
        assert pump_until(qapp, coordinator.entered.is_set, 2.0)
        controller.start()
        assert coordinator.calls == 1
        assert "controller.restore.already_running" in caplog.text
    finally:
        coordinator.release.set()
    assert pump_until(qapp, lambda: controller._restore_thread is None)
    assert window.auth_session() == restored.session
    assert login.shown is False
    window.close()
    assert pump_until(qapp, lambda: window._shutdown_complete)


def test_late_restore_failure_after_close_token_is_dropped(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="openwopan.app.controller")
    window = MainWindow()
    controller, login = make_controller(window, BlockingRestore(None))
    worker = ControllerOperationWorker(lambda: ("failed", None, None))
    worker.session_generation = controller._session_generation
    controller.stop_accepting()
    monkeypatch.setattr(controller, "sender", lambda: worker)

    controller._on_restore_failed()

    assert "controller.restore.stale_result" in caplog.text
    assert "controller.restore.failed" not in caplog.text
    assert login.shown is False
    assert window.auth_session() is None


def test_restore_finished_foreign_sender_keeps_current_references(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    window = MainWindow()
    controller, _login = make_controller(window, BlockingRestore(None))
    current_thread = QThread()
    current_worker = ControllerOperationWorker(lambda: None)
    controller._restore_thread = current_thread
    controller._restore_worker = current_worker
    monkeypatch.setattr(controller, "sender", lambda: object())

    controller._on_restore_finished()

    assert controller._restore_thread is current_thread
    assert controller._restore_worker is current_worker
    controller._restore_thread = None
    controller._restore_worker = None
    current_thread.deleteLater()
