"""T03 storage refactor: the background batch writer's ordering guarantees.

Covers the single-writer boundary behind the history adapter: one transaction
per drained batch, three updates in one batch surviving a restart, no
resurrection after a delete (late progress is dropped; only an explicit save
recreates the row), progress coalescing, observable batch failures that never
claim a false success, enqueue staying fast while the store is slow, and
wait-idle timeouts. Adapter- and window-level wiring lives in
``test_transfer_record_store.py``.
"""

from __future__ import annotations

import logging
import sqlite3
import threading
import time
from collections.abc import Callable, Sequence
from pathlib import Path

import pytest

from openwopan.app.transfer_history_writer import TransferHistoryWriter
from openwopan.storage.transfer_record_batches import TransferRecordOperation
from openwopan.storage.transfer_records import TransferRecordRow, TransferRecordStore

WRITER_LOGGER = "openwopan.app.transfer_history_writer"


def _row(task_id: str = "task-1", **overrides: object) -> TransferRecordRow:
    values: dict[str, object] = {
        "direction": "download",
        "task_id": task_id,
        "name": f"{task_id}.bin",
        "size": 100,
        "local_path": f"/tmp/{task_id}.bin",
        "status": "下载中",
        "bytes_done": 0,
        "total_bytes": 100,
        "error": "",
        "active_connections": 1,
        "max_connections": 4,
        "upload_parent_id": None,
        "upload_name": None,
        "upload_retryable": False,
        "created_at": 10.0,
        "updated_at": 20.0,
    }
    values.update(overrides)
    return TransferRecordRow(**values)


def _wait_for(predicate: Callable[[], bool], timeout: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.005)
    return predicate()


def _opened_store(tmp_path: Path) -> TransferRecordStore:
    store = TransferRecordStore(tmp_path / "records.sqlite3")
    store.open()
    return store


def _reopen_rows(store: TransferRecordStore) -> dict[str, TransferRecordRow]:
    """Close the store and read it back through a fresh connection (restart)."""
    path = store.path
    store.close()
    reopened = TransferRecordStore(path)
    reopened.open()
    try:
        return {row.task_id: row for row in reopened.load_all()}
    finally:
        reopened.close()


class _DeferredWriter(TransferHistoryWriter):
    """Writer that starts its worker only when the test enables it.

    Enqueueing and worker start then happen under one condition lock, so the
    whole queue is guaranteed to drain as exactly one batch (deterministic
    transaction-count assertions).
    """

    def _ensure_worker_locked(self) -> None:
        pass

    def enable_worker(self) -> None:
        with self._condition:
            TransferHistoryWriter._ensure_worker_locked(self)


class _GatedStore(TransferRecordStore):
    """Store whose ``apply_batch`` blocks until the test releases it."""

    def __init__(self, path: Path) -> None:
        super().__init__(path)
        self.entered = threading.Event()
        self.release = threading.Event()

    def apply_batch(self, operations: Sequence[TransferRecordOperation]) -> int:
        self.entered.set()
        self.release.wait(2.0)
        return super().apply_batch(operations)


class _FailingStore(TransferRecordStore):
    """Store whose batches always fail, as a disk error would."""

    def apply_batch(self, operations: Sequence[TransferRecordOperation]) -> int:
        raise sqlite3.OperationalError("disk I/O error")


