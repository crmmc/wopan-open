"""Recovery, discard and close tests for the upload engine (no Qt)."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from pathlib import Path

import pytest
from upload_engine_fixtures import _engine, _spec, _status, _wait_for
from upload_engine_fixtures import _item_engine as _item

from openwopan.tasks.upload_types import (
    UploadTaskSpec,
)
from openwopan.wopan.models import WopanItem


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

def test_engine_recover_skips_registered_and_known_targets(tmp_path: Path) -> None:
    gate = threading.Event()

    def execute(spec: UploadTaskSpec, control: object, progress: Callable) -> WopanItem:
        gate.wait(5)
        return _item(spec)

    engine = _engine(execute, max_concurrent_uploads=1)
    try:
        live = _spec(tmp_path, "live")
        engine.submit(live)
        _wait_for(lambda: _status(engine, "live") == "上传中")
        # Same id already registered (first continue) and same target under a
        # new id (second continue) are both skipped.
        engine.recover([live, UploadTaskSpec("copy", "0", live.local_path, live.upload_name)])
        assert [record.task_id for record in engine.records()] == ["live"]
    finally:
        gate.set()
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

def test_engine_discard_unknown_returns_none(tmp_path: Path) -> None:
    engine = _engine(lambda spec, control, progress: _item(spec), max_concurrent_uploads=1)
    try:
        assert engine.discard("missing") is None
    finally:
        engine.close()

def test_engine_discard_timeout_keeps_registration_then_late_finish_cleans(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from openwopan.tasks import upload_engine_control

    gate = threading.Event()
    started = threading.Event()

    def execute(spec: UploadTaskSpec, control: object, progress: Callable) -> WopanItem:
        started.set()
        gate.wait(5)
        return _item(spec)

    monkeypatch.setattr(upload_engine_control, "CANCEL_WAIT_TIMEOUT_SECONDS", 0.1)
    engine = _engine(execute, max_concurrent_uploads=1)
    try:
        engine.submit(_spec(tmp_path, "stuck"))
        assert started.wait(5)
        with caplog.at_level("WARNING", logger="openwopan.tasks.upload_engine_control"):
            assert engine.discard("stuck") is None
        assert "upload.engine.discard_timeout" in caplog.text
        assert engine.records()[0].status == "已暂停" or engine.has_worker("stuck")
        gate.set()
        # The worker's own cleanup removes the registration afterwards.
        _wait_for(lambda: engine.records() == ())
    finally:
        gate.set()
        engine.close(wait=False)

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

def test_engine_wait_worker_exit_without_worker_returns_true(tmp_path: Path) -> None:
    engine = _engine(lambda spec, control, progress: _item(spec), max_concurrent_uploads=1)
    try:
        assert engine.wait_worker_exit("missing", 0.05) is True
    finally:
        engine.close(wait=False)

def test_engine_finish_after_registration_removed_is_silent(tmp_path: Path) -> None:
    """A worker finishing after its registration was dropped must not crash."""
    gate = threading.Event()
    events: list = []

    def execute(spec: UploadTaskSpec, control: object, progress: Callable) -> WopanItem:
        gate.wait(5)
        return _item(spec)

    engine = _engine(execute, max_concurrent_uploads=1, events=events)
    try:
        engine.submit(_spec(tmp_path, "vanished"))
        _wait_for(lambda: _status(engine, "vanished") == "上传中")
        with engine._lock:
            engine._delete_locked("vanished")  # registration removed behind the worker
        gate.set()
        _wait_for(lambda: not engine.has_worker("vanished"))
        assert engine.records() == ()
    finally:
        gate.set()
        engine.close(wait=False)

def test_engine_progress_is_ignored_after_close(tmp_path: Path) -> None:
    started = threading.Event()
    close_first = threading.Event()
    gate = threading.Event()
    reported: list[int] = []

    def execute(spec: UploadTaskSpec, control: object, progress: Callable) -> WopanItem:
        started.set()
        gate.wait(5)
        assert close_first.is_set()
        progress(5, 100)  # engine already closed: dropped
        reported.append(5)
        return _item(spec)

    engine = _engine(execute, max_concurrent_uploads=1)
    try:
        engine.submit(_spec(tmp_path, "late-progress"))
        assert started.wait(5)
        engine.close(wait=False)
        close_first.set()
        gate.set()
        _wait_for(lambda: reported == [5])
        assert engine.records()[0].bytes_done == 0
    finally:
        gate.set()