"""The one place the benchmark touches non-public access, plus the T11 adaptation
surface. Every function states why it exists; anything reachable through a
public API stays out of this file.

F7 boundary: ``rg "_render_items|window\\._items|_directory_thread|
_find_record|_on_table_header_clicked" tools/`` must only match this file.
R5 boundary: ``rg '\\._[a-zA-Z]|_decrypt_data' tools -g 'benchmark_*.py'`` must
only match this file.
"""

from __future__ import annotations

from typing import Any

# --- non-public reads/writes (no public alternative) -------------------------

def search_window(window: Any) -> Any:
    """The open SearchResultsWindow: MainWindow stores it in ``_search_window``
    and exposes no getter; needed to observe result rows and emit a real jump."""
    return window._search_window


def directory_busy(window: Any) -> bool:
    """Whether a directory refresh worker is in flight: the window publishes no
    loading flag, only the transient '正在加载...' status text."""
    return window._directory_thread is not None


def cancel_upload_workers(window: Any) -> None:
    """Stop every live upload so window close joins cleanly.

    Uploads are owned by the engine since T04; the service exposes
    ``close_uploads`` and the engine abandons executing tasks on close.
    """
    browser = file_browser(window)
    close_uploads = getattr(browser, "close_uploads", None)
    if callable(close_uploads):
        close_uploads(wait=False)


def show_transfer_page(window: Any) -> None:
    """Activate the transfer page exactly as a nav click does.

    The window exposes no public page-switch method; the nav item's onClick
    lambda calls ``_switch_to_interface``, so calling it is the same user path.
    Needed because a hidden page renders no Paint events.
    """
    window._switch_to_interface(window.transfer_interface, "transfers")


def file_browser(window: Any) -> Any:
    """The currently attached backend, or None after logout.

    No public accessor exists; detaching *is* dropping this reference, so
    reading it is the only way to prove the channel is gone (S2).
    """
    return window._file_browser


# --- T11 adaptation surface (public API, wrapped so T11 can grep one file) ---

def transfer_interface(window: Any) -> Any:
    """Public ``window.transfer_interface`` (T11 must keep this attribute)."""
    return window.transfer_interface


def add_download_record(interface: Any, record: Any) -> None:
    """Public ``TransferInterface.add_download_record`` without persistence."""
    interface.add_download_record(record, persist=False)


def update_record(interface: Any, direction: str, task_id: str, **fields: Any) -> None:
    """Public ``TransferInterface.update_record`` (T11 progress entry point)."""
    interface.update_record(direction, task_id, **fields)


def file_table_viewport(window: Any) -> Any:
    """Public file table viewport; the Paint-counter target for list scenarios."""
    return window.file_interface.file_table.viewport()


def transfer_viewport(interface: Any) -> Any:
    """Public download table viewport; the Paint-counter target (T11 keeps it)."""
    return interface.download_table.viewport()
