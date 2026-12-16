"""DownloadTaskControl close path edge: response stream without a socket."""

from __future__ import annotations

from openwopan.tasks.download import DownloadTaskControl


def test_close_active_response_skips_shutdown_when_stream_has_no_socket() -> None:
    events: list[str] = []

    class _Stream:
        def get_extra_info(self, info: str) -> object:
            return None

    class _Response:
        extensions = {"network_stream": _Stream()}

        def close(self) -> None:
            events.append("close")

    control = DownloadTaskControl()
    control.set_active_response(_Response())  # type: ignore[arg-type]

    control.request_pause()

    assert events == ["close"]
    assert control.stop_result() == "paused"
