"""Upload engine lifecycle tests (no Qt): submit, queue, pause, resume, cancel."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from pathlib import Path

from upload_engine_fixtures import _engine, _spec, _status, _wait_for
from upload_engine_fixtures import _item_engine as _item

from openwopan.tasks.upload_control import UploadControl
from openwopan.tasks.upload_types import (
    UploadTaskEvent,
    UploadTaskSpec,
)
from openwopan.wopan.models import WopanItem


def test_engine_runs_fifo_and_isolates_failures(tmp_path: Path) -> None:
    started: list[str] = []
    events: list[UploadTaskEvent] = []
    release = threading.Event()

    def execute(spec: UploadTaskSpec, control: object, progress: Callable) -> WopanItem:
        started.append(spec.task_id)
        release.wait(5)
        if spec.task_id == "two":
            raise RuntimeError("boom")
        return _item(spec)

    engine = _engine(execute, max_concurrent_uploads=1, events=events)
    try:
        for task_id in ("one", "two", "three"):
            engine.submit(_spec(tmp_path, task_id))
        _wait_for(lambda: started == ["one"])
        release.set()
        _wait_for(lambda: engine.records()[-1].status == "已完成")
        statuses = {record.task_id: record.status for record in engine.records()}
        assert statuses == {"one": "已完成", "two": "失败", "three": "已完成"}
        assert started == ["one", "two", "three"]
        assert any(event.task_id == "two" and event.error for event in events)
    finally:
        engine.close()

def test_engine_duplicate_submit_is_idempotent(tmp_path: Path) -> None:
    calls: list[str] = []

    def execute(spec: UploadTaskSpec, control: object, progress: Callable) -> WopanItem:
        calls.append(spec.task_id)
        return _item(spec)

    engine = _engine(execute)
    try:
        spec = _spec(tmp_path, "once")
        assert engine.submit(spec) == "once"
        assert engine.submit(spec) == "once"
        _wait_for(lambda: _status(engine, "once") == "已完成")
        assert len(engine.records()) == 1
        assert calls == ["once"]
    finally:
        engine.close()

def test_engine_pause_queued_task_skips_it_and_resume_requeues(tmp_path: Path) -> None:
    started: list[str] = []
    first_release = threading.Event()

    def execute(spec: UploadTaskSpec, control: object, progress: Callable) -> WopanItem:
        started.append(spec.task_id)
        if spec.task_id == "blocker":
            first_release.wait(5)
        return _item(spec)

    engine = _engine(execute, max_concurrent_uploads=1)
    try:
        engine.submit(_spec(tmp_path, "blocker"))
        waiting = _spec(tmp_path, "waiting")
        engine.submit(waiting)
        _wait_for(lambda: started == ["blocker"])
        assert engine.pause("waiting") is True
        assert engine.records()[1].status == "已暂停"
        assert engine.pause("waiting") is False  # already paused
        first_release.set()
        _wait_for(lambda: engine.records()[0].status == "已完成")
        time.sleep(0.05)
        assert started == ["blocker"]
        assert engine.resume("waiting") is True
        _wait_for(lambda: engine.records()[1].status == "已完成")
        assert started == ["blocker", "waiting"]
    finally:
        engine.close()

def test_engine_pause_and_resume_executing_task(tmp_path: Path) -> None:
    started = threading.Event()
    proceed = threading.Event()
    state = {"status": "starting"}

    def execute(spec: UploadTaskSpec, control: object, progress: Callable) -> WopanItem:
        progress(10, 100)
        started.set()
        proceed.wait(5)  # let the test request a pause before the first check
        while control.stop_result() == "paused":  # type: ignore[attr-defined]
            state["status"] = "已暂停"
            time.sleep(0.005)
        state["status"] = "已恢复"
        progress(100, 100)
        return _item(spec)

    engine = _engine(execute, max_concurrent_uploads=1)
    try:
        engine.submit(_spec(tmp_path, "live"))
        assert started.wait(5)
        assert engine.pause("live") is True
        proceed.set()
        _wait_for(lambda: state["status"] == "已暂停")
        assert engine.resume("live") is True
        _wait_for(lambda: state["status"] == "已恢复")
        _wait_for(lambda: _status(engine, "live") == "已完成")
    finally:
        engine.close()

def test_engine_cancel_queued_and_executing(tmp_path: Path) -> None:
    release = threading.Event()
    events: list[UploadTaskEvent] = []

    def execute(spec: UploadTaskSpec, control: object, progress: Callable) -> WopanItem:
        release.wait(5)
        if control.stop_result() == "cancelled":  # type: ignore[attr-defined]
            raise RuntimeError("stopped")
        return _item(spec)

    engine = _engine(execute, max_concurrent_uploads=1, events=events)
    try:
        engine.submit(_spec(tmp_path, "active"))
        engine.submit(_spec(tmp_path, "queued"))
        _wait_for(lambda: _status(engine, "active") == "上传中")
        # A queued cancel is terminal immediately and drops its registration.
        assert engine.cancel("queued", cleanup=True) is True
        assert all(record.task_id != "queued" for record in engine.records())
        assert engine.cancel("active") is True
        release.set()
        # An executing cancel delivers its terminal event before the cleanup
        # removes the registration (the window removes the row on that event).
        _wait_for(
            lambda: any(
                event.task_id == "active" and event.status == "已取消" for event in events
            )
        )
        _wait_for(lambda: all(record.task_id != "active" for record in engine.records()))
    finally:
        engine.close()

def test_engine_cancel_without_cleanup_keeps_registration(tmp_path: Path) -> None:
    gate = threading.Event()

    def execute(spec: UploadTaskSpec, control: object, progress: Callable) -> WopanItem:
        while gate.wait(0.005):
            if control.stop_result() == "cancelled":  # type: ignore[attr-defined]
                raise RuntimeError("stopped")
        raise RuntimeError("stopped")

    engine = _engine(execute, max_concurrent_uploads=1)
    try:
        engine.submit(_spec(tmp_path, "keep"))
        _wait_for(lambda: _status(engine, "keep") == "上传中")
        assert engine.cancel("keep", cleanup=False) is True
        _wait_for(lambda: _status(engine, "keep") == "已取消")
        # cleanup=False keeps the registration so the row can show its state.
        assert [record.task_id for record in engine.records()] == ["keep"]
    finally:
        gate.set()
        engine.close(wait=False)

def test_engine_cancel_queued_without_cleanup_keeps_record(tmp_path: Path) -> None:
    gate = threading.Event()

    def execute(spec: UploadTaskSpec, control: object, progress: Callable) -> WopanItem:
        gate.wait(5)
        return _item(spec)

    engine = _engine(execute, max_concurrent_uploads=1)
    try:
        engine.submit(_spec(tmp_path, "blocker"))
        engine.submit(_spec(tmp_path, "queued-keep"))
        _wait_for(lambda: _status(engine, "blocker") == "上传中")
        assert engine.cancel("queued-keep", cleanup=False) is True
        statuses = {record.task_id: record.status for record in engine.records()}
        assert statuses["queued-keep"] == "已取消"
        assert "queued-keep" in statuses  # cleanup=False keeps the row
    finally:
        gate.set()
        engine.close(wait=False)

def test_engine_abandon_queued_and_unknown(tmp_path: Path) -> None:
    gate = threading.Event()

    def execute(spec: UploadTaskSpec, control: object, progress: Callable) -> WopanItem:
        gate.wait(5)
        return _item(spec)

    engine = _engine(execute, max_concurrent_uploads=1)
    try:
        engine.abandon("missing")
        engine.submit(_spec(tmp_path, "active"))
        engine.submit(_spec(tmp_path, "queued"))
        _wait_for(lambda: _status(engine, "active") == "上传中")
        engine.abandon("queued")
        assert _status(engine, "queued") == "已暂停"
    finally:
        gate.set()
        engine.close(wait=False)

def test_engine_abandon_executing_task_keeps_session(tmp_path: Path) -> None:
    gate = threading.Event()

    def execute(spec: UploadTaskSpec, control: object, progress: Callable) -> WopanItem:
        gate.wait(5)
        if control.abandon_requested:  # type: ignore[attr-defined]
            raise RuntimeError("closed")
        return _item(spec)

    engine = _engine(execute, max_concurrent_uploads=1)
    try:
        engine.submit(_spec(tmp_path, "running-abandon"))
        _wait_for(lambda: _status(engine, "running-abandon") == "上传中")
        engine.abandon("running-abandon")  # control exists: cooperative abandon
        gate.set()
        _wait_for(lambda: engine.has_worker("running-abandon") is False)
    finally:
        gate.set()
        engine.close(wait=False)

def test_engine_control_cancel_hook_during_pause_wait(tmp_path: Path) -> None:
    """Control.wait_requested_stop returns the cancel state after unblocking."""

    control = UploadControl()
    control.request_pause()
    released: list[bool] = []

    def waiter() -> None:
        released.append(control.wait_requested_stop())

    thread = threading.Thread(target=waiter)
    thread.start()
    time.sleep(0.05)
    control.request_cancel()
    thread.join(5)
    assert released == [True]

def test_engine_pause_unknown_or_terminal_returns_false(tmp_path: Path) -> None:
    engine = _engine(lambda spec, control, progress: _item(spec), max_concurrent_uploads=1)
    try:
        assert engine.pause("missing") is False
        engine.submit(_spec(tmp_path, "done"))
        _wait_for(lambda: _status(engine, "done") == "已完成")
        assert engine.pause("done") is False
    finally:
        engine.close()

def test_engine_resume_unknown_and_running_returns_false(tmp_path: Path) -> None:
    gate = threading.Event()

    def execute(spec: UploadTaskSpec, control: object, progress: Callable) -> WopanItem:
        gate.wait(5)
        return _item(spec)

    engine = _engine(execute, max_concurrent_uploads=1)
    try:
        assert engine.resume("missing") is False
        engine.submit(_spec(tmp_path, "running"))
        _wait_for(lambda: _status(engine, "running") == "上传中")
        assert engine.resume("running") is False
    finally:
        gate.set()
        engine.close()

def test_engine_pause_without_control_returns_false(tmp_path: Path) -> None:
    """Defensive: 上传中 without a control handle cannot be paused."""
    gate = threading.Event()

    def execute(spec: UploadTaskSpec, control: object, progress: Callable) -> WopanItem:
        gate.wait(5)
        return _item(spec)

    engine = _engine(execute, max_concurrent_uploads=1)
    try:
        engine.submit(_spec(tmp_path, "orphan"))
        _wait_for(lambda: _status(engine, "orphan") == "上传中")
        engine._controls.pop("orphan")
        assert engine.pause("orphan") is False
        assert _status(engine, "orphan") == "上传中"
    finally:
        gate.set()
        engine.close(wait=False)