def test_three_progress_updates_commit_in_one_batch_and_survive_restart(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """AC1-a: 同批三项更新后重启三项均一致（一次事务，worker 线程提交）。"""
    store = _opened_store(tmp_path)
    for task_id in ("download-a", "download-b", "download-c"):
        store.upsert(_row(task_id))
    writer = _DeferredWriter(store)

    for index, task_id in enumerate(("download-a", "download-b", "download-c"), start=1):
        assert writer.progress(
            "download",
            task_id,
            bytes_done=index * 10,
            active_connections=index,
            updated_at=100.0 + index,
        )
    with caplog.at_level(logging.DEBUG, logger=WRITER_LOGGER):
        writer.enable_worker()
        assert writer.wait_idle()

    assert writer.batches_committed == 1
    assert writer.operations_committed == 3
    assert writer.thread_name == "transfer-history-writer"
    assert any(
        "transfer_history.batch.committed count=3 thread=transfer-history-writer"
        in record.message
        for record in caplog.records
    )

    rows = _reopen_rows(store)
    assert {task_id: row.bytes_done for task_id, row in rows.items()} == {
        "download-a": 10,
        "download-b": 20,
        "download-c": 30,
    }
    assert rows["download-c"].active_connections == 3
    assert rows["download-b"].updated_at == 102.0


def test_delete_then_late_progress_never_resurrects(tmp_path: Path) -> None:
    """AC1-b: 删除后迟到更新恢复该项零次（同一队列窗口内）。"""
    store = _opened_store(tmp_path)
    store.upsert(_row("download-1"))
    writer = _DeferredWriter(store)
    writer.delete("download", ["download-1"])

    assert not writer.progress(
        "download", "download-1", bytes_done=99, active_connections=1, updated_at=999.0
    )

    writer.enable_worker()
    assert writer.wait_idle()
    assert _reopen_rows(store) == {}


def test_delete_flushed_then_late_progress_still_blocked(tmp_path: Path) -> None:
    """AC1-b: delete 已提交后入队的 progress 也不复活该行。"""
    store = _opened_store(tmp_path)
    store.upsert(_row("download-1"))
    writer = TransferHistoryWriter(store)
    writer.delete("download", ["download-1"])
    assert writer.wait_idle()

    assert not writer.progress(
        "download", "download-1", bytes_done=5, active_connections=1, updated_at=50.0
    )
    assert writer.wait_idle()

    assert _reopen_rows(store) == {}


def test_explicit_save_recreates_deleted_row(tmp_path: Path) -> None:
    """删除标记只拦进度；显式整行重建（冲突规则后的 live 行回写）仍有效。"""
    store = _opened_store(tmp_path)
    store.upsert(_row("download-1"))
    writer = TransferHistoryWriter(store)
    writer.delete("download", ["download-1"])
    assert writer.wait_idle()

    writer.save(_row("download-1", status="已暂停", bytes_done=7))
    assert writer.wait_idle()

    row = _reopen_rows(store)["download-1"]
    assert row.status == "已暂停"
    assert row.bytes_done == 7


def test_progress_coalesces_to_latest_values(tmp_path: Path) -> None:
    store = _opened_store(tmp_path)
    store.upsert(_row("download-1"))
    writer = _DeferredWriter(store)

    for done in (1, 2, 3):
        assert writer.progress(
            "download",
            "download-1",
            bytes_done=done,
            active_connections=done,
            updated_at=float(done),
        )
    writer.enable_worker()
    assert writer.wait_idle()

    assert writer.operations_committed == 1
    assert _reopen_rows(store)["download-1"].bytes_done == 3


def test_failed_batch_is_observable_and_keeps_previous_rows(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """AC1-c: 失败不显示虚假成功；旧数据仍可读，错误可观测。"""
    store = _FailingStore(tmp_path / "records.sqlite3")
    store.open()
    store.upsert(_row("download-kept", bytes_done=1))
    writer = TransferHistoryWriter(store)
    writer.progress(
        "download", "download-kept", bytes_done=99, active_connections=1, updated_at=9.0
    )

    with caplog.at_level(logging.ERROR, logger=WRITER_LOGGER):
        assert not writer.wait_idle()
    assert "OperationalError" in writer.last_error
    assert any("transfer_history.batch.failed count=1" in r.message for r in caplog.records)
    assert store.load_all()[0].bytes_done == 1
    # 失败已上报一次后，空队列的 flush 不再重复报错（避免退出时误报）。
    assert _wait_for(lambda: writer._thread is None)
    assert writer.wait_idle()
    store.close()


def test_wait_idle_times_out_while_the_store_is_stuck(tmp_path: Path) -> None:
    store = _GatedStore(tmp_path / "records.sqlite3")
    store.open()
    writer = TransferHistoryWriter(store)
    writer.progress("download", "download-1", bytes_done=1, active_connections=1, updated_at=1.0)
    assert store.entered.wait(2.0)

    assert not writer.wait_idle(0.05)

    store.release.set()
    assert writer.wait_idle()
    store.close()


def test_enqueue_returns_immediately_while_the_store_is_slow(tmp_path: Path) -> None:
    """慢写在 writer 线程；GUI 侧入队不被阻塞（<50ms）。"""
    store = _GatedStore(tmp_path / "records.sqlite3")
    store.open()
    store.upsert(_row("download-1"))
    writer = TransferHistoryWriter(store)
    writer.progress("download", "download-1", bytes_done=1, active_connections=1, updated_at=1.0)
    assert store.entered.wait(2.0)

    started = time.perf_counter()
    accepted = writer.progress(
        "download", "download-1", bytes_done=2, active_connections=1, updated_at=2.0
    )
    elapsed = time.perf_counter() - started

    assert accepted
    assert elapsed < 0.05
    store.release.set()
    assert writer.wait_idle()
    assert store.load_all()[0].bytes_done == 2
    store.close()


def test_delete_with_empty_ids_is_ignored(tmp_path: Path) -> None:
    store = _opened_store(tmp_path)
    writer = TransferHistoryWriter(store)

    writer.delete("download", [])

    assert writer.wait_idle()
    assert writer.batches_committed == 0
    store.close()
