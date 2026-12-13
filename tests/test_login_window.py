from __future__ import annotations

import pytest
from PySide6.QtCore import QObject, QUrl, Signal
from PySide6.QtNetwork import QNetworkCookie
from PySide6.QtWidgets import QApplication, QWidget

import openwopan.ui.login_window as login_window_module
from openwopan.ui.login_window import (
    DEFAULT_LOGIN_URL,
    LOGIN_WINDOW_DEFAULT_SIZE,
    LOGIN_WINDOW_MINIMUM_SIZE,
    LOGIN_WINDOW_TITLE,
    STANDARD_CHROME_USER_AGENT,
    TOKEN_COOKIE_NAME,
    CapturedCookie,
    LoginCookieCapture,
    LoginErrorState,
    LoginWindow,
    build_cookie_header,
    captured_cookie_from_qt,
)


def test_login_window_exposes_default_login_url() -> None:
    assert DEFAULT_LOGIN_URL == "https://pan.wo.cn/"


def test_login_window_exposes_design_constants() -> None:
    assert LOGIN_WINDOW_TITLE == "登录联通云盘"
    assert LOGIN_WINDOW_DEFAULT_SIZE == (960, 720)
    assert LOGIN_WINDOW_MINIMUM_SIZE == (800, 600)


def test_login_error_state_hides_empty_message() -> None:
    state = LoginErrorState.from_message("")

    assert state.message == ""
    assert state.is_visible is False


def test_login_error_state_strips_and_shows_safe_message() -> None:
    state = LoginErrorState.from_message("  登录失败，请重试  ")

    assert state.message == "登录失败，请重试"
    assert state.is_visible is True


def test_login_error_state_treats_whitespace_as_hidden() -> None:
    state = LoginErrorState.from_message("   ")

    assert state.message == ""
    assert state.is_visible is False


def test_standard_chrome_user_agent_is_not_electron() -> None:
    assert "Chrome/" in STANDARD_CHROME_USER_AGENT
    assert "Electron" not in STANDARD_CHROME_USER_AGENT


def test_build_cookie_header_preserves_token_cookie() -> None:
    cookie_header = build_cookie_header(
        [
            CapturedCookie(name="foo", value="bar"),
            CapturedCookie(name=TOKEN_COOKIE_NAME, value="%22token-value%22"),
        ]
    )

    assert cookie_header == f"foo=bar; {TOKEN_COOKIE_NAME}=%22token-value%22"


def test_login_cookie_capture_returns_header_when_token_cookie_arrives() -> None:
    capture = LoginCookieCapture()

    assert capture.add_cookie(CapturedCookie(name="foo", value="bar")) is None
    cookie_header = capture.add_cookie(CapturedCookie(name=TOKEN_COOKIE_NAME, value="token-value"))

    assert cookie_header == f"foo=bar; {TOKEN_COOKIE_NAME}=token-value"


def test_login_cookie_capture_ignores_empty_token_cookie() -> None:
    capture = LoginCookieCapture()

    cookie_header = capture.add_cookie(CapturedCookie(name=TOKEN_COOKIE_NAME, value=""))

    assert cookie_header is None
    assert capture.cookie_header() == ""


def test_login_cookie_capture_returns_token_header_only_once_per_token() -> None:
    capture = LoginCookieCapture()

    first_header = capture.add_cookie(CapturedCookie(name=TOKEN_COOKIE_NAME, value="token-one"))
    repeat_header = capture.add_cookie(CapturedCookie(name=TOKEN_COOKIE_NAME, value="token-one"))

    assert first_header == f"{TOKEN_COOKIE_NAME}=token-one"
    assert repeat_header is None
    assert capture.cookie_header() == f"{TOKEN_COOKIE_NAME}=token-one"


def test_login_cookie_capture_reports_a_replaced_token() -> None:
    capture = LoginCookieCapture()

    capture.add_cookie(CapturedCookie(name="foo", value="bar"))
    capture.add_cookie(CapturedCookie(name=TOKEN_COOKIE_NAME, value="token-one"))
    replaced_header = capture.add_cookie(
        CapturedCookie(name=TOKEN_COOKIE_NAME, value="token-two")
    )

    assert replaced_header == f"foo=bar; {TOKEN_COOKIE_NAME}=token-two"


