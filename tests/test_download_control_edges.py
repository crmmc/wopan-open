"""DownloadTaskControl close path edges: streams without sockets or extensions."""

from __future__ import annotations

from openwopan.tasks.download import DownloadTaskControl


def test_close_response_skips_shutdown_when_stream_has_no_socket() -> None:
    events: list[str] = []

    class _Stream:
        def get_extra_info(self, info: str) -> object:
            return None

    class _Response:
        extensions = {"network_stream": _Stream()}

        def close(self) -> None:
            events.append("close")

    control = DownloadTaskControl()
    control.register_response(0, _Response())  # type: ignore[arg-type]

    control.request_pause()

    assert events == ["close"]
    assert control.stop_result() == "paused"


def test_close_response_tolerates_stream_without_get_extra_info() -> None:
    events: list[str] = []

    class _Stream:
        pass

    class _Response:
        extensions = {"network_stream": _Stream()}

        def close(self) -> None:
            events.append("close")

    control = DownloadTaskControl()
    control.register_response(0, _Response())  # type: ignore[arg-type]

    control.request_pause()

    assert events == ["close"]
    assert control.stop_result() == "paused"


def test_close_response_tolerates_missing_extensions() -> None:
    events: list[str] = []

    class _Response:
        extensions = None

        def close(self) -> None:
            events.append("close")

    control = DownloadTaskControl()
    control.register_response(0, _Response())  # type: ignore[arg-type]

    control.request_cancel()

    assert events == ["close"]
    assert control.stop_result() == "cancelled"
