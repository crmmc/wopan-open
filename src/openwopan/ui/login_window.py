from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from PySide6.QtCore import QUrl, Signal
from PySide6.QtGui import QCloseEvent
from PySide6.QtNetwork import QNetworkCookie
from PySide6.QtWebEngineCore import QWebEngineCookieStore, QWebEnginePage, QWebEngineProfile
from PySide6.QtWebEngineWidgets import QWebEngineView
from PySide6.QtWidgets import QDialog, QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget

DEFAULT_LOGIN_URL = "https://pan.wo.cn/"
LOGIN_WINDOW_TITLE = "登录联通云盘"
LOGIN_WINDOW_DEFAULT_SIZE = (960, 720)
LOGIN_WINDOW_MINIMUM_SIZE = (800, 600)
TOKEN_COOKIE_NAME = "WoCloud-Web-Token"
STANDARD_CHROME_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/126.0.0.0 Safari/537.36"
)


@dataclass(frozen=True, slots=True)
class CapturedCookie:
    """Browser cookie captured from the official login page."""

    name: str
    value: str


@dataclass(frozen=True, slots=True)
class LoginErrorState:
    """Safe UI state for the login error bar."""

    message: str = ""

    @classmethod
    def from_message(cls, message: str) -> LoginErrorState:
        """Create a normalized login error state from a safe message."""
        return cls(message=message.strip())

    @property
    def is_visible(self) -> bool:
        """Return whether the error bar should be visible."""
        return bool(self.message)


def build_cookie_header(cookies: Iterable[CapturedCookie]) -> str:
    """Build a Cookie header from captured browser cookies."""
    return "; ".join(
        f"{cookie.name}={cookie.value}"
        for cookie in cookies
        if cookie.name and cookie.value
    )


def captured_cookie_from_qt(cookie: QNetworkCookie) -> CapturedCookie:
    """Convert a Qt cookie object into the UI-independent cookie model."""
    return CapturedCookie(
        name=_qt_byte_array_to_text(cookie.name()),
        value=_qt_byte_array_to_text(cookie.value()),
    )


def _qt_byte_array_to_text(value: Any) -> str:
    data = value.data()
    if isinstance(data, memoryview):
        return data.tobytes().decode()
    return bytes(data).decode()


def build_web_engine(view: QWebEngineView) -> tuple[QWebEnginePage, QWebEngineCookieStore]:
    """Give a login window its own browser session.

    The page is created against a dedicated off-the-record profile instead of the
    view's implicit page, whose profile is the process-wide default. Sharing that
    default is what let a reopened login window inherit the previous account's
    cookies. The profile needs ``view`` as its Qt parent: an unparented profile
    never delivers ``cookieAdded``, which would break login capture entirely.
    """
    profile = QWebEngineProfile(view)
    profile.setHttpUserAgent(STANDARD_CHROME_USER_AGENT)
    page = QWebEnginePage(profile, view)
    view.setPage(page)
    cookie_store = profile.cookieStore()
    if cookie_store is None:
        raise RuntimeError("QWebEngineCookieStore is unavailable")
    return page, cookie_store


class LoginCookieCapture:
    """Collect login cookies and report each new login once.

    A token is reported once per value. The same token arriving again (a page
    refresh rewriting the cookie) stays silent, while a token that was removed or
    replaced makes the next login reportable again. That is what lets the user log
    out inside the official page and log back in without reopening the window.
    """

    def __init__(self) -> None:
        self._cookies: dict[str, str] = {}
        self._reported_token: str | None = None

    def add_cookie(self, cookie: CapturedCookie) -> str | None:
        """Add a browser cookie and return a Cookie header for an unreported login."""
        if not cookie.name or not cookie.value:
            self.remove_cookie(cookie.name)
            return None

        self._cookies[cookie.name] = cookie.value
        if cookie.name != TOKEN_COOKIE_NAME or cookie.value == self._reported_token:
            return None

        self._reported_token = cookie.value
        return self.cookie_header()

    def remove_cookie(self, name: str) -> None:
        """Drop a cookie that the page cleared, re-arming capture for the token."""
        if self._cookies.pop(name, None) is None:
            return
        if name == TOKEN_COOKIE_NAME:
            self._reported_token = None

    def reset(self) -> None:
        """Forget every captured cookie so the next login starts clean."""
        self._cookies.clear()
        self._reported_token = None

    def cookie_header(self) -> str:
        """Return the currently captured cookies as a Cookie header."""
        return build_cookie_header(
            CapturedCookie(name=name, value=value) for name, value in self._cookies.items()
        )


