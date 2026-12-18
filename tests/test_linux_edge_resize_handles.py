from __future__ import annotations

import sys
from typing import Any

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QObject, QPointF, QRect, Qt
from PySide6.QtGui import QMouseEvent
from PySide6.QtWidgets import QApplication, QWidget

from openwopan.ui import linux_compat
from openwopan.ui.linux_compat import (
    LinuxEdgeResizeHandles,
    install_linux_edge_resize_handles,
)


class _FakeWindowHandle:
    def __init__(self) -> None:
        self.resize_calls: list[Qt.Edge] = []

    def startSystemResize(self, edges: Qt.Edge) -> bool:
        self.resize_calls.append(edges)
        return True


class _FakeWindow(QWidget):
    def __init__(self, width: int = 900, height: int = 600) -> None:
        super().__init__()
        self.resize(width, height)
        self.handle: _FakeWindowHandle | None = _FakeWindowHandle()
        self.maximized = False
        self.full_screen = False
        self.install_filter_calls: list[QObject] = []

    def windowHandle(self) -> _FakeWindowHandle | None:
        return self.handle

    def isMaximized(self) -> bool:
        return self.maximized

    def isFullScreen(self) -> bool:
        return self.full_screen

    def installEventFilter(self, watched: QObject) -> None:
        self.install_filter_calls.append(watched)
        super().installEventFilter(watched)


def _handle_with(manager: LinuxEdgeResizeHandles, edges: Qt.Edge) -> Any:
    return next(handle for handle in manager.handles if handle._edges == edges)


def _press_handle(handle: QWidget, button: Qt.MouseButton) -> QMouseEvent:
    event = QMouseEvent(
        QEvent.Type.MouseButtonPress,
        QPointF(1, 1),
        QPointF(1, 1),
        button,
        button,
        Qt.KeyboardModifier.NoModifier,
    )
    QCoreApplication.sendEvent(handle, event)
    return event


@pytest.mark.parametrize("platform_name", ["darwin", "win32"])
def test_install_linux_edge_resize_handles_skips_non_linux(
    qapp: QApplication,
    platform_name: str,
) -> None:
    window = _FakeWindow()

    assert install_linux_edge_resize_handles(window, platform_name) is None

    assert window.findChildren(QWidget) == []
    assert window.install_filter_calls == []