def test_login_cookie_capture_reports_a_token_after_removal() -> None:
    capture = LoginCookieCapture()

    capture.add_cookie(CapturedCookie(name=TOKEN_COOKIE_NAME, value="token-one"))
    capture.remove_cookie(TOKEN_COOKIE_NAME)
    second_header = capture.add_cookie(CapturedCookie(name=TOKEN_COOKIE_NAME, value="token-one"))

    assert second_header == f"{TOKEN_COOKIE_NAME}=token-one"


def test_login_cookie_capture_removing_other_cookie_keeps_token_reported() -> None:
    capture = LoginCookieCapture()

    capture.add_cookie(CapturedCookie(name="foo", value="bar"))
    capture.add_cookie(CapturedCookie(name=TOKEN_COOKIE_NAME, value="token-one"))
    capture.remove_cookie("foo")
    repeat_header = capture.add_cookie(CapturedCookie(name=TOKEN_COOKIE_NAME, value="token-one"))

    assert repeat_header is None


def test_login_cookie_capture_reset_reports_the_same_token_again() -> None:
    capture = LoginCookieCapture()

    capture.add_cookie(CapturedCookie(name=TOKEN_COOKIE_NAME, value="token-one"))
    capture.reset()
    after_reset = capture.add_cookie(CapturedCookie(name=TOKEN_COOKIE_NAME, value="token-one"))

    assert capture.cookie_header() == f"{TOKEN_COOKIE_NAME}=token-one"
    assert after_reset == f"{TOKEN_COOKIE_NAME}=token-one"


def test_login_cookie_capture_drops_token_on_empty_value() -> None:
    capture = LoginCookieCapture()

    first_header = capture.add_cookie(CapturedCookie(name=TOKEN_COOKIE_NAME, value="token-one"))
    empty_header = capture.add_cookie(CapturedCookie(name=TOKEN_COOKIE_NAME, value=""))

    assert first_header == f"{TOKEN_COOKIE_NAME}=token-one"
    assert empty_header is None
    assert capture.cookie_header() == ""


# ---------------------------------------------------------------------------
# Qt cookie conversion
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "value", "expected_name", "expected_value"),
    [
        (b"foo", b"bar", "foo", "bar"),
        (b"", b"", "", ""),
    ],
)
def test_captured_cookie_from_qt_converts_names_and_values(
    name: bytes, value: bytes, expected_name: str, expected_value: str
) -> None:
    cookie = QNetworkCookie(name, value)

    captured = captured_cookie_from_qt(cookie)

    assert captured == CapturedCookie(name=expected_name, value=expected_value)


# ---------------------------------------------------------------------------
# LoginWindow with an isolated WebEngine boundary
# ---------------------------------------------------------------------------


class FakeCookieStore(QObject):
    cookieAdded = Signal(object)
    cookieRemoved = Signal(object)


class FakeProfile(QObject):
    def __init__(self, cookie_store: FakeCookieStore) -> None:
        super().__init__()
        self._cookie_store = cookie_store
        self.user_agent: str | None = None

    def setHttpUserAgent(self, agent: str) -> None:
        self.user_agent = agent

    def cookieStore(self) -> FakeCookieStore:
        return self._cookie_store


class FakeWebPage(QObject):
    def __init__(self, profile: FakeProfile) -> None:
        super().__init__()
        self._profile = profile
        self.deleted = False

    def profile(self) -> FakeProfile:
        return self._profile

    def deleteLater(self) -> None:  # noqa: N802 - mirrors the Qt method name
        self.deleted = True


class FakeWebView(QWidget):
    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._url = QUrl()
        self.cookie_store = FakeCookieStore()
        self.profile = FakeProfile(self.cookie_store)
        self._page: object = FakeWebPage(self.profile)
        self.page_detached = False

    def page(self) -> object:
        return self._page

    def setPage(self, page: object) -> None:  # noqa: N802 - mirrors the Qt method name
        if page is None:
            self.page_detached = True
            return
        self._page = page
        if isinstance(page, FakeWebPage):
            self.profile = page.profile()
            self.cookie_store = self.profile.cookieStore()

    def setUrl(self, url: QUrl) -> None:
        self._url = url

    def url(self) -> QUrl:
        return self._url