class LoginWindow(QDialog):
    """WebEngine login window for official WoPan authorization."""

    cookie_header_captured = Signal(str)

    def __init__(self, login_url: str | None = None, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle(LOGIN_WINDOW_TITLE)
        self.resize(*LOGIN_WINDOW_DEFAULT_SIZE)
        self.setMinimumSize(*LOGIN_WINDOW_MINIMUM_SIZE)
        self._cookie_capture = LoginCookieCapture()
        self._error_state = LoginErrorState()

        self._web_view = QWebEngineView(self)
        self._web_page, cookie_store = build_web_engine(self._web_view)
        cookie_store.cookieAdded.connect(self._on_cookie_added)
        cookie_store.cookieRemoved.connect(self._on_cookie_removed)

        header = QWidget(self)
        header_layout = QHBoxLayout()
        header_layout.setContentsMargins(20, 0, 12, 0)

        title = QLabel(LOGIN_WINDOW_TITLE, header)
        close_button = QPushButton("×", header)
        close_button.setFixedSize(32, 32)
        close_button.clicked.connect(self.close)

        header_layout.addWidget(title)
        header_layout.addStretch(1)
        header_layout.addWidget(close_button)
        header.setLayout(header_layout)
        header.setFixedHeight(56)

        self._error_label = QLabel("", self)
        self._error_label.setVisible(False)
        self._error_label.setWordWrap(True)

        layout = QVBoxLayout()
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(header)
        layout.addWidget(self._web_view, 1)
        layout.addWidget(self._error_label)
        self.setLayout(layout)

        self.load_url(login_url or DEFAULT_LOGIN_URL)

    def load_url(self, login_url: str) -> None:
        """Load the official WoPan login page and start capture from scratch."""
        self._cookie_capture.reset()
        self._web_view.setUrl(QUrl(login_url))

    def current_url(self) -> str:
        """Return the currently loaded URL for orchestration and manual diagnostics."""
        return self._web_view.url().toString()

    def reset_capture(self) -> None:
        """Allow the next login in this window to be reported again."""
        self._cookie_capture.reset()

    def show_error(self, message: str) -> None:
        """Show a safe login error message."""
        self._apply_error_state(LoginErrorState.from_message(message))

    def clear_error(self) -> None:
        """Hide the login error message."""
        self._apply_error_state(LoginErrorState())

    def closeEvent(self, event: QCloseEvent) -> None:
        """Release the dedicated page before the window tears down its profile.

        Destroying the view while it still owns a page leaves Qt reporting
        ``Release of profile requested but WebEnginePage still not deleted``.
        Detaching the page first keeps the profile release clean.
        """
        # PySide6 types setPage as taking a page, but Qt documents None as the way
        # to detach; the detach is what keeps the profile release warning quiet.
        self._web_view.setPage(None)  # type: ignore[arg-type]
        self._web_page.deleteLater()
        super().closeEvent(event)

    def _apply_error_state(self, state: LoginErrorState) -> None:
        self._error_state = state
        self._error_label.setText(state.message)
        self._error_label.setVisible(state.is_visible)

    def _on_cookie_added(self, cookie: QNetworkCookie) -> None:
        cookie_header = self._cookie_capture.add_cookie(captured_cookie_from_qt(cookie))
        if cookie_header is not None:
            self.cookie_header_captured.emit(cookie_header)

    def _on_cookie_removed(self, cookie: QNetworkCookie) -> None:
        self._cookie_capture.remove_cookie(captured_cookie_from_qt(cookie).name)
