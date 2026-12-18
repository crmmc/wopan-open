"""Linux workarounds for the PySide6 6.12.1 qframelesswindow crash.

PySide6 6.12.1 segfaults when an application-level Python event filter sees
QtWebEngine's RTTI-less internal objects:
QCoreApplicationPrivate::sendThroughApplicationEventFilters ->
PySide::getWrapperForQObject -> Shiboken::BindingManager::findDerivedType ->
__dynamic_cast. qframelesswindow's Linux frameless base installs such a filter
only to provide 5px edge resizing. This module removes that filter and replaces
the resize edges with per-window handle widgets that install no Python
application-level event filter.
"""

from __future__ import annotations

import sys
from typing import Any

from PySide6.QtCore import QCoreApplication, QEvent, QObject, QRect, Qt
from PySide6.QtGui import QMouseEvent
from PySide6.QtWidgets import QWidget

BORDER_WIDTH = 5

_FRAMELESS_WORKAROUND_MARKER = "_openwopan_app_filter_removed"

_RESIZE_HANDLES: tuple[tuple[Qt.Edge, Qt.CursorShape], ...] = (
    (Qt.Edge.LeftEdge, Qt.CursorShape.SizeHorCursor),
    (Qt.Edge.RightEdge, Qt.CursorShape.SizeHorCursor),
    (Qt.Edge.TopEdge, Qt.CursorShape.SizeVerCursor),
    (Qt.Edge.BottomEdge, Qt.CursorShape.SizeVerCursor),
    (
        Qt.Edge.LeftEdge | Qt.Edge.TopEdge,
        Qt.CursorShape.SizeFDiagCursor,
    ),
    (
        Qt.Edge.RightEdge | Qt.Edge.TopEdge,
        Qt.CursorShape.SizeBDiagCursor,
    ),
    (
        Qt.Edge.LeftEdge | Qt.Edge.BottomEdge,
        Qt.CursorShape.SizeBDiagCursor,
    ),
    (
        Qt.Edge.RightEdge | Qt.Edge.BottomEdge,
        Qt.CursorShape.SizeFDiagCursor,
    ),
)


def _is_linux(platform_name: str | None) -> bool:
    current = sys.platform if platform_name is None else platform_name
    return current.startswith("linux")


def install_linux_frameless_workaround(platform_name: str | None = None) -> bool:
    """Remove qframelesswindow's application-level event filter on Linux.

    Must run before any qfluentwidgets frameless window is created. Returns
    True when the workaround is active (including repeated calls) and False on
    other platforms without touching qframelesswindow.
    """
    if not _is_linux(platform_name):
        return False
    from qframelesswindow.linux import LinuxFramelessWindowBase

    if getattr(LinuxFramelessWindowBase, _FRAMELESS_WORKAROUND_MARKER, False):
        return True
    original_init = LinuxFramelessWindowBase._initFrameless

    def _init_frameless_without_app_filter(self: Any) -> None:
        original_init(self)
        app = QCoreApplication.instance()
        if app is not None:
            app.removeEventFilter(self)

    LinuxFramelessWindowBase._initFrameless = _init_frameless_without_app_filter
    setattr(LinuxFramelessWindowBase, _FRAMELESS_WORKAROUND_MARKER, True)
    return True


class _LinuxResizeHandle(QWidget):
    """Transparent edge strip that starts a system resize on left press."""

    def __init__(
        self,
        window: QWidget,
        edges: Qt.Edge,
        cursor: Qt.CursorShape,
    ) -> None:
        super().__init__(window)
        self._window = window
        self._edges = edges
        self.setCursor(cursor)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() != Qt.MouseButton.LeftButton:
            super().mousePressEvent(event)
            return
        handle = self._window.windowHandle()
        if handle is None:
            super().mousePressEvent(event)
            return
        handle.startSystemResize(self._edges)
        event.accept()


class LinuxEdgeResizeHandles(QObject):
    """Manages the eight edge and corner resize handles of a window."""

    def __init__(self, window: QWidget, border_width: int = BORDER_WIDTH) -> None:
        super().__init__(window)
        self._window = window
        self._border_width = border_width
        self.handles: tuple[_LinuxResizeHandle, ...] = tuple(
            _LinuxResizeHandle(window, edges, cursor)
            for edges, cursor in _RESIZE_HANDLES
        )
        window.installEventFilter(self)
        self._layout()

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if watched is self._window and event.type() in (
            QEvent.Type.Resize,
            QEvent.Type.Show,
            QEvent.Type.WindowStateChange,
        ):
            self._layout()
        return False

    def _layout(self) -> None:
        window = self._window
        width = window.width()
        height = window.height()
        border = self._border_width
        if (
            window.isMaximized()
            or window.isFullScreen()
            or width <= 2 * border
            or height <= 2 * border
        ):
            for handle in self.handles:
                handle.hide()
            return
        rects = {
            Qt.Edge.LeftEdge: QRect(0, border, border, height - 2 * border),
            Qt.Edge.RightEdge: QRect(width - border, border, border, height - 2 * border),
            Qt.Edge.TopEdge: QRect(border, 0, width - 2 * border, border),
            Qt.Edge.BottomEdge: QRect(border, height - border, width - 2 * border, border),
            Qt.Edge.LeftEdge | Qt.Edge.TopEdge: QRect(0, 0, border, border),
            Qt.Edge.RightEdge | Qt.Edge.TopEdge: QRect(width - border, 0, border, border),
            Qt.Edge.LeftEdge | Qt.Edge.BottomEdge: QRect(0, height - border, border, border),
            Qt.Edge.RightEdge | Qt.Edge.BottomEdge: QRect(
                width - border, height - border, border, border
            ),
        }
        for handle in self.handles:
            handle.setGeometry(rects[handle._edges])
            handle.show()
            handle.raise_()


def install_linux_edge_resize_handles(
    window: QWidget,
    platform_name: str | None = None,
    border_width: int = BORDER_WIDTH,
) -> LinuxEdgeResizeHandles | None:
    """Install edge resize handles for a Linux frameless window."""
    if not _is_linux(platform_name):
        return None
    return LinuxEdgeResizeHandles(window, border_width)