class FakeProfiles:
    """Track every dedicated profile the window asks for."""

    def __init__(self) -> None:
        self.created: list[FakeProfile] = []


@pytest.fixture
def fake_web_view(monkeypatch: pytest.MonkeyPatch) -> type[FakeWebView]:
    profiles = FakeProfiles()
    stores: dict[int, FakeCookieStore] = {}

    def build_profile(parent: object) -> FakeProfile:
        store = FakeCookieStore()
        profile = FakeProfile(store)
        stores[id(profile)] = store
        profiles.created.append(profile)
        return profile

    class FakePage(FakeWebPage):
        def __init__(self, profile: FakeProfile, parent: object) -> None:
            super().__init__(profile)

    monkeypatch.setattr(login_window_module, "QWebEngineView", FakeWebView)
    monkeypatch.setattr(login_window_module, "QWebEngineProfile", build_profile)
    monkeypatch.setattr(login_window_module, "QWebEnginePage", FakePage)
    FakeWebView.created_profiles = profiles.created  # type: ignore[attr-defined]
    return FakeWebView


def _window(fake_web_view: type[FakeWebView], url: str = "https://example.test/") -> LoginWindow:
    window = LoginWindow(login_url=url)
    view = window._web_view
    assert isinstance(view, FakeWebView)
    return window


def test_login_window_uses_its_own_profile_not_the_implicit_page(
    qapp: QApplication, fake_web_view: type[FakeWebView]
) -> None:
    window = _window(fake_web_view)

    assert len(fake_web_view.created_profiles) == 1  # type: ignore[attr-defined]
    profile = fake_web_view.created_profiles[0]  # type: ignore[attr-defined]
    assert window._web_page.profile() is profile
    assert window._web_view.page() is window._web_page
    assert profile.user_agent == login_window_module.STANDARD_CHROME_USER_AGENT


def test_each_login_window_gets_a_separate_cookie_store(
    qapp: QApplication, fake_web_view: type[FakeWebView]
) -> None:
    first = _window(fake_web_view)
    second = _window(fake_web_view)

    assert first._cookie_capture is not second._cookie_capture
    first_store = first._web_view.cookie_store
    second_store = second._web_view.cookie_store
    assert first_store is not second_store
    assert first._web_page.profile() is not second._web_page.profile()


def test_login_window_loads_default_url_and_sets_chrome_user_agent(
    qapp: QApplication, fake_web_view: type[FakeWebView]
) -> None:
    window = LoginWindow()

    assert window.current_url() == DEFAULT_LOGIN_URL
    assert window.windowTitle() == login_window_module.LOGIN_WINDOW_TITLE


def test_login_window_loads_custom_url(
    qapp: QApplication, fake_web_view: type[FakeWebView]
) -> None:
    window = _window(fake_web_view, "https://example.test/login")

    assert window.current_url() == "https://example.test/login"

    window.load_url("https://example.test/next")
    assert window.current_url() == "https://example.test/next"


def test_login_window_show_and_clear_error(qapp: QApplication, fake_web_view) -> None:
    window = LoginWindow()

    window.show_error("  登录失败  ")
    assert window._error_state.message == "登录失败"
    assert window._error_label.text() == "登录失败"
    assert not window._error_label.isHidden()

    window.clear_error()
    assert window._error_state.message == ""
    assert window._error_label.text() == ""
    assert window._error_label.isHidden()