def test_install_linux_edge_resize_handles_reads_sys_platform(
    qapp: QApplication,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    window = _FakeWindow()

    monkeypatch.setattr(sys, "platform", "darwin")
    assert install_linux_edge_resize_handles(window) is None

    monkeypatch.setattr(sys, "platform", "linux")
    handles = install_linux_edge_resize_handles(window)
    assert isinstance(handles, LinuxEdgeResizeHandles)


def test_edge_resize_handles_only_install_window_level_filter(
    qapp: QApplication,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    window = _FakeWindow()

    class _NoApplicationAccess:
        @staticmethod
        def instance() -> Any:
            raise AssertionError("resize handles must not touch QCoreApplication")

    monkeypatch.setattr(linux_compat, "QCoreApplication", _NoApplicationAccess)

    manager = install_linux_edge_resize_handles(window, "linux")

    assert isinstance(manager, LinuxEdgeResizeHandles)
    assert manager.parent() is window
    assert window.install_filter_calls == [manager]
    assert len(manager.handles) == 8


@pytest.mark.parametrize(
    ("edges", "cursor", "expected_rect"),
    [
        (Qt.Edge.LeftEdge, Qt.CursorShape.SizeHorCursor, QRect(0, 5, 5, 590)),
        (Qt.Edge.RightEdge, Qt.CursorShape.SizeHorCursor, QRect(895, 5, 5, 590)),
        (Qt.Edge.TopEdge, Qt.CursorShape.SizeVerCursor, QRect(5, 0, 890, 5)),
        (Qt.Edge.BottomEdge, Qt.CursorShape.SizeVerCursor, QRect(5, 595, 890, 5)),
        (Qt.Edge.LeftEdge | Qt.Edge.TopEdge, Qt.CursorShape.SizeFDiagCursor, QRect(0, 0, 5, 5)),
        (Qt.Edge.RightEdge | Qt.Edge.TopEdge, Qt.CursorShape.SizeBDiagCursor, QRect(895, 0, 5, 5)),
        (
            Qt.Edge.LeftEdge | Qt.Edge.BottomEdge,
            Qt.CursorShape.SizeBDiagCursor,
            QRect(0, 595, 5, 5),
        ),
        (
            Qt.Edge.RightEdge | Qt.Edge.BottomEdge,
            Qt.CursorShape.SizeFDiagCursor,
            QRect(895, 595, 5, 5),
        ),
    ],
)
def test_edge_resize_handles_match_window_edges(
    qapp: QApplication,
    edges: Qt.Edge,
    cursor: Qt.CursorShape,
    expected_rect: QRect,
) -> None:
    window = _FakeWindow(900, 600)
    manager = install_linux_edge_resize_handles(window, "linux")
    assert manager is not None

    handle = _handle_with(manager, edges)

    assert handle.geometry() == expected_rect
    assert handle.cursor().shape() == cursor
    assert handle.focusPolicy() == Qt.FocusPolicy.NoFocus
    assert handle.testAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
    assert handle.parent() is window


def test_edge_resize_handles_accepts_custom_border_width(qapp: QApplication) -> None:
    window = _FakeWindow(200, 100)
    manager = install_linux_edge_resize_handles(window, "linux", border_width=8)
    assert manager is not None

    assert _handle_with(manager, Qt.Edge.LeftEdge).geometry() == QRect(0, 8, 8, 84)
    assert _handle_with(manager, Qt.Edge.RightEdge).geometry() == QRect(192, 8, 8, 84)
    assert _handle_with(manager, Qt.Edge.RightEdge | Qt.Edge.BottomEdge).geometry() == QRect(
        192, 92, 8, 8
    )


def test_edge_resize_handles_relayout_on_resize_and_show(qapp: QApplication) -> None:
    window = _FakeWindow(900, 600)
    manager = install_linux_edge_resize_handles(window, "linux")
    assert manager is not None
    window.show()
    qapp.processEvents()
    assert all(handle.isVisible() for handle in manager.handles)

    window.resize(1000, 700)
    QCoreApplication.sendEvent(window, QEvent(QEvent.Type.Resize))

    assert _handle_with(manager, Qt.Edge.LeftEdge).geometry() == QRect(0, 5, 5, 690)
    assert _handle_with(manager, Qt.Edge.BottomEdge).geometry() == QRect(5, 695, 990, 5)

    middle = _handle_with(manager, Qt.Edge.TopEdge)
    middle.hide()
    assert not middle.isVisible()
    QCoreApplication.sendEvent(window, QEvent(QEvent.Type.Show))
    assert middle.isVisible()
    assert middle.geometry() == QRect(5, 0, 990, 5)


def test_edge_resize_handles_hide_when_maximized_or_fullscreen(qapp: QApplication) -> None:
    window = _FakeWindow(900, 600)
    manager = install_linux_edge_resize_handles(window, "linux")
    assert manager is not None
    window.show()
    qapp.processEvents()
    assert all(handle.isVisible() for handle in manager.handles)

    window.maximized = True
    QCoreApplication.sendEvent(window, QEvent(QEvent.Type.WindowStateChange))
    assert all(not handle.isVisible() for handle in manager.handles)

    window.maximized = False
    window.full_screen = True
    QCoreApplication.sendEvent(window, QEvent(QEvent.Type.WindowStateChange))
    assert all(not handle.isVisible() for handle in manager.handles)

    window.full_screen = False
    QCoreApplication.sendEvent(window, QEvent(QEvent.Type.WindowStateChange))
    assert all(handle.isVisible() for handle in manager.handles)


@pytest.mark.parametrize(
    ("width", "height", "expected_hidden"),
    [
        (10, 100, True),
        (100, 10, True),
        (11, 100, False),
        (900, 600, False),
    ],
)
def test_edge_resize_handles_hide_when_window_is_too_small(
    qapp: QApplication,
    width: int,
    height: int,
    expected_hidden: bool,
) -> None:
    window = _FakeWindow(width, height)
    manager = install_linux_edge_resize_handles(window, "linux")
    assert manager is not None

    assert all(handle.isHidden() is expected_hidden for handle in manager.handles)


@pytest.mark.parametrize(
    "edges",
    [
        Qt.Edge.LeftEdge,
        Qt.Edge.RightEdge,
        Qt.Edge.TopEdge,
        Qt.Edge.BottomEdge,
        Qt.Edge.LeftEdge | Qt.Edge.TopEdge,
        Qt.Edge.RightEdge | Qt.Edge.TopEdge,
        Qt.Edge.LeftEdge | Qt.Edge.BottomEdge,
        Qt.Edge.RightEdge | Qt.Edge.BottomEdge,
    ],
)
def test_resize_handle_left_press_starts_system_resize(
    qapp: QApplication,
    edges: Qt.Edge,
) -> None:
    window = _FakeWindow()
    manager = install_linux_edge_resize_handles(window, "linux")
    assert manager is not None
    assert window.handle is not None

    event = _press_handle(_handle_with(manager, edges), Qt.MouseButton.LeftButton)

    assert window.handle.resize_calls == [edges]
    assert event.isAccepted()


def test_resize_handle_ignores_right_button(qapp: QApplication) -> None:
    window = _FakeWindow()
    manager = install_linux_edge_resize_handles(window, "linux")
    assert manager is not None
    assert window.handle is not None

    event = _press_handle(_handle_with(manager, Qt.Edge.LeftEdge), Qt.MouseButton.RightButton)

    assert window.handle.resize_calls == []
    assert not event.isAccepted()


def test_resize_handle_ignores_press_without_window_handle(qapp: QApplication) -> None:
    window = _FakeWindow()
    window.handle = None
    manager = install_linux_edge_resize_handles(window, "linux")
    assert manager is not None

    event = _press_handle(_handle_with(manager, Qt.Edge.LeftEdge), Qt.MouseButton.LeftButton)

    assert not event.isAccepted()


def test_edge_resize_handles_event_filter_ignores_other_objects_and_events(
    qapp: QApplication,
) -> None:
    window = _FakeWindow(900, 600)
    manager = install_linux_edge_resize_handles(window, "linux")
    assert manager is not None
    left = _handle_with(manager, Qt.Edge.LeftEdge)
    left.setGeometry(QRect(1, 1, 1, 1))
    other = QWidget()

    assert manager.eventFilter(other, QEvent(QEvent.Type.Resize)) is False
    assert manager.eventFilter(window, QEvent(QEvent.Type.User)) is False
    assert left.geometry() == QRect(1, 1, 1, 1)

    assert manager.eventFilter(window, QEvent(QEvent.Type.Resize)) is False
    assert left.geometry() == QRect(0, 5, 5, 590)
