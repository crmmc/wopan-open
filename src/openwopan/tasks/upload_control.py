"""Cooperative control surface for one executing upload task (no Qt)."""

from __future__ import annotations

import threading
from collections.abc import Callable
from typing import Literal

UploadStopResult = Literal["paused", "cancelled"]


class _CancelHook:
    """Callable handed to the executor; carries the close-time session flag."""

    def __init__(self, control: UploadControl) -> None:
        self._control = control

    def __call__(self) -> bool:
        return self._control.wait_requested_stop()

    @property
    def preserve_session(self) -> bool:
        """True when the stop came from an application close, not a user cancel.

        The service layer reads this attribute to keep the persisted upload
        session (confirmed parts) for the next start.
        """
        return self._control.abandon_requested


class UploadControl:
    """Thread-safe pause/resume/cancel gate for one blocking upload call."""

    def __init__(self) -> None:
        self._pause_requested = threading.Event()
        self._resume_requested = threading.Event()
        self._resume_requested.set()
        self._cancel_requested = threading.Event()
        self.cleanup_on_cancel = False
        self.abandon_requested = False
        self._cancel_hook = _CancelHook(self)

    @property
    def cancel_hook(self) -> Callable[[], bool]:
        """Cooperative cancellation hook for the blocking upload call."""
        return self._cancel_hook

    def request_pause(self) -> None:
        self._pause_requested.set()
        self._resume_requested.clear()

    def request_resume(self) -> None:
        self._pause_requested.clear()
        self._resume_requested.set()

    def request_cancel(self, *, cleanup: bool = False) -> None:
        self.cleanup_on_cancel = cleanup
        self._cancel_requested.set()
        self._resume_requested.set()

    def request_abandon(self) -> None:
        """Stop at application close while preserving the resume session."""
        self.abandon_requested = True
        self._pause_requested.clear()
        self._cancel_requested.set()
        self._resume_requested.set()

    def wait_requested_stop(self) -> bool:
        """Block while paused; return whether cancellation was requested."""
        while self._pause_requested.is_set() and not self._cancel_requested.is_set():
            self._resume_requested.wait(0.05)
        return self._cancel_requested.is_set()

    def stop_result(self) -> UploadStopResult | None:
        if self._cancel_requested.is_set():
            return "cancelled"
        if self._pause_requested.is_set():
            return "paused"
        return None
