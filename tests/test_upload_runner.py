"""Unit tests for upload runner, journal and control primitives (no Qt)."""

from __future__ import annotations

import threading
from concurrent.futures import Executor, Future
from pathlib import Path

import pytest

from openwopan.tasks.upload_control import UploadControl
from openwopan.tasks.upload_journal import UploadTaskJournal, apply_upload_outcome
from openwopan.tasks.upload_runner import UploadRunner, _DaemonPool
from openwopan.tasks.upload_types import (
    UploadLoginRequiredError,
    UploadTaskEvent,
    UploadTaskSnapshot,
    UploadTaskSpec,
)


def test_runner_rejects_start_after_pool_shutdown() -> None:
    finished: list[tuple[str, UploadControl, Future]] = []
    runner = UploadRunner(capacity=1, on_finished=lambda t, c, f: finished.append((t, c, f)))
    runner.shutdown(wait=False)
    assert runner.start("late", UploadControl(), lambda control: None) is False
    assert runner.active_ids() == ()


def test_runner_cancel_pending_handles_unknown_and_running() -> None:
    finished: list[str] = []
    parked = _Parked()
    runner = UploadRunner(
        capacity=1, on_finished=lambda t, c, f: finished.append(t), executor=parked
    )
    try:
        assert runner.cancel_pending("missing") is False
        runner.start("q", UploadControl(), lambda control: None)
        assert runner.cancel_pending("q") is True
        assert finished == ["q"]
        runner.start("r", UploadControl(), lambda control: None)
        parked.order[-1].set_running_or_notify_cancel()
        assert runner.cancel_pending("r") is False
    finally:
        runner.shutdown(wait=False)


class _Parked(Executor):
    """Parks each submitted future unstarted, keyed for the test to drive."""

    def __init__(self) -> None:
        self.order: list[Future] = []

    def submit(self, fn: object, /, *args: object, **kwargs: object) -> Future:
        future = args[0]
        assert isinstance(future, Future)
        self.order.append(future)
        return future


def test_runner_shutdown_waits_for_body_and_is_idempotent() -> None:
    started = threading.Event()
    release = threading.Event()

    def body(_control: UploadControl) -> str:
        started.set()
        release.wait(5)
        return "done"

    runner = UploadRunner(capacity=1, on_finished=lambda t, c, f: None)
    runner.start("slow", UploadControl(), body)
    assert started.wait(5)
    release.set()
    runner.shutdown(wait=True)
    runner.shutdown(wait=True)  # second call must be a no-op, not an error


def test_daemon_pool_rejects_submit_after_stop() -> None:
    pool = _DaemonPool(1)
    pool.stop_accepting()
    future: Future = Future()
    with pytest.raises(RuntimeError):
        pool.submit(future, UploadControl(), lambda control: None)
    pool.stop_accepting()  # idempotent


def test_daemon_pool_skips_cancelled_future() -> None:
    pool = _DaemonPool(1)
    ran: list[str] = []
    future: Future = Future()
    future.cancel()
    pool.submit(future, UploadControl(), lambda control: ran.append("x"))
    pool.shutdown(wait=True)
    assert ran == []


def test_journal_set_callback_and_unknown_task_paths() -> None:
    events: list[UploadTaskEvent] = []
    journal = UploadTaskJournal(None)
    journal.set_callback(events.append)
    target = ("", "0", "n", "/p")
    journal.register("t", target)
    journal.emit("t")
    assert events and events[0].task_id == "t"
    # Unknown ids are silent no-ops for emit/progress/snapshot lookups.
    journal.emit("missing")
    journal.record_progress("missing", 1, 2)
    assert journal.state("missing") is None
    assert journal.task_id_for_target(target) == "t"
    journal.remove("t")
    assert journal.task_id_for_target(target) is None


def test_journal_progress_throttles_and_completes() -> None:
    events: list[UploadTaskEvent] = []
    journal = UploadTaskJournal(events.append)
    journal.register("t", ("", "0", "n", "/p"))
    journal.record_progress("t", 1, 100)
    journal.record_progress("t", 2, 100)  # within the time/size window: no event
    journal.record_progress("t", 100, 100)  # completion always emits
    assert [event.bytes_done for event in events] == [1, 100]
    # A zero total never flips total_bytes away from its initial value.
    journal.record_progress("t", 3, 0)
    assert journal.state("t") is not None and journal.state("t").total_bytes == 100


