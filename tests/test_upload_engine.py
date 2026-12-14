"""Unit tests for the window-independent upload engine (no Qt)."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from pathlib import Path

import pytest

from openwopan.tasks.upload_engine import UploadEngine
from openwopan.tasks.upload_types import UploadTaskEvent, UploadTaskSpec
from openwopan.wopan.models import WopanItem, WopanItemKind


def _spec(tmp_path: Path, task_id: str) -> UploadTaskSpec:
    return UploadTaskSpec(
        task_id=task_id,
        parent_id="0",
        local_path=tmp_path / f"{task_id}.bin",
        upload_name=f"{task_id}.bin",
    )


def _wait_for(condition: Callable[[], bool], timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return
        time.sleep(0.005)
    assert condition()


def _item(spec: UploadTaskSpec) -> WopanItem:
    return WopanItem(
        item_id="fid",
        name=spec.upload_name or spec.local_path.name,
        kind=WopanItemKind.FILE,
        parent_id=spec.parent_id,
    )


def _engine(
    execute: Callable[..., WopanItem],
    *,
    max_concurrent_uploads: int = 2,
    events: list[UploadTaskEvent] | None = None,
) -> UploadEngine:
    return UploadEngine(
        execute=execute,
        max_concurrent_uploads=max_concurrent_uploads,
        on_event=(events.append if events is not None else None),
    )


def test_engine_rejects_invalid_concurrency(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        _engine(lambda spec, control, progress: _item(spec), max_concurrent_uploads=0)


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


def _status(engine: UploadEngine, task_id: str) -> str:
    return next(record.status for record in engine.records() if record.task_id == task_id)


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


def test_engine_recover_registers_paused_and_resumes(tmp_path: Path) -> None:
    executed: list[str] = []

    def execute(spec: UploadTaskSpec, control: object, progress: Callable) -> WopanItem:
        executed.append(spec.task_id)
        return _item(spec)

    engine = _engine(execute)
    try:
        engine.recover([_spec(tmp_path, "restored")])
        assert executed == []
        assert _status(engine, "restored") == "已暂停"
        assert engine.resume("restored") is True
        _wait_for(lambda: _status(engine, "restored") == "已完成")
        assert executed == ["restored"]
    finally:
        engine.close()


def test_engine_discard_cancels_a_paused_worker_and_returns_its_spec(
    tmp_path: Path,
) -> None:
    """P2/A8：暂停中仍占执行体的任务，discard 先取消并等其退出。"""
    released = threading.Event()

    def execute(spec: UploadTaskSpec, control: object, progress: Callable) -> WopanItem:
        released.wait(5)
        if control.stop_result() is not None:  # type: ignore[attr-defined]
            raise RuntimeError("stopped")
        return _item(spec)

    engine = _engine(execute, max_concurrent_uploads=1)
    try:
        spec = _spec(tmp_path, "paused")
        engine.submit(spec)
        _wait_for(lambda: _status(engine, "paused") == "上传中")
        assert engine.pause("paused") is True
        assert _status(engine, "paused") == "已暂停"

        result = engine.discard("paused")

        assert result is not None and result.task_id == "paused"
        assert engine.records() == ()
        assert engine.has_worker("paused") is False
    finally:
        released.set()
        engine.close(wait=False)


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


def test_engine_discard_allows_resubmission(tmp_path: Path) -> None:
    runs: list[str] = []

    def execute(spec: UploadTaskSpec, control: object, progress: Callable) -> WopanItem:
        runs.append(spec.task_id)
        return _item(spec)

    engine = _engine(execute)
    try:
        engine.submit(_spec(tmp_path, "reuse"))
        _wait_for(lambda: _status(engine, "reuse") == "已完成")
        assert engine.discard("reuse") is not None
        assert engine.records() == ()
        # Discarded (not removed-by-user) ids may be submitted again: the
        # window relies on this for retrying a deleted row's target.
        engine.submit(_spec(tmp_path, "reuse"))
        _wait_for(lambda: len(runs) == 2)
    finally:
        engine.close()


def test_engine_close_abandons_executing_and_pauses_waiting(tmp_path: Path) -> None:
    started = threading.Event()
    seen: list[str] = []

    def execute(spec: UploadTaskSpec, control: object, progress: Callable) -> WopanItem:
        started.set()
        while not control.abandon_requested:  # type: ignore[attr-defined]
            time.sleep(0.005)
        seen.append("abandoned")
        raise RuntimeError("closed")

    engine = _engine(execute, max_concurrent_uploads=1)
    spec = _spec(tmp_path, "closing")
    engine.submit(spec)
    engine.submit(_spec(tmp_path, "waiting"))
    assert started.wait(5)
    engine.close(wait=True)
    assert seen == ["abandoned"]


def test_engine_close_wait_false_then_true_joins_survivors(tmp_path: Path) -> None:
    """P5/D1：wait=False 后再次 wait=True 必须等到存活线程退出。"""
    started, release = threading.Event(), threading.Event()
    names: list[str] = []

    def execute(spec: UploadTaskSpec, control: object, progress: Callable) -> WopanItem:
        names.append(threading.current_thread().name)
        started.set()
        release.wait(5)
        raise RuntimeError("closed")

    engine = _engine(execute, max_concurrent_uploads=1)
    try:
        engine.submit(_spec(tmp_path, "blocked"))
        assert started.wait(5)
        assert engine.close(wait=False) == ()
        alive = [t for t in threading.enumerate() if t.name.startswith("upload-worker-")]
        assert alive
        release.set()
        assert engine.close(wait=True) == ()
        assert not [t for t in threading.enumerate() if t.name.startswith("upload-worker-")]
    finally:
        release.set()
        engine.close(wait=False)


def test_engine_close_wait_true_is_bounded_when_a_body_never_returns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P5/D1：执行体卡死时 close(wait=True) 在超时内返回并报告未退出任务。"""
    from openwopan.tasks import upload_engine_control

    started, release = threading.Event(), threading.Event()

    def execute(spec: UploadTaskSpec, control: object, progress: Callable) -> WopanItem:
        started.set()
        release.wait(10)
        raise RuntimeError("closed")

    monkeypatch.setattr(upload_engine_control, "CLOSE_WAIT_TIMEOUT_SECONDS", 0.2)
    engine = _engine(execute, max_concurrent_uploads=1)
    try:
        engine.submit(_spec(tmp_path, "stuck"))
        assert started.wait(5)
        began = time.monotonic()
        survivors = engine.close(wait=True)
        assert time.monotonic() - began < 2.0
        assert survivors == ("stuck",)
    finally:
        release.set()


def test_engine_programming_errors_close_and_limit_updates(tmp_path: Path) -> None:
    engine = _engine(lambda spec, control, progress: _item(spec), max_concurrent_uploads=2)
    engine.set_max_concurrent_uploads(3)
    with pytest.raises(ValueError):
        engine.set_max_concurrent_uploads(0)
    engine.close()
    with pytest.raises(RuntimeError):
        engine.set_max_concurrent_uploads(2)
    with pytest.raises(RuntimeError):
        engine.submit(_spec(tmp_path, "late"))
