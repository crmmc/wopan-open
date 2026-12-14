"""Limits, idempotence, event delivery and race tests for the upload engine (no Qt)."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from concurrent.futures import Executor, Future
from pathlib import Path

import pytest
from upload_engine_fixtures import _engine, _spec, _status, _wait_for
from upload_engine_fixtures import _item_engine as _item

from openwopan.tasks.upload_control import UploadControl
from openwopan.tasks.upload_engine import UploadEngine
from openwopan.tasks.upload_types import (
    UploadStoppedError,
    UploadTaskEvent,
    UploadTaskSpec,
)
from openwopan.wopan.models import WopanItem


def test_engine_rejects_invalid_concurrency(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        _engine(lambda spec, control, progress: _item(spec), max_concurrent_uploads=0)

def test_engine_submit_deduplicates_by_target_not_by_id(tmp_path: Path) -> None:
    """P1/A6：同一目标不同 ID 只登记一条、只执行一次。"""
    runs: list[str] = []
    gate = threading.Event()

    def execute(spec: UploadTaskSpec, control: object, progress: Callable) -> WopanItem:
        runs.append(spec.task_id)
        gate.wait(5)
        return _item(spec)

    engine = _engine(execute, max_concurrent_uploads=2)
    try:
        first = UploadTaskSpec("row-1", "0", tmp_path / "same.bin", "same.bin")
        second = UploadTaskSpec("row-2", "0", tmp_path / "same.bin", "same.bin")
        assert engine.submit(first) == "row-1"
        assert engine.submit(second) == "row-1"
        assert [record.task_id for record in engine.records()] == ["row-1"]
        gate.set()
        _wait_for(lambda: _status(engine, "row-1") == "已完成")
        assert runs == ["row-1"]
    finally:
        gate.set()
        engine.close(wait=False)

def test_engine_terminal_target_resubmission_runs_new_execution(tmp_path: Path) -> None:
    """P1：终态后再次提交同一目标是显式重试，会执行新代次。"""
    runs: list[str] = []

    def execute(spec: UploadTaskSpec, control: object, progress: Callable) -> WopanItem:
        runs.append(spec.task_id)
        return _item(spec)

    engine = _engine(execute, max_concurrent_uploads=2)
    try:
        spec = UploadTaskSpec("row-1", "0", tmp_path / "again.bin", "again.bin")
        engine.submit(spec)
        _wait_for(lambda: _status(engine, "row-1") == "已完成")
        retry = UploadTaskSpec("row-2", "0", tmp_path / "again.bin", "again.bin")
        assert engine.submit(retry) == "row-2"
        _wait_for(lambda: _status(engine, "row-2") == "已完成")
        assert runs == ["row-1", "row-2"]
    finally:
        engine.close(wait=False)

def test_engine_rejects_limit_above_capacity(tmp_path: Path) -> None:
    engine = _engine(lambda spec, control, progress: _item(spec), max_concurrent_uploads=1)
    try:
        with pytest.raises(ValueError, match="exceeds engine capacity"):
            engine.set_max_concurrent_uploads(6)
    finally:
        engine.close()

def test_engine_replaces_event_callback(tmp_path: Path) -> None:
    first: list[UploadTaskEvent] = []
    second: list[UploadTaskEvent] = []
    engine = _engine(
        lambda spec, control, progress: _item(spec),
        max_concurrent_uploads=1,
        events=first,
    )
    try:
        engine.set_event_callback(second.append)
        engine.submit(_spec(tmp_path, "swap"))
        _wait_for(lambda: _status(engine, "swap") == "已完成")
        assert first == []
        assert [event.status for event in second][-1] == "已完成"
    finally:
        engine.close()

def test_engine_submit_same_registered_id_returns_it(tmp_path: Path) -> None:
    gate = threading.Event()
    runs: list[str] = []

    def execute(spec: UploadTaskSpec, control: object, progress: Callable) -> WopanItem:
        runs.append(spec.task_id)
        gate.wait(5)
        return _item(spec)

    engine = _engine(execute, max_concurrent_uploads=1)
    try:
        spec = _spec(tmp_path, "same-id")
        assert engine.submit(spec) == "same-id"
        # Same id, different target: the id itself is already registered.
        other_target = UploadTaskSpec("same-id", "0", tmp_path / "other.bin", "other.bin")
        assert engine.submit(other_target) == "same-id"
        gate.set()
        _wait_for(lambda: _status(engine, "same-id") == "已完成")
        assert runs == ["same-id"]
    finally:
        gate.set()
        engine.close()

def test_engine_submit_retired_id_raises(tmp_path: Path) -> None:
    gate = threading.Event()

    def execute(spec: UploadTaskSpec, control: object, progress: Callable) -> WopanItem:
        gate.wait(5)
        return _item(spec)

    engine = _engine(execute, max_concurrent_uploads=1)
    try:
        spec = _spec(tmp_path, "gone")
        engine.submit(spec)
        engine.submit(_spec(tmp_path, "queued"))
        _wait_for(lambda: _status(engine, "gone") == "上传中")
        # Cleanup cancel retires the id; a later submit of it must fail.
        assert engine.cancel("queued", cleanup=True) is True
        with pytest.raises(ValueError, match="already removed"):
            engine.submit(_spec(tmp_path, "queued"))
    finally:
        gate.set()
        engine.close(wait=False)

def test_engine_start_race_with_stopped_pool_pauses_task(tmp_path: Path) -> None:
    class _StoppedExecutor(Executor):
        def submit(self, fn: object, /, *args: object, **kwargs: object) -> Future:
            raise RuntimeError("pool is shut down")

    engine = UploadEngine(
        execute=lambda spec, control, progress: _item(spec),
        max_concurrent_uploads=1,
        executor=_StoppedExecutor(),
    )
    try:
        engine.submit(_spec(tmp_path, "raced"))
        records = engine.records()
        assert [record.task_id for record in records] == ["raced"]
        assert records[0].status == "已暂停"
        assert engine.has_worker("raced") is False
    finally:
        engine.close(wait=False)

def test_engine_cancel_before_body_starts_never_executes(tmp_path: Path) -> None:
    """P2：排队体在启动前被取消时直接退出，绝不会真正发送上传。"""
    bodies: list = []
    executed: list[str] = []

    class _QueueingExecutor(Executor):
        def submit(self, fn: object, /, *args: object, **kwargs: object) -> Future:
            # The runner owns the future (passed as the first argument); this
            # executor only parks the callable without ever running it.
            future = args[0]
            assert isinstance(future, Future)
            bodies.append((future, fn, args, kwargs))
            return future

    def execute(spec: UploadTaskSpec, control: object, progress: Callable) -> WopanItem:
        executed.append(spec.task_id)
        return _item(spec)

    engine = UploadEngine(
        execute=execute, max_concurrent_uploads=1, executor=_QueueingExecutor()
    )
    try:
        engine.submit(_spec(tmp_path, "pre-start"))
        _wait_for(lambda: _status(engine, "pre-start") == "上传中")
        assert engine.cancel("pre-start") is True
        # cancel_pending drops the queued future: its done callback fires at
        # once, so the registration is cleaned without a body ever running.
        _wait_for(lambda: engine.records() == ())
        assert executed == []
        future, _fn, _args, _kwargs = bodies[0]
        assert future.cancelled() is True
    finally:
        engine.close(wait=False)

def test_engine_body_refuses_to_start_when_stop_already_requested(
    tmp_path: Path,
) -> None:
    """P2：执行体启动瞬间若已有停止请求，直接抛 UploadStoppedError 而不执行。"""

    executed: list[str] = []

    def execute(spec: UploadTaskSpec, control: object, progress: Callable) -> WopanItem:
        executed.append(spec.task_id)
        return _item(spec)

    engine = _engine(execute, max_concurrent_uploads=1)
    try:
        spec = _spec(tmp_path, "pre-cancelled")
        control = UploadControl()
        control.request_cancel()
        body = engine._task_body(spec, spec.task_id)
        with pytest.raises(UploadStoppedError):
            body(control)
        assert executed == []
    finally:
        engine.close(wait=False)

def test_engine_progress_after_cancel_is_dropped(tmp_path: Path) -> None:
    first_emitted = threading.Event()

    def execute(spec: UploadTaskSpec, control: object, progress: Callable) -> WopanItem:
        progress(1, 100)  # emitted
        first_emitted.set()
        while control.stop_result() != "cancelled":  # type: ignore[attr-defined]
            time.sleep(0.005)
        progress(2, 100)  # stop requested: dropped by the engine wrapper
        raise RuntimeError("stopped")

    engine = _engine(execute, max_concurrent_uploads=1, events=[])
    try:
        engine.submit(_spec(tmp_path, "gated"))
        assert first_emitted.wait(5)
        assert engine.cancel("gated", cleanup=False) is True
        _wait_for(lambda: _status(engine, "gated") == "已取消")
        assert [record.bytes_done for record in engine.records()] == [1]
    finally:
        engine.close(wait=False)

def test_engine_skips_stale_queue_entries(tmp_path: Path) -> None:
    """A queued id that is no longer 等待中 is skipped, never started twice."""
    gate = threading.Event()
    started: list[str] = []

    def execute(spec: UploadTaskSpec, control: object, progress: Callable) -> WopanItem:
        started.append(spec.task_id)
        gate.wait(5)
        return _item(spec)

    engine = _engine(execute, max_concurrent_uploads=1)
    try:
        first = _spec(tmp_path, "first")
        second = _spec(tmp_path, "second")
        engine.submit(first)
        engine.submit(second)
        engine.pause("second")  # leaves 已暂停, removed from the queue
        # Simulate a stale duplicate queue entry (defensive path in the pump).
        engine._queue.append("second")
        gate.set()
        _wait_for(lambda: _status(engine, "first") == "已完成")
        time.sleep(0.05)
        assert started == ["first"]
        assert _status(engine, "second") == "已暂停"
        # The same stale entry is tolerated by close(): it is not 等待中.
        engine._queue.append("second")
        engine.close(wait=False)
        assert _status(engine, "second") == "已暂停"
    finally:
        gate.set()
        engine.close(wait=False)

def test_engine_progress_closure_skips_journal_after_close(tmp_path: Path) -> None:
    """Progress delivered after close is dropped without touching the journal."""
    captured: dict[str, Callable] = {}

    def execute(spec: UploadTaskSpec, control: object, progress: Callable) -> WopanItem:
        captured["progress"] = progress
        return _item(spec)

    engine = _engine(execute, max_concurrent_uploads=1)
    spec = _spec(tmp_path, "late")

    control = UploadControl()
    body = engine._task_body(spec, spec.task_id)
    engine.close(wait=False)  # no registered task: only flips the closed flag
    # The body refuses to start after close? No: close only stops accepting
    # submissions; an already-built body still runs its progress wrapper.
    try:
        body(control)
    except Exception:  # noqa: BLE001 - only the progress guard matters here
        pass
    captured["progress"](7, 100)
    assert engine.records() == ()