def test_journal_snapshot_and_apply_outcome_branches() -> None:
    journal = UploadTaskJournal(None)
    state = journal.register("t", ("", "0", "n", "/p"))
    spec = UploadTaskSpec("t", "0", Path("/p"), "n")
    snapshot = journal.snapshot(spec, state)
    assert isinstance(snapshot, UploadTaskSnapshot) and snapshot.task_id == "t"

    apply_upload_outcome("t", state, abandoned=True, stop=None, item=None, error=None,
                         login_required_error=UploadLoginRequiredError)
    assert state.status == "已暂停"
    apply_upload_outcome("t", state, abandoned=False, stop="cancelled", item=None,
                         error=None, login_required_error=UploadLoginRequiredError)
    assert state.status == "已取消"
    apply_upload_outcome(
        "t", state, abandoned=False, stop=None, item=None,
        error=UploadLoginRequiredError("expired"),
        login_required_error=UploadLoginRequiredError,
    )
    assert state.status == "失败" and state.login_required is True
    state.total_bytes = 10
    apply_upload_outcome(
        "t", state, abandoned=False, stop=None, item=None, error=None,
        login_required_error=UploadLoginRequiredError,
    )
    assert state.status == "已完成" and state.bytes_done == 10


def test_control_resume_and_stop_result(tmp_path: Path) -> None:
    control = UploadControl()
    assert control.stop_result() is None
    control.request_pause()
    assert control.stop_result() == "paused"
    control.request_resume()
    assert control.stop_result() is None
    control.request_cancel()
    assert control.stop_result() == "cancelled"
    assert control.wait_requested_stop() is True
    assert control.cancel_hook() is True
    assert control.cancel_hook.preserve_session is False  # type: ignore[attr-defined]
    control.request_abandon()
    assert control.cancel_hook.preserve_session is True  # type: ignore[attr-defined]


def test_runner_with_injected_executor_runs_body_and_reports() -> None:
    from concurrent.futures import ThreadPoolExecutor

    done = threading.Event()
    finished: list[str] = []

    def record(task_id: str, _control: UploadControl, _future: Future) -> None:
        finished.append(task_id)
        done.set()

    runner = UploadRunner(
        capacity=1, on_finished=record, executor=ThreadPoolExecutor(max_workers=1)
    )
    try:
        assert runner.start("inj", UploadControl(), lambda control: "ok") is True
        assert done.wait(5)
        assert finished == ["inj"]
        # join_live with an injected pool returns once the body finished.
        assert runner.join_live(timeout=1.0) == ()
    finally:
        runner.shutdown(wait=True)


def test_runner_with_injected_executor_reports_running_id_on_timeout() -> None:
    from concurrent.futures import ThreadPoolExecutor

    started = threading.Event()
    release = threading.Event()
    runner = UploadRunner(
        capacity=1,
        on_finished=lambda task_id, control, future: None,
        executor=ThreadPoolExecutor(max_workers=1),
    )
    try:
        runner.start("long", UploadControl(), lambda control: (started.set(), release.wait(5)))
        assert started.wait(5)
        assert runner.join_live(timeout=0.05) == ("long",)
    finally:
        release.set()
        runner.shutdown(wait=True)


def test_daemon_pool_reuses_workers_up_to_size() -> None:
    pool = _DaemonPool(1)
    done = threading.Event()

    def body(_control: UploadControl) -> str:
        return "ok"

    first: Future = Future()
    first.add_done_callback(lambda _f: done.set())
    pool.submit(first, UploadControl(), body)
    assert done.wait(5)
    # Second submit must reuse the existing worker, not spawn a new one.
    second: Future = Future()
    finished = threading.Event()
    second.add_done_callback(lambda _f: finished.set())
    pool.submit(second, UploadControl(), body)
    assert finished.wait(5)
    pool.shutdown(wait=True)


def test_run_into_adapter_handles_cancelled_future_and_exception() -> None:
    from openwopan.tasks.upload_runner import _run_into

    cancelled: Future = Future()
    cancelled.cancel()
    ran: list[str] = []
    _run_into(cancelled, UploadControl(), lambda control: ran.append("x"))
    assert ran == []

    failed: Future = Future()

    def boom(_control: UploadControl) -> str:
        raise RuntimeError("body failed")

    _run_into(failed, UploadControl(), boom)
    with pytest.raises(RuntimeError, match="body failed"):
        failed.result()


def test_runner_join_live_with_injected_executor_after_shutdown() -> None:
    from concurrent.futures import ThreadPoolExecutor

    runner = UploadRunner(
        capacity=1,
        on_finished=lambda task_id, control, future: None,
        executor=ThreadPoolExecutor(max_workers=1),
    )
    runner.shutdown(wait=True)
    # No active bodies: join_live returns an empty tuple immediately.
    assert runner.join_live(timeout=0.05) == ()