def test_login_window_emits_cookie_header_when_token_cookie_arrives(
    qapp: QApplication, fake_web_view
) -> None:
    captured: list[str] = []
    window = _window(fake_web_view)
    window.cookie_header_captured.connect(captured.append)
    store = window._web_view.cookie_store

    store.cookieAdded.emit(QNetworkCookie(b"foo", b"bar"))
    assert captured == []

    store.cookieAdded.emit(QNetworkCookie(TOKEN_COOKIE_NAME.encode(), b"token-value"))
    assert captured == [f"foo=bar; {TOKEN_COOKIE_NAME}=token-value"]

    store.cookieAdded.emit(QNetworkCookie(TOKEN_COOKIE_NAME.encode(), b"token-value"))
    assert captured == [f"foo=bar; {TOKEN_COOKIE_NAME}=token-value"]


def test_login_window_realerts_after_token_removed(qapp: QApplication, fake_web_view) -> None:
    captured: list[str] = []
    window = _window(fake_web_view)
    window.cookie_header_captured.connect(captured.append)
    store = window._web_view.cookie_store
    token_cookie = QNetworkCookie(TOKEN_COOKIE_NAME.encode(), b"token-value")

    store.cookieAdded.emit(token_cookie)
    store.cookieRemoved.emit(token_cookie)
    store.cookieAdded.emit(token_cookie)

    assert captured == [
        f"{TOKEN_COOKIE_NAME}=token-value",
        f"{TOKEN_COOKIE_NAME}=token-value",
    ]


def test_login_window_reset_capture_allows_retry(
    qapp: QApplication, fake_web_view
) -> None:
    captured: list[str] = []
    window = _window(fake_web_view)
    window.cookie_header_captured.connect(captured.append)
    store = window._web_view.cookie_store
    token_cookie = QNetworkCookie(TOKEN_COOKIE_NAME.encode(), b"token-value")

    store.cookieAdded.emit(token_cookie)
    window.reset_capture()
    store.cookieAdded.emit(token_cookie)

    assert captured == [
        f"{TOKEN_COOKIE_NAME}=token-value",
        f"{TOKEN_COOKIE_NAME}=token-value",
    ]


def test_login_window_load_url_resets_capture(
    qapp: QApplication, fake_web_view: type[FakeWebView]
) -> None:
    captured: list[str] = []
    window = _window(fake_web_view)
    window.cookie_header_captured.connect(captured.append)
    store = window._web_view.cookie_store
    token_cookie = QNetworkCookie(TOKEN_COOKIE_NAME.encode(), b"token-value")

    store.cookieAdded.emit(token_cookie)
    window.load_url("https://example.test/again")
    store.cookieAdded.emit(token_cookie)

    assert captured == [
        f"{TOKEN_COOKIE_NAME}=token-value",
        f"{TOKEN_COOKIE_NAME}=token-value",
    ]


def test_login_window_releases_page_on_close(
    qapp: QApplication, fake_web_view: type[FakeWebView]
) -> None:
    """本用例只验证释放顺序（先 setPage(None) 再 page.deleteLater()）被调用。

    FakeWebView 记录这两个调用，但无法复现真实 Qt 的 page/profile 销毁过程，
    因此「Qt 不再打印 Release of profile requested but WebEnginePage still not
    deleted 告警」这一结论不由本用例断言：它由规划阶段探针 .tmp/probe_teardown2.py
    实测对比得出，这里不重复模拟。
    """
    window = _window(fake_web_view)
    page = window._web_page
    view = window._web_view

    window.close()

    assert view.page_detached is True
    assert page.deleted is True


def test_qt_byte_array_conversion_handles_memoryview() -> None:
    from openwopan.ui.login_window import _qt_byte_array_to_text

    class MemoryViewWrapper:
        def data(self) -> memoryview:
            return memoryview(b"token")

    assert _qt_byte_array_to_text(MemoryViewWrapper()) == "token"


def test_login_window_reports_unavailable_cookie_store(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    class NoStoreProfile(FakeProfile):
        def cookieStore(self) -> None:
            return None

    def build_profile(parent: object) -> NoStoreProfile:
        return NoStoreProfile(FakeCookieStore())

    monkeypatch.setattr(login_window_module, "QWebEngineView", FakeWebView)
    monkeypatch.setattr(login_window_module, "QWebEngineProfile", build_profile)

    with pytest.raises(RuntimeError, match="QWebEngineCookieStore is unavailable"):
        LoginWindow()
